"""Profiles: what one saved profile sets, whether it is proven, and how it is applied.

A profile holds a CPU result + iGPU result (their Curve Optimizer offsets),
clocks, power limits and the other ZenSMU settings. Every setting is optional:
``None`` means "not set by this profile" and leaves the chip alone. Profiles
live on disk as a ZenSMU TOML plus a ``<name>.zenwatt.json`` beside it
(corecycler.profiles.store).

``check`` says whether a profile stays inside what was proven stable,
``plan_apply`` orders the hardware writes safely, ``apply`` runs them through
the ZenSMU write door (and the iGPU clock helper) with rollback on failure.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.power import core_limits, cpu_online, fmax_floor, os_power_mode
from corecycler.power.zensmu import (
    APU_MODES,
    CO_RESET,
    MAX_WATTS,
    MIN_WATTS,
    ROLLBACK,
    ZenSmu,
    apu_set_args,
    co_set_args,
    pbo_set_args,
)
from corecycler.profiles.results import STOCK_CPU, STOCK_GPU, TuningResult, find_result, list_results, profiles_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from corecycler.engine.freq_cap import FreqCapper
    from corecycler.power.igpu_clock import IgpuClock
    from corecycler.smu.driver import RyzenSMU

log = logging.getLogger(__name__)

WORKLOADS_NAME = "workloads.json"
# Profile field -> ``apu set`` key, for the APU settings beside STAPM/Slow/Fast.
APU_EXTRA = (
    ("stapm_time_s", "stapm_time"),
    ("slow_time_s", "slow_time"),
    ("apu_slow_w", "apu_slow"),
    ("tdc_soc_a", "tdc_soc"),
    ("edc_soc_a", "edc_soc"),
    ("apu_skin_c", "apu_skin"),
    ("dgpu_skin_c", "dgpu_skin"),
)
# Profile field -> ``pbo set`` key (Fmax has its own step).
PBO_FIELDS = (("ppt_w", "ppt"), ("tdc_a", "tdc"), ("edc_a", "edc"), ("tctl_c", "tctl"), ("scalar", "scalar"))


@dataclass
class WorkloadProfile:
    name: str
    cpu_result: str | None = STOCK_CPU  # None: no CPU result (the file's own CO values, if any)
    gpu_result: str | None = STOCK_GPU  # None: no GPU result (the file's own iGPU offset, if any)
    fmax_mhz: int | None = 4800
    igpu_max_mhz: int | None = None  # None = automatic (card maximum)
    stapm_w: int | None = 45
    slow_w: int | None = 45
    fast_w: int | None = 55
    mode: str | None = None
    flat_power: bool = False
    cores: str | None = "all"  # one of cpu_online.MODES; None = not set
    os_power_mode: str | None = None  # power-profiles-daemon mode; None = leave as is
    igpu_set: bool = True  # False: the iGPU clock is not set by this profile
    stapm_time_s: int | None = None
    slow_time_s: int | None = None
    apu_slow_w: int | None = None
    tdc_soc_a: int | None = None
    edc_soc_a: int | None = None
    apu_skin_c: int | None = None
    dgpu_skin_c: int | None = None
    ppt_w: int | None = None
    tdc_a: int | None = None
    edc_a: int | None = None
    tctl_c: int | None = None
    scalar: int | None = None
    # Curve Optimizer values read from the profile file, used when no result is chosen.
    co_all: int | None = None
    co_per_core: dict[int, int] | None = None
    co_igpu: int | None = None
    # The Linux clock limit the profile file stores for its Fmax (what Use at boot sets).
    clock_limit_mhz: int | None = None
    # Per-core Linux clock limits (core number -> MHz); a core listed here only ever runs lower.
    core_max_mhz: dict[int, int] | None = None
    # Set when the file's core_max_mhz is invalid: the profile is refused, never applied without them.
    core_max_error: str | None = None
    # Only the built-in Stock sets this: its power values are the chip's own factory values, so the
    # steps that write them skip zensmu's soft-limit guard. Never stored in a file, never set from one.
    factory: bool = False

    def limits(self) -> tuple[int | None, int | None, int | None]:
        """(stapm, slow, fast); a flat profile uses the STAPM value for all three."""
        if self.flat_power:
            return self.stapm_w, self.stapm_w, self.stapm_w
        return self.stapm_w, self.slow_w, self.fast_w


def default_autoswitch() -> dict:
    return {"enabled": False, "rules": [], "default": None}


# --- the old store (read only, for the one-time copy into profile files) ----------

_LEGACY_FIELDS = (
    "name",
    "cpu_result",
    "gpu_result",
    "fmax_mhz",
    "igpu_max_mhz",
    "stapm_w",
    "slow_w",
    "fast_w",
    "mode",
    "flat_power",
    "cores",
    "os_power_mode",
)


def _clean_profile(raw: object) -> WorkloadProfile | None:
    """One profile from the old workloads.json, or None when unusable."""
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"].strip():
        return None
    try:
        prof = WorkloadProfile(**{k: v for k, v in raw.items() if k in _LEGACY_FIELDS})
    except TypeError:
        return None
    if prof.cores not in cpu_online.MODES:
        log.warning("profile %r has unknown cores %r; using all", prof.name, prof.cores)
        prof.cores = "all"
    if prof.os_power_mode not in (None, *os_power_mode.MODES):
        log.warning("profile %r has unknown OS power mode %r; ignoring", prof.name, prof.os_power_mode)
        prof.os_power_mode = None
    return prof


def read_legacy(base: Path | None = None) -> tuple[list[WorkloadProfile], dict] | None:
    """(profiles, auto-switch settings) from the old workloads.json; None when
    there is no such file. Raises ValueError for an unreadable one. Never writes."""
    path = (base or profiles_dir()) / WORKLOADS_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ValueError(f"{path} is not readable ({e})") from None
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError(f"{path} is not valid JSON") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    raw = data.get("profiles") if isinstance(data.get("profiles"), list) else []
    profiles = [p for p in (_clean_profile(r) for r in raw) if p]
    auto = data.get("autoswitch") if isinstance(data.get("autoswitch"), dict) else default_autoswitch()
    return profiles, auto


# --- the store (profile files) ------------------------------------------------------


def list_profiles(directory: Path | None = None) -> list[WorkloadProfile]:
    """Every readable profile in the profile folder (the default one after the one-time copy)."""
    from corecycler.profiles import store

    if directory is None:
        store.migrate()
    return store.list_profiles(directory)


def get_profile(name: str, directory: Path | None = None) -> WorkloadProfile | None:
    return next((p for p in list_profiles(directory) if p.name == name), None)


# --- proof ----------------------------------------------------------------


@dataclass(frozen=True)
class ProofStatus:
    proven: bool
    reasons: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return "Proven" if self.proven else "Unproven"


def check(profile: WorkloadProfile, results: Iterable[TuningResult], card_max_mhz: int | None = None) -> ProofStatus:
    """Proven iff the clocks stay within what the chosen results proved.

    Stock results are always fine, and so is no result unless the profile
    file itself sets non-zero Curve Optimizer offsets. An automatic (or not
    set) iGPU cap counts as the card maximum, so it needs ``card_max_mhz`` to
    be judged against a tuned result; so does a tuned CPU result without Fmax.
    """
    results = list(results)
    reasons: list[str] = []
    cpu = find_result(results, profile.cpu_result) if profile.cpu_result is not None else None
    if profile.cpu_result is None:
        file_co = [profile.co_all or 0, *(profile.co_per_core or {}).values()]
        if any(v != 0 for v in file_co):
            reasons.append("CPU offsets come from the profile file, not from a tested result")
    elif cpu is None:
        reasons.append(f"CPU result {profile.cpu_result!r} not found")
    elif not cpu.stock:
        if cpu.proven_fmax_mhz is None:
            reasons.append(f"CPU result {cpu.name!r} has no proven clock")
        elif profile.fmax_mhz is None:
            reasons.append("Fmax is not set by this profile, so the proven clock cannot be checked")
        elif profile.fmax_mhz > cpu.proven_fmax_mhz:
            reasons.append(f"Fmax {profile.fmax_mhz} MHz is above the proven {cpu.proven_fmax_mhz:g} MHz")
    gpu = find_result(results, profile.gpu_result) if profile.gpu_result is not None else None
    if profile.gpu_result is None:
        if profile.co_igpu:
            reasons.append("The iGPU offset comes from the profile file, not from a tested result")
    elif gpu is None:
        reasons.append(f"GPU result {profile.gpu_result!r} not found")
    elif not gpu.stock:
        manual = profile.igpu_set and profile.igpu_max_mhz is not None
        cap = profile.igpu_max_mhz if manual else card_max_mhz
        if gpu.proven_igpu_mhz is None:
            reasons.append(f"GPU result {gpu.name!r} has no proven clock")
        elif cap is None:
            reasons.append("Automatic iGPU clock cannot be checked: card maximum unknown")
        elif cap > gpu.proven_igpu_mhz:
            what = "iGPU cap" if manual else "Automatic iGPU maximum"
            reasons.append(f"{what} {cap} MHz is above the proven {gpu.proven_igpu_mhz} MHz")
    return ProofStatus(not reasons, tuple(reasons))


# --- plan -----------------------------------------------------------------


@dataclass(frozen=True)
class CurrentState:
    """What the hardware runs now; None = unknown (treated as 'might be lower')."""

    fmax_mhz: float | None = None
    igpu_max_mhz: int | None = None  # the cap in force (card maximum when automatic)
    limits: tuple[int, int, int] | None = None


@dataclass(frozen=True)
class Step:
    label: str
    argv: tuple[str, ...] | None = None  # a zensmu write
    igpu: tuple | None = None  # ("set_max", mhz) | ("reset",)
    cores: str | None = None  # a cpu_online mode
    os_mode: str | None = None  # a power-profiles-daemon mode
    fmax: int | None = None  # the requested Fmax (written through fmax_floor)
    fmax_limit: int | None = None  # the profile's stored clock limit (decides without floor or read-back)
    core_mhz: tuple[tuple[int, int], ...] | None = None  # per-core clock limits (core, MHz)
    extreme: bool = False  # factory values: written without zensmu's soft-limit guard
    # The CPU Curve Optimizer this step sets: per core (sent through the app's own
    # SMU driver when the chip supports it), or one value for every core (0 = reset).
    co_cores: tuple[tuple[int, int], ...] | None = None
    co_all: int | None = None


@dataclass(frozen=True)
class Plan:
    steps: tuple[Step, ...] = ()
    refused: str | None = None
    proof: ProofStatus = field(default_factory=lambda: ProofStatus(True))


def _rising(new: float | None, cur: float | None) -> bool:
    """True when the clock may go up (unknown current counts as 'may go up')."""
    return new is None or cur is None or new > cur


def _bad_number(profile: WorkloadProfile) -> str | None:
    for attr in (
        "fmax_mhz",
        "igpu_max_mhz",
        "stapm_w",
        "slow_w",
        "fast_w",
        *(a for a, _ in APU_EXTRA),
        *(a for a, _ in PBO_FIELDS),
    ):
        v = getattr(profile, attr)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int | float) or v <= 0):
            return f"{attr} must be a positive number"
    return None


def _cpu_co_step(profile: WorkloadProfile, cpu: TuningResult | None) -> Step | None:
    if cpu is not None:
        offsets = {int(k): v for k, v in cpu.offsets.items() if k.lstrip("-").isdigit()}
        if cpu.stock or not offsets:
            return Step("Reset core offsets to stock", tuple(CO_RESET), co_all=0)
        label = f"Set {len(offsets)} core offsets"
        return Step(label, tuple(co_set_args(per_core=offsets)), co_cores=tuple(sorted(offsets.items())))
    if profile.co_per_core:
        per = profile.co_per_core
        label = f"Set {len(per)} core offsets from the profile file"
        return Step(label, tuple(co_set_args(per_core=per)), co_cores=tuple(sorted(per.items())))
    if profile.co_all is not None:
        label = f"Set all-core offset to {profile.co_all}"
        return Step(label, tuple(co_set_args(all_core=profile.co_all)), co_all=profile.co_all)
    return None


def _core_step(cores: dict[int, int]) -> Step:
    text = core_limits.label(cores) if cores else "Lift per-core clock limits"
    return Step(text, core_mhz=tuple(sorted(cores.items())))


def plan_apply(
    profile: WorkloadProfile,
    results: Iterable[TuningResult],
    current: CurrentState | None = None,
    allow_unproven: bool = False,
    card_max_mhz: int | None = None,
    cpu_base: Path | None = None,
    capper: FreqCapper | None = None,
) -> Plan:
    """Ordered writes for what the profile sets; settings it leaves unset get
    no step. Lowering a clock: clock first, then its CO. Raising: CO first,
    then the clock, so deep CO never meets a higher clock. Limits are lowered
    before everything, raised after everything.

    Order: CPU cores (SMT/online) first, so the per-core limits reach every
    thread that will run; then per-core limits that go down; the CO, Fmax,
    iGPU and power steps; per-core limits that go up or are lifted; the OS
    power mode last. Per-core limits travel with Curve Optimizer: a profile
    that sets a CPU CO or holds per-core limits makes the set match it exactly
    (an empty one lifts them); one that sets neither leaves them as they are."""
    results = list(results)
    cur = current or CurrentState()
    proof = check(profile, results, card_max_mhz)
    if not proof.proven and not allow_unproven:
        return Plan(refused="Unproven: " + "; ".join(proof.reasons), proof=proof)
    if profile.mode is not None and profile.mode not in APU_MODES:
        return Plan(refused=f"Mode must be one of {', '.join(APU_MODES)}", proof=proof)
    limits = profile.limits()
    for name, v in zip(("STAPM", "Slow", "Fast"), limits, strict=True):
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, int):
            return Plan(refused=f"{name} limit must be a whole number of watts", proof=proof)
        if not MIN_WATTS <= v <= MAX_WATTS:
            return Plan(refused=f"{name} limit must be {MIN_WATTS}-{MAX_WATTS} W", proof=proof)
    bad = _bad_number(profile)
    if bad:
        return Plan(refused=bad, proof=proof)
    if profile.core_max_error:
        return Plan(refused=profile.core_max_error, proof=proof)
    try:
        want_cores = core_limits.parse(
            None if profile.core_max_mhz is None else {str(c): v for c, v in profile.core_max_mhz.items()}
        )
    except core_limits.InvalidLimits as e:
        return Plan(refused=str(e), proof=proof)
    if profile.cores is not None and profile.cores not in cpu_online.MODES:
        return Plan(refused=f"Cores must be one of {', '.join(cpu_online.MODES)}", proof=proof)
    cpu = find_result(results, profile.cpu_result) if profile.cpu_result is not None else None
    gpu = find_result(results, profile.gpu_result) if profile.gpu_result is not None else None
    if (profile.cpu_result is not None and cpu is None) or (profile.gpu_result is not None and gpu is None):
        return Plan(refused="A chosen tuning result no longer exists", proof=proof)

    # CPU domain
    fmax_step = None
    if profile.fmax_mhz is not None:  # also when the SMU already matches: the Linux limit follows the profile
        # Below the firmware floor: the SMU takes the floor and a Linux clock
        # limit holds the requested value (corecycler.power.fmax_floor).
        smu, limit = fmax_floor.split(round(profile.fmax_mhz), fmax_floor.floor_mhz())
        label = f"Set Fmax to {profile.fmax_mhz} MHz" + (
            f" (firmware floor {smu} MHz plus Linux clock limit {limit} MHz)" if limit else ""
        )
        fmax_step = Step(
            label, tuple(pbo_set_args({"fmax": smu})), fmax=profile.fmax_mhz, fmax_limit=profile.clock_limit_mhz
        )
    co_cpu = _cpu_co_step(profile, cpu)
    cpu_raise = _rising(profile.fmax_mhz, cur.fmax_mhz)
    cpu_steps = [co_cpu, fmax_step] if cpu_raise else [fmax_step, co_cpu]

    # GPU domain
    clock_step = None
    gpu_raise = True
    if profile.igpu_set:
        target = profile.igpu_max_mhz
        if target is None:
            clock_step = Step("iGPU clock back to automatic", igpu=("reset",))
            gpu_raise = _rising(card_max_mhz, cur.igpu_max_mhz)
        else:
            clock_step = Step(f"Set iGPU max clock to {target} MHz", igpu=("set_max", target))
            gpu_raise = _rising(target, cur.igpu_max_mhz)
    igpu_co = profile.co_igpu if gpu is None else (0 if gpu.stock else gpu.offsets.get("igpu", 0))
    co_gpu = Step(f"Set iGPU offset to {igpu_co}", tuple(co_set_args(igpu=igpu_co))) if igpu_co is not None else None
    gpu_steps = [co_gpu, clock_step] if gpu_raise else [clock_step, co_gpu]

    limit_steps = []
    if any(v is not None for v in limits) or profile.mode:
        shown = "/".join("-" if v is None else str(v) for v in limits)
        values = {"stapm": limits[0], "slow": limits[1], "fast": limits[2], "mode": profile.mode}
        label = f"Set power limits {shown} W" + (f", mode {profile.mode}" if profile.mode else "")
        limit_steps.append(Step(label, tuple(apu_set_args(values)), extreme=profile.factory))
    extra = {key: getattr(profile, attr) for attr, key in APU_EXTRA if getattr(profile, attr) is not None}
    if extra:
        limit_steps.append(
            Step(
                "Set APU " + ", ".join(f"{k} {v:g}" for k, v in extra.items()),
                tuple(apu_set_args(extra)),
                extreme=profile.factory,
            )
        )
    pbo = {key: getattr(profile, attr) for attr, key in PBO_FIELDS if getattr(profile, attr) is not None}
    if pbo:
        label = "Set PBO " + ", ".join(f"{k} {v:g}" for k, v in pbo.items())
        limit_steps.append(Step(label, tuple(pbo_set_args(pbo)), extreme=profile.factory))
    limits_raise = cur.limits is None or any(n is not None and n > o for n, o in zip(limits, cur.limits, strict=True))
    body = [s for s in (*cpu_steps, *gpu_steps) if s is not None]
    steps = [*body, *limit_steps] if limits_raise else [*limit_steps, *body]
    cbase = cpu_base or cpu_online.SYS_CPU
    cores_step = None
    if profile.cores is not None and (profile.cores != "all" or not cpu_online.current_state(cbase).all_online):
        cores_step = Step(cpu_online.describe(profile.cores, cbase), cores=profile.cores)
    now_cores = core_limits.current(capper)
    if co_cpu is not None or want_cores:
        try:
            if want_cores:
                core_limits.cpu_khz(want_cores, cpu_base or (capper.base if capper is not None else cbase))
        except ValueError as e:
            return Plan(refused=f"Per-core clock limits not set: {e}; nothing was changed", proof=proof)
        before, after = core_limits.steps(now_cores, want_cores)
    else:  # neither CO nor per-core limits: the set in force stays; online threads get it again
        before, after = (now_cores if cores_step is not None and now_cores else None), None
    if before is not None:
        steps.insert(0, _core_step(before))
    if after is not None:
        steps.append(_core_step(after))
    if cores_step is not None:
        steps.insert(0, cores_step)
    if profile.os_power_mode is not None:
        label = f"Set OS power mode to {os_power_mode.LABELS[profile.os_power_mode]}"
        steps.append(Step(label, os_mode=profile.os_power_mode))
    return Plan(tuple(steps), None, proof)


# --- apply ----------------------------------------------------------------


@dataclass
class ApplyReport:
    ok: bool
    message: str
    done: list[str] = field(default_factory=list)
    previews: list[str] = field(default_factory=list)
    rolled_back: bool = False
    refused: bool = False  # nothing was tried: a rule of the plan or a running tuning session said no
    # (step label, plain words) for values past the safe limits; nothing was written, the
    # caller asks the user and calls apply again with confirm_extreme=True
    needs_extreme: list[tuple[str, str]] = field(default_factory=list)
    # Confirming needs_extreme asks for the administrator password (a ZenSMU write past its
    # soft limits); False when only CO sent through the app's own SMU driver goes past them.
    extreme_password: bool = False


def default_is_tuning() -> bool:
    """True when a live process holds the tuner lock (read-only probe)."""
    from corecycler.service import LOCK_NAME, state_dir

    try:
        first = (state_dir() / LOCK_NAME).read_text().split("\n", 1)[0].strip()
    except OSError:
        return False
    return first.isdigit() and Path("/proc", first).exists()


_POWER_FLAGS = frozenset({"--stapm", "--slow", "--fast", "--mode"})

# ZenSMU's soft limit for a Curve Optimizer margin. Per-core CO sent through the app's own
# SMU driver keeps the same "apply anyway?" question below it; the hard bound is the
# chip's CO range in the driver's command table.
CO_SOFT_MIN = -35


def _extreme(argv, allow_extreme: bool) -> bool:
    """STAPM/Slow/Fast pass zensmu's generic 100 W guard: the app bounds those
    watts itself (MIN_WATTS-MAX_WATTS) and the firmware clamps to the board.
    Every other setting keeps zensmu's soft limits unless ``allow_extreme``."""
    if allow_extreme:
        return True
    if len(argv) < 2 or argv[0] != "apu" or argv[1] != "set":
        return False
    return {a for a in argv[2:] if a.startswith("--")} <= _POWER_FLAGS


def _uses_flag(s: Step, i: int, allow_extreme: bool, escalated: set[int]) -> bool:
    """Whether this zensmu write goes with ``--allow-extreme`` (the administrator password).
    An Fmax takes it only past zensmu's soft range (the preview finds that out), so a ticked
    "Allow extreme values" costs no second password for an ordinary Fmax."""
    return i in escalated or _extreme(s.argv, allow_extreme and s.fmax is None)


def app_co(smu) -> bool:
    """True when per-core CO can go through the app's own SMU driver: the chip's
    command table has a per-core set and the core map is usable."""
    from corecycler.smu.driver import core_map_blocked

    cmds = getattr(smu, "commands", None)
    return (
        cmds is not None
        and getattr(cmds, "set_co_cmd", None) is not None
        and getattr(cmds, "has_co", False) is True
        and core_map_blocked(smu) is None
    )


def _co_check(s: Step, smu) -> tuple[str | None, str | None]:
    """(refusal, words past the safe limit) for per-core CO sent through the app's driver."""
    lo, hi = smu.commands.co_range
    values = [v for _, v in s.co_cores or ()]
    bad = [v for v in values if not lo <= v <= hi]
    if bad:
        return f"Curve optimizer {bad[0]} is not allowed (allowed range {lo} to {hi})", None
    low = min(values, default=0)
    if low < CO_SOFT_MIN:
        return None, f"Curve optimizer {low} (safe limit {CO_SOFT_MIN})".replace("-", "−")
    return None, None


def _write_co(smu, values: dict[int, int]) -> tuple[bool, str]:
    """Per-core CO through the app's own SMU driver (no ZenSMU, no password). The driver
    reads each value back where the chip can; in trust mode it records them in the
    shadow, so the periodic re-apply holds these values."""
    try:
        failed = smu.set_co_offsets(values)
    except ValueError as e:
        return False, str(e)
    if failed:
        return False, "the SMU did not take the offset of core " + ", ".join(str(c) for c in sorted(failed))
    return True, "Done"


def _co_now(smu, cores: Iterable[int]) -> dict[int, int]:
    """What these cores hold now (trust mode: the shadow), to put back on a rollback.
    An unreadable core counts as stock (0)."""
    got = smu.get_co_offsets(sorted(set(cores)))
    return {c: v if isinstance(v, int) else 0 for c, v in got.items()}


def _follow_shadow(smu, s: Step) -> None:
    """After ZenSMU wrote CPU CO, the app's trust-mode shadow follows it, so the
    re-applier never puts older values back."""
    if smu is None or not hasattr(smu, "remember_co"):
        return
    if s.co_all is not None:
        smu.remember_co(dict.fromkeys(smu.known_core_ids, s.co_all), smu.known_core_ids)
    elif s.co_cores is not None:
        smu.remember_co({**smu.shadow_offsets(), **dict(s.co_cores)}, dict(s.co_cores), smu.co_unknown() is True)


def _guard_refused(text: str) -> bool:
    """True when zensmu refused a value only because of its soft limits (the --allow-extreme guard)."""
    low = text.lower()
    return "allow-extreme" in low or "soft limit" in low or "soft-limit" in low


_SOFT_RE = re.compile(r"value (-?[\d.]+)\w* for (\w+) exceeds .*?threshold \(\s*[<>=]+\s*(-?[\d.]+)")
_HARD_RE = re.compile(r"out of safe bounds for [\w]+\.(\w+): (\S+) \(allowed: (\S+?)\.\.=(\S+?)\)")
_NAMES = {"co_margin": "Curve optimizer"}


def _nice(key: str) -> str:
    key = re.sub(r"_(w|a|c|s|mhz|temp_c)$", "", key)
    return _NAMES.get(key) or key.replace("_", " ").capitalize()


def _plain(text: str) -> str:
    """zensmu's refusal in plain words (the original text when it is not a known form)."""
    soft = [f"{_nice(k)} {v} (safe limit {lim})" for v, k, lim in _SOFT_RE.findall(text)]
    if soft:
        return ", ".join(x.replace("-", "−") for x in soft)
    hard = [f"{_nice(k)} {v} is not allowed (allowed range {lo} to {hi})" for k, v, lo, hi in _HARD_RE.findall(text)]
    return "; ".join(hard) if hard else text


def _write_step(
    zensmu: ZenSmu, s: Step, i: int, allow_extreme: bool, escalated: set[int], preview: bool
) -> tuple[bool, str]:
    """One zensmu write. A factory-valued step goes without ``--allow-extreme`` first (no admin
    password); only a refusal by the soft-limit guard retries it with the flag, for that step alone."""
    kw = {"preview": True} if preview else {}
    use = _uses_flag(s, i, allow_extreme, escalated)
    ok, text = zensmu.run_write(list(s.argv), allow_extreme=use, **kw)
    if not ok and s.extreme and not use and _guard_refused(text):
        escalated.add(i)
        ok, text = zensmu.run_write(list(s.argv), allow_extreme=True, **kw)
    return ok, text


def _write_extreme_batch(
    zensmu: ZenSmu, steps: tuple[Step, ...], allow_extreme: bool, escalated: set[int]
) -> tuple[list[int], int | None, str] | None:
    """Send every zensmu write of this apply that needs ``--allow-extreme``
    (an Fmax past zensmu's soft range included) in ONE privileged run (one
    administrator password), at the first of them. None when fewer than two
    need it (each then goes as before). Else (indices sent and done, index
    that failed or None, its message)."""
    if getattr(type(zensmu), "run_extreme_batch", None) is None:  # a stand-in without batches
        return None
    idx = [
        i
        for i, s in enumerate(steps)
        if s.argv is not None
        and s.core_mhz is None
        and s.cores is None
        and s.os_mode is None
        and _uses_flag(s, i, allow_extreme, escalated)
    ]
    if len(idx) < 2:
        return None
    results = zensmu.run_extreme_batch([list(steps[i].argv) for i in idx])
    done = [i for i, (ok, _) in zip(idx, results, strict=False) if ok]
    if len(done) == len(idx):
        return done, None, ""
    failed = idx[len(done)]
    msg = results[len(done)][1] if len(results) > len(done) else "not run"
    return done, failed, msg


def apply(
    profile: WorkloadProfile,
    zensmu: ZenSmu,
    igpu: IgpuClock,
    results: Iterable[TuningResult] | None = None,
    *,
    preview: bool = True,
    allow_unproven: bool = False,
    allow_extreme: bool = False,
    confirm_extreme: bool = False,
    is_tuning: Callable[[], bool] | None = None,
    current: CurrentState | None = None,
    card_max_mhz: int | None = None,
    cpu_base: Path | None = None,
    capper: FreqCapper | None = None,
    smu: RyzenSMU | None = None,
) -> ApplyReport:
    """Preview (optional) then write each step; on the first failure roll back.

    Per-core CPU offsets go through the app's own SMU driver (``smu``) when the
    chip supports a per-core set (app_co): no ZenSMU, no password, and the CO
    shadow follows. Values below CO_SOFT_MIN are still asked about first. Every
    ZenSMU write that needs ``--allow-extreme`` goes in one privileged run."""
    from corecycler import service as svc

    if (is_tuning or default_is_tuning)():
        text = "A tuning session is running; profiles cannot be applied now"
        return ApplyReport(False, svc.CLEANING_UP if svc.cleaning_up() else text, refused=True)
    results = list_results() if results is None else list(results)
    plan = plan_apply(profile, results, current, allow_unproven, card_max_mhz, cpu_base, capper)
    if plan.refused:
        return ApplyReport(False, plan.refused, refused=True)
    direct = smu if app_co(smu) else None
    # argv None: the step is not a ZenSMU write (no dry run, no batch); the driver sends it.
    steps = tuple(replace(s, argv=None) if direct is not None and s.co_cores else s for s in plan.steps)
    escalated: set[int] = set()  # steps zensmu's soft-limit guard refused; only these use --allow-extreme
    if allow_extreme and not preview:  # no dry run to find out: an Fmax takes the flag as before
        escalated |= {i for i, s in enumerate(steps) if s.fmax is not None}
    report = ApplyReport(True, "")
    soft: list[tuple[str, str]] = []
    for s in steps:
        if s.co_cores is None or s.argv is not None:
            continue
        refusal, words = _co_check(s, direct)
        if refusal:
            report.ok = False
            report.message = f"Preview failed ({s.label}): {refusal}; nothing was changed"
            return report
        if words and not allow_extreme:  # a ticked "Allow extreme values" already said yes
            soft.append((s.label, words))
        report.previews.append(f"{s.label}: through the app's own SMU driver")
    if preview:
        for i, s in enumerate(steps):
            if s.argv is None:
                continue
            ok, text = _write_step(zensmu, s, i, allow_extreme, escalated, True)
            if not ok and i not in escalated and _guard_refused(text):
                # Only the soft-limit guard said no: check the same step as a dry run with the flag.
                ok2, text2 = zensmu.run_write(list(s.argv), allow_extreme=True, preview=True)
                if ok2:
                    escalated.add(i)
                    if not allow_extreme:  # a ticked box already said yes (an Fmax gets here)
                        soft.append((s.label, _plain(text)))
                        report.extreme_password = True
                    report.previews.append(f"{s.label}: {text2}")
                    continue
                text = text2
            report.previews.append(f"{s.label}: {text}")
            if not ok:
                report.ok = False
                report.message = f"Preview failed ({s.label}): {_plain(text)}; nothing was changed"
                return report
    if soft and not confirm_extreme:
        report.ok = False
        report.needs_extreme = soft
        report.message = "Values go past the safe limits; nothing was changed"
        return report
    write = lambda: _write_all(  # noqa: E731
        report, profile, zensmu, igpu, steps, direct, escalated, allow_extreme, cpu_base, capper, smu
    )
    if not any(s.co_all is not None or s.co_cores is not None or "--igpu" in (s.argv or ()) for s in steps):
        return write()
    # Core or iGPU values: the helper of a killed run, or the timed re-apply, must not write in between.
    lock, why = svc.lock_for_a_write()
    if why:
        return ApplyReport(False, why, refused=True)
    try:
        return write()
    finally:
        if lock is not None:
            lock.unlock()


def _write_all(
    report: ApplyReport,
    profile: WorkloadProfile,
    zensmu: ZenSmu,
    igpu: IgpuClock,
    steps: tuple[Step, ...],
    direct: RyzenSMU | None,
    escalated: set[int],
    allow_extreme: bool,
    cpu_base: Path | None,
    capper: FreqCapper | None,
    smu: RyzenSMU | None,
) -> ApplyReport:
    """The checked steps, in order; what was written goes back when one fails."""
    before_cores = core_limits.current(capper) if any(s.core_mhz is not None for s in steps) else {}
    co_cores = {c for s in steps if s.co_cores is not None and s.argv is None for c, _ in s.co_cores}
    co_before = _co_now(direct, co_cores) if co_cores else {}
    zen_co = any(s.argv is not None and (s.co_all is not None or s.co_cores is not None) for s in steps)
    shadow_before = (smu.shadow_offsets(), smu.co_unknown() is True) if zen_co and hasattr(smu, "remember_co") else None
    smu_written = igpu_written = limits_written = co_written = False
    sent: set[int] = set()  # the extreme writes already sent as one batch
    for i, s in enumerate(steps):
        if s.os_mode is not None:  # last step; no firmware rollback for a failed OS mode
            ok, text = os_power_mode.set_mode(s.os_mode)
            if not ok:
                report.ok = False
                report.message = f"{s.label} failed: {text}"
                return report
            report.done.append(s.label)
            continue
        if s.cores is not None:
            cr = cpu_online.apply_mode(s.cores, cpu_base or cpu_online.SYS_CPU)
            if not cr.ok:
                report.ok = False
                report.message = f"{s.label} failed: {cr.message}"
                return report
            report.done.append(s.label)
            # CPUs back online get their recorded clock limits (or their originals) again.
            synced, sync_text = core_limits.after_cores_change(capper)
            if not synced:
                log.warning("after %s: %s", s.label, sync_text)
            continue
        ok, text = True, ""
        if s.argv is not None and not sent and _uses_flag(s, i, allow_extreme, escalated):
            batch = _write_extreme_batch(zensmu, steps, allow_extreme, escalated)
            if batch is not None:
                done, failed, text = batch
                sent = set(done) | {-1}  # -1: the batch ran, even when it wrote nothing
                smu_written = True
                for j in done:
                    _follow_shadow(smu, steps[j])
                if failed is not None:
                    report.done += [steps[j].label for j in done]
                    ok, s = False, steps[failed]
        if not ok:
            pass  # the batch failed: roll back below
        elif s.core_mhz is not None:
            ok, text = core_limits.apply(dict(s.core_mhz), capper)
            limits_written = limits_written or ok
        elif s.fmax is not None:
            smu_written = True
            r = fmax_floor.apply_fmax(
                zensmu,
                s.fmax,
                capper,
                allow_extreme=_uses_flag(s, i, allow_extreme, escalated),
                stored_limit=s.fmax_limit,
                written=(True, "Done") if i in sent else None,
            )
            ok, text = r.ok, r.message
        elif s.co_cores is not None and s.argv is None:
            co_written = True
            ok, text = _write_co(direct, dict(s.co_cores))
        elif s.argv is not None:
            smu_written = True
            if i not in sent:
                ok, text = _write_step(zensmu, s, i, allow_extreme, escalated, False)
                if ok:
                    _follow_shadow(smu, s)
        elif s.igpu and s.igpu[0] == "set_max":
            igpu_written = True
            ok, text = igpu.set_max(s.igpu[1])
        else:
            igpu_written = True
            ok, text = igpu.reset()
        if not ok:
            report.ok = False
            report.rolled_back, notes = _roll_back(
                zensmu,
                igpu,
                capper,
                smu_written,
                igpu_written,
                limits_written,
                before_cores,
                co=(direct, co_before) if co_written else None,
                shadow=(smu, shadow_before) if shadow_before is not None else None,
            )
            report.message = f"{s.label} failed: {text}. " + notes
            return report
        report.done.append(s.label)
    chosen = {c for s in steps if s.co_cores is not None for c in dict(s.co_cores)}
    if smu is not None and any(s.co_all is not None for s in steps):
        chosen |= set(smu.known_core_ids)
    if chosen:  # the user's choice now, no longer what a tuning run left
        from corecycler.tuner.cores_before import users_choice

        users_choice(smu, chosen)
    for s in steps:  # the same for the iGPU
        args = list(s.argv or ())
        if "--igpu" in args or args == list(CO_RESET):
            from corecycler.tuner.igpu_tuner import left_dealt_with

            left_dealt_with(int(args[args.index("--igpu") + 1]) if "--igpu" in args else 0)
    report.message = f"Applied {profile.name}"
    return report


def _roll_back(
    zensmu: ZenSmu,
    igpu: IgpuClock,
    capper: FreqCapper | None,
    smu: bool,
    gpu: bool,
    limits: bool,
    before_cores: dict[int, int],
    co: tuple[RyzenSMU, dict[int, int]] | None = None,
    shadow: tuple[RyzenSMU, tuple[dict[int, int], bool]] | None = None,  # its values, and whether others are unknown
) -> tuple[bool, str]:
    """Undo only what this apply wrote: the firmware (ZenSMU rollback, and the
    Linux limit that stood for its Fmax), the CO sent through the app's own
    driver (``co``: driver and previous values, put back the same way), the
    iGPU clock, then, once the CO is back, the per-core set that was in force
    before. (complete, message).

    The ZenSMU rollback goes without ``--allow-extreme`` first (no password);
    only a refusal by its soft-limit guard retries it with the flag. After it,
    the CO shadow goes back to what it held (``shadow``)."""
    if not (smu or gpu or limits or co):
        return True, "Nothing else was changed."
    ok = True
    if smu:
        rb_ok, text = zensmu.run_write(list(ROLLBACK))
        if not rb_ok and _guard_refused(text):
            rb_ok, _ = zensmu.run_write(list(ROLLBACK), allow_extreme=True)
        if rb_ok and shadow is not None:
            offsets, unknown = shadow[1]
            shadow[0].remember_co(offsets, unknown=unknown)
        # A Linux clock limit set by this apply must not outlive its Fmax.
        ok = fmax_floor.sync(zensmu, capper) and rb_ok
    if co is not None:
        co_ok, text = _write_co(co[0], co[1])
        if not co_ok:
            log.warning("CO rollback through the app's driver failed: %s", text)
        ok = ok and co_ok
    if gpu:
        ig_ok, _ = igpu.reset()
        ok = ok and ig_ok
    if limits:
        if ok:
            ok, _ = core_limits.apply(before_cores, capper)
        else:  # the CO may still be the new one: the lower limits stay
            log.warning("firmware rollback incomplete: the per-core clock limits set by this apply stay")
    return ok, "Rolled back." if ok else "Rollback was incomplete; check the Power & Clocks tab."


# --- CLI helpers ----------------------------------------------------------


def current_state(zensmu: ZenSmu, igpu: IgpuClock) -> tuple[CurrentState, int | None]:
    """(current clocks/limits, iGPU card maximum), unreadable parts as None."""
    pbo = zensmu.pbo_get()
    tel = zensmu.telemetry()
    st = igpu.read()
    limits = None
    if tel and None not in (tel.stapm_limit_w, tel.slow_limit_w, tel.fast_limit_w):
        limits = (round(tel.stapm_limit_w), round(tel.slow_limit_w), round(tel.fast_limit_w))
    cap = st.od_max if st else None
    return CurrentState(pbo.fmax_mhz if pbo else None, cap, limits), (st.range_max if st else None)


def cli_list() -> int:
    from corecycler.power.igpu_clock import IgpuClock

    results = list_results()
    st = IgpuClock().read()
    card = st.range_max if st else None
    for p in list_profiles():
        st = check(p, results, card)
        print(f"{p.name}: {st.label}" + ("" if st.proven else " (" + "; ".join(st.reasons) + ")"))
    return 0


def cli_smu() -> RyzenSMU | None:
    """The app's own SMU driver as the GUI builds it (trust mode from the
    settings), so per-core CO from the CLI goes the same way; None when it is
    unavailable (ZenSMU then writes it, as before)."""
    from corecycler.cli import _build_smu
    from corecycler.config.settings import load_settings, trust_co_writes_enabled
    from corecycler.engine.topology import detect_topology

    try:
        topology = detect_topology()
        if topology is None or not topology.cores:
            return None
        return _build_smu(topology, trust_writes=trust_co_writes_enabled(load_settings()))
    except Exception as e:  # no driver: per-core CO stays with ZenSMU
        log.info("SMU driver unavailable: %s", e)
        return None


def cli_apply(name: str, allow_unproven: bool = False) -> int:
    """Apply a stored profile by name; exit code 0 on success."""
    prof = get_profile(name)
    if prof is None:
        print(f"No profile named {name!r}")
        return 2
    from corecycler.power.igpu_clock import IgpuClock

    zen, ig = ZenSmu(), IgpuClock()
    cur, card = current_state(zen, ig)
    rep = apply(
        prof,
        zen,
        ig,
        list_results(),
        allow_unproven=allow_unproven,
        current=cur,
        card_max_mhz=card,
        smu=cli_smu(),
    )
    print(rep.message)
    if rep.ok:
        from corecycler.power import igpu_boot

        if note := igpu_boot.follow(prof.igpu_set, prof.igpu_max_mhz):
            print(note)
    return 0 if rep.ok else 1
