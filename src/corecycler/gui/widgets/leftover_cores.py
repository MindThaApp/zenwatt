"""The bar over the pages when a CPU tuning run ended without cleaning up."""

from __future__ import annotations

import contextlib
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from corecycler import service as svc
from corecycler.gui.style import theme
from corecycler.tuner import persistence as tp
from corecycler.tuner.cores_before import CoresBefore, is_dry, users_choice, values_text
from corecycler.tuner.session_limits import LimitsBefore

TIP = (
    "Sets the core values from before the tuning again, then its Fmax and power limits if it changed those. "
    "Limits over 100 W ask for the administrator password."
)
KEEP_TIP = "Leaves the cores at 0 (stock) and forgets the values from before."
BUSY = "Stop the running test first."


def _what(found) -> str:
    return "The last CPU tuning" if found.session_id else "The last undervolt check or CPU tuning"


class LeftoverCores(QWidget):
    """Says which test values are still in force; only its button changes them."""

    def __init__(self, db, smu, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._db, self._smu = db, smu
        self._record = CoresBefore()
        self._limits = (LimitsBefore("cpu"), LimitsBefore("igpu"))
        self._limits_shown = False  # what the button is about: limits, or core values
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
        self.keep = QPushButton("Keep 0")
        self.keep.clicked.connect(self._keep)
        row.addWidget(self.keep)
        self.keep.hide()
        self.set_busy(False)
        self.hide()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.button.setEnabled(not busy)
        self.button.setToolTip(BUSY if busy else TIP)
        self.keep.setEnabled(not busy)
        self.keep.setToolTip(BUSY if busy else KEEP_TIP)

    def refresh(self) -> None:
        """Look again. Touches the hardware only to read, and only when a run left a record."""
        if self._record.load() is None and not any(r.load() is not None for r in self._limits):
            self.hide()
            return
        lock = svc.acquire_tuner_lock(0 if self._busy else svc.START_LOCK_WAIT_MS)
        if lock is None:  # a run is going on: its values are meant to be there
            self.hide()
            return
        try:
            self._record.clear_settled(self._smu)
            found = self._record.find(self._smu)
            if found is not None:
                self._show(found)
            else:
                self._show_limits()
        finally:
            lock.unlock()

    def _show(self, found, failed: str = "") -> None:
        self._limits_shown = False
        self.keep.setVisible(bool(found) and bool(found.live) and not any(found.live.values()))
        if found is None:
            self.hide()
            return
        if found.live:
            if self.keep.isHidden():
                note = "Values that were not tested yet can crash the PC."
            else:
                note = "0 is stock and safe. If you chose it yourself, press Keep 0."
            if getattr(self._smu, "trust_writes", False) is True:
                note += (
                    " They cannot be read back on this processor: if you changed them outside ZenWatt since, "
                    "do not press Put back."
                )
            self.text.setText(
                f"{failed}{_what(found)} ended or was paused without putting the core values back. Still set: "
                f"{values_text(found.live)}. Before that: {values_text(found.before)}. {note}"
            )
        else:
            self.text.setText(
                f"{_what(found)} ended or was paused without putting the core values back, "
                "and they cannot be read now. "
                "Restart the PC to reset them."
            )
        self.button.setVisible(bool(found.live))
        self.show()

    def _left_limits(self) -> list[tuple[LimitsBefore, str, bool]]:
        """Limits a run left, where nothing it tested is applied any more."""
        if self._record.unclear(self._smu) or self._record.find(self._smu) is not None:
            return []  # its limits may be all that keeps a tested value stable
        found = []
        for limits in self._limits:
            rec = limits.load()
            if rec is None or (limits.owner == "igpu" and rec.get("igpu_at_zero") is not True):
                continue
            earlier, unsure = limits.left()
            if earlier or unsure:
                found.append((limits, earlier, unsure))
        return found

    def _show_limits(self, failed: str = "") -> None:
        self.keep.hide()
        left = self._left_limits()
        if not left and self._record.unclear(self._smu):
            self._limits_shown = True
            self._say(
                f"{failed + ' ' if failed else ''}A CPU tuning or undervolt check ended without cleaning up. "
                "Core values it tested, and any limits of its own, may still be set. Restart the PC to reset them."
            )
            return
        if not left:
            self.hide()
            return
        earlier = "; ".join(text for _, text, _ in left if text)
        parts = [failed] if failed else []
        if earlier:
            parts.append(f"Fmax or power limits of a tuning session are still set. Before the session: {earlier}.")
        if any(unsure for _, _, unsure in left):
            parts.append(
                "Fmax or power limits of a tuning session may still be set, but they cannot be read now. "
                "Sleep or a restart resets them."
            )
        self._limits_shown = True
        self.text.setText(" ".join(parts))
        self.button.setVisible(bool(earlier))
        self.show()

    def _put_limits_back(self) -> None:
        """Checks again before it writes: what changed since the look stays."""
        done, failed = [], []
        for limits, _, _ in self._left_limits():
            ok, lines = limits.put_back()
            (done if ok else failed).extend(lines)
        if failed:
            self._show_limits(" ".join(done + failed))
        else:
            self._say(" ".join(done) or "The limits have changed since the session, so nothing was written.")

    def _keep(self) -> None:
        lock = svc.acquire_tuner_lock(svc.START_LOCK_WAIT_MS)
        if lock is None:
            self._say("Another tuning run holds the cores now, so nothing was changed.")
            return
        try:
            found = self._record.find(self._smu)
            if found is not None and is_dry(self._smu):
                self._show(found, "Dry Run is on (Curve Optimizer tab), so nothing was changed. ")
                return
            if found is not None and found.live and not any(found.live.values()):
                users_choice(self._smu, found.live)
        finally:
            lock.unlock()
        self.refresh()

    def _say(self, text: str) -> None:
        self.keep.hide()
        self.text.setText(text)
        self.button.hide()
        self.show()

    def _put_back(self) -> None:
        lock = svc.acquire_tuner_lock(svc.START_LOCK_WAIT_MS)
        if lock is None:
            self._say("Another tuning run holds the cores now, so nothing was changed.")
            return
        try:
            if self._limits_shown:
                self._put_limits_back()
                return
            found = self._record.find(self._smu)
            if found is None:
                self._say("The core values have changed since, so nothing was written.")
                return
            if not found.live:
                self._show(found)
                return
            if is_dry(self._smu):
                self._show(found, "Dry Run is on (Curve Optimizer tab), so nothing was written. ")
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
            lines = [f"The earlier core values were put back: {values_text(found.before)}."]
            lines += LimitsBefore("cpu").put_back()[1]
            for line in lines:
                self._log(found.session_id, line)
            self._say(" ".join(lines))
        finally:
            lock.unlock()

    def _log(self, session_id: int, line: str) -> None:
        if session_id and self._db is not None:
            with contextlib.suppress(sqlite3.Error):  # the history is only a record; the values are back
                tp.log_event(self._db, session_id, line)
