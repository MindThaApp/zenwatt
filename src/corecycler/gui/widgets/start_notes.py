"""The bar over the pages with what ZenWatt found, or put right, when it started."""

from __future__ import annotations

import contextlib
import logging
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from corecycler.gui.style import theme

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)


class StartNotes(QWidget):
    """Hidden until there is something to say; the user closes it."""

    _found = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._lines: list[str] = []
        self._found.connect(self.add)
        self.setObjectName("startNotes")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet(
            f"#startNotes {{ background: {theme.BG_WARN}; border-bottom: 1px solid {theme.COLOR_WARN}; }}"
            f"#startNotes QLabel {{ color: {theme.COLOR_TEXT_BRIGHT}; }}"
        )
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 4, 6, 4)
        self.text = QLabel("")
        self.text.setWordWrap(True)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(self.text, stretch=1)
        self.close_btn = QPushButton("\u00d7")
        self.close_btn.setFlat(True)
        self.close_btn.setFixedWidth(24)
        self.close_btn.setToolTip("Close this message")
        self.close_btn.clicked.connect(self._close)
        row.addWidget(self.close_btn)
        self.hide()

    def _close(self) -> None:
        self._lines.clear()  # a note that comes later does not bring these back
        self.hide()

    def look(self, notes: Callable[[], list[str]]) -> threading.Thread:
        """Add what ``notes`` finds, without holding up the window: it may run a program."""

        def work() -> None:
            for line in notes():
                with contextlib.suppress(RuntimeError):  # the window is gone
                    self._found.emit(line)

        thread = threading.Thread(target=work, name="start-notes", daemon=True)
        thread.start()
        return thread

    def add(self, line: str) -> None:
        line = line.strip()
        if line and line not in self._lines:
            self._lines.append(line)
            self.text.setText("\n".join(self._lines))
            self.show()


def worth_saying(stale_cap: str | None) -> str:
    """The clock limits' own start-up line, unless it only says that all is as it should be."""
    text = stale_cap or ""
    routine = "earlier boot" in text or (text.endswith("kept in force.") and "Restored" not in text)
    return "" if routine else text


def boot_notes() -> list[str]:
    """What differs from the boot profile without anything on the first page showing it."""
    from corecycler.power.boot_profile import ZENSMU_GUARD_NOTE, BootProfile, co_skip_note, zensmu_guard_tripped
    from corecycler.power.igpu_boot import IgpuBoot

    notes = []
    try:
        profile = BootProfile()
        boot, on = profile.status(), profile.has_units()
        note = co_skip_note(boot) if on else None
        if on and note is None and boot.core_co and zensmu_guard_tripped():  # may ask ZenSMU
            note = ZENSMU_GUARD_NOTE
        if note:
            notes.append(f"Power & Clocks: {note}.")
        igpu = IgpuBoot().status()
        if igpu.enabled and igpu.check_minutes and igpu.paused:
            notes.append(
                "Power & Clocks: the timed re-check of the iGPU clock is paused (after Try now, Panic or an "
                "iGPU test that was cut off). Applying a profile starts it again."
            )
    except Exception as e:
        log.info("boot settings not read at start: %s", e)
    return notes
