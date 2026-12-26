"""A small second process that waits beside an iGPU tuning run.

A value that is too low can end the whole desktop, and ZenWatt with it, before
it can set the iGPU back to 0. This process has no window, so it lives on: when
ZenWatt goes away without a word, it sets the iGPU back to 0. The run still
counts as crashed, and the next start or Resume handles it as before. The
background service cannot keep a second process when it is killed; systemd runs
this with ``--now`` whenever the service ended."""

from __future__ import annotations

import io
import logging
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

from corecycler import service as svc
from corecycler.tuner import igpu_tuner as igt

log = logging.getLogger(__name__)

DONE = b"done"
READY, READY_WAIT_S = b"ready\n", 20.0
LOCK_WAIT_MS = 10_000
TRIES, RETRY_S = 5, 2.0  # a card that is being reset can refuse a write for some seconds


class Guard:
    def __init__(self, proc: subprocess.Popen) -> None:
        self._proc = proc

    def done(self) -> None:
        """The run ended by itself and cleaned up."""
        try:
            self._proc.stdin.write(DONE)
            self._proc.stdin.close()
            code = self._proc.wait(timeout=5)
            if code:
                log.warning("iGPU guard ended with code %d", code)
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            log.info("iGPU guard: %s", e)


def start(argv: list[str] | None = None) -> Guard:
    """Start it and wait until it can do its work; OSError when it cannot.

    It ends with this process: its input closes then, however that happens."""
    # Where this process finds its modules: a launcher can add places that are not in the environment.
    paths = [str(Path(__file__).resolve().parents[2]), *(p for p in sys.path if os.path.isabs(p))]
    proc = subprocess.Popen(
        argv or [sys.executable, "-m", "corecycler.tuner.igpu_guard"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        cwd="/",
        env={**os.environ, "PYTHONPATH": os.pathsep.join(dict.fromkeys(paths))},
    )
    with proc.stdout as out:
        said = out.readline() if select.select([out], [], [], READY_WAIT_S)[0] else b""
    if said != READY:
        proc.kill()
        proc.stdin.close()
        proc.wait()
        raise OSError("it did not get ready")
    return Guard(proc)


def watch(stream, zen, sleep=time.sleep) -> bool:
    """Wait for the end of the run; True when something had to be put back."""
    if stream.read().endswith(DONE):
        return False
    lock = svc.acquire_tuner_lock(LOCK_WAIT_MS)
    if lock is None:  # ZenWatt runs again and tunes, or looks after it itself
        return False
    try:
        boot = igt.boot_id()
        off_zero = igt.left_off_zero(igt.load_state(), boot)
        if off_zero:
            for left in reversed(range(TRIES)):
                ok, msg = zen.run_write(igt.co_args(0))
                if ok:
                    break
                log.error("iGPU not set back to 0: %s", msg)
                if not left:
                    return False
                sleep(RETRY_S)
            igt.left_dealt_with(0)
        st = igt.load_state()
        clock = igt.put_clock_back(st, boot) if st is not None else ""
        if not off_zero and not clock:
            return False
        if off_zero:
            value = (st.inflight or {}).get("value")
            during = "an iGPU tuning run" if value is None else f"the test at {value}"
            st.note = f"ZenWatt ended during {during}. The iGPU was set back to 0 right after."
        igt.save_state(st)
        log.warning("%s %s", st.note, clock)
        return True
    finally:
        lock.unlock()


def main() -> int:
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):  # a logout: ZenWatt cleans up first
        signal.signal(sig, signal.SIG_IGN)
    from PySide6.QtCore import QLockFile  # noqa: F401  (needed later: fail now, while somebody can say so)

    from corecycler.config import tools
    from corecycler.power.zensmu import ZenSmu

    tools.load_configured_paths()
    if "--now" in sys.argv[1:]:
        watch(io.BytesIO(), ZenSmu())
        return 0
    sys.stdout.buffer.write(READY)
    sys.stdout.close()
    watch(sys.stdin.buffer, ZenSmu())
    return 0


if __name__ == "__main__":
    sys.exit(main())
