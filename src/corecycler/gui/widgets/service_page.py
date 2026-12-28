"""A page that shows another program's local service: polled while visible, asked on one worker thread."""

from __future__ import annotations

import contextlib
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QWidget

if TYPE_CHECKING:
    from collections.abc import Callable

POLL_MS = 2000
RETRY_MS = 5000


class ServicePage(QWidget):
    """Subclasses give ``refresh`` and ``_on_finished``; a slow or missing service never blocks the window."""

    _finished = Signal(str, object, object)  # what ran, its result, the error or None

    def __init__(self, name: str, parent=None):
        super().__init__(parent)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
        self._finished.connect(self._on_finished)
        self._poll = QTimer(self)
        self._poll.timeout.connect(self.refresh)

    def refresh(self) -> None:
        raise NotImplementedError

    def _on_finished(self, what: str, result, error) -> None:
        raise NotImplementedError

    def _run(self, what: str, fn: Callable[[], object]) -> None:
        def job() -> None:
            result, error = None, None
            try:
                result = fn()
            except Exception as e:
                error = e
            with contextlib.suppress(RuntimeError):  # the page is gone
                self._finished.emit(what, result, error)

        with contextlib.suppress(RuntimeError):  # shut down
            self._pool.submit(job)

    def _poll_every(self, ms: int) -> None:
        if self._poll.isActive():
            self._poll.setInterval(ms)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._poll.start(POLL_MS)
        self.refresh()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._poll.stop()

    def shutdown(self) -> None:
        self._poll.stop()
        self._pool.shutdown(wait=False, cancel_futures=True)
