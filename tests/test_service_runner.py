"""`corecycler service`: which session it continues, what it restores first,
when it stops resuming, and how it shares the one-tuner lock."""

from __future__ import annotations

import json
import sys as _sys
import time

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("service tests require real PySide6", allow_module_level=True)

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from corecycler import cli
from corecycler import service as svc
from corecycler.config.settings import AppSettings, save_settings
from corecycler.history.db import HistoryDB
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.session_limits import LimitsBefore


@pytest.fixture(autouse=True, scope="module")
def _qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    import corecycler.config.paths as paths

    monkeypatch.setattr(paths, "user_home", lambda: tmp_path)


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


def _settings(**kw) -> None:
    save_settings(AppSettings(**{"auto_resume_service": True, **kw}))


def _session(db, status="running", limits: dict | None = None, chosen: bool = True) -> int:
    """``chosen``: the session set these limits itself, instead of only recording the user's."""
    own = {"session_fmax_mhz": 5000, "session_power_w": [54, 65, 80]} if limits and chosen else {}
    sid = tp.create_session(db, TunerConfig(cores_to_test=[0], **own), "", "")
    tp.update_session_status(db, sid, status)
    if limits is not None:
        tp.set_session_limits(db, sid, json.dumps(limits))
    return sid


class Runner:
    """Stands in for cmd_run: records what the service asked for."""

    def __init__(self, code: int = cli.EXIT_COMPLETED) -> None:
        self.code = code
        self.calls: list[tuple] = []

    def __call__(self, config_path, resume_id, auto_resume, **kw):
        self.calls.append((resume_id, kw))
        return self.code


class FakeZen:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.writes: list[list[str]] = []

    def run_write(self, args, **_kw):
        self.writes.append(list(args))
        return (True, "Done") if self.ok else (False, "refused by zensmu")


def _service(db, *, rebooted: bool = False, uptime: float = 1e6, zen=None, read=None, monkeypatch=None, **kw):
    runner = kw.pop("run", None) or Runner()
    slept: list[float] = []
    if monkeypatch is not None:
        monkeypatch.setattr("corecycler.tuner.engine._rebooted_since", lambda _ts: rebooted)
    code = cli.cmd_service(
        db=db,
        run=runner,
        zen=zen or FakeZen(),
        read_limits=read or (lambda: (None, {})),
        sleep=slept.append,
        uptime=lambda: uptime,
        lock_wait_ms=0,
        **kw,
    )
    return code, runner, slept


class TestWhatToRun:
    def test_turned_off_does_nothing(self, db, monkeypatch):
        _settings(auto_resume_service=False)
        _session(db)
        code, runner, _ = _service(db, monkeypatch=monkeypatch)
        assert code == cli.EXIT_COMPLETED
        assert runner.calls == []

    def test_turned_off_still_drops_a_pending_request(self, db, monkeypatch):
        _settings(auto_resume_service=False)
        svc.write_request("start", config=TunerConfig().to_json())
        _service(db, monkeypatch=monkeypatch)
        assert svc.take_request() is None

    def test_no_session_exits_quietly(self, db, monkeypatch):
        _settings()
        code, runner, _ = _service(db, monkeypatch=monkeypatch)
        assert code == cli.EXIT_COMPLETED
        assert runner.calls == []

    def test_paused_and_quarantined_sessions_are_not_auto_resumed(self, db, monkeypatch):
        _settings()
        _session(db, "paused")
        _session(db, "quarantined")
        code, runner, _ = _service(db, monkeypatch=monkeypatch)
        assert code == cli.EXIT_COMPLETED
        assert runner.calls == []

    def test_mid_run_session_is_resumed_without_the_app_lock(self, db, monkeypatch):
        _settings()
        sid = _session(db, "validating")
        code, runner, _ = _service(db, monkeypatch=monkeypatch, trust_co_writes=True, co_reapply_minutes=5)
        assert code == cli.EXIT_COMPLETED
        resume_id, kw = runner.calls[0]
        assert resume_id == sid
        assert kw["app_lock"] is False
        assert kw["tuner_lock"] is not None
        assert kw["pause_requested"] is svc.take_pause_request
        assert kw["trust_co_writes"] is True
        assert kw["co_reapply_minutes"] == 5
        assert tp.get_session(db, sid).service_resumes == 1

    def test_start_request_starts_a_new_session(self, db, monkeypatch):
        _settings()
        _session(db)  # an older mid-run session must not win over the request
        cfg = TunerConfig(cores_to_test=[1], coarse_step=3)
        svc.write_request("start", config=cfg.to_json(), retest_spec={"items": ["fmax"]})
        code, runner, _ = _service(db, monkeypatch=monkeypatch)
        resume_id, kw = runner.calls[0]
        assert resume_id is None
        assert kw["config"].coarse_step == 3
        assert kw["retest_spec"] == {"items": ["fmax"]}

    def test_resume_request_resumes_that_session_and_resets_the_count(self, db, monkeypatch):
        _settings()
        sid = _session(db, "paused")
        tp.set_service_state(db, sid, resumes=6, note="Stopped continuing")
        svc.write_request("resume", session_id=sid)
        _, runner, slept = _service(db, monkeypatch=monkeypatch, uptime=5)
        assert runner.calls[0][0] == sid
        assert slept == []  # the app asked: no settle wait
        session = tp.get_session(db, sid)
        assert session.service_resumes == 0
        assert session.service_note == ""

    def test_resume_request_for_a_missing_session_is_refused(self, db, monkeypatch):
        _settings()
        svc.write_request("resume", session_id=999)
        code, runner, _ = _service(db, monkeypatch=monkeypatch)
        assert code == cli.EXIT_REFUSED
        assert runner.calls == []


class TestSettleDelay:
    def test_waits_for_the_rest_of_the_settle_time(self, db, monkeypatch):
        _settings(service_settle_seconds=120)
        _session(db)
        _, runner, slept = _service(db, monkeypatch=monkeypatch, uptime=30)
        assert sum(slept) == pytest.approx(90)
        assert runner.calls

    def test_no_wait_long_after_boot(self, db, monkeypatch):
        _settings()
        _session(db)
        _, _, slept = _service(db, monkeypatch=monkeypatch, uptime=3600)
        assert slept == []

    def test_pause_during_the_wait_pauses_the_session(self, db, monkeypatch):
        _settings()
        sid = _session(db)
        svc.request_pause()
        # the pause is aimed at THIS run: write it after the start-up clear
        original = svc.take_pause_request
        calls = {"n": 0}

        def take():
            calls["n"] += 1
            return True if calls["n"] > 1 else original()

        monkeypatch.setattr(svc, "take_pause_request", take)
        code, runner, _ = _service(db, monkeypatch=monkeypatch, uptime=10)
        assert code == cli.EXIT_PAUSED
        assert runner.calls == []
        assert tp.get_session(db, sid).status == "paused"


class TestCrashLoopGuard:
    def test_stops_after_the_automatic_resume_limit(self, db, monkeypatch):
        _settings(service_max_auto_resumes=2)
        sid = _session(db, "running")
        before = db.latest_session_activity(sid)
        for _ in range(2):
            code, runner, _ = _service(db, monkeypatch=monkeypatch)
            assert runner.calls
        code, runner, _ = _service(db, monkeypatch=monkeypatch)
        assert code == cli.EXIT_PAUSED
        assert runner.calls == []
        session = tp.get_session(db, sid)
        assert "after 2 automatic resumes" in session.service_note
        # The crash evidence stays intact: status and last write are untouched,
        # so a later Resume still sees the reboot and backs the core off.
        assert session.status == "running"
        assert db.latest_session_activity(sid) == before
        assert any("automatic resumes" in e["message"] for e in tp.get_events(db, sid))

    def test_held_session_logs_its_reason_once(self, db, monkeypatch):
        _settings(service_max_auto_resumes=1)
        sid = _session(db)
        for _ in range(4):
            _service(db, monkeypatch=monkeypatch)
        held = [e for e in tp.get_events(db, sid) if "Stopped continuing" in e["message"]]
        assert len(held) == 1

    def test_quarantine_outcome_is_passed_through(self, db, monkeypatch):
        _settings()
        _session(db)
        code, _, _ = _service(db, monkeypatch=monkeypatch, run=Runner(cli.EXIT_QUARANTINED))
        assert code == cli.EXIT_QUARANTINED


LIMITS = {"fmax_mhz": 5000.0, "stapm_w": 54.0, "slow_w": 65.0, "fast_w": 80.0}


class TestLimitsAfterReboot:
    def test_reboot_reapplies_recorded_limits_before_resuming(self, db, monkeypatch):
        _settings()
        sid = _session(db, limits=LIMITS)
        zen = FakeZen()
        low = (4500.0, {"stapm_w": 30.0, "slow_w": 30.0, "fast_w": 30.0})
        read = lambda: (5000.0, dict(LIMITS)) if zen.writes else low  # noqa: E731
        code, runner, _ = _service(db, monkeypatch=monkeypatch, rebooted=True, zen=zen, read=read)
        assert code == cli.EXIT_COMPLETED
        assert runner.calls[0][0] == sid
        assert ["pbo", "set", "--fmax", "5000"] in zen.writes
        assert ["apu", "set", "--stapm", "54", "--slow", "65", "--fast", "80"] in zen.writes
        assert any("Re-applied Fmax 5000 MHz" in e["message"] for e in tp.get_events(db, sid))
        # What the restart gave is what goes back later, not the session's own values.
        assert LimitsBefore("cpu").load()["before"] == {"fmax_mhz": 4500.0, **low[1]}

    @pytest.mark.parametrize("approved", [False, True])
    def test_limits_the_user_lowered_are_not_raised_without_asking(self, db, monkeypatch, approved):
        _settings()
        sid = _session(db, limits=LIMITS, chosen=False)
        zen = FakeZen()
        low = (5000.0, {"stapm_w": 30.0, "slow_w": 65.0, "fast_w": 80.0})
        read = lambda: (5000.0, dict(LIMITS)) if zen.writes else low  # noqa: E731
        if approved:
            svc.write_request("resume", session_id=sid, limits_approved=True)
        code, runner, _ = _service(db, monkeypatch=monkeypatch, rebooted=True, zen=zen, read=read)
        if approved:
            assert zen.writes and runner.calls[0][1]["limits_approved"] is True
            return
        assert code == cli.EXIT_PAUSED and runner.calls == [] and zen.writes == []
        session = tp.get_session(db, sid)
        assert "STAPM 30 W instead of 54" in session.service_note
        assert session.status == "running"  # a later Resume still sees the crash

    def test_limits_that_cannot_be_read_are_not_written(self, db, monkeypatch):
        _settings()
        sid = _session(db, limits=LIMITS, chosen=False)
        zen = FakeZen()
        nothing = (None, dict.fromkeys(("stapm_w", "slow_w", "fast_w")))
        code, runner, _ = _service(db, monkeypatch=monkeypatch, rebooted=True, zen=zen, read=lambda: nothing)
        assert code == cli.EXIT_PAUSED and runner.calls == [] and zen.writes == []
        assert "cannot be read" in tp.get_session(db, sid).service_note

    def test_no_reboot_writes_nothing(self, db, monkeypatch):
        _settings()
        _session(db, limits=LIMITS)
        zen = FakeZen()
        _, runner, _ = _service(db, monkeypatch=monkeypatch, rebooted=False, zen=zen)
        assert zen.writes == []
        assert runner.calls

    def test_no_recorded_limits_writes_nothing(self, db, monkeypatch):
        _settings()
        _session(db)
        zen = FakeZen()
        _, runner, _ = _service(db, monkeypatch=monkeypatch, rebooted=True, zen=zen)
        assert zen.writes == []
        assert runner.calls

    def test_matching_limits_are_not_rewritten(self, db, monkeypatch):
        _settings()
        _session(db, limits=LIMITS)
        zen = FakeZen()
        same = (5000.0, {"stapm_w": 54.0, "slow_w": 65.0, "fast_w": 80.0})
        _, runner, _ = _service(db, monkeypatch=monkeypatch, rebooted=True, zen=zen, read=lambda: same)
        assert zen.writes == []
        assert runner.calls

    def test_apply_failure_holds_the_session_with_a_reason(self, db, monkeypatch):
        _settings()
        sid = _session(db, limits=LIMITS)
        code, runner, _ = _service(
            db, monkeypatch=monkeypatch, rebooted=True, zen=FakeZen(ok=False), read=lambda: (4500.0, {})
        )
        assert code == cli.EXIT_PAUSED
        assert runner.calls == []
        assert "could not be restored" in tp.get_session(db, sid).service_note

    def test_read_back_mismatch_is_a_failure(self, db, monkeypatch):
        _settings()
        _session(db, limits={"fmax_mhz": 5000.0})
        code, runner, _ = _service(db, monkeypatch=monkeypatch, rebooted=True, read=lambda: (4500.0, {}))
        assert code == cli.EXIT_PAUSED
        assert runner.calls == []

    def test_out_of_range_recorded_watts_are_refused(self):
        ok, lines = svc.reapply_limits({"stapm_w": 500.0}, zen=FakeZen(), read=lambda: (None, {}))
        assert not ok
        assert "outside" in lines[0]


class TestLockAndRequests:
    def test_service_refuses_while_another_tuner_holds_the_lock(self, db, monkeypatch):
        _settings()
        _session(db)
        held = svc.acquire_tuner_lock()
        assert held is not None
        try:
            code, runner, _ = _service(db, monkeypatch=monkeypatch)
        finally:
            held.unlock()
        assert code == cli.EXIT_LOCKED
        assert runner.calls == []

    def test_cli_run_refuses_while_the_service_holds_the_lock(self, db):
        held = svc.acquire_tuner_lock()
        try:
            code = cli.cmd_run(None, None, False, engine_factory=lambda *_: None, db=db)
        finally:
            held.unlock()
        assert code == cli.EXIT_LOCKED

    def test_stale_or_foreign_boot_requests_are_dropped(self):
        svc.write_request("start", config="{}")
        assert svc.take_request(now=time.time() + svc.REQUEST_MAX_AGE_S + 5) is None
        svc.write_request("start", config="{}")
        assert svc.take_request(boot_id="another-boot") is None
        svc.write_request("resume", session_id=3)
        assert svc.take_request()["session_id"] == 3
        assert svc.take_request() is None  # consumed

    def test_garbage_request_is_dropped(self):
        svc.state_dir().mkdir(parents=True, exist_ok=True)
        (svc.state_dir() / svc.REQUEST_NAME).write_text("{not json")
        assert svc.take_request() is None
        assert not (svc.state_dir() / svc.REQUEST_NAME).exists()

    def test_service_running_reads_the_lock_owner(self, tmp_path):
        proc = tmp_path / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242" / "cmdline").write_bytes(b"/venv/bin/python\0-m\0corecycler.main\0service\0")
        (proc / "77").mkdir()
        (proc / "77" / "cmdline").write_bytes(b"/venv/bin/python\0src/corecycler/main.py\0")
        svc.state_dir().mkdir(parents=True, exist_ok=True)
        lock = svc.state_dir() / svc.LOCK_NAME
        assert not svc.service_running(proc)
        lock.write_text("4242\npython3.14\nhost\n")
        assert svc.service_running(proc)
        lock.write_text("77\npython3.14\nhost\n")
        assert not svc.service_running(proc)  # the window holds it
        lock.write_text("999\npython3.14\nhost\n")
        assert not svc.service_running(proc)  # dead owner


class PausableEngine(QObject):
    log_message = Signal(str)
    session_completed = Signal(str)
    status_changed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.status = "idle"
        self.test_in_flight = False
        self.test_done_at: float | None = None

    def resume(self, _sid: int) -> None:
        self.status = "running"
        self.test_in_flight = True

    def pause(self) -> None:
        self.status = "paused"
        self.status_changed.emit("paused")
        QTimer.singleShot(700, self._test_finished)

    def _test_finished(self) -> None:
        self.test_in_flight = False
        self.test_done_at = time.monotonic()

    def abort(self) -> None:
        self.status = "idle"


class TestPauseAtTestBoundary:
    def test_pause_request_waits_for_the_test_in_flight(self, db):
        made: list[PausableEngine] = []

        def factory(_db, _cfg):
            made.append(PausableEngine())
            return made[0]

        svc.request_pause()
        code = cli.cmd_run(
            None,
            5,
            False,
            engine_factory=factory,
            db=db,
            app_lock=False,
            pause_requested=svc.take_pause_request,
        )
        assert code == cli.EXIT_PAUSED
        assert made[0].test_in_flight is False
        assert made[0].test_done_at is not None
        assert not (svc.state_dir() / svc.PAUSE_NAME).exists()
