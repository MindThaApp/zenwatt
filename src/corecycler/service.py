"""Background tuner service: what the app and ``corecycler service`` share.

One tuner at a time: whoever runs a tuning engine (the window, the headless
CLI or the background service) holds ``tuner.lock`` beside the other state.
The window talks to the service through two small files in the same folder:

* a start/resume request, written just before ``systemctl start`` and consumed
  by the service at start-up (ignored when it is from an earlier boot or old);
* a pause request, polled by the service while it tunes. The engine finishes
  the test in flight, then pauses, and the service exits.

Abort is ``systemctl stop``: SIGTERM takes the CLI's abort path, which reverts
every core to its baseline before the process exits.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.config.paths import as_user, atomic_write, hand_back_tree, mkdir_for_user, user_home

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

log = logging.getLogger(__name__)

SERVICE_NAME = "corecycler-tuner.service"
SERVICE_ARG = "service"
LOCK_NAME = "tuner.lock"
REQUEST_NAME = "service-request.json"
PAUSE_NAME = "service-pause"
REQUEST_MAX_AGE_S = 600
DEFAULT_SETTLE_SECONDS = 120
DEFAULT_MAX_AUTO_RESUMES = 6
IGPU_START, IGPU_RESUME = "igpu_start", "igpu_resume"
_ACTIONS = ("start", "resume", IGPU_START, IGPU_RESUME)


def state_dir() -> Path:
    """Beside the history folder, the instance lock and the clock-cap record."""
    return user_home() / ".local" / "share" / "corecycler"


# --- tuner lock ------------------------------------------------------------


def acquire_app_lock():
    """Hold the one-ZenWatt lock, or None when another one runs."""
    from corecycler.config import paths

    return _acquire_lock(paths.user_home() / ".local" / "share" / "corecycler" / "corecycler.lock", 0)


START_LOCK_WAIT_MS = 300  # the timed re-apply holds the lock for a moment


def acquire_tuner_lock(wait_ms: int = 0):
    """Hold the one-tuner lock, or None when someone else holds it."""
    return _acquire_lock(state_dir() / LOCK_NAME, wait_ms)


def _acquire_lock(path: Path, wait_ms: int):
    return _try_lock(path, wait_ms)[0]


def _try_lock(path: Path, wait_ms: int) -> tuple[object | None, bool]:
    """(the lock or None, whether somebody else has it)."""
    from PySide6.QtCore import QLockFile

    mkdir_for_user(path.parent)
    lock = QLockFile(str(path))
    hand_back_tree(path)
    with as_user():
        if lock.tryLock(wait_ms):
            return lock, False
        return None, lock.error() == QLockFile.LockError.LockFailedError


CLEANING_UP = "ZenWatt is still setting the iGPU back to 0 after a run that was cut off. Try again in a few minutes."


def cleaning_up(proc_root: Path = Path("/proc")) -> bool:
    """The helper of a killed iGPU run holds the tuner lock: there is nothing to stop."""
    got = _lock_args(proc_root)
    return got is not None and any("igpu_guard" in a for a in got[1])


def lock_for_a_write() -> tuple[object | None, str]:
    """The tuner lock for a value the user sets, and why it cannot be set now. (None, "") where no lock
    file can be made (a full disk, no rights): then no run can hold it either, and the value may be set."""
    try:
        lock, taken = _try_lock(state_dir() / LOCK_NAME, START_LOCK_WAIT_MS)
    except OSError as e:
        log.warning("no tuner lock: %s", e)
        return None, ""
    if lock is not None or not taken:
        return lock, ""
    return None, CLEANING_UP if cleaning_up() else "A tuning run or undervolt check is going on. Stop it first."


def _lock_args(proc_root: Path) -> tuple[int, list[str]] | None:
    """(pid, command line) of the live process the tuner lock names; None when
    there is no lock or its pid is not a running ZenWatt process (a dead
    owner, or a pid reused by another program after a reboot)."""
    try:
        first = (state_dir() / LOCK_NAME).read_text().split("\n", 1)[0].strip()
    except OSError:
        return None
    if not first.isdigit():
        return None
    try:
        raw = (proc_root / first / "cmdline").read_bytes()
    except OSError:
        return None
    args = [a.decode(errors="replace") for a in raw.split(b"\0") if a]
    return (int(first), args) if any("corecycler" in a for a in args) else None


def tuner_lock_holder(proc_root: Path = Path("/proc")) -> int | None:
    """The pid of the ZenWatt process holding the tuner lock, or None."""
    got = _lock_args(proc_root)
    return got[0] if got else None


def service_running(proc_root: Path = Path("/proc")) -> bool:
    """True when the background service holds the tuner lock right now.

    Read-only probe: the lock file names its owner's pid, and that process's
    command line tells the service apart from the window or a CLI run. A lock
    left behind by a dead process (or a pid reused after a reboot) is not it.
    """
    try:
        first = (state_dir() / LOCK_NAME).read_text().split("\n", 1)[0].strip()
    except OSError:
        return False
    if not first.isdigit():
        return False
    try:
        raw = (proc_root / first / "cmdline").read_bytes()
    except OSError:
        return False
    args = [a.decode(errors="replace") for a in raw.split(b"\0") if a]
    return SERVICE_ARG in args and any("corecycler" in a for a in args)


# --- start/resume request ----------------------------------------------------


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def write_request(action: str, **fields) -> None:
    """Ask the service to start a new session or resume a chosen one."""
    if action not in _ACTIONS:
        raise ValueError(f"unknown service request {action!r}")
    folder = state_dir()
    mkdir_for_user(folder)
    data = {"action": action, "created": time.time(), "boot_id": _boot_id(), **fields}
    atomic_write(folder / REQUEST_NAME, json.dumps(data))


def clear_request() -> None:
    (state_dir() / REQUEST_NAME).unlink(missing_ok=True)


def take_request(now: float | None = None, boot_id: str | None = None) -> dict | None:
    """Consume the pending request; None when there is none or it is unusable.

    A request from an earlier boot, or older than ten minutes, is dropped: it
    belongs to a start that never happened, and must not begin a session
    nobody asked for at the next boot.
    """
    path = state_dir() / REQUEST_NAME
    try:
        text = path.read_text()
    except OSError:
        return None
    path.unlink(missing_ok=True)
    try:
        data = json.loads(text)
    except ValueError:
        log.warning("service request is not JSON -- ignored")
        return None
    if not isinstance(data, dict) or data.get("action") not in _ACTIONS:
        log.warning("service request has no usable action -- ignored")
        return None
    created = data.get("created")
    now = time.time() if now is None else now
    if not isinstance(created, (int, float)) or not 0 <= now - created <= REQUEST_MAX_AGE_S:
        log.warning("service request is stale -- ignored")
        return None
    current_boot = _boot_id() if boot_id is None else boot_id
    if data.get("boot_id", "") != current_boot:
        log.warning("service request is from an earlier boot -- ignored")
        return None
    if data["action"] == IGPU_RESUME:
        return data
    if data["action"] == "resume":
        sid = data.get("session_id")
        if isinstance(sid, bool) or not isinstance(sid, int):
            return None
    elif not isinstance(data.get("config"), str):
        return None
    return data


# --- pause request -----------------------------------------------------------


def request_pause() -> None:
    folder = state_dir()
    mkdir_for_user(folder)
    atomic_write(folder / PAUSE_NAME, "pause\n")


def take_pause_request() -> bool:
    path = state_dir() / PAUSE_NAME
    if not path.exists():
        return False
    path.unlink(missing_ok=True)
    return True


# --- limits ------------------------------------------------------------------

_POWER_KEYS = (("stapm_w", "stapm", "STAPM"), ("slow_w", "slow", "Slow"), ("fast_w", "fast", "Fast"))
_FMAX_SLACK_MHZ = 25
_WATT_SLACK = 1
ZENSMU_GUARD_W = 100


def parse_limits(text: str) -> dict:
    """The session's recorded limits; {} when none were recorded."""
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        k: float(v)
        for k, v in data.items()
        if k in ("fmax_mhz", "stapm_w", "slow_w", "fast_w") and isinstance(v, (int, float)) and not isinstance(v, bool)
    }


def _differs(want: float, have: float | None, slack: float) -> bool:
    return have is None or abs(want - have) > slack


def needs_password(watts: Iterable[float]) -> bool:
    """ZenSMU takes limits over 100 W only with --allow-extreme, which asks for the administrator password."""
    return max(watts, default=0) > ZENSMU_GUARD_W


def write_watts(zen, want: dict) -> tuple[bool, str]:
    """Write power limits that were in force before (so never refused for being high)."""
    from corecycler.power import zensmu

    args = zensmu.apu_set_args(want)
    return zen.run_write(args, allow_extreme=True) if needs_password(want.values()) else zen.run_write(args)


def reapply_limits(
    limits: dict,
    zen=None,
    read: Callable[[], tuple[float | None, dict]] | None = None,
) -> tuple[bool, list[str]]:
    """Put the recorded Fmax and STAPM/Slow/Fast limits back after a reboot.

    Only recorded values that differ from what is live now are written, then
    read back. Returns (ok, log lines); not ok means the session must not
    resume under different conditions.
    """
    from corecycler.power import zensmu
    from corecycler.tuner import retest as rt

    zen = zen or zensmu.ZenSmu()
    read = read or rt.read_limits
    fmax_now, power_now = read()
    lines: list[str] = []
    fmax_set = power_sent = False

    def failed(why: str) -> tuple[bool, list[str]]:
        """What was set before the failure goes back to what it was."""
        if fmax_set:
            lines.append(_undo(zen, {"fmax": fmax_now}))
        if power_sent:
            back = read()[1]
            if any(_differs(power_now.get(k), back.get(k), _WATT_SLACK) for k, _, _ in _POWER_KEYS if power_now.get(k)):
                lines.append(_undo(zen, {arg: power_now.get(key) for key, arg, _ in _POWER_KEYS}))
        return False, [*lines, why]

    fmax = limits.get("fmax_mhz")
    if fmax is not None:
        from corecycler.power import fmax_floor

        # Below the firmware floor the SMU takes (and reads back) the floor:
        # that is the value the session ran at.
        fmax = max(fmax, fmax_floor.floor_mhz() or 0)
    if fmax is not None and _differs(fmax, fmax_now, _FMAX_SLACK_MHZ):
        ok, msg = zen.run_write(zensmu.pbo_set_args({"fmax": round(fmax)}))
        if not ok:
            return False, [f"Fmax {round(fmax)} MHz could not be re-applied: {msg}"]
        fmax_set = True
        lines.append(f"Re-applied Fmax {round(fmax)} MHz (was {_txt(fmax_now, 'MHz')})")

    want = {arg: round(limits[key]) for key, arg, _ in _POWER_KEYS if limits.get(key) is not None}
    stale = [
        label for key, arg, label in _POWER_KEYS if arg in want and _differs(want[arg], power_now.get(key), _WATT_SLACK)
    ]
    if stale:
        for _key, arg, label in _POWER_KEYS:
            if arg in want and not zensmu.MIN_WATTS <= want[arg] <= zensmu.MAX_WATTS:
                return failed(
                    f"Recorded {label} limit {want[arg]} W is outside "
                    f"{zensmu.MIN_WATTS}-{zensmu.MAX_WATTS} W; not re-applied"
                )
        power_sent = True
        ok, msg = write_watts(zen, want)
        if not ok:
            return failed(f"Power limits could not be re-applied: {msg}")
        lines.append(
            "Re-applied power limits: "
            + ", ".join(f"{label} {want[arg]} W" for _key, arg, label in _POWER_KEYS if arg in want)
        )

    if not lines:
        return True, ["Recorded Fmax and power limits already match -- nothing re-applied"]

    fmax_back, power_back = read()
    if fmax is not None and fmax_back is not None and _differs(fmax, fmax_back, _FMAX_SLACK_MHZ):
        return failed(f"Fmax reads back {_txt(fmax_back, 'MHz')}, not {round(fmax)} MHz")
    for key, arg, label in _POWER_KEYS:
        back = power_back.get(key)
        if arg in want and back is not None and _differs(want[arg], back, _WATT_SLACK):
            return failed(f"{label} limit reads back {_txt(back, 'W')}, not {want[arg]} W")
    return True, lines


def _undo(zen, was: dict[str, float | None]) -> str:
    """Set Fmax or the power limits back to ``was``; a line that says how that went. Never asks for a password."""
    from corecycler.power import zensmu

    power = "fmax" not in was
    what = "The power limits" if power else "Fmax"
    values = {k: round(v) for k, v in was.items() if v is not None}
    if len(values) < len(was):
        why = "the earlier value could not be read"
    elif power and needs_password(values.values()):
        why = "limits over 100 W need the administrator password"
    else:
        ok, why = zen.run_write((zensmu.apu_set_args if power else zensmu.pbo_set_args)(values))
        if ok:
            shown = "/".join(str(v) for v in values.values()) + (" W" if power else " MHz")
            return f"Back to {'power limits' if power else 'Fmax'} {shown}"
    return f"{what} may stay at the session's value: {why}"


def _txt(v: float | None, unit: str) -> str:
    return f"{v:.0f} {unit}" if v is not None else "unknown"


# --- boot timing ---------------------------------------------------------------


def uptime_seconds(path: str = "/proc/uptime") -> float:
    """Seconds since boot; a large number when unreadable (never wait forever)."""
    try:
        with open(path) as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 1e9
