"""A small second process that waits beside an iGPU tuning run.

A value that is too low can end the whole desktop, and ZenWatt with it, before
it can set the iGPU back to 0. This process has no window, so it lives on: when
ZenWatt goes away without a word, it sets the iGPU back to 0. The run still
counts as crashed, and the next start or Resume handles it as before. The
background service cannot keep a second process when it is killed; systemd runs
this with ``--now`` whenever the service ended."""

from __future__ import annotations

import contextlib
import io
import logging
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from corecycler import service as svc
from corecycler.tuner import igpu_tuner as igt

log = logging.getLogger(__name__)

DONE = b"done"
READY, READY_WAIT_S = b"ready\n", 20.0
LOCK_WAIT_MS = 10_000
TRIES, RETRY_S = 5, 2.0  # a card that is being reset can refuse a write for some seconds
GIVE_UP_S = 60.0  # no new try after this: ZenWatt cannot tune or set the iGPU while this holds the lock


class Guard:
    def __init__(self, proc: subprocess.Popen) -> None:
        self._proc = proc

    def done(self) -> None:
        """The run ended by itself and cleaned up."""
        proc = self._proc
        try:
            proc.stdin.write(DONE)
            proc.stdin.flush()
        except (OSError, ValueError) as e:
            log.warning("the helper that sets the iGPU back to 0 had already ended: %s", e)
        with contextlib.suppress(OSError, ValueError):  # what could not be written is tried again here
            proc.stdin.close()
        try:
            code = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            log.warning("the helper that sets the iGPU back to 0 did not end; stopped it")
            proc.kill()  # the run has cleaned up: it has nothing left to do
            code = proc.wait()
        if code > 0:
            log.warning("iGPU guard ended with code %d", code)


def start(argv: list[str] | None = None) -> Guard:
    """Start it and wait until it can do its work; OSError when it cannot.

    It ends with this process: its input closes then, however that happens."""
    # Where this process finds its modules: a launcher can add places that are not in the environment.
    paths = [str(Path(__file__).resolve().parents[2]), *(p for p in sys.path if os.path.isabs(p))]
    errors = tempfile.TemporaryFile()  # noqa: SIM115  (the other process keeps it open)
    proc = subprocess.Popen(
        argv or [sys.executable, "-m", "corecycler.tuner.igpu_guard"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=errors,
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
        errors.seek(0)
        why = errors.read().decode(errors="replace").strip().rpartition("\n")[2]
        errors.close()
        raise OSError("it did not get ready" + (f" ({why})" if why else ""))
    errors.close()
    return Guard(proc)


def watch(stream, zen, sleep=time.sleep, failed=lambda _text: None, clock=time.monotonic) -> bool:
    """Wait for the end of the run; True when something had to be put back.
    ``failed`` gets the text when the iGPU could not be set back to 0."""
    if stream.read().endswith(DONE):
        return False
    lock = svc.acquire_tuner_lock(LOCK_WAIT_MS)
    if lock is None:  # ZenWatt runs again and tunes, or looks after it itself
        log.info("iGPU guard: another run holds the tuner lock and looks after the iGPU")
        return False
    try:
        boot = igt.boot_id()
        st = igt.load_state()
        off_zero, ok, notes = igt.left_off_zero(st, boot), True, []
        if off_zero:
            value = (st.inflight or {}).get("value")
            during = "an iGPU tuning run" if value is None else f"the test at {value}"
            ok, msg = _set_zero(zen, sleep, clock)
            if ok:
                igt.left_dealt_with(0)
                notes.append(f"ZenWatt ended during {during}. The iGPU was set back to 0 right after.")
            else:
                notes.append(f"ZenWatt ended during {during}. The iGPU could not be set back to 0 right after: {msg}")
                failed(
                    f"ZenWatt ended during {during}, and the iGPU could not be set back to 0. The tested value may "
                    "still be set. Restart the PC, or open ZenWatt, which tries again."
                )
        st = igt.load_state() or st
        if st is None:
            return False
        if ok and (line := igt.put_clock_back(st, boot)):
            notes.append(line + ".")
        if not notes:
            return False
        log.log(logging.WARNING if ok else logging.ERROR, "%s", " ".join(notes))
        st.note = " ".join([*([] if off_zero or not st.note else [st.note]), *notes])
        try:
            igt.save_state(st)
        except OSError as e:
            log.error("iGPU tuning state not saved: %s", e)
        return ok
    finally:
        lock.unlock()


def _set_zero(zen, sleep, clock) -> tuple[bool, str]:
    until, msg = clock() + GIVE_UP_S, ""
    for left in reversed(range(TRIES)):
        ok, msg = zen.run_write(igt.co_args(0), prompt=False)
        if ok:
            return True, msg
        log.error("iGPU not set back to 0: %s", msg)
        if not left or clock() > until:
            break
        sleep(RETRY_S)
    return False, msg


def main() -> int:
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):  # a logout: ZenWatt cleans up first
        signal.signal(sig, signal.SIG_IGN)
    from PySide6.QtCore import QLockFile  # noqa: F401  (needed later: fail now, while somebody can say so)

    from corecycler.config import tools
    from corecycler.main import setup_logging
    from corecycler.notify import desktop_notify
    from corecycler.power.zensmu import ZenSmu

    tools.load_configured_paths()
    said = b""
    if "--now" not in sys.argv[1:]:
        sys.stdout.buffer.write(READY)
        sys.stdout.close()
        said = sys.stdin.buffer.read()
        if said.endswith(DONE):
            return 0
        try:
            setup_logging()  # only now: ZenWatt writes the same file while it runs
        except Exception as e:
            log.error("no log file: %s", e)
    trouble: list[str] = []
    watch(io.BytesIO(said), ZenSmu(), failed=trouble.append)
    for text in trouble:
        desktop_notify("iGPU tuning", text, urgency="critical")
    return 1 if trouble else 0


if __name__ == "__main__":
    sys.exit(main())
