"""MainWindow construction and control flow against a hermetic environment.

test_main_window.py drives the slots bound to a SimpleNamespace. This file
builds the REAL window, with every door to the user's machine replaced: the
history database is in-memory, settings are never written, topology, MSR and
hwmon are stand-ins, and the worker thread is never started.
"""

from __future__ import annotations

import json
import os
import sys as _sys
from unittest.mock import MagicMock, patch

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.config.settings import AppSettings, save_profile
from corecycler.engine.backends.base import StressResult
from corecycler.engine.scheduler import CoreTestStatus
from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.gui import main_window as mw
from corecycler.history.db import HistoryDB, OldFileStaysError, RunRecord
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _topo(cores: int = 2) -> CPUTopology:
    topo = CPUTopology(
        model_name="Test 8C X3D",
        family=26,
        model=0x44,
        physical_cores=cores,
        logical_cpus_count=cores * 2,
        smt_enabled=True,
        ccds=2,
        is_x3d=True,
        vcache_ccd=0,
    )
    for cid in range(cores):
        topo.cores[cid] = PhysicalCore(core_id=cid, ccd=cid, ccx=None, logical_cpus=(cid, cid + 8))
    return topo


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture(autouse=True)
def no_modal(monkeypatch):
    monkeypatch.setattr(mw, "QMessageBox", MagicMock())
    return mw.QMessageBox


def _settings(tmp_path, **over):
    s = AppSettings(work_dir=str(tmp_path / "work"))
    for key, value in over.items():
        setattr(s, key, value)
    return s


def _build(
    monkeypatch,
    tmp_path,
    *,
    db=None,
    db_factory=None,
    settings=None,
    topology=None,
    bios=(False, "", ""),
    adopt=None,
):
    _qapp()
    monkeypatch.setattr(mw, "load_all", MagicMock())
    monkeypatch.setattr(mw, "load_settings", lambda: settings or _settings(tmp_path))
    monkeypatch.setattr(mw, "save_settings", MagicMock())
    monkeypatch.setattr(mw, "HistoryDB", db_factory or (lambda: db))
    monkeypatch.setattr(mw, "adopt_legacy_root_db", adopt or (lambda _d: None))
    monkeypatch.setattr(mw, "detect_topology", lambda: topology or _topo())
    monkeypatch.setattr(mw, "detect_bios_change", bios if callable(bios) else (lambda _d: bios))
    monkeypatch.setattr(mw, "MSRReader", MagicMock)
    monkeypatch.setattr(mw, "HWMonReader", MagicMock)
    monkeypatch.setattr(mw, "read_core_frequencies", lambda: {0: 4500.0, 1: 4400.0})
    win = mw.MainWindow()
    _built.append(win)
    return win


_built: list = []


@pytest.fixture(autouse=True)
def _shutdown_windows():
    """Join the sensor thread and stop timers of every window a test built."""
    yield
    while _built:
        win = _built.pop()
        win._history_db = None
        win.shut_down()


@pytest.fixture
def window(monkeypatch, tmp_path, db):
    win = _build(monkeypatch, tmp_path, db=db)
    yield win
    win._history_db = None


def _wait(done, ms: int = 5000) -> None:
    from PySide6.QtCore import QDeadlineTimer
    from PySide6.QtWidgets import QApplication

    deadline = QDeadlineTimer(ms)
    while not done():
        assert not deadline.hasExpired(), "timed out"
        QApplication.processEvents()


def _mock_worker(running: bool = True):
    worker = MagicMock()
    worker.isRunning.return_value = running
    worker.wait.return_value = False
    return worker


class TestWorkerBridge:
    def test_every_scheduler_callback_reaches_a_signal(self):
        _qapp()
        scheduler = MagicMock()
        worker = mw.TestWorker(scheduler)
        seen = {}
        worker.core_started.connect(lambda c, cyc: seen.setdefault("start", (c, cyc)))
        worker.core_finished.connect(lambda c, r: seen.setdefault("finish", c))
        worker.status_updated.connect(lambda c, s: seen.setdefault("status", c))
        worker.cycle_completed.connect(lambda cyc: seen.setdefault("cycle", cyc))
        worker.test_completed.connect(lambda payload: seen.setdefault("done", payload))

        result = StressResult(core_id=0, passed=True, duration_seconds=1.0)
        scheduler.on_core_start[0](0, 1)
        scheduler.on_core_finish[0](0, result)
        scheduler.on_status_update[0](0, CoreTestStatus(core_id=0))
        scheduler.on_cycle_complete[0](2)
        scheduler.on_test_complete[0]({0: [result]})

        assert seen["start"] == (0, 1)
        assert seen["finish"] == 0
        assert seen["status"] == 0
        assert seen["cycle"] == 2
        assert json.loads(seen["done"])["0"][0]["passed"] is True

    def test_run_delegates_to_the_scheduler(self):
        _qapp()
        scheduler = MagicMock()
        worker = mw.TestWorker(scheduler)
        worker.run()
        assert scheduler.run.called


class TestConstruction:
    def test_the_settings_menu_offers_zoom_and_shows_the_level(self, monkeypatch, tmp_path, db):
        from corecycler.gui.widgets import zoom

        class Still:
            available = False

        qapp = _qapp()
        monkeypatch.setattr(zoom, "save_settings", lambda _s: None)
        z = zoom.Zoom(qapp, live=Still())
        monkeypatch.setattr(z, "highest", lambda: zoom.MAX_PERCENT)  # other tests' windows do not count
        monkeypatch.setattr(qapp, "_zoom", z, raising=False)
        win = _build(monkeypatch, tmp_path, db=db)
        try:
            assert win._zoom_menu.title() == "Zoom (100%)"
            larger, smaller, normal = win._zoom_menu.actions()
            larger.trigger()
            z._apply()
            assert win._zoom_menu.title() == "Zoom (110%)" and win._settings.zoom_percent == 110
            assert "next time ZenWatt starts" in win.statusBar().currentMessage()
            smaller.trigger()
            smaller.trigger()
            z._apply()
            assert z.percent == 90
            normal.trigger()
            z._apply()
            assert z.percent == 100
        finally:
            z.changed.disconnect()
            z.deleteLater()

    def test_one_monitor_tab_with_three_pages(self, window):
        names = [window._tabs.tabText(i) for i in range(window._tabs.count())]
        assert sum("Monitor" in n for n in names) == 1
        assert "Hardware" not in names
        hw = window._hw_monitor_tab
        assert window._tabs.indexOf(hw) == names.index("Monitor")
        pages = [hw.pages.tabText(i) for i in range(hw.pages.count())]
        assert pages == ["Test cores", "Power && cores", "All sensors"]
        assert hw.pages.widget(0) is window._monitor_tab

    def test_sensors_idle_on_test_cores_page(self, window):
        hw = window._hw_monitor_tab
        window._tabs.setCurrentWidget(hw)
        window.show()
        assert hw.pages.tabText(hw.pages.currentIndex()) == "All sensors"  # the page the app opens on
        hw.pages.setCurrentWidget(window._monitor_tab)
        assert not hw.controller.tab_visible
        hw.pages.setCurrentWidget(hw.panel)
        assert hw.controller.tab_visible
        hw.pages.setCurrentWidget(window._monitor_tab)
        assert not hw.controller.tab_visible

    def test_the_window_wires_every_tab(self, window):
        assert window._tabs.count() == 11
        assert window._tabs.tabText(window._tabs.indexOf(window._igpu_tab)) == "iGPU Tuning"
        assert window._history_db is not None
        assert window._topology.model_name == "Test 8C X3D"
        assert window._start_btn.isEnabled()
        assert not window._stop_btn.isEnabled()

    def test_every_tab_opens_without_lact_the_smu_driver_or_stress_tools(self, monkeypatch, tmp_path, db):
        from PySide6.QtWidgets import QApplication

        from corecycler.gui import lact_tab
        from corecycler.power import lact
        from corecycler.smu import driver

        monkeypatch.setattr(lact_tab, "install_blocker", lambda: ("", True))  # whatever system runs the tests
        monkeypatch.setenv("PATH", str(tmp_path))
        monkeypatch.setattr(driver.RyzenSMU, "is_available", staticmethod(lambda *_a: False))
        monkeypatch.setattr(lact, "SOCKET_PATH", str(tmp_path / "no-lact"))
        win = _build(monkeypatch, tmp_path, db=db)
        win._lact_tab._client.path = lact.SOCKET_PATH
        win.show()
        for i in range(win._tabs.count()):
            win._tabs.setCurrentIndex(i)
            QApplication.processEvents()
        _wait(lambda: win._lact_tab.message.text() == lact.NOT_INSTALLED)
        assert win._lact_tab.content.isHidden()
        win._fans_tab.card_fans.emit(("Radeon",))
        assert win._lact_tab._cooler_cards == ("Radeon",)
        assert win._tab_keys()["lact"] is win._lact_tab  # its new name keeps the saved place of the tab
        assert win._tabs.tabText(win._tabs.indexOf(win._lact_tab)) == "Graphics card"
        win.hide()
        win._history_db = None

    def test_a_bios_change_reaches_the_history_tab(self, monkeypatch, tmp_path, db):
        db.create_run(RunRecord(started_at="2026-07-20T10:00:00+00:00", status="running"))
        win = _build(
            monkeypatch,
            tmp_path,
            db=db,
            bios=(True, "2401", "2402"),
            adopt=lambda _d: {"runs": 2},
        )
        assert win._bios_changed
        assert win._history_tab._bios_warning == "BIOS changed: 2401 -> 2402"
        win._history_db = None

    def test_adoption_and_bios_failures_do_not_stop_startup(self, monkeypatch, tmp_path, db):
        def _boom(_d):
            raise OSError("unreadable")

        win = _build(monkeypatch, tmp_path, db=db, bios=_boom, adopt=_boom)
        assert win._history_db is db
        assert not win._bios_changed
        win._history_db = None

    def test_an_unusable_database_leaves_the_window_running(self, monkeypatch, tmp_path):
        def _boom():
            raise OSError("locked")

        win = _build(monkeypatch, tmp_path, db_factory=_boom)
        assert win._history_db is None
        assert win._tabs.count() == 11

    def test_history_recording_can_be_switched_off(self, monkeypatch, tmp_path, db):
        win = _build(monkeypatch, tmp_path, db=db, settings=_settings(tmp_path, record_history=False))
        assert win._history_db is None

    def test_a_readable_msr_is_left_out_of_the_privilege_warning(self, monkeypatch, tmp_path, db):
        from PySide6.QtWidgets import QLabel

        real_open = os.open

        def fake_open(path, *args, **kwargs):
            if str(path) == "/dev/cpu/0/msr":  # access.detect passes a Path
                return real_open(os.devnull, os.O_RDONLY)
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", fake_open)
        win = _build(monkeypatch, tmp_path, db=db)
        warnings = [label.text() for label in win._status_bar.findChildren(QLabel) if "unavailable" in label.text()]
        assert not any("MSR" in text for text in warnings)
        win._history_db = None


class TestStartTest:
    def _ready(self, window, monkeypatch, *, available=True):
        backend = MagicMock()
        backend.is_available.return_value = available
        monkeypatch.setattr(mw, "get_backend", lambda _n: backend)
        monkeypatch.setattr(mw, "TestWorker", MagicMock())
        return backend

    def test_refuses_without_topology(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)
        window._topology = None
        window._start_test()
        assert window._worker is None
        assert no_modal.warning.called

    def test_refuses_while_memory_stress_runs(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)
        window._memory_tab._stress_worker = _mock_worker()
        window._start_test()
        assert window._worker is None
        assert no_modal.warning.call_args.args[1] == "Memory Stress Active"

    def test_an_active_tuner_session_can_be_declined(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)
        sid = tp.create_session(window._history_db, TunerConfig(), bios_version="2402", cpu_model="Test")
        tp.update_session_status(window._history_db, sid, "running")
        no_modal.question.return_value = no_modal.StandardButton.No
        window._start_test()
        assert window._worker is None

    def test_an_unknown_backend_is_refused(self, window, monkeypatch, no_modal):
        def _missing(_n):
            raise KeyError("nope")

        monkeypatch.setattr(mw, "get_backend", _missing)
        monkeypatch.setattr(mw, "TestWorker", MagicMock())
        window._start_test()
        assert window._worker is None
        assert "Unknown backend" in no_modal.warning.call_args.args[2]

    def test_an_uninstalled_backend_is_refused(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch, available=False)
        asked = []
        monkeypatch.setattr(mw, "ensure_tool", lambda parent, key: asked.append(key) or False)
        window._start_test()
        assert window._worker is None
        assert len(asked) == 1, "the user must be offered a path before the test is refused"

    def test_an_uninstalled_backend_starts_once_the_user_supplies_a_path(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch, available=False)
        monkeypatch.setattr(mw, "ensure_tool", lambda parent, key: True)
        window._start_test()
        assert window._worker is not None

    def test_a_scheduler_that_cannot_start_is_reported(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)

        def _boom(**_kwargs):
            raise RuntimeError("no work dir")

        monkeypatch.setattr(mw, "CoreScheduler", _boom)
        window._start_test()
        assert window._worker is None
        assert "Failed to initialize scheduler" in no_modal.warning.call_args.args[2]

    def test_an_uncreatable_work_dir_is_reported_not_crashed(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)

        def _denied(_configured):
            raise PermissionError("read-only work root")

        monkeypatch.setattr(mw, "ensure_work_dir", _denied)
        window._start_test()
        assert window._worker is None
        assert "Work directory unavailable" in no_modal.warning.call_args.args[1]
        assert "read-only work root" in no_modal.warning.call_args.args[2]

    def test_a_started_test_locks_the_ui_and_logs_history(self, window, monkeypatch):
        self._ready(window, monkeypatch)
        window._start_test()
        assert window._worker is not None
        assert window._worker.start.called
        assert not window._start_btn.isEnabled()
        assert window._stop_btn.isEnabled()
        assert window._logger is not None
        assert window._elapsed_timer.isActive()
        window._elapsed_timer.stop()

    def test_a_broken_history_logger_does_not_stop_the_test(self, window, monkeypatch):
        self._ready(window, monkeypatch)

        def _boom(*_args, **_kwargs):
            raise OSError("db gone")

        monkeypatch.setattr(mw, "TestRunLogger", _boom)
        window._start_test()
        assert window._worker is not None
        assert window._logger is None
        window._elapsed_timer.stop()


class TestStopTest:
    def test_stopping_without_a_worker_is_a_noop(self, window):
        window._stop_test()
        assert window._worker is None

    def test_stopping_flushes_telemetry_and_signals_the_scheduler(self, window):
        worker = _mock_worker()
        window._worker = worker
        logger = MagicMock()
        window._logger = logger
        window._core_telemetry[0] = {
            "max_freq": 5000.0,
            "max_temp": 80.0,
            "min_vcore": 1.1,
            "max_vcore": 1.3,
        }
        window._stop_test()
        assert logger.update_core_telemetry_peaks.called
        assert worker.scheduler.stop.called
        assert window._logger is logger  # the core under test may still fail while it stops
        logger.save_error = ""
        window._on_worker_finished()
        assert logger.on_test_stopped.called
        assert window._logger is None
        assert window._core_telemetry == {}

    def test_a_history_that_could_not_be_saved_is_said(self, window):
        window._worker = _mock_worker()
        window._logger = MagicMock(save_error="database or disk is full")
        window._stop_test()
        window._on_worker_finished()
        assert window._status_msg.text() == "Test stopped. Not saved in the history: database or disk is full"


class TestCoreFinished:
    def _telemetry(self):
        return {
            "max_freq": 5000.0,
            "max_stretch_pct": 2.5,
            "core_watts": 21.0,
            "max_temp": 81.5,
            "last_vcore": 1.2,
            "min_vcore": 1.1,
            "max_vcore": 1.3,
        }

    def test_a_finished_core_logs_its_peaks(self, window):
        window._core_status_cache[0] = CoreTestStatus(core_id=0, state="passed")
        window._core_telemetry[0] = self._telemetry()
        logger = MagicMock()
        window._logger = logger
        window._on_core_finished(0, StressResult(core_id=0, passed=True, duration_seconds=10.0))
        assert logger.update_core_telemetry_peaks.called
        assert 0 not in window._core_telemetry

    def test_a_failed_peak_write_is_surfaced(self, window, caplog):
        window._core_telemetry[0] = self._telemetry()
        logger = MagicMock()
        logger.update_core_telemetry_peaks.side_effect = OSError("db gone")
        window._logger = logger
        with caplog.at_level("ERROR", logger="corecycler.gui.main_window"):
            window._on_core_finished(0, StressResult(core_id=0, passed=False, duration_seconds=1.0))
        assert "Failed to record telemetry peaks" in caplog.text


class TestStatusSlots:
    def test_status_update_reaches_the_core_grid(self, window):
        window._on_status_updated(0, CoreTestStatus(core_id=0, state="testing"))
        assert window._core_grid._cells[0] is not None

    def test_cycle_completion_is_announced(self, window):
        window._on_cycle_completed(2)
        assert window._status_msg.text() == "Cycle 3 complete"

    def test_a_non_numeric_core_key_is_skipped(self, window):
        window._config_tab.set_failed_cores = MagicMock()
        window._on_test_completed(json.dumps({"abc": [{"passed": False}], "2": [{"passed": False}]}))
        assert window._config_tab.set_failed_cores.call_args.args == ([2],)

    def test_a_test_that_never_started_fails_no_core(self, window):
        fault = {"passed": False, "error_type": "startup", "error_message": "mprime is gone"}
        window._config_tab.set_failed_cores = MagicMock()
        window._on_test_completed(json.dumps({"0": [fault], "1": [{"passed": True}]}))
        assert window._config_tab.set_failed_cores.call_args.args == ([],)
        window._worker = _mock_worker()
        window._stop_btn.setEnabled(True)
        window._on_worker_finished()
        assert "could be tested: mprime is gone" in window._status_msg.text()

    def test_worker_completion_restores_the_ui(self, window):
        window._worker = _mock_worker()
        window._logger = MagicMock(save_error="")
        window._stop_btn.setEnabled(True)
        window._on_worker_finished()
        assert window._status_msg.text() == "Test complete"
        assert window._start_btn.isEnabled()
        assert window._worker is None
        assert window._logger is None

    def test_worker_completion_after_a_stop_says_so(self, window):
        window._worker = _mock_worker()
        window._stop_btn.setEnabled(False)
        window._on_worker_finished()
        assert window._status_msg.text() == "Test stopped"


class TestTunerAndMemoryBridges:
    def test_tuner_elapsed_reaches_the_core_grid(self, window):
        window._on_tuner_core_elapsed(1, 12.5)
        assert window._core_grid._cells[1] is not None

    def test_memory_stress_completion_releases_the_starters(self, window):
        window._start_btn.setEnabled(False)
        window._on_memory_stress_done(True)
        assert window._start_btn.isEnabled()

    def test_memory_stress_completion_keeps_start_locked_during_a_run(self, window):
        window._worker = _mock_worker()
        window._on_memory_stress_done(False)
        assert not window._start_btn.isEnabled()

    def test_a_loaded_profile_switches_to_the_curve_optimizer(self, window):
        window._on_load_co_profile({0: -30})
        assert window._tabs.currentWidget() is window._smu_tab

    def test_opening_the_curve_optimizer_rereads_the_offsets(self, window):
        window._smu_tab._read_all_co = MagicMock()
        window._on_tab_changed(window._tabs.indexOf(window._smu_tab))
        assert window._smu_tab._read_all_co.called

    def test_other_tabs_do_not_reread_the_offsets(self, window):
        window._smu_tab._read_all_co = MagicMock()
        window._on_tab_changed(window._tabs.indexOf(window._results_tab))
        assert not window._smu_tab._read_all_co.called


class TestElapsedWatchdog:
    def test_without_a_worker_nothing_happens(self, window):
        window._update_elapsed()
        assert window._status_msg.text() == "Ready"

    def test_a_worker_that_exited_is_cleaned_up(self, window):
        window._worker = _mock_worker(running=False)
        window._stop_btn.setEnabled(True)
        window._update_elapsed()
        assert window._worker is None
        assert "worker exited unexpectedly" in window._status_msg.text()

    def test_telemetry_for_an_unknown_core_is_skipped(self, window):
        window._active_test_core = 99
        window._feed_core_grid_telemetry()
        assert window._core_telemetry == {}

    def test_a_telemetry_sample_is_recorded(self, window):
        window._msr.is_available.return_value = False
        hwmon = MagicMock()
        hwmon.tccd_temps = {1: 72.0}
        hwmon.tctl_c = 65.0
        hwmon.vcore_v = 1.2
        window._hwmon.read.return_value = hwmon
        logger = MagicMock()
        window._logger = logger
        window._active_test_core = 0
        window._feed_core_grid_telemetry()
        assert logger.record_telemetry_sample.called
        assert window._core_telemetry[0]["max_freq"] == 4500.0


class TestProfileIo:
    def test_a_cancelled_save_writes_nothing(self, window, tmp_path):
        with patch("corecycler.gui.main_window.QFileDialog.getSaveFileName", return_value=("", "")):
            window._save_profile()
        assert not list(tmp_path.glob("*.json"))

    def test_a_profile_is_saved(self, window, tmp_path):
        out = tmp_path / "profile.json"
        with patch(
            "corecycler.gui.main_window.QFileDialog.getSaveFileName",
            return_value=(str(out), ""),
        ):
            window._save_profile()
        written = json.loads(out.read_text())
        assert written["seconds_per_core"] == window._config_tab.get_profile().seconds_per_core

    def test_a_failed_save_is_reported(self, window, tmp_path, no_modal, monkeypatch):
        import corecycler.config.settings as settings

        def _boom(*_args, **_kwargs):
            raise OSError("read-only")

        monkeypatch.setattr(settings, "save_profile", _boom)
        with patch(
            "corecycler.gui.main_window.QFileDialog.getSaveFileName",
            return_value=(str(tmp_path / "p.json"), ""),
        ):
            window._save_profile()
        assert "Failed to save profile" in no_modal.warning.call_args.args[2]

    def test_a_cancelled_load_changes_nothing(self, window):
        before = window._config_tab.get_profile()
        with patch("corecycler.gui.main_window.QFileDialog.getOpenFileName", return_value=("", "")):
            window._load_profile()
        assert window._config_tab.get_profile() == before

    def test_a_profile_is_loaded(self, window, tmp_path):
        src = tmp_path / "profile.json"
        profile = window._config_tab.get_profile()
        profile.seconds_per_core = 123
        save_profile(profile, src)
        with patch(
            "corecycler.gui.main_window.QFileDialog.getOpenFileName",
            return_value=(str(src), ""),
        ):
            window._load_profile()
        assert window._config_tab.get_profile().seconds_per_core == 123

    def test_a_failed_load_is_reported(self, window, tmp_path, no_modal):
        with patch(
            "corecycler.gui.main_window.QFileDialog.getOpenFileName",
            return_value=(str(tmp_path / "missing.json"), ""),
        ):
            window._load_profile()
        assert "Failed to load profile" in no_modal.warning.call_args.args[2]


class TestAutoResume:
    def test_without_a_database_nothing_resumes(self, window, caplog):
        window._history_db = None
        with caplog.at_level("INFO", logger="corecycler.gui.main_window"):
            window.attempt_auto_resume()
        assert "no database available" in caplog.text

    def test_without_a_mid_run_session_nothing_resumes(self, window, caplog):
        window._tuner_tab._resume_session = MagicMock()
        with caplog.at_level("INFO", logger="corecycler.gui.main_window"):
            window.attempt_auto_resume()
        assert "no mid-run session" in caplog.text
        assert not window._tuner_tab._resume_session.called

    def test_an_active_engine_blocks_auto_resume(self, window, caplog):
        sid = tp.create_session(window._history_db, TunerConfig(), bios_version="2402", cpu_model="Test")
        tp.update_session_status(window._history_db, sid, "running")
        window._tuner_tab._engine = MagicMock(status="running")
        window._tuner_tab._resume_session = MagicMock()
        with caplog.at_level("INFO", logger="corecycler.gui.main_window"):
            window.attempt_auto_resume()
        assert "engine already active" in caplog.text
        assert not window._tuner_tab._resume_session.called

    def test_a_mid_run_session_is_resumed(self, window):
        sid = tp.create_session(window._history_db, TunerConfig(), bios_version="2402", cpu_model="Test")
        tp.update_session_status(window._history_db, sid, "running")
        window._tuner_tab._engine = None
        window._tuner_tab._resume_session = MagicMock()
        window.attempt_auto_resume()
        assert window._tuner_tab._resume_session.call_args.args == (sid,)


class TestCloseEvent:
    def test_an_idle_window_closes_cleanly(self, window):
        event = MagicMock()
        window.closeEvent(event)
        assert event.accept.called
        assert window._msr.close.called

    def test_a_declined_close_is_cancelled(self, window, no_modal):
        window._worker = _mock_worker()
        no_modal.question.return_value = no_modal.StandardButton.No
        event = MagicMock()
        window.closeEvent(event)
        assert event.ignore.called
        assert not event.accept.called

    def test_an_accepted_close_force_stops_the_worker(self, window, no_modal):
        worker = _mock_worker()
        window._worker = worker
        logger = MagicMock()
        window._logger = logger
        no_modal.question.return_value = no_modal.StandardButton.Yes
        event = MagicMock()
        window.closeEvent(event)
        assert logger.on_test_stopped.called
        assert worker.scheduler.force_stop.called
        assert worker.terminate.called
        assert event.accept.called

    def test_a_running_tuner_is_force_stopped(self, window, no_modal):
        window._tuner_tab.force_stop = MagicMock()
        window._tuner_tab._engine = MagicMock(status="running")
        no_modal.question.return_value = no_modal.StandardButton.Yes
        event = MagicMock()
        window.closeEvent(event)
        assert window._tuner_tab.force_stop.called
        assert event.accept.called

    def test_a_paused_tuner_whose_last_test_still_runs_is_stopped_too(self, window, no_modal):
        window._tuner_tab.force_stop = MagicMock()
        window._tuner_tab._engine = MagicMock(status="paused", test_in_flight=True)
        no_modal.question.return_value = no_modal.StandardButton.Yes
        window.closeEvent(MagicMock())
        assert window._tuner_tab.force_stop.called

    def test_a_test_that_ends_while_the_question_is_open(self, window, no_modal):
        window._worker = _mock_worker()

        def answer(*_a, **_k):
            window._worker = None  # finished and cleaned up behind the dialog
            return no_modal.StandardButton.Yes

        no_modal.question.side_effect = answer
        event = MagicMock()
        window.closeEvent(event)
        assert event.accept.called


class TestTrustCoWrites:
    def test_saved_trust_mode_shows_warning_and_reaches_tab(self, monkeypatch, tmp_path, db):
        win = _build(monkeypatch, tmp_path, db=db, settings=_settings(tmp_path, trust_co_writes=True))
        try:
            assert win._smu_tab.trust_writes is True
            assert not win._trust_label.isHidden()
            assert win._co_reapplier is None  # re-apply off by default
        finally:
            win._history_db = None

    def test_toggle_persists_settings_and_hides_warning(self, monkeypatch, tmp_path, db):
        win = _build(monkeypatch, tmp_path, db=db, settings=_settings(tmp_path, trust_co_writes=True))
        try:
            win._smu_tab._trust_cb.setChecked(False)
            assert win._settings.trust_co_writes is False
            assert win._trust_label.isHidden()
            mw.save_settings.assert_called()
        finally:
            win._history_db = None


def test_start_stop_live_in_the_stress_test_tab(window):
    tab = window._config_tab
    assert window._start_btn is tab.start_btn and window._stop_btn is tab.stop_btn
    assert tab.isAncestorOf(window._start_btn)
    assert window._panic_btn.sizeHint().height() < 40


class TestTabOrderAndSafetyButtons:
    def test_monitor_is_first_and_power_tab_is_named(self, window):
        assert window._tabs.tabText(0) == "Monitor"
        assert window._tabs.currentWidget() is window._hw_monitor_tab
        assert window._tabs.tabText(window._tabs.indexOf(window._zensmu_tab)) == "Power && Clocks"
        assert window._tabs.tabBar().isMovable()

    def test_saved_order_is_applied(self, monkeypatch, tmp_path, db):
        settings = _settings(tmp_path, tab_order=["power", "history", "bogus"])
        win = _build(monkeypatch, tmp_path, db=db, settings=settings)
        assert win._tabs.widget(0) is win._zensmu_tab
        assert win._tabs.widget(1) is win._history_tab
        assert win._tabs.currentWidget() is win._hw_monitor_tab
        win._history_db = None

    def test_dragging_a_tab_saves_the_order(self, window, monkeypatch):
        saved = []
        monkeypatch.setattr(mw, "load_settings", lambda: AppSettings())
        monkeypatch.setattr(mw, "save_settings", lambda s: saved.append(list(s.tab_order)))
        window._tabs.tabBar().moveTab(window._tabs.indexOf(window._memory_tab), 0)
        assert saved and saved[-1][0] == "memory"
        assert len(saved[-1]) == window._tabs.count()

    def test_panic_only_while_a_test_runs(self, window, monkeypatch):
        window._update_safety_buttons()
        assert window._panic_btn.isHidden()
        monkeypatch.setattr(window, "_tuning_active", lambda: True)
        window._update_safety_buttons()
        assert not window._panic_btn.isHidden()

    def test_restore_good_only_on_testing_tabs(self, window):
        window._tabs.setCurrentWidget(window._hw_monitor_tab)
        assert window._restore_good_btn.isHidden()
        window._tabs.setCurrentWidget(window._tuner_tab)
        assert not window._restore_good_btn.isHidden()


def test_read_only_status_offers_the_access_setup(window, monkeypatch):
    """No password at startup: a normal user without the setup sees read-only
    mode and a button that opens the setup dialog; root sees neither."""
    import corecycler.access as acc
    import corecycler.gui.access_dialog as ad

    base = dict(
        helper_installed=False,
        helper_current=False,
        group_exists=False,
        user_listed=False,
        process_in_group=False,
        smu_present=True,
        cpufreq_writable=False,
        msr_readable=False,
    )
    monkeypatch.setattr(acc, "detect", lambda: acc.AccessState(is_root=False, **base))
    window.refresh_access_status()
    assert window._access_label.text().strip() == "Read-only mode"
    assert window._access_btn.isVisibleTo(window) and window._access_btn.text() == "Set up hardware access"
    with patch.object(ad.AccessSetupDialog, "exec", return_value=0) as ex:
        window._access_btn.click()
    ex.assert_called_once()
    monkeypatch.setattr(acc, "detect", lambda: acc.AccessState(is_root=True, **base))
    window.refresh_access_status()
    assert not window._access_btn.isVisibleTo(window)


class TestAccessBanner:
    @staticmethod
    def _state(**over):
        from corecycler.access import AccessState

        base = dict(
            is_root=False,
            helper_installed=True,
            helper_current=True,
            group_exists=True,
            user_listed=True,
            process_in_group=True,
            smu_present=True,
            cpufreq_writable=True,
            msr_readable=True,
        )
        base.update(over)
        return AccessState(**base)

    def _win(self, monkeypatch, tmp_path, db, state):
        from corecycler import access

        current = {"st": state}
        monkeypatch.setattr(access, "detect", lambda *a, **k: current["st"])
        win = _build(monkeypatch, tmp_path, db=db)
        win._state = current
        return win

    def test_shown_for_outdated_helper(self, monkeypatch, tmp_path, db):
        win = self._win(monkeypatch, tmp_path, db, self._state(helper_current=False))
        assert not win._access_banner.isHidden()
        assert "needs an update" in win._access_banner_text.text()
        assert win._access_banner_btn.text() == "Update hardware access"
        assert win._access_banner_btn.toolTip()

    def test_a_newer_helper_is_not_called_an_update(self, monkeypatch, tmp_path, db):
        win = self._win(monkeypatch, tmp_path, db, self._state(helper_current=False, installed_version=99))
        assert not win._access_banner.isHidden()
        assert "newer than this ZenWatt" in win._access_banner_text.text()
        assert win._access_banner_btn.text() == "Hardware access"
        assert "Installs" not in win._access_banner_btn.toolTip()

    def test_a_history_not_taken_over_is_said(self, monkeypatch, tmp_path, db):
        def adopt(_db):
            raise OSError("no room left")

        win = _build(monkeypatch, tmp_path, db=db, adopt=adopt)
        assert "was not taken over: no room left" in win.start_notes.text.text()

    def test_an_old_history_file_that_stays_is_not_called_a_failure(self, monkeypatch, tmp_path, db):
        def adopt(_db):
            raise OldFileStaysError("read-only")

        text = _build(monkeypatch, tmp_path, db=db, adopt=adopt).start_notes.text.text()
        assert "was taken over" in text and "could not be renamed: read-only" in text

    def test_shown_for_missing_helper(self, monkeypatch, tmp_path, db):
        win = self._win(
            monkeypatch,
            tmp_path,
            db,
            self._state(helper_installed=False, helper_current=False, user_listed=False, process_in_group=False),
        )
        assert not win._access_banner.isHidden()
        assert "isn't set up" in win._access_banner_text.text()
        assert win._access_banner_btn.text() == "Set up hardware access"

    def test_hidden_when_current(self, monkeypatch, tmp_path, db):
        win = self._win(monkeypatch, tmp_path, db, self._state())
        assert win._access_banner.isHidden()

    def test_button_runs_existing_action_and_hides_after_success(self, monkeypatch, tmp_path, db):
        win = self._win(monkeypatch, tmp_path, db, self._state(helper_current=False))
        calls = []

        def fake_dialog():
            calls.append(1)
            win._state["st"] = self._state()
            win.refresh_access_status()

        monkeypatch.setattr(win, "_open_access_dialog", fake_dialog)
        win._access_banner_btn.clicked.disconnect()
        win._access_banner_btn.clicked.connect(win._open_access_dialog)
        win._access_banner_btn.click()
        assert calls == [1]
        assert win._access_banner.isHidden()

    def test_button_is_wired_to_access_dialog_and_stays_after_cancel(self, monkeypatch, tmp_path, db):
        win = self._win(monkeypatch, tmp_path, db, self._state(helper_current=False))
        import corecycler.gui.access_dialog as ad

        dlg = MagicMock()
        monkeypatch.setattr(ad, "AccessSetupDialog", dlg)
        win._access_banner_btn.click()
        dlg.assert_called_once()
        assert not win._access_banner.isHidden()

    def test_close_hides_for_the_session(self, monkeypatch, tmp_path, db):
        win = self._win(monkeypatch, tmp_path, db, self._state(helper_current=False))
        win._access_banner_close.click()
        assert win._access_banner.isHidden()
        win.refresh_access_status()
        assert win._access_banner.isHidden()


class TestCoreListAndChrome:
    def test_core_list_hidden_idle_shown_with_results(self, window):
        window.show()
        assert not window._core_grid.isVisibleTo(window)
        window._on_tuner_core_update(0, "passed")
        assert window._core_grid.isVisibleTo(window)
        window._on_tuner_core_update(0, "pending")
        assert not window._core_grid.isVisibleTo(window)

    def test_always_show_setting_forces_core_list(self, window):
        window.show()
        window._core_list_action.setChecked(True)
        assert window._core_grid.isVisibleTo(window)
        assert window._settings.always_show_core_list

    def test_core_list_width_is_dragged_and_remembered(self, window):
        tabs = window._tabs
        window._on_always_show_core_list(True)
        assert not tabs._handle.isHidden()
        tabs.set_side_width(300)
        tabs.side_resized.emit(tabs.side_width)
        assert window._settings.core_list_width == 300
        assert "306px" in tabs.styleSheet()
        tabs.set_side_width(5000)
        assert tabs.side_width == 420
        tabs._handle.mouseDoubleClickEvent(None)
        assert window._settings.core_list_width == 200

    def test_settings_and_cpu_live_in_the_bottom_bar(self, window):
        bar = window._status_bar
        assert window._settings_btn.window() is window
        assert bar.isAncestorOf(window._settings_btn)
        assert bar.isAncestorOf(window._cpu_label)


def test_old_settings_file_without_core_list_field_loads():
    from corecycler.config.settings import AppSettings

    assert AppSettings().always_show_core_list is False


def test_the_uninstall_question_leads_to_the_real_pages(window, monkeypatch):
    shown = []
    monkeypatch.setattr(window._lact_tab, "show_card", shown.append)
    places = {p.label: p for p in window._reset_places()}
    for label, tab in (
        ("Fans", window._fans_tab),
        ("Graphics card", window._lact_tab),
        ("Power & Clocks", window._zensmu_tab),
    ):
        places[label].open("target")
        assert window._tabs.currentWidget() is tab
    assert shown == ["target"]


# --- updates ---------------------------------------------------------------------------


def test_updates_are_not_looked_for_unless_wanted(window, monkeypatch):
    asked = []
    monkeypatch.setattr(window._update_dialog, "check", lambda: asked.append(1))
    monkeypatch.setattr(window._update_dialog, "open", lambda: None)
    assert not window._update_timer.isActive() and not window._auto_update_action.isChecked()
    window._auto_update_action.setChecked(True)
    assert asked == [1] and window._update_timer.interval() == mw.UPDATE_EVERY_MS and window._update_timer.isActive()
    assert mw.save_settings.call_args.args[0].check_updates is True
    window._auto_update_action.setChecked(False)
    assert not window._update_timer.isActive() and mw.save_settings.call_args.args[0].check_updates is False
    window._update_action.trigger()
    assert asked == [1, 1]


def test_a_saved_choice_to_check_starts_the_timer(monkeypatch, tmp_path, db):
    win = _build(monkeypatch, tmp_path, db=db, settings=_settings(tmp_path, check_updates=True))
    assert win._update_timer.isActive() and win._update_timer.interval() == mw.UPDATE_FIRST_MS
    assert not win._update_dialog.running
    win.shut_down()
    assert not win._update_timer.isActive()


def test_a_newer_version_is_named_next_to_the_settings(window):
    assert window._news_btn.isHidden()
    window._update_dialog.news.emit("0.2.1")
    assert not window._news_btn.isHidden() and "0.2.1" in window._news_btn.text()
    window._update_dialog.news.emit("")
    assert window._news_btn.isHidden()


def test_nothing_starts_while_an_update_or_install_is_at_work(window, monkeypatch):
    from corecycler.gui import igpu_tab, memory_tab, start_guard

    told, started = [], []
    monkeypatch.setattr(start_guard, "QMessageBox", MagicMock(information=lambda *a: told.append(a[2])))
    monkeypatch.setattr(window, "_launch_test", lambda: started.append("test"))
    monkeypatch.setattr(window._tuner_tab, "_run_engine", lambda *_a: started.append("tuner"))
    monkeypatch.setattr(window._tuner_tab, "_resume_now", lambda *_a: started.append("resume"))
    monkeypatch.setattr(memory_tab, "_StressWorker", lambda *_a, **_k: started.append("memory"))
    monkeypatch.setattr(igpu_tab.IgpuTab, "config", lambda _s: started.append("igpu"))
    start_guard.hold("x", "LACT is being installed.")
    try:
        buttons = (window._start_btn, window._tuner_tab._start_btn, window._memory_tab._stress_btn)
        assert not any(b.isEnabled() for b in (*buttons, window._igpu_tab.start_btn))
        assert window._start_btn.toolTip() == "LACT is being installed."
        window._start_test()
        assert not window._tuner_tab._can_start_session()
        window._tuner_tab._resume_session(1)
        window._memory_tab._run_memory_stress()
        window._igpu_tab.start()
        assert not started and told == ["LACT is being installed."] * 5
    finally:
        start_guard.hold("x", "")
    assert all(b.isEnabled() for b in buttons) and window._start_btn.toolTip() == mw.START_TIP


def test_an_update_that_was_cut_off_is_shown(window, monkeypatch):
    opened = []
    monkeypatch.setattr(window._update_dialog, "open", lambda: opened.append(1))
    window._update_dialog.cut_off.emit(True)
    assert opened and not window._news_btn.isHidden() and window._news_btn.text() == "Update not finished"


def test_a_quit_that_is_called_off_keeps_the_update_window(window, monkeypatch):
    opened = []
    monkeypatch.setattr(window._update_dialog, "open", lambda: opened.append(1))
    monkeypatch.setattr(window, "quit_app", lambda: None)  # unsaved edits: keep editing
    window._quit_after_update()
    assert opened == [1]
