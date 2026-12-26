"""iGPU tuning from the command line, the background service, panic and restore-good."""

from __future__ import annotations

import os
import signal
import sys as _sys

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("lock tests require real PySide6", allow_module_level=True)

from corecycler import cli, panic
from corecycler import service as svc
from corecycler.config.settings import AppSettings, save_settings
from corecycler.history.db import HistoryDB
from corecycler.profiles import results
from corecycler.tuner import igpu_tuner as igt
from tests.test_igpu_tuning import Hw, Zen


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    import corecycler.config.paths as paths

    monkeypatch.setattr(paths, "user_home", lambda: tmp_path / "home")
    monkeypatch.setattr(cli, "_notify_outcome", lambda code: None)
    monkeypatch.setattr(igt, "_read_cap", lambda: None)  # never the real sysfs


# --- parsing -------------------------------------------------------------------------------------


def test_parse_flags():
    out = cli.parse_igpu_args(["--step", "3", "--floor", "-12", "--soak-min", "2.5", "--confirm-min", "30"])
    assert out["config"] == {"step": 3, "floor": -12, "soak_min": 2.5, "confirm_min": 30.0}
    assert out["resume"] is False
    out = cli.parse_igpu_args(["--start", "-4", "--temp-limit", "90", "--load", "glmark2"])
    assert out["config"] == {"start": -4, "temp_limit_c": 90.0, "load": "glmark2"}
    assert cli.parse_igpu_args(["--resume", "--resume-from", "-6"]) == {
        "config": {},
        "resume": True,
        "resume_from": -6,
    }


@pytest.mark.parametrize(
    "args",
    [
        ["--bogus"],
        ["--step"],
        ["--step", "two"],
        ["--floor", "-3.5"],
        ["--resume", "--step", "2"],
        ["--resume-from", "-4"],
    ],
)
def test_parse_errors(args):
    assert isinstance(cli.parse_igpu_args(args), str)


def test_cli_passes_settings_and_refuses_bad_ones(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(cli, "run_igpu", lambda **kw: seen.append(kw) or 0)
    assert cli.cli_main(["igpu-tune", "--step", "3", "--floor", "-9"]) == 0
    assert seen[0]["config"].step == 3 and seen[0]["config"].floor == -9 and not seen[0]["resume"]
    assert cli.cli_main(["igpu-tune", "--resume"]) == 0
    assert seen[1]["resume"] is True
    assert cli.cli_main(["igpu-tune", "--floor", "-16"]) == cli.EXIT_REFUSED
    assert "floor" in capsys.readouterr().err
    assert len(seen) == 2


# --- mutual exclusion -------------------------------------------------------------------------------


def test_never_runs_beside_another_tuner():
    lock = svc.acquire_tuner_lock()
    try:
        ran = []
        assert cli.cmd_igpu_tune([], runner=lambda **kw: ran.append(kw) or 0) == cli.EXIT_LOCKED
        assert ran == []
    finally:
        lock.unlock()


def test_holds_the_tuner_lock_while_it_runs():
    held = []

    def runner(**_kw):
        held.append(svc.acquire_tuner_lock() is None)  # a CPU tuner would be refused now
        return 0

    assert cli.cmd_igpu_tune([], runner=runner) == 0
    assert held == [True]
    lock = svc.acquire_tuner_lock()
    assert lock is not None
    lock.unlock()


# --- run_igpu ------------------------------------------------------------------------------------


def _run(hw, **kw):
    hw.path = igt.state_path()
    hw.zen.path = hw.path
    tuner_kw = {
        "clock": hw.clock,
        "sleep": lambda _s: None,
        "boot_id": lambda: hw.boot,
        "scan": lambda _s, after=None: None,
        "mark": lambda: 1.0,
        "read_cap": lambda: None,
        "card_max": lambda: 2900,
        "results_base": hw.results,
    }

    def load_factory(mixed):
        return hw.load_factory(mixed)

    real_init = igt.IgpuTuner.__init__

    def init(self, state, **k):
        real_init(self, state, **k)
        hw.tuner = self

    import unittest.mock as um

    with um.patch.object(igt.IgpuTuner, "__init__", init):
        return cli.run_igpu(
            zen=hw.zen,
            factories=(load_factory, hw.monitor_factory),
            preflight=lambda cfg, zen=None: [],
            tuner_kw=tuner_kw,
            **kw,
        )


def test_run_igpu_new_session_completes(tmp_path, capsys):
    hw = Hw(tmp_path, floor=-4)
    assert _run(hw, config=hw.config) == cli.EXIT_COMPLETED
    assert igt.load_state().status == igt.COMPLETED
    out = capsys.readouterr().out
    assert "Next: soak 0" in out and "Confirmed" not in out.split("\n")[0]


def test_run_igpu_refuses_without_a_session_or_with_problems(tmp_path, capsys):
    hw = Hw(tmp_path)
    assert _run(hw, resume=True) == cli.EXIT_REFUSED
    code = cli.run_igpu(config=hw.config, zen=hw.zen, preflight=lambda cfg, zen=None: ["no GPU load tool found"])
    assert code == cli.EXIT_REFUSED and hw.zen.values == []
    assert "no GPU load tool" in capsys.readouterr().err


def test_resume_with_resume_from(tmp_path, capsys):
    hw = Hw(tmp_path, script={-10: "kernel", (igt.CONFIRM, -8): "pause"})
    hw.path = igt.state_path()
    _run(hw, config=hw.config)
    hw.script, hw.pause_flag = {}, False
    hw.zen.values.clear()
    assert _run(hw, resume=True, resume_from=-6) == cli.EXIT_COMPLETED
    st = igt.load_state()
    assert "resume from -6" in capsys.readouterr().out
    assert hw.zen.values[0] == 0 and [v for v in hw.zen.values if v][0] == -8  # searched on from -6
    assert st.status == igt.COMPLETED
    assert cli.run_igpu(resume=True, resume_from=-20, zen=hw.zen) == cli.EXIT_REFUSED


def test_sigterm_stops_and_leaves_zero(tmp_path):
    hw = Hw(tmp_path)

    class KillLoad:
        def __init__(self):
            import threading

            self.done = threading.Event()

        def start(self):
            os.kill(os.getpid(), signal.SIGTERM)

        def stop(self, wait=True):
            pass

    hw.load_factory = lambda mixed: KillLoad()
    before = signal.getsignal(signal.SIGTERM)
    assert _run(hw, config=hw.config) == cli.EXIT_SIGNAL
    assert signal.getsignal(signal.SIGTERM) == before
    assert igt.load_state().status == igt.STOPPED and hw.zen.values[-1] == 0


# --- service ---------------------------------------------------------------------------------------


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


class IgpuRunner:
    def __init__(self):
        self.calls = []

    def __call__(self, **kw):
        self.calls.append(kw)
        return cli.EXIT_COMPLETED


def _service(db, **kw):
    runner, cpu = IgpuRunner(), []
    code = cli.cmd_service(
        db=db,
        run=lambda *a, **k: cpu.append(a) or 0,
        igpu_run=runner,
        zen=Zen(),
        read_limits=lambda: (None, {}),
        sleep=lambda _s: None,
        uptime=lambda: 1e6,
        lock_wait_ms=0,
        **kw,
    )
    return code, runner, cpu


def _igpu_session(status=igt.RUNNING, **fields):
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.status = status
    for k, v in fields.items():
        setattr(st, k, v)
    igt.save_state(st)
    return st


def test_service_starts_and_resumes_on_request(db):
    save_settings(AppSettings(auto_resume_service=True))
    svc.write_request(svc.IGPU_START, config=igt.IgpuTuneConfig(step=3).to_json())
    code, runner, cpu = _service(db)
    assert code == 0 and runner.calls[0]["config"].step == 3 and cpu == []
    _igpu_session(igt.PAUSED, resumes=4)
    svc.write_request(svc.IGPU_RESUME)
    _, runner, _ = _service(db)
    assert runner.calls[0]["resume"] is True and igt.load_state().resumes == 0


def test_service_continues_an_interrupted_igpu_session(db):
    save_settings(AppSettings(auto_resume_service=True, service_max_auto_resumes=3))
    _igpu_session(inflight={"value": -10, "kind": "soak", "started": 1.0, "boot_id": "old"})
    code, runner, cpu = _service(db)
    assert runner.calls and runner.calls[0]["resume"] is True and cpu == []
    assert igt.load_state().resumes == 1


def test_service_stops_after_the_auto_resume_limit(db):
    save_settings(AppSettings(auto_resume_service=True, service_max_auto_resumes=2))
    _igpu_session(resumes=2)
    code, runner, _ = _service(db)
    assert code == cli.EXIT_PAUSED and runner.calls == []
    st = igt.load_state()
    assert st.status == igt.PAUSED and "automatic resumes" in st.note


def test_never_applied_at_boot_when_continuing_is_off(db):
    save_settings(AppSettings(auto_resume_service=False))
    _igpu_session(inflight={"value": -10, "kind": "soak", "started": 1.0, "boot_id": "old"})
    code, runner, cpu = _service(db)
    assert code == 0 and runner.calls == [] and cpu == []
    assert igt.load_state().inflight is not None  # left for a resume to attribute


def test_paused_igpu_session_is_not_continued_automatically(db):
    save_settings(AppSettings(auto_resume_service=True))
    _igpu_session(igt.PAUSED)
    _, runner, _ = _service(db)
    assert runner.calls == []


def test_newer_cpu_session_wins(db, monkeypatch):
    from corecycler.tuner import persistence as tp
    from corecycler.tuner.config import TunerConfig

    save_settings(AppSettings(auto_resume_service=True))
    st = _igpu_session()
    st.updated = 1000.0
    igt.save_state(st)
    monkeypatch.setattr(igt, "save_state", lambda s, p=None: None)  # keep the old timestamp
    sid = tp.create_session(db, TunerConfig(cores_to_test=[0]), "", "")
    tp.update_session_status(db, sid, "running")
    monkeypatch.setattr("corecycler.tuner.engine._rebooted_since", lambda _ts: False)
    _, runner, cpu = _service(db)
    assert runner.calls == [] and cpu


# --- panic and restore-good -----------------------------------------------------------------------


def test_panic_counts_the_interrupted_slot_failed(tmp_path, monkeypatch):
    import time

    st = _igpu_session(igt.STOPPED, next_value=-6, interrupted={"value": -6, "kind": "soak", "at": time.time()})
    assert st.interrupted
    report = panic.panic(
        zen=Zen(),
        igpu=type("I", (), {"find": lambda self: None})(),
        capper=type("C", (), {"restore": lambda self: True, "state_file": ""})(),
        state=tmp_path / "pstate",
        proc_root=tmp_path / "proc",
        shadow_file=tmp_path / "shadow",
        read_limits=lambda: (None, {}),
    )
    assert any("Panic during the soak at -6" in line for line in report.lines())
    st = igt.load_state()
    assert st.next_value == -4 and st.phase == igt.CONFIRM and st.status == igt.STOPPED


def test_restore_good_includes_the_proven_igpu_value(tmp_path):
    results.add_gpu_result("tuned", 2900, offsets={"igpu": -7})
    plan = panic.plan_restore(None, tmp_path / "pstate")
    assert plan.igpu_co == -7 and any("iGPU Curve Optimizer: -7" in line for line in plan.lines())
    zen = Zen()
    report = panic.restore_good(
        plan, zen=zen, igpu=type("I", (), {})(), state=tmp_path / "pstate", proc_root=tmp_path / "proc"
    )
    assert report.ok and zen.values == [-7]


def test_restore_good_leaves_the_igpu_alone_without_a_proven_value(tmp_path):
    plan = panic.plan_restore(None, tmp_path / "pstate")
    assert plan.igpu_co is None


def test_restore_good_cli_asks_before_the_igpu_value(monkeypatch, tmp_path):
    results.add_gpu_result("tuned", 2900, offsets={"igpu": -7})
    monkeypatch.setattr(panic, "latest_record", lambda state=None: None)
    applied = []
    monkeypatch.setattr(panic, "restore_good", lambda p, **kw: applied.append(p) or panic.Report())
    assert cli.cmd_restore_good([], hardware=(None, None), ask=lambda _q: "n") == 0
    assert applied == []
    assert cli.cmd_restore_good([], hardware=(None, None), ask=lambda _q: "y") == 0
    assert applied[0].igpu_co == -7


def test_the_entry_point_routes_igpu_tune(monkeypatch):
    from corecycler import main as entry

    seen = []
    monkeypatch.setattr(entry, "setup_logging", lambda: None)
    monkeypatch.setattr(cli, "cli_main", lambda argv: seen.append(argv) or 0)
    monkeypatch.setattr(entry.sys, "argv", ["corecycler", "igpu-tune", "--resume"])
    assert entry.main() == 0
    assert seen == [["igpu-tune", "--resume"]]


def test_service_refuses_unusable_igpu_settings(db):
    save_settings(AppSettings(auto_resume_service=True))
    svc.write_request(svc.IGPU_START, config='{"step": [1]')
    code, runner, _ = _service(db)
    assert code == cli.EXIT_REFUSED and runner.calls == []
