"""Profiles: tuning results, the one profile list and editor, apply, boot and auto-switch.

A profile is a ZenSMU TOML plus a ZenWatt settings file (corecycler.profiles.store).
Every editor field can be "Not set by this profile", which leaves that setting
on the chip alone. The grey "now" labels show what the chip runs right now.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QBrush
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from corecycler.config.paths import mkdir_for_user, user_home
from corecycler.gui import access_dialog
from corecycler.gui.style import button_qss, theme
from corecycler.gui.widgets import limit_hint
from corecycler.gui.widgets.fit import fit_to_contents
from corecycler.gui.zensmu_tab import (
    _APU_FIELDS,
    _PBO_FIELDS,
    ZenSmuTab,
    _before_sleep,
    _load_remembered,
    _remember,
    _StockRow,
)
from corecycler.power import core_limits, cpu_online, fmax_floor, igpu_boot, os_power_mode, zenwatt_profile
from corecycler.power.igpu_clock import IgpuClock
from corecycler.power.limits_ranges import IGPU_MAX_MHZ, IGPU_MIN_MHZ
from corecycler.power.zensmu import APU_MODES, ZenSmu
from corecycler.profiles import board_defaults, builtin, store
from corecycler.profiles import results as res
from corecycler.profiles import workload as wl
from corecycler.profiles.autoswitch import POLL_SECONDS, AutoSwitcher

if TYPE_CHECKING:
    from collections.abc import Callable

    from corecycler.engine.freq_cap import FreqCapper
    from corecycler.smu.driver import RyzenSMU

NOW_UNKNOWN = "now ?"
NOT_SET = os_power_mode.NOT_SET
SPIN_NOT_SET = "Not set"
EDITOR_TITLE = "Profile settings"
FILE_CO = "From the profile file"
log = logging.getLogger(__name__)

YES = QMessageBox.StandardButton.Yes
RUN_ACTIVE = "A tuning, stress or check run is open (paused counts). Stop the run first."
_btn = ZenSmuTab._button  # shared button helper


def _action_group(title: str) -> tuple[QGroupBox, QHBoxLayout]:
    """A captioned frame for one group of buttons; the layout is the row to fill."""
    box = QGroupBox(title)
    row = QHBoxLayout(box)
    row.setSpacing(6)
    return box, row


def equalize(row: QHBoxLayout) -> None:
    """Give every button in the row the same width and left-align the row."""
    btns = [row.itemAt(i).widget() for i in range(row.count())]
    btns = [b for b in btns if isinstance(b, QPushButton)]
    if btns:
        w = max(b.sizeHint().width() for b in btns)
        for b in btns:
            b.setMinimumWidth(w)


def _confirm_save_and_apply(parent, name: str) -> bool:
    """Ask whether to save the editor's unsaved changes and apply (tests patch this)."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle("Unsaved changes")
    box.setText(f"{name} has unsaved changes. Save them and apply?")
    go = box.addButton("Save && apply", QMessageBox.ButtonRole.AcceptRole)
    box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(go)
    box.exec()
    return box.clickedButton() is go


def _log_apply(origin: str, name: str, rep) -> None:
    """One INFO line for the outcome of an apply: applied, refused or failed (with the rollback)."""
    if rep.ok:
        log.info("%s: %s applied", origin, name)
    elif rep.refused:
        log.info("%s: %s refused: %s", origin, name, rep.message)
    else:
        rb = "rollback ran" if rep.rolled_back else "no rollback"
        log.info("%s: %s failed: %s [%s]", origin, name, rep.message, rb)


# Values the firmware does not report: their "now" shows what was applied this boot.
_UNREADABLE = ("stapm_time", "slow_time", "tdc_soc", "edc_soc", "apu_skin", "dgpu_skin")

# key (as in ``apu set``/``pbo set`` and stock_values), profile field, section, capability
_FIELDS = (
    ("stapm", "stapm_w", "", "apu_dptc"),
    ("slow", "slow_w", "", "apu_dptc"),
    ("apu_slow", "apu_slow_w", "", "apu_dptc"),
    ("fast", "fast_w", "", "apu_dptc"),
    ("ppt", "ppt_w", "", "pbo_limits"),
    ("fmax", "fmax_mhz", "", "fmax_boost_limit"),
    ("tdc_soc", "tdc_soc_a", "power", "apu_dptc"),
    ("edc_soc", "edc_soc_a", "power", "apu_dptc"),
    ("stapm_time", "stapm_time_s", "time", "apu_dptc"),
    ("slow_time", "slow_time_s", "time", "apu_dptc"),
    ("apu_skin", "apu_skin_c", "time", "apu_dptc"),
    ("dgpu_skin", "dgpu_skin_c", "time", "apu_dptc"),
    ("tctl", "tctl_c", "time", "pbo_limits"),
    ("tdc", "tdc_a", "pbo", "pbo_limits"),
    ("edc", "edc_a", "pbo", "pbo_limits"),
    ("scalar", "scalar", "pbo", "pbo_scalar"),
)
_SPEC = {f[0]: f[1:] for f in _APU_FIELDS} | {f[0]: f[1:6] for f in _PBO_FIELDS}  # key -> label, lo, hi, unit, tip
# zensmu's hard bounds (key -> lo, hi): never overridable, so the editor refuses values outside them
_HARD = {
    "stapm": (5, 500), "slow": (5, 500), "fast": (5, 500), "apu_slow": (5, 500), "ppt": (5, 500),
    "tdc_soc": (5, 100), "edc_soc": (5, 150), "tdc": (10, 500), "edc": (10, 500),
    "stapm_time": (1, 600), "slow_time": (1, 600), "apu_skin": (30, 105), "dgpu_skin": (30, 105),
    "tctl": (40, 105), "scalar": (1, 10),
}  # fmt: skip
_SPEC = {
    k: (v[0], max(v[1], _HARD[k][0]), min(v[2], _HARD[k][1]), *v[3:]) if k in _HARD else v for k, v in _SPEC.items()
}
_LABELS = {"tctl": "Tjmax", "fmax": "Fmax", "apu_slow": "APU slow PPT", "ppt": "PBO PPT"}
_EXTRA_TIP = {
    "ppt": " On this chip PPT is the same limit as Fast PPT; set one of them, or both to the same value.",
    "fmax": " Below the firmware floor, a Linux clock limit holds the lower clock.",
}
_SECTIONS = (
    ("power", "Power limits"),
    ("time", "Time & temperature"),
    ("pbo", "PBO"),
    ("cores", "CPU cores"),
    ("core_limits", "Per-core limits"),
    ("co", "Curve Optimizer results"),
)


def _confirm_unsaved(parent, name: str) -> str:
    """Ask what to do with unsaved edits: "save", "discard" or "cancel" (tests patch this)."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle("Unsaved changes")
    box.setText(f"{name} has unsaved changes.")
    save = box.addButton("Save", QMessageBox.ButtonRole.AcceptRole)
    discard = box.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(save)
    box.setEscapeButton(cancel)
    box.exec()
    clicked = box.clickedButton()
    return "save" if clicked is save else "discard" if clicked is discard else "cancel"


class _OptSpin(QSpinBox):
    """A number box whose lowest step reads "Not set" (the profile leaves it alone)."""

    _has_unset = True  # _fill / _set_fill keep the Stock and Max buttons above it

    def __init__(self, lo: int, hi: int, unit: str) -> None:
        super().__init__()
        self._lo = int(lo)
        self.setRange(self._lo - 1, int(hi))
        self.setSuffix(unit)
        self.setSpecialValueText(SPIN_NOT_SET)
        self.setValue(self._lo - 1)

    @property
    def unset(self) -> bool:
        return self.value() < self._lo

    def opt(self) -> int | None:
        return None if self.unset else self.value()

    def set_opt(self, v: float | None) -> None:
        self.setValue(self._lo - 1 if v is None else max(self._lo, min(self.maximum(), round(v))))


class _OptDoubleSpin(QDoubleSpinBox):
    """_OptSpin for values the profile file may hold with decimals (watts, scalar)."""

    _has_unset = True

    def __init__(self, lo: float, hi: float, unit: str, decimals: int = 1) -> None:
        super().__init__()
        self._lo = float(lo)
        self.setDecimals(decimals)
        self.setRange(self._lo - 1, float(hi))
        self.setSuffix(unit)
        self.setSpecialValueText(SPIN_NOT_SET)
        self.setValue(self._lo - 1)

    @property
    def unset(self) -> bool:
        return self.value() < self._lo

    def opt(self) -> int | float | None:
        if self.unset:
            return None
        v = self.value()
        return int(v) if v.is_integer() else v

    def set_opt(self, v: float | None) -> None:
        self.setValue(self._lo - 1 if v is None else max(self._lo, min(self.maximum(), v)))


# Boxes whose values may have decimals in a profile file.
_DECIMAL_KEYS = frozenset({"stapm", "slow", "fast", "apu_slow", "ppt", "scalar"})


def _has_comments(toml: Path) -> bool:
    """True when a profile file holds comments, which a save does not keep."""
    try:
        text = toml.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return any(line.lstrip().startswith("#") for line in text.splitlines())


class _Section(QWidget):
    """A titled part of the editor that folds away."""

    def __init__(self, title: str, shown: bool = False) -> None:
        super().__init__()
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        self.toggle = QToolButton()
        self.toggle.setCheckable(True)
        self.toggle.setText(title.replace("&", "&&"))
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle.setStyleSheet("QToolButton { border: none; font-weight: bold; }")
        self.toggle.setToolTip(f"Show or hide the {title.replace('&', 'and')} settings.")
        v.addWidget(self.toggle)
        self.body = QWidget()
        self.form = QFormLayout(self.body)
        self.form.setContentsMargins(16, 0, 0, 0)
        v.addWidget(self.body)
        self.toggle.toggled.connect(self.show_body)
        self.toggle.setChecked(shown)
        self.show_body(shown)

    def show_body(self, shown: bool) -> None:
        self.body.setVisible(shown)
        self.toggle.setArrowType(Qt.ArrowType.DownArrow if shown else Qt.ArrowType.RightArrow)


class ProfilesPanel(QGroupBox):
    _call = Signal(object)
    applied = Signal()  # a profile went to the chip (the tab re-reads the chip)

    def __init__(
        self,
        zen: ZenSmu | None = None,
        igpu: IgpuClock | None = None,
        base: Path | None = None,
        snapshot_rows: Callable[[], list[dict]] | None = None,
        is_tuning: Callable[[], bool] | None = None,
        async_io: bool = True,
        poll_seconds: float = POLL_SECONDS,
        clock_guard: Callable[..., bool | None] | None = None,
        directory: Path | None = None,
        boot_source: Callable[[], str | None] | None = None,
        allow_extreme: Callable[[], bool] | None = None,
        capper: Callable[[], FreqCapper | None] | None = None,
        cpu_sysfs: Path | None = None,
        defaults_base: Path | None = None,
        smu: Callable[[], RyzenSMU | None] | None = None,
    ) -> None:
        super().__init__("Profiles")
        self._smu = smu or (lambda: None)  # the app's own SMU driver: per-core CO goes through it
        self._cpu_sysfs = cpu_sysfs  # None: the real /sys (tests give a fake tree)
        self._clock_guard = clock_guard
        self._zen = zen or ZenSmu()
        self._igpu = igpu or IgpuClock()
        self._base = base  # tuning results and the old workloads.json
        self._dir = directory or store.default_dir()
        self._boot_source = boot_source or (lambda: None)
        self._allow_extreme = allow_extreme or (lambda: False)
        self._capper = capper or (lambda: None)  # holds an Fmax below the firmware floor
        self._rows = snapshot_rows
        self._is_tuning = is_tuning or wl.default_is_tuning
        self._async = async_io
        self._results: list[res.TuningResult] = []
        self._entries: list[store.Entry] = []
        self._defaults_base = defaults_base  # None: the app's own data folder
        self._defaults: dict | None = board_defaults.load(defaults_base)  # this PC's recorded firmware defaults
        self._builtin = builtin.entry(builtin.stock_profile(self._defaults), self._dir)
        self._at_note_shown = False
        self._ready_said: str | None = None
        self._tips: dict[str, str] = {}  # button tooltips, restored when Stock is not selected
        self._card_max: int | None = None
        self._editing: Path | None = None
        self._file_co: tuple = (None, None, None)
        self._busy = False
        self._poll_busy = False
        self._switcher: AutoSwitcher | None = None
        self._call.connect(lambda fn: fn())
        self._notice_shown = False  # the "not copied" notice is shown once per opening
        self._dirty: set[str] = set()  # profile fields the user edited since the profile was loaded
        self._core_edits: dict[int, int | None] = {}  # cores the user changed (None: limit removed)
        self._core_cleared = False  # Clear limits was pressed since the profile was loaded
        self._loading = False
        self._asking = False  # the unsaved-changes dialog is open
        self._goto: str | None = None  # profile to show once a save-then-switch reload lands
        self._build()
        self._track_edits()
        self._timer = QTimer(self)
        self._timer.setInterval(int(poll_seconds * 1000))
        self._timer.timeout.connect(self._poll_switch)
        self._show_remembered()
        self.reload()

    def showEvent(self, event) -> None:
        """Re-read results and profiles whenever the panel comes into view,
        so ones saved elsewhere (another tab, the tuner, the command line) appear."""
        super().showEvent(event)
        self._uniform_buttons()  # the tab adds its boot buttons after the panel is built
        self.reload(self._current_name(), keep_edits=True)  # unsaved edits survive a tab switch

    def _style_actions(self) -> None:
        """Apply is the primary action, Delete the destructive one."""
        self._apply_btn.setStyleSheet(button_qss(theme.BTN_GREEN))
        self._delete_btn.setStyleSheet(button_qss(theme.BTN_RED))

    def _uniform_buttons(self) -> None:
        """Every action button gets the width of the widest label (the height is already equal)."""
        btns = [b for b in self.findChildren(QPushButton) if b.parent() is not None and b.parent().parent() is self]
        btns = [b for b in btns if isinstance(b.parent(), QGroupBox)]
        for b in btns:
            b.setMinimumWidth(0)
        if btns:
            w = max(b.sizeHint().width() for b in btns)
            for b in btns:
                b.setMinimumWidth(w)

    # --- background helper ---------------------------------------------------

    def _bg(self, work: Callable[[], object], done: Callable[[object], None]) -> None:
        if not self._async:
            done(work())
            return

        def run() -> None:
            try:
                out = work()
            except Exception:
                log.exception("profiles background task failed")
                return
            self._call.emit(lambda: done(out))

        threading.Thread(target=run, daemon=True).start()

    # --- UI ----------------------------------------------------------------------

    def _build(self) -> None:
        v = QVBoxLayout(self)
        self.setToolTip(
            f"Folder: {self._dir}\nEach profile is a ZenSMU TOML plus a ZenWatt settings file "
            "(<name>.zenwatt.json). Settings marked Not set are left as they are on the chip."
        )
        row = QHBoxLayout()
        row.addWidget(QLabel("Tuning result:"))
        self._res_combo = QComboBox()
        self._res_combo.setToolTip("Pick a tuning result to rename or hide. Hover an entry for its test history.")
        self._res_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        row.addWidget(self._res_combo, 1)
        _btn("Rename", "Give the selected tuning result a name of your own.", self._rename_result, row)
        _btn(
            "Hide",
            "Hide or show the selected result. Tested data is never removed.",
            self._toggle_hidden,
            row,
        )
        self._show_hidden = QCheckBox("Show hidden")
        self._show_hidden.setToolTip("List hidden tuning results too, so they can be picked or shown again.")
        self._show_hidden.toggled.connect(self._fill_results)
        row.addWidget(self._show_hidden)
        row.addStretch()
        v.addLayout(row)

        prow = QHBoxLayout()
        prow.addWidget(QLabel("Profile:"))
        self._list = QComboBox()
        self._list.setToolTip(
            "Pick a profile to show and edit. [Proven] profiles are within your proven limits; "
            "(at boot) marks the one the boot service applies."
        )
        self._list.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._list.setMinimumContentsLength(24)
        self._shown = -1  # the index the editor currently belongs to
        self._list.currentIndexChanged.connect(self._on_profile_chosen)
        prow.addWidget(self._list, 1)
        v.addLayout(prow)
        box_apply, row = _action_group("Apply")
        self._apply_btn = _btn(
            "Apply",
            "Apply the selected profile now: shows the planned steps, asks, then writes them. "
            "Unsaved edits are saved first (you are asked). Settings the profile does not set stay as they are.",
            self._apply,
            row,
        )
        self._try_btn = _btn(
            "Try now",
            "Apply the values in the editor to the chip now, without saving them to the profile file. "
            "Shows the planned steps and asks first.",
            self._try_now,
            row,
        )
        self._save_btn = _btn(
            "Save",
            "Save the editor values into the selected profile (nothing changes on the chip). A changed name "
            "renames the profile.",
            self._save,
            row,
        )
        row.addStretch()
        box_boot, row = _action_group("Boot")
        # The tab adds Use at boot, Stop at boot and the iGPU re-check here.
        self.boot_row = row  # the tab ends this row with its own stretch
        box_manage, row = _action_group("Manage")
        _btn("New", "Create a new profile from the editor values.", self._new, row)
        self._dup_btn = _btn("Duplicate", "Copy the selected profile to a new name.", self._duplicate, row)
        self._rename_btn = _btn(
            "Rename",
            "Rename the selected profile and its settings file. An existing name is refused, and so is the "
            "profile used at boot. Auto-switch rules follow the new name.",
            self._rename,
            row,
        )
        self._delete_btn = _btn(
            "Delete",
            "Move the selected profile and its settings file to the Trash (restorable). "
            "The profile used at boot cannot be deleted.",
            self._delete,
            row,
        )
        row.addStretch()
        box_files, row = _action_group("Files")
        self._import_btn = _btn(
            "Import",
            "Add a profile from a .zenwatt-profile.zip or a ZenSMU .toml. It is validated first, saved under a "
            "new name and never applied by itself.",
            self._import,
            row,
        )
        self._export_btn = _btn(
            "Export", "Write the selected profile and its settings file to one .zenwatt-profile.zip.", self._export, row
        )
        _btn("Open folder", f"Open {self._dir} in the file manager.", self._open_folder, row)
        row.addStretch()
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        for bx, r, c in ((box_apply, 0, 0), (box_boot, 0, 1), (box_manage, 1, 0), (box_files, 1, 1)):
            grid.addWidget(bx, r, c)
            grid.setColumnStretch(c, 1)
        v.addLayout(grid)
        self._style_actions()
        self._uniform_buttons()

        # The editor and auto-switch rules follow on the same page (the tab scrolls as a whole).
        v.addWidget(self._status_row())

        self._editor_box = QGroupBox(EDITOR_TITLE)
        self._editor_box.setToolTip(
            "Editing these values only changes the profile. Save stores them; Apply sends the profile "
            "to the chip (after saving any edits), Try now sends these values "
            "without saving. Not set leaves that setting on the chip "
            'as it is. The grey "now" labels show what the chip runs right now.'
        )
        ev = QVBoxLayout(self._editor_box)
        self._fields = QWidget()  # everything the user can edit; disabled for the built-in Stock
        fl = QVBoxLayout(self._fields)
        fl.setContentsMargins(0, 0, 0, 0)
        self._build_editor(fl)
        ev.addWidget(self._fields)
        v.addWidget(self._editor_box)

        v.addWidget(QLabel("Auto-switch"))
        self._auto = QCheckBox("Switch profiles automatically")
        self._auto.setToolTip(
            "Applies the matching proven profile when a listed program starts or stops, while ZenWatt is open."
        )
        self._auto.clicked.connect(self._toggle_auto)
        v.addWidget(self._auto)
        self._rules = QTableWidget(0, 2)
        self._rules.setProperty("copyable_keep_selection", True)
        self._rules.setHorizontalHeaderLabels(["Process pattern", "Profile"])
        self._rules.horizontalHeader().setStretchLastSection(True)
        self._rules.setColumnWidth(0, 220)
        fit_to_contents(self._rules, "power.auto_rules")
        v.addWidget(self._rules)
        drow = QHBoxLayout()
        drow.addWidget(QLabel("Default"))
        self._default = QComboBox()
        drow.addWidget(self._default, stretch=1)
        _btn("Add rule", "Add an empty rule row.", lambda: self._add_rule_row("", ""), drow)
        _btn("Remove rule", "Remove the selected rule row.", self._remove_rule, drow)
        _btn("Save rules", "Save the rules and default profile.", self._save_rules, drow)
        v.addLayout(drow)

    def _status_row(self) -> QLabel:
        self._status = QLabel("")
        self._status.setWordWrap(True)
        self._status.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        return self._status

    def _build_editor(self, ev: QVBoxLayout) -> None:
        self._now: dict[str, QLabel] = {}
        self._spins: dict[str, _OptSpin] = {}
        self._stock_rows: dict[str, _StockRow] = {}
        self._rows_w: dict[str, QWidget] = {}
        self._caps_of: dict[str, str] = {}
        main = QFormLayout()
        ev.addLayout(main)
        self._sections: dict[str, _Section] = {}
        for key, title in _SECTIONS:
            sec = _Section(title)
            self._sections[key] = sec
            ev.addWidget(sec)
        self._name = QLineEdit()
        self._name.setToolTip("Profile name (the file name). A changed name renames the profile on Save.")
        main.addRow("Name", self._name)
        for key, _attr, section, cap in _FIELDS:
            label, lo, hi, unit, tip = _SPEC[key]
            sp = _OptDoubleSpin(lo, hi, unit) if key in _DECIMAL_KEYS else _OptSpin(lo, hi, unit)
            tip = tip + _EXTRA_TIP.get(key, "") + " Not set leaves the chip's value alone."
            sp.setToolTip(tip)
            sp.setAccessibleDescription(tip)
            sp.setProperty("base_tip", tip)
            self._spins[key] = sp
            if key in ("stapm", "slow", "fast"):
                inner = limit_hint.with_hint(sp, key)  # red above this board's known ceiling
            elif key == "fmax":
                inner = limit_hint.with_fmax_hint(sp)
            else:
                inner = sp
            stock = _StockRow(inner, key, unit)
            self._stock_rows[key] = stock
            w = self._with_now(key, stock)
            self._rows_w[key] = w
            self._caps_of[key] = cap
            form = main if not section else self._sections[section].form
            form.addRow(_LABELS.get(key, label), w)
            if key == "ppt":
                self._flat = QCheckBox("Flat power")
                self._flat.setToolTip("Use the STAPM value for STAPM, slow and fast limits.")
                self._flat.toggled.connect(self._flat_changed)
                main.addRow("", self._flat)
        self._stapm, self._slow, self._fast, self._fmax = (self._spins[k] for k in ("stapm", "slow", "fast", "fmax"))

        # iGPU cap: Not set / Automatic / a clock.
        self._igpu_auto = QCheckBox("Automatic")
        self._igpu_auto.setToolTip(
            "Let the driver choose the iGPU clock (no cap). Counts as the card maximum when checking proof."
        )
        self._igpu_mhz = _OptSpin(IGPU_MIN_MHZ, IGPU_MAX_MHZ, " MHz")
        self._igpu_mhz.setToolTip("Maximum iGPU clock. Idle down-clocking still works. Not set leaves it alone.")
        self._igpu_auto.toggled.connect(lambda on: self._igpu_mhz.setEnabled(not on))
        # Red while the persistent iGPU startup cap would set this value back.
        igpu_row = limit_hint.with_igpu_hint(self._igpu_mhz)
        self._igpu_auto.toggled.connect(igpu_row.update_hint)
        self._igpu_stock = _StockRow(igpu_row, "igpu_clk", " MHz")
        ig = QHBoxLayout()
        ig.addWidget(self._igpu_auto)
        ig.addWidget(self._igpu_stock)
        ig.addWidget(self._now_label("igpu"))
        main.addRow("iGPU cap", ig)

        self._os_mode = QComboBox()
        self._os_mode.addItem(NOT_SET, None)
        for m in os_power_mode.MODES:
            self._os_mode.addItem(os_power_mode.LABELS[m], m)
        self._os_mode.setToolTip(os_power_mode.TIP)
        self._os_mode.setAccessibleDescription(os_power_mode.TIP)
        main.addRow("OS power mode", self._with_now("os_mode", self._os_mode))

        self._mode = QComboBox()
        self._mode.addItem(NOT_SET, None)
        for m in APU_MODES:
            self._mode.addItem(m, m)
        self._mode.setToolTip("Firmware policy bias: max performance or power saving.")
        self._sections["power"].form.addRow("Mode", self._with_now("mode", self._mode))

        self._cores = QComboBox()
        self._cores.addItem(NOT_SET, None)
        for mode in cpu_online.MODES:
            self._cores.addItem(cpu_online.MODE_LABELS[mode], mode)
        self._cores.setToolTip(
            "Switch CPU cores off while this profile is active. Helps some games; usually slower for AI. "
            "Undone by an all-cores profile or a reboot."
        )
        self._sections["cores"].form.addRow("Cores", self._with_now("cores", self._cores))

        self._cpu = QComboBox()
        self._gpu = QComboBox()
        self._cpu.setToolTip("The tuned CPU core offsets this profile applies (and keeps at boot).")
        self._gpu.setToolTip("The tuned iGPU offset this profile applies (and keeps at boot).")
        self._sections["co"].form.addRow("CPU result", self._cpu)
        self._sections["co"].form.addRow("iGPU result", self._gpu)
        self._build_core_rows()

    def _sysfs(self) -> Path:
        return self._cpu_sysfs or core_limits.SYS_CPU

    def _build_core_rows(self) -> None:
        """One row per core, each prefilled with that core's current limit."""
        sec = self._sections["core_limits"]
        sec.toggle.setToolTip(
            "A clock limit for one core (both of its threads). It only ever lowers a core: "
            "the lower of the all-core limit (Fmax) and this one applies."
        )
        self._core_spins: dict[int, QSpinBox] = {}
        threads = core_limits.core_threads(self._sysfs())
        if not threads:
            sec.form.addRow(QLabel("Per-core limits are not available: no CPU topology was found."))
            return
        floor = core_limits.floor_mhz(self._sysfs())
        self._core_max = core_limits.max_mhz(self._sysfs())
        for core, cpus in threads.items():
            sp = QSpinBox()
            # The floor is the lowest limit the driver takes as written: nothing below it is offered.
            sp.setRange(max(floor.get(core, core_limits.MIN_MHZ), core_limits.MIN_MHZ), core_limits.MAX_MHZ)
            sp.setSuffix(" MHz")
            where = f"CPUs {', '.join(map(str, cpus))}" if cpus else "offline now"
            tip = (
                f"Clock limit for core {core} ({where}). Starts at what this profile gives the core: its own "
                "limit, else the profile's Fmax, else the hardware maximum. Only a value you change is saved."
            )
            sp.setToolTip(tip)
            sp.setAccessibleDescription(tip)
            sp.setAccessibleName(f"Core {core} clock limit")
            sp.valueChanged.connect(lambda v, c=core: self._core_changed(c, v))
            self._core_spins[core] = sp
            sec.form.addRow(f"C{core}", self._with_now(f"core{core}", sp))
        row = QHBoxLayout()
        _btn(
            "Fill weak",
            "Lower the limit of the cores the chosen CPU tuning result did not prove (weak or failed) "
            "to the clock that result was proven at. Changes nothing without result data.",
            self._fill_core_from_results,
            row,
        )
        _btn(
            "Clear limits",
            "Remove every per-core limit from this profile; the boxes show the current limits again.",
            self._clear_core_limits,
            row,
        )
        row.addStretch()
        sec.form.addRow(row)

    def _core_changed(self, core: int, value: int) -> None:
        if not self._loading:
            self._core_edits[core] = value

    def _set_core_spin(self, core: int, value: int) -> None:
        sp = self._core_spins[core]
        sp.blockSignals(True)
        sp.setValue(value)
        sp.blockSignals(False)

    def refresh_core_now(self) -> dict[int, int | None]:
        """Show each core's current limit; {core: MHz or None}."""
        now = core_limits.now_mhz(self._sysfs()) if self._core_spins else {}
        for core in self._core_spins:
            v = now.get(core)
            self.set_now(**{f"core{core}": f"{v} MHz" if v else None})
        return now

    def _core_baseline(self, stored: dict[int, int] | None, fmax: float | None) -> dict[int, int | None]:
        """What the profile itself gives each core: its own limit, else its
        Fmax (all-core limit), else the hardware maximum."""
        hw = getattr(self, "_core_max", {})
        out: dict[int, int | None] = {}
        for core in self._core_spins:
            v = (stored or {}).get(core)
            if v is None and fmax is not None:
                v = int(fmax)
            out[core] = v if v is not None else hw.get(core)
        return out

    def _show_core_limits(self, stored: dict[int, int] | None, fmax: float | None = None) -> None:
        """Fill the boxes with the profile's baseline; the "now" labels show the live limits."""
        self.refresh_core_now()
        base = self._core_baseline(stored, fmax)
        for core, sp in self._core_spins.items():
            v = base.get(core)
            sp.setEnabled(v is not None)
            if v is not None:
                self._set_core_spin(core, v)
        self._core_edits.clear()
        self._core_cleared = False

    def _clear_core_limits(self) -> None:
        self.refresh_core_now()
        prof = self._from_editor()
        base = self._core_baseline(None, prof.fmax_mhz)
        self._core_cleared = True
        for core in self._core_spins:
            self._core_edits[core] = None
            if base.get(core) is not None:
                self._set_core_spin(core, base[core])  # type: ignore[arg-type]
        self._say("Per-core limits removed from the editor; Save to keep that")

    def _fill_core_from_results(self) -> None:
        chosen = self._cpu.currentData() or self._selected_result()
        prof = self._from_editor()
        base = self._core_baseline(prof.core_max_mhz, prof.fmax_mhz)
        out, msg = core_limits.fill_from_results(self._results, chosen, base)
        for core, mhz in out.items():
            self._set_core_spin(core, mhz)
            self._core_edits[core] = mhz
        self._say(msg)

    def _merge_core_edits(self, prof: wl.WorkloadProfile) -> None:
        """The profile's limits: those it holds, with the cores the user changed."""
        if not self._core_edits:
            return
        merged = dict(prof.core_max_mhz or {})
        if self._core_cleared:  # Clear limits drops what the file held, invalid or not
            prof.core_max_error = None
            merged = {}  # also limits of cores this PC does not have, which have no box here
        for core, mhz in self._core_edits.items():
            if mhz is None:
                merged.pop(core, None)
            else:
                merged[core] = mhz
        prof.core_max_mhz = merged or None

    def _flat_changed(self, on: bool) -> None:
        self._slow.setEnabled(not on)
        self._fast.setEnabled(not on)

    def _now_label(self, key: str) -> QLabel:
        lab = QLabel(NOW_UNKNOWN)
        lab.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        lab.setToolTip("What the chip is running right now (read-only).")
        self._now[key] = lab
        return lab

    def _with_now(self, key: str, widget: QWidget) -> QWidget:
        w = QWidget()
        row = QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(widget)
        row.addWidget(self._now_label(key))
        row.addStretch()
        return w

    def set_now(self, **values: str | None) -> None:
        """Show what the chip runs now; None (unreadable) shows "now ?"."""
        for key, text in values.items():
            lab = self._now.get(key)
            if lab is not None:
                lab.setText(f"now {text}" if text else NOW_UNKNOWN)

    def _show_remembered(self) -> None:
        """The values the firmware cannot report: what was applied this boot, if anything."""
        known, old = _load_remembered().get("apu", {}), _before_sleep("apu")
        for key in (*_UNREADABLE, "mode"):
            v = known.get(key)
            when = "set before sleep, may be reset" if key in old else "set this boot"
            if key == "mode":
                text = f"{v} ({when})" if v in APU_MODES else "not readable"
            elif isinstance(v, int | float) and not isinstance(v, bool):
                text = f"{v:g}{_SPEC[key][3]} ({when})"
            else:
                text = "not readable"
            self.set_now(**{key: text})

    def refresh_stock(self, fused: dict | None = None, igpu_max: float | None = None) -> None:
        """Stock and Max hints from the chip's factory values and the iGPU range."""
        for row in self._stock_rows.values():
            row.refresh(fused=fused)
        if igpu_max is not None:
            self._igpu_stock.refresh(max_v=igpu_max)

    def reload_defaults(self) -> None:
        """Re-read this PC's recorded defaults (after a clean boot reading was stored) and rebuild Stock."""
        defaults = board_defaults.load(self._defaults_base)
        if defaults == self._defaults:
            return
        self._defaults = defaults
        self._builtin = builtin.entry(builtin.stock_profile(defaults), self._dir)
        if self._list.count() and self._list.itemData(0, Qt.ItemDataRole.UserRole) == builtin.STOCK_KEY:
            self._list.setItemText(0, self._stock_text())  # the out-of-date label follows the values
        if self._is_stock():
            self._load_editor()

    def set_caps(self, caps: frozenset[str]) -> None:
        """Grey out fields this CPU cannot set (unknown capabilities: all stay on)."""
        for key, w in self._rows_w.items():
            w.setEnabled(not caps or self._caps_of[key] in caps)

    def switches_by_itself(self) -> bool:
        """Auto-switch is on: it applies profiles while the app is open."""
        return self._auto.isChecked()

    def set_pbo_details(self, text: str) -> None:
        self._sections["pbo"].toggle.setToolTip(text)

    def _say(self, msg: str) -> None:
        self._status.setText(msg)

    # --- loading ---------------------------------------------------------------

    def reload(self, select: str | None = None, keep_edits: bool = False) -> None:
        def work():
            rows = self._rows() if self._rows else None
            results = res.list_results(base=self._base, rows=rows)
            note = store.migrate(self._dir, self._base, results)
            if note is None and not self._notice_shown:
                note = store.migration_notice(self._base)
            entries = store.list_entries(self._dir)
            st = self._igpu.read()
            try:
                boot = limit_hint._read_igpu_boot()
            except Exception as e:  # a hint only
                log.info("iGPU startup cap status unreadable: %s", e)
                boot = None
            try:
                cs = cpu_online.current_state()
                cores = None
                if cs.present:
                    cores = "all cores" if cs.all_online else f"{len(cs.online)} of {len(cs.present)} CPUs on"
            except OSError:
                cores = None
            return results, entries, (st.range_max if st else None), boot, note, cores

        def done(out) -> None:
            self._results, self._entries, self._card_max, boot, note, cores = out
            if boot is not None:  # an unreadable status keeps the last one known
                limit_hint.set_igpu_boot(boot)
            self._notice_shown = True
            if note:
                self._say(note)
            self.set_now(cores=cores)
            self._fill_results()
            goto, self._goto = self._goto, None
            self._fill_profiles(goto or select, keep_editor=keep_edits and goto is None and self._has_unsaved())
            self._fill_auto()

        self._bg(work, done)

    def _visible_results(self) -> list[res.TuningResult]:
        return [r for r in self._results if self._show_hidden.isChecked() or not r.hidden]

    def _fill_results(self, *_: object) -> None:
        shown = self._visible_results()
        keep = self._res_combo.currentData()
        self._res_combo.clear()
        for r in shown:
            clock = f"{r.proven_clock:g} MHz" if r.proven_clock else ""
            name = r.name + (" (hidden)" if r.hidden else "") + (" (unproven)" if r.unproven else "")
            parts = [name, r.kind.upper(), clock, r.created[:10]]
            self._res_combo.addItem("  \u00b7  ".join(p for p in parts if p), r.id)
            tip = "\n".join([*r.history, r.unproven] if r.unproven else r.history) or r.tests
            self._res_combo.setItemData(self._res_combo.count() - 1, tip, Qt.ItemDataRole.ToolTipRole)
        i = self._res_combo.findData(keep)
        if i >= 0:
            self._res_combo.setCurrentIndex(i)
        for combo, kind in ((self._cpu, "cpu"), (self._gpu, "gpu")):
            keep = combo.currentData()
            combo.clear()
            combo.addItem(NOT_SET, None)
            for r in self._results:
                if r.kind == kind and (not r.hidden or r.id == keep):
                    combo.addItem(r.name, r.id)
            i = combo.findData(keep)
            combo.setCurrentIndex(max(i, 0))

    def _fill_profiles(self, select: str | None = None, keep_editor: bool = False) -> None:
        keep = select or self._current_name()
        boot = self._boot_source()
        self._list.blockSignals(True)
        self._list.clear()
        self._add_entry(
            self._stock_text(boot),
            builtin.STOCK_KEY,
            "Factory settings, built in and read-only. Stock settings need no proof.",
            Qt.GlobalColor.darkGreen,
        )
        for e in self._entries:
            at_boot = " (at boot)" if zenwatt_profile.same_file(boot, e.path) else ""
            if e.profile is None:
                self._add_entry(f"[Unreadable] {e.name}{at_boot}", e.name, e.error or "", Qt.GlobalColor.darkRed)
            else:
                st = wl.check(e.profile, self._results, self._card_max)
                self._add_entry(
                    f"[{st.label}] {e.name}{at_boot}",
                    e.name,
                    "Within proven limits" if st.proven else "\n".join(st.reasons),
                    Qt.GlobalColor.darkGreen if st.proven else Qt.GlobalColor.darkYellow,
                )
        i = self._list.findData(keep)
        if i < 0 and self._list.count():
            i = 1 if self._list.count() > 1 else 0  # the first user profile, if any
        self._list.setCurrentIndex(i)
        self._shown = self._list.currentIndex()
        self._list.blockSignals(False)
        if keep_editor and self._current_name() == keep:
            return  # same profile, edits not saved: leave the editor alone
        self._load_editor()

    def _add_entry(self, text: str, key: str, tip: str, colour) -> None:
        self._list.addItem(text, key)
        i = self._list.count() - 1
        self._list.setItemData(i, tip, Qt.ItemDataRole.ToolTipRole)
        self._list.setItemData(i, QBrush(colour), Qt.ItemDataRole.ForegroundRole)

    def _stock_text(self, boot: str | None = None) -> str:
        boot = boot if boot is not None else self._boot_source()
        at_boot = ""
        if zenwatt_profile.same_file(boot, self._builtin.path):
            current = builtin.is_current(builtin.for_boot(self._builtin.profile), self._dir, self._results)
            at_boot = " (at boot)" if current else " (at boot, out of date: press Use at boot again)"
        return f"[Proven] {builtin.label(e.name for e in self._entries)}{at_boot}"

    def _current_name(self) -> str | None:
        i = self._list.currentIndex()
        return self._list.itemData(i, Qt.ItemDataRole.UserRole) if i >= 0 else None

    def _entry(self, name: str | None = None) -> store.Entry | None:
        name = name if name is not None else self._current_name()
        if name == builtin.STOCK_KEY:
            return self._builtin
        return next((e for e in self._entries if e.name == name), None)

    def selected_path(self) -> Path | None:
        """The selected profile's TOML, or None (and a status line saying so)."""
        e = self._entry()
        if e is None:
            self._say("No profile selected")
            return None
        return e.path  # for Stock: where its files go once Use at boot or Export writes them

    def is_stock(self) -> bool:
        return self._is_stock()

    def stock_snapshot(self) -> wl.WorkloadProfile:
        """Stock as it is now (Apply, Export)."""
        return copy.deepcopy(self._builtin.profile)

    def stock_boot_snapshot(self) -> wl.WorkloadProfile:
        """Stock as the boot profile, no power writes; Use at boot validates, shows and writes this one object."""
        return builtin.for_boot(self._builtin.profile)

    def stock_files(self, into: Path | None = None, prof: wl.WorkloadProfile | None = None) -> Path | None:
        """Write the built-in Stock's files: beside the profiles folder, or into a scratch
        folder for a preview. None (and a status line) when they cannot be written."""
        try:
            return builtin.materialize(prof or self._builtin.profile, self._dir, self._results, self._target(), into)
        except (OSError, ValueError) as err:
            self._say(f"Stock could not be prepared: {err}")
            return None

    def stock_refusal(self) -> str | None:
        return builtin.refusal(self._builtin.profile, self._defaults)

    def select_path(self, path: str | Path | None) -> None:
        for i in range(self._list.count()):
            e = self._entry(self._list.itemData(i, Qt.ItemDataRole.UserRole))
            if e is not None and zenwatt_profile.same_file(path, e.path):
                self._list.setCurrentIndex(i)
                return

    def _selected_result(self) -> str | None:
        return self._res_combo.currentData()

    # --- results ---------------------------------------------------------------

    def _rename_result(self) -> None:
        rid = self._selected_result()
        r = res.find_result(self._results, rid) if rid else None
        if r is None or r.stock:
            self._say("Select a tuned result to rename")
            return
        name, ok = QInputDialog.getText(self, "Rename result", "Name", text=r.name)
        if ok and res.rename_result(rid, name, self._base):
            self.reload()

    def _toggle_hidden(self) -> None:
        rid = self._selected_result()
        r = res.find_result(self._results, rid) if rid else None
        if r is None or r.stock:
            self._say("Select a tuned result to hide or show")
            return
        res.set_hidden(rid, not r.hidden, self._base)
        self.reload()

    # --- editor ----------------------------------------------------------------

    def _load_editor(self) -> None:
        self._loading = True
        try:
            self._fill_editor()
        finally:
            self._loading = False
        self._dirty.clear()
        self._sync_read_only()

    def _set_current_quietly(self, index: int) -> None:
        self._list.blockSignals(True)
        try:
            self._list.setCurrentIndex(index)
        finally:
            self._list.blockSignals(False)
        self._shown = self._list.currentIndex()

    def _on_profile_chosen(self, cur: int) -> None:
        """Another profile was picked: unsaved edits of the one left are saved, dropped or kept first."""
        prev = self._shown
        if prev < 0 or cur < 0 or self._asking:
            self._shown = cur
            self._load_editor()
            return
        self._set_current_quietly(prev)  # the editor still belongs to prev
        if not self._ask_about_unsaved(self._goto_name(cur)):
            return  # stay on prev with the edits
        if self._list.currentIndex() == prev:  # not moved by a reload after a save
            self._set_current_quietly(cur)
            self._load_editor()

    def _goto_name(self, index: int) -> str | None:
        name = self._list.itemData(index, Qt.ItemDataRole.UserRole)
        return name if isinstance(name, str) else None

    def _ask_about_unsaved(self, goto: str | None = None) -> bool:
        """True when it is fine to leave the selected profile: nothing unsaved, saved, or dropped
        (the editor is then re-read from the file; nothing is written). False keeps the edits.
        After a save, `goto` is the profile to show next."""
        if not self._has_unsaved():
            return True
        name = self._name.text().strip() or self._current_name() or "This profile"
        self._asking = True
        try:
            choice = _confirm_unsaved(self, name)
            if choice == "discard":
                self._load_editor()
                return True
            if choice != "save":
                return False
            self._goto = goto
            if not self._save():  # the save error is on the status line
                self._goto = None
                return False
            return True
        finally:
            self._asking = False

    def confirm_close(self) -> bool:
        """The window is closing: False when the user chose to keep editing."""
        return self._ask_about_unsaved()

    def _is_stock(self) -> bool:
        return self._current_name() == builtin.STOCK_KEY

    def _sync_read_only(self) -> None:
        """The built-in Stock cannot be edited, saved, renamed or deleted."""
        stock = self._is_stock()
        self._fields.setEnabled(not stock)
        self._editor_box.setTitle(
            f"{EDITOR_TITLE} (Stock is read-only: Duplicate it to edit)" if stock else EDITOR_TITLE
        )
        for key, btn in (("save", self._save_btn), ("rename", self._rename_btn), ("delete", self._delete_btn)):
            self._tips.setdefault(key, btn.toolTip())
            btn.setEnabled(not stock)
            btn.setToolTip(builtin.READ_ONLY_TIP if stock else self._tips[key])

    def _fill_editor(self) -> None:
        e = self._entry()
        self._loaded = None
        if e is None:
            self._editing = None
            self._show_core_limits(None)
            return
        if e.profile is None:
            self._editing = None
            self._show_core_limits(None)  # no edits or values carried over from another profile
            self._say(f"{e.name} cannot be read: {e.error}")
            return
        p = e.profile
        stock = e.name == builtin.STOCK_KEY
        self._editing = None if stock else e.path
        self._show_core_limits(p.core_max_mhz, p.fmax_mhz)
        if p.core_max_error:
            self._say(p.core_max_error)
        if stock and (note := builtin.unknown_note(p, self._defaults)):
            self._say(note)
        self._name.setText(p.name)
        for combo, rid in ((self._cpu, p.cpu_result), (self._gpu, p.gpu_result)):
            i = combo.findData(rid)
            if i < 0:
                combo.addItem(f"(missing) {rid}", rid)
                i = combo.count() - 1
            combo.setCurrentIndex(i)
        self._file_co = (p.co_all, p.co_per_core, p.co_igpu)
        has_co = p.co_all is not None or bool(p.co_per_core)
        self._cpu.setItemText(0, FILE_CO if has_co else NOT_SET)
        self._gpu.setItemText(0, FILE_CO if p.co_igpu is not None else NOT_SET)
        for key, attr, _section, _cap in _FIELDS:
            sp = self._spins[key]
            v = getattr(p, attr)
            sp.set_opt(v)
            tip = sp.property("base_tip") or ""
            if v is not None and sp.opt() != v:
                tip += f" The file holds {v:g}; saving keeps it until you change this box."
            sp.setToolTip(tip)
        self._flat.setChecked(p.flat_power)
        self._flat_changed(p.flat_power)
        self._igpu_auto.setChecked(p.igpu_set and p.igpu_max_mhz is None)
        self._igpu_mhz.set_opt(p.igpu_max_mhz if p.igpu_set else None)
        self._igpu_mhz.setEnabled(not self._igpu_auto.isChecked())
        self._mode.setCurrentIndex(max(self._mode.findData(p.mode), 0))
        self._cores.setCurrentIndex(max(self._cores.findData(p.cores), 0))
        self._os_mode.setCurrentIndex(max(self._os_mode.findData(p.os_power_mode), 0))
        # The loaded profile: a field the user does not edit keeps its file value
        # (out of range, decimals, unknown modes ...).
        self._loaded = p

    def _track_edits(self) -> None:
        """Any user change of a box marks its field edited, even back to the shown value."""

        def mark(*attrs: str):
            return lambda *_a: None if self._loading else self._dirty.update(attrs)

        for key, attr, _section, _cap in _FIELDS:
            self._spins[key].valueChanged.connect(mark(attr))
        self._flat.toggled.connect(mark("flat_power", "slow_w", "fast_w"))
        self._igpu_auto.toggled.connect(mark("igpu_set", "igpu_max_mhz"))
        self._igpu_mhz.valueChanged.connect(mark("igpu_set", "igpu_max_mhz"))
        for combo, attr in (
            (self._mode, "mode"),
            (self._cores, "cores"),
            (self._os_mode, "os_power_mode"),
            (self._cpu, "cpu_result"),
            (self._gpu, "gpu_result"),
        ):
            combo.currentIndexChanged.connect(mark(attr))

    def _from_editor(self) -> wl.WorkloadProfile:
        """The editor's profile: edited fields from the boxes, every other field
        exactly as loaded from the file."""
        raw = self._raw_editor()
        loaded = getattr(self, "_loaded", None)
        if self._editing is None or loaded is None:
            raw.clock_limit_mhz = fmax_floor.stored_split(raw.fmax_mhz)[1]
            self._merge_core_edits(raw)
            return raw
        prof = copy.deepcopy(loaded)
        prof.name = raw.name
        dirty = set(self._dirty)
        if raw.flat_power and "stapm_w" in dirty:
            dirty |= {"slow_w", "fast_w"}
        for attr in dirty:
            setattr(prof, attr, getattr(raw, attr))
        if "fmax_mhz" in dirty:
            prof.clock_limit_mhz = fmax_floor.stored_split(prof.fmax_mhz)[1]
        self._merge_core_edits(prof)
        return prof

    def _raw_editor(self) -> wl.WorkloadProfile:
        auto = self._igpu_auto.isChecked()
        igpu = None if auto else self._igpu_mhz.opt()
        flat = self._flat.isChecked()
        prof = wl.WorkloadProfile(
            name=self._name.text().strip(),
            cpu_result=self._cpu.currentData(),
            gpu_result=self._gpu.currentData(),
            igpu_max_mhz=igpu,
            igpu_set=auto or igpu is not None,
            mode=self._mode.currentData(),
            flat_power=flat,
            cores=self._cores.currentData(),
            os_power_mode=self._os_mode.currentData(),
        )
        for key, attr, _section, _cap in _FIELDS:
            setattr(prof, attr, self._spins[key].opt())
        if flat:
            prof.slow_w = prof.fast_w = prof.stapm_w
        co_all, co_per_core, co_igpu = self._file_co
        if prof.cpu_result is None:
            prof.co_all, prof.co_per_core = co_all, co_per_core
        if prof.gpu_result is None:
            prof.co_igpu = co_igpu
        return prof

    def _target(self) -> dict | None:
        try:
            codename = self._zen.info().codename
        except Exception as e:  # a missing codename is filled in by a later save
            log.info("chip codename not read: %s", e)
            codename = ""
        return store.target_from(self._dir, codename if isinstance(codename, str) else "")

    def _save(self) -> bool:
        """Save the editor into the selected profile; True when it was saved."""
        if self._is_stock():
            self._say(builtin.READ_ONLY_TIP)
            return False
        prof = self._from_editor()
        if self._editing is not None and _has_comments(self._editing):
            ask = QMessageBox.question(
                self,
                "Save profile",
                f"{self._editing.name} has comments. Saving writes the file anew without them. Save?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ask != QMessageBox.StandardButton.Yes:
                return False
        try:
            if self._editing is None:
                path = store.create(self._dir, prof, self._results, self._target())
            else:
                path = store.save(self._editing, prof, self._results, self._target(), self._boot_source())
        except (OSError, ValueError) as e:
            self._say(str(e))
            return False
        msg = f"Saved {path.stem}"
        if self._editing is not None and path.stem != self._editing.stem:
            broken = store.load_autoswitch(self._dir).get("broken")
            if broken:
                msg += f". Auto-switch rules not updated: {broken}"
        if zenwatt_profile.same_file(self._boot_source(), path):
            msg += ". It is the profile used at boot: press Use at boot again to boot with the changes."
        self._say(msg)
        self.reload(path.stem)
        return True

    def _new(self) -> None:
        taken = {e.name for e in self._entries}
        n = 1
        while f"New profile {n}" in taken:
            n += 1
        p = self._from_editor()
        p.name = f"New profile {n}"
        try:
            path = store.create(self._dir, p, self._results, self._target())
        except (OSError, ValueError) as e:
            self._say(str(e))
            return
        self.reload(path.stem)

    # --- profile files -----------------------------------------------------------

    def _duplicate(self) -> None:
        if self._is_stock():
            self._duplicate_stock()
            return
        path = self.selected_path()
        if path is None:
            return
        ok, msg, new = zenwatt_profile.duplicate(path)
        self._say(msg)
        if ok and new is not None:
            self.reload(new.stem)

    def _duplicate_stock(self) -> None:
        """A normal profile with Stock's values, under "Stock copy", "Stock copy (2)" ... (never overwrites)."""
        prof = copy.deepcopy(self._builtin.profile)
        prof.name = f"{builtin.STOCK_NAME} copy"
        prof.factory = False  # a copy is an ordinary profile
        try:
            path = store.create(self._dir, prof, self._results, self._target())
        except (OSError, ValueError) as e:
            self._say(f"Could not duplicate: {e}")
            return
        self._say(f"Duplicated as {path.name}")
        self.reload(path.stem)

    def _rename(self) -> None:
        if self._is_stock():
            self._say(builtin.READ_ONLY_TIP)
            return
        path = self.selected_path()
        if path is None:
            return
        name, ok = QInputDialog.getText(self, "Rename profile", "New name:", text=path.stem)
        if not ok:
            return
        done, msg, new = zenwatt_profile.rename(path, name, self._boot_source())
        self._say(msg)
        if done and new is not None:
            warn = store.rename_references(self._dir, path.stem, new.stem)
            if warn:
                self._say(f"{msg}. {warn}")
            self.reload(new.stem)

    def _delete(self) -> None:
        if self._is_stock():
            self._say(builtin.READ_ONLY_TIP)
            return
        path = self.selected_path()
        if path is None:
            return
        if zenwatt_profile.same_file(self._boot_source(), path):
            self._say(f"{path.stem} is used at boot; set another boot profile first, then delete it")
            return
        names = ", ".join(p.name for p in zenwatt_profile.files(path))
        text = f"Move the profile {path.stem} to the Trash?\n\nFiles: {names}\n\nYou can restore them from the Trash."
        if QMessageBox.question(self, "Delete profile", text) != YES:
            return
        done, msg = zenwatt_profile.trash(path, self._boot_source())
        self._say(msg)
        if done:
            self.reload()

    def _export(self) -> None:
        path = self.selected_path()
        if path is None:
            return
        stock = self._is_stock()
        suggested = str(user_home() / zenwatt_profile.bundle_name(path))
        # The dialog asks before replacing an existing file.
        dest, _ = QFileDialog.getSaveFileName(
            self, "Export profile", suggested, "ZenWatt profile (*.zenwatt-profile.zip)"
        )
        if dest and stock:  # written only now the user has chosen a file, to a scratch folder
            with tempfile.TemporaryDirectory(prefix="zenwatt-stock-") as tmp:
                scratch = self.stock_files(Path(tmp))
                if scratch is not None:
                    self._say(zenwatt_profile.export_bundle(scratch, Path(dest), overwrite=True)[1])
        elif dest:
            self._say(zenwatt_profile.export_bundle(path, Path(dest), overwrite=True)[1])

    def _import(self) -> None:
        src, _ = QFileDialog.getOpenFileName(
            self,
            "Import profile",
            str(user_home()),
            "ZenWatt or ZenSMU profile (*.zenwatt-profile.zip *.zip *.toml)",
        )
        if not src:
            return
        ok, msg, dest = zenwatt_profile.import_profile(Path(src), self._dir, self._zen, self._allow_extreme())
        self._say(msg)
        if ok and dest is not None:
            self.reload(dest.stem)

    def _open_folder(self) -> None:
        with contextlib.suppress(OSError):
            mkdir_for_user(self._dir)
        self._say(zenwatt_profile.open_folder(self._dir)[1])

    # --- apply -----------------------------------------------------------------

    def _has_unsaved(self) -> bool:
        """The editor holds changes to the selected (non-Stock) profile that are not in its file."""
        loaded = getattr(self, "_loaded", None)
        if self._is_stock() or self._editing is None or loaded is None:
            return False
        return bool(self._dirty or self._core_edits or self._core_cleared or self._name.text().strip() != loaded.name)

    def _apply(self) -> None:
        if self._has_unsaved():
            name = self._name.text().strip() or self._current_name() or "This profile"
            if not _confirm_save_and_apply(self, name):
                log.info("apply: %s cancelled by user (unsaved changes)", name)
                return
            if not self._save():  # the save error is on the status line
                log.info("save & apply: %s not applied: save failed", name)
                return
            self._apply_selected("save & apply")
            return
        self._apply_selected("apply")

    def _apply_selected(self, origin: str) -> None:
        e = self._entry()
        if e is not None and e.profile is None:
            self._say(f"{e.name} cannot be read: {e.error}")
            return
        if self._is_stock() and (why := self.stock_refusal()):
            self._say(why)
            return
        self._apply_profile(e.profile if e else None, origin=origin)

    def _try_now(self) -> None:
        """Apply the editor values as they are, saved or not; nothing is written to the profile file."""
        if self._is_stock():  # the editor is read-only: these are Stock's own values
            if why := self.stock_refusal():
                self._say(why)
                return
            self._apply_profile(copy.deepcopy(self._builtin.profile), "try these values", "try now")
            return
        prof = self._from_editor()
        prof.name = prof.name or "These values"
        self._apply_profile(prof, "try these values", "try now")

    def _apply_profile(
        self, prof: wl.WorkloadProfile | None, what: str = "apply a profile", origin: str = "apply"
    ) -> None:
        if not access_dialog.ensure_access(self, what):
            return
        if prof is None or self._busy:
            return
        self._busy = True

        def work():
            if self._is_tuning():
                return None, None, None
            cur, card = wl.current_state(self._zen, self._igpu)
            return cur, card, wl.plan_apply(prof, self._results, cur, True, card, capper=self._capper())

        self._bg(work, lambda out: self._confirm_apply(prof, *out, origin=origin))

    def _confirm_apply(self, prof: wl.WorkloadProfile, cur, card, plan: wl.Plan | None, origin: str = "apply") -> None:
        if plan is None:
            self._busy = False
            self._say(RUN_ACTIVE)
            return
        if plan.refused:
            self._busy = False
            log.info("%s: %s refused: %s", origin, prof.name, plan.refused)
            self._say(f"Not applied: {plan.refused}")
            return
        if not plan.steps:
            self._busy = False
            self._say(f"{prof.name} sets nothing that differs from the chip; nothing to apply")
            return
        if self._clock_guard is not None:
            handled = self._clock_guard(
                lambda backed: self._apply_now(prof, cur, card, backed, origin),
                new_fmax=prof.fmax_mhz,
                new_igpu=prof.igpu_max_mhz if prof.igpu_set else None,
                cpu_result=prof.cpu_result,
            )
            if handled is not None:
                self._busy = False
                return
        steps = "\n".join(f"{i}. {s.label}" for i, s in enumerate(plan.steps, 1))
        if prof.factory and (left := builtin.left_note(prof)):
            steps += f"\n\nStock sets the factory values; {left}"
        unproven = not plan.proof.proven
        if unproven:
            text = (
                f"{prof.name} is UNPROVEN:\n- "
                + "\n- ".join(plan.proof.reasons)
                + "\n\nThese settings went beyond what was tested and can crash or corrupt data."
                + f"\n\nApply anyway?\n\nPlanned steps:\n{steps}"
            )
            title = "Apply unproven profile"
        else:
            text, title = f"Planned steps:\n{steps}\n\nApply {prof.name}?", "Apply profile"
        if QMessageBox.question(self, title, text) != YES:
            self._busy = False
            log.info("%s: %s cancelled by user", origin, prof.name)
            return
        extreme = self._allow_extreme()

        def run(confirm: bool):
            def work():
                return wl.apply(
                    prof,
                    self._zen,
                    self._igpu,
                    self._results,
                    allow_unproven=unproven,
                    allow_extreme=extreme,
                    confirm_extreme=confirm,
                    is_tuning=self._is_tuning,
                    current=cur,
                    card_max_mhz=card,
                    capper=self._capper(),
                    smu=self._smu(),
                )

            def done(rep) -> None:
                if rep.needs_extreme and not confirm and self._ask_extreme(prof, rep, origin):
                    run(True)
                    return
                self._busy = False
                if rep.needs_extreme:
                    self._say(f"{prof.name}: cancelled; nothing was changed")
                else:
                    self._after_apply(prof, rep, origin)

            self._bg(work, done)

        run(False)

    def _ask_extreme(self, prof: wl.WorkloadProfile, rep: wl.ApplyReport, origin: str) -> bool:
        """Values past ZenSMU's soft limits: one question, in plain words. False (logged) on cancel."""
        lines = "\n".join(f"- {words}" for _label, words in rep.needs_extreme)
        ask = " Your password will be asked." if rep.extreme_password else ""
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            "Values past the safe limits",
            f"These values go past the safe limits:\n{lines}\n\nApply anyway?{ask}",
            parent=self,
        )
        go = box.addButton("Apply anyway", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is go:
            return True
        log.info("%s: %s cancelled (values past the safe limits)", origin, prof.name)
        return False

    def _apply_now(
        self, prof: wl.WorkloadProfile, cur, card, backed: dict[int, int] | None, origin: str = "apply"
    ) -> bool:
        """Apply in this thread (the clock-raise path), with backed-off CPU
        offsets in place of the result's own when given."""
        results = self._results
        if backed is not None:
            offsets = {str(c): v for c, v in sorted(backed.items())}
            results = [replace(r, offsets=offsets) if r.id == prof.cpu_result else r for r in results]
        kw = {
            "allow_unproven": True,
            "allow_extreme": self._allow_extreme(),
            "is_tuning": self._is_tuning,
            "current": cur,
            "card_max_mhz": card,
            "capper": self._capper(),
            "smu": self._smu(),
        }
        rep = wl.apply(prof, self._zen, self._igpu, results, **kw)
        if rep.needs_extreme:
            if not self._ask_extreme(prof, rep, origin):
                self._say(f"{prof.name}: cancelled; nothing was changed")
                return False
            rep = wl.apply(prof, self._zen, self._igpu, results, confirm_extreme=True, **kw)
        self._after_apply(prof, rep, origin)
        return rep.ok

    def _after_apply(self, prof: wl.WorkloadProfile, rep: wl.ApplyReport, origin: str = "apply") -> None:
        _log_apply(origin, prof.name, rep)
        left = builtin.left_note(prof) if rep.ok and prof.factory else ""
        self._say(f"{rep.message}; {left}" if left else rep.message)
        if rep.ok:
            # The firmware cannot report these; remember them for this boot.
            values = {key: getattr(prof, attr) for attr, key in wl.APU_EXTRA if key in _UNREADABLE}
            values["mode"] = prof.mode
            _remember("apu", values)
            self._show_remembered()
        limit_hint.refresh_all()
        self.refresh_core_now()
        if not rep.ok:
            self.applied.emit()
            return
        said = self._status.text()

        def followed(note: str | None) -> None:
            if note:
                self._say(f"{said}; {note}")
            self.applied.emit()

        # The iGPU re-check follows what was applied (Try now pauses it).
        self._bg(lambda: igpu_boot.follow(prof.igpu_set, prof.igpu_max_mhz, trying=origin == "try now"), followed)

    # --- auto-switch -------------------------------------------------------------

    def _choices(self) -> list[tuple[str, str]]:
        """(stored value, shown text) for each readable profile; Stock is stored as its internal id."""
        # A user file literally named like the stored Stock value cannot be chosen: the value means Stock.
        user = [(e.name, e.name) for e in self._entries if e.profile is not None and e.name != builtin.STOCK_ID]
        return [(builtin.STOCK_ID, builtin.label(n for n, _ in user)), *user]

    def _fill_auto(self) -> None:
        if not self._at_note_shown and any(e.name == builtin.STOCK_ID for e in self._entries):
            self._at_note_shown = True
            self._say(
                f"A profile file is named {builtin.STOCK_ID}. In auto-switch rules that value means the built-in "
                "Stock; rename your file to use it in rules."
            )
        auto = store.load_autoswitch(self._dir)
        if auto.get("broken") and auto["broken"] not in self._status.text():
            self._say(f"Auto-switch is off: {auto['broken']}. Fix or remove the file; ZenWatt leaves it as it is.")
        self._auto.blockSignals(True)
        self._auto.setChecked(bool(auto.get("enabled")))
        self._auto.blockSignals(False)
        self._default.clear()
        self._default.addItem("", None)
        self._fill_names(self._default, auto.get("default") or None)
        self._rules.setRowCount(0)
        for r in auto.get("rules", []):
            self._add_rule_row(str(r.get("pattern", "")), str(r.get("profile", "")))
        self._sync_timer()

    def _add_rule_row(self, pattern: str, profile: str) -> None:
        i = self._rules.rowCount()
        self._rules.insertRow(i)
        self._rules.setItem(i, 0, QTableWidgetItem(pattern))
        combo = QComboBox()
        self._fill_names(combo, profile or None)
        self._rules.setCellWidget(i, 1, combo)

    def _fill_names(self, combo: QComboBox, current: str | None) -> None:
        """Profile names as choices; a name that is missing or unreadable is
        shown as "name (missing)" and kept as it is."""
        for name, text in self._choices():
            combo.addItem(text, name)
        if current is None:
            combo.setCurrentIndex(0)
            return
        i = combo.findData(current)
        if i < 0:
            combo.addItem(f"{current} (missing)", current)
            i = combo.count() - 1
            combo.setItemData(
                i, f"No readable profile named {current}; auto-switch never applies it.", Qt.ItemDataRole.ToolTipRole
            )
        combo.setCurrentIndex(i)

    def _remove_rule(self) -> None:
        r = self._rules.currentRow()
        if r >= 0:
            self._rules.removeRow(r)

    def _rules_from_table(self) -> list[dict]:
        out = []
        for i in range(self._rules.rowCount()):
            pat = self._rules.item(i, 0)
            combo = self._rules.cellWidget(i, 1)
            name = combo.currentData() if combo else None
            if pat and pat.text().strip() and name:
                out.append({"pattern": pat.text().strip(), "profile": name})
        return out

    def _save_rules(self) -> None:
        auto = store.load_autoswitch(self._dir)
        auto["rules"] = self._rules_from_table()
        auto["default"] = self._default.currentData() or None
        try:
            store.save_autoswitch(auto, self._dir)
        except (OSError, ValueError) as e:
            self._say(f"Rules not saved: {e}")
            return
        self._switcher = None
        self._say("Rules saved")

    def _toggle_auto(self, on: bool) -> None:
        if on:
            ask = QMessageBox.question(
                self,
                "Auto-switch",
                "Hardware settings will be changed automatically when a listed program starts or stops.\n"
                "Only proven profiles are applied, and never while tuning.\n\nTurn auto-switch on?",
            )
            if ask != YES:
                self._auto.setChecked(False)
                return
        auto = store.load_autoswitch(self._dir)
        auto["enabled"] = on
        try:
            store.save_autoswitch(auto, self._dir)
        except (OSError, ValueError) as e:
            self._say(f"Auto-switch not saved: {e}")
            self._auto.blockSignals(True)
            self._auto.setChecked(False)
            self._auto.blockSignals(False)
        self._sync_timer()

    def _sync_timer(self) -> None:
        if self._auto.isChecked():
            self._timer.start()
        else:
            self._timer.stop()
            self._switcher = None

    def _make_switcher(self) -> AutoSwitcher:
        auto = store.load_autoswitch(self._dir)

        def find(name: str) -> wl.WorkloadProfile | None:
            if name == builtin.STOCK_ID:
                return copy.deepcopy(self._builtin.profile)
            e = store.find(name, self._dir)
            return e.profile if e else None

        def is_proven(name: str) -> bool:
            p = find(name)
            return p is not None and wl.check(p, self._results, self._card_max).proven

        def apply_fn(name: str) -> bool:
            p = find(name)
            if p is None:
                return False
            cur, card = wl.current_state(self._zen, self._igpu)
            rep = wl.apply(
                p,
                self._zen,
                self._igpu,
                self._results,
                is_tuning=self._is_tuning,
                current=cur,
                card_max_mhz=card,
                capper=self._capper(),
                smu=self._smu(),
            )
            left = f"; {builtin.left_note(p)}" if rep.ok and p.factory and builtin.left_note(p) else ""
            if rep.ok and (note := igpu_boot.follow(p.igpu_set, p.igpu_max_mhz)):
                left += f"; {note}"
            _log_apply("auto-switch", p.name, rep)
            self._call.emit(lambda: self._say(f"Auto-switch: {rep.message}{left}"))
            return rep.ok

        def ready(name: str) -> bool:
            why = builtin.refusal(self._builtin.profile, self._defaults) if name == builtin.STOCK_ID else None
            if why is None:
                self._ready_said = None
            elif self._ready_said != name:  # once per wanted profile, like the switcher's own log
                self._ready_said = name
                self._call.emit(lambda: self._say(f"Auto-switch: {why}"))
            return why is None

        return AutoSwitcher(
            auto.get("rules", []), auto.get("default"), apply_fn, is_proven, self._is_tuning, ready=ready
        )

    def _poll_switch(self) -> None:
        if self._poll_busy or self._busy:
            return
        if self._switcher is None:
            self._switcher = self._make_switcher()
        self._poll_busy = True
        sw = self._switcher
        self._bg(sw.poll, lambda _out: setattr(self, "_poll_busy", False))
