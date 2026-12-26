"""iGPU Curve Optimizer search: step down, soak, back off, confirm.

A wrong iGPU value hangs the graphics chip, and the desktop with it, so the
search is deliberately small and careful:

* it starts at 0 (or a chosen start), moves in small steps (default 2) and
  never goes below -15 (a value below that needs an explicit advanced
  override that only a config file can set);
* each value gets a soak under GPU load; the best value then gets a long
  confirm under a mixed load. A failure backs off 2 from the failed value
  (toward 0) and confirms there;
* the value is resident ONLY while a slot runs. Every slot end, failure,
  pause, stop, error and exit writes 0 again; nothing here ever writes a
  value at boot;
* the value is journaled in the state file BEFORE it is written, so a reboot,
  a desktop crash or a GPU reset the kernel survived is attributed to it on
  the next resume.

State lives in one JSON file beside the background service's other state,
written atomically. The tuner runs blocking in the caller's thread (CLI,
background service, or a worker thread in the window); the caller holds the
one-tuner lock so CPU and iGPU tuning never run at the same time.
"""

from __future__ import annotations

import contextlib
import json
import logging
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.engine import gpu_monitor as gm
from corecycler.engine.backends import gpu_load as gl
from corecycler.engine.execution import SleepWatch
from corecycler.tuner.session_limits import POWER, LimitsBefore

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

STATE_NAME = "igpu-tune.json"
HARD_FLOOR = -15  # -17 hung the GPU on the owner's machine
ABSOLUTE_FLOOR = -30  # even with the advanced override
BACKOFF = 2
MAX_CRASH_STREAK = 3
LOAD_EXIT_GRACE_S = 3.0
FINAL_SCAN_DELAY_S = 2.0
QUIET_S, QUIET_LOOKS = 5.0, 6  # before the next test the log is quiet for this long; looks before giving up
_LOG_KEEP = 300

RUNNING, PAUSED, STOPPED, COMPLETED, FAILED = "running", "paused", "stopped", "completed", "failed"
RESUMABLE = (RUNNING, PAUSED, STOPPED)
SEARCH, CONFIRM, DONE = "search", "confirm", "done"
SOAK = "soak"
PASS, FAIL, PAUSE, STOP = "pass", "fail", "pause", "stop"


# --- config ------------------------------------------------------------------------


@dataclass
class IgpuTuneConfig:
    start: int = 0
    step: int = 2
    floor: int = HARD_FLOOR
    soak_min: float = 5.0
    confirm_min: float = 20.0
    temp_limit_c: float = gm.DEFAULT_TEMP_LIMIT_C
    load: str = gl.AUTO
    llama_model: str = ""
    allow_below_hard_floor: bool = False  # advanced; never offered in the window
    # iGPU maximum clock for the whole session; 0 keeps the one in force at the start.
    session_igpu_mhz: int = 0
    # Each slot's load time is split across these percentages of the session clock.
    clock_steps: list[int] = field(default_factory=lambda: [100])
    # STAPM, Slow, Fast watts for the session; empty keeps the limits in force.
    session_power_w: list[int] = field(default_factory=list)

    def validate(self) -> list[str]:
        from corecycler.power.limits_ranges import IGPU_MAX_MHZ, IGPU_MIN_MHZ, WATTS_MAX, WATTS_MIN

        errors = []
        for name in ("start", "step", "floor", "session_igpu_mhz"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int):
                errors.append(f"{name} must be a whole number")
        if errors:
            return errors
        if self.session_igpu_mhz and not IGPU_MIN_MHZ <= self.session_igpu_mhz <= IGPU_MAX_MHZ:
            errors.append(f"the session iGPU clock must be 0 (keep) or {IGPU_MIN_MHZ}-{IGPU_MAX_MHZ} MHz")
        steps = self.clock_steps
        if (
            not isinstance(steps, list)
            or not steps
            or not all(isinstance(p, int) and not isinstance(p, bool) and 10 <= p <= 100 for p in steps)
        ):
            errors.append("clock steps must be whole percentages 10-100")
        elif len(steps) > 8:
            errors.append("clock steps allow at most 8 steps")
        elif isinstance(self.soak_min, (int, float)) and self.soak_min * 60 / len(steps) < 10:
            errors.append("the soak is too short for the clock steps (needs 10 s or more per step)")
        watts = self.session_power_w
        if not isinstance(watts, list) or (
            watts
            and (
                len(watts) != 3
                or not all(
                    isinstance(w, int) and not isinstance(w, bool) and WATTS_MIN <= w <= WATTS_MAX for w in watts
                )
            )
        ):
            errors.append(f"session power limits must be empty or three whole watts {WATTS_MIN}-{WATTS_MAX}")
        lowest = ABSOLUTE_FLOOR if self.allow_below_hard_floor else HARD_FLOOR
        if not 1 <= self.step <= 5:
            errors.append("step must be 1-5")
        if not lowest <= self.floor <= -1:
            errors.append(f"floor must be between {lowest} and -1")
        if not self.floor <= self.start <= 0:
            errors.append("start must be between the floor and 0")
        if not 0.5 <= self.soak_min <= 240:
            errors.append("soak must be 0.5-240 minutes")
        if not 1 <= self.confirm_min <= 600:
            errors.append("confirm must be 1-600 minutes")
        if not 50 <= self.temp_limit_c <= 105:
            errors.append("temperature limit must be 50-105 °C")
        if self.load not in gl.LOADS:
            errors.append(f"load must be one of {', '.join(gl.LOADS)}")
        return errors

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_dict(cls, data: dict) -> IgpuTuneConfig:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})

    @classmethod
    def from_json(cls, text: str) -> IgpuTuneConfig:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("iGPU tuning config is not an object")
        return cls.from_dict(data)


# --- state ---------------------------------------------------------------------------


@dataclass
class IgpuState:
    config: IgpuTuneConfig
    status: str = RUNNING
    phase: str = SEARCH
    next_value: int = 0
    best: int | None = None  # most aggressive value that passed a soak
    fail_bound: int | None = None  # least aggressive value that failed
    inflight: dict | None = None  # the write-ahead journal: value resident right now
    not_at_zero: str = ""  # the boot in which a run could not set the iGPU back to 0
    interrupted: dict | None = None  # the slot a stop/pause cut short (a panic counts it failed)
    tests: list[dict] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    note: str = ""
    resumes: int = 0
    crash_streak: int = 0
    igpu_cap_mhz: int | None = None  # the session's clock cap (None = automatic)
    # The cap in force before a run set the session's: {"mhz": int | None, "boot_id": str}.
    # Written before the clock changes and cleared once it is put back, so a
    # crash leaves it here for the next run to restore.
    clock_before: dict | None = None
    result_value: int | None = None
    result_id: str | None = None
    proven_igpu_mhz: int | None = None
    created: float = 0.0
    updated: float = 0.0

    def to_dict(self) -> dict:
        d = asdict(self)
        d["version"] = 1
        return d

    @classmethod
    def from_dict(cls, data: dict) -> IgpuState:
        known = {f.name for f in fields(cls)}
        raw = {k: v for k, v in data.items() if k in known}
        raw["config"] = IgpuTuneConfig.from_dict(raw.get("config") or {})
        return cls(**raw)


def state_path() -> Path:
    from corecycler import service as svc

    return svc.state_dir() / STATE_NAME


def load_state(path: Path | None = None) -> IgpuState | None:
    path = path or state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("iGPU tuning state unreadable (%s): %s", path, e)
        return None
    if not isinstance(data, dict):
        return None
    try:
        return IgpuState.from_dict(data)
    except (TypeError, ValueError) as e:
        log.warning("iGPU tuning state malformed (%s): %s", path, e)
        return None


def save_state(state: IgpuState, path: Path | None = None) -> None:
    from corecycler.config.paths import atomic_write, mkdir_for_user

    path = path or state_path()
    mkdir_for_user(path.parent)
    state.updated = time.time()
    atomic_write(path, json.dumps(state.to_dict(), indent=1))


def left_dealt_with(value: int, path: Path | None = None) -> None:
    """The iGPU was set to ``value`` on purpose: what a run left there is gone, so the next
    start does not set 0 over it. A test that crashed still counts as failed on Resume."""
    limits = LimitsBefore("igpu")
    if value == 0:
        limits.igpu_left(True)
    elif (limits.load() or {}).get("igpu_at_zero") is False:
        limits.igpu_left(None)  # nothing to reset, and the limits stay until the iGPU is at 0
    st = load_state(path)
    if st is None or not (st.not_at_zero or st.inflight):
        return
    st.not_at_zero = ""
    if st.inflight:
        st.inflight["reset"] = True
    try:
        save_state(st, path)
    except OSError as e:
        log.warning("iGPU tuning state not saved: %s", e)


def left_off_zero(st: IgpuState | None, boot: str) -> bool:
    """A run of this boot may have left a tested value applied."""
    if st is None:
        return False
    inf = st.inflight or {}
    return st.not_at_zero == boot or (inf.get("boot_id") == boot and not inf.get("reset"))


def new_session(
    config: IgpuTuneConfig,
    path: Path | None = None,
    read_cap: Callable[[], int | None] | None = None,
    boot: Callable[[], str] | None = None,
) -> IgpuState:
    """A fresh search. An earlier state file is kept under a new name, never replaced.

    The session clock is the chosen one, else the cap in force now (None =
    automatic). A clock an earlier session left to restore in this boot is
    carried over, so the new session's end still puts the user's own back."""
    errors = config.validate()
    if errors:
        raise ValueError("; ".join(errors))
    path = path or state_path()
    before = None
    this_boot = (boot or boot_id)()
    old = load_state(path) if path.exists() else None
    if old is not None and old.clock_before and old.clock_before.get("boot_id") == this_boot:
        before = old.clock_before
    if path.exists():
        n = 1
        while (keep := path.with_name(f"{path.stem}-{n}{path.suffix}")).exists():
            n += 1
        path.replace(keep)
    now = time.time()
    cap = config.session_igpu_mhz or (read_cap or _read_cap)()
    st = IgpuState(config=config, next_value=config.start, igpu_cap_mhz=cap, clock_before=before, created=now)
    st.not_at_zero = this_boot if left_off_zero(old, this_boot) else ""  # this session may never get to run
    save_state(st, path)
    return st


def newer_than(state: IgpuState, iso_ts: str | None) -> bool:
    """True when the iGPU session was active after the given ISO timestamp."""
    if not iso_ts:
        return True
    from datetime import datetime

    try:
        return state.updated >= datetime.fromisoformat(iso_ts).timestamp()
    except ValueError:
        return True


# --- the search, as pure transitions ------------------------------------------------------


def put_clock_back(st: IgpuState, boot: str, set_cap=None, reset_cap=None) -> str:
    """After a run of this boot that ended without cleaning up: the iGPU clock
    from before it. A line saying what happened, '' when there was nothing to do."""
    rec = st.clock_before
    if rec is None or rec.get("boot_id") != boot:
        return ""
    mhz = rec.get("mhz")
    if isinstance(mhz, bool) or not (mhz is None or isinstance(mhz, int)):
        mhz = None
    ok, msg = (reset_cap or _reset_cap)() if mhz is None else (set_cap or _set_cap)(mhz)
    if not ok:
        return f"Could not put the iGPU max clock back to {_clock_text(mhz)}: {msg}"
    st.clock_before = None
    note = _hold_recheck(False) if rec.get("recheck") else None
    return f"iGPU max clock back to {_clock_text(mhz)}" + (f". {note}" if note else "")


def _hold_recheck(hold: bool) -> str | None:
    """Pause the timed re-check of the iGPU clock, or let it go on. Why it did not work, else None."""
    from corecycler.power import igpu_boot

    return igpu_boot.follow(True, None, trying=True) if hold else igpu_boot.follow(False, None)


def _recheck_on() -> bool:
    from corecycler.power import igpu_boot

    boot = igpu_boot.IgpuBoot().status()
    return boot.enabled and bool(boot.check_minutes) and not boot.paused


def clock_dealt_with(path: Path | None = None) -> None:
    """Panic set the iGPU clock to automatic: nothing older goes back later."""
    st = load_state(path)
    if st is not None and st.clock_before is not None:
        st.clock_before = None
        save_state(st, path)


def advance_pass(st: IgpuState, value: int) -> None:
    cfg = st.config
    if st.phase == CONFIRM:
        st.status, st.phase, st.result_value = COMPLETED, DONE, value
        st.note = f"Confirmed iGPU CO {value}."
        return
    st.best = value
    if value > cfg.floor:
        st.next_value = max(value - cfg.step, cfg.floor)
        return
    _to_confirm(st, value)


def advance_fail(st: IgpuState, value: int) -> None:
    st.fail_bound = value if st.fail_bound is None else max(st.fail_bound, value)
    if value >= 0:
        st.status, st.phase = FAILED, DONE
        st.note = "The iGPU failed at 0 (stock): this is not an undervolt problem. Check the load tool and the GPU."
        return
    _to_confirm(st, min(0, value + BACKOFF))


def _to_confirm(st: IgpuState, value: int) -> None:
    if value >= 0:
        st.status, st.phase, st.result_value = COMPLETED, DONE, None
        st.note = "No stable iGPU undervolt found; 0 stays."
        return
    st.phase, st.next_value = CONFIRM, value


def tests_summary(st: IgpuState) -> str:
    cfg = st.config
    parts = []
    passed = [t["value"] for t in st.tests if t.get("kind") == SOAK and t.get("verdict") == PASS]
    if passed:
        parts.append(f"soak {cfg.soak_min:g} min passed at {', '.join(str(v) for v in passed)}")
    for t in st.tests:
        if t.get("verdict") == FAIL:
            parts.append(f"{t['kind']} failed at {t['value']} ({t.get('reason', '')[:80]})")
    for t in st.tests:
        if t.get("kind") == CONFIRM and t.get("verdict") == PASS:
            parts.append(f"confirmed {t['value']} for {cfg.confirm_min:g} min mixed load")
    steps = cfg.clock_steps if isinstance(cfg.clock_steps, list) else [100]
    clocks = f", clock steps {'/'.join(str(p) for p in steps)}%" if steps != [100] else ""
    return f"iGPU CO, load {cfg.load}{clocks}: " + "; ".join(parts)


# --- hardware helpers ------------------------------------------------------------------


def _read_cap() -> int | None:
    from corecycler.tuner.session_limits import read_igpu_cap

    return read_igpu_cap()


def _card_max() -> int | None:
    from corecycler.power.igpu_clock import IgpuClock

    st = IgpuClock().read()
    return st.range_max if st is not None else None


def _set_cap(mhz: int) -> tuple[bool, str]:
    from corecycler.power.igpu_clock import IgpuClock

    return IgpuClock().set_max(mhz)


def _reset_cap() -> tuple[bool, str]:
    from corecycler.power.igpu_clock import IgpuClock

    return IgpuClock().reset()


def _clock_text(mhz: int | None) -> str:
    return "automatic" if mhz is None else f"{mhz} MHz"


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def own_card() -> gl.Card | None:
    """The processor's own graphics as the load and the kernel log name it."""
    from corecycler.power import igpu_clock

    dev = igpu_clock.IgpuClock().sure_device()
    if dev is None:
        return None
    try:
        vendor, device = ((dev / n).read_text().strip().removeprefix("0x") for n in ("vendor", "device"))
    except OSError as e:
        log.warning("graphics card ids not read: %s", e)
        return None
    return gl.Card(dev.resolve().name, vendor, device)


def _shared_driver(card: gl.Card) -> bool:
    """Another card uses amdgpu too, so a kernel line that names no card may be about that one."""
    from corecycler.power import igpu_clock

    devices = {(c / "device").resolve() for c in igpu_clock._DRM.glob("card[0-9]*") if "-" not in c.name}
    return any(d.name != card.pci and (d / "driver").resolve().name == "amdgpu" for d in devices)


def draws_desktop() -> bool:
    """The processor's own graphics have a screen, or were the first card at boot."""
    from corecycler.power import igpu_clock

    dev = igpu_clock.IgpuClock().sure_device()
    if dev is None:
        return False
    with contextlib.suppress(OSError):
        if (dev / "boot_vga").read_text().strip() == "1":
            return True
    for socket in igpu_clock._DRM.glob("card[0-9]*-*"):
        with contextlib.suppress(OSError):
            if (socket / "device/device").resolve() == dev.resolve() and (
                socket / "status"
            ).read_text().strip() == "connected":
                return True
    return False


DESKTOP_WARNING = (
    "These graphics also draw your desktop. A value that fails can freeze the screen or end the whole "
    "session, ZenWatt included, and unsaved work is lost. ZenWatt then sets the iGPU back to 0 from the "
    "background. If the screen stays frozen, restart the PC: that resets it too."
)


def _graphics_count() -> int:
    from corecycler.power import igpu_clock

    return len({(d / "device").resolve() for d in igpu_clock._DRM.glob("renderD*")})


def card_problem() -> str:
    """Why it could not be proven that the load ran on the right card, or ""."""
    from corecycler.power import igpu_clock

    if own_card() is not None:
        return ""
    if _graphics_count() < 2:
        if igpu_clock.IgpuClock().device() is None:
            return "the processor's own graphics were not found"
        return "the system does not say whether this PC's graphics are the processor's own or a separate card"
    return "this PC has several graphics cards, and it cannot be told which graphics are the processor's own"


def scan_own(since_epoch: float, after: float | None = None):
    """gpu_monitor.scan_since without another card's errors."""
    card = own_card()
    return gm.scan_since(
        since_epoch,
        after=after,
        card=card.pci if card else None,
        shared=card is not None and _shared_driver(card),
    )


def _early_text(w: gm.GpuWarning) -> str:
    return f"The kernel reported a graphics error before the value was set ({w.text()}). Nothing was tested."


def load_without_window(st: IgpuState, which=None) -> str:
    """A saved run can ask for a vkmark that needs a window over the desktop: it goes on with glmark2
    where that is installed. What to say about it, '' when nothing changed."""
    which = which or shutil.which
    if st.config.load != gl.VKMARK or gl.tool_problems(which)[gl.VKMARK] != gl.NEEDS_HEADLESS:
        return ""
    if gl.GLMARK2 not in gl.find_tools(which):
        return ""
    st.config.load = gl.GLMARK2
    return "This vkmark cannot run without a window, so the tests go on with glmark2."


def preflight(config: IgpuTuneConfig, zen=None, which=None, source_picker=None) -> list[str]:
    """What stops iGPU tuning on this machine; empty when it can run."""
    from corecycler.power import zensmu as zs

    problems = list(config.validate())
    zen = zen or zs.ZenSmu()
    if not zen.available():
        problems.append("zensmu is not installed (it writes the iGPU Curve Optimizer)")
    elif "igpu_co" not in zen.capabilities():
        problems.append("zensmu reports no iGPU Curve Optimizer support on this machine")
    tools = gl.find_tools(which or shutil.which, llama_model=config.llama_model)
    if gl.pick_tool(config.load, tools) is None:
        if config.load == gl.AUTO:
            why = gl.tool_problems(which or shutil.which, llama_model=config.llama_model).get(gl.AUTO)
            if why in ("", gl.NOT_INSTALLED):
                problems.append("no GPU load tool found (install vkmark or glmark2)")
            else:
                problems.append(f"no GPU load tool can run: vkmark {why} (install glmark2)")
        else:
            why = gl.tool_problems(which or shutil.which, llama_model=config.llama_model).get(config.load)
            more = "; install glmark2" if why == gl.NEEDS_HEADLESS else ""
            problems.append(f"the load {config.load!r} is not available" + (f" ({why}{more})" if why else ""))
    if (source_picker or gm.pick_source)() is None:
        problems.append("the kernel log cannot be read, so GPU failures could not be seen (run as root)")
    if wrong := card_problem():
        problems.append(wrong)
    return problems


def default_factories(config: IgpuTuneConfig):
    """(load_factory, monitor_factory) on the real tools, kernel log and hwmon."""
    from corecycler.power.igpu_clock import IgpuClock

    tool = gl.pick_tool(config.load, gl.find_tools(llama_model=config.llama_model))
    if tool is None:
        raise RuntimeError("no GPU load tool available")
    card = own_card()
    if card is None:  # never a load whose card is not checked
        raise RuntimeError(card_problem() or "the processor's own graphics could not be read; try again")
    device, shared = IgpuClock().sure_device(), _shared_driver(card)

    def load_factory(mixed: bool):
        return gl.GpuLoad(tool.argv, mixed=mixed, card=card)

    def monitor_factory(on_warning, temp_limit_c: float):
        source = gm.pick_source()
        if source is None:
            raise RuntimeError("the kernel log cannot be read")
        return gm.GpuMonitor(
            on_warning,
            source=source,
            temp_reader=lambda: gm.read_gpu_temp(device),
            temp_limit_c=temp_limit_c,
            card=card.pci,
            shared=shared,
        )

    return load_factory, monitor_factory


SLEPT = (
    "The PC slept, which puts the iGPU Curve Optimizer, clock and power limits back to their defaults. "
    "Paused; Resume sets them again and repeats the test."
)


# --- the tuner --------------------------------------------------------------------------


@dataclass(frozen=True)
class SlotOutcome:
    verdict: str  # PASS | FAIL | PAUSE | STOP
    reason: str = ""
    seconds: float = 0.0


def _unclear_text(w: gm.GpuWarning) -> str:
    return (
        f"The kernel reported a graphics error without saying which graphics card it was ({w.text()}). "
        "This PC has more than one, so the value counts neither as failed nor as passed. Paused; close "
        "programs that use the other card, then Resume."
    )


class IgpuTuner:
    def __init__(
        self,
        state: IgpuState,
        *,
        zen,
        load_factory: Callable[[bool], object],
        monitor_factory: Callable[[Callable, float], object],
        path: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        boot_id: Callable[[], str] = boot_id,
        scan: Callable[..., object] = scan_own,
        mark: Callable[[], float | None] = gm.log_mark,
        read_cap: Callable[[], int | None] = _read_cap,
        set_cap: Callable[[int], tuple[bool, str]] = _set_cap,
        reset_cap: Callable[[], tuple[bool, str]] = _reset_cap,
        card_max: Callable[[], int | None] = _card_max,
        apply_power: Callable[[list[int]], tuple[bool, list[str]]] | None = None,
        limits_before: LimitsBefore | None = None,
        results_base: Path | None = None,
        on_log: Callable[[str], None] | None = None,
        pause_requested: Callable[[], bool] | None = None,
        sleep_watch: SleepWatch | None = None,
        guard: Callable[[], object] | None = None,
    ) -> None:
        self.state = state
        self._sleep_watch = sleep_watch or SleepWatch()
        self._zen = zen
        self._start_guard = guard  # sets 0 when this process is killed (igpu_guard)
        self._load_factory = load_factory
        self._monitor_factory = monitor_factory
        self._path = path
        self._clock = clock
        self._wall = wall
        self._sleep = sleep
        self._boot_id = boot_id
        self._scan = scan
        self._mark = mark
        self._read_cap = read_cap
        self._set_cap = set_cap
        self._reset_cap = reset_cap
        self._card_max = card_max
        self._apply_power = apply_power or self._power_via_zen
        self._limits_before = limits_before or LimitsBefore("igpu", zen=zen)
        self._results_base = results_base
        self._on_log = on_log
        self._pause_poll = pause_requested or (lambda: False)
        self._ask = True
        self._clock_is_panics = False
        self._stop_req = threading.Event()
        self._pause_req = threading.Event()
        self._zero_error = ""
        self._clock_error = ""
        self.progress: dict = {}

    # --- control (any thread) ---

    def request_stop(self, *, ask: bool = True) -> None:
        """``ask`` False: no password prompt at the end (the window is closing, or Panic)."""
        self._ask = self._ask and ask
        self._stop_req.set()

    def leave_clock_to_panic(self) -> None:
        """Panic sets the clock to automatic and keeps the re-check paused: this run puts neither back."""
        self._clock_is_panics = True

    def request_pause(self) -> None:
        self._pause_req.set()

    def _interrupt(self) -> str | None:
        if self._stop_req.is_set():
            return STOP
        if self._pause_req.is_set() or self._pause_poll():
            self._pause_req.set()
            return PAUSE
        return None

    # --- run ---

    def run(self) -> str:
        """Run until the session completes, fails, pauses or stops. Returns the status."""
        st = self.state
        self._sleep_watch.reset()
        journal = None
        guard = None
        try:
            if self._start_guard is not None:
                try:
                    guard = self._start_guard()
                except OSError as e:
                    self._log(f"The helper that sets the iGPU back to 0 when ZenWatt is killed did not start: {e}")
            if not self._write_zero("before the session"):
                journal = st.inflight  # not looked at yet: it still counts as failed at the next Resume
                st.status = PAUSED
                st.note = f"Could not set the iGPU Curve Optimizer to 0 first: {self._zero_error}"
                return st.status
            st.interrupted = None
            if st.inflight:
                self._recover()
            elif st.status in RESUMABLE:
                st.status = RUNNING
            if st.status == RUNNING:
                st.note = ""
                self._enter_session()
            self._save()
            while st.status == RUNNING:
                why = self._interrupt()
                if why is not None:
                    self._halt(why, "")
                    break
                if self._sleep_watch.slept():  # the session's own limits are gone too
                    self._halt(PAUSE, SLEPT)
                    break
                self._one_slot()
        except Exception as e:
            log.exception("iGPU tuning stopped by an error")
            if st.status == RUNNING:
                st.status, st.note = PAUSED, f"Stopped by an error: {e}"
        finally:
            # Whatever happened, the iGPU leaves this run at 0 and its clock goes back.
            zero = self._write_zero("at the end of the run")
            if not zero and st.status == RUNNING:
                st.status = PAUSED
            st.inflight = journal
            st.not_at_zero = "" if zero else self._boot_id()
            if not zero and self._zero_error not in st.note:
                note = st.note.replace("; the iGPU is back at 0", "")
                st.note = f"{note} The iGPU could not be set back to 0 ({self._zero_error}). Use Panic.".strip()
            self._leave_clock()
            self._leave_power(zero)
            try:
                self._save()
            except OSError as e:
                log.exception("iGPU tuning state not saved")
                st.note = (f"{st.note} " if st.note else "") + (
                    f"The state could not be saved ({e}), so the last test may count as failed on Resume."
                )
            try:
                self._log(f"iGPU tuning {st.status}" + (f": {st.note}" if st.note else ""))
            finally:
                if guard is not None:
                    guard.done()
        return st.status

    def _one_slot(self) -> None:
        st, cfg = self.state, self.state.config
        value = st.next_value
        kind = CONFIRM if st.phase == CONFIRM else SOAK
        minutes = cfg.confirm_min if kind == CONFIRM else cfg.soak_min
        out = self.run_slot(value, kind, minutes * 60)
        st.inflight = None
        if out.verdict in (PASS, FAIL):
            st.tests.append(
                {
                    "value": value,
                    "kind": kind,
                    "verdict": out.verdict,
                    "reason": out.reason,
                    "seconds": round(out.seconds),
                }
            )
        if out.verdict == PASS:
            st.crash_streak = 0
            self._log(f"{kind} at {value} passed ({out.seconds / 60:.1f} min)")
            advance_pass(st, value)
        elif out.verdict == FAIL:
            self._log(f"{kind} at {value} FAILED: {out.reason}")
            advance_fail(st, value)
        else:
            st.interrupted = {"value": value, "kind": kind, "at": self._wall()}
            self._halt(out.verdict, out.reason)
        if self._zero_error and st.status == RUNNING:
            st.status = PAUSED
            st.note = f"Could not set the iGPU Curve Optimizer back to 0 ({self._zero_error}). Use Panic."
        if st.status == COMPLETED:
            self._try_store_result()
        self._save()

    def _halt(self, why: str, reason: str) -> None:
        st = self.state
        if why == STOP:
            st.status, st.note = STOPPED, reason or "Stopped; the iGPU is back at 0."
        else:
            st.status, st.note = PAUSED, reason or "Paused; the iGPU is back at 0."

    # --- one slot ---

    def run_slot(self, value: int, kind: str, seconds: float) -> SlotOutcome:
        st = self.state
        started_wall = self._wall()
        mark = self._quiet_log(started_wall)
        if mark is None:
            return SlotOutcome(
                PAUSE,
                "The kernel log cannot be read, or the GPU still reports errors with the iGPU back at 0. "
                "Nothing was tested; look at the log, then Resume.",
            )
        # A GPU reset puts the clock back to automatic: never test at another clock than the session's.
        ok, msg = self._apply_clock(st.igpu_cap_mhz)
        if not ok:
            return SlotOutcome(PAUSE, f"The session's iGPU clock ({_clock_text(st.igpu_cap_mhz)}) is not set: {msg}")
        if msg:
            self._log(f"Session iGPU max clock set again: {_clock_text(st.igpu_cap_mhz)}")
        self._log(f"{kind} at iGPU CO {value} for {seconds / 60:g} min")
        tripped = threading.Event()
        hits: list[gm.GpuWarning] = []
        holder: dict = {}

        def on_warning(w: gm.GpuWarning) -> None:
            hits.append(w)
            try:
                load = holder.get("load")
                if load is not None:
                    load.stop(wait=False)
            finally:
                self._write_zero(f"after: {w.label}")
                tripped.set()

        steps = self._step_clocks()
        if isinstance(steps, str):
            return SlotOutcome(PAUSE, steps)
        stepped = len(steps) > 1
        monitor = self._monitor_factory(on_warning, st.config.temp_limit_c)
        load = None
        start = self._clock()
        interrupted = None
        try:
            if stepped:
                bad = self._clock_step(0, steps)
                if bad:
                    return SlotOutcome(PAUSE, bad)
            monitor.start()
            # The watch sees lines from its start on; an older one is not this value's fault either.
            before, mark = mark, self._mark()
            early = self._scan(started_wall, after=before)
            if mark is None or early is False:
                return SlotOutcome(PAUSE, "The kernel log cannot be read. Nothing was tested.")
            if early:
                return SlotOutcome(PAUSE, _early_text(early))
            # On record right BEFORE the value is written, not earlier: a crash until here says nothing about it.
            st.inflight = {
                "value": value,
                "kind": kind,
                "started": started_wall,
                "boot_id": self._boot_id(),
                "mark": mark,
            }
            self._save()
            if tripped.is_set():  # the iGPU was just set to 0 for a reason
                if hits[0].kind in (gm.KERNEL, gm.UNCLEAR):
                    return SlotOutcome(PAUSE, _early_text(hits[0]))
                return self._verdict(hits, None, None, started_wall, mark, 0.0)
            ok, msg = self._zen.run_write(co_args(value))
            if not ok:
                return SlotOutcome(PAUSE, f"iGPU CO {value} could not be written: {msg}")
            if not tripped.is_set():
                load = self._load_factory(kind == CONFIRM)
                holder["load"] = load
                load.start()
                if tripped.is_set():
                    load.stop(wait=False)
                part = seconds / len(steps)
                deadline = start + seconds
                for i in range(len(steps)):
                    if tripped.is_set() or interrupted is not None or load.done.is_set():
                        break
                    if i:
                        bad = self._clock_step(i, steps)
                        if bad:
                            interrupted = PAUSE
                            self._clock_error = bad
                            break
                    step_end = start + part * (i + 1) if i < len(steps) - 1 else deadline
                    while not tripped.is_set():
                        if load.done.is_set():
                            tripped.wait(LOAD_EXIT_GRACE_S)
                            break
                        interrupted = self._interrupt()
                        if interrupted is not None:
                            break
                        if self._sleep_watch.slept():
                            interrupted = PAUSE
                            break
                        now = self._clock()
                        left = step_end - now
                        if left <= 0:
                            break
                        self.progress = {
                            "value": value,
                            "kind": kind,
                            "left_s": deadline - now,
                            "temp_c": getattr(monitor, "last_temp", None),
                            **({"step": f"{i + 1}/{len(steps)}", "clock_mhz": steps[i][1]} if stepped else {}),
                        }
                        tripped.wait(min(1.0, left))
        finally:
            if load is not None:
                load.stop()
            monitor.stop()
            self._write_zero("at the slot end")
            if stepped:
                self._back_to_session_clock()
            self.progress = {}
        took = self._clock() - start
        if self._clock_error and not hits:
            reason, self._clock_error = self._clock_error, ""
            return SlotOutcome(PAUSE, reason, took)
        return self._verdict(hits, interrupted, load, started_wall, mark, took)

    def _quiet_log(self, now: float) -> float | None:
        """Where the kernel log ends before a test starts. A GPU reset goes on
        logging for some seconds: after a failed test, wait until it is over, or
        its last lines would fail the next value too. None: unreadable or not over."""
        mark = self._mark()
        last = self.state.tests[-1] if self.state.tests else {}
        if last.get("verdict") != FAIL:
            return mark
        for _ in range(QUIET_LOOKS):
            if mark is None:
                return None
            self._sleep(QUIET_S)
            late = self._scan(now, after=mark)
            if late is None:
                return self._mark()
            mark = self._mark()
        return None

    def _verdict(self, hits, interrupted, load, started_wall: float, mark: float, took: float) -> SlotOutcome:
        # First: waking up can log lines that look like a GPU failure.
        if self._sleep_watch.slept() and interrupted != STOP:
            return SlotOutcome(PAUSE, SLEPT, took)
        if hits:
            w = hits[0]
            if w.kind == gm.UNCLEAR:
                self._sleep(FINAL_SCAN_DELAY_S)  # a card that fails goes on logging, with its name
                late = self._scan(started_wall, after=mark)
                if isinstance(late, gm.GpuWarning) and late.kind == gm.KERNEL:
                    return SlotOutcome(FAIL, late.text(), took)
                return self._unclear(w, load, took)
            if w.kind == gm.KERNEL:
                return SlotOutcome(FAIL, w.text(), took)
            if w.kind == gm.TEMPERATURE:
                return SlotOutcome(PAUSE, f"{w.label}. Paused; improve cooling or raise the limit, then Resume.", took)
            return SlotOutcome(PAUSE, f"GPU watch lost ({w.text()}). Paused; tuning never runs blind.", took)
        if interrupted is not None:
            return SlotOutcome(interrupted, "", took)
        self._sleep(FINAL_SCAN_DELAY_S)  # let late kernel lines reach the log
        late = self._scan(started_wall, after=mark)
        if self._sleep_watch.slept():
            return SlotOutcome(PAUSE, SLEPT, took)
        if isinstance(late, gm.GpuWarning):
            if late.kind == gm.UNCLEAR:
                return self._unclear(late, load, took)
            return SlotOutcome(FAIL, late.text(), took)
        if late is False:
            return SlotOutcome(
                PAUSE, "The kernel log could not be read after the test, so a GPU error could not be ruled out.", took
            )
        if load is not None:
            res = load.result()
            elsewhere = res.not_tested and not res.worked  # then a lost card was another one
            if load.done.is_set() and not res.ok and not (res.device_lost and elsewhere):
                if res.device_lost:
                    return SlotOutcome(FAIL, f"load lost the GPU (exit {res.exit_code}): {res.detail[-160:]}", took)
                return SlotOutcome(
                    PAUSE, f"The load tool exited with code {res.exit_code}: {res.detail[-200:] or 'no message'}", took
                )
            if res.not_tested:
                return SlotOutcome(PAUSE, f"{res.not_tested} Paused; the iGPU is back at 0.", took)
        return SlotOutcome(PASS, "", took)

    def _unclear(self, w: gm.GpuWarning, load, took: float) -> SlotOutcome:
        """The log does not say which card it was; the load may."""
        res = load.result() if load is not None else None
        if res is not None and res.device_lost and (res.worked or not res.not_tested):
            return SlotOutcome(FAIL, f"{w.text()}; the load lost the GPU", took)
        return SlotOutcome(PAUSE, _unclear_text(w), took)

    # --- recovery ---

    def _recover(self) -> None:
        """A slot was in flight when the last run ended without cleaning up:
        a reboot, a desktop/app crash, or a GPU reset. Count it as a failure
        at the journaled value."""
        st = self.state
        inf = st.inflight or {}
        value = inf.get("value")
        kind = inf.get("kind", SOAK)
        st.inflight = None
        if isinstance(value, bool) or not isinstance(value, int):
            self._log("The journal held no usable value; nothing attributed")
            st.status = RUNNING if st.status in RESUMABLE else st.status
            return
        if inf.get("boot_id") and inf.get("boot_id") != self._boot_id():
            reason = f"The machine restarted during the {kind} at {value} (crash or reboot)"
        else:
            mark = inf.get("mark")
            after = float(mark) if isinstance(mark, (int, float)) and not isinstance(mark, bool) else None
            hit = self._scan(float(inf.get("started") or 0), after=after)
            if isinstance(hit, gm.GpuWarning) and hit.kind == gm.KERNEL:
                reason = f"GPU reset the kernel survived: {hit.text()}"
            else:
                reason = f"The app or the desktop ended during the {kind} at {value}"
        st.tests.append({"value": value, "kind": kind, "verdict": FAIL, "reason": reason, "seconds": 0, "crash": True})
        st.crash_streak += 1
        self._log(f"{kind} at {value} FAILED: {reason}")
        st.status = RUNNING
        advance_fail(st, value)
        if st.status == COMPLETED:
            self._try_store_result()
        if st.status == RUNNING and st.crash_streak >= MAX_CRASH_STREAK:
            st.status = PAUSED
            st.note = f"{st.crash_streak} crashes in a row. Check the log, then Resume."

    # --- session clock and power ---

    def _enter_session(self) -> None:
        """Put the session's power limits and iGPU clock in force for this run.

        The cap in force now is recorded (and saved) before the clock changes,
        unless an earlier run of this boot left one to restore: that one is
        the user's own and stays. A failure pauses: tuning never runs under
        other conditions than the session's."""
        st = self.state
        cfg = st.config
        errors = cfg.validate()
        if errors:
            st.status, st.note = PAUSED, "The session's settings are not valid: " + "; ".join(errors)
            return
        if cfg.session_power_w:
            try:
                self._limits_before.remember(POWER)
                ok, lines = self._apply_power(list(cfg.session_power_w))
            except Exception as e:
                ok, lines = False, [f"Session power limits could not be set: {e}"]
            self._limits_before.in_force()
            for line in lines:
                self._log(line)
            if not ok:
                st.status, st.note = PAUSED, lines[-1] if lines else "Session power limits could not be set"
                return
        now = self._read_cap()
        boot = self._boot_id()
        rec = st.clock_before
        if rec is not None and rec.get("boot_id") != boot:
            self._log("The machine restarted since the last run; the iGPU clock in force now counts as your own")
            rec = None
        if rec is None:
            st.clock_before = {"mhz": now, "boot_id": boot}
            self._save()  # recorded BEFORE the clock changes
        if _recheck_on():  # it would set the boot profile's clock in the middle of a test
            st.clock_before["recheck"] = True  # ours to end, also after a crash
            self._save()
            why = _hold_recheck(True)
            if why:
                del st.clock_before["recheck"]
                st.status = PAUSED
                st.note = f"The timed re-check of the iGPU clock could not be paused, so nothing was tested. {why}"
                return
            self._log("The timed re-check of the iGPU clock is paused for this run")
        ok, msg = self._apply_clock(st.igpu_cap_mhz, now)
        if not ok:
            st.status = PAUSED
            st.note = f"The session's iGPU clock cap ({_clock_text(st.igpu_cap_mhz)}) could not be restored: {msg}"
            return
        if msg:
            self._log(f"Session iGPU max clock: {_clock_text(st.igpu_cap_mhz)} (was {_clock_text(now)})")
        steps = cfg.clock_steps
        if len(steps) > 1:
            self._log("Clock steps: " + ", ".join(f"{p}%" for p in steps) + " of the session clock in each test")

    def _apply_clock(self, mhz: int | None, now: int | None | object = ...) -> tuple[bool, str]:
        """Make ``mhz`` (None = automatic) the cap in force. (ok, message); the
        message is empty when nothing had to change."""
        if now is ...:
            now = self._read_cap()
        if now == mhz:
            return True, ""
        try:
            return self._reset_cap() if mhz is None else self._set_cap(mhz)
        except Exception as e:
            return False, str(e)

    def _leave_clock(self) -> None:
        """Put back the cap that was in force before the session set its own."""
        st = self.state
        rec = st.clock_before
        if rec is None:
            return
        if self._clock_is_panics or rec.get("boot_id") != self._boot_id():
            st.clock_before = None  # Panic sets it, or a restart already reset the clock
            return
        mhz = rec.get("mhz")
        if isinstance(mhz, bool) or not (mhz is None or isinstance(mhz, int)):
            mhz = None
        ok, msg = self._apply_clock(mhz)
        if ok:
            st.clock_before = None
            if msg:
                self._log(f"iGPU max clock back to {_clock_text(mhz)}")
            if rec.get("recheck") and (why := _hold_recheck(False)):
                self._log(why)
                st.note = f"{st.note} {why}. It stays paused until the next Apply.".strip()
            return
        self._log(f"Could not put the iGPU max clock back to {_clock_text(mhz)}: {msg}")
        if st.status == RUNNING:
            st.status = PAUSED
        st.note = (
            f"{st.note} " if st.note else ""
        ) + f"The iGPU clock from before the session ({_clock_text(mhz)}) could not be put back: {msg}"

    def _leave_power(self, at_zero: bool) -> None:
        """Put back the power limits from before the session, never while a tested value may be applied."""
        if self._limits_before.load() is None:
            return
        self._limits_before.igpu_left(at_zero)
        if at_zero:
            ok, lines = self._limits_before.put_back(ask=self._ask)
        else:
            ok, lines = False, ["The session's power limits stay set until the iGPU is back at 0."]
        for line in lines:
            self._log(line)
        if not ok:
            self.state.note = f"{self.state.note} {lines[-1]}".strip()

    def _session_max(self) -> int | None:
        st = self.state
        return st.igpu_cap_mhz if st.igpu_cap_mhz is not None else self._card_max()

    def _step_clocks(self) -> list[tuple[int, int | None]] | str:
        """(percent, cap) per clock step; cap None = the session's own clock.
        A message (str) when the steps cannot be worked out."""
        steps = self.state.config.clock_steps or [100]
        if len(steps) == 1 and steps[0] == 100:
            return [(100, None)]
        top = self._session_max()
        if top is None:
            return "The iGPU clock range could not be read, so the clock steps cannot be set. Paused."
        return [(p, None if p == 100 else round(top * p / 100)) for p in steps]

    def _clock_step(self, i: int, steps: list[tuple[int, int | None]]) -> str:
        """Set step ``i``'s clock; '' when it is in force, else why not."""
        pct, mhz = steps[i]
        target = self.state.igpu_cap_mhz if mhz is None else mhz
        ok, msg = self._apply_clock(target)
        if not ok:
            return f"Clock step {pct}% ({_clock_text(target)}) could not be set: {msg}. Paused."
        self._log(f"Clock step {i + 1}/{len(steps)}: {pct}% = {_clock_text(target)}")
        return ""

    def _back_to_session_clock(self) -> None:
        ok, msg = self._apply_clock(self.state.igpu_cap_mhz)
        if not ok:
            self._log(f"Could not put the session's iGPU clock back after the clock steps: {msg}")

    def _power_via_zen(self, watts: list[int]) -> tuple[bool, list[str]]:
        from corecycler.tuner.session_limits import apply_power_limits

        return apply_power_limits(watts, self._zen)

    # --- result ---

    def _try_store_result(self) -> None:
        try:
            self._store_result()
        except OSError as e:
            log.exception("iGPU result not stored")
            self.state.note += f" Not stored as a result: {e}."

    def _store_result(self) -> None:
        st = self.state
        if st.result_value is None or st.result_id is not None:
            return
        mhz = st.igpu_cap_mhz if st.igpu_cap_mhz is not None else self._card_max()
        if mhz is None:
            st.note += " Not stored as a result: the iGPU clock could not be read."
            return
        from corecycler.profiles.results import add_gpu_result

        st.proven_igpu_mhz = int(mhz)
        st.result_id = add_gpu_result(
            f"iGPU CO {st.result_value} @ {mhz} MHz",
            int(mhz),
            offsets={"igpu": st.result_value},
            tests=tests_summary(st),
            session_id=int(st.created) or None,
            base=self._results_base,
        )
        self._log(f"Stored as GPU result {st.result_id}: iGPU CO {st.result_value} at {mhz} MHz")

    # --- plumbing ---

    def _write_zero(self, why: str) -> bool:
        try:
            ok, msg = self._zen.run_write(co_args(0))
        except Exception as e:
            ok, msg = False, str(e)
        if not ok:
            self._zero_error = msg
            log.error("iGPU CO 0 failed %s: %s", why, msg)
            self._log(f"Could not set iGPU CO to 0 {why}: {msg}")
        return ok

    def _log(self, text: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {text}"
        self.state.log = [*self.state.log[-(_LOG_KEEP - 1) :], line]
        log.info("iGPU tuning: %s", text)
        if self._on_log is not None:
            self._on_log(line)

    def _save(self) -> None:
        save_state(self.state, self._path)


def co_args(value: int) -> list[str]:
    from corecycler.power.zensmu import co_set_args

    return co_set_args(igpu=value)


def apply_result(state: IgpuState, zen) -> tuple[bool, str]:
    """Write the confirmed value (only on the user's explicit request)."""
    if state.status != COMPLETED or state.result_value is None:
        return False, "No confirmed iGPU value to apply"
    return zen.run_write(co_args(state.result_value))


# --- proven value, status, resume-from, restore, panic ----------------------------------------


def proven_value(st: IgpuState) -> tuple[int, str]:
    """(value, where it comes from): the confirmed result, else the most
    aggressive value that passed a slot and lies above every failure; 0 when
    nothing is proven. Never the in-flight (journaled) value."""
    if st.status == COMPLETED and st.result_value is not None:
        return st.result_value, "confirmed"
    passed = [
        (t["value"], t.get("kind", SOAK))
        for t in st.tests
        if t.get("verdict") == PASS and isinstance(t.get("value"), int) and not isinstance(t.get("value"), bool)
    ]
    if st.fail_bound is not None:
        passed = [(v, k) for v, k in passed if v > st.fail_bound]
    passed = [(v, k) for v, k in passed if v <= 0]
    if not passed:
        return 0, "nothing proven yet"
    v, k = min(passed)
    return v, "confirmed" if k == CONFIRM else f"passed a {st.config.soak_min:g} min soak"


def failed_values(st: IgpuState) -> list[int]:
    return sorted({t["value"] for t in st.tests if t.get("verdict") == FAIL and isinstance(t.get("value"), int)})


def describe(st: IgpuState) -> list[str]:
    """Plain-words status: proven value, failed values and what happens next."""
    cfg = st.config
    value, source = proven_value(st)
    lines = [f"Proven: {value} ({source})"]
    failed = failed_values(st)
    lines.append("Failed: " + (", ".join(str(v) for v in failed) if failed else "none"))
    if st.inflight:
        v = st.inflight.get("value")
        lines.append(f"Next: {v} was under test when the last run ended; it counts as failed and the search backs off")
    elif st.status in (COMPLETED, FAILED):
        lines.append("Next: nothing; this session is finished" + (f" ({st.note})" if st.note else ""))
    elif st.phase == CONFIRM:
        lines.append(f"Next: confirm {st.next_value} for {cfg.confirm_min:g} min under a mixed load")
    else:
        lines.append(
            f"Next: soak {st.next_value} for {cfg.soak_min:g} min, then step by {cfg.step} down to {cfg.floor}"
        )
    return lines


def edit_resume(st: IgpuState, value: int) -> str:
    """Set where a stopped session resumes; the event line ('' when unchanged).

    Same rules as the CPU cores: closer to 0 than the proven value is taken
    as known good and the search continues deeper from there; more negative
    is untested, so it is confirmed first. Raises ValueError (changing
    nothing) for a value out of range or while a crash is still unattributed.
    """
    cfg = st.config
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("the resume value must be a whole number")
    lowest = ABSOLUTE_FLOOR if cfg.allow_below_hard_floor else HARD_FLOOR
    if not max(cfg.floor, lowest) <= value <= 0:
        raise ValueError(f"the resume value must be between {max(cfg.floor, lowest)} and 0")
    if st.inflight:
        raise ValueError("the last run ended during a test; resume once so it is counted first")
    proven, _ = proven_value(st)
    finished = st.status in (COMPLETED, FAILED)
    if value == proven and not finished:
        return ""
    was = f"proven {proven}, next {st.next_value} ({st.phase})"
    st.result_value = st.result_id = st.proven_igpu_mhz = None
    st.status, st.note = PAUSED, ""
    if value >= proven:
        st.best = value
        if value > cfg.floor:
            st.phase, st.next_value = SEARCH, max(value - cfg.step, cfg.floor)
        else:
            st.phase, st.next_value = CONFIRM, value
        text = f"User edit: resume from {value} ({was}); taken as known good, searching further from there"
    else:
        st.phase, st.next_value = CONFIRM, value
        text = f"User edit: resume from {value} ({was}); untested, confirming it first"
    st.log = [*st.log[-(_LOG_KEEP - 1) :], f"{time.strftime('%H:%M:%S')} {text}"]
    log.warning(text)
    return text


def note_panic(path: Path | None = None, now: float | None = None, window_s: float = 120.0) -> str:
    """After a panic: the slot a stop just cut short counts as failed, so
    Resume backs off from it. Returns the event line ('' when nothing applied)."""
    st = load_state(path)
    if st is None or not st.interrupted:
        return ""
    now = time.time() if now is None else now
    inter = st.interrupted
    value = inter.get("value")
    if not isinstance(value, int) or isinstance(value, bool) or now - float(inter.get("at") or 0) > window_s:
        return ""
    kind = inter.get("kind", SOAK)
    reason = f"Panic during the {kind} at {value}"
    st.interrupted = None
    st.tests.append({"value": value, "kind": kind, "verdict": FAIL, "reason": reason, "seconds": 0})
    prior = st.status
    st.status = RUNNING
    advance_fail(st, value)
    if st.status == RUNNING:
        st.status = prior if prior in (PAUSED, STOPPED) else STOPPED
        st.note = f"{reason}: counted as failed. Resume backs off and confirms."
    text = f"{reason}: counted as failed"
    st.log = [*st.log[-(_LOG_KEEP - 1) :], f"{time.strftime('%H:%M:%S')} {text}"]
    save_state(st, path)
    return text


def restore_value(path: Path | None = None, results_base: Path | None = None) -> tuple[int, str] | None:
    """The proven iGPU value to restore and where it comes from, else None.

    The iGPU session's proven value when it has one, else the newest stored
    GPU result. None when there is neither (the iGPU is then left alone)."""
    st = load_state(path)
    if st is not None:
        value, source = proven_value(st)
        if value < 0:
            return value, f"iGPU tuning session, {source}"
    from corecycler.profiles import results as res

    for d in reversed(res.load_store(results_base)["gpu"]):
        v = (d.get("offsets") or {}).get("igpu") if isinstance(d, dict) else None
        if isinstance(v, int) and not isinstance(v, bool):
            return v, f"stored GPU result {d.get('name') or d.get('id')}"
    return None


def restore_session_value(st: IgpuState, zen, path: Path | None = None) -> tuple[bool, str]:
    """Apply the session's last proven value (0 when none) and log it."""
    value, source = proven_value(st)
    ok, msg = zen.run_write(co_args(value))
    text = (
        f"Restore last known good: iGPU CO {value} ({source})"
        if ok
        else f"Restore last known good failed for iGPU CO {value}: {msg}"
    )
    st.log = [*st.log[-(_LOG_KEEP - 1) :], f"{time.strftime('%H:%M:%S')} {text}"]
    log.warning(text)
    save_state(st, path)
    return ok, text
