"""The bar over the pages when a CPU tuning run ended without cleaning up."""

from __future__ import annotations

import contextlib
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from corecycler import service as svc
from corecycler.gui.style import theme
from corecycler.tuner import persistence as tp
from corecycler.tuner.cores_before import CoresBefore, values_text
from corecycler.tuner.session_limits import LimitsBefore

TIP = "Sets the core values from before the tuning again, then its Fmax and power limits if it changed those."
BUSY = "Stop the running test first."


class LeftoverCores(QWidget):
    """Says which test values are still in force; only its button changes them."""

    def __init__(self, db, smu, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._db, self._smu = db, smu
        self._record = CoresBefore()
        self.setObjectName("leftoverCores")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet(
            f"#leftoverCores {{ background: {theme.BG_WARN}; border-bottom: 1px solid {theme.COLOR_WARN}; }}"
            f"#leftoverCores QLabel {{ color: {theme.COLOR_TEXT_BRIGHT}; }}"
        )
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 4, 6, 4)
        self.text = QLabel("")
        self.text.setWordWrap(True)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(self.text, stretch=1)
        self.button = QPushButton("Put back")
        self.button.clicked.connect(self._put_back)
        row.addWidget(self.button)
        self.set_busy(False)
        self.hide()

    def set_busy(self, busy: bool) -> None:
        self.button.setEnabled(not busy)
        self.button.setToolTip(BUSY if busy else TIP)

    def refresh(self) -> None:
        """Look again. Touches the hardware only to read, and only when a run left a record."""
        if self._db is None or self._smu is None or self._record.load() is None:
            self.hide()
            return
        lock = svc.acquire_tuner_lock()
        if lock is None:  # a run is going on: its values are meant to be there
            self.hide()
            return
        try:
            self._show(self._record.find(self._smu))
        finally:
            lock.unlock()

    def _show(self, found, failed: str = "") -> None:
        if found is None:
            self.hide()
            return
        if found.live:
            self.text.setText(
                f"{failed}The last CPU tuning ended or was paused without putting the core values back. Still set: "
                f"{values_text(found.live)}. Before the tuning: {values_text(found.before)}. "
                "Values that were not tested yet can crash the PC."
            )
        else:
            self.text.setText(
                "The last CPU tuning ended or was paused without putting the core values back, "
                "and they cannot be read now. "
                "Restart the PC to reset them."
            )
        self.button.setVisible(bool(found.live))
        self.show()

    def _say(self, text: str) -> None:
        self.text.setText(text)
        self.button.hide()
        self.show()

    def _put_back(self) -> None:
        lock = svc.acquire_tuner_lock()
        if lock is None:
            self._say("Another tuning run holds the cores now, so nothing was changed.")
            return
        try:
            found = self._record.find(self._smu)
            if found is None:
                self._say("The core values have changed since, so nothing was written.")
                return
            if not found.live:
                self._show(found)
                return
            failed = self._record.put_back(self._smu, found)
            if failed:
                names = ", ".join(f"core {c}" for c in failed)
                left = self._record.find(self._smu)
                if left is None:
                    self._say(f"Not put back: {names}. Restart the PC to reset the core values.")
                else:
                    self._show(left, f"Not put back: {names}. ")
                return
            lines = [f"The core values from before the tuning were put back: {values_text(found.before)}."]
            lines += LimitsBefore("cpu").put_back()[1]
            for line in lines:
                self._log(found.session_id, line)
            self._say(" ".join(lines))
        finally:
            lock.unlock()

    def _log(self, session_id: int, line: str) -> None:
        if session_id:
            with contextlib.suppress(sqlite3.Error):  # the history is only a record; the values are back
                tp.log_event(self._db, session_id, line)
