"""The "CPU figures" group: one button that reads every figure ZenSMU offers, after a password."""

from __future__ import annotations

import contextlib
import threading
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QGridLayout, QGroupBox, QHBoxLayout, QLabel, QPushButton, QStyle, QVBoxLayout, QWidget

from corecycler import access
from corecycler.gui import access_dialog
from corecycler.gui.style import theme
from corecycler.power import cpu_figures as cf

if TYPE_CHECKING:
    from corecycler.power.zensmu import ZenSmu

COLUMNS = 3  # sections side by side


def _label(text: str, muted: bool = False, bold: bool = False) -> QLabel:
    lab = QLabel(text)
    lab.setTextFormat(Qt.TextFormat.PlainText)
    lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    style = (f"color: {theme.COLOR_MUTED};" if muted else "") + ("font-weight: bold;" if bold else "")
    lab.setStyleSheet(style)
    return lab


def _section(sec: cf.Section) -> QWidget:
    """A titled group: rows of label and value, cores several to a line, or a table."""
    w = QWidget()
    w.setAccessibleName(sec.title)
    grid = QGridLayout(w)
    grid.setContentsMargins(0, 0, 12, 8)
    grid.setHorizontalSpacing(16)
    grid.setVerticalSpacing(3)
    grid.addWidget(_label(sec.title, bold=True), 0, 0, 1, -1)
    line = 1
    if sec.note:
        note = _label(sec.note, muted=True)
        note.setWordWrap(True)
        grid.addWidget(note, line, 0, 1, -1)
        line += 1
    if sec.table is not None:
        heads, names, cells = sec.table
        for col, head in enumerate(heads, 1):
            grid.addWidget(_label(head, muted=True), line, col)
        for row, (name, values) in enumerate(zip(names, cells, strict=True), line + 1):
            grid.addWidget(_label(name, muted=True), row, 0)
            for col, value in enumerate(values, 1):
                grid.addWidget(_label(value), row, col)
        grid.setColumnStretch(len(heads) + 1, 1)
    elif sec.per_line > 1:
        for i, (name, value) in enumerate(sec.rows):
            row, col = divmod(i, sec.per_line)
            grid.addWidget(_label(name, muted=True), line + 2 * row, col)
            grid.addWidget(_label(value), line + 2 * row + 1, col)
        grid.setColumnStretch(sec.per_line, 1)
    else:
        for row, (name, value) in enumerate(sec.rows, line):
            grid.addWidget(_label(name, muted=True), row, 0, Qt.AlignmentFlag.AlignTop)
            val = _label(value)
            val.setWordWrap(True)
            grid.addWidget(val, row, 1)
        grid.setColumnStretch(1, 1)
    grid.setRowStretch(grid.rowCount(), 1)
    return w


class CpuFiguresBox(QGroupBox):
    """Shows exactly what cpu_figures.view() says for the current step."""

    read = Signal(object)  # PboInfo of a finished reading
    _ended = Signal(str, object)

    def __init__(self, zen: ZenSmu) -> None:
        super().__init__("CPU figures")
        self._zen = zen
        self._caps: frozenset[str] = frozenset()
        self._known_cpu = False
        self._checking = False
        self._last = cf.Step.READY  # how the last reading ended
        self._why = ""
        self._read_at = ""
        self._changed = False  # a setting was changed after the figures shown were read
        self._changed_meanwhile = False
        self.step = cf.Step.READY
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.button = QPushButton(self.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload), "")
        self.button.clicked.connect(self._clicked)
        row.addWidget(self.button)
        self.status = _label("")
        self.status.setWordWrap(True)
        row.addWidget(self.status, 1)
        v.addLayout(row)
        self._layout = v
        self._shown: QWidget | None = None
        self._ended.connect(self._on_ended)

    def set_cpu(self, caps: frozenset[str], known_cpu: bool, checking: bool) -> None:
        self._caps, self._known_cpu, self._checking = caps, known_cpu, checking
        self.refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()  # hardware access may have been set up elsewhere

    def settings_changed(self) -> None:
        self._changed = self._changed_meanwhile = True
        self._show()

    def refresh(self) -> None:
        """Look again at what is installed, and show what works now."""
        if self.step is not cf.Step.READING:
            self.step = self._blocked() or self._last
        self._show()

    def _blocked(self) -> cf.Step | None:
        return cf.blocked(self._zen.available(), self._checking, self._caps, self._known_cpu, access.detect())

    def _show(self) -> None:
        now = cf.view(self.step, self._read_at, self._why, self._changed)
        self.status.setText(now.status)
        self.status.setStyleSheet(f"color: {theme.COLOR_FAIL};" if now.bad else "")
        self.button.setText(now.label)
        self.button.setToolTip(now.tip)
        self.button.setAccessibleDescription(now.tip)
        self.button.setEnabled(now.enabled)

    def _clicked(self) -> None:
        offered = cf.view(self.step).action
        self.refresh()  # what was offered may no longer be what is needed
        now = cf.view(self.step)
        if not now.enabled or now.action != offered:
            return
        if now.action == cf.SETUP:
            access_dialog.open_dialog(self, "read all CPU figures")
            self._last = cf.Step.DONE if self._read_at else cf.Step.READY
            self.refresh()
            return
        self.step = cf.Step.READING
        self._changed_meanwhile = False
        self._show()

        def work() -> None:
            outcome, answer = self._zen.read_all()
            with contextlib.suppress(RuntimeError):  # page already deleted
                self._ended.emit(outcome, answer)

        threading.Thread(target=work, daemon=True).start()

    def _on_ended(self, outcome: str, answer: object) -> None:
        self.step = self._last = cf.OUTCOMES[outcome]
        self._why = answer if isinstance(answer, str) else ""
        if self.step is cf.Step.DONE:
            found = cf.figures(answer)
            self._read_at = time.strftime("%H:%M:%S on %d %b")
            self._changed = self._changed_meanwhile
            self._fill(found.sections)
            self.read.emit(found.pbo)
        self._show()

    def _fill(self, sections: tuple[cf.Section, ...]) -> None:
        host = QWidget()
        grid = QGridLayout(host)
        grid.setContentsMargins(0, 6, 0, 0)
        row = col = 0
        for sec in sections:
            wide = sec.per_line > 1
            if wide and col:
                row, col = row + 1, 0
            grid.addWidget(_section(sec), row, col, 1, COLUMNS if wide else 1)
            col = COLUMNS if wide else col + 1
            if col >= COLUMNS:
                row, col = row + 1, 0
        for c in range(COLUMNS):
            grid.setColumnStretch(c, 1)
        if self._shown is not None:
            self._layout.removeWidget(self._shown)
            self._shown.deleteLater()
        self._shown = host
        self._layout.addWidget(host)
