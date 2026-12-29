"""A page that shows another program's local service: polled while visible, asked on one worker thread."""

from __future__ import annotations

import contextlib
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QWidget

from corecycler.gui.style import button_qss, theme

if TYPE_CHECKING:
    from collections.abc import Callable

POLL_MS = 2000
RETRY_MS = 5000
COPIED_MS = 2000


class CommandRow(QWidget):
    """A command the user can run to fix what the page says; hidden without one."""

    copied = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.command = QLineEdit()
        self.command.setReadOnly(True)
        self.command.setAccessibleName("Command to run in a terminal")
        self.copy_btn = QPushButton("Copy command")
        self.copy_btn.setToolTip("Then paste it into a terminal and press Enter")
        self.copy_btn.setStyleSheet(button_qss(theme.BTN_GREEN))
        self.copy_btn.clicked.connect(self._copy)
        self._said = QTimer(self)
        self._said.setSingleShot(True)
        self._said.timeout.connect(lambda: self.copy_btn.setText("Copy command"))
        row.addWidget(self.command, 1)
        row.addWidget(self.copy_btn)
        self.hide()

    def show_command(self, command: str) -> None:
        if command != self.command.text():  # else a poll would drop what the user is selecting
            self.command.setText(command)
        self.setVisible(bool(command))

    def _copy(self) -> None:
        QGuiApplication.clipboard().setText(self.command.text())
        self.copy_btn.setText("Copied")
        self._said.start(COPIED_MS)
        self.copied.emit()


class Notices(QLabel):
    """What the user has to know about the service while the page works; hidden when there is nothing."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWordWrap(True)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setStyleSheet(f"color: {theme.COLOR_WARN};")
        self.hide()

    def show_lines(self, lines: list[str]) -> None:
        text = "\n".join(filter(None, lines))
        if text != self.text():
            self.setText(text)
        self.setVisible(bool(text))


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

    def ask(self, fn: Callable[[], object]) -> Future:
        """*fn* on this page's own thread, between its readings."""
        return self._pool.submit(fn)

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
