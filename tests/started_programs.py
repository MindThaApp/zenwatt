"""What the tests start ends with them, also after a hang or when the tests themselves are stopped.

subprocess's own timeout stops only the first program, so what that one started would run on for ever.
"""

from __future__ import annotations

import contextlib
import ctypes
import resource
import signal

# By name, so that a test which replaces os.kill, open or the clock does not change this too.
from os import WNOHANG, getpid, kill, listdir, waitpid
from time import monotonic, sleep

_open = open

CPU_SECONDS = 300  # far more than any test uses; only a program that nobody stopped gets there
_PR_SET_CHILD_SUBREAPER = 36


def adopt() -> None:
    """A program whose parent ended becomes a child of the tests, instead of getting out of sight."""
    ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)


def limit(pid: int, seconds: int = CPU_SECONDS) -> None:
    """The last resort, for when the tests are killed: it holds for whatever *pid* starts as well."""
    with contextlib.suppress(OSError, ValueError):  # it ended already, or runs as another user
        resource.prlimit(pid, resource.RLIMIT_CPU, (seconds, seconds))


def _read(path: str) -> str:
    with _open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def _children(pid: int) -> set[int]:
    found = set()
    with contextlib.suppress(OSError):  # it ended meanwhile
        for thread in listdir(f"/proc/{pid}/task"):
            with contextlib.suppress(OSError):
                found.update(map(int, _read(f"/proc/{pid}/task/{thread}/children").split()))
    return found


def _ended(pid: int) -> bool:
    try:
        return _read(f"/proc/{pid}/stat").rsplit(")", 1)[1].split()[0] in "ZX"
    except OSError:
        return True


def running() -> set[int]:
    """Every program under the tests that has not ended."""
    found, look = set(), [getpid()]
    while look:
        new = _children(look.pop()) - found
        found |= new
        look += new
    return {pid for pid in found if not _ended(pid)}


def stop(keep: frozenset[int] | set[int] = frozenset()) -> list[str]:
    """Stop all but *keep* and what those started later; returns the command lines of what was stopped."""
    stopped = []
    end = monotonic() + 5
    while (left := running() - keep) and monotonic() < end:  # again, for one started meanwhile
        for pid in left:
            with contextlib.suppress(OSError):
                line = _read(f"/proc/{pid}/cmdline").replace("\0", " ")
                kill(pid, signal.SIGKILL)
                stopped.append(line.strip())
        sleep(0.01)
    return stopped


def reap_adopted(keep: set[int]) -> None:
    for pid in _children(getpid()) - keep:
        if _ended(pid):
            with contextlib.suppress(OSError):
                waitpid(pid, WNOHANG)


def stop_with_the_tests() -> None:
    """SIGTERM, such as from the timeout command, ends pytest at once: no fixture cleans up then."""

    def end(number, _frame):
        stop()
        signal.signal(number, signal.SIG_DFL)
        kill(getpid(), number)

    signal.signal(signal.SIGTERM, end)
