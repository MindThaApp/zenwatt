"""iGPU tuning on the graphics that also draw the desktop: nothing it tests may stay set, or count wrongly."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

if not hasattr(sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QLabel

from corecycler import service as svc
from corecycler.engine import gpu_monitor as gm
from corecycler.gui.igpu_tab import CautionDialog, IgpuTab
from corecycler.power import igpu_boot
from corecycler.tuner import igpu_guard
from corecycler.tuner import igpu_tuner as igt
from tests.test_igpu_tab import _home, _paused_session, _qapp, _tab, _wait, warnings  # noqa: F401  (fixtures)
from tests.test_igpu_tuning import Hw, soaked
from tests.test_panic import capper, run_panic, state  # noqa: F401  (fixtures)

OWN, OTHER = "0000:10:00.0", "0000:05:00.0"
START = igpu_guard.start  # the shared set-up replaces it
NAMELESS = "[ 812.1] [drm:amdgpu_job_timedout [amdgpu]] *ERROR* ring gfx_0.0.0 timeout, signaled seq=1"


class Boot:
    """The installed startup cap with its timed re-check."""

    def __init__(self, paused=False, fail=False):
        self.paused, self.fail, self.calls = paused, fail, []

    def status(self):
        return igpu_boot.BootStatus(True, 2600, 5, None, self.paused)

    def set_target(self, value):
        self.calls.append(value)
        if self.fail:
            return False, "refused"
        self.paused = value == "pause"
        return True, "ok"


@pytest.fixture
def recheck(monkeypatch):
    boot = Boot()
    monkeypatch.setattr(igpu_boot, "IgpuBoot", lambda *_a, **_k: boot)
    return boot


# -- the timed clock re-check --------------------------------------------------


def test_the_re_check_is_paused_while_tuning_and_goes_on_after(tmp_path, recheck):
    hw = Hw(tmp_path, start=-2, floor=-2)
    during = []
    factory = hw.load_factory
    hw.load_factory = lambda mixed: during.append(recheck.paused) or factory(mixed)
    assert hw.run() == igt.COMPLETED
    assert during and all(during) and not recheck.paused


def test_a_pause_of_the_users_own_stays(tmp_path, recheck):
    recheck.paused = True
    Hw(tmp_path, start=-2, floor=-2).run()
    assert recheck.paused and recheck.calls == []


def test_no_test_while_the_re_check_cannot_be_paused(tmp_path, recheck):
    recheck.fail = True
    hw = Hw(tmp_path)
    assert hw.run() == igt.PAUSED
    assert hw.loads == [] and "re-check" in hw.tuner.state.note


def test_a_killed_run_leaves_the_re_check_to_the_clean_up(tmp_path, recheck):
    hw = Hw(tmp_path)
    st = hw.new()
    hw.tuner_for(st)._enter_session()  # killed here
    assert recheck.paused
    left = igt.load_state(hw.path)
    assert igt.put_clock_back(left, hw.boot, hw.set_cap, hw.reset_cap)
    assert not recheck.paused


def test_panic_stops_the_re_check_from_setting_the_clock_again(state, capper, recheck):  # noqa: F811
    report = run_panic(state, capper[0])
    assert recheck.paused and report.ok


def test_panic_says_when_the_re_check_goes_on(state, capper, recheck):  # noqa: F811
    recheck.fail = True
    report = run_panic(state, capper[0])
    assert not report.ok and "2600 MHz" in str(report.lines())


# -- errors that do not name their card ----------------------------------------


class Source:
    name = "stand-in"

    def __init__(self, *lines):
        self._lines = lines

    def lines(self):
        yield from self._lines
        time.sleep(0.2)

    def close(self):
        pass


@pytest.mark.parametrize(("shared", "kind"), [(False, gm.KERNEL), (True, gm.UNCLEAR)])
def test_a_line_without_a_card_is_unclear_only_with_two_cards(shared, kind):
    got = []
    mon = gm.GpuMonitor(got.append, source=Source(NAMELESS), card=OWN, shared=shared)
    mon.start()
    time.sleep(0.1)
    mon.stop()
    assert got[0].kind == kind


@pytest.mark.parametrize(
    ("lines", "kind"),
    [
        ([NAMELESS], gm.UNCLEAR),
        ([NAMELESS, f"[ 813.0] amdgpu {OWN}: amdgpu: GPU reset begin!"], gm.KERNEL),
        ([NAMELESS, f"[ 813.0] amdgpu {OTHER}: amdgpu: GPU reset begin!"], gm.UNCLEAR),
    ],
)
def test_the_scan_prefers_a_line_that_names_the_card(lines, kind):
    out = SimpleNamespace(returncode=0, stdout="\n".join(lines))
    hit = gm.scan_since(0, which=lambda _n: "/usr/bin/journalctl", run=lambda *_a, **_k: out, card=OWN, shared=True)
    assert hit.kind == kind


@pytest.mark.parametrize(
    ("late", "status", "verdicts"),
    [
        (None, igt.PAUSED, []),
        (gm.GpuWarning(gm.UNCLEAR, "ring timeout", NAMELESS), igt.PAUSED, []),
        (gm.GpuWarning(gm.KERNEL, "GPU reset", f"amdgpu {OWN}: GPU reset begin!"), igt.COMPLETED, [igt.FAIL]),
    ],
)
def test_an_unclear_error_pauses_unless_the_log_names_the_igpu(tmp_path, late, status, verdicts):
    hw = Hw(tmp_path, start=-2, floor=-2)
    st = hw.new()
    tuner = hw.tuner_for(st)
    begin = hw.load_factory

    def load(mixed):
        got = begin(mixed)
        start = got.start

        def fail():
            start()
            hw.monitor.on_warning(gm.GpuWarning(gm.UNCLEAR, "ring timeout", NAMELESS))
            hw.scan_hit = late

        got.start = fail
        return got

    tuner._load_factory = load
    assert tuner.run() == status
    assert [v for _, _, v in soaked(st)] == verdicts
    assert hw.zen.values[-1] == 0
    if status == igt.PAUSED:
        assert "which graphics card" in st.note


# -- writes by hand ------------------------------------------------------------


@pytest.mark.parametrize("what", ["apply_result", "restore_good"])
def test_no_value_is_set_while_another_tuner_runs(what, monkeypatch):
    monkeypatch.setattr("corecycler.gui.igpu_tab.access_dialog.ensure_access", lambda *_a: True)
    _paused_session()
    st = igt.load_state()
    st.status, st.result_value = igt.COMPLETED, -6
    igt.save_state(st)
    tab, zen, _ = _tab()
    monkeypatch.setattr(type(tab), "is_running", False)  # started elsewhere, not noticed yet
    lock = svc.acquire_tuner_lock()
    monkeypatch.setattr(svc, "START_LOCK_WAIT_MS", 0)
    before = list(zen.values)
    getattr(tab, what)()
    assert zen.values == before and "Stop it first" in warnings[-1]
    lock.unlock()
    getattr(tab, what)()
    assert zen.values[-1] == -6 and tab.last_igpu_co == -6


# -- ZenWatt killed during a test ----------------------------------------------

KILLED = """
import json, sys, time
from pathlib import Path
from PySide6.QtWidgets import QLabel

from corecycler import service as svc
from corecycler.tuner import igpu_guard, igpu_tuner as igt

class Zen:
    def run_write(self, args):
        with open(sys.argv[1], "a") as f:
            f.write(json.dumps(args) + "\\n")
        return True, ""

class Quiet:
    last_temp = 50.0
    def __init__(self, *a): pass
    def start(self): pass
    def stop(self): pass

def load(mixed):
    print("testing", flush=True)
    time.sleep(60)

lock = svc.acquire_tuner_lock()
st = igt.new_session(igt.IgpuTuneConfig(start=-4), read_cap=lambda: None)
fake = [sys.executable, "-c", sys.argv[2], sys.argv[1]]
igt.IgpuTuner(st, zen=Zen(), load_factory=load, monitor_factory=Quiet, mark=lambda: 1.0, read_cap=lambda: None,
              guard=lambda: igpu_guard.start(fake)).run()
"""
GUARD = """
import json, sys
from corecycler.tuner import igpu_guard

class Zen:
    def run_write(self, args, prompt=True):
        with open(sys.argv[1], "a") as f:
            f.write(json.dumps(["guard", *args]) + "\\n")
        return True, ""

print("ready", flush=True)
igpu_guard.watch(sys.stdin.buffer, Zen())
"""


def test_the_igpu_goes_back_to_zero_when_zenwatt_is_killed(tmp_path):
    log = tmp_path / "writes"
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    proc = subprocess.Popen(
        [sys.executable, "-c", KILLED, str(log), GUARD], env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    try:
        assert proc.stdout.readline() == b"testing\n"
    finally:
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait()
        proc.stdout.close()

    def writes():
        return [json.loads(line) for line in log.read_text().splitlines()]

    end = time.monotonic() + 15
    while writes()[-1][0] != "guard" and time.monotonic() < end:
        time.sleep(0.05)
    assert writes()[-1] == ["guard", *igt.co_args(0)]
    path = tmp_path / ".local/share/corecycler" / igt.STATE_NAME
    while not (left := igt.load_state(path)).inflight.get("reset") and time.monotonic() < end:
        time.sleep(0.05)
    assert left.inflight["value"] == -4 and left.inflight["reset"]  # Resume still counts it as failed


# -- the guard's own rules -----------------------------------------------------


def _left(tmp_path, value=-8):
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.inflight = {"value": value, "kind": igt.SOAK, "boot_id": igt.boot_id()}
    igt.save_state(st)


@pytest.mark.parametrize(
    ("said", "refusals", "writes"), [(b"done", 0, 0), (b"", 0, 1), (b"", 2, 3), (b"", 99, igpu_guard.TRIES)]
)
def test_the_guard_writes_only_when_the_run_said_nothing(tmp_path, said, refusals, writes):
    _left(tmp_path)
    zen = MagicMock()
    zen.run_write.side_effect = [(False, "busy")] * refusals + [(True, "")]
    did = igpu_guard.watch(io.BytesIO(said), zen, sleep=lambda _s: None)
    assert zen.run_write.call_count == writes
    assert did is (0 < writes and refusals < writes)
    assert bool(igt.load_state().inflight.get("reset")) is did


def test_the_real_guard_starts_and_ends_when_told():
    guard = START()
    guard.done()
    assert guard._proc.returncode == 0


def test_a_guard_that_cannot_work_is_said_at_once(tmp_path):
    hw = Hw(tmp_path, start=-2, floor=-2)
    tuner = hw.tuner_for(hw.new())
    tuner._start_guard = lambda: START([sys.executable, "-c", "raise ImportError"])
    assert tuner.run() == igt.COMPLETED
    assert any("did not start" in line for line in tuner.state.log)


def test_the_guard_finds_what_this_process_finds(monkeypatch, tmp_path):
    """A launcher can add its module folders inside the process only."""
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "only_here.py").write_text("")
    guard = START([sys.executable, "-c", "import only_here, sys; print('ready', flush=True); sys.stdin.read()"])
    guard.done()
    assert guard._proc.returncode == 0


def test_the_guard_ends_the_pause_also_when_killed_between_tests(recheck, monkeypatch):
    monkeypatch.setattr(igt, "_reset_cap", lambda: (True, "ok"))
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.clock_before = {"mhz": None, "boot_id": igt.boot_id(), "recheck": True}
    igt.save_state(st)
    recheck.paused, zen = True, MagicMock()
    assert igpu_guard.watch(io.BytesIO(), zen)
    assert not recheck.paused and igt.load_state().clock_before is None
    zen.run_write.assert_not_called()


def test_the_guard_names_no_value_it_does_not_know():
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.not_at_zero = igt.boot_id()
    igt.save_state(st)
    zen = MagicMock()
    zen.run_write.return_value = (True, "")
    assert igpu_guard.watch(io.BytesIO(), zen) and "None" not in igt.load_state().note


def test_the_guard_outlives_a_logout(monkeypatch):
    ignored = {}
    monkeypatch.setattr(igpu_guard.signal, "signal", ignored.__setitem__)
    monkeypatch.setattr(igpu_guard, "watch", lambda *_a, **_k: False)
    monkeypatch.setattr(sys, "argv", ["igpu_guard", "--now"])
    assert igpu_guard.main() == 0
    assert ignored == dict.fromkeys((signal.SIGINT, signal.SIGTERM, signal.SIGHUP), signal.SIG_IGN)


def test_every_run_has_a_guard(monkeypatch):
    from corecycler import cli

    guard = MagicMock()
    monkeypatch.setattr(igpu_guard, "start", lambda: guard)
    tab, zen, _ = _tab()
    tab.start()
    _wait(tab)
    guard.done.assert_called_once()
    kw = {k: v for k, v in tab._tuner_kw.items() if k != "guard"}
    cli.run_igpu(
        config=igt.IgpuTuneConfig(start=-2, floor=-2),
        zen=zen,
        factories=tab._factories(None),
        preflight=lambda *_a, **_k: [],
        tuner_kw=kw,
    )
    assert guard.done.call_count == 2


def test_panic_in_the_window_leaves_the_clock_to_panic(tmp_path, recheck):
    hw = Hw(tmp_path)
    hw.cap = 2000
    tuner = hw.tuner_for(hw.new())
    tuner._enter_session()
    hw.cap_writes.clear()
    tab = SimpleNamespace(_worker=MagicMock(tuner=tuner))
    IgpuTab.force_stop(tab, panic=True)
    tuner._leave_clock()
    assert hw.cap_writes == [] and recheck.paused and tuner.state.clock_before is None


def test_panic_forgets_the_clock_of_a_killed_run(state, capper):  # noqa: F811
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: 2000)
    st.clock_before = {"mhz": 2000, "boot_id": igt.boot_id()}
    igt.save_state(st)
    run_panic(state, capper[0])
    assert igt.load_state().clock_before is None


def test_a_lost_gpu_counts_also_when_the_log_line_comes_late(tmp_path):
    hw = Hw(tmp_path, {-2: "lost"}, start=-2, floor=-2)
    st = hw.new()
    tuner = hw.tuner_for(st)
    hw.scan_hit = gm.GpuWarning(gm.UNCLEAR, "ring timeout", NAMELESS)
    tuner._one_slot()
    assert [v for _, _, v in soaked(st)] == [igt.FAIL]


def test_the_guard_leaves_it_to_a_zenwatt_that_runs_again(tmp_path, monkeypatch):
    _left(tmp_path)
    monkeypatch.setattr(igpu_guard, "LOCK_WAIT_MS", 0)
    zen, lock = MagicMock(), svc.acquire_tuner_lock()
    assert not igpu_guard.watch(io.BytesIO(b""), zen)
    lock.unlock()
    zen.run_write.assert_not_called()


# -- which graphics draw the desktop -------------------------------------------


@pytest.fixture
def cards(tmp_path, monkeypatch):
    """The processor's own graphics (card0) and a separate card (card1), as in sysfs."""
    drm, pci = tmp_path / "drm", tmp_path / "pci"
    driver = tmp_path / "drivers" / "amdgpu"
    driver.mkdir(parents=True)
    drm.mkdir()
    for n, addr in enumerate((OWN, OTHER)):
        dev = pci / addr
        card = dev / "drm" / f"card{n}"
        (card / f"card{n}-DP-1").mkdir(parents=True)
        (dev / "driver").symlink_to(driver)
        (dev / "boot_vga").write_text("0\n")
        (dev / "vendor").write_text("0x1002\n")
        (dev / "device").write_text("0x164e\n")
        (card / "device").symlink_to(dev)
        (card / f"card{n}-DP-1" / "device").symlink_to(card)
        (card / f"card{n}-DP-1" / "status").write_text("disconnected\n")
        (drm / f"card{n}").symlink_to(card)
        (drm / f"card{n}-DP-1").symlink_to(card / f"card{n}-DP-1")
    (pci / OTHER / "board_info").write_text("type : oam\n")
    monkeypatch.setattr("corecycler.power.igpu_clock._DRM", drm)
    return pci


@pytest.mark.parametrize(
    ("file", "text", "drawn"),
    [
        (None, "", False),
        (f"{OTHER}/drm/card1/card1-DP-1/status", "connected\n", False),
        (f"{OTHER}/boot_vga", "1\n", False),
        (f"{OWN}/drm/card0/card0-DP-1/status", "connected\n", True),
        (f"{OWN}/boot_vga", "1\n", True),
    ],
)
def test_the_warning_is_shown_when_the_igpu_draws_the_desktop(cards, file, text, drawn):
    if file:
        (cards / file).write_text(text)
    assert igt.draws_desktop() is drawn
    assert igt._shared_driver(igt.own_card())
    dialog = CautionDialog()
    said = [w.text() for w in dialog.findChildren(QLabel)]
    assert any(igt.DESKTOP_WARNING in t for t in said) is drawn
    tab, _, _ = _tab()
    tab.show()
    assert tab.desktop_label.isHidden() is not drawn
    tab.close()


# -- the helper after a kill: what fails is said, and the user's own value stays ----


def test_a_helper_that_fails_leaves_word(tmp_path):
    _left(tmp_path)
    zen, said = MagicMock(), []
    zen.run_write.return_value = (False, "SMU busy")
    assert not igpu_guard.watch(io.BytesIO(), zen, sleep=lambda _s: None, failed=said.append)
    note = igt.load_state().note
    assert "could not be set back to 0" in note and "SMU busy" in note and "-8" in note
    assert len(said) == 1 and "Restart the PC" in said[0]
    assert igt.left_off_zero(igt.load_state(), igt.boot_id())  # the next start still tries again


def test_the_failed_helper_logs_and_notifies(tmp_path, monkeypatch):
    from corecycler import main, notify
    from corecycler.power import zensmu

    _left(tmp_path)
    zen, sent, logged = MagicMock(), [], []
    zen.run_write.return_value = (False, "SMU busy")
    monkeypatch.setattr(zensmu, "ZenSmu", lambda: zen)
    monkeypatch.setattr(main, "setup_logging", lambda: logged.append(1))
    monkeypatch.setattr(notify, "desktop_notify", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(igpu_guard, "RETRY_S", 0)
    monkeypatch.setattr(igpu_guard.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(sys, "argv", ["igpu_guard"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO()))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=io.BytesIO(), close=lambda: None))
    assert igpu_guard.main() == 1
    assert logged and len(sent) == 1 and "may still be set" in sent[0][1]


def test_a_clock_that_does_not_go_back_is_noted(monkeypatch):
    monkeypatch.setattr(igt, "_reset_cap", lambda: (False, "refused"))
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.clock_before = {"mhz": None, "boot_id": igt.boot_id()}
    igt.save_state(st)
    igpu_guard.watch(io.BytesIO(), MagicMock())
    assert "Could not put the iGPU max clock back" in igt.load_state().note


def test_a_state_file_that_vanishes_is_no_crash(tmp_path):
    _left(tmp_path)
    zen = MagicMock()
    zen.run_write.side_effect = lambda *_a, **_k: (igt.state_path().unlink(), (True, ""))[1]
    assert igpu_guard.watch(io.BytesIO(), zen)


def test_why_a_helper_does_not_start_is_said():
    with pytest.raises(OSError, match="no such thing"):
        START([sys.executable, "-c", "raise ImportError('no such thing')"])


@pytest.mark.parametrize("how", ["manual", "restore", "result"])
def test_the_users_value_is_noted_before_the_helper_can_write(tmp_path, monkeypatch, how):
    _paused_session()
    st = igt.load_state()
    st.not_at_zero = igt.boot_id()
    st.status, st.result_value = igt.COMPLETED, -5
    tab, zen, _ = _tab()  # opens with the leftover set to 0; it comes back below
    igt.save_state(st)
    free, real = [], igt.left_dealt_with

    def noted(value, *a):
        lock = svc.acquire_tuner_lock()
        free.append(lock is not None)
        if lock is not None:
            lock.unlock()
        real(value, *a)

    monkeypatch.setattr(igt, "left_dealt_with", noted)
    {"manual": lambda: tab.apply_manual(-5), "restore": tab.restore_good, "result": tab.apply_result}[how]()
    assert free == [False]


def test_a_profile_with_an_igpu_value_waits_for_the_helper(monkeypatch):
    from corecycler.profiles import workload as wl

    steps = (wl.Step("iGPU", tuple(igt.co_args(-5))),)
    monkeypatch.setattr(wl, "plan_apply", lambda *_a: SimpleNamespace(refused="", steps=steps))
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.not_at_zero = igt.boot_id()
    igt.save_state(st)
    held = []

    def write(*_a, **_k):
        lock = svc.acquire_tuner_lock()
        held.append(lock is None)
        if lock is not None:
            lock.unlock()
        return True, "ok"

    zen = MagicMock(dry_run=False)
    zen.run_write.side_effect = write
    got = wl.apply(wl.WorkloadProfile("P"), zen, MagicMock(), [], preview=False)
    assert got.ok and held == [True] and not igt.left_off_zero(igt.load_state(), igt.boot_id())
    lock = svc.acquire_tuner_lock()
    try:
        monkeypatch.setattr(wl, "default_is_tuning", lambda: False)
        assert wl.apply(wl.WorkloadProfile("P"), zen, MagicMock(), [], preview=False).refused
    finally:
        lock.unlock()


def test_restore_after_panic_waits_for_the_helper(monkeypatch):
    from corecycler import panic

    held = []

    def write(*_a, **_k):
        lock = svc.acquire_tuner_lock()
        held.append(lock is None)
        if lock is not None:
            lock.unlock()
        return True, "ok"

    zen = MagicMock()
    zen.run_write.side_effect = write
    assert panic.restore_good(panic.RestorePlan(igpu_co=-5), zen=zen, igpu=MagicMock()).ok
    assert held == [True]


def test_a_helper_that_ended_early_is_reaped_and_said(caplog):
    guard = START([sys.executable, "-c", "print('ready', flush=True)"])
    time.sleep(0.5)
    guard.done()
    assert guard._proc.returncode is not None and guard._proc.stdin.closed and "already ended" in caplog.text


def test_a_helper_that_hangs_is_stopped(monkeypatch):
    guard = START([sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)"])
    wait = guard._proc.wait
    monkeypatch.setattr(guard._proc, "wait", lambda timeout=None: wait(0.2 if timeout else 10))
    try:
        guard.done()
        assert guard._proc.poll() is not None
    finally:
        guard._proc.kill()


def test_a_hung_write_does_not_hold_the_lock_for_long(tmp_path):
    _left(tmp_path)
    zen, now = MagicMock(), [0.0]

    def hung(*_a, **_k):
        now[0] += 125
        return False, "no answer"

    zen.run_write.side_effect = hung
    igpu_guard.watch(io.BytesIO(), zen, sleep=lambda _s: None, clock=lambda: now[0])
    assert zen.run_write.call_count == 1 and zen.run_write.call_args.kwargs["prompt"] is False


def test_no_time_for_a_password_where_nobody_is_asked(monkeypatch):
    from corecycler.power import zensmu

    waited = []
    monkeypatch.setattr(zensmu, "helper_write_argv", lambda _a: (["true"], None))
    monkeypatch.setattr(zensmu.ZenSmu, "binary", lambda _s: "true")
    done = subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(zensmu.subprocess, "run", lambda *_a, timeout, **_k: waited.append(timeout) or done)
    zensmu.ZenSmu().run_write(igt.co_args(0), prompt=False)
    zensmu.ZenSmu().run_write(igt.co_args(0))
    assert zensmu.HELPER_WRITE_CAP_S < waited[0] < 150 and waited[1] >= zensmu.PROMPT_GRACE_S


def test_the_helper_is_told_also_when_the_log_fails(tmp_path):
    hw = Hw(tmp_path, start=-2, floor=-2)
    tuner, guard = hw.tuner_for(hw.new()), MagicMock()
    tuner._start_guard = lambda: guard
    log = tuner._log

    def closed(text):
        if text.startswith("iGPU tuning "):
            raise BrokenPipeError
        log(text)

    tuner._log = closed
    with pytest.raises(BrokenPipeError):
        tuner.run()
    guard.done.assert_called_once()


def _no_lock_file(monkeypatch, tmp_path):
    """Where nothing can be written, no run can hold the lock either."""
    folder = tmp_path / "closed"
    folder.mkdir()
    folder.chmod(0o500)
    monkeypatch.setattr(svc, "state_dir", lambda: folder)


def test_no_lock_file_is_not_called_a_tuning_run(monkeypatch, tmp_path):
    from corecycler import panic
    from corecycler.profiles import workload as wl

    steps = (wl.Step("iGPU", tuple(igt.co_args(-5))),)
    monkeypatch.setattr(wl, "plan_apply", lambda *_a: SimpleNamespace(refused="", steps=steps))
    _no_lock_file(monkeypatch, tmp_path)
    zen = MagicMock(dry_run=False)
    zen.run_write.return_value = (True, "ok")
    assert wl.apply(wl.WorkloadProfile("P"), zen, MagicMock(), [], preview=False).ok
    assert panic.restore_good(panic.RestorePlan(igpu_co=-5), zen=zen, igpu=MagicMock()).ok
    assert _tab()[0].apply_manual(-5)


def test_the_helpers_clean_up_is_named_and_not_called_a_tuning_run(monkeypatch):
    from corecycler import panic
    from corecycler.gui import igpu_tab
    from corecycler.profiles import workload as wl

    tab, warned = _tab()[0], []
    monkeypatch.setattr(igpu_tab.QMessageBox, "warning", lambda *a: warned.append(a[2]))
    lock = svc.acquire_tuner_lock()
    monkeypatch.setattr(svc, "_lock_args", lambda _p: (1, ["python", "-m", "corecycler.tuner.igpu_guard"]))
    try:
        got = wl.apply(wl.WorkloadProfile("P"), MagicMock(), MagicMock(), [], is_tuning=lambda: True)
        assert got.refused and got.message == svc.CLEANING_UP
        got = panic.restore_good(panic.RestorePlan(igpu_co=-5), zen=MagicMock(), igpu=MagicMock())
        assert not got.ok and svc.CLEANING_UP in str(got.steps)
        assert not tab.apply_manual(-5) and warned == [svc.CLEANING_UP]
    finally:
        lock.unlock()
