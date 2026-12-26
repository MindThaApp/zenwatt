"""Periodic re-apply of trust-mode CO values.

In trust-writes mode the app cannot read CO back, so it cannot notice when
firmware drops the values (e.g. after S3 sleep). The re-applier re-sends the
shadow store every N minutes on a daemon thread; the driver's SMU lock keeps
each pass from interleaving with a tuner write.
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .driver import RyzenSMU

log = logging.getLogger(__name__)


class CoReapplier:
    """Re-sends ``smu.reapply_shadow()`` every ``minutes`` until stopped."""

    def __init__(self, smu: RyzenSMU, minutes: float) -> None:
        self._smu = smu
        self._interval = float(minutes) * 60.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running or self._interval <= 0:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="co-reapply", daemon=True)
        self._thread.start()
        log.info("CO re-apply every %g min started", self._interval / 60.0)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _send(self) -> bool:
        from corecycler import service
        from corecycler.tuner.cores_before import CoresBefore, is_dry

        if is_dry(self._smu):  # nothing is sent, so nothing is dealt with either
            return True
        record = CoresBefore()
        lock = service.acquire_tuner_lock()
        if lock is None:
            if record.ours() and not record.slept():  # this program's own run: the driver keeps the two apart
                skip = record.foreign()
                return self._smu.reapply_shadow(skip) if skip else self._smu.reapply_shadow()
            log.info("CO re-apply left out: a run holds the cores and sets them itself")
            return True
        try:
            if record.in_force():
                log.info("CO re-apply left out: an unfinished run may have left untested values")
                return True
            todo = record.settle(self._smu)
            # What the re-apply would not send: a 0, and any value it does not hold (its file can be missing).
            held = self._smu.shadow_offsets() if todo else {}
            missing = {c: v for c, v in todo.items() if v == 0 or held.get(c) != v}
            if missing:  # first in the file, so that a core that refuses its value does not count as 0 next time
                self._smu.remember_co({**held, **todo})
            failed = self._smu.set_co_offsets(missing) if missing else []
            ok = self._smu.reapply_shadow(failed) if failed else self._smu.reapply_shadow()
            if ok and not failed and todo:
                record.drop()
            return ok and not failed
        finally:
            lock.unlock()

    def run_once(self) -> bool:
        try:
            ok = self._send()
        except Exception:
            log.exception("CO re-apply failed")
            return False
        if ok:
            log.debug("CO re-apply pass done: %s", self._smu.shadow_offsets())
        else:
            log.warning("CO re-apply: the SMU rejected one or more writes")
        return ok

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            if self._smu.trust_writes:
                self.run_once()


def start_reapplier(smu: RyzenSMU | None, enabled: bool, minutes: float) -> CoReapplier | None:
    """Start a re-applier when trust mode is on and ``minutes`` > 0, else None."""
    if smu is None or not enabled or minutes <= 0:
        return None
    reapplier = CoReapplier(smu, minutes)
    reapplier.start()
    return reapplier
