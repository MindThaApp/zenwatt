"""The all-cores-at-once load test, with faked backends and processes."""

from __future__ import annotations

import sys as _sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

_sys.path.insert(0, str(Path(__file__).parent))

from test_main_window_wiring import _build, _topo, _wait

from corecycler.engine import parallel
from corecycler.engine.backends.base import StressResult
from corecycler.gui import all_core
from corecycler.gui import main_window as mw
from corecycler.gui.config_tab import LOAD_ALL, LOAD_ONE, ConfigTab
from corecycler.history.db import HistoryDB


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture(autouse=True)
def no_modal(monkeypatch):
    monkeypatch.setattr(mw, "QMessageBox", MagicMock())
    return mw.QMessageBox


@pytest.fixture
def window(monkeypatch, tmp_path, db):
    win = _build(monkeypatch, tmp_path, db=db)
    yield win
    win._history_db = None
    win.shut_down()


class FakeSupervisor:
    """Stands in for the engine's supervisor: nothing is started."""

    seen: list = []
    hold = False

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def run(self, lanes, config_for, duration):
        FakeSupervisor.seen.append((self.kwargs, lanes, [config_for(lane) for lane in lanes], duration))
        stop = self.kwargs["stop_event"]
        if FakeSupervisor.hold:
            stop.wait(10)
            return {lane.core_id: None for lane in lanes}
        return {lane.core_id: StressResult(lane.core_id, True, duration) for lane in lanes}


@pytest.fixture
def ready(window, monkeypatch):
    FakeSupervisor.seen, FakeSupervisor.hold = [], False
    backend = MagicMock()
    backend.is_available.return_value = True
    monkeypatch.setattr(mw, "get_backend", lambda _n: backend)
    monkeypatch.setattr(mw, "read_cpu_temperature", lambda: 50.0)
    monkeypatch.setattr(parallel, "Supervisor", FakeSupervisor)
    monkeypatch.setattr(mw.core_limits_prompt, "clear_for_run", MagicMock(side_effect=AssertionError("limits")))
    window._config_tab._load_combo.setCurrentText(LOAD_ALL)
    return window


def _result(core=0, passed=False, error_type=None, message="boom"):
    return StressResult(core, passed, 1.0, None if passed else message, error_type)


def _verdict(results, **over):
    args = {
        "cores": [0, 1],
        "elapsed": 30.0,
        "duration": 60,
        "stopped": False,
        "over_temperature": False,
        "sensor_lost": False,
        "limit_c": 90.0,
    }
    return all_core.verdict(results, **(args | over))


class TestControls:
    def test_controls_that_do_not_apply_are_off_and_say_why(self):
        tab = ConfigTab(_topo())
        tip = tab._variable_load.toolTip()
        tab._load_combo.setCurrentText(LOAD_ALL)
        assert tab.all_cores
        for widget in (tab._mode_combo, tab._cycles_spin, tab._variable_load, tab._stop_on_error, tab._cores_input):
            assert not widget.isEnabled()
            assert "all cores" in widget.toolTip()
        assert tab._max_temp_spin.isEnabled()
        assert tab._threads_spin.isEnabled()
        tab._load_combo.setCurrentText(LOAD_ONE)
        assert tab._variable_load.isEnabled()
        assert tab._variable_load.toolTip() == tip
        assert not tab._retest_failed_btn.isEnabled()


class TestRun:
    def test_every_core_is_loaded_with_a_stop_temperature(self, ready):
        ready._start_test()
        _wait(lambda: ready._worker is None)
        kwargs, lanes, configs, duration = FakeSupervisor.seen[0]
        assert [lane.core_id for lane in lanes] == sorted(ready._topology.cores)
        assert all("all_cores" in str(lane.work_dir) for lane in lanes)
        assert kwargs["thermal"].require_sensor
        assert kwargs["thermal"].max_temperature > 0
        assert duration == 600
        assert "no errors seen" in ready._status_msg.text()
        assert ready._start_btn.isEnabled()
        assert not ready._stop_btn.isEnabled()

    def test_per_core_results_and_history_stay(self, ready):
        ready._results_tab._table.setRowCount(3)
        ready._config_tab.set_failed_cores([1])
        ready._start_test()
        _wait(lambda: ready._worker is None)
        assert ready._results_tab._table.rowCount() == 3
        assert ready._config_tab._last_failed_cores == [1]
        assert ready._history_db.list_runs() == []

    def test_stop_ends_the_run(self, ready):
        FakeSupervisor.hold = True
        ready._start_test()
        assert not ready._config_tab._load_combo.isEnabled()
        ready._stop_test()
        _wait(lambda: ready._worker is None)
        assert "stopped" in ready._status_msg.text()
        assert ready._config_tab._load_combo.isEnabled()

    def test_closing_the_window_stops_the_run(self, ready, no_modal):
        FakeSupervisor.hold = True
        ready._start_test()
        worker = ready._worker
        no_modal.question.return_value = no_modal.StandardButton.Yes
        ready._quitting = True
        ready.closeEvent(MagicMock())
        assert not worker.isRunning()

    def test_no_temperature_reading_starts_nothing(self, ready, monkeypatch, no_modal):
        monkeypatch.setattr(mw, "read_cpu_temperature", lambda: None)
        ready._start_test()
        assert ready._worker is None
        assert no_modal.warning.called

    def test_an_update_blocks_the_start(self, ready, monkeypatch):
        monkeypatch.setattr(mw.start_guard, "refuses", lambda _w: True)
        ready._start_test()
        assert ready._worker is None

    def test_a_stop_before_the_thread_begins_starts_nothing(self, ready, tmp_path):
        runner = parallel.ParallelStress(
            ready._topology, MagicMock(), MagicMock(threads=1), mw.SchedulerConfig(), tmp_path, single_use=True
        )
        runner.stop()
        assert runner.run() == {}
        assert FakeSupervisor.seen == []


class TestVerdict:
    def test_over_temperature_blames_no_core(self):
        line, lines = _verdict({0: _result(0, error_type="thermal")}, over_temperature=True)
        assert "No core is blamed" in line
        assert not any("core 0" in text for text in lines)

    def test_unattributed_hardware_error_names_no_core(self):
        line, lines = _verdict({0: _result(0, error_type="mce_unattributed")})
        assert "no core named" in line
        assert lines[-1] == all_core.NOT_TRACED

    def test_a_load_error_says_it_may_not_be_that_core(self):
        _, lines = _verdict({1: _result(1, error_type="computation")})
        assert "load on core 1" in lines[0]
        assert lines[-1] == all_core.NOT_TRACED

    def test_a_run_that_could_not_start(self):
        line, _ = _verdict({0: _result(0, error_type="startup", message="no scope")})
        assert "could not be completed" in line
        assert "no scope" in line

    def test_passed_stopped_and_cut_short(self):
        ok = {0: _result(0, passed=True), 1: _result(1, passed=True)}
        assert "no errors seen" in _verdict(ok)[0]
        assert "stopped" in _verdict({}, stopped=True)[0]
        assert "no verdict" in _verdict({})[0]
        assert "could no longer be read" in _verdict({}, sensor_lost=True)[0]


class TestMemory:
    def test_only_ycruncher_is_sized(self):
        assert all_core.memory_per_load_mb("mprime", 16) is None

    def test_ycruncher_shares_the_free_memory(self, monkeypatch):
        monkeypatch.setattr(all_core, "lane_cgroup_parent", lambda: None)
        monkeypatch.setattr(all_core, "memory_budget", lambda *a, **k: MagicMock(per_instance_mb=300))
        assert all_core.memory_per_load_mb("y-cruncher", 16) == 300
        monkeypatch.setattr(all_core, "memory_budget", lambda *a, **k: MagicMock(per_instance_mb=1))
        with pytest.raises(RuntimeError, match="memory"):
            all_core.memory_per_load_mb("y-cruncher", 16)
