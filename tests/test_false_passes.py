"""A core, the memory or the iGPU is only "passed" when the whole test ran under
the settings it was meant to prove, and no result or load is left behind."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from corecycler.engine import containment, detector, execution
from corecycler.engine.backends.base import StressBackend, StressConfig, StressMode
from corecycler.engine.backends.mprime import MprimeBackend
from corecycler.engine.backends.stress_ng import StressNgBackend
from corecycler.engine.backends.stressapptest import StressapptestBackend
from corecycler.engine.containment import stop_leftover_scopes, stop_scope
from corecycler.engine.execution import Lane, SleepWatch, Supervisor, ThermalWatch, watch_idle
from corecycler.engine.scheduler import CoreScheduler, SchedulerConfig
from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.history.db import HistoryDB
from corecycler.monitor.power import PowerMonitor

FOREVER = "import time; time.sleep(60)"


class Tool(StressBackend):
    name = "tool"

    def __init__(self, code: str = FOREVER, parse=None) -> None:
        super().__init__()
        self.code = code
        if parse is not None:
            self.parse_output = parse

    def get_command(self, config, work_dir):
        return [sys.executable, "-c", self.code]

    def parse_output(self, stdout, stderr, returncode):
        return StressNgBackend.parse_output(self, stdout, stderr, returncode)

    def get_supported_modes(self):
        return [StressMode.SSE]

    def prepare(self, work_dir, config):
        work_dir.mkdir(parents=True, exist_ok=True)


class Quiet:
    """A detector that sees nothing until its last look."""

    def __init__(self, last=()) -> None:
        self.last = list(last)

    def reset(self):
        pass

    def check_mce(self, *, final=False):
        return self.last if final else []


def cool():
    return ThermalWatch(
        max_temperature=95, grace_seconds=3, hard_margin=8, require_sensor=False, read=lambda: 40.0
    )


def supervisor(tool, **kw):
    args = {
        "backend": tool,
        "detector": Quiet(),
        "thermal": cool(),
        "stop_event": threading.Event(),
        "observed": [],
        "poll_interval": 0.02,
        "containment_for": lambda cpus: None,
    }
    return Supervisor(**{**args, **kw})


def lane(tmp_path, core=0):
    return Lane(core_id=core, cpus=(core,), work_dir=tmp_path / f"core_{core}")


def run_one(sup, tmp_path, seconds):
    return sup.run([lane(tmp_path)], lambda _l: StressConfig(), seconds)[0]


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture
def simple_topology(topo_single_ccd):
    return topo_single_ccd


@pytest.fixture
def mock_smu():
    smu = MagicMock()
    smu.commands.co_range = (-60, 10)
    smu.set_co_offset = MagicMock(return_value=True)
    return smu


@pytest.fixture
def scheduler(tmp_path, monkeypatch):
    monkeypatch.setattr(containment, "contain", lambda cpus: None)
    monkeypatch.setattr(detector, "read_kernel_log", lambda: None)
    monkeypatch.setattr(execution, "read_cpu_temperature", lambda: 40.0)
    topo = CPUTopology()
    topo.cores = {c: PhysicalCore(core_id=c, ccd=0, ccx=0, logical_cpus=(c,)) for c in (0, 1)}

    def make(tool=None, **config):
        cfg = {"seconds_per_core": 0.2, "poll_interval": 0.02, "cores_to_test": [0], **config}
        return CoreScheduler(topo, tool or Tool(), StressConfig(), SchedulerConfig(**cfg), work_dir=tmp_path / "w")

    return make


class TestWhatTheToolSaid:
    def test_an_error_printed_while_it_kept_running_fails_the_core(self, tmp_path):
        tool = Tool("print('stress-ng: fail: cpu: verification error', flush=True)\n" + FOREVER)
        verdict = run_one(supervisor(tool), tmp_path, 0.5)
        assert not verdict.passed and verdict.error_type != "startup"

    def test_an_error_printed_only_when_stopped_fails_the_core(self, tmp_path):
        tool = Tool(
            "import signal, sys, time\n"
            "def bye(*_):\n print('stress-ng: fail: cpu: verification error', flush=True); sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, bye)\ntime.sleep(60)"
        )
        assert not run_one(supervisor(tool), tmp_path, 0.5).passed

    def test_the_normal_summary_of_a_stopped_tool_still_passes(self, tmp_path):
        said = "stress-ng: info: [12] skipped: 0\\nstress-ng: info: [12] failed: 0\\nsuccessful run completed"
        assert run_one(supervisor(Tool(f"print('{said}', flush=True)\n{FOREVER}")), tmp_path, 0.4).passed

    def test_a_talkative_tool_never_blocks_on_its_own_output(self, tmp_path):
        done = tmp_path / "done"
        tool = Tool(f"print('x' * 400_000, flush=True)\nopen({str(done)!r}, 'w').close()\n{FOREVER}")
        assert run_one(supervisor(tool), tmp_path, 1.0).passed
        assert done.exists()

    def test_output_that_was_not_kept_is_no_pass(self, tmp_path, monkeypatch):
        monkeypatch.setattr(execution._PipeReader, "LIMIT", 10)
        tool = Tool("import time\nfor _ in range(3): print('x' * 90_000, flush=True); time.sleep(0.05)\n" + FOREVER)
        verdict = run_one(supervisor(tool), tmp_path, 1.0)
        assert not verdict.passed and verdict.error_type == "startup"

    def test_every_lane_is_judged_by_its_own_results_file(self, tmp_path):
        backend = MprimeBackend()
        for core in (0, 1):
            backend.prepare(tmp_path / f"core_{core}", StressConfig())
        (tmp_path / "core_1" / "results.txt").write_text("FATAL ERROR: Rounding was 0.5")
        assert backend.poll_errors(tmp_path / "core_0") is None
        assert backend.parse_output("", "", -15) == (True, None)
        assert "FATAL" in backend.poll_errors(tmp_path / "core_1")

    def test_a_results_file_that_cannot_be_read_is_no_pass(self, tmp_path):
        backend = MprimeBackend()
        backend.prepare(tmp_path, StressConfig())
        (tmp_path / "results.txt").mkdir()
        assert execution.classify_error(backend.poll_errors(tmp_path)) == "startup"


    def test_a_tool_that_ends_before_the_first_look_did_not_test_the_core(self, tmp_path):
        sup = supervisor(Tool("pass"))
        real = sup._launch

        def slow_launch(run, cfg, start):
            ok = real(run, cfg, start)
            run.proc.wait(5)
            return ok

        sup._launch = slow_launch
        verdict = run_one(sup, tmp_path, 60)
        assert not verdict.passed and verdict.error_type == "startup"

    @pytest.mark.parametrize(("found", "status", "passed"), [(0, "PASS", True), (2, "FAIL", False), (1, "PASS", False)])
    def test_the_full_summary_of_stressapptest(self, found, status, passed):
        said = (
            "Log: User exiting early (42 seconds remaining)\n"
            f"Stats: Found {found} hardware incidents\n"
            f"Stats: Completed: 4096.00M in 1.00s 4096.00MB/s, with {found} hardware incidents, 0 errors\n"
            f"Status: {status} - please verify no corrected errors\n"
        )
        assert StressapptestBackend().parse_output(said, "", 0)[0] is passed


class TestLastSeconds:
    def test_the_last_look_is_not_skipped(self, monkeypatch):
        log = ["[1.0] hello"]
        monkeypatch.setattr(detector, "read_kernel_log", lambda: list(log))
        det = detector.ErrorDetector()
        det.reset()
        assert det.check_mce() == []
        log.append("[2.0] [Hardware Error]: CPU:9 (1a:44:0) MC0_STATUS[Over|CE|MiscV|AddrV]: 0xdc204000000d0175")
        assert det.check_mce() == []  # polled a moment ago
        assert len(det.check_mce(final=True)) == 1

    def test_a_hardware_error_at_the_very_end_fails_the_core(self, tmp_path):
        event = SimpleNamespace(cpu=0, bank=0, message="boom")
        verdict = run_one(supervisor(Tool(), detector=Quiet([event])), tmp_path, 0.1)
        assert not verdict.passed and verdict.error_type == "mce"

    def test_a_hardware_error_at_the_end_of_idle_counts(self):
        event = SimpleNamespace(cpu=0, bank=0, message="boom")
        error = watch_idle(
            cpus=(0,), duration=0.05, thermal=cool(), detector=Quiet([event]), stop_event=threading.Event(),
            observed=[], phase="idle",
        )  # fmt: skip
        assert "boom" in error

    def test_time_spent_stopping_the_tool_is_not_test_time(self, tmp_path):
        slow = Tool(
            "import signal, sys, time\nsignal.signal(signal.SIGTERM, lambda *_: (time.sleep(1), sys.exit(0)))\n"
            "time.sleep(60)"
        )
        stop = threading.Event()
        threading.Timer(0.5, stop.set).start()
        assert run_one(supervisor(slow, stop_event=stop), tmp_path, 0.9) is None


class TestStopped:
    @pytest.mark.parametrize("phase", [{"variable_load": True}, {"idle_stability_test": 30.0}])
    def test_a_core_stopped_in_a_later_phase_has_no_result(self, scheduler, phase):
        sched = scheduler(seconds_per_core=0.6, **phase)
        sched.on_phase_change = [
            lambda _core, name: name != "stress" and threading.Timer(0.05, sched.stop).start()
        ]
        assert sched.run() == {0: []}
        assert sched.core_status[0].state == "pending"

    def test_stopped_rapid_transitions_are_no_pass(self, scheduler):
        sched = scheduler()
        threading.Timer(0.3, sched.stop).start()
        passed, error = sched.run_rapid_transitions([0], total_duration=30, load_seconds=10)
        assert not passed and execution.classify_error(error) == "startup"

    def test_a_stopped_soak_is_no_pass(self):
        from corecycler.tuner.engine import _SoakWorker

        worker = _SoakWorker(0, 60)
        worker.detector = Quiet()
        got = []
        worker.finished.connect(lambda *a: got.append(a))
        worker.stop()
        worker.run()
        assert got[0][1] is False and got[0][3] == "startup"


class Clock:
    """Seconds asleep, as the kernel would count them."""

    def __init__(self) -> None:
        self.asleep = 0.0

    def __call__(self) -> float:
        return self.asleep


class TestSleep:
    def test_a_test_across_a_sleep_is_no_pass_and_ends(self, tmp_path):
        clock = Clock()
        sup = supervisor(Tool(), sleep_watch=SleepWatch(clock))
        threading.Timer(0.2, lambda: setattr(clock, "asleep", 600.0)).start()
        began = time.monotonic()
        verdict = run_one(sup, tmp_path, 30)
        assert not verdict.passed and verdict.error_type == "startup" and "slept" in verdict.error_message
        assert time.monotonic() - began < 10
        assert sup.stop_event.is_set()

    def test_a_manual_run_ends_and_keeps_what_came_before(self, scheduler, monkeypatch):
        clock = Clock()
        sched = scheduler(cores_to_test=[0, 1])
        sched._sleep = SleepWatch(clock)
        sched.on_core_finish = [lambda core, _r: core == 0 and setattr(clock, "asleep", 60.0)]
        results = sched.run()
        assert results[0][0].passed
        assert results[1][0].error_type == "startup" and "slept" in results[1][0].error_message
        assert sched.core_status[1].errors == 0

    def test_errors_logged_on_waking_do_not_fail_the_core(self, tmp_path):
        clock = Clock()
        woke = SimpleNamespace(cpu=0, message="corrected error", core_id=0)
        sup = supervisor(Tool(), sleep_watch=SleepWatch(clock), detector=Quiet([woke]))
        threading.Timer(0.2, lambda: setattr(clock, "asleep", 600.0)).start()
        verdict = run_one(sup, tmp_path, 30)
        assert not verdict.passed and verdict.error_type == "startup" and "slept" in verdict.error_message

    def test_a_soak_across_a_sleep_blames_no_core(self, monkeypatch):
        import corecycler.tuner.engine as mod

        clock = Clock()

        def watch():
            made = SleepWatch(clock)
            clock.asleep = 60.0
            return made

        monkeypatch.setattr(mod, "SleepWatch", watch)
        worker = mod._SoakWorker(0, 60)
        worker.detector = Quiet([SimpleNamespace(cpu=1, message="corrected error")])
        got = []
        worker.finished.connect(lambda *a: got.append(a))
        worker.run()
        assert got[0][1] is False and got[0][3] == "startup" and "slept" in got[0][2]

    def test_the_tuner_writes_every_offset_again(self, db, simple_topology, mock_smu, mock_backend):
        from corecycler.tuner.engine import TunerEngine
        from corecycler.tuner.state import CoreState

        clock = Clock()
        eng = TunerEngine(db, simple_topology, mock_smu, mock_backend)
        eng._sleep = SleepWatch(clock)
        eng._core_states = {c: CoreState(core_id=c, best_offset=-10) for c in (0, 1)}
        assert eng._apply_validation_offsets(0, -10)
        mock_smu.set_co_offset.reset_mock()
        assert eng._apply_validation_offsets(0, -10)
        assert mock_smu.set_co_offset.call_count == 1  # core 1 is known to hold its value
        mock_smu.set_co_offset.reset_mock()
        clock.asleep = 60
        assert eng._apply_validation_offsets(0, -10)
        assert mock_smu.set_co_offset.call_count == 2


    def test_limits_that_did_not_come_back_are_tried_again(
        self, db, simple_topology, mock_smu, mock_backend, monkeypatch
    ):
        import corecycler.tuner.engine as mod

        clock = Clock()
        eng = mod.TunerEngine(db, simple_topology, mock_smu, mock_backend)
        eng._sleep, eng._session_id = SleepWatch(clock), 1
        monkeypatch.setattr(mod.tp, "get_session", lambda *_a: SimpleNamespace(limits_json="{}", status="running"))
        monkeypatch.setattr(mod.tp, "update_session_status", lambda *_a: None)
        monkeypatch.setattr(mod, "parse_limits", lambda _j: {"fmax_mhz": 5000})
        eng._read_limits = lambda: (5000.0, {})
        answers = [(False, ["refused"]), (False, ["refused"]), (True, ["back"])]
        monkeypatch.setattr(mod, "reapply_limits", lambda _l: answers.pop(0))
        clock.asleep = 60
        assert [eng._notice_sleep() for _ in range(4)] == [False, False, True, True]
        assert not answers

    def test_a_gpu_warning_logged_on_waking_does_not_fail_the_value(self):
        from corecycler.engine import gpu_monitor as gm
        from corecycler.tuner import igpu_tuner as igt

        clock = Clock()
        tuner = igt.IgpuTuner.__new__(igt.IgpuTuner)
        tuner._sleep_watch = SleepWatch(clock)
        hit = [gm.GpuWarning(gm.KERNEL, "GPU reset", "amdgpu: GPU reset begin!")]
        assert tuner._verdict(hit, None, None, 0.0, 0.0, 1.0).verdict == igt.FAIL
        clock.asleep = 60
        assert tuner._verdict(hit, None, None, 0.0, 0.0, 1.0).verdict == igt.PAUSE


class TestFullDisk:
    def _engine(self, db, simple_topology, mock_smu, mock_backend):
        from corecycler.tuner.engine import TunerEngine
        from corecycler.tuner.state import CoreState

        eng = TunerEngine(db, simple_topology, mock_smu, mock_backend)
        eng._session_id = 1
        eng._core_states = {0: CoreState(core_id=0, current_offset=-30, baseline_offset=-5)}
        eng._co_applied = {0: -30}
        mock_smu.set_co_offset.return_value = True
        return eng

    def _full(self):
        import corecycler.tuner.persistence as tp

        full = MagicMock(side_effect=sqlite3.OperationalError("database or disk is full"))
        return patch.multiple(
            tp, journal_co_intent=full, save_core_state=full, get_session=full, update_session_status=full
        )

    def test_stopping_still_puts_the_offsets_back(self, db, simple_topology, mock_smu, mock_backend):
        eng = self._engine(db, simple_topology, mock_smu, mock_backend)
        with self._full():
            eng.abort()
        mock_smu.set_co_offset.assert_called_with(0, -5)
        assert eng.status == "idle"

    def test_a_result_that_cannot_be_saved_stops_safely(self, db, simple_topology, mock_smu, mock_backend):
        eng = self._engine(db, simple_topology, mock_smu, mock_backend)
        said = []
        eng.log_message.connect(said.append)
        with self._full():
            eng._on_test_finished(0, True, "", "", 1.0, 0.0)
        mock_smu.set_co_offset.assert_called_with(0, -5)
        assert any("disk is full" in line for line in said)

    def test_a_deeper_offset_is_never_written_without_its_record(self, db, simple_topology, mock_smu, mock_backend):
        eng = self._engine(db, simple_topology, mock_smu, mock_backend)
        with self._full(), pytest.raises(sqlite3.Error):
            eng._apply_co(0, -35)
        mock_smu.set_co_offset.assert_not_called()

    def test_quarantine_puts_every_core_at_stock(self, db, simple_topology, mock_smu, mock_backend):
        from corecycler.tuner.state import CoreState

        eng = self._engine(db, simple_topology, mock_smu, mock_backend)
        eng._core_states[1] = CoreState(core_id=1, current_offset=-30)
        with self._full():
            eng._quarantine_session(3)
        assert [c.args for c in mock_smu.set_co_offset.call_args_list] == [(0, 0), (1, 0)]

    def test_an_error_in_a_headless_step_reverts_and_ends(self, db, monkeypatch):
        from PySide6.QtCore import QObject, QTimer, Signal

        from corecycler import cli
        from corecycler.power import core_limits

        class Engine(QObject):
            log_message, session_completed, status_changed = Signal(str), Signal(str), Signal(str)
            status, aborted, test_in_flight = "running", False, False

            def start(self):
                QTimer.singleShot(0, self.step)

            def step(self):
                raise sqlite3.OperationalError("database or disk is full")

            def abort(self):
                self.aborted = True

        engine = Engine()
        monkeypatch.setattr(core_limits, "suspend_for_run", lambda: (True, ""))
        monkeypatch.setattr(core_limits, "put_back", lambda: (True, ""))
        monkeypatch.setattr(cli, "_notify_outcome", lambda _c: None)
        hook = sys.excepthook
        code = cli.cmd_run(
            None, None, False, engine_factory=lambda *_: engine, db=db, app_lock=False, tuner_lock=object()
        )
        assert engine.aborted and code == cli.EXIT_ENGINE_ABORTED
        assert sys.excepthook is hook

    def test_the_run_history_never_raises_into_the_window(self):
        from corecycler.history.logger import TestRunLogger

        logger = TestRunLogger.__new__(TestRunLogger)
        logger.save_error, logger._run_id, logger._active_result_ids = "", 1, {}
        logger._db = MagicMock()
        logger._db.insert_event.side_effect = sqlite3.OperationalError("database or disk is full")
        logger.on_cycle_completed(0)
        assert "disk is full" in logger.save_error


class TestMemory:
    def _run(self, monkeypatch, tool, out="", code=0, stop=False):
        from corecycler.gui import memory_tab

        proc = MagicMock(returncode=code, pid=4321)
        proc.communicate.return_value = (out, "")
        monkeypatch.setattr(memory_tab.subprocess, "Popen", lambda *a, **k: proc)
        monkeypatch.setattr(
            memory_tab, "memory_budget", lambda *a: SimpleNamespace(fits=True, per_instance_mb=64)
        )
        worker = memory_tab._StressWorker(tool, 1)
        worker._stopped = stop
        got = []
        worker.done.connect(lambda ok, text: got.append((ok, text)))
        worker.run()
        return got[0][0], worker.no_verdict

    def test_a_finished_test_passes(self, monkeypatch):
        assert self._run(monkeypatch, "stress-ng --vm") == (True, "")
        assert self._run(monkeypatch, "stressapptest", "Status: PASS") == (True, "")

    def test_a_stopped_test_is_no_pass(self, monkeypatch):
        assert self._run(monkeypatch, "stress-ng --vm", code=-9, stop=True) == (False, "stopped")

    def test_a_test_ended_for_low_memory_is_no_pass(self, monkeypatch):
        assert self._run(monkeypatch, "stress-ng --vm", code=-9) == (False, "could not finish")

    def test_an_error_it_found_is_a_fail(self, monkeypatch):
        assert self._run(monkeypatch, "stress-ng --vm", "fail: vm: verification error") == (False, "")
        assert self._run(monkeypatch, "stress-ng --vm", "fail: vm: verification error", stop=True) == (False, "")

    def test_a_sleep_is_no_pass(self, monkeypatch):
        monkeypatch.setattr(execution.SleepWatch, "slept", lambda self: True)
        assert self._run(monkeypatch, "stressapptest", "Status: PASS") == (False, "could not finish")


class TestLeftoverLoads:
    def _systemctl(self, monkeypatch, units, alive=()):
        monkeypatch.setattr(containment.shutil, "which", lambda name: f"/bin/{name}")
        monkeypatch.setattr(containment, "_is_zenwatt", lambda pid: pid in alive)
        calls = []

        def run(argv, **_kw):
            calls.append(argv)
            listed = "".join(f"{u} loaded active running x\n" for u in units) if "list-units" in argv else ""
            return subprocess.CompletedProcess(argv, 0, listed, "")

        return run, calls

    def test_only_loads_of_a_dead_run_are_stopped(self, monkeypatch):
        units = ["corecycler-11-1.scope", "corecycler-22-1.scope", "corecycler-x.scope", "firefox.scope"]
        run, calls = self._systemctl(monkeypatch, units, alive={22})
        assert "Stopped 1" in stop_leftover_scopes(run)
        assert calls[-1][calls[-1].index("stop") + 1 :] == ["corecycler-11-1.scope"]

    def test_nothing_is_stopped_when_nothing_is_left(self, monkeypatch):
        run, calls = self._systemctl(monkeypatch, ["corecycler-22-1.scope"], alive={22})
        assert stop_leftover_scopes(run) == "" and len(calls) == 1

    @pytest.mark.parametrize("unit", ["corecycler-11-1", "corecycler-11-1.scope"])
    def test_a_load_is_stopped_by_its_full_name(self, monkeypatch, unit):
        monkeypatch.undo()
        monkeypatch.setattr(containment.shutil, "which", lambda name: f"/bin/{name}")
        calls = []
        stop_scope(unit, lambda argv, **_kw: calls.append(argv))
        assert calls and all(c[-1] == "corecycler-11-1.scope" for c in calls)

    def test_children_of_a_tool_end_with_it(self, tmp_path):
        pid_file = tmp_path / "child"
        child = f"import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); {FOREVER}"
        tool = Tool(
            f"import subprocess, sys, time\np = subprocess.Popen([sys.executable, '-c', {child!r}])\n"
            f"open({str(pid_file)!r}, 'w').write(str(p.pid))\ntime.sleep(60)"
        )
        run_one(supervisor(tool), tmp_path, 0.8)
        pid = int(pid_file.read_text())
        time.sleep(0.2)
        try:
            state = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0]
        except FileNotFoundError:
            state = "gone"
        assert state in ("gone", "Z")


class TestPackageWatts:
    def _monitor(self, tmp_path, top="65532610987"):
        mon = PowerMonitor.__new__(PowerMonitor)
        mon._package_path = tmp_path / "energy_uj"
        mon._hwmon_power_path = None
        mon._last_energy_uj = mon._last_time = None
        if top:
            (tmp_path / "max_energy_range_uj").write_text(top)
        return mon

    def _read(self, mon, monkeypatch, *points):
        out = []
        for now, energy in points:
            mon._package_path.write_text(str(energy))
            monkeypatch.setattr("corecycler.monitor.power.time.monotonic", lambda now=now: now)
            out.append(mon.read_power_watts())
        return out

    def test_the_counter_starting_again_reads_the_real_watts(self, tmp_path, monkeypatch):
        mon = self._monitor(tmp_path)
        watts = self._read(mon, monkeypatch, (10, 65_532_610_987 - 40_000_000), (11, 60_000_000))
        assert watts == [None, pytest.approx(100.0)]

    def test_without_the_range_there_is_no_reading_instead_of_a_wrong_one(self, tmp_path, monkeypatch):
        mon = self._monitor(tmp_path, top="")
        watts = self._read(mon, monkeypatch, (10, 65_000_000_000), (11, 60_000_000), (12, 160_000_000))
        assert watts == [None, None, pytest.approx(100.0)]

    def test_a_counter_put_back_to_zero_is_no_reading(self, tmp_path, monkeypatch):
        assert self._read(self._monitor(tmp_path), monkeypatch, (10, 30_000_000_000), (11, 0))[1] is None


def test_the_stop_temperature_works_with_zenpower5(tmp_path, monkeypatch):
    chip = tmp_path / "hwmon0"
    chip.mkdir()
    (chip / "name").write_text("zenpower5")
    (chip / "temp1_input").write_text("91000")
    monkeypatch.setattr(execution, "Path", lambda _p: tmp_path)
    assert execution.read_cpu_temperature() == 91.0


def test_a_stopped_run_keeps_the_counts_of_the_cores_that_finished(db):
    from corecycler.engine.backends.base import StressResult
    from corecycler.history.db import RunRecord
    from corecycler.history.logger import TestRunLogger

    logger = TestRunLogger.__new__(TestRunLogger)
    logger._db, logger.save_error, logger._active_result_ids = db, "", {}
    logger._start_time, logger._run_id = time.monotonic(), db.create_run(RunRecord(status="running"))
    for core, passed in ((0, True), (1, True), (2, False)):
        logger.on_core_started(core, 0)
        logger.on_core_finished(core, StressResult(core, passed, 1.0, None if passed else "bad", "computation"))
    logger.on_core_started(3, 0)
    logger.on_test_stopped()
    run = db.get_run(logger._run_id)
    assert (run.status, run.total_cores, run.cores_passed, run.cores_failed) == ("stopped", 3, 2, 1)


def test_rapid_transition_faults_keep_their_kind():
    from corecycler.tuner.engine import _RapidTransitionWorker

    sched = MagicMock(observed_mce=[])
    sched.run_rapid_transitions.return_value = (False, "Failure during rapid transition cycle 2: verdict unavailable")
    worker = _RapidTransitionWorker(0, 0, sched, [0], 1.0)
    got = []
    worker.finished.connect(lambda *a: got.append(a))
    worker.run()
    assert got[0][3] == "startup"




def test_a_table_helper_that_is_being_cleared_away_ignores_events():
    """Its error would reach the crash handler, which stops the running test."""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QPlainTextEdit

    from corecycler.gui.widgets.fit import _Fit

    view = QPlainTextEdit()
    fit = _Fit(view, None)
    del fit.__dict__["view"]
    assert fit.eventFilter(view, QEvent(QEvent.Type.EnabledChange)) is False
    fit.view = view
