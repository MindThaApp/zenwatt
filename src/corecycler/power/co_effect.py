"""Prove that a Curve Optimizer write changes what the CPU does.

CO values can be written but not read back on this CPU, so the only proof is
behavioural: load one core, alternate CO 0 and a test offset, and compare
package power and the core's effective clock. A working undervolt draws less
power at the same clock (or clocks higher at the same power).
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.engine.execution import make_preexec

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

_RUNNING = 0  # checks running in this process (profiles wait for them)


def running() -> bool:
    """True while a check runs in this process."""
    return _RUNNING > 0


APPLIED, NOT_APPLIED, UNCLEAR = "Applied", "Not applied", "Unclear"
EXIT_CODES = {APPLIED: 0, NOT_APPLIED: 2, UNCLEAR: 3}

MAX_DEPTH = -30  # single-core test never goes deeper than this
MAX_DEPTH_ALL_CORE = -20  # all-core test is capped tighter
WARMUP_S = 2.0
SAMPLE_INTERVAL_S = 0.5
MIN_ROUNDS = 2  # noise needs two same-setting rounds

POWER_GAIN_PCT = 3.0  # power at least this much lower ...
CLOCK_GAIN_PCT = 1.5  # ... or clock at least this much higher ...
NOISE_FACTOR = 2.0  # ... and more than this many times the round-to-round noise

RAPL_PACKAGE = Path("/sys/class/powercap/intel-rapl:0")
CPU_SYSFS = Path("/sys/devices/system/cpu")
HWMON = Path("/sys/class/hwmon")
MSR_APERF = 0xE8


class CoEffectError(Exception):
    """The check could not run (tuning active, write failed, bad input)."""


@dataclass(frozen=True)
class Snapshot:
    """One reading of every sensor; any field is None when it is unavailable."""

    energy_uj: int | None = None
    energy_range_uj: int | None = None
    power_w: float | None = None
    aperf: int | None = None
    cur_khz: int | None = None
    temp_c: float | None = None


@dataclass(frozen=True)
class PhaseStats:
    power_w: float | None = None
    clock_mhz: float | None = None
    temp_c: float | None = None


@dataclass
class CoEffectResult:
    core: int
    offset: int
    all_core: bool
    verdict: str
    explanation: str
    base: list[PhaseStats] = field(default_factory=list)
    test: list[PhaseStats] = field(default_factory=list)
    base_mean: PhaseStats = PhaseStats()
    test_mean: PhaseStats = PhaseStats()
    power_change_pct: float | None = None  # negative = less power
    clock_change_pct: float | None = None  # positive = faster
    power_noise_pct: float | None = None
    clock_noise_pct: float | None = None
    warnings: list[str] = field(default_factory=list)


# --- sensors ----------------------------------------------------------------


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _k10temp_path() -> Path | None:
    for h in sorted(HWMON.glob("hwmon*")):
        try:
            if (h / "name").read_text().strip() in ("k10temp", "zenpower", "zenpower3", "zenpower5"):
                return h / "temp1_input"
        except OSError:  # another chip's fault must not hide this one
            continue
    return None


def describe_sensors(cpu: int = 0) -> dict[str, bool]:
    """Which sensors this machine offers (read-only probe)."""
    t = _k10temp_path()
    return {
        "rapl_energy": _read_int(RAPL_PACKAGE / "energy_uj") is not None,
        "msr_aperf": _read_aperf(cpu) is not None,
        "cpufreq": _read_int(CPU_SYSFS / f"cpu{cpu}/cpufreq/scaling_cur_freq") is not None,
        "k10temp": t is not None and _read_int(t) is not None,
    }


def _read_aperf(cpu: int) -> int | None:
    try:
        fd = os.open(f"/dev/cpu/{cpu}/msr", os.O_RDONLY)
    except OSError:
        return None
    try:
        return int.from_bytes(os.pread(fd, 8, MSR_APERF), "little")
    except OSError:
        return None
    finally:
        os.close(fd)


def make_sampler(cpu: int) -> Callable[[], Snapshot]:
    """Default sensor reader: RAPL energy, APERF, cpufreq, k10temp, with the
    ZenSMU telemetry as the power fallback when the energy counter is closed."""
    temp_path = _k10temp_path()
    zen = None

    def sample() -> Snapshot:
        nonlocal zen
        energy = _read_int(RAPL_PACKAGE / "energy_uj")
        power = None
        temp = None
        if temp_path is not None and (raw := _read_int(temp_path)) is not None:
            temp = raw / 1000.0
        if energy is None:
            try:
                if zen is None:
                    from corecycler.power.zensmu import ZenSmu

                    zen = ZenSmu()
                r = zen.telemetry()
            except Exception as exc:  # telemetry is a fallback only
                log.debug("telemetry unavailable: %s", exc)
                r = None
            if r is not None:
                power = r.stapm_w
                if temp is None:
                    temp = r.tctl_c
        return Snapshot(
            energy_uj=energy,
            energy_range_uj=_read_int(RAPL_PACKAGE / "max_energy_range_uj") if energy is not None else None,
            power_w=power,
            aperf=_read_aperf(cpu),
            cur_khz=_read_int(CPU_SYSFS / f"cpu{cpu}/cpufreq/scaling_cur_freq"),
            temp_c=temp,
        )

    return sample


_BUSY = (
    "import os,sys\nos.sched_setaffinity(0,{int(c) for c in sys.argv[1:]})\n"
    "x=1\nwhile True:\n x=(x*1103515245+12345)&0xffffffff\n"
)


@contextlib.contextmanager
def pinned_load(cpus: list[int]):
    """One pure-Python busy loop per CPU, each pinned to its CPU."""
    procs = [
        subprocess.Popen([sys.executable, "-c", _BUSY, str(c)], preexec_fn=make_preexec())  # noqa: S603
        for c in cpus
    ]
    try:
        yield
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


# --- measuring --------------------------------------------------------------


def summarize(snaps: list[Snapshot], times: list[float]) -> PhaseStats:
    """Average power, clock and temperature over one phase."""
    if len(snaps) < 2:
        return PhaseStats()
    dt = times[-1] - times[0]
    first, last = snaps[0], snaps[-1]
    power = None
    if first.energy_uj is not None and last.energy_uj is not None and dt > 0:
        d = last.energy_uj - first.energy_uj
        if d < 0 and last.energy_range_uj:
            d += last.energy_range_uj
        if d >= 0:
            power = d / 1e6 / dt
    if power is None:
        vals = [s.power_w for s in snaps if s.power_w is not None]
        power = statistics.fmean(vals) if vals else None
    clock = None
    if first.aperf is not None and last.aperf is not None and last.aperf >= first.aperf and dt > 0:
        clock = (last.aperf - first.aperf) / dt / 1e6
    if clock is None:
        vals = [s.cur_khz / 1000.0 for s in snaps if s.cur_khz is not None]
        clock = statistics.fmean(vals) if vals else None
    temps = [s.temp_c for s in snaps if s.temp_c is not None]
    return PhaseStats(power, clock, statistics.fmean(temps) if temps else None)


def _mean(stats: list[PhaseStats], attr: str) -> float | None:
    vals = [v for s in stats if (v := getattr(s, attr)) is not None]
    return statistics.fmean(vals) if vals else None


def _noise_pct(a: list[float], b: list[float]) -> float | None:
    """Round-to-round spread (half range, percent of the mean) within each
    setting, averaged over both. None without two rounds of data."""
    spreads = []
    for vals in (a, b):
        if len(vals) >= 2 and (m := statistics.fmean(vals)) > 0:
            spreads.append((max(vals) - min(vals)) / 2 / m * 100)
    return statistics.fmean(spreads) if spreads else None


def _series(stats: list[PhaseStats], attr: str) -> list[float]:
    return [v for s in stats if (v := getattr(s, attr)) is not None]


def judge(res: CoEffectResult) -> None:
    """Fill in the means, deltas, noise, verdict and explanation of ``res``."""
    res.base_mean = PhaseStats(*(_mean(res.base, a) for a in ("power_w", "clock_mhz", "temp_c")))
    res.test_mean = PhaseStats(*(_mean(res.test, a) for a in ("power_w", "clock_mhz", "temp_c")))
    b, t = res.base_mean, res.test_mean
    if b.power_w and t.power_w is not None:
        res.power_change_pct = (t.power_w - b.power_w) / b.power_w * 100
        res.power_noise_pct = _noise_pct(_series(res.base, "power_w"), _series(res.test, "power_w"))
    if b.clock_mhz and t.clock_mhz is not None:
        res.clock_change_pct = (t.clock_mhz - b.clock_mhz) / b.clock_mhz * 100
        res.clock_noise_pct = _noise_pct(_series(res.base, "clock_mhz"), _series(res.test, "clock_mhz"))

    pc, kc = res.power_change_pct, res.clock_change_pct
    if pc is None and kc is None:
        res.verdict = UNCLEAR
        res.explanation = (
            "No power or clock sensor could be read (energy counter, APERF and cpufreq are all closed), "
            "so there is nothing to compare. Run as root or load the msr module."
        )
        return
    pn = res.power_noise_pct or 0.0
    kn = res.clock_noise_pct or 0.0
    if res.power_noise_pct is None and res.clock_noise_pct is None:
        res.verdict = UNCLEAR
        res.explanation = "Too few rounds to tell real change from noise. Use at least 2 rounds."
        return

    clock_steady = kc is None or abs(kc) < CLOCK_GAIN_PCT
    power_hit = pc is not None and -pc >= POWER_GAIN_PCT and -pc > NOISE_FACTOR * pn and clock_steady
    clock_hit = kc is not None and kc >= CLOCK_GAIN_PCT and kc > NOISE_FACTOR * kn
    parts = []
    if pc is not None:
        parts.append(f"package power changed {pc:+.1f}% (noise {pn:.1f}%)")
    if kc is not None:
        parts.append(f"core clock changed {kc:+.1f}% (noise {kn:.1f}%)")
    seen = " and ".join(parts)
    if power_hit or clock_hit:
        res.verdict = APPLIED
        what = "power fell at the same clock" if power_hit else "the clock rose"
        res.explanation = f"Applied: with {res.offset}, {what}; {seen}. The write changes how the CPU runs."
        if power_hit and kc is None:
            res.explanation += " The clock could not be read, so equal clock is assumed."
        return
    quiet = (pc is None or abs(pc) < POWER_GAIN_PCT) and (kc is None or abs(kc) < CLOCK_GAIN_PCT)
    noisy = pn >= POWER_GAIN_PCT or kn >= CLOCK_GAIN_PCT
    if quiet and not noisy:
        res.verdict = NOT_APPLIED
        res.explanation = (
            f"Not applied: {seen}. Neither moved beyond noise, so the {res.offset} write "
            "did not visibly change power or clock."
        )
    else:
        res.verdict = UNCLEAR
        res.explanation = (
            f"Unclear: {seen}. The change is either too small to separate from noise "
            "or the clock moved with the power. Try more rounds or longer phases."
        )


def default_cpu_for_core(core: int) -> int:
    try:
        from corecycler.engine.topology import detect_topology, get_first_logical_cpu

        return get_first_logical_cpu(detect_topology(), core)
    except Exception as exc:
        log.debug("topology lookup failed: %s", exc)
        return core


def default_cores() -> list[int]:
    from corecycler.engine.topology import detect_topology

    return sorted(detect_topology().cores)


class RecordedWriter:
    """Writes CO and keeps what the cores had in the same record a tuning run
    keeps, so that the app can offer it back when the check is killed."""

    def __init__(self, smu) -> None:
        from corecycler.tuner.cores_before import CoresBefore

        self._smu, self._record = smu, CoresBefore()
        self._held: dict[int, int | None] | None = None
        self._start: dict[int, int | None] = {}
        self._left: set[int] = set()  # cores that hold what an earlier unfinished run left

    def _begin(self, cores: Iterable[int]) -> None:
        cores = list(cores)
        self._record.clear_settled(self._smu)
        pending, rec = self._record.pending(), self._record.load() or {}
        try:
            others = self._record.begin(rec.get("session", 0) if pending else 0, self._smu, cores)
        except OSError as e:
            raise CoEffectError(f"The values set now could not be saved first: {e}") from e
        self._record.over()  # not "ours": the timed re-apply must not write in between
        self._start = self._record.now(self._smu, cores)
        self._left = set(self._record.earlier(self._start))
        self._held = {}
        for core, value in others.items():  # what a sleep took from a finished run
            if self._smu.set_co_offset(core, value):
                self._record.forget(core)

    def __call__(self, values: dict[int, int]) -> bool:
        values = dict(sorted(values.items()))
        if self._held is None:
            self._begin(values)
        for core, value in values.items():
            self._record.writing(core, value, self._held.get(core))
            self._held[core] = None  # a refused write may still have arrived
        failed = self._smu.set_co_offsets(values)
        taken = {c: v for c, v in values.items() if c not in failed}
        self._held.update(taken)
        self._record.arrived(taken)
        return not failed

    def holds(self, values: dict[int, int]) -> bool:
        """The cores have these values already, whatever became of the write."""
        return self._smu.trust_writes is not True and self._smu.get_co_offsets(sorted(values)) == values

    def before(self) -> dict[int, int]:
        """What the cores held before the check, where that could be read."""
        return {c: v for c, v in self._start.items() if v is not None}

    def done(self) -> None:
        """Every core is back at its earlier value. One that an earlier run left untested stays on record."""
        if self._held is not None:
            self._record.end(self._held.keys() - self._left, back=True)


def default_writer() -> Callable[[dict[int, int]], bool]:
    """Write CO through the same path the tuner uses (RyzenSMU, trust mode)."""
    from corecycler.cli import _build_smu
    from corecycler.config.settings import load_settings, trust_co_writes_enabled
    from corecycler.engine.topology import detect_topology

    smu = _build_smu(detect_topology(), trust_writes=trust_co_writes_enabled(load_settings()))
    if smu is None:
        raise CoEffectError("Per-core Curve Optimizer writes are not available on this machine.")

    return RecordedWriter(smu)


def default_previous() -> dict[int, int]:
    from corecycler.smu.driver import read_shadow_file

    return read_shadow_file()


def default_proven() -> dict[int, int]:
    """Confirmed offsets of the latest tuner session ({} when none)."""
    try:
        from corecycler.history.db import HistoryDB

        db = HistoryDB()
        sess = db.get_latest_tuner_session()
        return db.get_tuner_best_profile(sess.id) if sess and sess.id is not None else {}
    except Exception as exc:
        log.debug("no proven values: %s", exc)
        return {}


def default_lock():
    from corecycler import service as svc

    if svc.service_running():
        return None
    return svc.acquire_tuner_lock()


def pick_core(proven: dict[int, int]) -> int:
    """Lowest core with a proven undervolt, else core 0."""
    return min((c for c, v in proven.items() if v < 0), default=0)


def clamp_offset(offset: int, proven: int | None, *, all_core: bool = False) -> int:
    """Never deeper than the cap, never deeper than the core's proven value."""
    cap = MAX_DEPTH_ALL_CORE if all_core else MAX_DEPTH
    out = max(offset, cap)
    if proven is not None:
        out = max(out, proven)
    return out


def measure_effect(
    core: int | None = None,
    offset: int = MAX_DEPTH,
    *,
    seconds: float = 8,
    rounds: int = 3,
    all_core: bool = False,
    writer: Callable[[dict[int, int]], bool] | None = None,
    sampler: Callable[[], Snapshot] | None = None,
    load_runner: Callable[[list[int]], contextlib.AbstractContextManager] = pinned_load,
    lock_acquirer: Callable[[], object | None] = default_lock,
    previous: Callable[[], dict[int, int]] = default_previous,
    proven: Callable[[], dict[int, int]] = default_proven,
    cores: Callable[[], list[int]] = default_cores,
    cpu_for_core: Callable[[int], int] = default_cpu_for_core,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = None,
    lift_limits: Callable[[], tuple[bool, str]] | None = None,
    put_back_limits: Callable[[], tuple[bool, str]] | None = None,
) -> CoEffectResult:
    """Alternate CO 0 and ``offset`` on a loaded core and compare the two.

    Restores every core it touched to its earlier value and stops the load,
    whatever happens. Per-core clock limits in force are lifted for the check
    and put back after the CO restore. Raises CoEffectError when it cannot run.
    """
    from corecycler.power import core_limits

    lift_limits = lift_limits or core_limits.suspend_for_run
    put_back_limits = put_back_limits or core_limits.put_back
    say = progress or (lambda _m: None)
    rounds = max(MIN_ROUNDS, int(rounds))
    if offset >= 0:
        raise CoEffectError("The test offset must be negative.")
    lock = lock_acquirer()
    if lock is None:
        raise CoEffectError("Tuning is running. Stop it before checking.")
    res: CoEffectResult | None = None
    global _RUNNING
    _RUNNING += 1
    try:
        lifted, note = lift_limits()
        if not lifted:
            raise CoEffectError(note)
        if note:
            say(note)
        known = proven()
        if all_core:
            test_cores = cores()
            core = core if core is not None else (test_cores[0] if test_cores else 0)
            vals = [known[c] for c in test_cores if c in known]
            floor = max(vals) if vals else None
        else:
            core = pick_core(known) if core is None else core
            test_cores = [core]
            floor = known.get(core)
        wanted = offset
        offset = clamp_offset(offset, floor, all_core=all_core)
        if offset >= 0:
            raise CoEffectError(f"Core {core} has no proven undervolt to test (proven value {floor}).")
        prev = previous()
        write = writer if writer is not None else default_writer()
        cpus = [cpu_for_core(c) for c in test_cores]
        sample = sampler if sampler is not None else make_sampler(cpus[0])
        res = CoEffectResult(core=core, offset=offset, all_core=all_core, verdict=UNCLEAR, explanation="")
        touched: set[int] = set()

        def apply(value: int) -> None:
            vals = {c: value for c in test_cores}
            # every other core with a stored value is parked at 0 for a clean comparison
            vals.update({c: 0 for c, v in prev.items() if c not in test_cores and v != 0})
            touched.update(vals)
            if not write(vals):
                raise CoEffectError("Writing the Curve Optimizer value failed.")

        def phase(label: str, value: int) -> PhaseStats:
            say(f"{label}: CO {value}, warming up")
            apply(value)
            sleep(WARMUP_S)
            say(f"{label}: CO {value}, measuring")
            snaps, times = [sample()], [clock()]
            end = times[0] + seconds
            while times[-1] < end:
                sleep(SAMPLE_INTERVAL_S)
                snaps.append(sample())
                times.append(clock())
            return summarize(snaps, times)

        try:
            with load_runner(cpus):
                for i in range(1, rounds + 1):
                    res.base.append(phase(f"Round {i}/{rounds} baseline", 0))
                    res.test.append(phase(f"Round {i}/{rounds} test", offset))
        finally:
            if touched:
                was = write.before() if isinstance(write, RecordedWriter) else {}
                restore = {c: was.get(c, prev.get(c, 0)) for c in touched}
                try:
                    ok = write(restore)
                except Exception:
                    log.exception("could not restore CO values")
                    ok = False
                if not ok and isinstance(write, RecordedWriter):
                    ok = write.holds(restore)
                if not ok:
                    res.warnings.append(f"Could not restore the earlier CO values ({restore}). Check them.")
                    log.error("CO restore failed: %s", restore)
                elif isinstance(write, RecordedWriter):
                    write.done()
        if offset != wanted:
            res.warnings.append(f"Offset limited to {offset} to stay inside proven-safe territory.")
        judge(res)
        say(f"Done: {res.verdict}")
        return res
    finally:
        back, back_note = put_back_limits()  # after the CO restore above
        if not back:
            log.error("%s", back_note)
            say(back_note)
            if res is not None:
                res.warnings.append(back_note)
        _RUNNING -= 1
        unlock = getattr(lock, "unlock", None)
        if callable(unlock):
            unlock()


# --- command line -----------------------------------------------------------


def format_table(res: CoEffectResult) -> str:
    def f(v: float | None, fmt: str) -> str:
        return "n/a" if v is None else format(v, fmt)

    rows = [("", "CO 0", f"CO {res.offset}", "change")]
    b, t = res.base_mean, res.test_mean
    pc = f"{res.power_change_pct:+.1f}%" if res.power_change_pct is not None else "n/a"
    kc = f"{res.clock_change_pct:+.1f}%" if res.clock_change_pct is not None else "n/a"
    tc = f"{t.temp_c - b.temp_c:+.1f}" if b.temp_c is not None and t.temp_c is not None else "n/a"
    rows.append(("Power (W)", f(b.power_w, ".2f"), f(t.power_w, ".2f"), pc))
    rows.append(("Clock (MHz)", f(b.clock_mhz, ".0f"), f(t.clock_mhz, ".0f"), kc))
    rows.append(("Temp (C)", f(b.temp_c, ".1f"), f(t.temp_c, ".1f"), tc))
    return "\n".join(f"{a:<12}{x:>10}{y:>12}{z:>10}" for a, x, y, z in rows)


def cli_main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="corecycler co-check", description="Check that a CO write changes behaviour.")
    p.add_argument("--core", type=int, default=None, help="core to test (default: first proven core, else 0)")
    p.add_argument("--offset", type=int, default=MAX_DEPTH, help=f"test offset, capped at {MAX_DEPTH}")
    p.add_argument("--seconds", type=float, default=8, help="measuring time per phase")
    p.add_argument("--rounds", type=int, default=3, help="A/B pairs")
    p.add_argument(
        "--all-core", action="store_true", help=f"load every core, same offset on all (cap {MAX_DEPTH_ALL_CORE})"
    )
    args = p.parse_args(argv)
    if args.all_core:
        print("Warning: all-core mode loads every core and writes the offset to all of them.", file=sys.stderr)
    try:
        res = measure_effect(
            args.core,
            args.offset,
            seconds=args.seconds,
            rounds=args.rounds,
            all_core=args.all_core,
            progress=lambda m: print(m, file=sys.stderr),
        )
    except CoEffectError as exc:
        print(f"corecycler: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        log.exception("co-check failed")
        print(f"corecycler: co-check failed: {exc}", file=sys.stderr)
        return 1
    print(f"Core {res.core}{' (all cores)' if res.all_core else ''}, test offset {res.offset}")
    print(format_table(res))
    for w in res.warnings:
        print(f"Warning: {w}")
    print(f"Verdict: {res.verdict}. {res.explanation}")
    return EXIT_CODES[res.verdict]
