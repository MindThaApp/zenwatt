"""Kernel-enforced CPU containment for stress processes.

A cgroup cpuset (AllowedCPUs on a transient systemd scope) is a boundary the
contained process cannot widen with sched_setaffinity, unlike a taskset mask.
setpriv --pdeathsig closes the orphan chain: a scope outlives systemd-run, so
the payload must bind its lifetime to systemd-run itself, which our preexec
binds to the app.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.config import tools
from corecycler.engine.memory_budget import unified_cgroup_path

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

MECHANISM_USER = "systemd-user-scope"
MECHANISM_SYSTEM = "systemd-system-scope"
MECHANISM_SERVICE = "service-cgroup"  # the background service: works without a login

_CGROUPS = Path("/sys/fs/cgroup")
_LANE_KEPT_S = 60.0  # an empty lane this young may still be waiting for its test
_SERVICE_MAIN = "main"  # where the service itself goes: a cgroup with children holds no processes

_PROBE_TIMEOUT = 10.0

# systemd accepts AllowedCPUs and then ignores it when the user's session was
# never given the cpuset controller, which is the default on Ubuntu and Debian.
NOT_ENFORCED = (
    "this system does not let ZenWatt lock a test to one core. On Ubuntu and Debian, run "
    "install.sh cores from the ZenWatt folder once, then restart the PC; other systems: "
    "see Core locking in docs/installation.md"
)


SERVICE_CANNOT = "the background service cannot lock a test to one core"
OLD_SERVICE = (
    "the background service was set up by an older ZenWatt and cannot lock a test to one core. Turn "
    "Continue automatically after a crash off and on again in the Auto-Tuner"
)


class ContainmentUnavailable(RuntimeError):
    """No kernel boundary can be established; launching uncontained is refused."""


@dataclass(frozen=True, slots=True)
class Containment:
    prefix: list[str]
    unit: str


@dataclass(frozen=True, slots=True)
class Probe:
    mechanism: str | None
    lane_cgroup_parent: str | None
    reason: str | None = None


_probe_cache: dict[str, Probe] = {}


_unit_seq = 0


def _next_unit() -> str:
    global _unit_seq
    _unit_seq += 1
    return f"corecycler-{os.getpid()}-{_unit_seq}"


_UNIT_RE = re.compile(r"^corecycler-(\d+)-\d+\.scope$")


def stop_leftover_scopes(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """Stop stress loads whose ZenWatt is gone (it was killed or crashed): a
    tool's own children live on in their scope. A line saying so, '' for none."""
    base = _systemctl()
    if not base:
        return ""
    try:
        listed = run(
            [*base, "list-units", "--type=scope", "--plain", "--no-legend", "--no-pager", "corecycler-*.scope"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        units = [line.split()[0] for line in listed.stdout.splitlines() if line.split()]
        left = [u for u in units if (m := _UNIT_RE.match(u)) and not _is_zenwatt(int(m.group(1)))]
        if not left:
            return ""
        done = run([*base, "stop", *left], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("leftover stress loads not checked: %s", exc)
        return ""
    if done.returncode != 0:
        return f"Could not stop {len(left)} stress load(s) left by an earlier run: {done.stderr.strip()[:200]}"
    return f"Stopped {len(left)} stress load(s) left running by an earlier run"


def stop_scope(unit: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> None:
    """Stop what a tool that ended by itself may have left in its own scope."""
    own = _service_cgroup()
    if own is not None and (lane := own / f"{unit.removesuffix('.scope')}.scope").is_dir():
        with contextlib.suppress(OSError):
            (lane / "cgroup.kill").write_text("1")
        return
    base = _systemctl()
    if base:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            # Without its type systemctl looks for a service of that name.
            run([*base, "stop", f"{unit.removesuffix('.scope')}.scope"], capture_output=True, text=True, timeout=10)


def _systemctl() -> list[str]:
    path = shutil.which("systemctl")
    if path and os.geteuid() != 0 and not os.environ.get("XDG_RUNTIME_DIR"):
        # The background service has no login of its own; the user's may still run what the window left.
        return ["env", f"XDG_RUNTIME_DIR=/run/user/{os.getuid()}", path, "--user"]
    return [path, *([] if os.geteuid() == 0 else ["--user"])] if path else []


def _is_zenwatt(pid: int) -> bool:
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().lower()
    except FileNotFoundError:
        return False
    except OSError:
        return True  # someone's process that cannot be read: leave it alone
    return any(name in cmdline for name in (b"corecycler", b"zenwatt"))


def payload_cgroup(pid: int, unit: str, *, proc_base: Path | None = None) -> str | None:
    """The payload's cgroup-v2 path once it has been placed into our scope.

    None until the 0:: line ends with the named scope — before placement it
    still shows the launcher's cgroup, which must never be judged."""
    base = proc_base or Path("/proc")
    try:
        text = (base / str(pid) / "cgroup").read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("0::") and line.strip().endswith(f"/{unit}.scope"):
            return line.strip()[3:]
    return None


def scope_effective_cpus(cgroup_path: str, *, cgroup_base: Path | None = None) -> set[int] | None:
    base = cgroup_base or Path("/sys/fs/cgroup")
    try:
        text = (base / cgroup_path.lstrip("/") / "cpuset.cpus.effective").read_text()
    except OSError:
        return None
    return _parse_cpu_ranges(text.strip())


def cpu_list(cpus: set[int] | tuple[int, ...] | list[int]) -> str:
    return ",".join(str(c) for c in sorted(set(cpus)))


def _systemd_run_path() -> str | None:
    resolution = tools.resolve("systemd-run")
    return str(resolution.path) if resolution.path else None


def _service_cgroup(proc_base: Path = Path("/proc")) -> Path | None:
    """This process's own cgroup when it runs as the background service, else None."""
    from corecycler.service import SERVICE_NAME

    try:
        own = unified_cgroup_path((proc_base / "self" / "cgroup").read_text())
    except OSError:
        return None
    own = (own or "").removesuffix(f"/{_SERVICE_MAIN}")
    return _CGROUPS / own.lstrip("/") if own.endswith(f"/{SERVICE_NAME}") else None


def _take_over(own: Path) -> None:
    """Get the cgroup systemd handed to the service ready for lanes. OSError: it was not handed over."""
    main = own / _SERVICE_MAIN
    main.mkdir(exist_ok=True)
    for attempt in range(5):
        for pid in (own / "cgroup.procs").read_text().split():
            with contextlib.suppress(ProcessLookupError):
                (main / "cgroup.procs").write_text(pid)
        try:
            (own / "cgroup.subtree_control").write_text("+cpuset")
            return
        except OSError as exc:  # busy: a program was started while the others moved
            if exc.errno != errno.EBUSY or attempt == 4:
                raise
            time.sleep(0.1)


_lanes: dict[str, float] = {}  # when each lane of this process was made


def _service_lane(own: Path, unit: str, cpus: list[int]) -> list[str]:
    """A new cgroup held to ``cpus``, and the prefix that enters it. Entering fails: nothing is started."""
    for old in own.glob("corecycler-*.scope"):
        if time.monotonic() - _lanes.get(old.name, float("-inf")) < _LANE_KEPT_S:
            continue
        with contextlib.suppress(OSError):  # still in use
            old.rmdir()
            _lanes.pop(old.name, None)
    lane = own / f"{unit}.scope"
    _lanes[lane.name] = time.monotonic()
    lane.mkdir()
    (lane / "cpuset.cpus").write_text(cpu_list(cpus))
    return ["/bin/sh", "-c", 'echo $$ > "$0" && exec "$@"', str(lane / "cgroup.procs")]


def _probe_service(own: Path) -> Probe:
    try:
        _take_over(own)
        prefix = _service_lane(own, _next_unit(), [0])
        result = subprocess.run(
            [*prefix, "cat", "/proc/self/status"], capture_output=True, text=True, timeout=_PROBE_TIMEOUT
        )
    except PermissionError as exc:  # systemd did not hand it over: the unit does not ask for it
        log.warning("the service cannot use its own cgroup: %s", exc)
        return Probe(None, None, OLD_SERVICE)
    except (OSError, subprocess.SubprocessError) as exc:
        return Probe(None, None, f"{SERVICE_CANNOT}: {exc}")
    if result.returncode != 0 or _allowed_cpus(result.stdout) != {0}:
        why = result.stderr.strip()[:200] or "the kernel did not keep a trial program on its core"
        return Probe(None, None, f"{SERVICE_CANNOT}: {why}")
    return Probe(MECHANISM_SERVICE, f"/{own.relative_to(_CGROUPS)}")


def _probe_mechanism() -> Probe:
    own = _service_cgroup()
    if own is not None and os.geteuid() != 0:
        return _probe_service(own)
    systemd_run = _systemd_run_path()
    if systemd_run is None:
        return Probe(None, None)
    user_mode = os.geteuid() != 0
    cmd = [systemd_run, "--scope", "--quiet", "--collect", "-p", "AllowedCPUs=0"]
    if user_mode:
        cmd.insert(1, "--user")
    cmd += ["--", "cat", "/proc/self/cgroup", "/proc/self/status"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=_PROBE_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.warning("containment probe failed to run: %s", exc)
        return Probe(None, None)
    if result.returncode != 0:
        log.warning(
            "containment probe exited %d: %s",
            result.returncode,
            (result.stderr or result.stdout).strip()[:200],
        )
        return Probe(None, None)
    parent = _parent_of(unified_cgroup_path(result.stdout))
    if _allowed_cpus(result.stdout) != {0}:
        log.warning("containment probe: AllowedCPUs was accepted but not enforced")
        return Probe(None, parent, NOT_ENFORCED)
    return Probe(MECHANISM_USER if user_mode else MECHANISM_SYSTEM, parent)


def _allowed_cpus(status: str) -> set[int]:
    for line in status.splitlines():
        if line.startswith("Cpus_allowed_list:"):
            return _parse_cpu_ranges(line.split(":", 1)[1].strip())
    return set()


def _parent_of(cgroup_path: str | None) -> str | None:
    if cgroup_path is None:
        return None
    parent = cgroup_path.rsplit("/", 1)[0]
    return parent or "/"


def _probe(*, refresh: bool = False) -> Probe:
    key = f"euid={os.geteuid()}"
    if refresh or key not in _probe_cache:
        _probe_cache[key] = _probe_mechanism()
    return _probe_cache[key]


def available_mechanism(*, refresh: bool = False) -> str | None:
    return _probe(refresh=refresh).mechanism


def lane_cgroup_parent() -> str | None:
    """The cgroup a stress scope is created under, read from the probe scope itself."""
    return _probe().lane_cgroup_parent


def contain(cpus: set[int] | tuple[int, ...] | list[int]) -> Containment:
    """Command prefix that runs the payload inside a named AllowedCPUs scope.

    Raises ContainmentUnavailable instead of ever returning a weaker prefix.
    """
    cpuset = sorted(set(cpus))
    if not cpuset or any((not isinstance(c, int)) or c < 0 for c in cpuset):
        raise ContainmentUnavailable(f"invalid CPU set {cpus!r}")
    mechanism = available_mechanism()
    if mechanism is None:
        reason = _probe().reason
        if reason is not None:
            raise ContainmentUnavailable(reason)
        raise ContainmentUnavailable(
            "no cgroup cpuset mechanism available (systemd-run scope probe failed); "
            "refusing to launch an uncontained stress process"
        )
    unit = _next_unit()
    if mechanism == MECHANISM_SERVICE:
        own = _service_cgroup()
        try:
            prefix = _service_lane(own, unit, cpuset) if own is not None else []
        except OSError as exc:
            raise ContainmentUnavailable(f"{SERVICE_CANNOT}: {exc}") from exc
        if not prefix:
            raise ContainmentUnavailable("the service's own cgroup disappeared")
        return Containment(prefix=[*prefix, *_bound_to_us()], unit=unit)
    systemd_run = _systemd_run_path()
    if systemd_run is None:
        raise ContainmentUnavailable("systemd-run disappeared after probe")
    prefix = [systemd_run]
    if mechanism == MECHANISM_USER:
        prefix.append("--user")
    prefix += [
        "--scope",
        "--quiet",
        "--collect",
        "--unit",
        unit,
        "-p",
        f"AllowedCPUs={cpu_list(cpuset)}",
    ]
    prefix += ["--", *_bound_to_us()]
    return Containment(prefix=prefix, unit=unit)


def _bound_to_us() -> list[str]:
    """The payload ends when its parent does."""
    setpriv = tools.resolve("setpriv")
    if setpriv.path is None:
        raise ContainmentUnavailable("setpriv is required and was not found (util-linux)")
    return [str(setpriv.path), "--pdeathsig", "SIGKILL", "--"]


def observed_tree_cpus(pid: int, *, proc_base: Path | None = None) -> set[int]:
    """Every CPU any thread of pid's process tree is currently allowed on.

    Observation only, for the escape watchdog and the live hardware contract;
    enforcement is the cgroup's job.
    """
    base = proc_base or Path("/proc")
    allowed: set[int] = set()
    for task_pid in _process_tree(pid, base):
        task_dir = base / str(task_pid) / "task"
        try:
            tids = list(task_dir.iterdir())
        except OSError:
            continue
        for tid_dir in tids:
            status_path = tid_dir / "status"
            try:
                for line in status_path.read_text().splitlines():
                    if line.startswith("Cpus_allowed_list:"):
                        allowed |= _parse_cpu_ranges(line.split(":", 1)[1].strip())
                        break
            except (OSError, ValueError):
                continue
    return allowed


def _process_tree(root_pid: int, base: Path) -> list[int]:
    children: dict[int, list[int]] = {}
    try:
        for entry in base.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            rparen = stat.rfind(")")
            fields = stat[rparen + 1 :].split()
            if len(fields) < 2:
                continue
            try:
                ppid = int(fields[1])
            except ValueError:
                continue
            children.setdefault(ppid, []).append(int(entry.name))
    except OSError:
        return [root_pid]
    tree = []
    stack = [root_pid]
    while stack:
        pid = stack.pop()
        tree.append(pid)
        stack.extend(children.get(pid, []))
    return tree


def _parse_cpu_ranges(text: str) -> set[int]:
    cpus: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                lo, hi = part.split("-", 1)
                cpus.update(range(int(lo), int(hi) + 1))
            else:
                cpus.add(int(part))
        except ValueError:
            continue
    return cpus
