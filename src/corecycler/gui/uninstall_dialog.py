"""The question before ZenWatt uninstalls itself, with the pages where settings go back to default first."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStyle,
    QVBoxLayout,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from concurrent.futures import Future

log = logging.getLogger(__name__)

LOOK_S = 2.0  # how long the question may wait for CoolerControl and LACT
NOT_RESET = "Fan and graphics card settings are not reset by uninstalling."


@dataclass(frozen=True)
class Place:
    """A page that can set something back to default. ``look`` runs at once and answers later: what there is to
    set back, or nothing."""

    label: str
    tip: str
    look: Callable[[], Future]
    open: Callable[[object], None]
    note: str = ""  # what stays, when NOT_RESET does not say it


def on_thread(fn: Callable[[], object]) -> Future:
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(fn)
    pool.shutdown(wait=False)
    return future


def found(places: list[Place], seconds: float = LOOK_S) -> list[tuple[Place, object]]:
    """The places with something to set back now. One that fails or takes too long is left out."""
    asked = [(p, p.look()) for p in places]
    end = time.monotonic() + seconds
    QApplication.setOverrideCursor(Qt.CursorShape.BusyCursor)
    try:
        loop, tick = QEventLoop(), QTimer()
        tick.timeout.connect(
            lambda: loop.quit() if time.monotonic() > end or all(f.done() for _, f in asked) else None
        )
        tick.start(20)
        loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        tick.stop()
    finally:
        QApplication.restoreOverrideCursor()
    out = []
    for place, future in asked:
        if not future.done():
            future.cancel()
        elif error := future.exception():
            log.info("%s: nothing to set back is known: %s", place.label, error)
        elif target := future.result():
            out.append((place, target))
    return out


class UninstallDialog(QDialog):
    """Only the Uninstall button accepts. A page button closes the question with ``chosen`` set."""

    def __init__(self, text: str, places: list[tuple[Place, object]], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Uninstall ZenWatt")
        self.chosen: tuple[Place, object] | None = None
        column = QVBoxLayout(self)
        column.setSpacing(12)
        note = " ".join([NOT_RESET, *(p.note for p, _ in places if p.note)])
        note += (" To set them back first, open their page; nothing is uninstalled then." if places else "")
        for part in (text, note):
            label = QLabel(part)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setMinimumWidth(460)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            column.addWidget(label)
        self.page_buttons: list[QPushButton] = []
        if places:
            row = QHBoxLayout()
            icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DialogOpenButton)
            for place in places:
                button = QPushButton(icon, place[0].label.replace("&", "&&"))
                button.setToolTip(place[0].tip)
                button.setAccessibleDescription(place[0].tip)
                button.setAutoDefault(False)
                button.clicked.connect(lambda _c=False, p=place: self._choose(p))
                row.addWidget(button)
                self.page_buttons.append(button)
            row.addStretch(1)
            column.addLayout(row)
        box = QDialogButtonBox()
        self.uninstall_btn = box.addButton("Uninstall", QDialogButtonBox.ButtonRole.AcceptRole)
        self.uninstall_btn.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_TrashIcon))
        self.uninstall_btn.setToolTip("Uninstall ZenWatt now")
        self.uninstall_btn.setAutoDefault(False)
        self.cancel_btn = box.addButton(QDialogButtonBox.StandardButton.Cancel)
        self.cancel_btn.setToolTip("Keep ZenWatt")
        self.cancel_btn.setDefault(True)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        column.addWidget(box)
        self.cancel_btn.setFocus()  # once it is in the window, else the first button gets it

    def _choose(self, place: tuple[Place, object]) -> None:
        self.chosen = place
        self.reject()


def ask(text: str, places: list[Place], parent=None) -> bool:
    """True only when Uninstall was pressed. A page button opens that page instead."""
    dialog = UninstallDialog(text, found(places), parent)
    sure = dialog.exec() == QDialog.DialogCode.Accepted
    if dialog.chosen is not None:
        place, target = dialog.chosen
        place.open(target)
        return False
    return sure
