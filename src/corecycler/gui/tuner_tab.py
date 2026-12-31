"""Auto-Tuner tab — automated PBO Curve Optimizer search UI."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from corecycler import service as svc
from corecycler.engine.backends.base import FFTPreset, StressMode
from corecycler.engine.sequence import MIX_ROTATION, MIX_WORKLOAD_IDS, MIX_WORKLOAD_TOOL
from corecycler.gui import access_dialog, core_limits_prompt, start_guard
from corecycler.gui.stop_temp import (
    STOP_TEMP_LABEL,
    STOP_TEMP_MAX_C,
    STOP_TEMP_MIN_C,
    STOP_TEMP_TOOLTIP,
    STOP_WARNING_TEXT,
    TCTL_TOOLTIP,
    read_tctl_max,
    save_stop_temp,
    stop_below_tctl,
    stop_temp_bus,
    tctl_text,
)
from corecycler.gui.style import PHASE_TO_GRID, button_qss, phase_label, status_label, theme
from corecycler.gui.tool_prompt import ensure_tool
from corecycler.gui.widgets import limit_hint
from corecycler.gui.widgets.columns import resizable_columns, valid_widths
from corecycler.gui.widgets.core_tiles import CoreTileData, CoreTileGrid
from corecycler.gui.widgets.fit import clear_section_cap, fit_to_contents, page_layout
from corecycler.gui.widgets.folded_table import FoldedTable
from corecycler.history.db import RESUMABLE_STATUSES
from corecycler.history.timefmt import format_local
from corecycler.power import cpu_online
from corecycler.power.limits_ranges import (
    FMAX_MAX_MHZ,
    FMAX_MIN_MHZ,
    WATTS_MAX,
    WATTS_MIN,
)
from corecycler.service_install import HELPER_TOO_OLD, TunerService, current_spec
from corecycler.smu.driver import CO_RESETS
from corecycler.tuner import persistence as tp
from corecycler.tuner import retest as rt
from corecycler.tuner.config import DEFAULT_FREQUENCY_STEPS, TunerConfig
from corecycler.tuner.cores_before import CoresBefore
from corecycler.tuner.engine import TunerEngine, _rebooted_since
from corecycler.tuner.estimate import confirm_seconds, estimate_seconds, format_duration, format_estimate
from corecycler.tuner.session_limits import LimitsBefore
from corecycler.tuner.state import TunerPhase

if TYPE_CHECKING:
    from collections.abc import Callable

    from corecycler.engine.backends.base import StressBackend
    from corecycler.engine.topology import CPUTopology
    from corecycler.history.db import HistoryDB
    from corecycler.smu.driver import RyzenSMU

log = logging.getLogger(__name__)

_PHASE_TO_GRID = PHASE_TO_GRID

ACTIVE_STATUSES = ("running", "validating", "hunting")


def parse_clock_steps(text: str) -> list[int]:
    """Clock steps from "100, 80, 60": de-duplicated, order kept. A bad token yields [0],
    which TunerConfig.validate() rejects, so the start is refused with a clear message."""
    steps: list[int] = []
    for tok in text.replace(";", ",").replace(" ", ",").split(","):
        if not tok:
            continue
        try:
            pct = int(tok)
        except ValueError:
            return [0]
        if pct not in steps:
            steps.append(pct)
    return steps or [0]


def _mix_label(wid: str) -> str:
    if wid.startswith("mprime-"):
        return f"mprime {wid[7:].upper()} small FFT"
    return wid.replace("-", " ", 1) if wid.startswith("stress-ng-") else wid


def _tool_installed(tool: str) -> bool:
    from corecycler.engine.backends import get_backend

    try:
        return get_backend(tool).is_available()
    except KeyError:
        return False


MANUAL_LIMITS = "(manual)"


class _PopupRefreshCombo(QComboBox):
    """A combo box that refreshes its items each time its list opens."""

    def __init__(self, refresh: Callable[[], None]) -> None:
        super().__init__()
        self._refresh = refresh

    def showPopup(self) -> None:
        self._refresh()
        super().showPopup()


class _LeaveSpin(QSpinBox):
    """0 means "keep what is in force"; otherwise a value in [lo, hi].

    ``fill`` puts the value in force into the box as a real value; a refresh
    replaces it only while the user has not changed it. With nothing readable
    the box shows "Leave" (or another word such as "Automatic"). Stepping up
    from that starts at ``lo``, stepping down from ``lo`` goes back to it, and
    a typed value below ``lo`` is raised to it.
    """

    def __init__(self, lo: int, hi: int, suffix: str, step: int) -> None:
        super().__init__()
        self._lo = lo
        self._unit = suffix
        self._current: int | None = None
        self._auto = False  # the shown value was filled in, not chosen
        self._filling = False
        self.setRange(0, hi)
        self.setSingleStep(step)
        self.setSuffix(suffix)
        self.setSpecialValueText("Leave")
        self.editingFinished.connect(self._raise_to_min)

    def show_current(self, value: float | None, none_text: str = "Leave") -> None:
        """Fill in the value in force, unless the user has chosen one."""
        self._current = None if value is None else round(value)
        self.setSpecialValueText(none_text)
        if self.value() != 0 and not self._auto:
            return  # the user's own choice stays
        self._filling = True
        try:
            self.setValue(0 if self._current is None else max(self._lo, min(self.maximum(), self._current)))
        finally:
            self._filling = False
        self._auto = self.value() != 0

    @property
    def filled_in(self) -> bool:
        return self._auto

    def stepBy(self, steps: int) -> None:
        v = self.value()
        if v == 0 and self._current is not None:
            self.setValue(max(self._lo, min(self.maximum(), self._current + steps * self.singleStep())))
        elif v == 0 and steps > 0:
            self.setValue(self._lo)
        elif 0 < v <= self._lo and steps < 0:
            self.setValue(0)
        else:
            super().stepBy(steps)

    def setValue(self, value: int) -> None:
        if not self._filling:
            self._auto = False
        super().setValue(self._lo if 0 < value < self._lo else value)

    def _raise_to_min(self) -> None:
        if 0 < self.value() < self._lo:
            super().setValue(self._lo)


def chosen_watts(spins: list[_LeaveSpin]) -> list[int]:
    """The power limits for a session; [] when one is missing or none was chosen (only filled in, maybe a while ago)."""
    watts = [sp.value() for sp in spins]
    return watts if all(watts) and not all(sp.filled_in for sp in spins) else []


LIMIT_MISSING = "Set all three power limits, or none."


def some_chosen(spins: list[_LeaveSpin]) -> bool:
    """The user or a profile set at least one of the boxes."""
    return any(sp.value() and not sp.filled_in for sp in spins)


def _read_current_limits():
    """(clocks and limits in force now, iGPU card maximum), or None."""
    from corecycler.power.igpu_clock import IgpuClock
    from corecycler.power.zensmu import ZenSmu
    from corecycler.profiles import workload as wl

    try:
        return wl.current_state(ZenSmu(), IgpuClock())
    except Exception as e:  # a missing tool or unreadable sysfs leaves the boxes at Leave
        log.info("Current clocks and limits not readable: %s", e)
        return None


class TunerTab(QWidget):
    """Auto-Tuner tab for the main window."""

    # Emitted when tuner starts/stops so MainWindow can disable manual test
    tuner_running_changed = Signal(bool)
    tuner_core_testing = Signal(int, str)  # core_id, state ("testing"/"passed"/"failed"/etc)
    tuner_core_elapsed = Signal(int, float)  # core_id, elapsed_seconds
    tuner_core_info = Signal(int, int, str)  # core_id, co_offset, phase — for sidebar enrichment

    def __init__(
        self,
        db: HistoryDB | None,
        topology: CPUTopology | None,
        smu: RyzenSMU | None,
        backend_factory=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._topology = topology
        self._smu = smu
        self._backend_factory = backend_factory
        self._engine: TunerEngine | None = None
        self._selected_core: int | None = None

        self._tuner_timer = QTimer(self)
        self._tuner_timer.timeout.connect(self._tick_tuner)
        self._active_test_core: int | None = None
        self._test_start_time: float = 0
        # Re-test: newest tested-setup snapshot, the current setup read once
        # (CO values, versions, limits) and the plan from both.
        self._retest_snapshot: dict | None = None
        self._retest_setup: tuple | None = None
        self._retest_plan: rt.RetestPlan | None = None
        self._retest_checks: dict[str, QCheckBox] = {}
        # One tuner at a time: held while this window runs a session itself.
        self._tuner_lock = None
        # Viewer mode: the background service runs the session; the tables
        # follow it from the database.
        self._service_view = False
        self._service_session_id: int | None = None
        self._service_log_count = -1
        # Just handed over: the service needs a moment to start and take the lock.
        self._service_grace_until = 0.0
        self._service_timer = QTimer(self)
        self._service_timer.setInterval(3000)
        self._service_timer.timeout.connect(self._poll_service)

        self._setup_ui()
        self._check_resume()
        self._poll_service()
        self._service_timer.start()

    def shutdown(self) -> None:
        """Stop background UI timers before the window closes."""
        self._service_timer.stop()
        self._tuner_timer.stop()
        self._columns_save_timer.stop()

    def _setup_ui(self) -> None:
        layout = page_layout(self, (4, 4, 4, 4))  # one page that scrolls as a whole

        # Status bar
        status_layout = QHBoxLayout()
        self._status_label = QLabel("Status: Idle")
        self._status_label.setWordWrap(True)
        self._status_label.setFont(QFont("monospace", 11, QFont.Weight.Bold))
        status_layout.addWidget(self._status_label)

        self._progress_label = QLabel("")
        self._progress_label.setStyleSheet(f"color: {theme.COLOR_TEXT_DIM};")
        status_layout.addWidget(self._progress_label)
        status_layout.addStretch()
        layout.addLayout(status_layout)
        self._limits_note = QLabel("")
        self._limits_note.setWordWrap(True)
        self._limits_note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._limits_note.hide()
        layout.addWidget(self._limits_note)

        # Settings, then the core table, then the log: one after another on the page.
        top = QWidget()
        top_layout = QVBoxLayout(top)
        top_layout.setContentsMargins(0, 0, 0, 0)

        # Unfinished-session summary (hidden unless the newest session is unfinished)
        self._summary_panel = QGroupBox("Unfinished session")
        summary_layout = QVBoxLayout(self._summary_panel)
        self._summary_header = QLabel("")
        self._summary_header.setFont(QFont("monospace", 10, QFont.Weight.Bold))
        self._summary_header.setWordWrap(True)
        summary_layout.addWidget(self._summary_header)
        self._summary_advice = QLabel("")
        self._summary_advice.setWordWrap(True)
        summary_layout.addWidget(self._summary_advice)
        self._summary_stopped = QLabel("")
        self._summary_stopped.setWordWrap(True)
        summary_layout.addWidget(self._summary_stopped)
        self._summary_service = QLabel("")
        self._summary_service.setWordWrap(True)
        summary_layout.addWidget(self._summary_service)
        self._summary_events = QPlainTextEdit()
        self._summary_events.setReadOnly(True)
        fit_to_contents(self._summary_events, "tuner.summary_events")
        summary_layout.addWidget(self._summary_events)
        self._resume_grid = CoreTileGrid()
        self._resume_grid.setToolTip(
            "Resume from:\n"
            "Closer to 0 than the proven value: taken as good, and the core searches further from there.\n"
            "More negative: untested, so the core tests it first and backs off if it fails.\n"
            "Every edit is logged."
        )
        summary_layout.addWidget(self._resume_grid)
        edit_row = QHBoxLayout()
        self._resume_apply_btn = QPushButton("Apply resume values")
        self._resume_apply_btn.setToolTip("Store the edited Resume from values; Resume then continues from them.")
        self._resume_apply_btn.clicked.connect(self._apply_resume_edits)
        edit_row.addWidget(self._resume_apply_btn)
        edit_row.addStretch()
        summary_layout.addLayout(edit_row)
        self._resume_spins: dict[int, QSpinBox] = {}
        self._resume_proven: dict[int, int] = {}
        self._summary_session_id: int | None = None
        self._summary_panel.setVisible(False)

        # Changes since the last tested setup (hidden unless a snapshot exists)
        self._retest_panel = QGroupBox("Changes since last tested setup")
        retest_layout = QVBoxLayout(self._retest_panel)
        self._retest_changes = QLabel("")
        self._retest_changes.setWordWrap(True)
        retest_layout.addWidget(self._retest_changes)
        self._retest_warning = QLabel("")
        self._retest_warning.setWordWrap(True)
        self._retest_warning.setStyleSheet(f"color: {theme.COLOR_WARN}; font-weight: bold;")
        retest_layout.addWidget(self._retest_warning)
        self._retest_items = QVBoxLayout()
        retest_layout.addLayout(self._retest_items)
        retest_row = QHBoxLayout()
        self._retest_estimate = QLabel("")
        self._retest_estimate.setStyleSheet(f"color: {theme.COLOR_TEXT_DIM};")
        retest_row.addWidget(self._retest_estimate)
        retest_row.addStretch()
        self._retest_btn = QPushButton("Re-test changes")
        self._retest_btn.setToolTip(
            "Starts a re-test session from the proven values (no search) and runs only the ticked tests. "
            "A core that fails is backed off toward stock and confirmed again, as in a full tune."
        )
        self._retest_btn.clicked.connect(self._on_retest)
        retest_row.addWidget(self._retest_btn)
        retest_layout.addLayout(retest_row)
        self._retest_panel.setVisible(False)
        top_layout.addWidget(self._retest_panel)

        # Config panel — no scroll, just a plain container
        self._config_container = QWidget()
        config_inner = QVBoxLayout(self._config_container)
        config_inner.setContentsMargins(0, 0, 0, 0)
        config_inner.setSpacing(8)
        self._build_config_panel(config_inner)
        top_layout.addWidget(self._config_container)

        # Action buttons
        btn_layout = QHBoxLayout()
        self._start_btn = QPushButton("Start Tuning")
        self._start_btn.setToolTip("Starts a new session; the unfinished one stays in History.")
        self._start_btn.setStyleSheet(button_qss(theme.BTN_GREEN))
        self._start_btn.clicked.connect(self._on_start)
        btn_layout.addWidget(self._start_btn)

        self._pause_btn = QPushButton("Pause")
        self._pause_btn.setEnabled(False)
        self._pause_btn.clicked.connect(self._on_pause)
        btn_layout.addWidget(self._pause_btn)

        self._resume_btn = QPushButton("Resume")
        self._resume_btn.setEnabled(False)
        self._resume_btn.clicked.connect(self._on_resume)
        btn_layout.addWidget(self._resume_btn)

        self._abort_btn = QPushButton("Abort")
        self._abort_btn.setEnabled(False)
        self._abort_btn.setStyleSheet(button_qss(theme.BTN_RED))
        self._abort_btn.clicked.connect(self._on_abort)
        btn_layout.addWidget(self._abort_btn)

        btn_layout.addStretch()

        self._validate_btn = QPushButton("Validate Profile")
        self._validate_btn.setEnabled(False)
        self._validate_btn.clicked.connect(self._on_validate)
        self._validate_after = False  # it was usable when an update or install began
        btn_layout.addWidget(self._validate_btn)

        self._export_btn = QPushButton("Export Profile")
        self._export_btn.setEnabled(False)
        self._export_btn.clicked.connect(self._on_export)
        btn_layout.addWidget(self._export_btn)

        layout.addLayout(btn_layout)
        layout.addWidget(self._summary_panel)
        layout.addWidget(top)

        # Core status table
        self._core_table = FoldedTable()
        self._core_table.setProperty("copyable_keep_selection", True)
        self._core_table.setColumnCount(9)
        self._core_table.setHorizontalHeaderLabels(
            [
                "Core",
                "CCD",
                "Phase",
                "Current Offset",
                "Best Offset",
                "Tests Run",
                "Last Result",
                "Crashes",
                "Thermal Aborts",
            ]
        )
        self._core_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectItems)
        self._core_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._core_table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self._core_table.currentLogicalCellChanged.connect(self._on_core_selected)
        self._install_copy_shortcut(self._core_table)
        self._core_table.verticalHeader().setDefaultSectionSize(self.CORE_ROW_HEIGHT)
        fit_to_contents(self._core_table, "tuner.cores")
        layout.addWidget(self._core_table)

        # Bottom: test log
        bottom = QWidget()
        bottom_layout = QVBoxLayout(bottom)
        bottom_layout.setContentsMargins(0, 0, 0, 0)

        log_header = QHBoxLayout()
        log_label = QLabel("Test Log")
        log_label.setFont(QFont("monospace", 10, QFont.Weight.Bold))
        log_header.addWidget(log_label)

        self._log_filter_label = QLabel("(all cores)")
        self._log_filter_label.setStyleSheet(f"color: {theme.COLOR_TEXT_DIM};")
        log_header.addWidget(self._log_filter_label)
        log_header.addStretch()

        clear_log_btn = QPushButton("Clear")
        clear_log_btn.setFixedWidth(60)
        clear_log_btn.clicked.connect(lambda: self._log_table.setRowCount(0))
        log_header.addWidget(clear_log_btn)

        reset_layout_btn = QPushButton("Reset layout")
        reset_layout_btn.setToolTip(
            "Restore the default column widths and show the core table and log at full height again."
        )
        reset_layout_btn.clicked.connect(self._reset_layout)
        log_header.addWidget(reset_layout_btn)

        bottom_layout.addLayout(log_header)

        self._log_table = QTableWidget()
        self._log_table.setColumnCount(7)
        self._log_table.setHorizontalHeaderLabels(
            [
                "Time",
                "Core",
                "Offset",
                "Phase",
                "Result",
                "Duration",
                "Error",
            ]
        )
        self._log_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._log_table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self._log_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._install_copy_shortcut(self._log_table)
        fit_to_contents(self._log_table, "tuner.log")
        bottom_layout.addWidget(self._log_table)
        layout.addWidget(bottom)
        layout.addStretch(1)
        self._setup_columns()

    SERVICE_START_GRACE_S = 20
    CORE_ROW_HEIGHT = 24

    # Column widths: (table attribute, settings field). Drag an edge to resize,
    # double-click it to fit; the last column fills the row.
    _COLUMN_TABLES = (("_core_table", "tuner_core_columns"), ("_log_table", "tuner_log_columns"))

    def _setup_columns(self) -> None:
        from corecycler.config.settings import load_settings

        settings = load_settings()
        self._columns_save_timer = QTimer(self)
        self._columns_save_timer.setSingleShot(True)
        self._columns_save_timer.setInterval(500)
        self._columns_save_timer.timeout.connect(self._save_columns)
        self._restoring_columns = True
        for attr, key in self._COLUMN_TABLES:
            table = getattr(self, attr)
            resizable_columns(table)
            saved = valid_widths(getattr(settings, key), table.columnCount())
            if saved is None:
                self._default_columns(table)
            else:
                for col, width in enumerate(saved):
                    table.setColumnWidth(col, width)
            table.horizontalHeader().sectionResized.connect(self._on_column_resized)
        self._restoring_columns = False

    def _default_columns(self, table: QTableWidget) -> None:
        table.resizeColumnsToContents()
        if table is self._log_table:
            # Wide enough for a full local timestamp.
            sample = format_local("2026-12-31T23:59:59+00:00") or "2026-12-31 23:59:59"
            table.setColumnWidth(0, table.fontMetrics().horizontalAdvance(sample) + 24)

    def _on_column_resized(self, logical: int, _old: int, _new: int) -> None:
        # The last column only fills the row: its width follows the window.
        header = self.sender()
        if self._restoring_columns or (header is not None and logical == header.count() - 1):
            return
        self._columns_save_timer.start()

    def _save_columns(self) -> None:
        from corecycler.config.settings import load_settings, save_settings

        settings = load_settings()
        for attr, key in self._COLUMN_TABLES:
            table = getattr(self, attr)
            setattr(settings, key, [table.columnWidth(c) for c in range(table.columnCount())])
        save_settings(settings)

    def _reset_layout(self) -> None:
        from corecycler.config.settings import load_settings, save_settings

        for view in (self._core_table, self._log_table, self._summary_events):
            clear_section_cap(view)
        self._restoring_columns = True
        for attr, _key in self._COLUMN_TABLES:
            self._default_columns(getattr(self, attr))
        self._restoring_columns = False
        self._columns_save_timer.stop()
        settings = load_settings()
        for _attr, key in self._COLUMN_TABLES:
            setattr(settings, key, [])
        save_settings(settings)

    def _build_config_panel(self, parent_layout: QVBoxLayout) -> None:
        # Two-column layout: search params on left, test settings on right
        columns = QHBoxLayout()

        # --- Left column: Search Parameters ---
        search_group = QGroupBox("Search Parameters")
        search_layout = QFormLayout(search_group)
        search_layout.setSpacing(6)

        self._start_offset_spin = QSpinBox()
        self._start_offset_spin.setRange(-60, 30)
        self._start_offset_spin.setValue(0)
        self._start_offset_spin.setToolTip("Starting CO value for all cores (0 = BIOS baseline)")
        search_layout.addRow("Start offset:", self._start_offset_spin)

        self._per_core_start_check = QCheckBox("Per-core start values")
        self._per_core_start_check.setToolTip(
            "Give each core its own start value instead of the single one above.\n"
            "Typed values are untested: each core searches, confirms and backs off\n"
            "from there as usual, and stock (0) stays its only proven fallback."
        )
        search_layout.addRow("", self._per_core_start_check)
        core_ids = sorted(self._topology.cores) if self._topology else []
        self._per_core_start_table = FoldedTable(len(core_ids), 2)
        self._per_core_start_table.setHorizontalHeaderLabels(["Core", "Start"])
        self._per_core_start_table.verticalHeader().setVisible(False)
        self._per_core_start_spins: dict[int, QSpinBox] = {}
        for row, core in enumerate(core_ids):
            item = QTableWidgetItem(str(core))
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._per_core_start_table.setItem(row, 0, item)
            spin = QSpinBox()
            spin.setRange(-60, 30)
            spin.setToolTip(f"Start value for core {core}")
            self._per_core_start_table.setCellWidget(row, 1, spin)
            self._per_core_start_spins[core] = spin
        pct = self._per_core_start_table
        pct.resizeRowsToContents()
        fit_to_contents(pct, "tuner.per_core_start")
        self._per_core_start_table.setVisible(False)
        self._per_core_start_check.toggled.connect(self._per_core_start_table.setVisible)
        search_layout.addRow("", self._per_core_start_table)

        self._inherit_current_check = QCheckBox("Inherit current CO from SMU")
        self._inherit_current_check.setToolTip(
            "Read current CO offsets from SMU at session start and use them\n"
            "as starting points instead of the fixed start offset above.\n"
            "Useful for incremental tuning from an existing baseline."
        )
        search_layout.addRow("", self._inherit_current_check)

        self._auto_validate_check = QCheckBox("Auto-validate after all cores confirmed")
        self._auto_validate_check.setChecked(True)
        self._auto_validate_check.setToolTip(
            "When every core has passed alone, test them with all values set together:\n"
            "  1. Each core in turn (finds cores that upset each other)\n"
            "  2. All cores at once (full power)\n"
            "  3. Half of the cores by turns (sudden load changes)\n"
            "and the further stages that are turned on.\n"
            "Cores that fail are backed off and tested again automatically."
        )
        search_layout.addRow("", self._auto_validate_check)

        from corecycler.config.settings import load_settings

        self._auto_resume_check = QCheckBox("Continue automatically after a crash")
        self._auto_resume_check.setChecked(load_settings().auto_resume_service)
        self._auto_resume_check.setToolTip(
            "Installs a background service (corecycler-tuner.service) that runs the tuning,\n"
            "so it keeps going when the desktop crashes and resumes after a reboot once the\n"
            "desktop has settled. After a reboot the core under test is backed off.\n"
            "It stops resuming after repeated crashes and leaves the session for you."
        )
        self._auto_resume_check.toggled.connect(self._on_auto_resume_toggled)
        search_layout.addRow("", self._auto_resume_check)

        self._coarse_step_spin = QSpinBox()
        self._coarse_step_spin.setRange(1, 15)
        self._coarse_step_spin.setValue(5)
        self._coarse_step_spin.setToolTip("Step size during coarse search phase (bigger = faster but less precise)")
        search_layout.addRow("Coarse step:", self._coarse_step_spin)

        self._fine_step_spin = QSpinBox()
        self._fine_step_spin.setRange(1, 5)
        self._fine_step_spin.setValue(1)
        self._fine_step_spin.setToolTip("Step size during fine search phase (1 = test every value)")
        search_layout.addRow("Fine step:", self._fine_step_spin)

        self._max_offset_spin = QSpinBox()
        self._max_offset_spin.setRange(-60, 60)
        self._max_offset_spin.setValue(-50)
        self._max_offset_spin.setToolTip("Most aggressive offset to try (auto-clamped to CPU generation range)")
        search_layout.addRow("Max offset:", self._max_offset_spin)

        self._max_retries_spin = QSpinBox()
        self._max_retries_spin.setRange(0, 5)
        self._max_retries_spin.setValue(2)
        self._max_retries_spin.setToolTip("How many times to retry confirmation before backing off")
        search_layout.addRow("Confirm retries:", self._max_retries_spin)

        self._stretch_threshold_spin = QDoubleSpinBox()
        self._stretch_threshold_spin.setRange(0.0, 20.0)
        self._stretch_threshold_spin.setSingleStep(0.5)
        self._stretch_threshold_spin.setValue(3.0)
        self._stretch_threshold_spin.setSuffix("%")
        self._stretch_threshold_spin.setToolTip(
            "A test also fails when the core really runs more than this % slower\n"
            "than the clock it reports (clock stretch), even without an error.\n"
            "0 = off. 3% = recommended. Needs ZenWatt to run as root."
        )

        # Check MSR availability and warn if unavailable
        import os

        try:
            fd = os.open("/dev/cpu/0/msr", os.O_RDONLY)
            os.close(fd)
            msr_available = True
        except (OSError, PermissionError):
            msr_available = False

        if not msr_available:
            self._stretch_threshold_spin.setEnabled(False)
            self._stretch_threshold_spin.setToolTip(
                "MSR access unavailable — clock stretch detection disabled.\n"
                "Requires msr kernel module and read permission on /dev/cpu/*/msr."
            )
            self._stretch_threshold_spin.setStyleSheet(f"color: {theme.COLOR_MUTED};")

        search_layout.addRow("Stretch threshold:", self._stretch_threshold_spin)

        self._order_combo = QComboBox()
        self._order_combo.addItems(["sequential", "round_robin", "weakest_first", "ccd_alternating", "ccd_round_robin"])
        self._order_combo.setToolTip(
            "sequential: finish each core before moving to next\n"
            "round_robin: cycle through all cores, one test each\n"
            "weakest_first: prioritize cores closest to settling\n"
            "ccd_alternating: alternate between CCDs (catches thermal interactions)\n"
            "ccd_round_robin: rotate one test per core, alternating CCDs (cool-down time)"
        )
        search_layout.addRow("Test order:", self._order_combo)

        left_col = QVBoxLayout()
        left_col.addWidget(search_group)
        left_col.addWidget(self._build_session_limits_group())
        left_col.addStretch()
        columns.addLayout(left_col)

        # --- Right column: Stress Test + Timing ---
        right_col = QVBoxLayout()

        stress_group = QGroupBox("Stress Test")
        stress_layout = QFormLayout(stress_group)
        stress_layout.setSpacing(6)

        from corecycler.engine.backends import available_backends

        self._backend_combo = QComboBox()
        self._backend_combo.addItems(available_backends())
        self._backend_combo.setToolTip(
            "mprime: Prime95 CLI — gold standard for CO testing (most sensitive)\n"
            "stress-ng: general-purpose — good fallback\n"
            "y-cruncher: multi-algorithm — supplementary testing"
        )
        stress_layout.addRow("Backend:", self._backend_combo)

        self._mode_combo = QComboBox()
        for mode in StressMode:
            if mode != StressMode.CUSTOM:
                self._mode_combo.addItem(mode.name)
        self._mode_combo.setCurrentText("SSE")
        self._mode_combo.setToolTip(
            "SSE: highest single-core boost — most sensitive for CO testing\n"
            "AVX/AVX2: different execution units — good for supplementary testing"
        )
        stress_layout.addRow("Mode:", self._mode_combo)

        self._fft_combo = QComboBox()
        for preset in FFTPreset:
            if preset != FFTPreset.CUSTOM:
                self._fft_combo.addItem(preset.name)
        self._fft_combo.setCurrentText("SMALL")
        self._fft_combo.setToolTip(
            "SMALL: 36K-248K — fastest CO failure detection, FPU-bound\n"
            "LARGE: 426K-8192K — tests memory controller interaction\n"
            "HEAVY: 4K-1344K — broadest coverage of FPU paths"
        )
        stress_layout.addRow("FFT preset:", self._fft_combo)

        self._workload_mix_check = QCheckBox("Mixed workload")
        self._workload_mix_check.setToolTip(
            "Each search and confirm test rotates through short segments of\n"
            "different workloads on the same core instead of one backend:\n"
            + "".join(f"  {i}. {name}\n" for i, name in enumerate(MIX_ROTATION, 1))
            + "Tools that are not installed are skipped. A failure in any\n"
            "segment fails the test and names the workload."
        )
        stress_layout.addRow("", self._workload_mix_check)

        self._mix_seg_spin = QSpinBox()
        self._mix_seg_spin.setRange(10, 300)
        self._mix_seg_spin.setValue(20)
        self._mix_seg_spin.setSuffix("s")
        self._mix_seg_spin.setToolTip(
            "Longest segment of a mixed slot, in seconds. Shorter when that lets every\n"
            "selected workload run once in a short slot (never under 10 s)."
        )
        stress_layout.addRow("Segment length:", self._mix_seg_spin)

        self._mix_checks: dict[str, QCheckBox] = {}
        mix_box = QWidget()
        mix_grid = QGridLayout(mix_box)
        mix_grid.setContentsMargins(0, 0, 0, 0)
        for i, wid in enumerate(MIX_WORKLOAD_IDS):
            box = QCheckBox(_mix_label(wid))
            box.setChecked(True)
            if _tool_installed(MIX_WORKLOAD_TOOL[wid]):
                box.setToolTip("Include this workload in the mixed rotation.")
            else:
                box.setEnabled(False)
                box.setToolTip("not installed")
            self._mix_checks[wid] = box
            mix_grid.addWidget(box, i // 2, i % 2)
        stress_layout.addRow("Workloads:", mix_box)
        self._mix_box = mix_box

        steps = ", ".join(str(p) for p in DEFAULT_FREQUENCY_STEPS)
        self._freq_steps_check = QCheckBox("Test at lower clock speeds")
        self._freq_steps_check.setToolTip(
            "Run each confirm test at several fractions of the core's maximum clock\n"
            "(scaling_max_freq cap, always restored afterwards). Some instability\n"
            "only shows at lower clocks. Runs uncapped if the clock limit cannot be set."
        )
        stress_layout.addRow("", self._freq_steps_check)

        self._freq_steps_edit = QLineEdit(steps)
        self._freq_steps_edit.setToolTip(
            "Clock steps in % of the maximum clock: whole numbers 10-100, at most 8.\n"
            'Enter any list, such as "100, 90, 75, 50, 30". Duplicates are dropped.'
        )
        stress_layout.addRow("Clock steps:", self._freq_steps_edit)

        self._freq_step_secs_spin = QSpinBox()
        self._freq_step_secs_spin.setRange(0, 3600)
        self._freq_step_secs_spin.setSpecialValueText("Split confirm time")
        self._freq_step_secs_spin.setSuffix("s")
        self._freq_step_secs_spin.setToolTip(
            "Seconds each clock step runs. When set, the confirm test takes\n"
            "steps x seconds instead of splitting the confirm duration across the steps.\n"
            "Allowed: Split confirm time (0) or 10-3600 s."
        )
        stress_layout.addRow("Time per clock step:", self._freq_step_secs_spin)

        self._wobble_spin = QSpinBox()
        self._wobble_spin.setRange(0, 50)
        self._wobble_spin.setSuffix(" %")
        self._wobble_spin.setSpecialValueText("Off")
        self._wobble_spin.setToolTip(
            "Clock wobble: every 2-6 s the cap of the core under test moves to a random\n"
            "value within this many percent of the clock step's target, so the confirm\n"
            "also sees many nearby clocks. Always restored afterwards. 5 % is typical."
        )
        stress_layout.addRow("Clock wobble:", self._wobble_spin)

        sweep_row = QHBoxLayout()
        self._sweep_check = QCheckBox("Sweep")
        self._sweep_check.setToolTip(
            "Clock sweep: instead of fixed steps, the cap of the core under test\n"
            "wanders at random across the range for the whole confirm test\n"
            "(re-targeted every 2-6 s, always restored afterwards)."
        )
        sweep_row.addWidget(self._sweep_check)
        self._sweep_min_spin = QSpinBox()
        self._sweep_min_spin.setRange(10, 100)
        self._sweep_min_spin.setValue(40)
        self._sweep_min_spin.setPrefix("from ")
        self._sweep_min_spin.setSuffix(" % to 100 %")
        self._sweep_min_spin.setToolTip("Lowest clock the sweep goes to, in % of the maximum clock.")
        sweep_row.addWidget(self._sweep_min_spin)
        sweep_row.addStretch()
        stress_layout.addRow("Clock sweep:", sweep_row)
        self._sweep_check.toggled.connect(self._sweep_min_spin.setEnabled)
        self._sweep_min_spin.setEnabled(False)

        self._confirm_info = QLabel()
        stress_layout.addRow("", self._confirm_info)

        right_col.addWidget(stress_group)

        timing_group = QGroupBox("Timing")
        timing_layout = QFormLayout(timing_group)
        timing_layout.setSpacing(6)

        self._search_dur_spin = QSpinBox()
        self._search_dur_spin.setRange(10, 600)
        self._search_dur_spin.setValue(60)
        self._search_dur_spin.setSuffix("s")
        self._search_dur_spin.setToolTip(
            "Seconds per core during coarse/fine search (60s is sufficient for most failures)"
        )
        timing_layout.addRow("Search duration:", self._search_dur_spin)

        self._confirm_dur_spin = QSpinBox()
        self._confirm_dur_spin.setRange(30, 1800)
        self._confirm_dur_spin.setValue(300)
        self._confirm_dur_spin.setSuffix("s")
        self._confirm_dur_spin.setToolTip("Seconds per core for confirmation run (longer = higher confidence)")
        timing_layout.addRow("Confirm duration:", self._confirm_dur_spin)

        self._validate_dur_spin = QSpinBox()
        self._validate_dur_spin.setRange(30, 3600)
        self._validate_dur_spin.setValue(300)
        self._validate_dur_spin.setSuffix("s")
        self._validate_dur_spin.setToolTip("Seconds per test during multi-core validation stages")
        timing_layout.addRow("Validate duration:", self._validate_dur_spin)

        self._estimate_label = QLabel()
        self._estimate_label.setToolTip(
            "Estimate for a typical path: coarse and fine search, one confirm per core,\n"
            "hardening tiers and one validation pass. Failures and back-offs add time."
        )
        timing_layout.addRow(self._estimate_label)

        from corecycler.config.settings import load_settings

        stop_row = QHBoxLayout()
        self._stop_temp_spin = QSpinBox()
        self._stop_temp_spin.setRange(STOP_TEMP_MIN_C, STOP_TEMP_MAX_C)
        self._stop_temp_spin.setSingleStep(1)
        self._stop_temp_spin.setSuffix(" \u00b0C")
        self._stop_temp_spin.setValue(load_settings().tuner_stop_temp_c)
        self._stop_temp_spin.setToolTip(STOP_TEMP_TOOLTIP)
        stop_row.addWidget(self._stop_temp_spin)
        self._tctl_label = QLabel(tctl_text(None))
        self._tctl_label.setToolTip(TCTL_TOOLTIP)
        stop_row.addWidget(self._tctl_label)
        stop_row.addStretch()
        timing_layout.addRow(STOP_TEMP_LABEL, stop_row)
        self._stop_warn_label = QLabel(STOP_WARNING_TEXT)
        self._stop_warn_label.setStyleSheet(f"color: {theme.COLOR_WARN};")
        self._stop_warn_label.setVisible(False)
        timing_layout.addRow("", self._stop_warn_label)
        self._tctl_c: float | None = None
        self._stop_temp_spin.valueChanged.connect(self._on_stop_temp_changed)
        stop_temp_bus().changed.connect(self._on_shared_stop_temp)
        QTimer.singleShot(0, self._read_tctl)

        right_col.addWidget(timing_group)

        for w in (
            self._workload_mix_check,
            self._freq_steps_check,
        ):
            w.toggled.connect(self._refresh_config_ui)
        for spin in (
            self._search_dur_spin,
            self._confirm_dur_spin,
            self._validate_dur_spin,
            self._start_offset_spin,
            self._coarse_step_spin,
            self._fine_step_spin,
            self._max_offset_spin,
            self._freq_step_secs_spin,
        ):
            spin.valueChanged.connect(self._refresh_config_ui)
        self._freq_steps_edit.textChanged.connect(self._refresh_config_ui)
        self._auto_validate_check.toggled.connect(self._refresh_config_ui)
        self._refresh_config_ui()

        columns.addLayout(right_col)
        parent_layout.addLayout(columns)

        # Defaults button
        btn_row = QHBoxLayout()
        defaults_btn = QPushButton("Load Defaults")
        defaults_btn.clicked.connect(self._load_defaults)
        btn_row.addWidget(defaults_btn)
        btn_row.addStretch()
        parent_layout.addLayout(btn_row)

    def _on_stop_temp_changed(self, value: int) -> None:
        save_stop_temp(value)
        self._refresh_stop_warning()

    def _on_shared_stop_temp(self, value: int) -> None:
        """The Stress Test tab changed the shared CPU stop temperature."""
        if self._stop_temp_spin.value() != value:
            self._stop_temp_spin.blockSignals(True)
            self._stop_temp_spin.setValue(value)
            self._stop_temp_spin.blockSignals(False)
            self._refresh_stop_warning()

    def _read_tctl(self) -> None:
        """Read the chip's Tctl max once (one ZenSMU call, off the hot path)."""
        self._tctl_c = read_tctl_max()
        self._refresh_stop_warning()

    def _refresh_stop_warning(self) -> None:
        tctl = self._tctl_c
        self._tctl_label.setText(tctl_text(tctl))
        self._stop_warn_label.setVisible(stop_below_tctl(self._stop_temp_spin.value(), tctl))

    def _get_config(self) -> TunerConfig:
        return TunerConfig(
            max_temperature_c=float(self._stop_temp_spin.value()),
            start_offset=self._start_offset_spin.value(),
            coarse_step=self._coarse_step_spin.value(),
            fine_step=self._fine_step_spin.value(),
            max_offset=self._max_offset_spin.value(),
            search_duration_seconds=self._search_dur_spin.value(),
            confirm_duration_seconds=self._confirm_dur_spin.value(),
            validate_duration_seconds=self._validate_dur_spin.value(),
            max_confirm_retries=self._max_retries_spin.value(),
            stretch_threshold_pct=self._stretch_threshold_spin.value(),
            inherit_current=self._inherit_current_check.isChecked(),
            auto_validate=self._auto_validate_check.isChecked(),
            test_order=self._order_combo.currentText(),
            backend=self._backend_combo.currentText(),
            stress_mode=self._mode_combo.currentText(),
            fft_preset=self._fft_combo.currentText(),
            workload_mix=self._workload_mix_check.isChecked(),
            mix_segment_seconds=self._mix_seg_spin.value(),
            mix_workloads=[w for w, box in self._mix_checks.items() if box.isChecked()],
            frequency_steps=parse_clock_steps(self._freq_steps_edit.text())
            if self._freq_steps_check.isChecked()
            else [],
            frequency_step_seconds=self._freq_step_secs_spin.value(),
            clock_wobble_pct=self._wobble_spin.value(),
            clock_sweep=self._sweep_check.isChecked(),
            clock_sweep_min_pct=self._sweep_min_spin.value(),
            start_offsets={str(c): sp.value() for c, sp in self._per_core_start_spins.items()}
            if self._per_core_start_check.isChecked()
            else {},
            session_fmax_mhz=0 if self._session_fmax_spin.filled_in else self._session_fmax_spin.value(),
            session_power_w=chosen_watts(self._session_power_spins),
        )

    def _build_session_limits_group(self) -> QGroupBox:
        box = QGroupBox("Session clocks and limits (applied when the session starts)")
        box.setToolTip(
            "Applied before the session starts and recorded with it: the tuned values\n"
            "are proven at these settings. A box you have not changed shows the value\n"
            "in force now, and that value is kept. Abort puts Fmax and power back as they were;\n"
            "a finished session keeps them, until the PC sleeps or restarts."
        )
        form = QFormLayout(box)
        form.setSpacing(6)
        self._session_profile_combo = _PopupRefreshCombo(self._reload_session_profiles)
        self._session_profile_combo.setToolTip(
            "Fill Fmax and power from a workload profile. Changing a value\n"
            "by hand switches back to (manual). The iGPU clock is set in the iGPU Tuning tab."
        )
        self._session_profile_combo.activated.connect(self._on_session_profile_chosen)
        self._filling_session_limits = False
        # Profiles are listed when the list opens: building the tab reads no files.
        self._session_profile_combo.addItem(MANUAL_LIMITS, None)
        form.addRow("Use profile:", self._session_profile_combo)
        self._session_fmax_spin = _LeaveSpin(FMAX_MIN_MHZ, FMAX_MAX_MHZ, " MHz", 25)
        self._session_fmax_spin.setToolTip("Fmax (maximum boost clock) for this session; needs ZenSMU.")
        # The session sets the SMU only: below the firmware floor it runs at the floor.
        form.addRow("Fmax:", limit_hint.with_fmax_hint(self._session_fmax_spin, linux_limit=False))
        power_row = QHBoxLayout()
        self._session_power_spins = []
        for label, key in (("STAPM", "stapm"), ("Slow", "slow"), ("Fast", "fast")):
            spin = _LeaveSpin(WATTS_MIN, WATTS_MAX, " W", 1)
            spin.setToolTip(f"{label} power limit for this session (all three or none); needs ZenSMU.")
            power_row.addWidget(limit_hint.with_hint(spin, key))
            self._session_power_spins.append(spin)
        form.addRow("Power:", power_row)
        for spin in (self._session_fmax_spin, *self._session_power_spins):
            spin.valueChanged.connect(self._on_session_limit_edited)
        return box

    def showEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().showEvent(event)
        # Read after the tab is painted: zensmu takes a moment.
        QTimer.singleShot(0, self._refresh_session_current)

    def _config_to_start(self) -> TunerConfig | None:
        """The settings with the limits in force now; None when they cannot be used (said)."""
        spins = self._session_power_spins
        if some_chosen(spins) and any(sp.filled_in for sp in spins):
            self._refresh_session_current()  # the others may have been filled in a while ago
        config = self._get_config()
        errors = config.validate()
        if some_chosen(spins) and not config.session_power_w:
            errors = [*errors, LIMIT_MISSING]
        if errors:
            QMessageBox.warning(self, "Invalid Configuration", "\n".join(errors))
            return None
        return config

    def _refresh_session_current(self) -> None:
        """Fill each box the user has not changed with the value in force now."""
        read = _read_current_limits()
        cur = read[0] if read else None
        self._filling_session_limits = True  # not a hand edit: keep the profile choice
        try:
            self._session_fmax_spin.show_current(cur.fmax_mhz if cur else None)
            limits = cur.limits if cur and cur.limits else (None, None, None)
            for spin, watts in zip(self._session_power_spins, limits, strict=True):
                spin.show_current(watts)
        finally:
            self._filling_session_limits = False
        limit_hint.refresh_all()  # a session start may have taught a new ceiling

    def _reload_session_profiles(self) -> None:
        """List the workload profiles; keeps the current choice when it still exists."""
        from corecycler.profiles import workload as wl

        combo = self._session_profile_combo
        current = combo.currentData()
        try:
            names = [p.name for p in wl.list_profiles()]
        except OSError as e:
            log.info("Workload profiles not readable: %s", e)
            names = []
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(MANUAL_LIMITS, None)
        for name in names:
            combo.addItem(name, name)
        idx = combo.findData(current) if current else 0
        combo.setCurrentIndex(max(idx, 0))
        combo.blockSignals(False)

    def _on_session_profile_chosen(self, index: int) -> None:
        from corecycler.profiles import workload as wl

        name = self._session_profile_combo.itemData(index)
        prof = wl.get_profile(name) if name else None
        if prof is None:
            self._session_profile_combo.setCurrentIndex(0)
            return
        self._filling_session_limits = True
        try:
            if prof.fmax_mhz is not None:
                self._session_fmax_spin.setValue(int(prof.fmax_mhz))
            for spin, watts in zip(self._session_power_spins, prof.limits(), strict=True):
                if watts is not None:  # not set by the profile: keep the box
                    spin.setValue(int(watts))
        finally:
            self._filling_session_limits = False

    def _on_session_limit_edited(self, *_args) -> None:
        if not self._filling_session_limits and self._session_profile_combo.currentIndex() != 0:
            self._session_profile_combo.setCurrentIndex(0)

    def _refresh_config_ui(self, *_args) -> None:
        """Enable the option controls that apply and refresh the time estimate."""
        mix = self._workload_mix_check.isChecked()
        clock = self._freq_steps_check.isChecked()
        self._mix_seg_spin.setEnabled(mix)
        self._mix_box.setEnabled(mix)
        self._freq_steps_edit.setEnabled(clock)
        self._freq_step_secs_spin.setEnabled(clock)
        cfg = self._get_config()
        if clock and cfg.frequency_steps and 0 not in cfg.frequency_steps:
            n = len(cfg.frequency_steps)
            secs = confirm_seconds(cfg)
            if cfg.frequency_step_seconds:
                per = cfg.frequency_step_seconds
                text = f"Confirm: {n} \u00d7 {self._fmt_secs(per)} = {self._fmt_secs(secs)}"
            else:
                text = f"Confirm: {self._fmt_secs(secs)} split into {n} steps"
            self._confirm_info.setText(text)
        else:
            self._confirm_info.setText("")
        cores = (
            len(cfg.cores_to_test) if cfg.cores_to_test else (self._topology.physical_cores if self._topology else 0)
        )
        per_core, total = estimate_seconds(cfg, cores or 8)
        self._estimate_label.setText(format_estimate(per_core, total))
        self._update_retest_plan()

    @staticmethod
    def _fmt_secs(sec: int) -> str:
        return f"{sec // 60} min" if sec >= 60 and sec % 60 == 0 else f"{sec} s"

    def _load_defaults(self) -> None:
        self._apply_config_to_ui(TunerConfig())

    def _apply_config_to_ui(self, cfg: TunerConfig) -> None:
        """Reflect a TunerConfig in the config panel widgets.

        Used for defaults AND on resume: a resumed session runs its SAVED
        config, so the panel must show those values — not whatever was left
        in the boxes from before.
        """
        self._start_offset_spin.setValue(cfg.start_offset)
        self._coarse_step_spin.setValue(cfg.coarse_step)
        self._fine_step_spin.setValue(cfg.fine_step)
        self._max_offset_spin.setValue(cfg.max_offset)
        self._search_dur_spin.setValue(cfg.search_duration_seconds)
        self._confirm_dur_spin.setValue(cfg.confirm_duration_seconds)
        self._max_retries_spin.setValue(cfg.max_confirm_retries)
        self._stretch_threshold_spin.setValue(cfg.stretch_threshold_pct)
        self._validate_dur_spin.setValue(cfg.validate_duration_seconds)
        self._inherit_current_check.setChecked(cfg.inherit_current)
        self._auto_validate_check.setChecked(cfg.auto_validate)
        self._order_combo.setCurrentText(cfg.test_order)
        self._backend_combo.setCurrentText(cfg.backend)
        self._mode_combo.setCurrentText(cfg.stress_mode)
        self._fft_combo.setCurrentText(cfg.fft_preset)
        self._workload_mix_check.setChecked(cfg.workload_mix)
        self._freq_steps_check.setChecked(bool(cfg.frequency_steps))
        if cfg.frequency_steps:
            self._freq_steps_edit.setText(", ".join(str(p) for p in cfg.frequency_steps))
        else:
            self._freq_steps_edit.setText(", ".join(str(p) for p in DEFAULT_FREQUENCY_STEPS))
        self._freq_step_secs_spin.setValue(cfg.frequency_step_seconds)
        self._mix_seg_spin.setValue(cfg.mix_segment_seconds)
        for wid, box in self._mix_checks.items():
            box.setChecked(wid in cfg.mix_workloads)
        self._wobble_spin.setValue(cfg.clock_wobble_pct)
        self._sweep_check.setChecked(cfg.clock_sweep)
        self._sweep_min_spin.setValue(cfg.clock_sweep_min_pct)
        self._per_core_start_check.setChecked(bool(cfg.start_offsets))
        for core, spin in self._per_core_start_spins.items():
            spin.setValue(cfg.start_for(core))
        self._session_fmax_spin.setValue(cfg.session_fmax_mhz)
        for spin, w in zip(self._session_power_spins, cfg.session_power_w or [0, 0, 0], strict=False):
            spin.setValue(w)
        # A saved "keep what is in force" is 0: show the real value again. Hidden,
        # the next showEvent does it (building the tab reads nothing).
        if self.isVisible():
            QTimer.singleShot(0, self._refresh_session_current)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _can_start_session(self) -> bool:
        """Refusals shared by Start tuning and Re-test changes."""
        if start_guard.refuses(self):
            return False
        if not self._db or not self._topology:
            QMessageBox.warning(self, "Error", "Database or topology not available")
            return False

        blocked = cpu_online.cores_blocked()
        if blocked:
            QMessageBox.warning(self, "Cores switched off", blocked)
            return False

        if self._service_view or svc.service_running():
            QMessageBox.warning(
                self,
                "Session Active",
                "Tuning runs in the background service. Pause or abort it before starting a new session.",
            )
            return False

        if self._engine is not None and (self._engine.status in ACTIVE_STATUSES or self._engine.status == "paused"):
            QMessageBox.warning(
                self,
                "Session Active",
                "A tuner session is already active or paused. Resume or abort it before starting a new one.",
            )
            return False

        if not self._smu or not self._smu.is_available():
            QMessageBox.warning(
                self,
                "SMU Not Available",
                "The ryzen_smu kernel module is not loaded.\n\n"
                "The auto-tuner requires SMU access to write Curve Optimizer values.\n"
                "Load the module with: sudo modprobe ryzen_smu",
            )
            return False
        return True

    def _on_start(self) -> None:
        if not access_dialog.ensure_access(self, "start Curve Optimizer tuning"):
            return
        if not self._can_start_session():
            return

        reply = QMessageBox.warning(
            self,
            "Start Auto-Tuner",
            "The Auto-Tuner tries different Curve Optimizer values on each core. "
            "The PC may become unstable, freeze or crash while it does.\n\n"
            "Positive values raise the voltage and can wear out or damage the "
            "processor (especially X3D models with V-Cache).\n\n"
            f"Values {CO_RESETS}.\n\n"
            "Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        backend = self._get_backend()
        if backend is None:
            return

        config = self._config_to_start()
        if config is None:
            return
        self._run_engine(backend, config)

    def _run_engine(self, backend, config: TunerConfig, spec: dict | None = None) -> bool:
        """Start a session (or a re-test from ``spec``) here or in the service.
        Per-core clock limits are lifted first (asked) and come back when the
        run ends, or at once when it does not start."""
        if not core_limits_prompt.clear_for_run(self):
            return False
        started = False
        try:
            started = self._start_engine(backend, config, spec)
        finally:
            if not started:
                core_limits_prompt.put_back(self)
        return started

    def _start_engine(self, backend, config: TunerConfig, spec: dict | None = None) -> bool:
        if self._auto_resume_check.isChecked():
            fields = {"config": config.to_json()}
            if spec is not None:
                fields["retest_spec"] = spec
            return bool(self._start_via_service("start", **fields))
        if not self._take_tuner_lock():
            return False
        self._engine = TunerEngine(
            db=self._db,
            topology=self._topology,
            smu=self._smu,
            backend=backend,
            config=config,
        )
        self._wire_engine()
        if spec is None:
            self._engine.start()
        else:
            self._engine.start_retest(spec)
        if self._engine.status not in ACTIVE_STATUSES:
            what = "re-test" if spec is not None else "session"
            self._not_started()
            QMessageBox.warning(
                self,
                "Tuner Did Not Start",
                f"The engine refused to start the {what} — see the log for the reason.",
            )
            return False
        self._set_running_state(True)

        # Initialize table with all cores
        for core_id in self._engine.core_states:
            self._update_core_row(core_id)
        # The side panel only hears about changes: show what the session already holds.
        self._sync_core_sidebar()
        return True

    def start_clock_retest(self, spec: dict) -> bool:
        """Re-test at a raised clock from backed-off values (see tuner.clock_raise)."""
        return self._start_from_raise(spec=spec)

    def start_deeper(self, offsets: dict[int, int]) -> bool:
        """A normal tune that searches deeper again from backed-off values."""
        return self._start_from_raise(offsets=offsets)

    def _start_from_raise(self, *, spec: dict | None = None, offsets: dict[int, int] | None = None) -> bool:
        if not access_dialog.ensure_access(self, "start clock tuning"):
            return False
        from corecycler.tuner import clock_raise

        if not self._can_start_session():
            return False
        backend = self._get_backend()
        if backend is None:
            return False
        config = self._config_to_start()
        if config is None:
            return False
        if offsets is not None:
            config = clock_raise.deeper_config(config, offsets)
        errors = config.validate()
        if errors:
            QMessageBox.warning(self, "Invalid Configuration", "\n".join(errors))
            return False
        return self._run_engine(backend, config, spec)

    def _on_retest(self) -> None:
        plan, snapshot = self._retest_plan, self._retest_snapshot
        chosen = [key for key, box in self._retest_checks.items() if box.isChecked()]
        if plan is None or snapshot is None or not chosen:
            return
        if not self._can_start_session():
            return
        reply = QMessageBox.warning(
            self,
            "Re-test changes",
            "The re-test applies the tested Curve Optimizer values and runs only the ticked tests. "
            "A core that fails is backed off toward stock and confirmed again.\n\n"
            f"Values {CO_RESETS}.\n\n"
            "Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        backend = self._get_backend()
        if backend is None:
            return
        config = self._config_to_start()
        if config is None:
            return
        spec = rt.build_spec(plan, snapshot, chosen)
        self._run_engine(backend, config, spec)

    def _refresh_retest_panel(self) -> None:
        """Load the newest tested setup and read the current one once (CO values
        applied now, versions, Fmax and power limits; all read-only)."""
        self._retest_snapshot = None
        self._retest_setup = None
        row = tp.get_latest_snapshot(self._db) if self._db and self._topology else None
        snapshot = rt.load_snapshot(row["snapshot_json"]) if row else None
        if snapshot is None:
            self._retest_plan = None
            self._retest_panel.setVisible(False)
            return
        offsets: dict[int, int | None] = {}
        if self._smu is not None and self._smu.is_available():
            proven = sorted(rt.proven_offsets(snapshot))
            try:
                offsets = self._smu.get_co_offsets(proven)
            except Exception as e:
                log.warning("Re-test: CO read failed: %s", e)
                offsets = dict.fromkeys(proven)
        env, fmax, power = rt.capture_setup(self._topology.model_name)
        self._retest_snapshot = snapshot
        self._retest_setup = (offsets, env, fmax, power)
        self._update_retest_plan()

    def _update_retest_plan(self) -> None:
        """Re-plan against the settings in the panel (cheap: no hardware reads)."""
        if self._retest_snapshot is None or self._retest_setup is None:
            return
        offsets, env, fmax, power = self._retest_setup
        current = rt.build_snapshot(
            self._get_config(), offsets, env=env, fmax_mhz=fmax, power=power, available=_tool_installed
        )
        plan = rt.plan_retest(self._retest_snapshot, current)
        unticked = {key for key, box in self._retest_checks.items() if not box.isChecked()}
        for box in self._retest_checks.values():
            self._retest_items.removeWidget(box)
            box.deleteLater()
        self._retest_checks = {}
        for item in plan.items:
            box = QCheckBox(f"{item.label} (~{format_duration(item.seconds)})")
            box.setChecked(item.key not in unticked)
            box.toggled.connect(self._update_retest_estimate)
            self._retest_items.addWidget(box)
            self._retest_checks[item.key] = box
        if plan.changes:
            self._retest_changes.setText("\n".join(f"\u2022 {c}" for c in plan.changes))
        else:
            self._retest_changes.setText("Everything already tested.")
        self._retest_warning.setText("\n".join(plan.warnings))
        self._retest_warning.setVisible(bool(plan.warnings))
        self._retest_plan = plan
        self._update_retest_estimate()
        busy = self._engine is not None and (self._engine.status in ACTIVE_STATUSES or self._engine.status == "paused")
        self._retest_panel.setVisible(not busy)

    def _update_retest_estimate(self, *_args) -> None:
        chosen = [key for key, box in self._retest_checks.items() if box.isChecked()]
        if self._retest_plan is None or self._retest_plan.nothing_to_test:
            self._retest_estimate.setText("")
        else:
            self._retest_estimate.setText(f"Estimated: ~{format_duration(self._retest_plan.seconds(chosen))}")
        busy = self._engine is not None and (self._engine.status in ACTIVE_STATUSES or self._engine.status == "paused")
        self._retest_btn.setEnabled(bool(chosen) and not busy)

    def _on_pause(self) -> None:
        if self._service_view:
            try:
                svc.request_pause()
            except OSError as e:
                QMessageBox.warning(self, "Pause", f"Could not ask the background service to pause: {e}")
                return
            self._pause_btn.setEnabled(False)
            self._status_label.setText("Status: Pause requested \u2014 the service stops after the current test")
            return
        if self._engine:
            self._engine.pause()
            self._pause_btn.setEnabled(False)
            self._resume_btn.setEnabled(True)

    def _on_resume(self) -> None:
        # If we have an active paused engine, resume it directly
        if self._engine and self._engine.session_id and self._engine.status == "paused":
            self._resume_session(self._engine.session_id)
            return

        # Otherwise show session picker from DB
        if not self._db:
            return
        sessions = self._db.list_recoverable_tuner_sessions()
        if not sessions:
            QMessageBox.information(self, "No Sessions", "No recoverable tuner sessions found.")
            return
        if len(sessions) == 1 and sessions[0].status != "quarantined":
            # Only one, and nothing about it needs a warning — resume it directly
            self._resume_session(sessions[0].id)
            return

        # Multiple sessions — show picker dialog
        dialog = QDialog(self)
        dialog.setWindowTitle("Resume Tuner Session")
        dialog.setMinimumWidth(500)
        dlg_layout = QVBoxLayout(dialog)
        dlg_layout.addWidget(QLabel("Select a session to resume:"))

        session_list = QListWidget()
        session_list.setProperty("copyable_keep_selection", True)
        for sess in sessions:
            core_states = tp.load_core_states(self._db, sess.id)
            total = len(core_states)
            confirmed = sum(1 for cs in core_states.values() if cs.phase in (TunerPhase.CONFIRMED, TunerPhase.HARDENED))
            started = format_local(sess.created_at) if sess.created_at else "?"
            last = format_local(sess.updated_at) if sess.updated_at else started
            label = (
                f"#{sess.id}  started {started}  last {last}  "
                f"[{status_label(sess.status)}]  "
                f"{confirmed}/{total} cores confirmed  "
                f"({sess.cpu_model[:30] if sess.cpu_model else '?'})"
            )
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, sess.id)
            session_list.addItem(item)
        session_list.setCurrentRow(0)
        dlg_layout.addWidget(session_list)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        dlg_layout.addWidget(buttons)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected = session_list.currentItem()
        if selected is None:
            return
        session_id = selected.data(Qt.ItemDataRole.UserRole)
        chosen = next((s for s in sessions if s.id == session_id), None)
        if chosen is not None and chosen.status == "quarantined" and not self._confirm_quarantined(chosen):
            return
        self._resume_session(session_id)

    def _confirm_quarantined(self, session) -> bool:
        """A quarantined session is only ever re-opened deliberately."""
        return (
            QMessageBox.question(
                self,
                "Session was quarantined",
                f"Session #{session.id} was stopped for safety (quarantined): the PC crashed "
                f"{session.resume_crash_streak} times when its values were set again.\n\n"
                "Resuming keeps all results, but only sets values this PC has already survived; "
                "cores without one go back to stock (0). If it is stopped like this again, the safe "
                "values are closer to 0 than the search assumed.\n\n"
                "Resume it?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def resume_from_history(self, session_id: int) -> None:
        """Resume a session picked in the History tab (aborted ones included)."""
        if self.is_running:
            QMessageBox.information(self, "Resume", "Tuning is running. Pause or abort it first.")
            return
        session = tp.get_session(self._db, session_id) if self._db else None
        if session is None:
            return
        if session.status == "quarantined" and not self._confirm_quarantined(session):
            return
        self._resume_session(session_id)

    def _resume_session(self, session_id: int) -> None:
        """Resume a specific tuner session by ID."""
        if start_guard.refuses(self):
            return
        blocked = cpu_online.cores_blocked()
        if blocked:
            QMessageBox.warning(self, "Cores switched off", blocked)
            return
        if self._service_view or svc.service_running():
            QMessageBox.warning(self, "Session Active", "Tuning already runs in the background service.")
            return
        if not core_limits_prompt.clear_for_run(self):
            return
        try:
            self._resume_now(session_id)
        finally:
            running = self._engine is not None and self._engine.status in ACTIVE_STATUSES
            if not (self._service_view or running):
                core_limits_prompt.put_back(self)

    def _limits_agreed(self, session_id: int) -> bool | None:
        """None: no limit is lower now than in the session. Else whether the user wants the session's back."""
        from corecycler.tuner import session_limits

        session = tp.get_session(self._db, session_id) if self._db else None
        limits = svc.parse_limits(session.limits_json) if session is not None else {}
        if not limits:
            return None
        fmax, power = rt.read_limits()
        now = {"fmax_mhz": fmax, **power}
        chosen = session_limits.chosen_limits(TunerConfig.from_json(session.config_json))
        chosen = session_limits.LimitsBefore("cpu").unchanged(chosen, now, after_sleep=True)
        lower, unknown = session_limits.lowered(limits, chosen, now)
        if unknown or not lower:  # unknown: the session waits and says so
            return None
        reply = QMessageBox.question(
            self,
            "Resume",
            f"Limits are lower now than when this session started: {', '.join(lower)}.\n\n"
            "A restart or sleep can do that too. Set the session's limits again and resume?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _resume_now(self, session_id: int) -> None:
        finishing = self._engine is not None and self._engine.test_in_flight is True
        agreed = None if finishing else self._limits_agreed(session_id)  # that only cancels the pause
        if agreed is False:
            return
        if self._auto_resume_check.isChecked():
            if self._engine is not None:
                if self._engine.test_in_flight or self._engine.status in ACTIVE_STATUSES:
                    QMessageBox.warning(
                        self, "Resume", "The current test is still finishing. Try again when it has stopped."
                    )
                    return
                # Hand the paused session over to the service.
                CoresBefore().over()
                self._engine = None
                self._release_tuner_lock()
            self._start_via_service(
                "resume", session_id=session_id, **({"limits_approved": True} if agreed else {})
            )
            return
        if not self._smu or not self._smu.is_available():
            QMessageBox.warning(
                self,
                "SMU Not Available",
                "The ryzen_smu kernel module is not loaded.\n\n"
                "The auto-tuner requires SMU access to write Curve Optimizer values.\n"
                "Load the module with: sudo modprobe ryzen_smu",
            )
            return

        # Create engine if needed (cold start resume)
        if self._engine is None:
            if not self._db or not self._topology:
                QMessageBox.warning(self, "Error", "Database or topology not available")
                return
            backend = self._get_backend()
            if backend is None:
                return
            self._engine = TunerEngine(
                db=self._db,
                topology=self._topology,
                smu=self._smu,
                backend=backend,
            )
            self._wire_engine()

        # The stop temperature is an app setting, not part of the saved session.
        self._engine.stop_temperature_c = float(self._stop_temp_spin.value())

        # The engine runs the session's SAVED config — mirror it into the
        # config panel so the boxes show what is actually being executed.
        session = tp.get_session(self._db, session_id) if self._db else None
        if session is not None:
            self._apply_config_to_ui(TunerConfig.from_json(session.config_json))
        log.info("Resuming tuner session %d with its saved config", session_id)
        for event in tp.get_events(self._db, session_id, limit=20):
            log.info(
                "[tuner] story: %s %s",
                format_local(event.get("timestamp", "")),
                event.get("message", ""),
            )
        if not self._take_tuner_lock():
            return
        self._engine.limits_approved = bool(agreed)
        self._engine.resume(session_id)
        if self._engine.status not in ACTIVE_STATUSES:
            self._not_started()
            QMessageBox.warning(
                self,
                "Resume Did Not Start",
                "The engine did not resume — see the log for the reason.",
            )
            return
        self._set_running_state(True)

        # Initialize table with all cores
        for core_id in self._engine.core_states:
            self._update_core_row(core_id)
        # The side panel only hears about changes: show what the session already holds.
        self._sync_core_sidebar()

    def _sync_core_sidebar(self) -> None:
        """Show every core's saved phase and offset in the side panel."""
        if self._engine is None:
            return
        for core_id, cs in self._engine.core_states.items():
            state = "testing" if core_id == self._active_test_core else _PHASE_TO_GRID.get(cs.phase, "pending")
            self.tuner_core_testing.emit(core_id, state)
            self.tuner_core_info.emit(core_id, cs.current_offset, cs.phase)

    def _on_abort(self) -> None:
        if self._service_view:
            ok, msg = TunerService().stop()
            if not ok:
                QMessageBox.warning(self, "Abort", msg)
                return
            self._abort_btn.setEnabled(False)
            self._pause_btn.setEnabled(False)
            self._status_label.setText("Status: Aborting \u2014 the service reverts every core to its baseline")
            return
        if self._engine:
            self._engine.abort()
            self._release_tuner_lock()
            self._set_running_state(False)
            # Reset core sidebar states to each core's actual phase — abort
            # doesn't emit core_state_changed, and a blanket "pending" lied
            # about confirmed/hardened cores.
            # Stop elapsed timer
            self._active_test_core = None
            self._sync_core_sidebar()
            self._tuner_timer.stop()

    def _on_validate(self) -> None:
        if not self._engine or not self._engine.session_id or start_guard.refuses(self):
            return
        backend = self._get_backend()
        if backend is None:
            return
        if not core_limits_prompt.clear_for_run(self):
            return
        if not self._take_tuner_lock():
            core_limits_prompt.put_back(self)
            return
        self._engine.stop_temperature_c = float(self._stop_temp_spin.value())
        self._engine.validate_profile(self._engine.session_id)
        if self._engine.status not in ACTIVE_STATUSES:
            self._not_started()
            core_limits_prompt.put_back(self)  # it did not start: the limits come back now
            QMessageBox.warning(
                self,
                "Validation Did Not Start",
                "The engine refused to validate — see the log for the reason.",
            )
            return
        self._set_running_state(True)

    def _on_export(self) -> None:
        """Export confirmed CO profile to a JSON file."""
        if not self._engine or not self._engine.session_id or not self._db:
            return
        profile = tp.get_best_profile(self._db, self._engine.session_id)
        if not profile:
            QMessageBox.information(self, "Export", "No confirmed cores to export")
            return

        from corecycler.config.paths import user_home
        from corecycler.config.settings import save_co_profile

        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export CO Profile",
            str(user_home() / "co-profile-tuner.json"),
            "JSON (*.json)",
        )
        if not path:
            return

        cpu_model = ""
        if self._topology:
            cpu_model = self._topology.model_name

        try:
            save_co_profile(profile, Path(path), cpu_model=cpu_model, source="auto-tuner")
            QMessageBox.information(self, "Exported", f"CO profile exported to {path}")
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to export: {e}")

    # ------------------------------------------------------------------
    # Engine signals
    # ------------------------------------------------------------------

    def _wire_engine(self) -> None:
        if not self._engine:
            return
        self._engine.core_state_changed.connect(self._on_core_state_changed)
        self._engine.worker_started.connect(self._on_worker_started)
        self._engine.test_completed.connect(self._on_test_completed)
        self._engine.session_completed.connect(self._on_session_completed)
        self._engine.status_changed.connect(self._on_status_changed)
        self._engine.progress_updated.connect(self._on_progress_updated)
        self._engine.log_message.connect(self._on_log_message)
        self._engine.co_drift_detected.connect(self._on_co_drift)
        self._engine.validation_progress.connect(self._on_validation_progress)

    @Slot(str)
    def _on_co_drift(self, drift_json: str) -> None:
        """Warn user that SMU CO values differ from session baselines."""
        drift = json.loads(drift_json)
        lines = [
            f"Core {cid}: tuner last wrote {v['expected']}, found {v['actual']}"
            for cid, v in sorted(drift.items(), key=lambda x: int(x[0]))
        ]
        QMessageBox.warning(
            self,
            "CO Drift Detected",
            "CO offsets in the SMU differ from what the tuner last wrote — "
            "something outside the tuner changed them (Curve Optimizer tab, "
            "another tool).\n\n"
            "The session's own values will be re-applied before testing resumes.\n\n" + "\n".join(lines),
        )

    @Slot(int, str, int)
    def _on_core_state_changed(self, core_id: int, phase: str, offset: int) -> None:
        self._update_core_row(core_id)
        grid_state = _PHASE_TO_GRID.get(phase, "pending")

        # Only override to "testing" if this core is actively being tested.
        # _active_test_core is cleared in _on_test_completed (which fires
        # before _advance_core), so post-test state changes won't re-apply
        # the "testing" highlight to a core that just finished.
        if core_id == self._active_test_core:
            grid_state = "testing"

        self.tuner_core_testing.emit(core_id, grid_state)
        self.tuner_core_info.emit(core_id, offset, phase)

    @Slot(int)
    def _on_worker_started(self, core_id: int) -> None:
        """Mark exactly this core as 'testing' in the sidebar."""
        # Revert previous active core to its phase-appropriate state
        if self._active_test_core is not None and self._active_test_core != core_id:
            prev_cs = self._engine.core_states.get(self._active_test_core) if self._engine else None
            if prev_cs:
                prev_state = _PHASE_TO_GRID.get(prev_cs.phase, "pending")
                self.tuner_core_testing.emit(self._active_test_core, prev_state)

        self._active_test_core = core_id
        self.tuner_core_testing.emit(core_id, "testing")
        import time

        self._test_start_time = time.monotonic()
        if not self._tuner_timer.isActive():
            self._tuner_timer.start(1000)

    @Slot(int, int, bool)
    def _on_test_completed(self, core_id: int, offset: int, passed: bool) -> None:
        # Clear active test core BEFORE advance_core emits core_state_changed.
        # Without this, the state_changed handler still overrides to "testing"
        # for the just-finished core, causing brief dual-highlight in the sidebar.
        if self._active_test_core == core_id:
            self._active_test_core = None
            self._tuner_timer.stop()
        self._update_core_row(core_id)
        self._add_log_entry(core_id, offset, passed)

    @Slot(str)
    def _on_session_completed(self, profile_json: str) -> None:
        profile = json.loads(profile_json) if profile_json else {}
        self._active_test_core = None
        self._tuner_timer.stop()
        self._set_running_state(False)
        self._validate_btn.setEnabled(bool(profile))
        self._export_btn.setEnabled(bool(profile))
        self._refresh_retest_panel()
        self._notify(
            "Tuning complete",
            f"{len(profile)} core(s) confirmed. Load the profile from the Curve Optimizer or History tab. "
            f"{self._show_limits_note()}".strip(),
        )

    def _show_limits_note(self) -> str:
        """What became of the session's Fmax and power limits, once it ended."""
        note = self._engine.limits_note if self._engine is not None and not self.is_running else ""
        self._limits_note.setText(note)
        self._limits_note.setVisible(bool(note))
        return note

    def _notify(self, title: str, body: str, *, urgency: str = "normal") -> None:
        # A notification must never take the app down: swallow any failure
        # (module missing, no D-Bus, no daemon) — the tune result already
        # stands by the time this runs.
        try:
            from corecycler.config.settings import load_settings

            if not load_settings().notify_on_completion:
                return
            from corecycler.notify import desktop_notify

            desktop_notify(title, body, urgency=urgency)
        except Exception:
            log.debug("desktop notification failed", exc_info=True)

    @Slot(str)
    def _on_status_changed(self, status: str) -> None:
        if status == "validating":
            self._status_label.setText("Status: Validating")
        else:
            self._status_label.setText(f"Status: {status_label(status)}")
            # Clear validation progress when leaving validation
            self._progress_label.setText("")
        # The engine pauses ITSELF on apparatus/SMU/startup faults ("fix the
        # cause, then Resume") — the buttons must follow the engine's status,
        # or every self-pause is a dead end with Resume greyed out.
        if status == "paused":
            self._pause_btn.setEnabled(False)
            self._resume_btn.setEnabled(True)
        elif status in ("running", "validating", "hunting"):
            self._pause_btn.setEnabled(True)
            self._resume_btn.setEnabled(False)
            self._abort_btn.setEnabled(True)
        elif status in ("idle", "quarantined"):
            self._active_test_core = None
            self._tuner_timer.stop()
            self._release_tuner_lock()
            self._set_running_state(False)
            # An aborted or stopped session can still be picked up: keep Resume live.
            self._check_resume()
            if self._engine is not None:
                for core_id, cs in self._engine.core_states.items():
                    self.tuner_core_testing.emit(core_id, _PHASE_TO_GRID[cs.phase])
                    self.tuner_core_info.emit(core_id, cs.current_offset, cs.phase)
            if status == "quarantined":
                self._notify(
                    "Tuning quarantined",
                    "The machine kept crashing on resume — the profile is "
                    "unsafe and every core was forced to stock. Investigate "
                    "before retrying.",
                    urgency="critical",
                )
        self._refresh_session_summary()

    @Slot(int, int, int)
    def _on_validation_progress(self, stage: int, current: int, total: int) -> None:
        """Update status and progress labels during multi-core validation."""
        stage_names = {
            1: "per-core",
            2: "all-core",
            3: "half-core",
            4: "transitions",
            5: "spectrum",
            6: "memory",
            7: "soak",
        }
        stage_name = stage_names.get(stage, f"stage {stage}")
        self._status_label.setText(f"Status: Validating S{stage} ({stage_name})")
        self._progress_label.setText(f"S{stage}: {current}/{total}")

    @Slot(int, int)
    def _on_progress_updated(self, done: int, total: int) -> None:
        self._progress_label.setText(f"{done}/{total} cores confirmed")

    @Slot(str)
    def _on_log_message(self, msg: str) -> None:
        log.info("[tuner] %s", msg)

    def _tick_tuner(self) -> None:
        if self._active_test_core is not None:
            import time

            elapsed = time.monotonic() - self._test_start_time
            self.tuner_core_elapsed.emit(self._active_test_core, elapsed)
        elif self._engine is None or self._engine.status == "idle":
            self._tuner_timer.stop()

    # ------------------------------------------------------------------
    # Table updates
    # ------------------------------------------------------------------

    def _update_core_row(self, core_id: int) -> None:
        if not self._engine:
            return
        cs = self._engine.core_states.get(core_id)
        if cs is None:
            return
        self._fill_core_row(cs, self._engine.session_id)

    def _fill_core_row(self, cs, session_id: int | None) -> None:
        core_id = cs.core_id
        # Find or create row
        row = self._find_core_row(core_id)
        if row < 0:
            row = self._core_table.rowCount()
            self._core_table.insertRow(row)

        core_info = self._topology.cores.get(core_id) if self._topology else None
        ccd = core_info.ccd if core_info else None

        items = [
            str(core_id),
            str(ccd) if ccd is not None else "-",
            phase_label(cs.phase),
            str(cs.current_offset),
            str(cs.best_offset) if cs.best_offset is not None else "-",
            str(self._count_tests(core_id, session_id)),
            self._last_result(core_id, session_id),
            str(cs.crash_count),
            str(cs.thermal_aborts),
        ]

        color = QColor(theme.PHASE_COLORS[cs.phase])
        for col, text in enumerate(items):
            item = QTableWidgetItem(text)
            item.setForeground(color)
            self._core_table.setItem(row, col, item)

    def _find_core_row(self, core_id: int) -> int:
        for row in range(self._core_table.rowCount()):
            item = self._core_table.item(row, 0)
            if item and item.text() == str(core_id):
                return row
        return -1

    @staticmethod
    def _real_test_count(entries: list[dict]) -> int:
        """Count real stress tests, excluding synthetic crash-on-resume rows.

        A crash recovered on resume is logged with duration=None (it records a
        reboot, not a stress run); counting it inflates "Tests Run".
        """
        return sum(1 for e in entries if e.get("duration_seconds") is not None)

    def _count_tests(self, core_id: int, session_id: int | None = None) -> int:
        session_id = session_id or (self._engine.session_id if self._engine else None)
        if not self._db or not session_id:
            return 0
        entries = tp.get_test_log(self._db, session_id, core_id=core_id)
        return self._real_test_count(entries)

    def _last_result(self, core_id: int, session_id: int | None = None) -> str:
        session_id = session_id or (self._engine.session_id if self._engine else None)
        if not self._db or not session_id:
            return "-"
        entries = tp.get_test_log(self._db, session_id, core_id=core_id)
        if not entries:
            return "-"
        return "PASS" if entries[-1]["passed"] else "FAIL"

    def _add_log_entry(self, core_id: int, offset: int, passed: bool) -> None:
        if not self._db or not self._engine or not self._engine.session_id:
            return
        entries = tp.get_test_log(self._db, self._engine.session_id, core_id=core_id)
        if not entries:
            return
        entry = entries[-1]

        # If a core is selected, only show entries for that core
        if self._selected_core is not None and core_id != self._selected_core:
            return

        MAX_LOG_ROWS = 2000
        if self._log_table.rowCount() > MAX_LOG_ROWS:
            self._log_table.removeRow(0)  # Remove oldest

        row = self._log_table.rowCount()
        self._log_table.insertRow(row)
        items = [
            format_local(entry.get("tested_at", "")),
            str(core_id),
            str(offset),
            entry.get("phase", ""),
            "PASS" if passed else "FAIL",
            f"{entry.get('duration_seconds', 0):.1f}s" if entry.get("duration_seconds") else "-",
            entry.get("error_message", "") or "",
        ]
        color = QColor(theme.COLOR_PASS) if passed else QColor(theme.COLOR_FAIL)
        for col, text in enumerate(items):
            item = QTableWidgetItem(text)
            if col == 4:  # Result column
                item.setForeground(color)
            self._log_table.setItem(row, col, item)

        self._log_table.scrollToBottom()

    @Slot(int, int, int, int)
    def _on_core_selected(self, row: int, col: int, prev_row: int, prev_col: int) -> None:
        item = self._core_table.item(row, 0)
        if item:
            self._selected_core = int(item.text())
            self._log_filter_label.setText(f"(core {self._selected_core})")
            self._refresh_log_table()
        else:
            self._selected_core = None
            self._log_filter_label.setText("(all cores)")
            self._refresh_log_table()

    def _refresh_log_table(self) -> None:
        """Rebuild the log table based on the selected core filter."""
        self._log_table.setRowCount(0)
        session_id = self._engine.session_id if self._engine else self._service_session_id
        if not self._db or not session_id:
            return

        entries = tp.get_test_log(
            self._db,
            session_id,
            core_id=self._selected_core,
        )
        for entry in entries:
            row = self._log_table.rowCount()
            self._log_table.insertRow(row)
            passed = bool(entry["passed"])
            items = [
                format_local(entry.get("tested_at", "")),
                str(entry["core_id"]),
                str(entry["offset_tested"]),
                entry.get("phase", ""),
                "PASS" if passed else "FAIL",
                f"{entry.get('duration_seconds', 0):.1f}s" if entry.get("duration_seconds") else "-",
                entry.get("error_message", "") or "",
            ]
            color = QColor(theme.COLOR_PASS) if passed else QColor(theme.COLOR_FAIL)
            for col_idx, text in enumerate(items):
                item = QTableWidgetItem(text)
                if col_idx == 4:
                    item.setForeground(color)
                self._log_table.setItem(row, col_idx, item)

    # ------------------------------------------------------------------
    # Clipboard
    # ------------------------------------------------------------------

    def _install_copy_shortcut(self, table: QTableWidget) -> None:
        """Add Ctrl+C support to a QTableWidget — copies selected rows as TSV."""
        shortcut = QShortcut(QKeySequence.StandardKey.Copy, table)
        shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        shortcut.activated.connect(lambda: self._copy_table_selection(table))

    def _copy_table_selection(self, table: QTableWidget) -> None:
        """Copy selected rows (or all rows if none selected) as tab-separated text."""
        if isinstance(table, FoldedTable):
            rows = table.selectedLogicalRows()
        else:
            rows = sorted({idx.row() for idx in table.selectedIndexes()})
        if not rows:
            rows = list(range(table.rowCount()))
        if not rows:
            return

        # Header
        headers = []
        for col in range(table.columnCount()):
            h = table.horizontalHeaderItem(col)
            headers.append(h.text() if h else "")
        lines = ["\t".join(headers)]

        # Data
        for row in rows:
            cells = []
            for col in range(table.columnCount()):
                item = table.item(row, col)
                cells.append(item.text() if item else "")
            lines.append("\t".join(cells))

        clipboard = QApplication.clipboard()
        if clipboard:
            clipboard.setText("\n".join(lines))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _has_recoverable_session(self) -> bool:
        if not self._db:
            return False
        try:
            return bool(self._db.list_recoverable_tuner_sessions(limit=1))
        except Exception as e:  # an unreadable history must not break the buttons
            log.info("Recoverable sessions not readable: %s", e)
            return False

    def _set_running_state(self, running: bool) -> None:
        if not running:  # the run ended: its test caps and CO are undone; lifted per-core limits come back
            core_limits_prompt.put_back(self)
        self._start_btn.setEnabled(not running)
        self._pause_btn.setEnabled(running)
        # Stopped: Resume stays live while any session can be picked up again.
        self._resume_btn.setEnabled(not running and self._has_recoverable_session())
        self._abort_btn.setEnabled(running)
        self._config_container.setEnabled(not running)
        if running:
            self._retest_panel.setVisible(False)
            self._retest_btn.setEnabled(False)
        else:
            self._update_retest_estimate()
        if running:
            self._validate_btn.setEnabled(False)
            self._export_btn.setEnabled(False)
        self.tuner_running_changed.emit(running)

    def _get_backend(self) -> StressBackend | None:
        if self._backend_factory:
            backend = self._backend_factory(self._backend_combo.currentText())
        else:
            from corecycler.engine.backends import get_backend

            name = self._backend_combo.currentText()
            try:
                backend = get_backend(name)
            except KeyError:
                QMessageBox.warning(self, "Error", f"Unknown backend: {name}")
                return None

        if backend and not backend.is_available() and not ensure_tool(self, self._backend_combo.currentText()):
            return None
        return backend

    def _check_resume(self) -> None:
        """Check for active tuner sessions on startup."""
        if not self._db:
            return
        sessions = self._db.list_recoverable_tuner_sessions()
        if sessions:
            in_flight = [s for s in sessions if s.status in RESUMABLE_STATUSES]
            if len(in_flight) == 1:
                text = f"Status: RECOVERABLE SESSION #{in_flight[0].id} \u2014 click Resume to continue"
            elif in_flight:
                text = f"Status: {len(in_flight)} RECOVERABLE SESSIONS \u2014 click Resume to pick one"
            else:
                last = sessions[0]
                text = (
                    f"Status: LAST SESSION #{last.id} ENDED "
                    f"{status_label(last.status).upper()} \u2014 click Resume to re-open it"
                )
            self._status_label.setText(text)
            self._resume_btn.setEnabled(True)
        self._refresh_session_summary()
        self._refresh_retest_panel()

    def _refresh_session_summary(self) -> None:
        """Show what the newest unfinished session looks like, straight from the DB,
        and keep the Resume/Start tooltips in step with it."""
        self._show_limits_note()
        if not self._db:
            return
        recoverable = self._db.list_recoverable_tuner_sessions(limit=1)
        if recoverable:
            self._resume_btn.setToolTip(
                f"Continue session #{recoverable[0].id} ({status_label(recoverable[0].status)}) from where it stopped."
            )
        else:
            self._resume_btn.setToolTip("No unfinished session to resume.")
        busy = self._service_view or (
            self._engine is not None and (self._engine.status in ACTIVE_STATUSES or self._engine.status == "paused")
        )
        latest = tp.get_latest_session(self._db)
        if busy or latest is None or latest.status not in RESUMABLE_STATUSES:
            self._summary_panel.setVisible(False)
            if not busy and latest is not None:
                # Read-only view of the newest session's per-core results.
                self._core_table.setRowCount(0)
                for cs in tp.load_core_states(self._db, latest.id).values():
                    self._fill_core_row(cs, latest.id)
            return
        sid = latest.id
        started = format_local(latest.created_at) if latest.created_at else "?"
        activity = self._db.latest_session_activity(sid)
        last = format_local(activity) if activity else started
        self._summary_header.setText(
            f"Unfinished session {sid} \u2014 started {started}, last activity {last}, "
            f"status {status_label(latest.status)}"
        )
        if _rebooted_since(activity):
            crash = (
                "the PC rebooted since then, so the core that was under test "
                "is treated as a possible crash and backed off"
            )
        else:
            crash = (
                "the PC has not rebooted since then, so the app stopping is not "
                "counted as a crash and the core that was under test is simply re-tested"
            )
        advice = f"Resume continues from here ({crash}). Start tuning begins a new session from your settings."
        if LimitsBefore("cpu").load() is not None:
            advice += (
                " Fmax or power limits from a session may still be set: Resume and then Abort puts the earlier "
                "ones back, and sleep or a restart resets them."
            )
        self._summary_advice.setText(advice)
        states = tp.load_core_states(self._db, sid)
        under_test = {cs.core_id: cs.current_offset for cs in states.values() if cs.in_test}
        for core_id, value in tp.journal_suspects(self._db, sid):
            under_test.setdefault(core_id, value)
        if under_test:
            what = ", ".join(f"core {c} was being tested at {o}" for c, o in sorted(under_test.items()))
            self._summary_stopped.setText(f"When the app stopped: {what}.")
        else:
            self._summary_stopped.setText("When the app stopped: no core was under test.")
        self._summary_service.setText(self._service_summary(latest))
        self._summary_events.setPlainText(
            "\n".join(
                f"{format_local(e.get('timestamp', ''))} {e.get('message', '')}"
                for e in tp.get_events(self._db, sid, limit=10)
            )
        )
        self._core_table.setRowCount(0)
        for cs in states.values():
            self._fill_core_row(cs, sid)
        self._fill_resume_table(sid, states)
        self._summary_panel.setVisible(True)

    def _fill_resume_table(self, sid: int, states: dict) -> None:
        from corecycler.tuner import manual

        lo, hi = manual.co_limits(self._smu)
        self._summary_session_id = sid
        self._resume_spins = {}
        self._resume_proven = {}
        tiles = []
        for core, cs in sorted(states.items()):
            proven = manual.proven_value(cs)
            self._resume_proven[core] = proven
            note = ""
            if cs.user_offset is not None:
                untested = cs.phase == TunerPhase.CONFIRMING and cs.best_offset == cs.user_offset
                note = f"user edit {cs.user_offset}" + (" (untested)" if untested else "")
            tiles.append(CoreTileData(core, cs.phase, proven, lo, hi, note))
        self._resume_spins = self._resume_grid.set_tiles(tiles)

    def resume_edits(self) -> dict[int, int]:
        """Typed Resume from values that differ from the proven ones."""
        return {c: sp.value() for c, sp in self._resume_spins.items() if sp.value() != self._resume_proven.get(c)}

    def _apply_resume_edits(self) -> None:
        from corecycler.tuner import manual

        sid = self._summary_session_id
        edits = self.resume_edits()
        if sid is None or not self._db or not edits:
            return
        busy = svc.service_running() or (self._engine is not None and self._engine.status in ACTIVE_STATUSES)
        if busy:
            QMessageBox.warning(self, "Session Active", "Stop the running session before editing resume values.")
            return
        lines = []
        for core, value in sorted(edits.items()):
            proven = self._resume_proven[core]
            if value < proven:
                lines.append(f"Core {core}: {value} is beyond the proven {proven}: untested, confirmed first")
            else:
                lines.append(f"Core {core}: {value} is closer to 0 than {proven}: searches further from there")
        ask = QMessageBox.question(self, "Resume values", "\n".join(lines) + "\n\nStore these resume values?")
        if ask != QMessageBox.StandardButton.Yes:
            return
        try:
            done = manual.apply_resume_edits(self._db, sid, edits, limits=manual.co_limits(self._smu))
        except ValueError as e:
            QMessageBox.warning(self, "Resume values", str(e))
            return
        for line in done:
            self._on_log_message(line)
        self._refresh_session_summary()

    def _service_summary(self, session) -> str:
        from corecycler.config.settings import load_settings

        settings = load_settings()
        if not settings.auto_resume_service:
            return "Continue automatically after a crash: off."
        text = (
            f"Continue automatically after a crash: on \u2014 automatic resumes used "
            f"{session.service_resumes} of {settings.service_max_auto_resumes}."
        )
        if session.service_note:
            text += f" {session.service_note}"
        return text

    # ------------------------------------------------------------------
    # Background service
    # ------------------------------------------------------------------

    def _take_tuner_lock(self) -> bool:
        if self._tuner_lock is not None:
            return True
        self._tuner_lock = svc.acquire_tuner_lock(svc.START_LOCK_WAIT_MS)
        if self._tuner_lock is None:
            QMessageBox.warning(
                self,
                "Session Active",
                "Another tuner is running (the background service or a headless run). "
                "Pause or abort it before starting here.",
            )
            return False
        return True

    def _not_started(self) -> None:
        """The engine refused: nothing runs here, so others may use the cores again."""
        if self._engine is None or self._engine.status != "paused":
            self._release_tuner_lock()
            self.tuner_running_changed.emit(False)

    def _release_tuner_lock(self) -> None:
        if self._tuner_lock is not None:
            self._tuner_lock.unlock()
            self._tuner_lock = None

    def _start_via_service(self, action: str, **fields) -> bool:
        """Hand the session to the background service, so it survives the desktop."""
        if svc.service_running():
            QMessageBox.warning(self, "Session Active", "Tuning already runs in the background service.")
            return False
        try:
            spec = current_spec()
            svc.write_request(action, **fields)
        except (OSError, ValueError, KeyError) as e:
            QMessageBox.warning(self, "Background Service", f"Could not hand the session to the service: {e}")
            return False
        ok, msg = TunerService().start(spec)
        if not ok:
            svc.clear_request()
            text = (
                f"The background service did not start: {msg}\n\n"
                'Untick "Continue automatically after a crash" to tune in this window instead.'
            )
            if msg == HELPER_TOO_OLD:
                access_dialog.offer_update(self, "Background Service", text, "tune in the background")
            else:
                QMessageBox.warning(self, "Background Service", text)
            return False
        import time

        self._service_grace_until = time.monotonic() + self.SERVICE_START_GRACE_S
        self._enter_service_view()
        return True

    def _on_auto_resume_toggled(self, checked: bool) -> None:
        if not access_dialog.ensure_access(self, "install the crash-resume service"):
            self._set_auto_resume_check(not checked)
            return
        from corecycler.config.settings import load_settings, save_settings

        if checked:
            question = (
                "This installs a background service (corecycler-tuner.service) that runs the tuning.\n\n"
                "It keeps tuning when the desktop crashes, and after a reboot it waits for the desktop "
                "to settle, puts the session's Fmax and power limits back, backs off the core that was "
                "under test and continues. It stops after repeated crashes and leaves the session for "
                "you to check.\n\nTurn it on?"
            )
        else:
            if self._service_view or svc.service_running():
                QMessageBox.warning(
                    self,
                    "Continue automatically after a crash",
                    "The background service is tuning right now. Pause or abort it first.",
                )
                self._set_auto_resume_check(True)
                return
            question = (
                "This removes the background service. Tuning then runs in this window again and "
                "stops when the window or the desktop does.\n\nTurn it off?"
            )
        reply = QMessageBox.question(
            self,
            "Continue automatically after a crash",
            question,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self._set_auto_resume_check(not checked)
            return
        service = TunerService()
        try:
            ok, msg = service.enable(current_spec()) if checked else service.disable()
        except (OSError, ValueError, KeyError) as e:
            ok, msg = False, str(e)
        if not ok:
            title = "Continue automatically after a crash"
            if msg == HELPER_TOO_OLD:
                access_dialog.offer_update(self, title, msg, "continue after a crash")
            else:
                QMessageBox.warning(self, title, msg)
            if checked:
                self._set_auto_resume_check(False)
                return
        settings = load_settings()
        settings.auto_resume_service = checked
        save_settings(settings)
        self._refresh_session_summary()

    def _set_auto_resume_check(self, value: bool) -> None:
        self._auto_resume_check.blockSignals(True)
        self._auto_resume_check.setChecked(value)
        self._auto_resume_check.blockSignals(False)

    def _poll_service(self) -> None:
        """Follow the background service: enter/leave viewer mode, refresh tables."""
        if self._engine is not None and self._engine.status in ACTIVE_STATUSES:
            return
        running = svc.service_running()
        if running and not self._service_view:
            self._enter_service_view()
        elif not running and self._service_view:
            import time

            if time.monotonic() >= self._service_grace_until:
                self._leave_service_view()
        elif running:
            self._refresh_service_view()

    def _enter_service_view(self) -> None:
        self._service_view = True
        self._set_running_state(True)
        self._summary_panel.setVisible(False)
        self._refresh_service_view()

    def _leave_service_view(self) -> None:
        self._service_view = False
        self._service_session_id = None
        self._service_log_count = -1
        self._set_running_state(False)
        self._status_label.setText("Status: Idle")
        self._check_resume()
        self._report_service_failure()

    def _report_service_failure(self) -> None:
        """Say why the background service quit, once per failed run."""
        failure = TunerService().last_failure()
        if failure is None or failure[0] == getattr(self, "_reported_failure_id", None):
            return
        self._reported_failure_id = failure[0]
        self._status_label.setText("Status: Background service stopped with an error")
        log.info("[tuner] Background service stopped: %s", failure[1].replace("\n", " | "))
        QMessageBox.warning(self, "Tuning stopped", f"The background service stopped:\n\n{failure[1]}")

    def _refresh_service_view(self) -> None:
        if not self._db:
            return
        from corecycler.tuner import igpu_tuner as igt

        igpu = igt.load_state()
        if igpu is not None and igpu.status == igt.RUNNING:
            self._status_label.setText("Status: iGPU tuning runs in the background service (see the iGPU Tuning tab)")
            return
        session = self._db.get_active_tuner_session() or tp.get_latest_session(self._db)
        if session is None:
            self._status_label.setText("Status: Tuning runs in the background service")
            return
        self._service_session_id = session.id
        states = tp.load_core_states(self._db, session.id)
        done = sum(cs.phase in (TunerPhase.CONFIRMED, TunerPhase.HARDENED) for cs in states.values())
        testing = [c for c, cs in states.items() if cs.in_test]
        progress = f"{done} of {len(states)} cores done" + (f", testing core {testing[0]}" if testing else "")
        self._status_label.setText(
            f"Status: {status_label(session.status)} in the background service \u2014 session #{session.id}, {progress}"
        )
        for core_id, cs in states.items():
            self._fill_core_row(cs, session.id)
            # The side panel follows the service session too, not only an in-window engine.
            self.tuner_core_testing.emit(core_id, "testing" if cs.in_test else _PHASE_TO_GRID.get(cs.phase, "pending"))
            self.tuner_core_info.emit(core_id, cs.current_offset, cs.phase)
        # Rebuild the log only when it grew, so scrolling and selection survive.
        count = len(tp.get_test_log(self._db, session.id))
        if count != self._service_log_count:
            self._service_log_count = count
            self._refresh_log_table()

    def set_test_running(self, running: bool) -> None:
        """Called by MainWindow to disable tuner Start when manual test is active."""
        if running:
            self._start_btn.setEnabled(False)
            self._start_btn.setToolTip("Manual test is running")
        else:
            has_active = self._service_view or (
                self._engine is not None and (self._engine.status == "paused" or self._engine.status in ACTIVE_STATUSES)
            )
            self._start_btn.setEnabled(not has_active)
            if has_active:
                self._start_btn.setToolTip("Tuner session is active — resume or abort first")
            else:
                self._start_btn.setToolTip("")

    def set_held(self, why: str) -> None:
        """Nothing may start now, and why; an empty text ends that."""
        if why:
            self._validate_after = self._validate_after or self._validate_btn.isEnabled()
            for button in (self._start_btn, self._resume_btn, self._retest_btn, self._validate_btn):
                button.setEnabled(False)
            self._start_btn.setToolTip(why)
        elif not self.is_running:
            self._validate_btn.setEnabled(self._validate_after)
            self._validate_after = False
            self.set_test_running(False)
            self._resume_btn.setEnabled(self._has_recoverable_session())
            self._update_retest_estimate()

    def force_stop(self) -> None:
        """Force-stop the tuner engine and its worker — called on app exit."""
        if self._engine:
            self._engine.abort(ask=False)

    @property
    def is_running(self) -> bool:
        return self._engine is not None and self._engine.status in ACTIVE_STATUSES

    @property
    def needs_stop(self) -> bool:
        """Running, or paused while its last test still runs with its offset set."""
        return self.is_running or (self._engine is not None and self._engine.test_in_flight)

    @property
    def has_open_run(self) -> bool:
        """Running, or paused in this window (the session waits for Resume)."""
        return self._engine is not None and self._engine.status in (*ACTIVE_STATUSES, "paused")
