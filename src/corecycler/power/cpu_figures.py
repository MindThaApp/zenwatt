"""Every CPU figure ZenSMU can read: what the page can do now, and the figures grouped for showing.

The figures come from ``zensmu status --json`` run as root (ZenSmu.read_all). Nothing is
guessed: what is missing or unusable is shown as not available. This module never writes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum, auto

from corecycler.power.zensmu import (
    CAP_NAMES,
    READ_CANCELLED,
    READ_DONE,
    READ_FAILED,
    READ_OLD_HELPER,
    READ_TIMED_OUT,
    SHAPER_BANDS,
    SHAPER_TIERS,
    PboInfo,
    parse_pbo,
)

HELPER_WITH_READ = 9  # the first hardware access helper with zensmu-status
MISSING = "not available"


# --- what the page can do now ---------------------------------------------


class Step(Enum):
    ABSENT = auto()  # no ZenSMU
    CHECKING = auto()  # ZenSMU has not said yet what this CPU supports
    NO_ANSWER = auto()  # it could not say
    UNSUPPORTED = auto()
    NO_ACCESS = auto()  # hardware access is not set up
    OLD_HELPER = auto()
    READY = auto()
    READING = auto()
    CANCELLED = auto()
    TIMED_OUT = auto()
    FAILED = auto()
    DONE = auto()


OUTCOMES = {
    READ_DONE: Step.DONE,
    READ_CANCELLED: Step.CANCELLED,
    READ_TIMED_OUT: Step.TIMED_OUT,
    READ_OLD_HELPER: Step.OLD_HELPER,
    READ_FAILED: Step.FAILED,
}


def blocked(available: bool, checking: bool, caps: frozenset[str], known_cpu: bool, access) -> Step | None:
    """What stops a reading (``access``: corecycler.access.AccessState), or None when nothing does."""
    if not available:
        return Step.ABSENT
    if checking:
        return Step.CHECKING
    if not caps & set(CAP_NAMES):
        return Step.UNSUPPORTED if known_cpu else Step.NO_ANSWER
    if access.is_root:
        return None
    if not access.helper_installed:
        return Step.NO_ACCESS
    if (access.installed_version or 0) < HELPER_WITH_READ:
        return Step.OLD_HELPER
    return None


READ, SETUP = "read", "setup"
_READ_TIP = (
    "Read every figure ZenSMU offers for this CPU: power limits, boost, factory limits, Curve Optimizer and Curve "
    "Shaper. Asks for the administrator password each time. Changes nothing."
)


@dataclass(frozen=True)
class View:
    """The one status line and the one button of a step."""

    status: str
    tip: str = _READ_TIP
    enabled: bool = True
    label: str = "Read all"
    action: str = READ
    bad: bool = False


def view(step: Step, read_at: str = "", why: str = "", changed: bool = False) -> View:
    """``read_at``: when the figures shown were read ("" for none); ``why``: what a failed
    reading said; ``changed``: settings were changed on this page after that reading."""
    kept = f" The figures below are from {read_at}." if read_at else ""

    def off(status: str, tip: str) -> View:
        return View(status + kept, tip, enabled=False)

    match step:
        case Step.ABSENT:
            return off("ZenSMU is not installed.", "Needs ZenSMU, which is not installed.")
        case Step.CHECKING:
            return off("Checking what ZenSMU can read on this CPU.", "Wait until ZenSMU has checked this CPU.")
        case Step.NO_ANSWER:
            return off(
                "ZenSMU could not identify this CPU. Its ryzen_smu driver may not be loaded.",
                "ZenSMU could not identify this CPU. Load its driver, then restart ZenWatt.",
            )
        case Step.UNSUPPORTED:
            return off("ZenSMU does not support this CPU.", "ZenSMU has no figures to read on this CPU.")
        case Step.NO_ACCESS:
            return View(
                "Reading these figures needs hardware access, which is not set up." + kept,
                "Open Hardware access to set it up. After that, Read all works here.",
                label="Set up access",
                action=SETUP,
            )
        case Step.OLD_HELPER:
            return View(
                "The installed hardware access helper is older than this ZenWatt and cannot read these figures." + kept,
                "Open Hardware access to install this ZenWatt's helper. After that, Read all works here.",
                label="Update access",
                action=SETUP,
            )
        case Step.READING:
            return View("Waiting for the password, then reading." + kept, "A reading is in progress.", enabled=False)
        case Step.CANCELLED:
            return View("Nothing was read: the password prompt was cancelled or refused." + kept)
        case Step.TIMED_OUT:
            return View(
                "Nothing was read: the password was not given in time, or the reading took too long." + kept, bad=True
            )
        case Step.FAILED:
            return View(f"The figures could not be read: {why.rstrip('.') or 'no reason given'}." + kept, bad=True)
        case Step.DONE:
            later = " Settings were changed on this page since then." if changed else ""
            return View(f"Read at {read_at}.{later}")
    return View("Not read yet.")


# --- the figures ------------------------------------------------------------


@dataclass(frozen=True)
class Section:
    """One titled group. ``rows`` are (label, value); ``table`` is (column heads, row heads, cells)."""

    title: str
    rows: tuple[tuple[str, str], ...] = ()
    table: tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, ...], ...]] | None = None
    note: str = ""
    per_line: int = 1  # above 1: a wide section with this many values beside each other


@dataclass(frozen=True)
class Figures:
    sections: tuple[Section, ...] = ()
    pbo: PboInfo = field(default_factory=PboInfo)  # the values the profile editor shows as "now"


def _dict(v: object) -> dict:
    return v if isinstance(v, dict) else {}


def _list(v: object) -> list:
    return v if isinstance(v, list) else []


def _is_number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _value(v: object, unit: str = "", digits: int = 0) -> str:
    if not _is_number(v):
        return MISSING
    text = f"{v:.{digits}f}"
    return (text.rstrip("0").rstrip(".") if "." in text else text) + unit


def _pair(data: dict, name: str, unit: str) -> str:
    """ "109.8 / 162 W": in use now and its limit."""
    now, limit = data.get(f"{name}_value{unit}"), data.get(f"{name}_limit{unit}")
    if not _is_number(now) and not _is_number(limit):
        return MISSING
    suffix = {"_w": " W", "_a": " A", "_c": " C"}[unit]
    left = f"{now:.1f}" if _is_number(now) else "?"
    return f"{left} / {_value(limit, digits=1) if _is_number(limit) else '?'}{suffix}"


def _yes_no(v: object) -> str:
    return {True: "yes", False: "no"}[v] if isinstance(v, bool) else MISSING


def _missing_note(error: object) -> str:
    text = error.strip().rstrip(".") if isinstance(error, str) else ""
    return MISSING.capitalize() + (f": {text}" if text else "")


_LIMITS = (("PPT", "ppt", "_w"), ("TDC", "tdc", "_a"), ("EDC", "edc", "_a"), ("Tctl", "tctl", "_c"))
# Only processors with these limits report them: left out where ZenSMU does not name them at all.
_APU_LIMITS = (
    ("STAPM", "stapm", "_w"),
    ("Slow PPT", "slow", "_w"),
    ("APU Slow PPT", "apu_slow", "_w"),
    ("SoC TDC", "tdc_soc", "_a"),
    ("SoC EDC", "edc_soc", "_a"),
    ("APU skin temp", "apu_skin_temp", "_c"),
    ("dGPU skin temp", "dgpu_skin_temp", "_c"),
)
_FUSED = (
    ("PPT", "ppt_w", " W"),
    ("TDC", "vdd_tdc_a", " A"),
    ("EDC", "edc_a", " A"),
    ("TDP", "tdp_w", " W"),
    ("Tjmax", "tjmax_c", " C"),
    ("Slow PPT", "slow_w", " W"),
    ("Fast PPT", "fast_w", " W"),
    ("APU Slow PPT", "apu_slow_w", " W"),
    ("SoC TDC", "soc_tdc_a", " A"),
)
_CLOCKS = (("Fabric (FCLK)", "fclk_mhz"), ("Memory controller (UCLK)", "uclk_mhz"), ("Memory (MCLK)", "mclk_mhz"))
_VOLTAGES = (
    ("SoC", "vddcr_soc_v"),
    ("Misc", "vddcr_misc_v"),
    ("VDDP", "cldo_vddp_v"),
    ("VDDG IOD", "cldo_vddg_iod_v"),
    ("VDDG CCD", "cldo_vddg_ccd_v"),
)


def _telemetry(tele: dict, error: object, flags: dict) -> dict[str, Section]:
    if not tele:
        gone = _missing_note(error)
        return {k: Section(k, note=gone) for k in ("Limits (now / limit)", "Temperatures", "Memory clocks", "Voltages")}
    apu = [r for r in _APU_LIMITS if any(f"{r[1]}_{part}{r[2]}" in tele for part in ("value", "limit"))]
    limits = tuple((label, _pair(tele, name, unit)) for label, name, unit in (*_LIMITS, *apu))
    ccds = sorted(_dict(tele.get("ccd_temps_c")).items(), key=lambda kv: (len(kv[0]), kv[0]))
    temps = tuple((f"CCD {n}", _value(v, " C", 1)) for n, v in ccds)
    clocks = tuple((label, _value(tele.get(key), " MHz")) for label, key in _CLOCKS)
    volts = tuple((label, _value(tele.get(key), " V", 3)) for label, key in _VOLTAGES)
    return {
        "Limits (now / limit)": Section("Limits (now / limit)", limits),
        "Temperatures": Section("Temperatures", temps, note="" if temps else _missing_note(None)),
        "Memory clocks": Section("Memory clocks", (*clocks, ("EXPO in use", _yes_no(flags.get("expo_active"))))),
        "Voltages": Section("Voltages", volts),
    }


def _ranking(scores: object) -> str:
    """The preferred cores, fastest first."""
    pairs = [s for s in _list(scores) if isinstance(s, list) and len(s) == 2 and all(map(_is_int, s))]
    return ", ".join(str(core) for core, _ in sorted(pairs, key=lambda s: s[1])) or MISSING


def _boost(pbo: dict, error: object) -> tuple[Section, Section]:
    if not pbo:
        gone = _missing_note(error)
        return Section("Boost", note=gone), Section("Factory limits", note=gone)
    fused, flags = _dict(pbo.get("fused")), _dict(pbo.get("flags"))
    boost = (
        ("Scalar", _value(pbo.get("scalar"), "x", 1)),
        ("Fmax", _value(pbo.get("fmax_mhz"), " MHz")),
        ("Overclocking allowed", _yes_no(flags.get("overclockable"))),
        ("LN2 mode", _yes_no(flags.get("ln2_mode"))),
        ("Fastest cores first", _ranking(pbo.get("core_perf_scores"))),
    )
    return Section("Boost", boost), Section(
        "Factory limits", tuple((label, _value(fused.get(key), unit)) for label, key, unit in _FUSED)
    )


CORES_PER_ROW = 8


def _curve_optimizer(co: dict, error: object) -> Section:
    title = "Curve Optimizer"
    cores = [c for c in _list(co.get("cores")) if isinstance(c, dict) and _is_int(c.get("core_index"))]
    if not co or (not cores and not _is_int(co.get("igpu"))):
        return Section(title, note=_missing_note(error))
    rows = []
    for core in sorted(cores, key=lambda c: c["core_index"]):
        rows.append((f"Core {core['core_index']}", f"{core['margin']}" if _is_int(core.get("margin")) else MISSING))
    rows.append(("iGPU", f"{co['igpu']}" if _is_int(co.get("igpu")) else MISSING))
    return Section(title, tuple(rows), per_line=CORES_PER_ROW)


def _curve_shaper(shaper: dict, error: object) -> Section:
    title = "Curve Shaper"
    if not shaper:
        return Section(title, note=_missing_note(error))
    cells = []
    for tier in SHAPER_TIERS:
        margins = _dict(shaper.get(tier))
        cells.append(tuple(f"{margins[b]}" if _is_int(margins.get(b)) else MISSING for b in SHAPER_BANDS))
    heads = tuple(f"{b.capitalize()} temp" for b in SHAPER_BANDS)
    return Section(title, table=(heads, tuple(f"{t.capitalize()} clock" for t in SHAPER_TIERS), tuple(cells)))


def figures(data: dict) -> Figures:
    """The answer of ``zensmu status --json`` as sections, in the order the page shows them."""
    tele, pbo = _dict(data.get("telemetry")), _dict(data.get("pbo"))
    live = _telemetry(tele, data.get("telemetry_error"), _dict(pbo.get("flags")))
    boost, factory = _boost(pbo, data.get("pbo_error"))
    tripped = data.get("guard_tripped")
    guard = {True: "tripped: nothing is set at boot", False: "clear"}[tripped] if isinstance(tripped, bool) else MISSING
    limits = {name + unit: tele.get(f"{name}_limit{unit}") for _, name, unit in _LIMITS}
    return Figures(
        (
            live["Limits (now / limit)"],
            factory,
            boost,
            live["Temperatures"],
            live["Memory clocks"],
            live["Voltages"],
            _curve_optimizer(_dict(data.get("co")), data.get("co_error")),
            _curve_shaper(_dict(data.get("curve_shaper")), data.get("curve_shaper_error")),
            Section("ZenSMU at boot", (("Crash guard", guard),)),
        ),
        parse_pbo({"active_limits": limits, "status": pbo}) or PboInfo(),
    )
