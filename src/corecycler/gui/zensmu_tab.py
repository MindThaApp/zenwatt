"""ZenSMU tab: live APU power plus every ZenSMU setting, via the zensmu CLI.

Each section is gated by the capabilities ``zensmu info`` reports. Every write
asks zensmu for its own ``--dry-run`` plan first, shows it in the confirmation
dialog, and only then runs the real command.
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from corecycler import access
from corecycler import service as svc
from corecycler.access.leftovers import ZENSMU_UNITS, unit_on
from corecycler.config.paths import user_home
from corecycler.config.settings import load_settings
from corecycler.engine.execution import _suspended_seconds
from corecycler.engine.freq_cap import FreqCapper
from corecycler.gui import access_dialog
from corecycler.gui.style import theme
from corecycler.gui.widgets import limit_hint
from corecycler.gui.widgets.cpu_figures_box import CpuFiguresBox
from corecycler.gui.widgets.fit import page_layout
from corecycler.power import cpu_online, fmax_floor, os_power_mode, power_writes, stock_values, zenwatt_profile
from corecycler.power.boot_profile import (
    HELPER_TOO_OLD,
    BootProfile,
    BootProfileStatus,
    co_skip_note,
    summary_text,
)
from corecycler.power.igpu_boot import CARD_REFUSALS, BootStatus, IgpuBoot, enforced_text
from corecycler.power.igpu_clock import IgpuClock, IgpuClockState
from corecycler.power.limits_ranges import FMAX_MAX_MHZ, FMAX_MIN_MHZ, WATTS_MAX, WATTS_MIN
from corecycler.power.zensmu import (
    ACTIVE_PROFILE,
    PERSIST_ACTIONS,
    RESET_BASELINE,
    RESET_STOCK,
    ROLLBACK,
    SHAPER_BANDS,
    SHAPER_RESET,
    SHAPER_TIERS,
    PboInfo,
    PowerReading,
    ZenInfo,
    ZenSmu,
    profile_fmax,
    shaper_set_args,
)
from corecycler.profiles import board_defaults, store
from corecycler.smu.driver import clear_shadow_file, forget_shadow_file, mark_co_unknown
from corecycler.tuner.cores_before import CoresBefore, CoresReset, is_dry

if TYPE_CHECKING:
    from collections.abc import Callable

    from corecycler.smu.driver import RyzenSMU

log = logging.getLogger(__name__)

NOT_NOTED = (
    "ZenWatt could not save this choice (is the disk full?). After sleep, earlier core values or those of the boot "
    "profile may be set again, until you restart the PC."
)
UNKNOWN = "The core values set now cannot be read, so ZenWatt does not send them again after sleep."
_BOOT_NOTE = (
    "This applies at every boot. If the PC crashes while it starts, ZenSMU does not set these values at the next "
    "boot, until you clear its crash guard (zensmu profile clear-guard)."
)
_NOT_SUPPORTED = " (not supported on this CPU)"
_CO_READONLY_TIP = "Read-only. Set per-core values in the Curve Optimizer tab so automatic re-apply keeps them."
_CO_READBACK_NOTE = "Current values: unknown (read-back unsupported)"

# key, label, lo, hi, suffix, tooltip
_APU_FIELDS = (
    (
        "stapm",
        "STAPM",
        WATTS_MIN,
        WATTS_MAX,
        " W",
        "Long-term average power limit for the whole processor, its graphics included.",
    ),
    ("stapm_time", "STAPM time", 1, 3600, " s", "Window over which APU power averages down toward the STAPM limit."),
    ("slow", "Slow PPT", WATTS_MIN, WATTS_MAX, " W", "Medium-duration limit bridging the Fast burst and STAPM."),
    ("slow_time", "Slow PPT time", 1, 3600, " s", "Window governing Slow PPT averaging before it settles."),
    ("fast", "Fast PPT", WATTS_MIN, WATTS_MAX, " W", "Short-burst power ceiling for transient CPU and iGPU boost."),
    ("apu_slow", "APU Slow PPT", 1, 300, " W", "Slow PPT cap dedicated to the APU package."),
    ("tdc_soc", "SoC TDC", 1, 300, " A", "Sustained SoC current limit (memory controller and chip links)."),
    ("edc_soc", "SoC EDC", 1, 500, " A", "Peak transient VDDCR_SoC current ceiling."),
    ("apu_skin", "APU skin temp", 20, 120, " C", "APU skin temperature limit capping chassis surface heat."),
    (
        "dgpu_skin",
        "dGPU skin temp",
        20,
        120,
        " C",
        "Discrete/shared skin temperature target tracked by the APU policy.",
    ),
)
_PBO_FIELDS = (
    ("ppt", "PPT", 1, 600, " W", "Package power ceiling across cores, SoC and I/O.", "pbo_limits"),
    ("tdc", "TDC", 1, 600, " A", "Sustained VRM current ceiling.", "pbo_limits"),
    ("edc", "EDC", 1, 800, " A", "Peak transient VRM current ceiling.", "pbo_limits"),
    ("tctl", "Tctl max", 40, 115, " C", "Maximum junction temperature before throttling.", "pbo_limits"),
    ("scalar", "Scalar", 1, 10, "x", "How long the CPU may hold a high boost voltage (1x is stock).", "pbo_scalar"),
    ("fmax", "Fmax", FMAX_MIN_MHZ, FMAX_MAX_MHZ, " MHz", "Maximum boost clock ceiling.", "fmax_boost_limit"),
)


def _watts(v: float | None) -> str | None:
    return f"{round(v)} W" if v is not None else None


def _fmt_pair(now: float | None, limit: float | None) -> str:
    if now is None and limit is None:
        return "N/A"
    n = f"{now:.1f}" if now is not None else "?"
    lim = f"{limit:.0f}" if limit is not None else "?"
    return f"{n} / {lim} W"


_NOT_READABLE = "not readable"


def _remembered_path() -> Path:
    """Values set here that ZenSMU cannot read back, kept for the current boot."""
    return user_home() / ".local" / "share" / "corecycler" / "zensmu-set.json"


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def _load_remembered() -> dict:
    """{"apu": {...}, "pbo": {...}} set during this boot; empty for another boot or a bad file."""
    try:
        data = json.loads(_remembered_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not data.get("boot_id") or data.get("boot_id") != _boot_id():
        return {}
    return {k: v for k, v in data.items() if k in ("apu", "pbo") and isinstance(v, dict)}


def _set_at() -> dict[str, dict]:
    """Per group and key: how long the PC had slept in all when the value was set."""
    try:
        at = json.loads(_remembered_path().read_text(encoding="utf-8"))["asleep"]
        return {g: dict(v) for g, v in at.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _before_sleep(group: str) -> set[str]:
    """The remembered values set before the PC last slept: sleep may have reset them."""
    at, now = _set_at().get(group, {}), _suspended_seconds()
    return {
        k for k in _load_remembered().get(group, {}) if not isinstance(at.get(k), int | float) or now - at[k] > 1
    }


def _remember(group: str, values: dict) -> None:
    """Add values the firmware accepted; firmware resets them at reboot, so they are keyed by boot."""
    values = {k: v for k, v in values.items() if v is not None}
    if not values:
        return
    from corecycler.config.paths import atomic_write, mkdir_for_user

    data = _load_remembered()
    asleep = _set_at() if data else {}
    data.setdefault(group, {}).update(values)
    data["asleep"] = asleep
    asleep.setdefault(group, {}).update(dict.fromkeys(values, _suspended_seconds()))
    data["boot_id"] = _boot_id()
    path = _remembered_path()
    try:
        mkdir_for_user(path.parent)
        atomic_write(path, json.dumps(data, indent=2, sort_keys=True))
    except OSError as e:
        log.info("ZenSMU values not remembered: %s", e)


def _boot_cap_warning(boot: BootStatus) -> str:
    when = f"within {boot.check_minutes} min" if boot.check_minutes else "at the next boot or sleep"
    return (
        f"Warning: the boot profile's iGPU startup cap of {boot.mhz} MHz is enforced by systemd and sets "
        f"this back {when}. To keep a new value, save a profile and use it at boot."
    )


def _extras_text(extras: zenwatt_profile.Extras) -> str:
    cpu = extras.cpu_clock_limit_mhz
    igpu = extras.igpu_max_mhz
    return (
        (f"CPU clock limit {cpu} MHz" if cpu else "no CPU clock limit")
        + (
            ", iGPU startup cap unchanged"
            if not extras.igpu_set
            else (f", iGPU max clock {igpu} MHz" if igpu else ", iGPU clock automatic")
        )
        + (f", {len(extras.core_max_mhz)} per-core clock limit(s)" if extras.core_max_mhz else "")
    )


def _after_sleep_text(units: bool, per_core_co: bool) -> str:
    """What ZenWatt sets again after sleep with this boot profile, or ""."""
    if not units:
        return ""
    what = "the CPU clock limits" + (" and per-core Curve Optimizer" if per_core_co else "")
    return (
        f"After sleep, ZenWatt sets {what} from before the sleep again, "
        "also when you applied another profile since the start."
    )


def _not_at_boot_text(path: Path, extras: zenwatt_profile.Extras) -> str:
    """The settings of this profile that only Apply sets, or ""."""
    left = [f"OS power mode {os_power_mode.LABELS[extras.os_power_mode]}"] if extras.os_power_mode else []
    try:
        cores = json.loads(zenwatt_profile.sidecar_path(path).read_text(encoding="utf-8")).get("cores")
    except (OSError, ValueError):
        cores = None
    if cores in cpu_online.MODES and cores != "all":
        left.append(f"Cores {cpu_online.MODE_LABELS[cores]}")
    if not left:
        return ""
    return f"Not set at boot: {' and '.join(left)}. Only Apply sets {'it' if len(left) == 1 else 'them'}."


class _Spin(QDoubleSpinBox):
    """Spin box that only reports a value the user actually changed.

    With ``unset`` the minimum is an "unchanged" placeholder, so a field with
    no known current value is never sent.
    """

    def __init__(self, lo: float, hi: float, suffix: str = "", unset: bool = True) -> None:
        super().__init__()
        self.setDecimals(0)
        self._has_unset = unset
        self._dirty = False
        self._unset = lo
        self.setSuffix(suffix)
        self.set_bounds(lo, hi)
        self.valueChanged.connect(self._touch)

    def set_bounds(self, lo: float, hi: float) -> None:
        self._unset = lo - 1 if self._has_unset else lo
        self.blockSignals(True)
        self.setRange(self._unset, hi)
        if self._has_unset:
            self.setSpecialValueText(_NOT_READABLE)
            self.setValue(self._unset)
        self.blockSignals(False)
        self._dirty = False

    def _touch(self, _v: float) -> None:
        self._dirty = True

    def prefill(self, v: float) -> None:
        self.blockSignals(True)
        self.setValue(max(self._unset + (1 if self._has_unset else 0), min(self.maximum(), v)))
        self.blockSignals(False)
        self._dirty = False

    def sent(self) -> float | None:
        if not self._dirty or (self._has_unset and self.value() <= self._unset):
            return None
        return self.value()

    @property
    def editing(self) -> bool:
        """The user changed it and has not applied it yet."""
        return self._dirty

    def settle(self) -> None:
        """Applied: follow the live value again."""
        self._dirty = False


def _fill_button(label: str, spin: QAbstractSpinBox) -> QPushButton:
    btn = QPushButton(label)
    btn.setFlat(True)
    btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)  # as wide as its word
    btn.setEnabled(False)
    btn.clicked.connect(lambda: _fill(btn, spin))
    return btn


def _fill(btn: QPushButton, spin: QAbstractSpinBox) -> None:
    """Put the button's value in the box. Only the box changes; Apply still writes."""
    v = btn.property("fill_value")
    if v is not None:
        floor = spin.minimum() + 1 if getattr(spin, "_has_unset", False) else spin.minimum()
        spin.setValue(max(floor, min(spin.maximum(), v)))


def _set_fill(btn: QPushButton, spin: QAbstractSpinBox, what: str, value: float | None, unit: str) -> None:
    """Enable the button for a known value and explain it in the tooltip."""
    btn.setProperty("fill_value", value)
    btn.setEnabled(value is not None)
    if value is None:
        tip = f"The {what} value is not known for this chip yet."
    else:
        tip = f"Fill in the {what} value ({value:g}{unit}). Press Apply to set it."
        floor = spin.minimum() + 1 if getattr(spin, "_has_unset", False) else spin.minimum()
        if value < floor or value > spin.maximum():
            tip += f" It is outside this box's range ({floor:g} to {spin.maximum():g}) and is clamped."
    btn.setToolTip(tip)
    btn.setAccessibleDescription(tip)


class _StockRow(QWidget):
    """A box (or its hint row) with a small grey "Stock X · Max Y" label beside it."""

    def __init__(self, inner: QWidget, key: str, unit: str) -> None:
        super().__init__()
        self.fused: dict | None = None
        self.inner = inner
        self.key = key
        self.unit = unit
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(inner, 1)
        self.note = QLabel()
        self.note.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        self.note.setToolTip(
            "Stock: factory value the chip reports. "
            "Max: the highest value the board or chip reports. '?' means not known yet."
        )
        lay.addWidget(self.note)
        self.spin = getattr(inner, "spin", inner)
        self.stock_btn = _fill_button("Stock", self.spin)
        self.max_btn = _fill_button("Max", self.spin)
        lay.addWidget(self.stock_btn)
        lay.addWidget(self.max_btn)
        self.refresh()

    @property
    def hint(self) -> QLabel:
        return self.inner.hint

    def refresh(self, max_v: float | None = None, fused: dict | None = None) -> None:
        self.fused = fused if fused is not None else self.fused
        mx = max_v if max_v is not None else stock_values.maximum(self.key)
        st = stock_values.stock(self.key, self.fused)
        self.note.setText(stock_values.hint(st, mx, self.unit))
        _set_fill(self.stock_btn, self.spin, "factory", st, self.unit)
        _set_fill(self.max_btn, self.spin, "maximum", mx, self.unit)


class ZenSmuTab(QWidget):
    _sample = Signal(object)
    _slow = Signal(object)
    _caps_ready = Signal()
    cores_changed = Signal()  # the core values, or the record of a run's, may be others now

    def __init__(
        self,
        zen: ZenSmu | None = None,
        capabilities: frozenset[str] | None = None,
        igpu_clock: IgpuClock | None = None,
        igpu_boot: IgpuBoot | None = None,
        boot_profile: BootProfile | None = None,
        is_tuning: Callable[[], bool] | None = None,
        clock_guard: Callable[..., bool | None] | None = None,
        capper: FreqCapper | None = None,
        smu: Callable[[], RyzenSMU | None] | None = None,
    ) -> None:
        super().__init__()
        self._is_tuning = is_tuning
        self._smu = smu  # the app's own SMU driver: profiles send per-core CO through it
        # Holds an Fmax below the firmware floor as a Linux clock limit.
        self._capper = capper
        # Asked before a clock goes above the proven one (gui.clock_raise_dialog).
        self._clock_guard = clock_guard
        # The iGPU CO this tab last applied (None = unknown), for the panic record.
        self._igpu_clock = igpu_clock or IgpuClock()
        self._igpu_boot = igpu_boot or IgpuBoot()
        self._boot = BootStatus(False, None, 5)
        self._boot_profile = boot_profile or BootProfile()
        self._boot_prof = BootProfileStatus()
        self._last_reading: PowerReading | None = None
        self._last_pbo: PboInfo | None = None
        self._last_persist: dict | None = None
        self._fmax_held: int | None = None  # the Linux clock limit that stands for Fmax
        self._defaults_done = False
        power_writes.start_tracking()  # first start of this version: note the boot and the uptime
        self._zensmu_on: bool | None = None
        self._drift_off = False  # the user chose a value that differs from the startup one
        self._zen = zen or ZenSmu()
        self._polling = False
        self._slow_polling = False
        self._caps: frozenset[str] = frozenset()
        self._checking = False  # ZenSMU is still being asked what this CPU supports
        self._shown_boot_source: str | None = None
        self._setup_ui()
        self._sample.connect(self._on_sample)
        self._slow.connect(self._on_slow)
        self._caps_ready.connect(self._on_caps_ready)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        available = self._zen.available()
        if capabilities is not None:
            self._apply_caps(capabilities, ZenInfo(caps=capabilities))
        else:
            self._checking = available
            self._apply_caps(frozenset(), ZenInfo())
            if available:
                threading.Thread(target=self._load_caps, daemon=True).start()
        if available:
            self._timer.start(int(load_settings().poll_interval * 1000) or 2000)
            self._poll()

    def shutdown(self) -> None:
        """Stop the periodic telemetry timer before the window closes."""
        self._timer.stop()

    # --- UI -----------------------------------------------------------------

    def _group(self, title: str) -> tuple[QGroupBox, QVBoxLayout]:
        box = QGroupBox(title)
        box._base_title = title  # type: ignore[attr-defined]
        v = QVBoxLayout(box)
        self._body.addWidget(box)
        return box, v

    @staticmethod
    def _button(text: str, tip: str, slot: Callable[[], None], row: QHBoxLayout) -> QPushButton:
        b = QPushButton(text)
        b.setToolTip(tip)
        b.setAccessibleDescription(tip)
        b.clicked.connect(slot)
        row.addWidget(b)
        return b

    def _setup_ui(self) -> None:
        outer = page_layout(self, (4, 4, 4, 4))  # the whole tab is one scrolling page
        self._outer = outer
        self._missing = QLabel("ZenSMU is not installed (zensmu not found). Its controls are disabled.")
        self._missing.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        outer.addWidget(self._missing)
        summary = QHBoxLayout()
        self._boot_summary = QLabel("At boot: unknown")
        self._boot_summary.setWordWrap(True)
        summary.addWidget(self._boot_summary, stretch=1)
        self._igpu_check = QSpinBox()
        self._igpu_check.setRange(0, 1440)
        self._igpu_check.setValue(5)
        self._igpu_check.setPrefix("iGPU re-check ")
        self._igpu_check.setSuffix(" min")
        self._igpu_check.setSpecialValueText("iGPU re-check off")
        self._igpu_check.setToolTip(
            "How often the enforced iGPU cap (the applied profile's) is checked and put back if something reset it "
            "(corecycler-igpu-clock-check timer). 0 turns the check off. Saved by Use at boot."
        )
        self._igpu_check.setAccessibleName("iGPU re-check interval")
        summary.addWidget(self._igpu_check)
        self._summary_change_btn = self._button(
            "Change",
            "Go to Profiles, where the profile used at boot and the iGPU re-check are set.",
            self._goto_boot,
            summary,
        )
        self._summary_stop_btn = self._button(
            "Stop re-applying",
            "Turn off the periodic iGPU clock check (corecycler-igpu-clock-check timer). The startup cap is "
            "still applied at boot and after sleep.",
            self._stop_igpu_recheck,
            summary,
        )
        self._summary_stop_btn.setEnabled(False)
        outer.addLayout(summary)
        # Red while the live iGPU clock differs from the boot profile's startup cap.
        self._igpu_enforced_lbl = QLabel("")
        self._igpu_enforced_lbl.setWordWrap(True)
        self._igpu_enforced_lbl.setToolTip(
            "At boot, the boot profile sets the iGPU clock limit. Applying a profile, also by auto-switch, replaces it "
            "until the next restart: Automatic removes the limit, Not set leaves it as it is. The limit is set again "
            "after sleep, and by a timed re-check (corecycler-igpu-clock-check) when the clock has changed. Try now "
            "pauses that re-check until your next Apply."
        )
        outer.addWidget(self._igpu_enforced_lbl)
        self._live_igpu: int | None = None
        # The text beside every iGPU box and above follows the spin box as it changes.
        self._igpu_check.valueChanged.connect(lambda _v: self._show_igpu_enforced(self._live_igpu))

        self._body = outer
        self._body_start = outer.count()  # the profile panel goes first below the summary

        self._groups: dict[str, QGroupBox] = {}
        self._build_workload_profiles()
        self._build_live()
        self._build_figures()
        self._build_co()
        self._build_shaper()
        self._build_persist()
        self._build_undo()
        self._build_panic_shortcut()
        self._body.addStretch()

        bottom = QHBoxLayout()
        self._extreme = QCheckBox("Allow extreme values")
        self._extreme.setToolTip(
            "Allow values beyond ZenSMU's safe limits. While checked, every change asks for the admin password. "
            "STAPM, Slow and Fast above 100 W are allowed even when this is off."
        )
        bottom.addWidget(self._extreme)
        self._status = QLabel("")
        self._status.setWordWrap(True)
        bottom.addWidget(self._status, stretch=1)
        outer.addLayout(bottom)

    def _build_panic_shortcut(self) -> None:
        from corecycler.panic_shortcut import PanicSudoers, unsafe_rule

        box = QGroupBox("Panic shortcut")
        v = QVBoxLayout(box)
        self._panic_sudoers = PanicSudoers()
        self._panic_chk = QCheckBox("Allow the panic command without a password")
        self._panic_chk.setToolTip(
            "Adds /etc/sudoers.d/corecycler-panic so a keyboard shortcut can run the panic\n"
            "command (every undervolt and clock cap to stock) through sudo -n."
        )
        self._panic_chk.setChecked(self._panic_sudoers.installed())
        self._panic_chk.toggled.connect(self._toggle_panic_shortcut)
        v.addWidget(self._panic_chk)
        if warning := unsafe_rule(self._panic_sudoers):
            self._panic_warning = QLabel(warning)
            self._panic_warning.setWordWrap(True)
            self._panic_warning.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            v.addWidget(self._panic_warning)
        self._body.addWidget(box)

    def _toggle_panic_shortcut(self, checked: bool) -> None:
        from corecycler import panic_shortcut as ps

        def revert() -> None:
            self._panic_chk.blockSignals(True)
            self._panic_chk.setChecked(not checked)
            self._panic_chk.blockSignals(False)

        if not checked:
            ok, msg = self._panic_sudoers.remove()
            self._say(msg)
            if not ok:
                revert()
            elif hasattr(self, "_panic_warning"):
                self._panic_warning.hide()
            return
        user = ps.invoking_user()
        cmd = " ".join(ps.panic_command())
        if found := ps.changeable_path(ps.panic_command()[0]):
            revert()
            self._say(ps.refusal(found))
            return
        text = (
            f"This adds /etc/sudoers.d/corecycler-panic, which lets the user {user} run exactly this "
            f"command as root without a password:\n\n{cmd}\n\nNothing else is allowed. "
            "The file is checked with visudo before it is put in place."
        )
        if QMessageBox.question(self, "Panic shortcut", text + "\n\nAdd it?") != QMessageBox.StandardButton.Yes:
            revert()
            return
        ok, msg = self._panic_sudoers.install(user)
        if not ok:
            revert()
            self._say(msg)
            return
        self._say(msg)
        QMessageBox.information(self, "Panic shortcut", ps.shortcut_help())

    def _build_workload_profiles(self) -> None:
        from corecycler.gui.profiles_panel import ProfilesPanel, equalize

        self._profile_dir = store.default_dir()
        self._workload_panel = ProfilesPanel(
            self._zen,
            self._igpu_clock,
            is_tuning=self._is_tuning,
            clock_guard=self._clock_guard,
            directory=self._profile_dir,
            boot_source=self._boot_source,
            allow_extreme=lambda: self._extreme.isChecked(),
            capper=self._clock_capper,
            smu=self._smu,
        )
        self._groups["profiles"] = self._workload_panel
        self._workload_panel.applied.connect(self._after_profile_apply)
        row = self._workload_panel.boot_row
        self._prof_boot_btn = self._button(
            "Use at boot",
            "Apply the selected profile at every boot: makes it ZenSMU's active profile "
            "(/etc/zensmu/active.toml), sets the iGPU startup cap and the CPU clock limit from it. Replaces "
            "any startup cap or boot profile set before.",
            self._use_at_boot,
            row,
        )
        self._prof_noboot_btn = self._button(
            "Stop at boot",
            "Apply nothing at boot: disables ZenSMU's boot services, the iGPU startup cap and the service that sets "
            "CPU clock limits and Curve Optimizer values. The profile files stay.",
            self._stop_at_boot,
            row,
        )
        equalize(row)
        row.addStretch()
        self._outer.insertWidget(self._body_start, self._workload_panel)

    def _after_profile_apply(self) -> None:
        """A profile went to the chip: read back what it runs now."""
        self._drift_off = self._boot.enabled
        self._figures.settings_changed()
        self._poll()
        self._refresh_slow()

    def _build_live(self) -> None:
        live, v = self._group("Live power")
        self._groups["live"] = live
        form = QFormLayout()
        v.addLayout(form)
        self._lbl = {}
        for key, title in (("stapm", "STAPM"), ("fast", "Fast PPT"), ("slow", "Slow PPT"), ("tctl", "Tctl")):
            lab = QLabel("N/A")
            self._lbl[key] = lab
            form.addRow(title, lab)
        self._os_mode = QComboBox()
        for m in os_power_mode.MODES:
            self._os_mode.addItem(os_power_mode.LABELS[m], m)
        self._os_mode.setCurrentIndex(-1)
        self._os_mode.setToolTip(os_power_mode.TIP)
        self._os_mode.setAccessibleDescription(os_power_mode.TIP)
        self._os_mode.setEnabled(os_power_mode.available())
        self._os_mode.activated.connect(self._apply_os_mode)
        form.addRow("OS power mode", self._os_mode)

    def _build_figures(self) -> None:
        self._figures = CpuFiguresBox(self._zen)
        self._figures.read.connect(self._show_read_pbo)
        self._body.addWidget(self._figures)

    def _show_read_pbo(self, pbo: PboInfo) -> None:
        """A full reading also fills the profile editor's "now" and factory values. It is only
        shown: this PC's defaults are never recorded from it."""
        self._show_pbo_now(pbo)
        if pbo.fmax_mhz is not None and not self._fmax_held:
            self._workload_panel.set_now(fmax=f"{round(pbo.fmax_mhz)} MHz")
        self._workload_panel.set_pbo_details(_describe_pbo(pbo, self._fmax_held))

    def _show_pbo_now(self, pbo: PboInfo) -> None:
        def num(v: float | None, unit: str) -> str | None:
            return f"{v:g}{unit}" if v is not None else None

        self._workload_panel.set_now(
            ppt=num(pbo.ppt_w, " W"),
            tdc=num(pbo.tdc_a, " A"),
            edc=num(pbo.edc_a, " A"),
            tctl=num(pbo.tctl_c, " C"),
            scalar=num(pbo.scalar, "x"),
        )
        if pbo.fused:
            self._workload_panel.refresh_stock(fused=pbo.fused)

    def _apply_os_mode(self, _index: int = 0) -> None:
        mode = self._os_mode.currentData()
        if mode is not None:
            self._say(os_power_mode.set_mode(mode)[1])
            self._show_os_mode(os_power_mode.get())

    def _show_os_mode(self, mode: str | None) -> None:
        if mode is None or self._os_mode.view().isVisible():
            return
        self._os_mode.setCurrentIndex(max(self._os_mode.findData(mode), 0))

    def _build_co(self) -> None:
        box, v = self._group("Curve Optimizer (via ZenSMU)")
        self._groups["co"] = box
        box.setToolTip(_CO_READONLY_TIP)
        self._co_note = QLabel(_CO_READBACK_NOTE)
        self._co_note.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        v.addWidget(self._co_note)
        row = QHBoxLayout()
        self._co_check_btn = self._button(
            "Check undervolt is applied",
            "Briefly loads one core and compares power and clock at 0 and at the test value. "
            "Takes about a minute; refuses while tuning runs.",
            self._open_co_check,
            row,
        )
        row.addStretch()
        v.addLayout(row)

    def _open_co_check(self) -> None:
        from corecycler.gui.co_effect_dialog import CoEffectDialog

        CoEffectDialog(self).exec()
        self.cores_changed.emit()  # it may have ended without putting the values back

    def _show_igpu_clock(self, st: IgpuClockState | None, heal: bool = False) -> None:
        """Show the live iGPU clock in the profile editor; with ``heal``, put a
        drifted boot startup cap back (what the systemd re-check would do)."""
        if st is None:
            self._show_igpu_enforced(None)
            self._workload_panel.set_now(igpu=None)
            return
        want = self._boot.target  # None: the re-check holds automatic
        manual_off = st.level != "manual" or st.od_max != want
        drifted = st.level != "auto" if self._boot.auto else manual_off
        if (
            heal
            and self._boot.enabled
            and self._boot.check_minutes
            and not self._boot.paused
            and (want is not None or self._boot.auto)
            and not self._drift_off
            and drifted
        ):
            was = st.od_max
            done, msg = self._igpu_clock.reset() if want is None else self._igpu_clock.set_max(want)
            log.warning("iGPU clock drifted (mode %s, %s MHz): %s", st.level, was, msg)
            goal = "automatic" if want is None else f"{want} MHz"
            if done:
                self._say(f"The iGPU clock drifted to {was} MHz; the enforced {goal} was put back")
                st = self._igpu_clock.read() or st
            else:
                self._say(f"The iGPU clock drifted to {was} MHz; putting {goal} back failed: {msg}")
        self._workload_panel.refresh_stock(igpu_max=st.range_max)
        self._show_igpu_enforced(st.od_max if st.level == "manual" else None)
        self._workload_panel.set_now(igpu="automatic" if st.level != "manual" else f"{st.od_max} MHz")

    def _shown_boot(self) -> BootStatus:
        """The installed cap with the re-check interval shown in the spin box."""
        b = self._boot
        return b._replace(check_minutes=self._igpu_check.value()) if b.enabled else b

    def _show_igpu_enforced(self, live_mhz: int | None) -> None:
        self._live_igpu = live_mhz
        shown = self._shown_boot()
        text, conflict = enforced_text(shown, live_mhz)
        if shown.check_minutes != self._boot.check_minutes:
            text += " (re-check interval not saved yet: Use at boot saves it)"
        self._igpu_enforced_lbl.setText(text)
        self._igpu_enforced_lbl.setStyleSheet(f"color: {theme.COLOR_FAIL}; font-weight: bold;" if conflict else "")
        limit_hint.set_igpu_boot(shown)

    def _show_igpu_boot(self, boot: BootStatus | None) -> None:
        if boot is not None:
            self._boot = boot
            if boot.enabled and not self._igpu_check.hasFocus():
                self._igpu_check.setValue(boot.check_minutes)
        self._show_boot_summary()

    def _show_boot_summary(self) -> None:
        note = co_skip_note(self._boot_prof, self._last_persist)
        units = self._boot_prof.name is not None and self._boot_profile.has_units()
        prof = self._boot_prof if units else self._boot_prof._replace(cpu_mhz=None, core_mhz=None, core_co=None)
        self._boot_summary.setText(summary_text(prof, self._boot, self._zensmu_on, note))
        again = _after_sleep_text(units, bool(self._boot_prof.core_co))
        self._boot_summary.setToolTip(
            "What ZenWatt applies at every boot. It all comes from the profile used at boot (Profiles > Use at boot). "
            + (again + " " if again else "")
            + "The iGPU re-check is the corecycler-igpu-clock-check timer."
        )
        self._summary_stop_btn.setEnabled(bool(self._boot.enabled and self._boot.check_minutes))

    def _goto_boot(self) -> None:
        if self._boot_prof.source:
            self._workload_panel.select_path(self._boot_prof.source)
        self._prof_boot_btn.setFocus()

    @staticmethod
    def reset_target() -> bool:
        """Stop at boot would end settings that outlive ZenWatt: ZenSMU's own boot service."""
        return access.detect().ready and any(unit_on(u, subprocess.run) for u in ZENSMU_UNITS)

    def show_stop_at_boot(self) -> None:
        self.page_scroll.ensureWidgetVisible(self._prof_noboot_btn)
        self._prof_noboot_btn.setFocus()

    def _stop_igpu_recheck(self) -> None:
        if not access_dialog.ensure_access(self, "change a boot service"):
            return
        boot = self._boot
        if not boot.enabled or boot.mhz is None or not boot.check_minutes:
            return
        text = (
            f"Stop checking the iGPU clock every {boot.check_minutes} min?\n\n"
            f"The {boot.mhz} MHz startup cap is still applied at boot and after sleep. "
            "Writes /etc/corecycler/igpu-clock.conf and turns off the corecycler-igpu-clock-check timer."
        )
        if QMessageBox.question(self, "Stop re-applying", text) != QMessageBox.StandardButton.Yes:
            return
        ok, msg = self._igpu_boot.enable(boot.mhz, 0)
        self._say(msg)
        if msg in CARD_REFUSALS:
            access_dialog.offer_update(self, "Stop re-applying", msg, "change a boot service")
        if ok:
            self._boot = boot._replace(check_minutes=0)
            self._igpu_check.setValue(0)
        self._show_boot_summary()
        self._show_igpu_clock(self._igpu_clock.read())

    def _guarded(self, apply: Callable[[], bool], **raised) -> bool:
        """Run ``apply``, first asking about a clock above the proven one."""
        if self._clock_guard is not None:
            handled = self._clock_guard(lambda _backed: apply(), **raised)
            if handled is not None:
                return handled
        return apply()

    def _build_shaper(self) -> None:
        box, v = self._group("Curve Shaper")
        self._groups["shaper"] = box
        row = QHBoxLayout()
        self._sh_all = _Spin(-50, 50)
        self._sh_all.setToolTip("Uniform margin across all 5 frequency tiers and 3 temperature bands.")
        row.addWidget(QLabel("All tiers"))
        row.addWidget(self._sh_all)
        self._sh_all_btn = self._button(
            "Apply all", "Apply the uniform margin to every tier.", self._apply_shaper_all, row
        )
        row.addStretch()
        v.addLayout(row)
        row2 = QHBoxLayout()
        self._sh_tier = QComboBox()
        self._sh_tier.addItems(SHAPER_TIERS)
        row2.addWidget(self._sh_tier)
        self._sh_band: dict[str, _Spin] = {}
        for band in SHAPER_BANDS:
            sp = _Spin(-50, 50)
            self._sh_band[band] = sp
            sp.setToolTip(f"Margin for the {band} temperature band of the chosen tier (Apply tier writes it).")
            row2.addWidget(QLabel(band))
            row2.addWidget(sp)
        self._sh_tier_btn = self._button(
            "Apply tier", "Apply margins for one frequency tier.", self._apply_shaper_tier, row2
        )
        self._sh_reset_btn = self._button("Reset", "Reset every tier to 0 (shaper reset).", self._reset_shaper, row2)
        row2.addStretch()
        v.addLayout(row2)
        note = QLabel(
            "These margins reset when the PC sleeps or restarts, unless ZenSMU's boot service sets them again."
        )
        note.setWordWrap(True)
        note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        note.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        v.addWidget(note)

    def _build_persist(self) -> None:
        box, v = self._group("Persistence")
        self._groups["persist"] = box
        box.setToolTip("ZenSMU's own boot service. Choose what applies at boot under Profiles > Use at boot.")
        self._persist_view = QLabel("Status: unknown")
        self._persist_view.setWordWrap(True)
        v.addWidget(self._persist_view)
        row = QHBoxLayout()
        self._persist_btns: dict[str, QPushButton] = {}
        tips = {
            "enable": "Enable zensmu-apply.service so the saved profile applies at boot.",
            "disable": "Disable zensmu-apply.service (and the enforce service).",
            "enforce-enable": "Enable the watchdog that restores limits overwritten by the firmware.",
            "enforce-disable": "Disable the enforce watchdog.",
        }
        labels = {
            "enable": "Enable",
            "disable": "Disable",
            "enforce-enable": "Enforce on",
            "enforce-disable": "Enforce off",
        }
        for action in labels:
            self._persist_btns[action] = self._button(
                labels[action], tips[action], lambda _checked=False, a=action: self._persist(a), row
            )
        row.addStretch()
        v.addLayout(row)

    def _build_undo(self) -> None:
        box, v = self._group("Undo")
        self._groups["undo"] = box
        row = QHBoxLayout()
        self._rollback_btn = self._button(
            "Rollback", "Restore the state from before the last change made through ZenSMU.", self._rollback, row
        )
        self._reset_btn = self._button(
            "Reset to boot", "Restore the boot-time baseline snapshot.", self._reset_boot, row
        )
        self._stock_btn = self._button(
            "Reset to stock",
            "Revert CO/Shaper to 0, scalar to 1x and limits to fused factory defaults.",
            self._reset_stock,
            row,
        )
        row.addStretch()
        v.addLayout(row)

    # --- capability gating -----------------------------------------------------

    def _load_caps(self) -> None:
        self._zen.capabilities()
        with contextlib.suppress(RuntimeError):
            self._caps_ready.emit()

    def _on_caps_ready(self) -> None:
        self._checking = False
        self._apply_caps(self._zen.capabilities(), self._zen.info())

    def _apply_caps(self, caps: frozenset[str], info: ZenInfo) -> None:
        ok = self._zen.available()
        self._caps = caps
        self._missing.setVisible(not ok)
        if not ok:  # the slow readings need ZenSMU; what ZenWatt itself sets at boot does not
            self._boot_prof = self._boot_profile.status()
            self._show_igpu_boot(self._igpu_boot.status())

        def gate(key: str, supported: bool) -> None:
            box = self._groups[key]
            box.setEnabled(ok and supported)
            base = box._base_title  # type: ignore[attr-defined]
            box.setTitle(base if (supported or not ok) else base + _NOT_SUPPORTED)
            # A feature this CPU lacks is hidden rather than shown greyed out.
            box.setVisible(supported or not ok)

        gate("live", True)
        self._figures.set_cpu(caps, bool(info.codename), self._checking)
        self._workload_panel.set_caps(caps)
        gate("co", "curve_optimizer_write" in caps)
        read_ok = "curve_optimizer_read" in caps
        self._co_note.setText("" if read_ok else _CO_READBACK_NOTE)
        self._co_note.setVisible(not read_ok)
        self._set_co_bounds(info)
        gate("shaper", "curve_shaper" in caps)
        # Persistence and undo work for whatever the CPU supports.
        any_cap = bool(caps)
        gate("persist", any_cap)
        gate("undo", any_cap)
        self._extreme.setEnabled(ok)
        if ok:
            self._refresh_slow()

    def _set_co_bounds(self, info: ZenInfo) -> None:
        lo, hi = info.co_min, info.co_max
        for sp in (self._sh_all, *self._sh_band.values()):
            sp.set_bounds(lo, hi)

    # --- async reads -----------------------------------------------------------

    def _poll(self) -> None:
        if self._polling:
            return
        self._polling = True

        def work() -> None:
            reading = self._zen.telemetry()
            with contextlib.suppress(RuntimeError):  # tab already deleted
                self._sample.emit(reading)

        threading.Thread(target=work, daemon=True).start()

    def _refresh_slow(self) -> None:
        if self._slow_polling or not self._zen.available():
            return
        self._slow_polling = True
        pbo_caps = bool(self._caps & {"pbo_limits", "pbo_scalar", "fmax_boost_limit"})

        def work() -> None:
            data = {
                "pbo": self._zen.pbo_get() if pbo_caps else None,
                "fmax_limit": fmax_floor.limit_mhz(self._clock_capper()),
                "cpu_at_max": fmax_floor.at_hardware_max(),
                "persist": self._zen.persist_status(),
                "igpu_clock": self._igpu_clock.read(),
                "igpu_boot": self._igpu_boot.status(),
                "os_power_mode": os_power_mode.get(),
                "boot_profile": self._boot_profile.status(),
            }
            with contextlib.suppress(RuntimeError):
                self._slow.emit(data)

        threading.Thread(target=work, daemon=True).start()

    def _on_sample(self, reading: PowerReading | None) -> None:
        self._polling = False
        self._last_reading = reading
        self._maybe_record_defaults()
        if reading is None:
            for lab in self._lbl.values():
                lab.setText("N/A")
            self._workload_panel.set_now(stapm=None, slow=None, fast=None, apu_slow=None)
            return
        self._lbl["stapm"].setText(_fmt_pair(reading.stapm_w, reading.stapm_limit_w))
        self._lbl["fast"].setText(_fmt_pair(reading.fast_w, reading.fast_limit_w))
        self._lbl["slow"].setText(_fmt_pair(reading.slow_w, reading.slow_limit_w))
        self._lbl["tctl"].setText(f"{reading.tctl_c:.1f} C" if reading.tctl_c is not None else "N/A")
        self._workload_panel.set_now(
            stapm=_watts(reading.stapm_limit_w),
            slow=_watts(reading.slow_limit_w),
            fast=_watts(reading.fast_limit_w),
            apu_slow=_watts(reading.apu_slow_limit_w),
        )

    def _on_slow(self, data: dict) -> None:
        self._slow_polling = False
        self._show_igpu_boot(data.get("igpu_boot"))
        self._show_igpu_clock(data.get("igpu_clock"), heal=True)
        self._show_os_mode(data.get("os_power_mode"))
        pbo: PboInfo | None = data.get("pbo")
        # A Linux clock limit holds Fmax when the SMU sits at the floor; that limit is the clock in force.
        limit = self._fmax_held = data.get("fmax_limit")
        fmax = limit if limit is not None else (pbo.fmax_mhz if pbo is not None else None)
        # With the SMU Fmax unreadable and no Linux clock limit in force, the CPUs run unlimited.
        fmax_text = "no limit" if data.get("cpu_at_max") else None
        if fmax is not None:
            fmax_text = f"{round(fmax)} MHz"
        mode = data.get("os_power_mode")
        self._workload_panel.set_now(fmax=fmax_text, os_mode=os_power_mode.LABELS.get(mode) if mode else None)

        # Not readable now: what an earlier Read all showed may have changed since.
        self._show_pbo_now(pbo or PboInfo())
        self._last_pbo = pbo
        self._last_persist = data.get("persist")
        self._workload_panel.set_pbo_details(_describe_pbo(pbo, data.get("fmax_limit")))
        self._persist_view.setText(_describe_persist(data.get("persist")))
        persist = data.get("persist")
        self._zensmu_on = persist.get("service_enabled") if isinstance(persist, dict) else None
        if isinstance(data.get("boot_profile"), BootProfileStatus):
            self._boot_prof = data["boot_profile"]
        self._show_boot_summary()
        if self._boot_prof.source != self._shown_boot_source:
            # Mark the profile used at boot in the list.
            self._shown_boot_source = self._boot_prof.source
            self._workload_panel.reload(self._workload_panel._current_name())
        self._maybe_record_defaults()

    def _maybe_record_defaults(self) -> None:
        """Record this PC's firmware defaults from the first clean reading of this boot (once)."""
        if self._defaults_done or self._last_reading is None or self._last_pbo is None:
            return
        why = board_defaults.record_if_clean(
            self._last_reading,
            self._last_pbo,
            self._last_persist,
            self._boot_prof.source,
            remembered=bool(_load_remembered()),
        )
        if why == "the power limits could not be read":
            return  # try again with the next reading
        self._defaults_done = True
        if why is None:
            log.info("this PC's default power limits recorded")
            self._workload_panel.reload_defaults()
        else:
            log.info("this PC's default power limits not recorded: %s", why)

    # --- write flow ------------------------------------------------------------

    def _say(self, msg: str) -> None:
        self._status.setText(msg)

    def _run_confirmed(
        self,
        title: str,
        args: list[str],
        extra: str = "",
        refresh_telemetry: bool = True,
        cores: Callable[[], str] | None = None,
    ) -> bool:
        """Preview with zensmu --dry-run, confirm with the user, then write. ``cores``: the write
        changes the core values; called after it, before anything else can set them, for a text to add."""
        if not access_dialog.ensure_access(self, "change hardware settings"):
            return False
        extreme = self._extreme.isChecked()
        ok, plan = self._zen.run_write(args, allow_extreme=extreme, preview=True)
        if not ok:
            self._say(plan)
            return False
        text = (extra + "\n\n" if extra else "") + "Planned operations:\n" + plan
        answer = QMessageBox.question(self, title, text)
        if answer != QMessageBox.StandardButton.Yes:
            return False
        lock = None
        if cores is not None:
            lock, why = svc.lock_for_a_write()
            if why:
                self._say(f"Nothing was changed. {why}")
                return False
        try:
            ok, msg = self._zen.run_write(args, allow_extreme=extreme)
            note = cores() if ok and cores is not None and not is_dry(self._zen) else ""
        finally:
            if lock is not None:
                lock.unlock()
        self._say(" ".join(x for x in (msg or ("Done" if ok else "Failed"), note) if x))
        if ok:
            if refresh_telemetry:
                self._figures.settings_changed()
                self._poll()
            self._refresh_slow()
        if cores is not None:
            self.cores_changed.emit()
        return ok

    def _clock_capper(self) -> FreqCapper:
        if self._capper is None:
            self._capper = FreqCapper()
        return self._capper

    def _lift_fmax_limit(self, reset: bool) -> None:
        """A reset lifts the Linux clock limit; a rollback or profile apply
        lifts it when the live Fmax no longer stands for it."""
        capper = self._clock_capper()
        ok = fmax_floor.lift(capper) if reset else fmax_floor.sync(self._zen, capper)
        if not ok:
            self._say("The Linux clock limit could not be lifted; it is retried at the next start")
        self._refresh_slow()

    def _apply_shaper_all(self) -> None:
        v = self._sh_all.sent()
        if v is None:
            self._say("Nothing changed")
            return
        self._run_confirmed("Apply Curve Shaper", shaper_set_args(all_margin=int(v)))

    def _apply_shaper_tier(self) -> None:
        temps = {b: int(v) for b, sp in self._sh_band.items() if (v := sp.sent()) is not None}
        if not temps:
            self._say("Nothing changed")
            return
        args = shaper_set_args(freq=self._sh_tier.currentText(), temps=temps)
        self._run_confirmed("Apply Curve Shaper", args)

    def _reset_shaper(self) -> None:
        self._run_confirmed("Reset Curve Shaper", SHAPER_RESET)

    # --- profiles --------------------------------------------------------------

    def _validate_profile(self, path: Path | None = None) -> bool:
        path = path or self._workload_panel.selected_path()
        if path is None:
            return False
        ok, msg = self._zen.profile_check("validate", path, self._extreme.isChecked())
        if not ok and "target" in msg:
            msg += " (Save the profile while ZenSMU runs to add this CPU's target.)"
        self._say(msg)
        return ok

    # --- boot profile ----------------------------------------------------------

    def _use_at_boot(self) -> None:
        panel = self._workload_panel
        if not panel.is_stock():
            self._use_at_boot_from(panel.selected_path(), None)
            return
        # The built-in Stock has no file: check it from a scratch copy, and write its real
        # files only once the user has confirmed.
        stock = panel.stock_boot_snapshot()  # one Stock for the check, the dialog and the real files
        with tempfile.TemporaryDirectory(prefix="zenwatt-stock-") as tmp:
            scratch = panel.stock_files(Path(tmp), stock)
            if scratch is not None:
                self._use_at_boot_from(scratch, (panel, stock))

    def _use_at_boot_from(self, path: Path | None, stock_panel: tuple | None) -> None:
        if path is None or not self._validate_profile(path):
            return
        extras, err = zenwatt_profile.load_sidecar(path)
        if err:
            self._say(f"Not set: {err}")
            return
        smu = self._smu() if self._smu is not None else None
        co, co_err = zenwatt_profile.boot_co(path, smu, allow_extreme=True)  # the safe limit is asked about below
        if co_err:
            self._say(f"Not set: {co_err}")
            return
        extreme = self._extreme.isChecked()
        past = zenwatt_profile.co_past_safe(co)
        if past and not extreme:
            ask = QMessageBox.question(
                self,
                "Values past the safe limits",
                f"These values go past the safe limits:\n- {past}\n\nUse at boot anyway? "
                "The administrator password will be asked.",
            )
            if ask != QMessageBox.StandardButton.Yes:
                self._say("Not set: values past the safe limits")
                return
        with tempfile.TemporaryDirectory(prefix="zenwatt-boot-") as tmp:
            # Per-core CO the app's own driver applies at boot stays out of ZenSMU's profile.
            zen_path = zenwatt_profile.zensmu_boot_copy(path, Path(tmp)) if co else path
            preview = ["persist", "save", "--from", str(zen_path), "--enable"]
            ok, plan = self._zen.run_write(preview, allow_extreme=extreme, preview=True)
        if not ok:
            self._say(plan)
            return
        text = f"Use {path.stem} at every boot?\n\n"
        if extras is None:
            text += (
                "Warning: this profile has no ZenWatt settings file, so it sets no CPU clock limit and "
                "leaves the iGPU startup cap as it is.\n\n"
            )
        else:
            text += f"From its ZenWatt settings: {_extras_text(extras)}, set at every boot.\n\n"
            if not_set := _not_at_boot_text(path, extras):
                text += not_set + "\n\n"
        if co:
            text += (
                f"Its per-core Curve Optimizer ({len(co)} cores) is applied at boot by this app's "
                "own SMU driver, not by ZenSMU.\n\n"
            )
        if stock_panel is not None:
            text += (
                "Stock at boot makes no power writes: this PC's firmware default stays in force. "
                "It resets only the clock limit, Curve Optimizer and iGPU cap.\n\n"
            )
        if self._boot_prof.name and self._boot_prof.name != path.stem:
            text += f"Replaces the boot profile {self._boot_prof.name}.\n\n"
        clocks = extras is not None and (extras.cpu_clock_limit_mhz is not None or bool(extras.core_max_mhz))
        if again := _after_sleep_text(clocks or bool(co) or zenwatt_profile.sets_cpu_co(path), bool(co)):
            text += again + "\n\n"
        igpu_conf = " /etc/corecycler/igpu-clock.conf," if extras is not None and extras.igpu_set else ""
        text += (
            f"Writes /etc/zensmu/active.toml, /etc/corecycler/boot-profile.conf,{igpu_conf} "
            "and ZenWatt systemd services.\n\n" + _BOOT_NOTE + "\n\nPlanned operations:\n" + plan
        )
        new_fmax = profile_fmax(path)
        if extras is not None and extras.cpu_clock_limit_mhz is not None:
            new_fmax = extras.cpu_clock_limit_mhz

        def write() -> bool:
            nonlocal path
            if QMessageBox.question(self, "Use at boot", text) != QMessageBox.StandardButton.Yes:
                return False
            if stock_panel is not None:  # confirmed: now the real files, once
                real = stock_panel[0].stock_files(None, stock_panel[1])
                if real is None:
                    return False
                path = real
            try:
                from corecycler.service_install import current_spec

                spec = current_spec()
            except Exception as e:
                self._say(f"Not set: cannot find this app's Python for the boot service ({e})")
                return False
            keep = self._igpu_check.value()
            res = zenwatt_profile.set_boot(
                path,
                lambda src=None: self._zen.run_write(
                    ["persist", "save", "--from", str(src or path), "--enable"], allow_extreme=extreme
                ),
                self._igpu_boot,
                self._boot_profile,
                spec,
                keep,
                smu=smu,
                allow_extreme=past is not None,
            )
            if res.failed and res.failed[1] in (HELPER_TOO_OLD, *CARD_REFUSALS):
                self._say(res.failed[1])
                access_dialog.offer_update(self, "Use at boot", res.failed[1], "use this profile at boot")
                return False
            self._say(res.message())
            self._boot = self._igpu_boot.status()
            self._drift_off = False
            self._refresh_slow()
            if res.needs_access:
                left = "The earlier boot settings could not be put back with the hardware access that is installed."
                access_dialog.offer_update(self, "Use at boot", left, "use a profile at boot")
            return res.ok

        self._guarded(write, new_fmax=new_fmax, new_igpu=extras.igpu_max_mhz if extras else None)

    def _stop_at_boot(self) -> None:
        if not access_dialog.ensure_access(self, "change boot services"):
            return
        text = (
            "Apply nothing at boot?\n\nThis turns off everything ZenWatt and ZenSMU set at boot: power settings, the "
            "iGPU clock limit, CPU clock limits and Curve Optimizer values. Your profiles and the settings in force "
            "now stay.\n\nAutomatic profile switching and Continue automatically after a crash have their own "
            "switches and stay as they are."
        )
        if QMessageBox.question(self, "Stop at boot", text) != QMessageBox.StandardButton.Yes:
            return
        ok, text = zenwatt_profile.stop_boot(self._zen, self._igpu_boot, self._boot_profile)
        if self._workload_panel.switches_by_itself():
            text += "\nSwitch profiles automatically is still on: it applies its profile when ZenWatt is open."
        self._say(text)
        self._boot, self._boot_prof = self._igpu_boot.status(), self._boot_profile.status()
        if ok:
            self._zensmu_on = False
        elif not self._zen.available():  # its own status cannot be read any more
            self._zensmu_on = unit_on(ZENSMU_UNITS[0], subprocess.run)
        self._show_boot_summary()
        if not ok:
            QMessageBox.warning(self, "Stop at boot", text)
        self._refresh_slow()

    def _boot_source(self) -> str | None:
        return self._boot_prof.source

    # --- persistence and undo --------------------------------------------------

    def _persist(self, action: str) -> None:
        args = list(PERSIST_ACTIONS[action])
        fmax = profile_fmax(ACTIVE_PROFILE) if action == "enable" else None
        self._guarded(
            lambda: self._run_confirmed(f"Persistence: {action}", args, _BOOT_NOTE, refresh_telemetry=False),
            new_fmax=fmax,
        )

    def _rollback(self) -> None:
        text = (
            "Restores the state from before the last change made through ZenSMU. This can also replace core values "
            "that were set since then on another page."
        )
        if self._run_confirmed("Rollback", ROLLBACK, text, cores=self._cores_rolled_back):
            self._lift_fmax_limit(reset=False)

    def _reset_boot(self) -> None:
        text = "Restores the boot-time snapshot."
        if self._run_confirmed("Reset to boot baseline", RESET_BASELINE, text, cores=self._cores_at_boot_values):
            self._lift_fmax_limit(reset=True)

    def _reset_stock(self) -> None:
        text = "Reverts CO, Shaper, scalar, PBO and APU limits to factory."
        if self._run_confirmed("Reset to stock", RESET_STOCK, text, cores=self._cores_at_stock):
            self._lift_fmax_limit(reset=True)

    def _cores_at_stock(self) -> str:
        """The user's own choice now: nothing from before is sent or offered again."""
        CoresReset().keep()
        gone, note = (True, "") if clear_shadow_file() else self._forget()
        if gone and not CoresBefore().zeroed():
            return NOT_NOTED
        return note

    def _cores_at_boot_values(self) -> str:
        CoresReset().keep()
        now, note = self._note_live()
        if now is not None and not CoresBefore().zeroed(now=now):
            return NOT_NOTED
        return note

    def _cores_rolled_back(self) -> str:
        """The state from before the last change can hold what a killed run tested."""
        CoresReset().bring_back()
        _, note = self._note_live()
        if note == UNKNOWN and not CoresBefore().unknown():
            return NOT_NOTED
        return note

    def _note_live(self) -> tuple[dict[int, int] | None, str]:
        """ZenSMU set the cores: note what they hold ({}: it cannot be read; None: the old
        values could not be removed either), and what to say about it."""
        smu = self._smu() if self._smu is not None else None
        if smu is not None and smu.trust_writes is not True and not is_dry(smu):
            noted = smu.recorded_co()
            boot = self._boot_profile.status().core_co or {}
            cores = sorted(set(smu.known_core_ids) or (noted or {}).keys() | CoresBefore().cores() | boot.keys())
            live = smu.get_co_offsets(cores) if cores else {}
            if all(type(v) is int for v in live.values()):
                now = {**(noted or {}), **live}
                if live or noted is not None:
                    smu.remember_co(now, live)
                    if smu.recorded_co() != now:
                        return live, NOT_NOTED
                return live, ""
        gone, note = self._forget()
        return {} if gone else None, note or UNKNOWN

    def _forget(self) -> tuple[bool, str]:
        """(the noted values are gone, what to say): nothing from before is sent after sleep."""
        smu = self._smu() if self._smu is not None else None
        if smu is not None:
            smu.forget_values()
        if mark_co_unknown():
            return True, ""
        gone = forget_shadow_file()  # then only the boot profile's values are left to be sent
        return gone, "" if gone and not self._boot_profile.status().core_co else NOT_NOTED

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)


def _describe_pbo(pbo: PboInfo | None, fmax_limit: int | None = None) -> str:
    if pbo is None:
        return "PBO state: unknown"

    def f(v: float | None, unit: str) -> str:
        return f"{v:g}{unit}" if v is not None else "?"

    lines = [
        f"Active: PPT {f(pbo.ppt_w, ' W')}, TDC {f(pbo.tdc_a, ' A')}, EDC {f(pbo.edc_a, ' A')}, "
        f"Tctl {f(pbo.tctl_c, ' C')}; scalar {f(pbo.scalar, 'x')}, Fmax {f(pbo.fmax_mhz, ' MHz')}"
        + (f" (firmware floor) + Linux clock limit {fmax_limit} MHz" if fmax_limit else "")
    ]
    if pbo.fused:
        lines.append("Fused: " + ", ".join(f"{k} {v}" for k, v in pbo.fused.items() if v is not None))
    if pbo.core_scores:
        ranked = ", ".join(f"C{s[0]}#{s[1]}" for s in pbo.core_scores if isinstance(s, list) and len(s) == 2)
        lines.append("Core ranking: " + ranked)
    return "\n".join(lines)


def _describe_persist(st: dict | None) -> str:
    if not st:
        return "Status: unknown"
    prof = "present" if st.get("active_profile_exists") else "none"
    return (
        f"Active profile: {prof}; apply service: {st.get('service_state', '?')}; "
        f"enforce service: {st.get('enforce_service_state', '?')}; "
        f"boot guard tripped: {'yes' if st.get('boot_guard_tripped') else 'no'}"
    )
