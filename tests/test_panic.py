"""Panic (everything to stock), restore last known good, and the sudoers
drop-in for a password-free panic shortcut. All hardware is faked and every
per-user path points into a temporary home."""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import corecycler.config.paths as paths_mod
import corecycler.service as service_mod
from corecycler import cli, panic
from corecycler import panic_shortcut as ps
from corecycler.engine.freq_cap import FreqCapper
from corecycler.history.db import HistoryDB
from corecycler.power.igpu_clock import IgpuClockState
from corecycler.systemd_files import MARKER
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.retest import build_snapshot
from corecycler.tuner.state import CoreState, TunerPhase
from tests.test_smu_trust_writes import STRIX_HALO, _smu, boot_id, shadow_path  # noqa: F401
from tests.test_tuner_slot_options import fake_sysfs, read_max

NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    """Never reach the real per-user state (lock, shadow, caps, records)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(paths_mod, "user_home", lambda: home)
    monkeypatch.setattr(service_mod, "user_home", lambda: home)
    return home


class FakeZen:
    def __init__(self, available=True, ok=True):
        self._available = available
        self.ok = ok
        self.calls: list[list[str]] = []

    def available(self):
        return self._available

    def run_write(self, args, **_):
        self.calls.append(list(args))
        return (True, "Done") if self.ok else (False, "denied")


class FakeIgpu:
    def __init__(self, level="manual", cap=1800, present=True, ok=True):
        self.level, self.cap, self.present, self.ok = level, cap, present, ok
        self.calls: list[tuple] = []

    def find(self):
        return "dev" if self.present else None

    def read(self):
        if not self.present:
            return None
        return IgpuClockState(self.level, 200, self.cap, 200, 2900, None)

    def reset(self):
        self.calls.append(("reset",))
        return self.ok, "iGPU clock reset to automatic"

    def set_max(self, mhz):
        self.calls.append(("set_max", mhz))
        return self.ok, f"iGPU max clock set to {mhz} MHz"


class FakeDriver:
    """Non-trust SMU stand-in: per-core reads and writes."""

    def __init__(self, values=None, refuse=()):
        self.values = dict(values or {0: -20, 1: -15})
        self.refuse = set(refuse)
        self.trust_writes = False
        self.cleared = False

    def get_all_co_offsets(self, _n):
        return dict(self.values)

    def set_co_offset(self, core, value):
        if core in self.refuse:
            return False
        self.values[core] = value
        return True

    def clear_shadow(self):
        self.cleared = True


@pytest.fixture
def db(tmp_path):
    d = HistoryDB(tmp_path / "h.db")
    yield d
    d.close()


@pytest.fixture
def state(tmp_path):
    p = tmp_path / "state"
    p.mkdir()
    return p


@pytest.fixture
def capper(tmp_path):
    base = fake_sysfs(tmp_path, [0, 1])
    cap = FreqCapper(base, tmp_path / "state" / "freq_caps.json")
    return cap, base


def limits():
    return 5100.0, {"stapm_w": 50.0, "slow_w": 50.0, "fast_w": 60.0}


def _refuse(*_a):
    raise AssertionError("must not be called")


def run_panic(state, capper, **kw):
    kw.setdefault("zen", FakeZen())
    kw.setdefault("igpu", FakeIgpu())
    kw.setdefault("read_limits", limits)
    kw.setdefault("proc_root", state / "proc")
    kw.setdefault("systemctl", _refuse)
    kw.setdefault("kill", _refuse)
    kw.setdefault("shadow_file", state / "co_shadow.json")
    return panic.panic(capper=capper, state=state, now=NOW, sleep=lambda _s: None, **kw)


def fake_lock(state, pid, args):
    (state / "tuner.lock").write_text(f"{pid}\napp\nhost\n")
    d = state / "proc" / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in args) + b"\0")
    return d


def session_with_states(db):
    sid = tp.create_session(db, TunerConfig(), "b", "c")
    tp.save_core_state(db, sid, CoreState(core_id=0, phase=TunerPhase.CONFIRMED, best_offset=-20, current_offset=-20))
    tp.save_core_state(
        db, sid, CoreState(core_id=1, phase=TunerPhase.COARSE_SEARCH, best_offset=-10, current_offset=-15, in_test=True)
    )
    return sid


class TestPanicSteps:
    def test_everything_to_stock_and_record_first(self, state, capper, db, boot_id, shadow_path):  # noqa: F811
        cap, base = capper
        cap.apply([0, 1], 50)
        smu, _ = _smu(STRIX_HALO, shadow_path)
        smu.set_co_offset(0, -20)
        sid = session_with_states(db)
        zen, igpu = FakeZen(), FakeIgpu()
        report = run_panic(state, cap, smu=smu, db=db, zen=zen, igpu=igpu, igpu_co=-5)
        assert report.ok, report.lines()
        rec = json.loads(report.record_path.read_text())
        assert rec["co"] == {"0": -20} and rec["co_source"] == "trust shadow"
        assert rec["igpu_co"] == -5 and rec["fmax_mhz"] == 5100.0
        assert rec["igpu_clock"]["cap_mhz"] == 1800
        assert rec["cpu_clock_caps"] == {"0": 5_000_000, "1": 5_000_000}
        cores = rec["session"]["cores"]
        assert rec["session"]["id"] == sid
        assert cores["0"]["confirmed"] == -20 and cores["1"]["proven"] == -10 and cores["1"]["confirmed"] is None
        assert zen.calls == [["co", "reset"]]  # Fmax and power limits are not touched
        assert read_max(base, 0) == read_max(base, 1) == 5_000_000
        assert igpu.calls == [("reset",)]
        assert smu.shadow_offsets() == {}
        assert json.loads(shadow_path.read_text())["offsets"] == {}
        assert any("PANIC" in e["message"] for e in tp.get_events(db, sid))

    @pytest.mark.parametrize(
        ("after", "said"),
        [
            (limits(), "left as they are"),
            (
                (5400.0, dict.fromkeys(("stapm_w", "slow_w", "fast_w"), 90.0)),
                "Fmax 5400 MHz, STAPM/Slow/Fast 90/90/90 W",
            ),
            ((None, {}), "could not be read"),
        ],
    )
    def test_the_report_says_when_stopping_changed_the_limits(self, state, capper, after, said):
        reads = iter([limits(), after])
        report = run_panic(state, capper[0], read_limits=lambda: next(reads))
        assert said in next(s.detail for s in report.steps if s.name == "Fmax and power limits")

    def test_records_are_never_overwritten(self, state, capper):
        cap, _ = capper
        a = run_panic(state, cap).record_path
        b = run_panic(state, cap).record_path
        assert a != b and a.exists() and b.exists()

    def test_each_step_runs_even_when_others_fail(self, state, capper):
        cap, base = capper
        cap.apply([0], 40)
        report = run_panic(state, cap, zen=FakeZen(ok=False), igpu=FakeIgpu(ok=False))
        assert not report.ok
        names = {s.name: s.ok for s in report.steps}
        assert names["Curve Optimizer"] is False and names["iGPU clock"] is False
        assert names["CPU clock caps"] is True and read_max(base, 0) == 5_000_000
        assert names["Record"] is True and names["CO re-apply"] is True

    def test_driver_fallback_when_zensmu_is_missing(self, state, capper):
        cap, _ = capper
        smu = FakeDriver()
        report = run_panic(state, cap, smu=smu, zen=FakeZen(available=False))
        step = next(s for s in report.steps if s.name == "Curve Optimizer")
        assert step.ok and smu.values == {0: 0, 1: 0} and "iGPU CO unchanged" in step.detail
        assert smu.cleared

    def test_driver_refusal_is_reported(self, state, capper):
        cap, _ = capper
        report = run_panic(state, cap, smu=FakeDriver(refuse={1}), zen=FakeZen(available=False))
        step = next(s for s in report.steps if s.name == "Curve Optimizer")
        assert not step.ok and "[1]" in step.detail

    def test_shadow_file_cleared_without_a_driver(self, state, capper, boot_id, shadow_path):  # noqa: F811
        cap, _ = capper
        shadow_path.parent.mkdir(parents=True, exist_ok=True)
        shadow_path.write_text(json.dumps({"boot_id": "boot-A", "offsets": {"2": -12}}))
        report = run_panic(state, cap, shadow_file=shadow_path)
        assert json.loads(report.record_path.read_text())["co"] == {"2": -12}
        assert json.loads(shadow_path.read_text())["offsets"] == {}

    def test_no_igpu_is_fine(self, state, capper):
        cap, _ = capper
        assert run_panic(state, cap, igpu=FakeIgpu(present=False)).ok


class TestStopTuning:
    def test_in_process_engine_is_aborted_first(self, state, capper):
        cap, _ = capper
        hit = []
        report = run_panic(state, cap, abort_engine=lambda: hit.append(1))
        assert hit == [1] and "this window" in report.steps[1].detail

    def test_background_service_is_stopped_with_systemctl(self, state, capper):
        cap, _ = capper
        fake_lock(state, 4242, ["/venv/python", "-m", "corecycler.main", "service"])
        calls = []
        report = run_panic(state, cap, systemctl=lambda *a: calls.append(a) or (True, ""))
        assert calls == [("stop", "corecycler-tuner.service")]
        assert report.steps[1].ok

    def test_another_tuner_process_gets_sigterm_and_is_waited_for(self, state, capper):
        cap, _ = capper
        proc = fake_lock(state, 5151, ["/venv/python", "-m", "corecycler.main", "tune"])
        sent = []

        def kill(pid, sig):
            sent.append((pid, sig))
            for f in proc.iterdir():
                f.unlink()
            proc.rmdir()

        report = run_panic(state, cap, kill=kill)
        assert sent == [(5151, signal.SIGTERM)] and report.steps[1].ok

    def test_a_process_that_will_not_exit_is_reported(self, state, capper):
        cap, _ = capper
        fake_lock(state, 5152, ["corecycler", "tune"])
        report = run_panic(state, cap, kill=lambda *a: None)
        assert not report.steps[1].ok and "did not exit" in report.steps[1].detail

    def test_stale_lock_is_ignored(self, state, capper):
        cap, _ = capper
        (state / "tuner.lock").write_text("999999\n")
        assert run_panic(state, cap).steps[1].detail == "no tuning was running"

    def test_foreign_pid_in_lock_is_not_killed(self, state, capper):
        cap, _ = capper
        fake_lock(state, 777, ["/usr/bin/vim"])
        assert run_panic(state, cap).steps[1].detail == "no tuning was running"


class TestShadowReload:
    def test_reapplier_in_another_process_sees_the_cleared_shadow(self, boot_id, shadow_path):  # noqa: F811
        from corecycler.smu.driver import clear_shadow_file

        smu, box = _smu(STRIX_HALO, shadow_path)
        smu.set_co_offset(3, -15)
        before = len(box.set_calls())
        st = shadow_path.stat()
        assert clear_shadow_file(shadow_path)
        os.utime(shadow_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        assert smu.reapply_shadow()
        assert len(box.set_calls()) == before  # nothing re-sent
        assert smu.shadow_offsets() == {}


class TestRestoreGood:
    def _snapshot(self, db, sid, offsets, fmax=5000.0):
        snap = build_snapshot(TunerConfig(), offsets, env={}, fmax_mhz=fmax, power={})
        tp.save_snapshot(db, sid, json.dumps(snap))

    def test_from_record_only_confirmed_values_then_snapshot(self, state, capper, db):
        cap, _ = capper
        sid = session_with_states(db)
        self._snapshot(db, sid, {0: -18, 1: -9, 2: -7})
        run_panic(state, cap, db=db)
        plan = panic.plan_restore(db, state)
        assert plan.offsets == {0: -20, 1: -9, 2: -7}  # core 1's in-test -15 and search -10 are not used
        assert "confirmed" in plan.sources[0] and "tested setup" in plan.sources[1]
        assert plan.igpu_clock_mhz == 1800 and plan.limits["fmax_mhz"] == 5100.0

    def test_without_record_uses_the_newest_session(self, state, db):
        session_with_states(db)
        plan = panic.plan_restore(db, state)
        assert plan.offsets == {0: -20} and plan.record_path is None

    def test_untested_typed_value_is_never_restored(self, state, db):
        sid = tp.create_session(db, TunerConfig(), "b", "c")
        tp.save_core_state(
            db,
            sid,
            CoreState(core_id=0, phase=TunerPhase.CONFIRMING, best_offset=-30, current_offset=-30, user_offset=-30),
        )
        assert panic.plan_restore(db, state).offsets == {}

    def test_apply_writes_offsets_igpu_and_only_changed_limits(self, state):
        smu, zen, igpu = FakeDriver(values={0: 0, 1: 0}), FakeZen(), FakeIgpu()
        plan = panic.RestorePlan(
            offsets={0: -20}, sources={0: "x"}, igpu_clock_mhz=1700, limits={"fmax_mhz": 5100.0, "stapm_w": 50.0}
        )
        reads = iter([(5000.0, {"stapm_w": 50.0}), (5100.0, {"stapm_w": 50.0})])
        report = panic.restore_good(
            plan, smu=smu, zen=zen, igpu=igpu, state=state, proc_root=state / "proc", read_limits=lambda: next(reads)
        )
        assert report.ok, report.lines()
        assert smu.values[0] == -20 and igpu.calls == [("set_max", 1700)]
        assert zen.calls == [["pbo", "set", "--fmax", "5100"]]  # power already matched

    def test_refused_while_tuning(self, state):
        fake_lock(state, 6000, ["corecycler", "tune"])
        report = panic.restore_good(
            panic.RestorePlan(offsets={0: -5}), zen=FakeZen(), igpu=FakeIgpu(), state=state, proc_root=state / "proc"
        )
        assert not report.ok


class TestSudoers:
    def _ok(self, argv, **_):
        assert argv[:2] == ["visudo", "-cf"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def root(self, tmp_path):
        (tmp_path / "root" / "etc" / "sudoers.d").mkdir(parents=True)
        return tmp_path / "root"

    def test_installs_only_the_panic_command(self, tmp_path):
        inst = ps.PanicSudoers(self.root(tmp_path), run=self._ok, changeable=lambda _p: None)
        ok, _ = inst.install("alice", "/home/alice/app/.venv/bin/python")
        text = inst.path.read_text()
        assert ok and MARKER in text
        rule = [line for line in text.splitlines() if not line.startswith("#")]
        assert rule == ["alice ALL=(root) NOPASSWD: /home/alice/app/.venv/bin/python -I -m corecycler.main panic"]
        assert oct(inst.path.stat().st_mode & 0o777) == "0o440"
        assert [p.name for p in inst.path.parent.iterdir()] == ["corecycler-panic"]

    def test_visudo_rejection_installs_nothing(self, tmp_path):
        inst = ps.PanicSudoers(
            self.root(tmp_path),
            run=lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="syntax error"),
            changeable=lambda _p: None,
        )
        ok, msg = inst.install("alice", "/usr/bin/python3")
        assert not ok and "syntax error" in msg
        assert not list(inst.path.parent.iterdir())

    def test_refuses_to_overwrite_or_remove_an_unmarked_file(self, tmp_path):
        inst = ps.PanicSudoers(self.root(tmp_path), run=self._ok, changeable=lambda _p: None)
        inst.path.write_text("alice ALL=(ALL) ALL\n")
        assert not inst.install("alice", "/usr/bin/python3")[0]
        assert inst.path.read_text() == "alice ALL=(ALL) ALL\n"
        assert not inst.remove()[0] and inst.path.exists()

    def test_updates_and_removes_its_own_file(self, tmp_path):
        inst = ps.PanicSudoers(self.root(tmp_path), run=self._ok, changeable=lambda _p: None)
        assert inst.install("alice", "/usr/bin/python3")[0]
        assert inst.install("alice", "/opt/py/bin/python")[0]
        assert "/opt/py/bin/python -I" in inst.path.read_text()
        assert inst.remove()[0] and not inst.path.exists()

    @pytest.mark.parametrize(("user", "python"), [("root", "/usr/bin/python3"), ("a b", "/x"), ("al", "/p ath")])
    def test_bad_input_refused(self, tmp_path, user, python):
        inst = ps.PanicSudoers(self.root(tmp_path), run=self._ok, changeable=lambda _p: None)
        assert not inst.install(user, python)[0] and not inst.path.exists()

    def test_missing_sudoers_dir_refused(self, tmp_path):
        assert not ps.PanicSudoers(tmp_path / "empty", run=self._ok).install("alice", "/usr/bin/python3")[0]

    def test_refused_when_the_user_can_change_what_root_would_run(self, tmp_path):
        inst = ps.PanicSudoers(self.root(tmp_path), run=self._ok)
        python = tmp_path / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("")
        ok, msg = inst.install("alice", str(python))
        assert not ok and "without administrator rights" in msg and "corecycler panic" in msg
        assert not inst.path.exists()

    def test_every_step_to_a_file_is_checked(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            self._check_every_step(Path(tmp))

    def _check_every_step(self, tmp_path):
        mine = (0, os.getuid())
        tmp_path.chmod(0o755)
        real, folder = tmp_path / "real", tmp_path / "bin"
        real.write_text("")
        real.chmod(0o755)
        folder.mkdir(mode=0o755)
        (folder / "python").symlink_to("../real")
        (folder / "loop").symlink_to("loop")
        check = ps._changeable_part
        assert check(folder / "python", mine) is None and check(folder / "missing" / "x", mine) is None
        assert check(folder / "python", (0,)) is not None  # not root's
        real.chmod(0o775)
        assert check(folder / "python", mine) == str(real)
        folder.chmod(0o777)
        assert check(folder / "python", mine) == str(folder)
        folder.chmod(0o1777)  # sticky: nobody else can replace what is there, but can add
        real.chmod(0o755)
        assert check(folder / "python", mine) is None and check(folder, mine) == str(folder)
        assert check(folder / "loop", mine) is not None
        assert check(folder / "missing" / "x", mine) == str(folder)  # anyone could add it
        folder.chmod(0o000)
        assert check(folder / "python", mine) is not None
        folder.chmod(0o755)

    def test_interpreter_imports_and_app_are_all_checked(self, tmp_path, monkeypatch):
        import corecycler

        app = tmp_path / "corecycler"
        (app / "gui").mkdir(parents=True)
        for f in (app / "__init__.py", app / "gui" / "x.py"):
            f.write_text("")
        monkeypatch.setattr(corecycler, "__file__", str(app / "__init__.py"))
        monkeypatch.setattr(ps, "_import_folders", lambda _python: ["/usr/lib"])
        asked = []
        monkeypatch.setattr(ps, "_changeable_part", lambda p, _o: asked.append(str(p)))
        assert ps.changeable_path("/usr/bin/env") is None
        assert {"/usr/bin/env", "/usr/bin/pyvenv.cfg", "/usr/pyvenv.cfg", "/usr/lib", str(app)} <= set(asked)
        assert str(app / "gui" / "x.py") in asked
        (app / "linked").symlink_to(tmp_path)
        assert ps.changeable_path("/usr/bin/env") is None and str(app / "linked") in asked
        monkeypatch.setattr(ps, "_changeable_part", lambda p, _o: str(p) if str(p).endswith("x.py") else None)
        assert ps.changeable_path("/usr/bin/env") == str(app / "gui" / "x.py")
        monkeypatch.setattr(ps, "_changeable_part", lambda p, _o: str(p))
        assert ps.changeable_path("/usr/bin/env") == "/usr/bin/env"
        assert ps.changeable_path("/no/such/python") == "/no/such/python"

    def test_only_the_folders_the_rule_itself_imports_from_count(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "path", ["", str(tmp_path), "/usr/lib"])
        found = ps._import_folders(sys.executable)  # it runs with -I: no current folder, no PYTHONPATH
        assert found and "" not in found and str(tmp_path) not in found
        assert ps._import_folders("/usr/bin/false") == ["", str(tmp_path), "/usr/lib"]  # cannot tell: check all

    def test_a_rule_that_is_no_longer_safe_is_reported(self, monkeypatch, capsys):
        from types import SimpleNamespace

        from corecycler import cli, panic

        rule = SimpleNamespace(installed=lambda: True)
        monkeypatch.setattr(ps, "changeable_path", lambda _p: "/home/alice/app")
        assert "sudo rm /etc/sudoers.d/corecycler-panic" in ps.unsafe_rule(rule)
        report = SimpleNamespace(lines=lambda: [], ok=True)
        monkeypatch.setattr(panic, "panic", lambda **_kw: report)
        assert cli.cmd_panic([], hardware=(None, None), installer=rule) == 0
        assert "/home/alice/app" in capsys.readouterr().err
        rule.installed = lambda: False
        assert ps.unsafe_rule(rule) is None
        rule.installed = lambda: True
        monkeypatch.setattr(ps, "changeable_path", lambda _p: None)
        assert ps.unsafe_rule(rule) is None

    def test_help_names_the_sudo_command(self):
        assert "sudo -n /usr/bin/python3 -I -m corecycler.main panic" in ps.shortcut_help("/usr/bin/python3")


class TestCli:
    def test_routing(self, monkeypatch):
        seen = []
        monkeypatch.setattr(cli, "cmd_panic", lambda args: seen.append(("panic", args)) or 0)
        monkeypatch.setattr(cli, "cmd_restore_good", lambda args: seen.append(("restore", args)) or 0)
        cli.cli_main(["panic"])
        cli.cli_main(["restore-good", "--yes"])
        assert seen == [("panic", []), ("restore", ["--yes"])]

    def test_panic_prints_report(self, monkeypatch, capsys):
        monkeypatch.setattr(panic, "panic", lambda **kw: panic.Report([panic.Step("Stop tuning", True, "none")]))
        assert cli.cmd_panic([], hardware=(None, None)) == 0
        assert "[ok] Stop tuning" in capsys.readouterr().out

    def test_install_sudoers_uses_the_installer(self, monkeypatch, capsys):
        class Inst:
            def install(self, user):
                return True, f"Installed for {user}"

        monkeypatch.setattr(ps, "invoking_user", lambda: "alice")
        assert cli.cmd_panic(["--install-sudoers"], installer=Inst()) == 0
        out = capsys.readouterr().out
        assert "Installed for alice" in out and "sudo -n" in out

    def test_restore_asks_first(self, monkeypatch):
        plan = panic.RestorePlan(offsets={0: -5}, sources={0: "x"})
        monkeypatch.setattr(panic, "plan_restore", lambda db: plan)
        applied = []
        monkeypatch.setattr(panic, "restore_good", lambda p, **kw: applied.append(p) or panic.Report())
        assert cli.cmd_restore_good([], hardware=(None, None), ask=lambda _q: "n") == 0
        assert applied == []
        assert cli.cmd_restore_good([], hardware=(None, None), ask=lambda _q: "y") == 0
        assert applied == [plan]
