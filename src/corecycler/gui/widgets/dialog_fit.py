"""Pop-ups that always show their whole text.

Qt sizes a dialog once, when it opens. Text that arrives later (a longer status
line, a details box) is then squeezed into the old size and overlaps its
neighbours. This grows an open dialog whenever its contents need more room, and
keeps message boxes wide enough for their title bar text.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMessageBox

_SCREEN_MARGIN = 80  # room for the title bar and the desktop's panels
_TITLE_BUTTONS = 130  # icon and window buttons beside the title


def grow_to_fit(dialog: QDialog) -> None:
    """Make ``dialog`` larger, never smaller, until its layout fits (or the screen is full)."""
    layout = dialog.layout()
    if layout is None:
        return
    layout.activate()
    screen = dialog.screen().availableGeometry()
    need = layout.totalMinimumSize()
    width = min(max(dialog.width(), need.width()), screen.width() - _SCREEN_MARGIN)
    height = need.height()
    if layout.hasHeightForWidth():
        height = max(height, layout.totalHeightForWidth(width))
    height = min(max(dialog.height(), height), screen.height() - _SCREEN_MARGIN)
    if width > dialog.width() or height > dialog.height():
        dialog.resize(max(width, dialog.width()), max(height, dialog.height()))


def widen_for_title(box: QMessageBox) -> None:
    """A short message under a long title would cut the title off: keep the text column wide enough."""
    label = box.findChild(QLabel, "qt_msgbox_label")
    if label is None:
        return
    title = box.fontMetrics().horizontalAdvance(box.windowTitle()) + _TITLE_BUTTONS
    beside = 100 if not box.iconPixmap().isNull() else 30  # the icon column and the margins
    want = min(title - beside, 600)
    # Only for text shorter than that: a set width would stop Qt from wrapping a long one.
    if label.sizeHint().width() < want:
        label.setMinimumWidth(want)


class DialogFit(QObject):
    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt override)
        kind = event.type()
        if kind not in (QEvent.Type.Polish, QEvent.Type.LayoutRequest) or not isinstance(obj, QDialog):
            return False
        if isinstance(obj, QMessageBox):  # sizes itself; only its title is not counted
            if kind == QEvent.Type.Polish:
                widen_for_title(obj)
        elif kind == QEvent.Type.LayoutRequest and obj.isVisible():
            grow_to_fit(obj)
        return False


def install(app: QApplication) -> DialogFit:
    """Install app-wide; keep the returned object alive."""
    fit = DialogFit(app)
    app.installEventFilter(fit)
    return fit
