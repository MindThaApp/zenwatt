"""The one supervised stress-execution loop every test path runs through."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.config.paths import as_user, hand_back_tree
from corecycler.engine import containment
from corecycler.engine.backends.base import KILLED_BY_US_CODES, StressResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from corecycler.engine.backends.base import StressBackend, StressConfig
    from corecycler.engine.detector import ErrorDetector, MCEEvent

log = logging.getLogger(__name__)

STALL_GRACE_SECONDS = 5.0
ERROR_POLL_INTERVAL = 5.0
WATCHDOG_INTERVAL = 2.0
STARTUP_WINDOW_SECONDS = 2.0
CONTAINMENT_GRACE_SECONDS = 5.0
# A stopped tool gets 3 s to end and 2 s after the kill, then the kernel log is
# read once more. Ending the thread sooner would leave that undone.
STOP_WAIT_MS = 15_000


@dataclass(frozen=True, slots=True)
class Lane:
    core_id: int
    cpus: tuple[int, ...]
    work_dir: Path

    @property
    def cpu_list(self) -> str:
        return containment.cpu_list(self.cpus)


@dataclass(slots=True)
class _LaneRun:
    lane: Lane
    proc: subprocess.Popen | None = None
    verdict: StressResult | None = None
    started_at: float = 0.0
    last_active: float = 0.0
    last_watchdog: float = 0.0
    prev_times: dict[int, tuple[int, int]] = field(default_factory=dict)
    unit: str | None = None
    cgroup: str | None = None
    stdout: str = ""
    stderr: str = ""
    drained: bool = False
    out: _PipeReader | None = None
    err: _PipeReader | None = None
    output_cut: bool = False

    @property
    def running(self) -> bool:
        return self.verdict is None and self.proc is not None and self.proc.poll() is None


class _PipeReader:
    """Reads one pipe of a stress tool until it closes, so the tool never blocks
    on a full pipe and what it said is still there when it has to be stopped."""

    LIMIT = 8 * 1024 * 1024

    def __init__(self, stream) -> None:
        self._stream = stream
        self._chunks: list[bytes] = []
        self._size = 0
        self.cut = False  # said more than LIMIT: the rest was not kept
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        with contextlib.suppress(OSError, ValueError), self._stream:
            while chunk := self._stream.read(65536):
                if self._size < self.LIMIT:
                    self._chunks.append(chunk)
                    self._size += len(chunk)
                else:
                    self.cut = True

    def text(self, timeout: float) -> str:
        self._thread.join(timeout)
        return b"".join(list(self._chunks)).decode(errors="replace")


def _suspended_seconds() -> float:
    """Time this PC has spent asleep since it started."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()


class SleepWatch:
    """Notices that the PC slept. Sleep puts the Curve Optimizer, clock and power
    limits back to their defaults, so a test across it proves nothing."""

    MIN_SECONDS = 1.0

    def __init__(self, read: Callable[[], float] | None = None) -> None:
        self._read = read or _suspended_seconds
        self.reset()

    def reset(self) -> None:
        self._base = self._read()

    def slept(self) -> bool:
        return self._read() - self._base > self.MIN_SECONDS

    def fault(self) -> str | None:
        if not self.slept():
            return None
        return (
            "The PC slept during the test. Sleep puts the Curve Optimizer and power limits "
            "back to their defaults: verdict unavailable"
        )


@dataclass(slots=True)
class SuperviseHooks:
    on_status: Callable[[int, float], None] | None = None
    on_stall: Callable[[int], None] | None = None
    on_thermal: Callable[[float], None] | None = None


class ThermalWatch:
    """Debounced soft limit, instant hard ceiling, hysteresis after a trip."""

    HYSTERESIS = 5.0

    def __init__(
        self,
        *,
        max_temperature: float,
        grace_seconds: float,
        hard_margin: float,
        require_sensor: bool,
        read: Callable[[], float | None] | None = None,
    ) -> None:
        self.max_temperature = max_temperature
        self.grace_seconds = grace_seconds
        self.hard_margin = hard_margin
        self.require_sensor = require_sensor
        self._read = read or read_cpu_temperature
        self.tripped = False
        self._over_since: float | None = None
        self.last_temperature: float | None = None
        self.lost = False  # a required sensor gave no reading

    def safe(self) -> bool:
        temp = self._read()
        self.last_temperature = temp
        if temp is None:
            self.lost = self.lost or self.require_sensor
            return not self.require_sensor
        limit = self.max_temperature
        if temp >= limit:
            if temp >= limit + self.hard_margin:
                self.tripped = True
                return False
            if self.tripped:
                return False
            now = time.monotonic()
            if self._over_since is None:
                self._over_since = now
            if now - self._over_since >= self.grace_seconds:
                self.tripped = True
                return False
            return True
        self._over_since = None
        if self.tripped:
            if temp < limit - self.HYSTERESIS:
                self.tripped = False
                return True
            return False
        return True


def read_cpu_temperature() -> float | None:
    hwmon_base = Path("/sys/class/hwmon")
    if not hwmon_base.exists():
        return None
    with contextlib.suppress(OSError):
        for hwmon_dir in hwmon_base.iterdir():
            name_file = hwmon_dir / "name"
            if not name_file.exists():
                continue
            try:
                name = name_file.read_text().strip()
            except OSError:
                continue
            if name not in ("k10temp", "coretemp", "zenpower", "zenpower3", "zenpower5"):
                continue
            max_temp = 0.0
            for temp_input in sorted(hwmon_dir.glob("temp*_input")):
                try:
                    temp_c = int(temp_input.read_text().strip()) / 1000.0
                except (ValueError, OSError):
                    continue
                max_temp = max(max_temp, temp_c)
            if max_temp > 0:
                return max_temp
    return None


def make_preexec():
    def _preexec():
        os.setsid()
        import ctypes
        import ctypes.util

        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        PR_SET_PDEATHSIG = 1
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL)

    return _preexec


def stop_process_groups(procs: list[subprocess.Popen], grace: float = 3.0) -> None:
    """Ask every group to stop at once, then kill what is left of any of them.

    Only groups our own launch made (make_preexec: the process leads its group).
    Each leader is reaped last: until then the kernel keeps its number, so the
    kill cannot reach a group of someone else that was given the same one."""
    led = []
    for proc in procs:
        if proc.poll() is not None:
            continue
        with contextlib.suppress(OSError):
            if os.getpgid(proc.pid) == proc.pid:
                led.append(proc)
                os.killpg(proc.pid, signal.SIGTERM)
                continue
        with contextlib.suppress(OSError):
            proc.terminate()
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and not all(_has_ended(proc) for proc in led):
        time.sleep(0.02)
    for proc in led:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    for proc in procs:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2)


def _has_ended(proc: subprocess.Popen) -> bool:
    """Whether it ended, without reaping it."""
    try:
        return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def cpu_times(cpu_id: int) -> tuple[int, int] | None:
    with contextlib.suppress(OSError, ValueError, IndexError), open("/proc/stat") as f:
        prefix = f"cpu{cpu_id} "
        for line in f:
            if line.startswith(prefix):
                vals = [int(x) for x in line.split()[1:]]
                return vals[3] + vals[4], sum(vals)
    return None


def busy_fraction(prev: tuple[int, int] | None, now: tuple[int, int] | None) -> float | None:
    if prev is None or now is None:
        return None
    d_total = now[1] - prev[1]
    if d_total <= 0:
        return None
    return 1.0 - ((now[0] - prev[0]) / d_total)


class Supervisor:
    """Runs one batch of contained lanes to per-lane honest verdicts.

    A lane with no earned verdict when the batch stops early stays None:
    an invented pass would enter the evidence record as a proven offset.
    """

    def __init__(
        self,
        *,
        backend: StressBackend,
        detector: ErrorDetector,
        thermal: ThermalWatch,
        stop_event: threading.Event,
        observed: list[MCEEvent],
        poll_interval: float = 1.0,
        stall_timeout: float = 30.0,
        stop_on_first_failure: bool = True,
        phase: str = "stress",
        hooks: SuperviseHooks | None = None,
        containment_for: Callable[[tuple[int, ...]], containment.Containment | None] | None = None,
        sleep_watch: SleepWatch | None = None,
    ) -> None:
        self.backend = backend
        self.detector = detector
        self.thermal = thermal
        self.stop_event = stop_event
        self.observed = observed
        self.poll_interval = poll_interval
        self.stall_timeout = stall_timeout
        self.stop_on_first_failure = stop_on_first_failure
        self.phase = phase
        self.hooks = hooks or SuperviseHooks()
        self._containment_for = containment_for or containment.contain
        self._we_killed = False
        self._sleep = sleep_watch or SleepWatch()
        self._duration = 0.0

    def run(
        self,
        lanes: list[Lane],
        config_for: Callable[[Lane], StressConfig],
        duration: float,
    ) -> dict[int, StressResult | None]:
        runs = [_LaneRun(lane=lane) for lane in lanes]
        start = time.monotonic()
        self._we_killed = False
        self._duration = duration
        try:
            for run in runs:
                if self._stop_after_sleep(runs, start):
                    break
                if not self._launch(run, config_for(run.lane), start):
                    break
            if any(run.running for run in runs):
                self._poll_until_done(runs, start, duration)
        finally:
            self._finish(runs, start, duration)
        return {run.lane.core_id: run.verdict for run in runs}

    def _launch(self, run: _LaneRun, cfg: StressConfig, batch_start: float) -> bool:
        lane = run.lane
        try:
            hand_back_tree(lane.work_dir)  # one an older run left to root
            with as_user():
                self.backend.prepare(lane.work_dir, cfg)
            self.backend.assert_prepared(lane.work_dir)
            contained = self._containment_for(lane.cpus)
            prefix = contained.prefix if contained is not None else []
            run.unit = contained.unit if contained is not None else None
            cmd = prefix + self.backend.get_command(cfg, lane.work_dir)
        except (OSError, RuntimeError) as exc:
            log.error("core %d: refusing stress launch: %s", lane.core_id, exc)
            self._fail(run, f"Failed to start stress test: {exc}", batch_start, error_type="startup")
            return False
        try:
            run.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                cwd=str(lane.work_dir),
                preexec_fn=make_preexec(),
            )
        except (OSError, RuntimeError, TypeError) as exc:
            log.error("core %d: stress process failed to start: %s", lane.core_id, exc)
            self._fail(run, f"Failed to start stress test: {exc}", batch_start, error_type="startup")
            return False
        run.out, run.err = _PipeReader(run.proc.stdout), _PipeReader(run.proc.stderr)
        run.started_at = time.monotonic()
        run.last_active = run.started_at
        return True

    def _poll_until_done(self, runs: list[_LaneRun], start: float, duration: float) -> None:
        deadline = start + duration
        last_error_poll = start
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            if self._stop_after_sleep(runs, start):
                break
            if self._poll_exits_stalls_watchdog(runs, start):
                break
            if not any(run.running for run in runs):
                break
            if not self.thermal.safe():
                temp = self.thermal.last_temperature
                if self.hooks.on_thermal and temp is not None:
                    self.hooks.on_thermal(temp)
                first = min((r for r in runs if r.verdict is None), default=None, key=lambda r: r.lane.core_id)
                if first is not None:
                    self._fail(
                        first,
                        f"CPU temperature exceeded {self.thermal.max_temperature} C safety limit during {self.phase}",
                        start,
                    )
                self.stop_event.set()
                break
            if self._apply_mce_events(runs, start):
                break
            now = time.monotonic()
            if now - last_error_poll >= ERROR_POLL_INTERVAL:
                last_error_poll = now
                if self._poll_backend_errors(runs, start):
                    break
            for run in runs:
                if run.running and self.hooks.on_status:
                    self.hooks.on_status(run.lane.core_id, now - start)
            self.stop_event.wait(self.poll_interval)

    def _stop_after_sleep(self, runs: list[_LaneRun], start: float) -> bool:
        fault = self._sleep.fault()
        if fault is None:
            return False
        for run in runs:
            if run.verdict is None or run.verdict.passed:
                self._fail(run, fault, start, error_type="startup")
        self.stop_event.set()
        return True

    def _apply_mce_events(self, runs: list[_LaneRun], start: float) -> bool:
        events = self.detector.check_mce()
        if not events or self._sleep.fault():  # a wake-up logs lines too: the next pass ends the run
            return False
        self.observed.extend(events)
        cpu_to_run = {cpu: run for run in runs for cpu in run.lane.cpus}
        hit = False
        for event in events:
            if event.cpu == -1:
                anchor = min((r for r in runs if r.verdict is None), default=None, key=lambda r: r.lane.core_id)
                if anchor is not None:
                    anchor.verdict = StressResult(
                        core_id=anchor.lane.core_id,
                        passed=False,
                        duration_seconds=time.monotonic() - start,
                        error_message=(f"Machine check without core attribution during {self.phase}: {event.message}"),
                        error_type="mce_unattributed",
                    )
                    self.stop_event.set()
                    hit = True
                continue
            run = cpu_to_run.get(event.cpu)
            if run is not None and run.verdict is None:
                self._fail(run, f"MCE during {self.phase}: {event.message}", start, error_type="mce")
                hit = True
        return hit

    def _poll_backend_errors(self, runs: list[_LaneRun], start: float) -> bool:
        for run in runs:
            if run.verdict is not None:
                continue
            err = self.backend.poll_errors(run.lane.work_dir)
            if err:
                self._fail(run, err, start)
                return self.stop_on_first_failure
        return False

    def _poll_exits_stalls_watchdog(self, runs: list[_LaneRun], start: float) -> bool:
        now = time.monotonic()
        for run in runs:
            if run.verdict is not None or run.proc is None:
                continue
            rc = run.proc.poll()
            if rc is not None:
                self._drain(run)
                if not self._we_killed and rc in KILLED_BY_US_CODES:
                    self._fail(
                        run,
                        f"Stress process killed externally (code {rc}) — possible OOM or system issue",
                        start,
                        error_type="killed",
                    )
                    return self.stop_on_first_failure
                if rc not in KILLED_BY_US_CODES and now - run.started_at < STARTUP_WINDOW_SECONDS:
                    log.warning(
                        "Stress process for core %d exited in <%.0fs (code %d) — "
                        "binary may be missing or misconfigured",
                        run.lane.core_id,
                        STARTUP_WINDOW_SECONDS,
                        rc,
                    )
                    self._fail(
                        run,
                        self._startup_message(
                            run, rc, f"stress exited at startup (code {rc}) with no work done — verdict unavailable"
                        ),
                        start,
                        error_type="startup",
                    )
                    return True
                passed, msg = self._parse(run, rc)
                if passed:
                    # Every tool runs until it is stopped, so the core was not
                    # tested for the rest of the time.
                    msg = self._ended_by_itself(now - start)
                self._fail(run, msg or f"stress exited with code {rc}", start)
                return self.stop_on_first_failure
            if run.unit is not None and now - run.last_watchdog >= WATCHDOG_INTERVAL:
                run.last_watchdog = now
                fault = self._containment_fault(run, now)
                if fault:
                    self._fail(run, fault, start, error_type="startup")
                    return True
            if now - start >= STALL_GRACE_SECONDS and self._is_stalled(run, now):
                if self.hooks.on_stall:
                    self.hooks.on_stall(run.lane.core_id)
                self._fail(
                    run,
                    f"Stress test stalled on core {run.lane.core_id} "
                    f"(CPU usage near 0 on CPUs {run.lane.cpu_list} for "
                    f"{self.stall_timeout:.0f}s)",
                    start,
                    error_type="stall",
                )
                return self.stop_on_first_failure
        return False

    def _not_on_its_core(self, run: _LaneRun) -> str | None:
        if run.verdict is not None or run.proc is None or run.unit is None:
            return None
        fault = self._containment_fault(run, time.monotonic()) if run.proc.poll() is None else None
        if fault is None and run.cgroup is None:
            return (
                f"scope {run.unit} was never seen around the stress payload "
                "— containment fault, not a core verdict"
            )
        return fault

    def _containment_fault(self, run: _LaneRun, now: float) -> str | None:
        if run.proc is None or run.unit is None:
            return None
        if run.cgroup is None:
            run.cgroup = containment.payload_cgroup(run.proc.pid, run.unit)
        if run.cgroup is None:
            if now - run.started_at > CONTAINMENT_GRACE_SECONDS:
                return (
                    f"scope {run.unit} never adopted the stress payload within "
                    f"{CONTAINMENT_GRACE_SECONDS:.0f}s — containment fault, not a core verdict"
                )
            return None
        effective = containment.scope_effective_cpus(run.cgroup)
        if effective is None:
            return (
                f"the kernel record for scope {run.unit} vanished while the payload ran "
                "— containment fault, not a core verdict"
            )
        if effective != set(run.lane.cpus):
            return (
                f"scope {run.unit} runs on CPUs {containment.cpu_list(effective)} "
                f"instead of {run.lane.cpu_list} — containment fault, not a core verdict"
            )
        return None

    def _is_stalled(self, run: _LaneRun, now: float) -> bool:
        active = False
        any_sample = False
        for cpu in run.lane.cpus:
            cur = cpu_times(cpu)
            busy = busy_fraction(run.prev_times.get(cpu), cur)
            if cur is not None:
                run.prev_times[cpu] = cur
            if busy is not None:
                any_sample = True
                if busy > 0.05:
                    active = True
        if active or not any_sample:
            run.last_active = now
            return False
        return now - run.last_active > self.stall_timeout

    def _startup_message(self, run: _LaneRun, rc: int, fallback: str) -> str:
        """A backend that names the environment fault in its output outranks the generic line."""
        passed, msg = self.backend.parse_output(run.stdout or "", run.stderr or "", rc)
        if not passed and msg and classify_error(msg) == "startup":
            return msg
        return fallback

    def _ended_by_itself(self, after: float) -> str:
        return f"The stress test ended by itself after {after:.0f} of {self._duration:.0f} s: verdict unavailable"

    def _parse(self, run: _LaneRun, rc: int) -> tuple[bool, str | None]:
        """The tool's own verdict: its error file first, then what it printed."""
        err = self.backend.poll_errors(run.lane.work_dir)
        if err:
            return False, err
        passed, msg = self.backend.parse_output(run.stdout or "", run.stderr or "", rc)
        if passed and run.output_cut:
            return False, "The stress test printed too much to keep: verdict unavailable"
        return passed, msg

    def _drain(self, run: _LaneRun) -> None:
        """Take what the process printed. Only once it has ended: until then its
        last words (often the error count) are still to come."""
        if run.drained or run.out is None or run.err is None:
            return
        run.stdout, run.stderr = run.out.text(2), run.err.text(2)
        run.output_cut = run.out.cut or run.err.cut
        run.drained = True

    def _fail(
        self,
        run: _LaneRun,
        message: str,
        start: float,
        *,
        error_type: str | None = None,
    ) -> None:
        run.verdict = StressResult(
            core_id=run.lane.core_id,
            passed=False,
            duration_seconds=time.monotonic() - start,
            error_message=message,
            error_type=error_type or classify_error(message),
        )
        if self.stop_on_first_failure:
            self.stop_event.set()

    def _finish(self, runs: list[_LaneRun], start: float, duration: float) -> None:
        for run in runs:
            if run.proc is not None and run.proc.poll() is None:
                self._we_killed = True
        elapsed = time.monotonic() - start  # stopping the tools below takes seconds of its own
        # A short test can end before the watchdog saw it on its core: look while the tools still run.
        unseen = {id(run): why for run in runs if (why := self._not_on_its_core(run))}
        ended_alone = [run for run in runs if run.proc is not None and run.proc.poll() is not None]
        stop_process_groups([run.proc for run in runs if run.proc is not None])
        for run in ended_alone:
            if run.unit is not None:
                containment.stop_scope(run.unit)
        for run in runs:
            self._drain(run)
        # First: waking up can log lines, and end tools, in ways that look like a fault of the core.
        drained = self.detector.check_mce(final=True)
        fault = self._sleep.fault()
        if fault:
            for run in runs:
                if run.verdict is None or run.verdict.passed:
                    self._fail(run, fault, start, error_type="startup")
        elif drained:
            self.observed.extend(drained)
            cpu_to_run = {cpu: r for r in runs for cpu in r.lane.cpus}
            for event in drained:
                target = None
                if event.cpu == -1:
                    target = min(
                        (r for r in runs if r.verdict is None or r.verdict.passed),
                        default=None,
                        key=lambda r: r.lane.core_id,
                    )
                else:
                    target = cpu_to_run.get(event.cpu)
                if target is not None and (target.verdict is None or target.verdict.passed):
                    target.verdict = StressResult(
                        core_id=target.lane.core_id,
                        passed=False,
                        duration_seconds=time.monotonic() - start,
                        error_message=f"MCE during {self.phase}: {event.message}",
                        error_type="mce" if event.cpu != -1 else "mce_unattributed",
                    )
        cut_short = elapsed < duration
        for run in runs:
            if run.verdict is None and run.proc is not None:
                run.verdict = self._final_verdict(run, elapsed, cut_short)
                if run.verdict is not None and run.verdict.passed and id(run) in unseen:
                    self._fail(run, unseen[id(run)], start, error_type="startup")
        fault = self._sleep.fault()
        for run in runs:
            if fault and run.verdict is not None and run.verdict.passed:
                self._fail(run, fault, start, error_type="startup")

    def _final_verdict(self, run: _LaneRun, elapsed: float, cut_short: bool) -> StressResult | None:
        rc = run.proc.returncode if run.proc is not None else 0
        rc = rc if rc is not None else 0
        if rc in KILLED_BY_US_CODES and not self._we_killed:
            return StressResult(
                core_id=run.lane.core_id,
                passed=False,
                duration_seconds=elapsed,
                error_message=(f"Stress process killed externally (code {rc}) — possible OOM or system issue"),
                error_type="killed",
            )
        if rc != 0 and rc not in KILLED_BY_US_CODES and elapsed < STARTUP_WINDOW_SECONDS:
            return StressResult(
                core_id=run.lane.core_id,
                passed=False,
                duration_seconds=elapsed,
                error_message=self._startup_message(run, rc, f"stress exited with code {rc} at startup"),
                error_type="startup",
            )
        passed, msg = self._parse(run, rc)
        if not passed:
            return StressResult(
                core_id=run.lane.core_id,
                passed=False,
                duration_seconds=elapsed,
                error_message=msg,
                error_type=classify_error(msg) if msg else None,
            )
        if cut_short:  # stopped, or another core ended the run: this one has no result
            if self.stop_event.is_set() or self._we_killed:
                return None
            return StressResult(
                core_id=run.lane.core_id,
                passed=False,
                duration_seconds=elapsed,
                error_message=self._ended_by_itself(elapsed),
                error_type="startup",
            )
        return StressResult(core_id=run.lane.core_id, passed=True, duration_seconds=elapsed)


def watch_idle(
    *,
    cpus: tuple[int, ...],
    duration: float,
    thermal: ThermalWatch,
    detector: ErrorDetector,
    stop_event: threading.Event,
    observed: list[MCEEvent],
    phase: str,
    poll_interval: float = 0.5,
    sleep_watch: SleepWatch | None = None,
) -> str | None:
    own = set(cpus)
    sleep_watch = sleep_watch or SleepWatch()
    start = time.monotonic()

    def hardware_error(*, final: bool = False) -> str | None:
        events = detector.check_mce(final=final)
        observed.extend(events)
        for event in events:
            if event.cpu == -1 or event.cpu in own:
                return f"MCE during {phase}: {event.message}"
        return None

    def fault(*, final: bool = False) -> str | None:
        error = hardware_error(final=final)
        return sleep_watch.fault() or error  # waking up can log lines that look like a hardware error

    while time.monotonic() - start < duration and not stop_event.is_set():
        if not thermal.safe():
            stop_event.set()
            return f"CPU temperature exceeded {thermal.max_temperature} C safety limit during {phase}"
        error = fault()
        if error:
            return error
        remaining = duration - (time.monotonic() - start)
        stop_event.wait(min(poll_interval, max(0.0, remaining)))
    return fault(final=True)


def classify_error(msg: str | None) -> str:
    if not msg:
        return "unknown"
    msg_lower = msg.lower()
    if (
        "failed to start" in msg_lower
        or "verdict unavailable" in msg_lower
        or "harness error" in msg_lower
        or "containment fault" in msg_lower
    ):
        return "startup"
    if "machine check without core attribution" in msg_lower:
        return "mce_unattributed"
    if "mce" in msg_lower or "machine check" in msg_lower:
        return "mce"
    if "temperature" in msg_lower or "thermal" in msg_lower:
        return "thermal"
    if "stall" in msg_lower:
        return "stall"
    if any(
        w in msg_lower
        for w in (
            "rounding",
            "fatal",
            "illegal",
            "sumout",
            "mismatch",
            "jacobi",
            "verification",
            "computation",
        )
    ):
        return "computation"
    if "timeout" in msg_lower:
        return "timeout"
    if "killed externally" in msg_lower:
        return "killed"
    if "crash" in msg_lower or "signal" in msg_lower:
        return "crash"
    if re.search(r"exited with code -\d+", msg_lower):
        return "crash"
    if "idle" in msg_lower:
        return "idle_instability"
    if "variable" in msg_lower or "transition" in msg_lower:
        return "load_transition"
    return "unknown"
