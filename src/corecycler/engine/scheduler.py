"""Per-core cycling orchestration over the one supervised execution engine."""

from __future__ import annotations

import copy
import logging
import threading
import time
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING

from corecycler.config.paths import mkdir_for_user, resolve_work_dir
from corecycler.engine import execution
from corecycler.engine.backends.base import StressConfig, StressResult
from corecycler.engine.clock_motion import ClockMotion, ClockMover
from corecycler.engine.detector import ErrorDetector, MCEEvent
from corecycler.engine.execution import Lane, SuperviseHooks, Supervisor, ThermalWatch

if TYPE_CHECKING:
    from pathlib import Path

    from corecycler.engine.backends.base import StressBackend

    from .freq_cap import FreqCapper
    from .sequence import Segment
    from .topology import CPUTopology

log = logging.getLogger(__name__)


class TestState(Enum):
    __test__ = False
    IDLE = auto()
    RUNNING = auto()
    STOPPING = auto()
    FINISHED = auto()


@dataclass(slots=True)
class CoreTestStatus:
    core_id: int
    ccd: int | None = None
    state: str = "pending"
    iterations: int = 0
    errors: int = 0
    last_error: str | None = None
    elapsed_seconds: float = 0.0
    current_fft: int | None = None
    current_phase: str = ""


@dataclass(slots=True)
class SchedulerConfig:
    seconds_per_core: int = 360
    cores_to_test: list[int] | None = None
    stop_on_error: bool = False
    cycle_count: int = 1
    poll_interval: float = 1.0
    max_temperature: float = 95.0
    over_temp_grace_seconds: float = 3.0
    over_temp_hard_margin: float = 8.0
    stall_timeout: float = 30.0
    require_thermal_sensor: bool = False
    variable_load: bool = False
    variable_load_interval: float = 15.0
    idle_between_cores: float = 0.0
    idle_stability_test: float = 0.0


def result_word(result: StressResult | None) -> str:
    if result and result.passed:
        return "PASS"
    return "NOT TESTED" if result and result.error_type == "startup" else "FAIL"


def split_results(results: dict) -> tuple[list, list, str | None]:
    """(passed cores, failed cores, first reason a test could not run).

    A test that never got going says nothing about the core, so a core with
    only such results is in neither list."""
    passed, failed, fault = [], [], None
    for core, entries in results.items():
        if not isinstance(entries, list) or not entries:
            continue
        verdicts = []
        for entry in entries:
            if isinstance(entry, dict) and not entry.get("passed") and entry.get("error_type") == "startup":
                fault = fault or entry.get("error_message") or "The stress test could not start"
            else:
                verdicts.append(entry)
        if verdicts:
            ok = all(isinstance(e, dict) and e.get("passed") for e in verdicts)
            (passed if ok else failed).append(core)
    return passed, failed, fault


class CoreScheduler:
    """Cycles through cores, one supervised contained lane per test."""

    def __init__(
        self,
        topology: CPUTopology,
        backend: StressBackend,
        stress_config: StressConfig,
        scheduler_config: SchedulerConfig,
        work_dir: Path | None = None,
        *,
        segments: list[Segment] | None = None,
        freq_cap: FreqCapper | None = None,
        clock_motion: ClockMotion | None = None,
    ) -> None:
        self.topology = topology
        self.backend = backend
        self.stress_config = copy.copy(stress_config)
        self._requested_threads = max(1, self.stress_config.threads)
        self.config = scheduler_config
        self.work_dir = work_dir or resolve_work_dir()
        self.detector = ErrorDetector()
        # A slot plan replaces the single sustained run: ordered segments on
        # the same lane, each with its own workload and optional clock cap.
        self.segments = list(segments or [])
        self.freq_cap = freq_cap
        # Wobble/sweep: the cap moves while each segment runs (needs freq_cap).
        self.clock_motion = clock_motion if clock_motion is not None and clock_motion.active else None

        self.state = TestState.IDLE
        self.results: dict[int, list[StressResult]] = {}
        self.observed_mce: list[MCEEvent] = []
        self.core_status: dict[int, CoreTestStatus] = {}
        self._current_core: int | None = None
        self._current_cycle: int = 0
        self._stop_event = threading.Event()
        self._movers: list[ClockMover] = []
        self._thermal: ThermalWatch | None = None
        self._sleep = execution.SleepWatch()

        self.on_core_start: list = []
        self.on_core_finish: list = []
        self.on_status_update: list = []
        self.on_cycle_complete: list = []
        self.on_test_complete: list = []
        self.on_thermal_throttle: list = []
        self.on_stall_detected: list = []
        self.on_phase_change: list = []

        self._init_core_status()

    def _init_core_status(self) -> None:
        for core_id in self._get_test_cores():
            core_info = self.topology.cores.get(core_id)
            self.core_status[core_id] = CoreTestStatus(
                core_id=core_id,
                ccd=core_info.ccd if core_info else None,
            )
            self.results[core_id] = []

    def _get_test_cores(self) -> list[int]:
        if self.config.cores_to_test is not None:
            return sorted(self.config.cores_to_test)
        return sorted(self.topology.cores.keys())

    def _new_thermal(self) -> ThermalWatch:
        return ThermalWatch(
            max_temperature=self.config.max_temperature,
            grace_seconds=self.config.over_temp_grace_seconds,
            hard_margin=self.config.over_temp_hard_margin,
            require_sensor=self.config.require_thermal_sensor,
        )

    def run(self) -> dict[int, list[StressResult]]:
        """Run the full test cycle. Blocks until complete. Use run_async() for GUI."""
        self.state = TestState.RUNNING
        self._stop_event.clear()
        self.observed_mce = []
        self.detector.reset()
        self._sleep.reset()
        self._thermal = self._new_thermal()
        mkdir_for_user(self.work_dir)

        cores = self._get_test_cores()
        try:
            for cycle in range(self.config.cycle_count):
                self._current_cycle = cycle
                if self._stop_event.is_set():
                    break
                for core_id in cores:
                    if self._stop_event.is_set():
                        break
                    self._test_core(core_id, cycle)
                    if self.config.idle_between_cores > 0 and not self._stop_event.is_set():
                        self._idle_phase(core_id, self.config.idle_between_cores, "inter-core idle")
                for cb in self.on_cycle_complete:
                    cb(cycle)
        finally:
            self.state = TestState.FINISHED
            for cb in self.on_test_complete:
                cb(self.results)
        return self.results

    def stop(self) -> None:
        self._stop_event.set()
        self.state = TestState.STOPPING
        # A worker thread that is then killed never reaches its finally: the
        # movers must not go on writing clock caps after the caller restores.
        for mover in list(self._movers):
            mover.cancel()

    force_stop = stop

    @property
    def _stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def _supervisor(
        self, phase: str, *, stall_timeout: float | None = None, backend: StressBackend | None = None
    ) -> Supervisor:
        return Supervisor(
            backend=backend or self.backend,
            detector=self.detector,
            thermal=self._thermal or self._new_thermal(),
            stop_event=self._stop_event,
            observed=self.observed_mce,
            poll_interval=self.config.poll_interval,
            stall_timeout=stall_timeout or self.config.stall_timeout,
            stop_on_first_failure=False,
            phase=phase,
            sleep_watch=self._sleep,
            hooks=SuperviseHooks(
                on_status=self._hook_status,
                on_stall=self._hook_stall,
                on_thermal=self._hook_thermal,
            ),
        )

    def _hook_status(self, core_id: int, elapsed: float) -> None:
        status = self.core_status.get(core_id)
        if status is None:
            return
        status.elapsed_seconds = elapsed
        for cb in self.on_status_update:
            cb(core_id, status)

    def _hook_stall(self, core_id: int) -> None:
        log.warning("Stall detected on core %d: near-zero usage", core_id)
        for cb in self.on_stall_detected:
            cb(core_id)

    def _hook_thermal(self, temperature: float) -> None:
        log.warning(
            "CPU temperature %.1f C exceeds safety limit %.1f C — stopping test",
            temperature,
            self.config.max_temperature,
        )
        for cb in self.on_thermal_throttle:
            cb(temperature)

    def _set_phase(self, core_id: int, phase: str) -> None:
        status = self.core_status.get(core_id)
        if status:
            status.current_phase = phase
        for cb in self.on_phase_change:
            cb(core_id, phase)

    def _lane_for(self, core_id: int) -> Lane | None:
        core_info = self.topology.cores.get(core_id)
        if not core_info or not core_info.logical_cpus:
            return None
        return Lane(
            core_id=core_id,
            cpus=tuple(core_info.logical_cpus[: self._requested_threads]),
            work_dir=self.work_dir / f"core_{core_id}",
        )

    def _test_core(self, core_id: int, cycle: int) -> None:
        self._current_core = core_id
        status = self.core_status[core_id]
        status.state = "testing"
        for cb in self.on_core_start:
            cb(core_id, cycle)

        lane = self._lane_for(core_id)
        if lane is None:
            status.state = "skipped"
            return

        self.stress_config.threads = len(lane.cpus)
        start_time = time.monotonic()
        error_type = None
        if self.segments:
            verdict = self._run_segments(lane)
        else:
            self._set_phase(core_id, "stress")
            supervisor = self._supervisor(f"stress (CPU {lane.cpu_list})")
            verdict = supervisor.run([lane], lambda _lane: self.stress_config, float(self.config.seconds_per_core))[
                core_id
            ]

        passed = True
        error_msg = None
        if verdict is None:
            status.state = "pending"
            status.current_phase = ""
            self.backend.cleanup(lane.work_dir, preserve_on_error=False)
            return
        if not verdict.passed:
            passed = False
            error_type = verdict.error_type
            error_msg = verdict.error_message
            self._count_error(status, error_msg)
            if self.config.stop_on_error:
                self._stop_event.set()

        if passed and self.config.variable_load and not self._stop_event.is_set():
            var_passed, var_error = self._run_variable_load(lane, self.config.seconds_per_core / 3.0)
            if not var_passed:
                passed = False
                error_msg = var_error
                self._count_error(status, error_msg)

        if passed and self.config.idle_stability_test > 0 and not self._stop_event.is_set():
            idle_error = self._idle_phase(core_id, self.config.idle_stability_test, "idle stability")
            if idle_error:
                passed = False
                error_msg = idle_error

        if passed and self._stop_event.is_set() and (self.config.variable_load or self.config.idle_stability_test > 0):
            # Stopped before every phase of this core was over: no verdict.
            status.state = "pending"
            status.current_phase = ""
            self.backend.cleanup(lane.work_dir, preserve_on_error=False)
            return

        elapsed = time.monotonic() - start_time
        status.elapsed_seconds = elapsed
        status.iterations += 1
        status.state = "passed" if passed else "failed"
        status.current_phase = ""

        result = StressResult(
            core_id=core_id,
            passed=passed,
            duration_seconds=elapsed,
            error_message=error_msg,
            error_type=error_type or (self._classify_error(error_msg) if error_msg else None),
            iterations_completed=status.iterations,
        )
        self.results[core_id].append(result)
        if result.error_type == "startup":
            status.state = "skipped"
            if not any(r.error_type != "startup" for rs in self.results.values() for r in rs):
                self._stop_event.set()  # nothing has run yet: the tool or its setup is at fault, not the cores
        for cb in self.on_core_finish:
            cb(core_id, result)
        self.backend.cleanup(lane.work_dir, preserve_on_error=not passed)

    def _count_error(self, status: CoreTestStatus, message: str | None) -> None:
        """A fault of the tool or the PC is not an error of the core."""
        status.last_error = message
        if self._classify_error(message) != "startup":
            status.errors += 1

    def _run_segments(self, lane: Lane) -> StressResult | None:
        """Run the slot plan on ``lane``; the first failing segment fails the slot.

        The failure message names the segment (workload and clock step); the
        error type is the segment's own, so an apparatus or start-up fault
        stays a non-verdict. None when the slot was stopped before a verdict.
        """
        start = time.monotonic()
        mover = None
        if self.clock_motion is not None and self.freq_cap is not None:
            mover = ClockMover(self.freq_cap, lane.cpus, self.clock_motion)
            self._movers.append(mover)
        for seg in self.segments:
            if self._stop_event.is_set():
                return None
            cfg = copy.copy(seg.workload.config)
            cfg.threads = len(lane.cpus)
            capped = False
            verdict = None
            cap_at_fail: int | None = None
            try:
                if mover is not None:
                    capped = self._start_motion(mover, lane, seg.freq_pct)
                elif seg.freq_pct < 100:
                    capped = self._cap_clock(lane, seg.freq_pct)
                self._set_phase(lane.core_id, seg.label)
                supervisor = self._supervisor(f"{seg.label} (CPU {lane.cpu_list})", backend=seg.workload.backend)
                verdict = supervisor.run([lane], lambda _lane, cfg=cfg: cfg, seg.seconds)[lane.core_id]
            finally:
                if mover is not None:
                    cap_at_fail = mover.current_pct
                    mover.stop()
                    mover.current_pct = None
                if capped and self.freq_cap is not None and not self.freq_cap.restore(lane.cpus):
                    log.error("core %d: clock cap restore failed after %s", lane.core_id, seg.label)
                failed = verdict is not None and not verdict.passed
                seg.workload.backend.cleanup(lane.work_dir, preserve_on_error=failed)
            if verdict is None:
                return None
            if not verdict.passed:
                msg = verdict.error_message or "failed"
                where = f" (clock cap at {cap_at_fail}% when it failed)" if capped and cap_at_fail is not None else ""
                return StressResult(
                    core_id=lane.core_id,
                    passed=False,
                    duration_seconds=time.monotonic() - start,
                    error_message=f"{seg.label}: {msg}{where}",
                    error_type=verdict.error_type or self._classify_error(msg),
                )
        return StressResult(core_id=lane.core_id, passed=True, duration_seconds=time.monotonic() - start)

    def _start_motion(self, mover: ClockMover, lane: Lane, base_pct: int) -> bool:
        """Start moving the cap for one segment. True once a cap is live (the
        caller then restores it); a refusal runs the segment uncapped."""
        try:
            reason = mover.start(base_pct)
        except Exception as e:  # any fault here must leave the clock alone, not end the slot
            reason = f"unexpected error ({e})"
        if reason:
            mover.stop()
            if self.freq_cap is not None:
                self.freq_cap.restore(lane.cpus)
            log.warning("core %d: moving clock cap refused, running uncapped: %s", lane.core_id, reason)
            return False
        return True

    def _cap_clock(self, lane: Lane, pct: int) -> bool:
        """Cap the lane's CPUs for one segment. A refusal runs the segment
        uncapped: it is logged and never changes the verdict."""
        if self.freq_cap is None:
            log.warning("core %d: no clock capper, %d%% step runs uncapped", lane.core_id, pct)
            return False
        try:
            reason = self.freq_cap.apply(lane.cpus, pct)
        except Exception as e:  # any fault here must leave the clock alone, not end the slot
            reason = f"unexpected error ({e})"
            self.freq_cap.restore(lane.cpus)
        if reason:
            log.warning("core %d: %d%% clock cap refused, running uncapped: %s", lane.core_id, pct, reason)
            return False
        return True

    def _run_variable_load(self, lane: Lane, total_duration: float) -> tuple[bool, str | None]:
        self._set_phase(lane.core_id, "variable load")
        supervisor = self._supervisor("variable load")
        start = time.monotonic()
        deadline = start + total_duration
        interval = self.config.variable_load_interval
        load_on, ran = True, False
        while time.monotonic() < deadline and not self._stop_event.is_set():
            segment = min(interval, deadline - time.monotonic())
            if load_on and segment < execution.STARTUP_WINDOW_SECONDS and segment < interval and ran:
                break  # too short to start the tool again: it would only be stopped while starting
            if load_on:
                ran = True
                verdict = supervisor.run([lane], lambda _lane: self.stress_config, segment)[lane.core_id]
                if verdict is not None and not verdict.passed:
                    if self.config.stop_on_error:
                        self._stop_event.set()
                    return False, verdict.error_message
            else:
                idle_error = execution.watch_idle(
                    cpus=lane.cpus,
                    duration=segment,
                    thermal=self._thermal or self._new_thermal(),
                    detector=self.detector,
                    stop_event=self._stop_event,
                    observed=self.observed_mce,
                    phase="idle transition",
                    sleep_watch=self._sleep,
                )
                if idle_error:
                    if self.config.stop_on_error:
                        self._stop_event.set()
                    return False, idle_error
            load_on = not load_on
            status = self.core_status.get(lane.core_id)
            if status:
                status.elapsed_seconds = time.monotonic() - start
        return True, None

    def _idle_phase(self, core_id: int, duration: float, phase_name: str) -> str | None:
        self._set_phase(core_id, phase_name)
        core_info = self.topology.cores.get(core_id)
        cpus = tuple(core_info.logical_cpus) if core_info else ()
        error = execution.watch_idle(
            cpus=cpus,
            duration=duration,
            thermal=self._thermal or self._new_thermal(),
            detector=self.detector,
            stop_event=self._stop_event,
            observed=self.observed_mce,
            phase=phase_name,
            sleep_watch=self._sleep,
        )
        if error:
            status = self.core_status.get(core_id)
            if status:
                self._count_error(status, error)
            if self.config.stop_on_error:
                self._stop_event.set()
        return error

    def run_rapid_transitions(
        self,
        cores: list[int],
        total_duration: float = 600.0,
        load_seconds: float = 10.0,
        idle_seconds: float = 5.0,
    ) -> tuple[bool, str | None]:
        """Rapid load/idle cycling across cores — catches idle-to-boost instability.

        Passes only when the whole time was run: a stopped run has no verdict."""
        stopped = "Rapid transition test stopped before it was over: verdict unavailable"
        self.state = TestState.RUNNING
        if self._stop_event.is_set():
            self.state = TestState.FINISHED
            return False, stopped
        self.observed_mce = []
        self.detector.reset()
        self._sleep.reset()
        self._thermal = self._new_thermal()
        core_work_dir = self.work_dir / "rapid_transition"
        mkdir_for_user(core_work_dir)

        logical_ids = []
        for c in cores:
            core_info = self.topology.cores.get(c)
            if core_info and core_info.logical_cpus:
                logical_ids.append(core_info.logical_cpus[0])
        if not logical_ids:
            self.state = TestState.FINISHED
            return False, "Rapid transition harness error: no requested core is in the topology"
        lane = Lane(core_id=min(cores), cpus=tuple(sorted(logical_ids)), work_dir=core_work_dir)

        elapsed = 0.0
        cycle = 0
        try:
            while elapsed < total_duration and not self._stop_event.is_set():
                rest = total_duration - elapsed
                if cycle and rest < load_seconds and rest < execution.STARTUP_WINDOW_SECONDS:
                    elapsed = total_duration  # too short for a load to start: not a test of its own
                    break
                cycle += 1
                stress_cfg = StressConfig(
                    mode=self.stress_config.mode,
                    fft_preset=self.stress_config.fft_preset,
                    threads=len(cores),
                )
                segment_start = time.monotonic()
                supervisor = self._supervisor("rapid transition")
                verdict = supervisor.run(
                    [lane],
                    lambda _lane, cfg=stress_cfg: cfg,
                    min(load_seconds, total_duration - elapsed),
                )[lane.core_id]
                elapsed += time.monotonic() - segment_start
                if verdict is not None and not verdict.passed:
                    return False, (f"Failure during rapid transition cycle {cycle}: {verdict.error_message}")
                if self._stop_event.is_set():
                    return False, stopped
                if elapsed < total_duration:
                    segment_start = time.monotonic()
                    idle_error = execution.watch_idle(
                        cpus=lane.cpus,
                        duration=min(idle_seconds, total_duration - elapsed),
                        thermal=self._thermal,
                        detector=self.detector,
                        stop_event=self._stop_event,
                        observed=self.observed_mce,
                        phase=f"idle phase of rapid transition cycle {cycle}",
                        sleep_watch=self._sleep,
                    )
                    elapsed += time.monotonic() - segment_start
                    if idle_error:
                        return False, idle_error
        finally:
            self.backend.cleanup(core_work_dir)
            self.state = TestState.FINISHED
        if elapsed < total_duration:
            return False, stopped
        return True, None

    @staticmethod
    def _classify_error(msg: str | None) -> str:
        return execution.classify_error(msg)

    @staticmethod
    def _read_cpu_temperature() -> float | None:
        return execution.read_cpu_temperature()
