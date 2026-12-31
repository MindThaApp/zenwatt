"""Main application window — tabs, toolbar, test control."""

from __future__ import annotations

import contextlib
import json
import logging
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QActionGroup, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QStatusBar,
    QSystemTrayIcon,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from corecycler.config.paths import ensure_work_dir, user_home
from corecycler.config.settings import load_settings, save_settings, trust_co_writes_enabled
from corecycler.engine.backends import get_backend, load_all
from corecycler.engine.backends.base import StressConfig, StressResult
from corecycler.engine.execution import STOP_WAIT_MS, read_cpu_temperature
from corecycler.engine.parallel import ParallelStress
from corecycler.engine.scheduler import (
    CoreScheduler,
    CoreTestStatus,
    SchedulerConfig,
    result_word,
    split_results,
)
from corecycler.engine.topology import CPUTopology, detect_topology
from corecycler.gui import all_core, core_limits_prompt, start_guard, uninstall_dialog
from corecycler.gui.clock_raise_dialog import ClockGuard
from corecycler.gui.config_tab import ConfigTab
from corecycler.gui.fans_tab import FansTab
from corecycler.gui.history_tab import HistoryTab
from corecycler.gui.hw_monitor_tab import HardwareMonitorTab
from corecycler.gui.igpu_tab import IgpuTab
from corecycler.gui.lact_tab import LactTab
from corecycler.gui.memory_tab import MemoryTab
from corecycler.gui.monitor_tab import MonitorTab
from corecycler.gui.results_tab import ResultsTab
from corecycler.gui.smu_tab import SMUTab
from corecycler.gui.style import button_qss, duration_str, theme
from corecycler.gui.tool_prompt import ensure_tool
from corecycler.gui.tuner_tab import TunerTab
from corecycler.gui.update_dialog import UpdateDialog
from corecycler.gui.widgets.core_grid import CoreGridWidget
from corecycler.gui.widgets.leftover_cores import LeftoverCores
from corecycler.gui.widgets.start_notes import StartNotes
from corecycler.gui.zensmu_tab import ZenSmuTab
from corecycler.history.context import detect_bios_change
from corecycler.history.db import LEGACY_ROOT_DB, HistoryDB, OldFileStaysError, adopt_legacy_root_db
from corecycler.history.logger import TestRunLogger
from corecycler.history.timefmt import format_local
from corecycler.monitor.frequency import read_core_frequencies
from corecycler.monitor.hwmon import HWMonReader
from corecycler.monitor.msr import MSRReader
from corecycler.profiles import results as tuning_results
from corecycler.smu.reapply import start_reapplier

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

START_TIP = "Start the stress test with the settings below."
UPDATE_FIRST_MS = 10_000  # the first automatic check, once the start is over
UPDATE_EVERY_MS = 24 * 60 * 60 * 1000


class TestWorker(QThread):
    """Worker thread that runs the core scheduler."""

    core_started = Signal(int, int)  # core_id, cycle
    core_finished = Signal(int, object)  # core_id, StressResult
    status_updated = Signal(int, object)  # core_id, CoreTestStatus
    cycle_completed = Signal(int)
    test_completed = Signal(str)  # JSON-encoded results — avoids PySide6 dict marshalling crash
    thermal_throttled = Signal(float)
    stall_detected = Signal(int)
    phase_changed = Signal(int, str)
    crashed = Signal(str)

    def __init__(self, scheduler: CoreScheduler) -> None:
        super().__init__()
        self.scheduler = scheduler

        # wire callbacks
        self.scheduler.on_core_start = [lambda cid, cyc: self.core_started.emit(cid, cyc)]
        self.scheduler.on_core_finish = [lambda cid, res: self.core_finished.emit(cid, res)]
        self.scheduler.on_status_update = [lambda cid, st: self.status_updated.emit(cid, st)]
        self.scheduler.on_cycle_complete = [lambda cyc: self.cycle_completed.emit(cyc)]
        self.scheduler.on_test_complete = [
            lambda res: self.test_completed.emit(json.dumps({str(k): [asdict(r) for r in v] for k, v in res.items()}))
        ]
        self.scheduler.on_thermal_throttle = [self.thermal_throttled.emit]
        self.scheduler.on_stall_detected = [self.stall_detected.emit]
        self.scheduler.on_phase_change = [self.phase_changed.emit]

    def run(self) -> None:
        try:
            self.scheduler.run()
        except Exception as exc:
            log.exception("Test worker crashed")
            self.crashed.emit(str(exc))


TAB_PADDING = 16  # as in style.py
TAB_PADDING_MIN = 5
SIDE_WIDTH, SIDE_WIDTH_MAX = 200, 420  # the core list: normal (also the least its text needs) and widest
SIDE_GAP = 6


class _SideHandle(QWidget):
    """The gap between the side column and the page: drag to resize, double-click for the default width."""

    def __init__(self, tabs: _SideTabWidget) -> None:
        super().__init__(tabs)
        self._tabs = tabs
        self._grab: int | None = None
        self.setCursor(Qt.CursorShape.SplitHCursor)
        self.setToolTip("Drag to resize the core list; double-click for its normal size")

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._grab = round(event.globalPosition().x()) - self._tabs.side_width

    def mouseMoveEvent(self, event) -> None:
        if self._grab is not None:
            self._tabs.set_side_width(round(event.globalPosition().x()) - self._grab)

    def mouseReleaseEvent(self, _event) -> None:
        if self._grab is not None:
            self._grab = None
            self._tabs.side_resized.emit(self._tabs.side_width)

    def mouseDoubleClickEvent(self, _event) -> None:
        self._grab = None
        self._tabs.set_side_width(SIDE_WIDTH)
        self._tabs.side_resized.emit(self._tabs.side_width)


class _SideTabWidget(QTabWidget):
    """Tab widget whose tab bar spans the full width, with an optional column under it, left of the page."""

    side_resized = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("mainTabs")
        self._side: QWidget | None = None
        self._side_width = 0
        self._handle = _SideHandle(self)
        self._handle.hide()
        self._tab_padding = TAB_PADDING

    def _fit_tabs(self) -> None:
        """Tighten the space around the tab titles before any tab has to scroll out of view."""
        bar = self.tabBar()
        shown = [bar.tabRect(i).width() for i in range(bar.count()) if bar.isTabVisible(i)]
        if not shown:
            return
        corner = self.cornerWidget(Qt.Corner.TopRightCorner)
        room = self.width() - (corner.sizeHint().width() if corner is not None and corner.isVisibleTo(self) else 0)
        text = sum(shown) - 2 * self._tab_padding * len(shown)
        padding = max(TAB_PADDING_MIN, min(TAB_PADDING, (room - text) // (2 * len(shown))))
        if padding != self._tab_padding:
            self._tab_padding = padding
            bar.setStyleSheet(f"QTabBar::tab {{ padding-left: {padding}px; padding-right: {padding}px; }}")

    def set_side(self, widget: QWidget, width: int) -> None:
        widget.setParent(self)
        self._side = widget
        self._side_width = max(SIDE_WIDTH, min(SIDE_WIDTH_MAX, width))
        widget.hide()

    @property
    def side_width(self) -> int:
        return self._side_width

    def set_side_width(self, width: int) -> None:
        width = max(SIDE_WIDTH, min(SIDE_WIDTH_MAX, width))
        if width == self._side_width:
            return
        self._side_width = width
        if self._side is not None and self._side.isVisibleTo(self):
            self._make_room(True)
            self._place()

    def _make_room(self, on: bool) -> None:
        self.setStyleSheet(f"#mainTabs::pane {{ margin-left: {self._side_width + SIDE_GAP}px; }}" if on else "")

    def set_side_visible(self, on: bool) -> None:
        if self._side is None or self._side.isVisibleTo(self) == on:
            return
        self._side.setVisible(on)
        self._handle.setVisible(on)
        self._make_room(on)
        self._place()

    def _place(self) -> None:
        if self._side is None or not self._side.isVisibleTo(self):
            return
        top = self.tabBar().geometry().bottom() + 4
        height = max(0, self.height() - top)
        self._side.setGeometry(0, top, self._side_width, height)
        self._handle.setGeometry(self._side_width, top, SIDE_GAP, height)
        self._handle.raise_()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_tabs()
        self._place()

    def event(self, event) -> bool:
        handled = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            self._fit_tabs()
            self._place()
        return handled


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("ZenWatt")
        self.setMinimumSize(1000, 700)

        load_all()

        self._settings = load_settings()
        self._topology: CPUTopology | None = None
        self._worker: TestWorker | None = None
        self._closing = False
        self._tray: QSystemTrayIcon | None = None
        self._quitting = False
        self._test_start_time: float = 0
        self._hwmon = HWMonReader()
        self._msr = MSRReader()
        self._core_telemetry: dict[int, dict] = {}  # core_id -> {max_freq, max_temp, last_vcore}
        self._core_status_cache: dict[int, CoreTestStatus] = {}
        self._start_fault: str | None = None  # why a test could not run at all
        self._cached_cycle: int = 0
        self._active_test_core: int | None = None
        self._tuner_test_core: int | None = None
        self._logger: TestRunLogger | None = None

        # History database
        self._history_db: HistoryDB | None = None
        self._crashed_runs = 0
        self._not_adopted = ""
        if self._settings.record_history:
            try:
                self._history_db = HistoryDB()
                # One-database guarantee: under sudo, merge any history left
                # under /root into the user's database.
                try:
                    adopted = adopt_legacy_root_db(self._history_db)
                    if adopted:
                        log.info("Adopted legacy root history: %s", adopted)
                except OldFileStaysError as e:
                    log.warning("Adopted legacy root history, but its file stays: %s", e)
                    self._not_adopted = (
                        f"The test history of earlier runs as administrator was taken over, but its old file "
                        f"{LEGACY_ROOT_DB} could not be renamed: {e}. Nothing is taken over twice."
                    )
                except Exception as e:
                    log.exception("Legacy root history adoption failed — continuing")
                    self._not_adopted = (
                        f"The test history of earlier runs as administrator was not taken over: {e}. "
                        f"It is still in {LEGACY_ROOT_DB}. The next start as administrator tries again."
                    )
                recovered = self._history_db.recover_incomplete_runs()
                self._crashed_runs = len(recovered)
                if recovered:
                    for run_id, started_at in recovered:
                        log.info("Recovered stale session id=%d started_at=%s, marked as crashed", run_id, started_at)
                # Purge old runs
                try:
                    if self._settings.history_retention_days > 0:
                        cutoff = datetime.now(UTC) - timedelta(days=self._settings.history_retention_days)
                        gone = self._history_db.purge_before(cutoff.isoformat())
                        log.info("Deleted %d runs from before %s, as history_retention_days asks", gone, cutoff.date())
                except Exception:  # an odd number, or a run a tuning log still points to: the history itself is fine
                    log.exception("Old runs not deleted")
                # Check for BIOS version changes
                self._bios_changed = False
                self._bios_old = ""
                self._bios_current = ""
                try:
                    changed, old, current = detect_bios_change(self._history_db)
                    if changed:
                        self._bios_changed = True
                        self._bios_old = old
                        self._bios_current = current
                        log.info("BIOS version changed: %s -> %s", old, current)
                except Exception:
                    log.debug("Failed to detect BIOS change", exc_info=True)
            except Exception:
                log.exception("Failed to initialize history database")
                self._history_db = None

        self._detect_cpu()
        self._setup_ui()
        self._setup_background_fx()
        self._setup_toolbar()
        self._setup_status_bar()
        self._init_trust_mode()
        self._setup_timer()
        self._setup_tray()

        self.resize(self._settings.window_width, self._settings.window_height)

    def _detect_cpu(self) -> None:
        self._topology = detect_topology()

    def _setup_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._build_access_banner(outer)
        # Tabs span the whole window; the core list sits under the tab bar, left of the page,
        # and only shows while it is useful (see _refresh_core_list).
        self._tabs = _SideTabWidget()
        self._tabs.setContentsMargins(0, 0, 0, 0)
        self._tabs.setDocumentMode(True)
        outer.addWidget(self._tabs, stretch=1)

        self._core_grid = CoreGridWidget(self._topology, tested_only=self._settings.core_panel_tested_only)
        self._core_grid.tested_only_changed.connect(self._on_core_panel_mode_changed)
        self._core_grid.status_changed.connect(self._refresh_core_list)
        self._tabs.set_side(self._core_grid, self._settings.core_list_width)
        self._tabs.side_resized.connect(self._on_core_list_resized)
        self._refresh_core_list()

        self._config_tab = ConfigTab(self._topology)
        self._config_tab.set_profile(self._settings.active_profile)
        self._tabs.addTab(self._config_tab, "Stress Test")
        self._start_btn = self._config_tab.start_btn
        self._stop_btn = self._config_tab.stop_btn
        self._start_btn.clicked.connect(self._start_test)
        self._stop_btn.clicked.connect(self._stop_test)
        self._config_tab.save_btn.clicked.connect(self._save_profile)
        self._config_tab.load_btn.clicked.connect(self._load_profile)

        self._results_tab = ResultsTab()
        self._tabs.addTab(self._results_tab, "Results")

        self._monitor_tab = MonitorTab(topology=self._topology)

        self._hw_monitor_tab = HardwareMonitorTab(topology=self._topology)
        self._hw_monitor_tab.add_lead_page(self._monitor_tab, "Test cores")
        self._tabs.addTab(self._hw_monitor_tab, "Monitor")

        self._smu_tab = SMUTab(self._topology)
        self._tabs.addTab(self._smu_tab, "Curve Optimizer")

        smu = self._smu_tab.smu if hasattr(self._smu_tab, "smu") else None
        self._tuner_tab = TunerTab(self._history_db, self._topology, smu)
        self._tuner_tab.tuner_running_changed.connect(self._on_tuner_running_changed)
        self._tuner_tab.tuner_core_testing.connect(self._on_tuner_core_update)
        self._tuner_tab.tuner_core_elapsed.connect(self._on_tuner_core_elapsed)
        self._tuner_tab.tuner_core_info.connect(self._on_tuner_core_info)
        self._tabs.addTab(self._tuner_tab, "Auto-Tuner")
        self._leftover_cores = LeftoverCores(self._history_db, smu)
        outer.insertWidget(1, self._leftover_cores)  # over the pages, so any page shows it
        QTimer.singleShot(0, self._leftover_cores.refresh)

        self.start_notes = StartNotes()
        outer.insertWidget(1, self.start_notes)
        if self._crashed_runs:
            self.start_notes.add(
                "A stress test was cut off when ZenWatt or the PC stopped. It is listed as crashed on the History tab."
                if self._crashed_runs == 1
                else f"{self._crashed_runs} stress tests were cut off. They are listed as crashed on the History tab."
            )

        if self._not_adopted:
            self.start_notes.add(self._not_adopted)

        self._igpu_tab = IgpuTab()
        for line in self._igpu_tab.start_notes:
            self.start_notes.add(f"iGPU Tuning: {line}")
        self._igpu_tab.running_changed.connect(lambda _on: QTimer.singleShot(0, self._leftover_cores.refresh))
        self._tabs.addTab(self._igpu_tab, "iGPU Tuning")

        self._history_tab = HistoryTab(self._history_db)
        if getattr(self, "_bios_changed", False):
            self._history_tab.set_bios_warning(self._bios_old, self._bios_current)
        self._history_tab.load_profile_requested.connect(self._on_load_co_profile)
        self._history_tab.resume_session_requested.connect(self._on_resume_from_history)
        self._tabs.addTab(self._history_tab, "History")

        self._memory_tab = MemoryTab()
        self._memory_tab.memory_stress_started.connect(self._on_memory_stress_started)
        self._memory_tab.memory_stress_done.connect(self._on_memory_stress_done)
        self._tabs.addTab(self._memory_tab, "Memory")

        self._clock_guard = ClockGuard(
            self,
            db_fn=lambda: self._history_db,
            smu_fn=lambda: getattr(self._smu_tab, "smu", None),
            tuner_fn=lambda: self._tuner_tab,
            results_fn=lambda: tuning_results.list_results(self._history_db),
        )
        self._zensmu_tab = ZenSmuTab(
            is_tuning=self._tuning_active,
            clock_guard=self._clock_guard,
            smu=lambda: getattr(self._smu_tab, "smu", None),
        )
        self._zensmu_tab.cores_changed.connect(self._leftover_cores.refresh)
        self._tabs.addTab(self._zensmu_tab, "Power && Clocks")
        self._tabs.setTabToolTip(
            self._tabs.indexOf(self._zensmu_tab),
            "Profiles with power limits, PBO, boost and iGPU clocks, applied now or at boot (via ZenSMU)",
        )

        self._lact_tab = LactTab(is_busy=self._tuning_active)
        self._tabs.addTab(self._lact_tab, "Graphics card")
        self._tabs.setTabToolTip(
            self._tabs.indexOf(self._lact_tab),
            "Power limit, clocks, voltage and fan of the graphics card, through LACT",
        )
        self._fans_tab = FansTab()
        self._fans_tab.card_fans.connect(self._lact_tab.set_cooler_cards)
        self._tabs.addTab(self._fans_tab, "Fans")
        self._tabs.setTabToolTip(
            self._tabs.indexOf(self._fans_tab), "CPU and case fan speeds and curves, through CoolerControl"
        )

        self._arrange_tabs()
        self._tabs.currentChanged.connect(self._on_tab_changed)

    def _cpu_summary(self) -> tuple[str, str]:
        """CPU model and a short 'cores | CCDs | SMT' line for the bottom bar."""
        model = self._topology.model_name if self._topology else "Unknown CPU"
        if not self._topology:
            return model, ""
        parts = [f"{self._topology.physical_cores}C/{self._topology.logical_cpus_count}T"]
        if self._topology.ccds > 1:
            parts.append(f"{self._topology.ccds} CCDs")
        if self._topology.is_x3d:
            parts.append("X3D V-Cache")
        if self._topology.smt_enabled:
            parts.append("SMT")
        return model, " | ".join(parts)

    def _refresh_core_list(self) -> None:
        """Show the core list while a run is active or any core has a result (or when always asked)."""
        grid = getattr(self, "_core_grid", None)
        if grid is None:
            return
        on = self._settings.always_show_core_list or self._fx_busy() or grid.has_results()
        self._tabs.set_side_visible(on)

    def _refresh_core_list_soon(self) -> None:
        """Run state flips just after the signal that announces it."""
        QTimer.singleShot(0, self._refresh_core_list)

    def _on_core_list_resized(self, width: int) -> None:
        self._settings.core_list_width = width
        current = load_settings()
        current.core_list_width = width
        save_settings(current)

    def _on_always_show_core_list(self, on: bool) -> None:
        self._settings.always_show_core_list = on
        current = load_settings()
        current.always_show_core_list = on
        save_settings(current)
        self._refresh_core_list()

    def _tuning_active(self) -> bool:
        """True while any run is open, so profiles wait: tuning here (paused
        too), iGPU tuning, a manual or memory stress test, the undervolt check,
        or a tuner in another process (the background service, a CLI run)."""
        from corecycler.power import co_effect, core_limits

        worker = getattr(self, "_worker", None)
        stress = worker is not None and worker.isRunning()
        return (
            self._tuner_tab.has_open_run
            or self._igpu_tab.is_running
            or stress
            or getattr(self, "_mem_stress_running", False)
            or co_effect.running()
            or core_limits.tuner_elsewhere()
        )

    def _setup_toolbar(self) -> None:
        """Restore good and Panic sit in the tab bar's right corner: no strip of its own."""
        corner = QWidget()
        row = QHBoxLayout(corner)
        row.setContentsMargins(0, 0, 4, 0)
        row.setSpacing(4)

        self._restore_good_btn = QPushButton("Restore good")
        self._restore_good_btn.setToolTip(
            "Apply only proven Curve Optimizer values (from the last panic record or the newest\n"
            "session and tested setup) and the recorded iGPU clock cap; shows them first."
        )
        self._restore_good_btn.clicked.connect(self._restore_good)
        row.addWidget(self._restore_good_btn)

        self._panic_btn = QPushButton("Panic")
        self._panic_btn.setToolTip("Stop tuning and set all undervolts and clock caps to stock")
        self._panic_btn.setStyleSheet(button_qss(theme.BTN_RED))
        self._panic_btn.clicked.connect(self._panic)
        row.addWidget(self._panic_btn)

        self._tabs.setCornerWidget(corner, Qt.Corner.TopRightCorner)
        self._update_safety_buttons()

    def _setup_background_fx(self) -> None:
        """The faint theme pattern behind the content (only when Settings > Background asks)."""
        from corecycler.gui import theme_fx

        theme_fx.set_mode(self._settings.background_fx)
        self._fx = theme_fx.BackgroundFx(self, busy=self._fx_busy)
        self._fx.setGeometry(self.rect())
        self._fx.lower()

    def _fx_busy(self) -> bool:
        """True while any stress test, tuner or memory test runs: the animation stands still."""
        worker = getattr(self, "_worker", None)
        if worker is not None and worker.isRunning():
            return True
        for name in ("_tuner_tab", "_igpu_tab"):
            tab = getattr(self, name, None)
            if tab is not None and tab.is_running:
                return True
        mem = getattr(getattr(self, "_memory_tab", None), "_stress_worker", None)
        return mem is not None and mem.isRunning()

    def _on_background_picked(self, choice: str) -> None:
        from corecycler.gui import theme_fx

        theme_fx.set_mode(choice)
        self._settings.background_fx = choice
        current = load_settings()
        current.background_fx = choice
        save_settings(current)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        fx = getattr(self, "_fx", None)
        if fx is not None:
            fx.setGeometry(self.rect())
            fx.lower()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if getattr(self, "_fx", None) is not None:
            self._fx.refresh()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if getattr(self, "_fx", None) is not None:
            self._fx.refresh()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        changed = event.type() in (QEvent.Type.ActivationChange, QEvent.Type.WindowStateChange)
        if changed and getattr(self, "_fx", None) is not None:
            self._fx.refresh()

    def _build_settings_menu(self, row: QHBoxLayout) -> None:
        from corecycler.gui import style

        button = QPushButton(QIcon.fromTheme("preferences-system"), "Settings")
        button.setToolTip("Colour theme, background, zoom and top-bar behaviour")
        menu = QMenu(button)
        menu.setToolTipsVisible(True)
        themes_menu = menu.addMenu("Theme")
        group = QActionGroup(themes_menu)
        group.setExclusive(True)
        self._theme_actions: dict[str, QAction] = {}
        for theme_id, label, tip in style.theme_choices():
            act = themes_menu.addAction(label)
            act.setCheckable(True)
            act.setToolTip(tip)
            act.setChecked(theme_id == style.active_theme())
            act.triggered.connect(lambda _c=False, tid=theme_id: self._on_theme_picked(tid))
            group.addAction(act)
            self._theme_actions[theme_id] = act
        from corecycler.gui import theme_fx

        bg_menu = menu.addMenu("Background")
        bg_group = QActionGroup(bg_menu)
        bg_group.setExclusive(True)
        self._background_actions: dict[str, QAction] = {}
        for choice in theme_fx.MODES:
            act = bg_menu.addAction(theme_fx.MODE_LABELS[choice])
            act.setCheckable(True)
            act.setToolTip(theme_fx.MODE_TIPS[choice])
            act.setChecked(choice == theme_fx.mode())
            act.triggered.connect(lambda _c=False, ch=choice: self._on_background_picked(ch))
            bg_group.addAction(act)
            self._background_actions[choice] = act
        bg_menu.setToolTipsVisible(True)
        self._build_zoom_menu(menu)
        self._tray_action = menu.addAction("Keep running in top bar")
        self._tray_action.setCheckable(True)
        self._tray_action.setToolTip(
            "Keep running in the top bar when the window is closed,\nso the desktop widget and alerts stay on"
        )
        self._tray_action.setChecked(self._settings.keep_running_in_tray)
        self._tray_action.toggled.connect(self._set_keep_in_tray)
        self._core_list_action = menu.addAction("Always show core list")
        self._core_list_action.setCheckable(True)
        self._core_list_action.setToolTip(
            "The core list shows itself while a test or the Auto-Tuner runs, and stays while a core has a result.\n"
            "Tick this to keep it visible all the time."
        )
        self._core_list_action.setChecked(self._settings.always_show_core_list)
        self._core_list_action.toggled.connect(self._on_always_show_core_list)
        menu.addSeparator()
        self._update_action = menu.addAction(QIcon.fromTheme("view-refresh"), "Check for updates")
        self._update_action.setToolTip("Asks GitHub for a newer ZenWatt. Nothing is installed until you press Update")
        self._update_action.triggered.connect(self._check_for_updates)
        self._auto_update_action = menu.addAction("Check automatically")
        self._auto_update_action.setCheckable(True)
        self._auto_update_action.setToolTip(
            "Look for a newer ZenWatt at every start and once a day.\nThis only tells you; it installs nothing."
        )
        self._auto_update_action.setChecked(self._settings.check_updates)
        self._auto_update_action.toggled.connect(self._set_check_updates)
        menu.addSeparator()
        self._uninstall_action = menu.addAction("Uninstall ZenWatt...")
        self._uninstall_action.setToolTip(
            "Remove ZenWatt's hardware access, boot services, app menu entry and launcher"
        )
        self._uninstall_action.triggered.connect(self._on_uninstall_zenwatt)
        button.setMenu(menu)
        row.addWidget(button)
        self._settings_btn = button
        self._news_btn = QPushButton()  # only there once a check found something
        self._news_btn.setFlat(True)
        self._news_btn.setToolTip("Shows what is new and how to get it")
        self._news_btn.clicked.connect(lambda: self._update_dialog.open())
        self._news_btn.hide()
        row.addWidget(self._news_btn)
        self._update_dialog = UpdateDialog(self._any_test_running, parent=self)
        self._update_dialog.news.connect(self._show_news)
        self._update_dialog.cut_off.connect(self._show_cut_off)
        start_guard.news.changed.connect(self._on_hold_changed)
        QTimer.singleShot(0, self._update_dialog.look_at_start)
        self._update_dialog.quit_asked.connect(self._quit_after_update)
        self._update_timer = QTimer(self)
        self._update_timer.timeout.connect(self._auto_check)
        if self._settings.check_updates:
            self._update_timer.start(UPDATE_FIRST_MS)

    def _check_for_updates(self) -> None:
        self._update_dialog.check()
        self._update_dialog.open()

    def _auto_check(self) -> None:
        self._update_timer.start(UPDATE_EVERY_MS)
        self._update_dialog.check()

    def _set_check_updates(self, on: bool) -> None:
        self._settings.check_updates = on
        current = load_settings()
        current.check_updates = on
        save_settings(current)
        if on:
            self._auto_check()
        else:
            self._update_timer.stop()

    def _show_news(self, version: str) -> None:
        self._news_btn.setText(f"ZenWatt {version} is out")
        self._news_btn.setVisible(bool(version))

    def _show_cut_off(self, on: bool) -> None:
        if on:
            self._news_btn.setText("Update not finished")
            self._news_btn.show()
            self._update_dialog.open()

    def _on_hold_changed(self) -> None:
        """An update or an install begins or ends: until then no test starts."""
        if self._closing:
            return
        why = start_guard.reason()
        if why or not self._any_test_running():
            self._start_btn.setEnabled(not why)
            self._memory_tab.set_test_running(bool(why))
        self._start_btn.setToolTip(why or START_TIP)
        self._tuner_tab.set_held(why)
        self._igpu_tab.refresh()

    def _quit_after_update(self) -> None:
        self._update_dialog.accept()
        self.quit_app()
        if not self._closing:  # the user went on editing instead
            self._update_dialog.open()

    def _on_uninstall_zenwatt(self) -> None:
        import shutil
        import subprocess

        # Loaded now: the package's own files are gone once it is removed.
        from corecycler.access import leftovers
        from corecycler.power import companion, service_state, uninstall_text

        is_deb = Path(__file__).resolve().is_relative_to(Path("/usr/lib/zenwatt"))
        script = service_state.install_script()
        if is_deb:
            sure = uninstall_dialog.ask(
                "ZenWatt is installed as a system package (.deb).\n\n"
                "You can uninstall it from GNOME Software / App Center, or let ZenWatt run "
                "'apt-get purge -y zenwatt' now (asks for your administrator password).\n\n"
                "Uninstall the ZenWatt package now?",
                self._reset_places(),
                self,
            )
            if not sure:
                return
            if shutil.which("pkexec") is None:
                QMessageBox.information(
                    self,
                    "Uninstall ZenWatt",
                    "Run this command in a terminal to uninstall:\n\nsudo apt purge -y zenwatt",
                )
                return
            proc = subprocess.run(  # noqa: S603, S607
                ["pkexec", "apt-get", "purge", "-y", "zenwatt"],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
                QMessageBox.warning(
                    self, "Uninstall failed", detail.splitlines()[-1] if detail else "Uninstall failed."
                )
                return
            with contextlib.suppress(OSError):
                companion.show_all()  # the package cannot: it does not know whose app menu it was
            self._say_uninstalled(uninstall_text.after_package(leftovers.lines()))
            QApplication.quit()
            return

        if script is None:
            QMessageBox.information(
                self,
                "Uninstall ZenWatt",
                "ZenWatt was not installed with install.sh or the .deb package. "
                "Remove it the same way you installed it (for example, via your NixOS configuration).",
            )
            return

        sure = uninstall_dialog.ask(
            "Remove ZenWatt's hardware access, boot services, app menu entry, and the 'zenwatt' command?\n\n"
            "This may ask for your administrator password. Your saved settings and source folder are kept "
            "unless you delete them yourself.",
            self._reset_places(),
            self,
        )
        if not sure:
            return
        proc = subprocess.run(  # noqa: S603, S607
            ["/bin/bash", str(script), "uninstall"],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            QMessageBox.warning(self, "Uninstall failed", detail.splitlines()[-1] if detail else "Uninstall failed.")
            return
        self._say_uninstalled((proc.stdout or "").strip() or uninstall_text.DONE)
        QApplication.quit()

    def _reset_places(self) -> list[uninstall_dialog.Place]:
        """The pages with settings that uninstalling leaves in force."""

        def open_page(tab: QWidget, then: Callable[[object], None]) -> Callable[[object], None]:
            def show(target: object) -> None:
                self._tabs.setCurrentWidget(tab)
                then(target)

            return show

        fans, card, power = self._fans_tab, self._lact_tab, self._zensmu_tab
        return [
            uninstall_dialog.Place(
                "Fans",
                "Do not uninstall yet: open the Fans page, where All fans automatic gives the fans back to the BIOS",
                lambda: fans.ask(fans.reset_target),
                open_page(fans, lambda _t: None),
            ),
            uninstall_dialog.Place(
                "Graphics card",
                "Do not uninstall yet: open the Graphics card page, where Default and Apply set each limit back, "
                "and Automatic sets the fan back",
                lambda: card.ask(card.reset_target),
                open_page(card, card.show_card),
            ),
            uninstall_dialog.Place(
                "Power & Clocks",
                "Do not uninstall yet: open the Power & Clocks page, where Stop at boot ends the settings that "
                "ZenSMU would still apply at every start",
                lambda: uninstall_dialog.on_thread(power.reset_target),
                open_page(power, lambda _t: power.show_stop_at_boot()),
                "ZenSMU also keeps applying its saved settings at every start.",
            ),
        ]

    def _say_uninstalled(self, text: str) -> None:
        """That it is done stands out; what stays and what is optional comes under it, all of it selectable."""
        first, _, rest = text.partition("\n")
        ok = QMessageBox.StandardButton.Ok
        box = QMessageBox(QMessageBox.Icon.Information, "ZenWatt uninstalled", first, ok, self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setInformativeText(f"{rest.strip()}\n\nZenWatt closes when you press OK.".strip())
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.exec()

    def _build_zoom_menu(self, menu: QMenu) -> None:
        zoom = getattr(QApplication.instance(), "_zoom", None)
        if zoom is None:  # started without main(), as in tests
            return
        self._zoom_menu = menu.addMenu("")
        self._zoom_menu.setToolTipsVisible(True)
        for label, keys, tip, run in (
            ("Zoom in", ("Ctrl++", "Ctrl+="), "Make everything larger (Ctrl + scroll up)", lambda: zoom.step(1)),
            ("Zoom out", ("Ctrl+-",), "Make everything smaller (Ctrl + scroll down)", lambda: zoom.step(-1)),
            ("Reset to 100%", ("Ctrl+0",), "Back to the normal size", zoom.reset),
        ):
            act = QAction(label, self)
            act.setShortcuts([QKeySequence(k) for k in keys])
            act.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
            act.setToolTip(tip)
            act.triggered.connect(lambda _c=False, go=run: go())
            self._zoom_menu.addAction(act)
            self.addAction(act)
        self._zoom_menu.setTitle(f"Zoom ({zoom.percent}%)")
        zoom.changed.connect(self._on_zoom_changed)

    def _on_zoom_changed(self, percent: int, shown: bool) -> None:
        self._settings.zoom_percent = percent
        self._zoom_menu.setTitle(f"Zoom ({percent}%)")
        later = "" if shown else ". It applies the next time ZenWatt starts"
        self.statusBar().showMessage(f"Zoom {percent}%{later}", 3000)

    def _on_theme_picked(self, theme_id: str) -> None:
        from corecycler.gui import style

        style.apply_theme(QApplication.instance(), theme_id)
        current = load_settings()
        current.theme = theme_id
        save_settings(current)

    def _set_keep_in_tray(self, on: bool) -> None:
        self._settings.keep_running_in_tray = on
        current = load_settings()
        current.keep_running_in_tray = on
        save_settings(current)

    def _setup_tray(self) -> None:
        """Top-bar icon: keeps the app (and its desktop widget) alive when the window closes."""
        QShortcut(QKeySequence("Ctrl+Q"), self, activated=self.quit_app)
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = self.windowIcon()
        if icon.isNull():
            icon = QApplication.windowIcon()
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip("ZenWatt")
        menu = QMenu(self)
        menu.addAction("Open ZenWatt", self.show_window)
        self._tray_widget_action = QAction("Show widget", menu)
        self._tray_widget_action.setCheckable(True)
        self._tray_widget_action.triggered.connect(self._tray_toggle_widget)
        menu.addAction(self._tray_widget_action)
        menu.addSeparator()
        menu.addAction("Quit", self.quit_app)
        menu.aboutToShow.connect(self._sync_tray_menu)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        self._tray_menu = menu
        self._tray = tray
        QApplication.setQuitOnLastWindowClosed(False)
        tray.show()

    def _sync_tray_menu(self) -> None:
        visible = self._hw_monitor_tab.controller.overlay.isVisible()
        self._tray_widget_action.setChecked(visible)
        self._tray_widget_action.setText("Hide widget" if visible else "Show widget")

    def _tray_toggle_widget(self, checked: bool) -> None:
        self._hw_monitor_tab.controller.set_widget_visible(checked)
        self._sync_tray_menu()

    def _on_tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_window()

    def show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def quit_app(self) -> None:
        """Real quit: the normal close path, with its prompts; cancelling keeps the app running."""
        self._quitting = True
        if not self.isVisible():
            self.show_window()
        if self.close():
            if self._tray is not None:
                self._tray.hide()
            QApplication.quit()
        else:
            self._quitting = False

    def _panic(self) -> None:
        """Emergency: no confirmation. Stops tuning, then every undervolt and
        clock cap goes to stock; a record of what was live is saved first."""
        from corecycler import panic

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            if self._worker is not None and self._worker.isRunning():
                self._stop_test()
            abort = self._tuner_tab.force_stop if self._tuner_tab.needs_stop else None
            if self._igpu_tab.runs_here:
                cpu_abort = abort

                def abort() -> None:
                    self._igpu_tab.force_stop(panic=True)
                    if cpu_abort is not None:
                        cpu_abort()

            report = panic.panic(
                smu=getattr(self._smu_tab, "smu", None),
                db=self._history_db,
                igpu_co=self._igpu_tab.last_igpu_co,
                abort_engine=abort,
            )
        finally:
            QApplication.restoreOverrideCursor()
        self._status_msg.setText("Panic: everything set to stock" if report.ok else "Panic: some steps failed")
        box = QMessageBox.information if report.ok else QMessageBox.warning
        box(self, "Panic", "\n".join(report.lines()))

    def _restore_good(self) -> None:
        from corecycler import panic

        plan = panic.plan_restore(self._history_db)
        text = "\n".join(plan.lines())
        if not plan.offsets and plan.igpu_clock_mhz is None and not plan.limits and plan.igpu_co is None:
            QMessageBox.information(self, "Restore good", text + "\n\nNothing to restore.")
            return
        if QMessageBox.question(self, "Restore good", text + "\n\nApply these values?") != (
            QMessageBox.StandardButton.Yes
        ):
            return
        report = panic.restore_good(plan, smu=getattr(self._smu_tab, "smu", None))
        box = QMessageBox.information if report.ok else QMessageBox.warning
        box(self, "Restore good", "\n".join(report.lines()))

    def _setup_status_bar(self) -> None:
        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)
        # Bottom-left: Settings, then the CPU in one dim line.
        holder = QWidget()
        holder_row = QHBoxLayout(holder)
        holder_row.setContentsMargins(4, 0, 0, 0)
        self._build_settings_menu(holder_row)
        self._status_bar.addWidget(holder)
        model, info = self._cpu_summary()
        self._cpu_label = QLabel(f"{model}  |  {info}" if info else model)
        self._cpu_label.setToolTip(model)
        self._cpu_label.setStyleSheet(f"color: {theme.COLOR_TEXT_DIM}; padding: 0 8px;")
        self._status_bar.addWidget(self._cpu_label)
        self._status_msg = QLabel("Ready")
        self._status_bar.addWidget(self._status_msg)

        # No password at startup: without root or the one-time setup the app is
        # read-only, and this button (or the first privileged action) offers the setup.
        self._access_label = QLabel("")
        self._access_label.setStyleSheet(f"color: {theme.COLOR_WARN_SOFT}; font: 10px monospace;")
        self._status_bar.addPermanentWidget(self._access_label)
        self._access_btn = QPushButton("Set up hardware access")
        self._access_btn.setFlat(True)
        self._access_btn.clicked.connect(self._open_access_dialog)
        self._status_bar.addPermanentWidget(self._access_btn)
        self.refresh_access_status()

    def _build_access_banner(self, outer: QVBoxLayout) -> None:
        self._access_banner_dismissed = False
        self._access_banner = QWidget()
        self._access_banner.setObjectName("accessBanner")
        self._access_banner.setStyleSheet(
            f"#accessBanner {{ background: {theme.BG_WARN}; border-bottom: 1px solid {theme.COLOR_WARN}; }}"
            f"#accessBanner QLabel {{ color: {theme.COLOR_TEXT_BRIGHT}; }}"
        )
        row = QHBoxLayout(self._access_banner)
        row.setContentsMargins(10, 4, 6, 4)
        self._access_banner_text = QLabel("")
        row.addWidget(self._access_banner_text, stretch=1)
        self._access_banner_btn = QPushButton("Update hardware access")
        self._access_banner_btn.clicked.connect(self._open_access_dialog)
        row.addWidget(self._access_banner_btn)
        close = QPushButton("\u00d7")
        close.setFlat(True)
        close.setFixedWidth(24)
        close.setToolTip("Hide until the next start")
        close.clicked.connect(self._dismiss_access_banner)
        row.addWidget(close)
        self._access_banner_close = close
        self._access_banner.hide()
        outer.addWidget(self._access_banner)

    def _dismiss_access_banner(self) -> None:
        self._access_banner_dismissed = True
        self._access_banner.hide()

    def refresh_access_status(self) -> None:
        from corecycler import access

        st = access.detect()
        missing = not st.is_root and not st.helper_installed
        outdated = not st.is_root and st.update_available
        if missing:
            self._access_banner_text.setText("Hardware access isn't set up yet.")
            self._access_banner_btn.setText("Set up hardware access")
        elif st.installed_newer:
            self._access_banner_text.setText("The installed hardware access is newer than this ZenWatt.")
            self._access_banner_btn.setText("Hardware access")
        elif outdated:
            self._access_banner_text.setText("Hardware access needs an update for this version (one password).")
            self._access_banner_btn.setText("Update hardware access")
        self._access_banner_btn.setToolTip(
            "Shows what does not work with it, and what to do"
            if st.installed_newer
            else "Installs the matching hardware access helper. Asks for your password once."
        )
        self._access_banner.setVisible((missing or outdated) and not self._access_banner_dismissed)
        if st.ready:
            note = "" if st.msr_readable else "  \u26a0 MSR (clock stretch, per-core power) unavailable"
            if st.update_available:
                note += f"  {st.update_text}"
            self._access_label.setText(note)
            self._access_label.setToolTip("MSR registers need root (CAP_SYS_RAWIO); everything else works")
        else:
            self._access_label.setText("  Read-only mode")
            self._access_label.setToolTip(st.summary)
        self._access_btn.setVisible(not st.is_root)
        self._access_btn.setText("Hardware access" if st.ready else "Set up hardware access")
        self._access_btn.setToolTip(st.summary)

    def _open_access_dialog(self) -> None:
        from corecycler.gui import access_dialog

        access_dialog.open_dialog(self)

    def _init_trust_mode(self) -> None:
        """Apply the saved trust-CO-writes options to the shared SMU driver."""
        self._co_reapplier = None
        self._trust_label = QLabel("  \u26a0 Trust CO writes ON \u2014 CO values are assumed applied, not verified")
        self._trust_label.setStyleSheet(f"color: {theme.COLOR_WARN_SOFT}; font: 10px monospace;")
        self._trust_label.setToolTip("CO read-back is unsupported on this CPU; values are the app's own writes")
        self._status_bar.addPermanentWidget(self._trust_label)
        enabled = trust_co_writes_enabled(self._settings)
        minutes = self._settings.co_reapply_minutes
        self._smu_tab.set_trust_options(enabled, minutes)
        self._smu_tab.trust_options_changed.connect(self._on_trust_options_changed)
        self._apply_trust_mode(enabled, minutes)

    def _on_trust_options_changed(self, enabled: bool, minutes: int) -> None:
        self._settings.trust_co_writes = enabled
        self._settings.co_reapply_minutes = minutes
        save_settings(self._settings)
        self._apply_trust_mode(enabled, minutes)

    def _apply_trust_mode(self, enabled: bool, minutes: int) -> None:
        self._trust_label.setVisible(enabled)
        if self._co_reapplier is not None:
            self._co_reapplier.stop()
        self._co_reapplier = start_reapplier(self._smu_tab.smu, enabled, minutes)

    def _setup_timer(self) -> None:
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.timeout.connect(self._update_elapsed)
        # Live readings for the core the Auto-Tuner is testing (the manual
        # test feeds the grid from _update_elapsed instead).
        self._tuner_telemetry_timer = QTimer(self)
        self._tuner_telemetry_timer.timeout.connect(self._feed_core_grid_telemetry)

    def _on_core_panel_mode_changed(self, tested_only: bool) -> None:
        self._settings.core_panel_tested_only = tested_only
        current = load_settings()
        current.core_panel_tested_only = tested_only
        save_settings(current)

    def _start_test(self) -> None:
        if start_guard.refuses(self):
            return
        if not self._topology:
            QMessageBox.warning(self, "Error", "CPU topology not detected")
            return

        # Check if memory stress is running
        if (
            hasattr(self, "_memory_tab")
            and self._memory_tab._stress_worker
            and self._memory_tab._stress_worker.isRunning()
        ):
            QMessageBox.warning(
                self, "Memory Stress Active", "A memory stress test is running. Stop it before starting a core test."
            )
            return

        # Warn if an active/paused tuner session exists — running a manual test
        # won't corrupt CO offsets (manual tests don't touch SMU), but the user
        # should be aware their tuner session is waiting.
        if self._history_db:
            from corecycler.tuner import persistence as _tp

            active = _tp.get_active_session(self._history_db)
            if active:
                reply = QMessageBox.question(
                    self,
                    "Active Tuner Session",
                    f"A tuner session is {active.status} "
                    f"(started {format_local(active.created_at, date_only=True)}).\n\n"
                    "Manual stress tests don't modify CO offsets, but you may want to "
                    "resume or abort the tuner session first.\n\n"
                    "Continue with manual test anyway?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return

        if self._config_tab.all_cores:
            self._launch_all_cores()  # per-core clock limits are left as they are
            return

        if not core_limits_prompt.clear_for_run(self):
            return
        self._launch_test()
        if self._worker is None or not self._worker.isRunning():
            core_limits_prompt.put_back(self)  # the test did not start: the limits come back now

    def _launch_test(self) -> None:
        profile = self._config_tab.get_profile()

        # select backend
        backend = self._get_backend(profile.backend)
        if not backend:
            return

        if not backend.is_available() and not ensure_tool(self, profile.backend):
            return

        stress_config = StressConfig(
            mode=profile.get_stress_mode(),
            fft_preset=profile.get_fft_preset(),
            fft_min=profile.fft_min,
            fft_max=profile.fft_max,
            threads=profile.threads,
        )

        scheduler_config = SchedulerConfig(
            seconds_per_core=profile.seconds_per_core,
            cores_to_test=profile.cores_to_test,
            stop_on_error=profile.stop_on_error,
            cycle_count=profile.cycle_count,
            max_temperature=profile.max_temperature,
            variable_load=profile.variable_load,
            idle_stability_test=profile.idle_stability_test,
            idle_between_cores=profile.idle_between_cores,
        )

        try:
            work_dir = ensure_work_dir(self._settings.work_dir)
        except OSError as e:
            QMessageBox.warning(
                self,
                "Work directory unavailable",
                f"Could not create the stress work directory: {e}",
            )
            return
        try:
            scheduler = CoreScheduler(
                topology=self._topology,
                backend=backend,
                stress_config=stress_config,
                scheduler_config=scheduler_config,
                work_dir=work_dir,
            )
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to initialize scheduler: {e}")
            return

        # init results tab
        self._results_tab.init_cores(scheduler.core_status)

        # create worker
        self._core_status_cache.clear()
        self._cached_cycle = 0
        self._active_test_core = None
        self._worker = TestWorker(scheduler)
        self._worker.core_started.connect(self._on_core_started)
        self._worker.core_finished.connect(self._on_core_finished)
        self._worker.status_updated.connect(self._on_status_updated)
        self._worker.status_updated.connect(self._on_status_cached)
        self._worker.cycle_completed.connect(self._on_cycle_completed)
        self._worker.cycle_completed.connect(self._on_cycle_cached)
        self._worker.test_completed.connect(self._on_test_completed)
        self._worker.crashed.connect(self._on_worker_crashed)
        self._worker.finished.connect(self._on_worker_finished)
        self._refresh_core_list_soon()

        # History logger
        self._logger = None
        if self._settings.record_history and self._history_db and self._topology:
            try:
                smu = self._smu_tab.smu if hasattr(self, "_smu_tab") else None
                self._logger = TestRunLogger(self._history_db, self._topology, profile, smu=smu)
                self._worker.core_started.connect(self._logger.on_core_started)
                self._worker.core_finished.connect(self._logger.on_core_finished)
                self._worker.status_updated.connect(self._logger.on_status_updated)
                self._worker.cycle_completed.connect(self._logger.on_cycle_completed)
                self._worker.test_completed.connect(self._logger.on_test_completed)
                self._worker.thermal_throttled.connect(self._logger.record_thermal_event)
                self._worker.stall_detected.connect(self._logger.record_stall_event)
                self._worker.phase_changed.connect(self._logger.record_phase_change)
            except Exception:
                log.exception("Failed to create history logger")
                self._logger = None

        # UI state — mutual exclusion with tuner and memory stress
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._tuner_tab.set_test_running(True)
        self._memory_tab.set_test_running(True)
        self._test_start_time = time.monotonic()
        self._elapsed_timer.start(1000)
        self._tabs.setCurrentWidget(self._results_tab)
        self._status_msg.setText("Testing...")
        self._start_fault = None

        self._worker.start()

    def _launch_all_cores(self) -> None:
        profile = self._config_tab.get_profile()
        backend = self._get_backend(profile.backend)
        if not backend:
            return
        if not backend.is_available() and not ensure_tool(self, profile.backend):
            return
        if read_cpu_temperature() is None:
            QMessageBox.warning(
                self,
                "No temperature reading",
                "The CPU temperature cannot be read, so the stop temperature cannot protect an all-core load. "
                "Nothing was started.",
            )
            return

        cores = sorted(self._topology.cores)
        duration = self._config_tab.all_core_seconds
        try:
            stress_config = StressConfig(
                mode=profile.get_stress_mode(),
                fft_preset=profile.get_fft_preset(),
                fft_min=profile.fft_min,
                fft_max=profile.fft_max,
                threads=profile.threads,
                memory_mb=all_core.memory_per_load_mb(profile.backend, len(cores)),
            )
            runner = ParallelStress(
                topology=self._topology,
                backend=backend,
                stress_config=stress_config,
                scheduler_config=SchedulerConfig(
                    seconds_per_core=duration,
                    cores_to_test=cores,
                    max_temperature=profile.max_temperature,
                    require_thermal_sensor=True,
                ),
                work_dir=ensure_work_dir(self._settings.work_dir) / "all_cores",
                single_use=True,
            )
        except (OSError, RuntimeError, ValueError) as e:
            QMessageBox.warning(self, "All-core load not started", str(e))
            return

        self._worker = all_core.AllCoreWorker(runner, cores, duration)
        self._worker.progressed.connect(self._on_all_core_progress)
        self._worker.finished_run.connect(self._on_all_core_results)
        self._worker.crashed.connect(self._on_worker_crashed)
        self._worker.finished.connect(self._on_worker_finished)
        self._all_core_line = "All-core load ended without a result"
        self._refresh_core_list_soon()

        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._config_tab.set_running(True)
        self._tuner_tab.set_test_running(True)
        self._memory_tab.set_test_running(True)
        self._test_start_time = time.monotonic()
        self._elapsed_timer.start(1000)
        self._tabs.setCurrentWidget(self._results_tab)
        self._results_tab.add_note(
            f"Loading {len(cores)} cores with {profile.backend} for {duration_str(duration)}, "
            f"stop temperature {profile.max_temperature:g} °C"
        )
        self._on_all_core_progress(0.0)

        self._worker.start()

    @Slot(float)
    def _on_all_core_progress(self, elapsed: float) -> None:
        worker = self._worker
        if worker is None or not self._stop_btn.isEnabled():
            return
        self._status_msg.setText(
            f"All-core load: {len(worker.cores)} cores, {duration_str(elapsed)} of {duration_str(worker.duration)}"
        )

    @Slot(object)
    def _on_all_core_results(self, results: object) -> None:
        worker = self._worker
        if self._closing or worker is None:
            return
        runner = worker.scheduler
        self._all_core_line, lines = all_core.verdict(
            results,
            cores=worker.cores,
            elapsed=time.monotonic() - self._test_start_time,
            duration=worker.duration,
            stopped=not self._stop_btn.isEnabled(),
            over_temperature=runner.over_temperature,
            sensor_lost=runner.sensor_lost,
            limit_c=runner.config.max_temperature,
        )
        for line in lines:
            self._results_tab.add_note(line)

    def _stop_test(self) -> None:
        if not self._worker:
            return
        self._stop_btn.setEnabled(False)
        self._status_msg.setText("Stopping...")

        # The logger keeps listening until the worker is done: the core under
        # test can still report a failure while it is being stopped. Only
        # "completed" must not be recorded.
        if self._logger:
            with contextlib.suppress(RuntimeError):
                self._worker.test_completed.disconnect(self._logger.on_test_completed)

        # Disconnect thread-safety cache signals
        if self._worker and not isinstance(self._worker, all_core.AllCoreWorker):
            with contextlib.suppress(RuntimeError):
                self._worker.status_updated.disconnect(self._on_status_cached)
                self._worker.cycle_completed.disconnect(self._on_cycle_cached)

        if self._logger:
            # Save any accumulated peak telemetry before stopping
            for core_id, t in self._core_telemetry.items():
                if t["max_freq"] > 0:
                    with contextlib.suppress(Exception):
                        self._logger.update_core_telemetry_peaks(
                            core_id,
                            peak_freq_mhz=t["max_freq"],
                            max_temp_c=t["max_temp"],
                            min_vcore_v=t["min_vcore"],
                            max_vcore_v=t["max_vcore"],
                        )
        self._core_telemetry.clear()

        # Signal the scheduler to stop — worker thread will finish naturally
        # and _on_worker_finished will handle UI cleanup
        self._worker.scheduler.stop()

    def _get_backend(self, name: str):
        try:
            return get_backend(name)
        except KeyError:
            QMessageBox.warning(self, "Error", f"Unknown backend: {name}")
            return None

    @Slot(int, int)
    def _on_core_started(self, core_id: int, cycle: int) -> None:
        self._status_msg.setText(f"Testing core {core_id} (cycle {cycle + 1})")
        self._monitor_tab.set_active_core(core_id)
        self._active_test_core = core_id

    @Slot(int, object)
    def _on_status_cached(self, core_id: int, status: CoreTestStatus) -> None:
        """Cache core status from worker thread — signal/slot is thread-safe."""
        self._core_status_cache[core_id] = status

    @Slot(int)
    def _on_cycle_cached(self, cycle: int) -> None:
        """Cache cycle number from worker thread — signal/slot is thread-safe."""
        self._cached_cycle = cycle

    @Slot(int, object)
    def _on_core_finished(self, core_id: int, result: StressResult) -> None:
        status = self._core_status_cache.get(core_id)
        if status:
            self._core_grid.update_core_status(core_id, status)
            self._results_tab.update_core(core_id, status)

        if result and not result.passed:
            self._results_tab.add_error(core_id, result.error_message or "Unknown error")

        # log telemetry summary for this core
        t = self._core_telemetry.pop(core_id, None)
        if t and t["max_freq"] > 0:
            extra_parts = []
            if t["min_vcore"] is not None and t["max_vcore"] is not None:
                extra_parts.append(f"Vcore: {t['min_vcore']:.4f}-{t['max_vcore']:.4f}V")
            if t["max_stretch_pct"] > 0.5:
                extra_parts.append(f"Stretch: {t['max_stretch_pct']:.1f}%")
            if t.get("core_watts") is not None:
                extra_parts.append(f"Power: {t['core_watts']:.1f}W")
            extra = ("  " + "  ".join(extra_parts)) if extra_parts else ""
            state = result_word(result)
            self._results_tab.add_log(
                core_id,
                f"[{state}] Peak: {t['max_freq']:.0f} MHz, Max temp: {t['max_temp']:.1f}C{extra}",
            )

            # Record peak telemetry in history
            if self._logger:
                try:
                    self._logger.update_core_telemetry_peaks(
                        core_id,
                        peak_freq_mhz=t["max_freq"],
                        max_temp_c=t["max_temp"],
                        min_vcore_v=t["min_vcore"],
                        max_vcore_v=t["max_vcore"],
                    )
                except Exception:
                    log.exception("Failed to record telemetry peaks")

    @Slot(int, object)
    def _on_status_updated(self, core_id: int, status: CoreTestStatus) -> None:
        self._core_grid.update_core_status(core_id, status)

    @Slot(int)
    def _on_cycle_completed(self, cycle: int) -> None:
        self._status_msg.setText(f"Cycle {cycle + 1} complete")

    @Slot(str)
    def _on_test_completed(self, results_json: str) -> None:
        # Fail closed: a display slot must never crash the GUI on a malformed or
        # unexpectedly-shaped results payload.
        try:
            results = json.loads(results_json)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(results, dict):
            return

        # Keys are stringified core_ids, values are lists of result dicts.
        # A core with no verdict (stopped first, or its test never started) is
        # not tested: counting it as failed would read as a silicon problem.
        passed, failed, self._start_fault = split_results(results)
        elapsed = time.monotonic() - self._test_start_time

        profile = self._config_tab.get_profile()
        self._results_tab.update_summary(
            total=len(passed) + len(failed),
            passed=len(passed),
            failed=len(failed),
            elapsed=elapsed,
            cycle=profile.cycle_count,
            total_cycles=profile.cycle_count,
        )

        # enable "Retest Failed" button with the list of failed cores
        failed_cores = []
        for cid in failed:
            with contextlib.suppress(ValueError, TypeError):
                failed_cores.append(int(cid))
        self._config_tab.set_failed_cores(failed_cores)

    def _on_worker_crashed(self, message: str) -> None:
        if self._closing:
            return
        if isinstance(self._worker, all_core.AllCoreWorker):
            self._all_core_line = f"All-core load crashed: {message}"
            self._results_tab.add_note(self._all_core_line)
        self._status_msg.setText(f"Test worker crashed: {message}")

    def _on_worker_finished(self) -> None:
        if self._closing:
            return
        was_stopping = not self._stop_btn.isEnabled()
        if isinstance(self._worker, all_core.AllCoreWorker):
            line = self._all_core_line
            self._cleanup_worker()
            self._refresh_core_list_soon()
            self._status_msg.setText(line)
            return
        self._cleanup_worker()
        self._refresh_core_list_soon()
        unsaved = ""
        if self._logger is not None:
            if was_stopping:
                self._logger.on_test_stopped()
            unsaved = self._logger.save_error
        self._logger = None
        self._history_tab.refresh()
        if was_stopping:
            self._status_msg.setText("Test stopped")
        elif self._start_fault:
            self._status_msg.setText(f"Not every core could be tested: {self._start_fault}")
        else:
            self._status_msg.setText("Test complete")
        if unsaved:
            self._status_msg.setText(f"{self._status_msg.text()}. Not saved in the history: {unsaved}")

    def _cleanup_worker(self) -> None:
        """Reset UI state after worker finishes or crashes."""
        core_limits_prompt.put_back(self)  # the stress processes are gone: per-core limits lifted for it come back
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        self._config_tab.set_running(False)
        self._tuner_tab.set_test_running(False)
        self._memory_tab.set_test_running(False)
        self._monitor_tab.set_active_core(None)
        self._elapsed_timer.stop()
        self._core_status_cache.clear()
        self._cached_cycle = 0
        self._active_test_core = None
        self._worker = None

    @Slot(bool)
    def _on_tuner_running_changed(self, running: bool) -> None:
        """Mutual exclusion: disable manual test Start and CO writes when tuner is active."""
        self._start_btn.setEnabled(not running)
        if not running:
            self._tuner_test_core = None
            self._tuner_telemetry_timer.stop()
        self._smu_tab.set_tuner_running(running)
        self._memory_tab.set_test_running(running)
        self._refresh_core_list_soon()
        QTimer.singleShot(0, self._leftover_cores.refresh)

    @Slot(int, str)
    def _on_tuner_core_update(self, core_id: int, state: str) -> None:
        """Update core grid when auto-tuner changes core state."""
        status = CoreTestStatus(core_id=core_id, state=state)
        self._core_grid.update_core_status(core_id, status)
        if state == "testing":
            self._tuner_test_core = core_id
            if not self._tuner_telemetry_timer.isActive():
                self._tuner_telemetry_timer.start(1000)
        elif self._tuner_test_core == core_id:
            self._tuner_test_core = None
            self._tuner_telemetry_timer.stop()

    @Slot(int, float)
    def _on_tuner_core_elapsed(self, core_id: int, elapsed: float) -> None:
        """Update core grid with live elapsed time during tuner tests."""
        status = CoreTestStatus(core_id=core_id, state="testing", elapsed_seconds=elapsed)
        self._core_grid.update_core_status(core_id, status)

    @Slot(int, int, str)
    def _on_tuner_core_info(self, core_id: int, co_offset: int, phase: str) -> None:
        """Pass CO offset and tuner phase to core grid and CO tab."""
        self._core_grid.update_core_telemetry(core_id, co_offset=co_offset, tuner_phase=phase)
        self._smu_tab.update_current_co(core_id, co_offset)

    @Slot()
    def _on_memory_stress_started(self) -> None:
        """Set all cores to memory stress state; lock the other test starters."""
        self._mem_stress_running = True
        self._refresh_core_list_soon()
        self._start_btn.setEnabled(False)
        self._tuner_tab.set_test_running(True)
        for core_id in self._core_grid._cells:
            status = CoreTestStatus(core_id=core_id, state="mem_stress")
            self._core_grid.update_core_status(core_id, status)

    @Slot(bool)
    def _on_memory_stress_done(self, passed: bool) -> None:
        """Reset cores to pending; release the other test starters."""
        self._mem_stress_running = False
        self._refresh_core_list_soon()
        self._start_btn.setEnabled(
            (self._worker is None or not self._worker.isRunning()) and not self._tuner_tab.is_running
        )
        self._tuner_tab.set_test_running(False)
        for core_id in self._core_grid._cells:
            status = CoreTestStatus(core_id=core_id, state="pending")
            self._core_grid.update_core_status(core_id, status)

    @Slot(object)
    def _on_load_co_profile(self, profile) -> None:
        """Load CO profile from history into Curve Optimizer tab."""
        # Switch first: opening the tab re-reads the live values into the same boxes.
        self._tabs.setCurrentWidget(self._smu_tab)
        self._smu_tab.set_co_profile(profile)

    def _on_resume_from_history(self, session_id: int) -> None:
        self._tabs.setCurrentWidget(self._tuner_tab)
        self._tuner_tab.resume_from_history(session_id)

    @Slot(int)
    def _tab_keys(self) -> dict[str, QWidget]:
        return {
            "monitor": self._hw_monitor_tab,
            "stress": self._config_tab,
            "results": self._results_tab,
            "co": self._smu_tab,
            "tuner": self._tuner_tab,
            "igpu": self._igpu_tab,
            "history": self._history_tab,
            "memory": self._memory_tab,
            "power": self._zensmu_tab,
            "lact": self._lact_tab,
            "fans": self._fans_tab,
        }

    def _arrange_tabs(self) -> None:
        """Monitor first by default, then the user's dragged order; the app always opens on Monitor."""
        keys = self._tab_keys()
        order = [k for k in (self._settings.tab_order or ["monitor"]) if k in keys]
        bar = self._tabs.tabBar()
        for pos, key in enumerate(dict.fromkeys(order)):
            bar.moveTab(self._tabs.indexOf(keys[key]), pos)
        self._tabs.setCurrentWidget(self._hw_monitor_tab)
        bar.setMovable(True)
        bar.tabMoved.connect(self._on_tab_moved)
        self._tabs.currentChanged.connect(lambda _i: self._update_safety_buttons())
        self._safety_timer = QTimer(self)
        self._safety_timer.timeout.connect(self._update_safety_buttons)
        self._safety_timer.start(1000)
        self._mem_stress_running = False

    def _any_test_running(self) -> bool:
        stress = self._worker is not None and self._worker.isRunning()
        return stress or self._mem_stress_running or self._tuning_active()

    def _update_safety_buttons(self) -> None:
        """Panic only while a test runs (any tab); Restore good only on the testing tabs."""
        testing_tabs = (self._config_tab, self._smu_tab, self._tuner_tab, self._igpu_tab, self._memory_tab)
        running = self._any_test_running()
        self._panic_btn.setVisible(running)
        self._leftover_cores.set_busy(running)
        self._restore_good_btn.setVisible(self._tabs.currentWidget() in testing_tabs)

    def _on_tab_moved(self, _from: int, _to: int) -> None:
        by_widget = {w: k for k, w in self._tab_keys().items()}
        order = [
            by_widget[self._tabs.widget(i)] for i in range(self._tabs.count()) if self._tabs.widget(i) in by_widget
        ]
        self._settings.tab_order = order
        current = load_settings()
        current.tab_order = order
        save_settings(current)

    def _on_tab_changed(self, index: int) -> None:
        """Refresh data when switching tabs."""
        widget = self._tabs.widget(index)
        if not self._leftover_cores.isHidden():
            self._leftover_cores.refresh()  # a sleep or a change on a page may have settled it
        # Auto-refresh CO values when switching to Curve Optimizer tab (only
        # when tuner is idle — tuner sends live updates via update_current_co())
        if widget is self._smu_tab and hasattr(self._smu_tab, "_read_all_co") and not self._tuner_tab.is_running:
            self._smu_tab._read_all_co()

    def _update_elapsed(self) -> None:
        if not self._worker:
            return
        # crash watchdog: if thread object exists but is no longer running
        if not self._worker.isRunning():
            self._cleanup_worker()
            self._status_msg.setText("Test stopped (worker exited unexpectedly)")
            return
        if isinstance(self._worker, all_core.AllCoreWorker):
            return  # it reports its own progress; the per-core summary stays as it was
        elapsed = time.monotonic() - self._test_start_time
        cache = self._core_status_cache
        total = len(cache)
        passed = sum(1 for s in cache.values() if s.state == "passed")
        failed = sum(1 for s in cache.values() if s.state == "failed")

        profile = self._config_tab.get_profile()
        self._results_tab.update_summary(
            total=total,
            passed=passed,
            failed=failed,
            elapsed=elapsed,
            cycle=self._cached_cycle + 1,
            total_cycles=profile.cycle_count,
        )

        # feed per-core telemetry to the grid for the active core
        self._feed_core_grid_telemetry()

    def _feed_core_grid_telemetry(self) -> None:
        """Read freq/temp/voltage/stretch and push to the active core's grid cell.

        Uses ``_active_test_core`` (set by ``_on_core_started`` signal handler
        in the GUI thread) instead of reading scheduler state directly
        across threads.
        """
        manual = self._active_test_core is not None
        current_core = self._active_test_core if manual else self._tuner_test_core
        if current_core is None:
            return

        core_info = self._topology.cores.get(current_core) if self._topology else None
        if not core_info:
            return

        logical_cpu = core_info.logical_cpus[0]

        # per-core frequency
        freqs = read_core_frequencies()
        freq = freqs.get(logical_cpu, 0)

        # MSR-based clock stretch detection (APERF/MPERF ratio)
        stretch_pct: float | None = None
        if self._msr.is_available():
            stretch_readings = self._msr.read_clock_stretch([logical_cpu])
            stretch_reading = stretch_readings.get(logical_cpu)
            if stretch_reading:
                stretch_pct = stretch_reading.stretch_pct

        # Per-core power from MSR RAPL
        core_watts: float | None = None
        if self._msr.is_available():
            power_readings = self._msr.read_core_power([logical_cpu])
            power_reading = power_readings.get(logical_cpu)
            if power_reading:
                core_watts = power_reading.watts

        # temperature (prefer per-CCD temp over package Tctl)
        hwmon_data = self._hwmon.read()
        ccd = core_info.ccd if core_info.ccd is not None else 0
        # k10temp: Tccd1 -> CCD 0 (index offset)
        temp = hwmon_data.tccd_temps.get(ccd + 1, hwmon_data.tctl_c or 0)
        vcore = hwmon_data.vcore_v

        self._core_grid.update_core_telemetry(
            current_core,
            freq,
            temp,
            vcore,
            stretch_pct=stretch_pct,
            watts=core_watts,
        )

        if not manual:
            return

        # Record telemetry sample in history
        if self._logger and self._settings.record_telemetry:
            with contextlib.suppress(Exception):  # don't spam logs every second
                self._logger.record_telemetry_sample(
                    current_core,
                    freq,
                    temp,
                    vcore,
                    effective_max_mhz=None,
                )

        # track peak telemetry per core for the log
        if current_core not in self._core_telemetry:
            self._core_telemetry[current_core] = {
                "max_freq": 0.0,
                "max_stretch_pct": 0.0,
                "core_watts": None,
                "max_temp": 0.0,
                "last_vcore": None,
                "min_vcore": None,
                "max_vcore": None,
            }
        t = self._core_telemetry[current_core]
        if freq > t["max_freq"]:
            t["max_freq"] = freq
        if stretch_pct is not None and stretch_pct > t["max_stretch_pct"]:
            t["max_stretch_pct"] = stretch_pct
        if core_watts is not None:
            t["core_watts"] = core_watts
        if temp > t["max_temp"]:
            t["max_temp"] = temp
        if vcore is not None:
            t["last_vcore"] = vcore
            if t["min_vcore"] is None or vcore < t["min_vcore"]:
                t["min_vcore"] = vcore
            if t["max_vcore"] is None or vcore > t["max_vcore"]:
                t["max_vcore"] = vcore

    def _save_profile(self) -> None:
        from corecycler.config.settings import save_profile

        path, _ = QFileDialog.getSaveFileName(self, "Save Profile", str(user_home()), "JSON (*.json)")
        if path:
            try:
                profile = self._config_tab.get_profile()
                save_profile(profile, Path(path))
            except Exception as e:
                QMessageBox.warning(self, "Error", f"Failed to save profile: {e}")

    def _load_profile(self) -> None:
        from corecycler.config.settings import load_profile

        path, _ = QFileDialog.getOpenFileName(self, "Load Profile", str(user_home()), "JSON (*.json)")
        if path:
            try:
                profile = load_profile(Path(path))
                self._config_tab.set_profile(profile)
            except Exception as e:
                QMessageBox.warning(self, "Error", f"Failed to load profile: {e}")

    def attempt_auto_resume(self) -> None:
        """Login-autostart entry: resume the active mid-run session, if any.

        Paused sessions are a deliberate human choice and stay paused;
        quarantined/completed ones never qualify.
        """
        from corecycler.tuner import persistence as tp

        if self._history_db is None:
            log.info("auto-resume: no database available")
            return
        from corecycler.config.settings import load_settings

        if load_settings().auto_resume_service:
            log.info("auto-resume: left to the background service")
            return
        session = tp.pick_auto_resume_session(self._history_db)
        if session is None:
            log.info("auto-resume: no mid-run session to resume")
            return
        engine = getattr(self._tuner_tab, "_engine", None)
        if engine is not None and engine.status != "idle":
            log.info("auto-resume: engine already active (%s)", engine.status)
            return
        log.info("auto-resume: resuming session %d (%s)", session.id, session.status)
        self._tuner_tab._resume_session(session.id)

    def _tell_still_running(self) -> None:
        current = load_settings()
        if current.tray_notice_shown:
            return
        current.tray_notice_shown = True
        save_settings(current)
        self._settings.tray_notice_shown = True
        from corecycler.vendor.corex.app.alerts import notify

        notify("ZenWatt", "ZenWatt is still running in the top bar", self._tray)

    def closeEvent(self, event) -> None:
        if not self._quitting and self._tray is not None and self._settings.keep_running_in_tray:
            event.ignore()
            self.hide()
            self._tell_still_running()
            return
        # Unsaved profile edits: save, discard or keep editing before anything else.
        panel = getattr(getattr(self, "_zensmu_tab", None), "_workload_panel", None)
        if panel is not None and not panel.confirm_close():
            event.ignore()
            return
        # Check if ANYTHING is running here (manual test, tuner or memory stress).
        # A session in the background service carries on without this window.
        memory = getattr(self, "_memory_tab", None)
        if (
            (self._worker and self._worker.isRunning())
            or self._tuner_tab.needs_stop
            or self._igpu_tab.runs_here
            or (memory is not None and memory._stress_worker is not None and memory._stress_worker.isRunning())
        ):
            reply = QMessageBox.question(
                self,
                "Test Running",
                "A test is still running. Stop and exit?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self._closing = True
        # Looked at again: a test may have ended while the question was open.
        manual_running = self._worker and self._worker.isRunning()
        tuner_running = self._tuner_tab.needs_stop or self._igpu_tab.runs_here

        # Stop manual test worker
        if manual_running:
            # Disconnect logger BEFORE stopping worker — prevents queued signals
            # from writing to the DB after we close it
            if self._logger and self._worker:
                with contextlib.suppress(RuntimeError):
                    self._worker.core_started.disconnect(self._logger.on_core_started)
                    self._worker.core_finished.disconnect(self._logger.on_core_finished)
                    self._worker.status_updated.disconnect(self._logger.on_status_updated)
                    self._worker.cycle_completed.disconnect(self._logger.on_cycle_completed)
                    self._worker.test_completed.disconnect(self._logger.on_test_completed)
                # Mark the run as stopped before closing DB
                with contextlib.suppress(Exception):
                    self._logger.on_test_stopped()
                self._logger = None

            # Disconnect thread-safety cache signals, and the finished handler:
            # its queued delivery lands after this method closes the database.
            if not isinstance(self._worker, all_core.AllCoreWorker):
                with contextlib.suppress(RuntimeError):
                    self._worker.status_updated.disconnect(self._on_status_cached)
                    self._worker.cycle_completed.disconnect(self._on_cycle_cached)
            with contextlib.suppress(RuntimeError, TypeError):
                self._worker.finished.disconnect(self._on_worker_finished)

            self._worker.scheduler.force_stop()
            if not self._worker.wait(STOP_WAIT_MS):
                self._worker.terminate()
                self._worker.wait(2000)

        # Stop auto-tuner
        if tuner_running:
            self._tuner_tab.force_stop()
            self._igpu_tab.force_stop()

        # Stop memory stress test if running
        if hasattr(self, "_memory_tab"):
            self._memory_tab.force_stop()

        self.shut_down()
        event.accept()

    def shut_down(self) -> None:
        """Save and end everything of this window, once. One step that fails does not stop the others."""
        if getattr(self, "_shut", False):
            return
        self._shut = True
        reapplier = getattr(self, "_co_reapplier", None)
        steps = [
            reapplier.stop if reapplier is not None else None,
            self._save_size,
            self._safety_timer.stop,
            self._update_timer.stop,
            self._update_dialog.shutdown,
            self._elapsed_timer.stop,
            self._tuner_telemetry_timer.stop,
            self._monitor_tab.stop_monitoring,
            self._hw_monitor_tab.shutdown,
            self._tuner_tab.shutdown,
            self._zensmu_tab.shutdown,
            self._memory_tab.shutdown,
            self._igpu_tab.shutdown,
            self._lact_tab.shutdown,
            self._fans_tab.shutdown,
            self._msr.close if self._msr else None,
            self._history_db.close if self._history_db else None,
        ]
        for step in steps:
            if step is None:
                continue
            try:
                step()
            except Exception:
                log.exception("a part of the window did not end cleanly")

    def _save_size(self) -> None:
        # save window size on top of the settings as stored now: tabs save
        # their own values (e.g. the CPU stop temperature) while the app runs.
        current = load_settings()
        current.window_width = self.width()
        current.window_height = self.height()
        save_settings(current)
