"""LACT, the SMU driver, a sensor chip or a stress tool goes away or refuses:
the app says so, keeps no old value as live, and blames no core."""

from __future__ import annotations

import json
import sys as _sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from corecycler import access
from corecycler.engine.backends.base import StressResult
from corecycler.monitor import hwmon as hwmon_mod
from corecycler.monitor import power as power_mod
from corecycler.power import co_effect, lact
from corecycler.smu import driver as drv
from corecycler.smu.commands import CPUGeneration, get_commands

REAL_IN_GROUP = getattr(access, "in_group", None)


def _chip(base: Path, number: int, name: str, **files: str) -> Path:
    d = base / f"hwmon{number}"
    d.mkdir(parents=True)
    (d / "name").write_text(name + "\n")
    for file, text in files.items():
        (d / file).write_text(text + "\n")
    return d


def _refusing_name(chip: Path) -> None:
    """Reading a folder fails with an OSError, like a refused or vanished file."""
    (chip / "name").unlink()
    (chip / "name").mkdir()


# --- sensors ------------------------------------------------------------------


def test_an_unreadable_chip_does_not_stop_the_power_reader(tmp_path, monkeypatch):
    base = tmp_path / "hwmon"
    _refusing_name(_chip(base, 0, "it87"))
    good = _chip(base, 1, "zenpower", power1_input="5000000")
    monkeypatch.setattr(power_mod, "HWMON_BASE", base)
    monkeypatch.setattr(power_mod, "RAPL_BASE", tmp_path / "none")
    assert power_mod.PowerMonitor()._hwmon_power_path == good / "power1_input"


def test_an_unreadable_chip_does_not_hide_the_cpu_temperature(tmp_path, monkeypatch):
    _refusing_name(_chip(tmp_path, 0, "it87"))
    good = _chip(tmp_path, 1, "k10temp")
    monkeypatch.setattr(co_effect, "HWMON", tmp_path)
    assert co_effect._k10temp_path() == good / "temp1_input"


def test_a_reloaded_chip_is_found_under_its_new_number(tmp_path, monkeypatch):
    base = tmp_path / "hwmon"
    _chip(base, 0, "k10temp", temp1_input="50000", temp1_label="Tctl")
    chip = _chip(base, 1, "it8689", in0_input="1200")
    monkeypatch.setattr(hwmon_mod, "HWMON_BASE", base)
    reader = hwmon_mod.HWMonReader()
    assert reader.read().vcore_v == 1.2
    chip.rename(tmp_path / "away")
    data = reader.read()
    assert data.vcore_v is None and data.tctl_c == 50
    (tmp_path / "away").rename(base / "hwmon7")
    assert reader.read().vcore_v == 1.2


# --- the SMU driver -------------------------------------------------------------


@pytest.fixture
def sysfs(tmp_path):
    d = tmp_path / "smu"
    d.mkdir()
    for name in ("smu_args", "mp1_smu_cmd", "rsmu_cmd", "smn"):
        (d / name).write_bytes(b"\0" * 24)
    return d


def _driver(sysfs, **kw):
    return drv.RyzenSMU(get_commands(CPUGeneration.ZEN5_GRANITE_RIDGE), sysfs, **kw)


def test_an_unloaded_driver_reads_no_remembered_offset(sysfs, tmp_path):
    smu = _driver(sysfs, trust_writes=True, shadow_path=tmp_path / "shadow.json")
    smu._shadow[0] = -20
    assert smu.get_co_offset(0) == -20
    (sysfs / "smu_args").unlink()
    assert smu.get_co_offset(0) is None


def test_a_failed_write_names_the_missing_driver(sysfs):
    smu = _driver(sysfs)
    (sysfs / "smu_args").unlink()
    assert not smu.set_co_offset(0, -5)
    assert "driver is not loaded" in smu.last_error


def test_a_failed_backup_keeps_the_earlier_one(sysfs, monkeypatch):
    smu = _driver(sysfs)
    monkeypatch.setattr(smu, "get_all_co_offsets", lambda _n: {0: -10, 1: None})
    assert smu.backup_co_offsets(2) == {0: -10}
    monkeypatch.setattr(smu, "get_all_co_offsets", lambda _n: {0: None, 1: None})
    assert smu.backup_co_offsets(2) == {}
    assert smu._backup == {0: -10}


def test_no_password_prompt_for_a_user_outside_the_group(monkeypatch):
    monkeypatch.setattr(access, "use_helper", lambda root=None: Path("/x"))
    monkeypatch.setattr(access, "in_group", REAL_IN_GROUP, raising=False)
    monkeypatch.setattr(drv.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(drv.os, "access", lambda *_a: False)
    smu = drv.RyzenSMU(get_commands(CPUGeneration.ZEN5_GRANITE_RIDGE))
    monkeypatch.setattr(access.grp, "getgrnam", lambda _n: types.SimpleNamespace(gr_gid=987654321, gr_mem=[]))
    assert not smu._via_helper()
    monkeypatch.setattr(access.grp, "getgrnam", MagicMock(side_effect=KeyError))
    assert not smu._via_helper()
    gid = drv.os.getegid()
    monkeypatch.setattr(access.grp, "getgrnam", lambda _n: types.SimpleNamespace(gr_gid=gid, gr_mem=[]))
    assert smu._via_helper()


def test_the_tuner_log_names_the_cause():
    from corecycler.tuner.engine import TunerEngine

    engine = types.SimpleNamespace(_smu=types.SimpleNamespace(last_error="the ryzen_smu driver is not loaded"))
    assert TunerEngine._co_error(engine) == "the ryzen_smu driver is not loaded"
    engine._smu = None
    assert "did not apply" in TunerEngine._co_error(engine)


# --- a stress test that never started ---------------------------------------------


def _entry(passed, kind=None, message=None):
    return {"passed": passed, "error_type": kind, "error_message": message}


def test_a_test_that_never_started_is_no_verdict():
    from corecycler.engine.scheduler import split_results

    results = {
        "0": [_entry(False, "startup", "no such file")],
        "1": [_entry(True), _entry(False, "startup")],
        "2": [_entry(False, "computation")],
        "3": [],
    }
    assert split_results(results) == (["1"], ["2"], "no such file")


def test_the_history_counts_no_failed_core_for_it():
    from corecycler.history.logger import TestRunLogger

    logger = types.SimpleNamespace(_db=MagicMock(), _run_id=1, _start_time=0.0)
    TestRunLogger.on_test_completed(logger, json.dumps({"0": [_entry(False, "startup", "x")], "1": [_entry(True)]}))
    kwargs = logger._db.finish_run.call_args.kwargs
    assert (kwargs["total_cores"], kwargs["cores_passed"], kwargs["cores_failed"]) == (1, 1, 0)


class _Supervisor:
    script: list

    def __init__(self, **_kw):
        pass

    def run(self, lanes, _config, _duration):
        core = lanes[0].core_id
        return {core: StressResult(core_id=core, duration_seconds=0, **self.script.pop(0))}


@pytest.mark.parametrize(
    ("script", "tested", "states"),
    [
        ([{"passed": False, "error_type": "startup", "error_message": "gone"}], [0], ["skipped", "pending"]),
        (
            [{"passed": True}, {"passed": False, "error_type": "startup", "error_message": "gone"}],
            [0, 1],
            ["passed", "skipped"],
        ),
    ],
)
def test_the_run_ends_when_nothing_can_start(tmp_path, monkeypatch, script, tested, states):
    from corecycler.engine import scheduler as sm
    from corecycler.engine.backends.base import StressConfig
    from corecycler.engine.topology import CPUTopology, PhysicalCore

    topo = CPUTopology()
    for core in range(2):
        topo.cores[core] = PhysicalCore(core_id=core, ccd=0, ccx=None, logical_cpus=(core,))
    monkeypatch.setattr(sm, "Supervisor", _Supervisor)
    monkeypatch.setattr(_Supervisor, "script", script, raising=False)
    sched = sm.CoreScheduler(
        topology=topo,
        backend=MagicMock(),
        stress_config=StressConfig(),
        scheduler_config=sm.SchedulerConfig(seconds_per_core=1, poll_interval=0.01),
        work_dir=tmp_path,
    )
    results = sched.run()
    assert [c for c, r in results.items() if r] == tested
    assert [sched.core_status[c].state for c in (0, 1)] == states


# --- LACT -----------------------------------------------------------------------


def test_lact_stopping_mid_answer_is_not_a_strange_answer(monkeypatch):
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.recv.return_value = b""
    monkeypatch.setattr(lact.socket, "socket", lambda *_a: sock)
    with pytest.raises(lact.LactUnavailable, match="stopped before it answered"):
        lact.LactClient("/x").devices()


# --- pages ------------------------------------------------------------------------

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QApplication

from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.gui import lact_tab, memory_tab, smu_tab


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def boxes(monkeypatch):
    box = MagicMock()
    box.StandardButton = smu_tab.QMessageBox.StandardButton
    box.warning.return_value = box.StandardButton.Yes
    monkeypatch.setattr(smu_tab, "QMessageBox", box)
    return box


@pytest.fixture
def co_page(qapp, boxes, sysfs, monkeypatch):
    topo = CPUTopology(model_name="Test", family=26, model=0x44, physical_cores=2, ccds=1)
    for core in range(2):
        topo.cores[core] = PhysicalCore(core_id=core, ccd=0, ccx=None, logical_cpus=(core,))
    monkeypatch.setattr(drv.RyzenSMU, "is_available", staticmethod(lambda _p=None: False))
    page = smu_tab.SMUTab(topo)
    monkeypatch.undo()
    monkeypatch.setattr(smu_tab, "QMessageBox", boxes)
    monkeypatch.setattr(smu_tab.access_dialog, "ensure_access", lambda *_a: True)
    smu = _driver(sysfs)
    monkeypatch.setattr(smu_tab, "core_map_blocked", lambda _smu: None)
    page._smu = smu
    page._status_label.setText("ryzen_smu: Connected")
    page.values = {0: -10, 1: -20}
    monkeypatch.setattr(smu, "get_co_offset", lambda c: page.values.get(c))
    page._sync_write_buttons() if hasattr(page, "_sync_write_buttons") else None
    page._read_all_co()
    yield page
    page.hide()


def _current(page):
    return [page._table.item(row, 2).text() for row in range(2)]


def test_the_curve_optimizer_page_follows_the_driver(co_page, sysfs):
    assert _current(co_page) == ["-10", "-20"]
    (sysfs / "smu_args").rename(sysfs / "away")
    co_page._read_all_co()
    assert "not loaded" in co_page._status_label.text()
    assert _current(co_page) == ["--", "--"]
    for button in (co_page._apply_all_btn, co_page._reset_btn, co_page._backup_btn, co_page._table.cellWidget(0, 4)):
        assert not button.isEnabled()
    (sysfs / "away").rename(sysfs / "smu_args")
    co_page._check_driver()
    assert co_page._status_label.text() == "ryzen_smu: Connected"
    assert _current(co_page) == ["-10", "-20"]
    assert co_page._apply_all_btn.isEnabled() and co_page._table.cellWidget(0, 4).isEnabled()


def test_a_failed_reset_says_which_cores(co_page, boxes, monkeypatch):
    monkeypatch.setattr(co_page._smu, "reset_all_co", lambda: False)
    monkeypatch.setattr(co_page._smu, "set_co_offset", lambda core, _v: core == 0)
    co_page._reset_all_co()
    assert "Failed to reset CO for cores: [1]" in boxes.warning.call_args.args[2]


def test_an_empty_backup_is_not_called_complete(co_page, boxes):
    co_page.values = {}
    co_page._backup_co()
    boxes.information.assert_not_called()
    assert boxes.warning.call_args.args[1] == "Backup Failed"
    assert not co_page._restore_btn.isEnabled()


def test_nothing_is_written_once_the_driver_is_gone(co_page, boxes, sysfs, monkeypatch):
    written = []
    monkeypatch.setattr(co_page._smu, "set_co_offset", lambda *a: written.append(a) or True)
    co_page._backup_co()
    (sysfs / "smu_args").unlink()
    for action in (co_page._reset_all_co, co_page._restore_co, co_page._apply_all_co, lambda: co_page._apply_single(0)):
        boxes.reset_mock()
        action()
        assert "not loaded" in boxes.warning.call_args.args[2]
    assert written == []


@pytest.mark.parametrize("action", ["_reset_all_co", "_backup_co", "_restore_co"])
def test_every_action_asks_for_hardware_access_first(co_page, boxes, monkeypatch, action):
    co_page._smu._backup = {0: -10}
    asked = []
    monkeypatch.setattr(smu_tab.access_dialog, "ensure_access", lambda *a: asked.append(a) and False)
    getattr(co_page, action)()
    assert asked
    boxes.information.assert_not_called()


def test_an_unreadable_chip_is_asked_once_not_per_core(co_page, monkeypatch):
    co_page.values = {}
    asked = []
    monkeypatch.setattr(co_page._smu, "get_co_offset", lambda c: asked.append(c))
    co_page._read_all_co()
    assert asked == [0, 1]
    assert _current(co_page) == ["ERR", "ERR"]


def test_memory_clocks_do_not_freeze_without_the_driver(qapp, monkeypatch):
    reader = MagicMock()
    reader.is_available.return_value = True
    monkeypatch.setattr(memory_tab, "PMTableReader", lambda: reader)
    page = memory_tab.MemoryTab()
    page._update_timer.stop()
    page._fclk_label.setText("FCLK: 2000 MHz")
    page._cal_label.setText("Verified")
    reader.is_available.return_value = False
    page._update_live_data()
    assert page._fclk_label.text() == "FCLK: --" and page._cal_label.text() == ""
    assert not page._mc_missing_label.isHidden()


def test_a_memory_test_that_cannot_run_is_not_a_fail(qapp, monkeypatch):
    box = MagicMock()
    monkeypatch.setattr(memory_tab, "QMessageBox", box)
    monkeypatch.setattr(memory_tab.subprocess, "Popen", MagicMock(side_effect=PermissionError(13, "Permission denied")))
    page = memory_tab.MemoryTab()
    page._stress_worker = memory_tab._StressWorker("stress-ng --vm", 1)
    page._stress_worker.done.connect(page._on_stress_done)
    page._stress_worker.run()
    assert page._stress_status.text() == "Result: could not run"
    assert "Permission denied" in box.information.call_args.args[2]


@pytest.fixture
def lact_page(qapp):
    page = lact_tab.LactTab(MagicMock())
    yield page
    page.shutdown()


def test_the_lact_countdown_ends_with_the_service(lact_page):
    lact_page._countdown.start()
    lact_page._show_unavailable(lact.LactUnavailable(lact.NOT_RUNNING))
    assert not lact_page._countdown.isActive()
    assert "not confirmed" in lact_page.message.text() and "not confirmed" in lact_page.status.text()


@pytest.mark.parametrize("what", ["keep", "revert"])
def test_an_unanswered_confirmation_claims_nothing(lact_page, what):
    lact_page._on_finished(what, None, lact.LactUnavailable("no answer"))
    assert "went back" not in lact_page.status.text()
    assert "check the settings" in lact_page.status.text()
