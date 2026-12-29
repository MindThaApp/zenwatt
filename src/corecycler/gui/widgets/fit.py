"""Full-height tables and text boxes, plus the one-page-per-tab scroll layout.

Every main-window tab is a single page that scrolls as a whole. Tables and
read-only text boxes inside it show all of their rows or lines (no scrollbar
of their own). A thin handle along the bottom edge lets the user make a
section shorter on purpose; it then gets its own scrollbar until the handle
is dragged back to full height or double-clicked.
"""

from __future__ import annotations

import logging

import shiboken6
from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractScrollArea,
    QApplication,
    QFrame,
    QPlainTextEdit,
    QScrollArea,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from corecycler.config.settings import load_settings, save_settings

log = logging.getLogger(__name__)

HANDLE_HEIGHT = 6
MIN_CAPPED_HEIGHT = 48
_HANDLE_TIP = "Drag to make this section shorter; double-click to show it in full"


def page_layout(tab: QWidget, margins: tuple[int, int, int, int] = (0, 0, 0, 0)) -> QVBoxLayout:
    """Make ``tab`` one page that scrolls as a whole; returns the layout to fill.

    The scroll area is kept on ``tab.page_scroll``. Horizontal scrolling only
    appears when the content really cannot shrink to the window width.
    """
    outer = QVBoxLayout(tab)
    outer.setContentsMargins(0, 0, 0, 0)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    inner = QWidget()
    inner.setObjectName("pageContent")
    scroll.setWidget(inner)
    outer.addWidget(scroll)
    tab.page_scroll = scroll  # type: ignore[attr-defined]
    layout = QVBoxLayout(inner)
    layout.setContentsMargins(*margins)
    return layout


class _Handle(QFrame):
    def __init__(self, ctl: _Fit) -> None:
        super().__init__(ctl.view)
        self._ctl = ctl
        self.setFixedHeight(HANDLE_HEIGHT)
        self.setCursor(Qt.CursorShape.SizeVerCursor)
        self.setToolTip(_HANDLE_TIP)
        self.setObjectName("sectionHandle")
        self.setStyleSheet("#sectionHandle { background: transparent; border: none; }")
        self._dragging = False

    def mousePressEvent(self, e) -> None:  # noqa: N802
        self._dragging = e.button() == Qt.MouseButton.LeftButton
        e.accept()

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._dragging:
            y = self._ctl.view.mapFromGlobal(e.globalPosition().toPoint()).y()
            self._ctl.drag_to(y + HANDLE_HEIGHT // 2)
        e.accept()

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if self._dragging:
            self._dragging = False
            self._ctl.persist()
        e.accept()

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        self._dragging = False
        self._ctl.clear_cap()
        self._ctl.persist()
        e.accept()

    def enterEvent(self, e) -> None:  # noqa: N802
        self.setStyleSheet("#sectionHandle { background: rgba(128,128,128,90); border: none; }")
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:  # noqa: N802
        self.setStyleSheet("#sectionHandle { background: transparent; border: none; }")
        super().leaveEvent(e)


class _Fit(QObject):
    def __init__(self, view: QAbstractScrollArea, key: str | None) -> None:
        super().__init__(view)
        self.view = view
        self.key = key
        self.cap: int | None = None
        self._pending = False
        self._width = -1
        self.handle = _Handle(self)
        view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.installEventFilter(self)
        view.viewport().installEventFilter(self)
        if isinstance(view, QAbstractItemView):
            model = view.model()
            if model is not None:
                for sig in (model.rowsInserted, model.rowsRemoved, model.modelReset, model.layoutChanged):
                    sig.connect(self.schedule)
            view.verticalHeader().sectionResized.connect(self.schedule)
            view.horizontalHeader().geometriesChanged.connect(self.schedule)
        elif isinstance(view, QPlainTextEdit | QTextEdit):
            view.document().documentLayout().documentSizeChanged.connect(self.schedule)
            view.document().contentsChanged.connect(self.schedule)
        if key:
            try:
                saved = load_settings().section_heights.get(key)
            except OSError:
                log.warning("Could not read saved section heights", exc_info=True)
                saved = None
            if isinstance(saved, int) and saved >= MIN_CAPPED_HEIGHT:
                self.cap = saved
        self.fit()

    # -- measuring -------------------------------------------------------

    def full_height(self) -> int:
        v = self.view
        frame = 2 * v.frameWidth()
        hbar = v.horizontalScrollBar()
        hbar_h = hbar.sizeHint().height() if hbar.maximum() > 0 or hbar.isVisible() else 0
        if isinstance(v, QAbstractItemView):
            hh = v.horizontalHeader()  # type: ignore[attr-defined]
            head = 0 if hh.isHidden() else hh.sizeHint().height()
            body = v.verticalHeader().length()  # type: ignore[attr-defined]
            return head + body + frame + hbar_h + HANDLE_HEIGHT
        doc = v.document()  # type: ignore[attr-defined]
        if isinstance(v, QPlainTextEdit):
            lines = max(1, int(doc.documentLayout().documentSize().height()))
            text_h = lines * v.fontMetrics().lineSpacing() + 2 * doc.documentMargin()
        else:
            text_h = doc.size().height()
        return int(text_h) + frame + hbar_h + HANDLE_HEIGHT + 2

    def schedule(self, *_a) -> None:
        if not self._pending:
            self._pending = True
            QTimer.singleShot(0, self._run)

    def _run(self) -> None:
        self._pending = False
        if not shiboken6.isValid(self.view):
            return
        self.fit()

    def fit(self) -> None:
        full = self.full_height()
        capped = self.cap is not None and self.cap < full
        h = self.cap if capped and self.cap is not None else full
        self.view.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded if capped else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        if self.view.height() != h or self.view.minimumHeight() != h:
            self.view.setFixedHeight(h)
        self.place_handle()

    def place_handle(self) -> None:
        v = self.view
        hbar = v.horizontalScrollBar()
        hbar_h = hbar.height() if hbar.isVisible() else 0
        self.handle.setGeometry(0, v.height() - HANDLE_HEIGHT - hbar_h, max(0, v.width()), HANDLE_HEIGHT)
        self.handle.raise_()

    # -- user cap --------------------------------------------------------

    def drag_to(self, height: int) -> None:
        full = self.full_height()
        if height >= full - 2:
            self.cap = None
        else:
            self.cap = max(MIN_CAPPED_HEIGHT, height)
        self.fit()

    def clear_cap(self) -> None:
        self.cap = None
        self.fit()

    def persist(self) -> None:
        if not self.key:
            return
        try:
            s = load_settings()
            if self.cap is None:
                s.section_heights.pop(self.key, None)
            else:
                s.section_heights[self.key] = int(self.cap)
            save_settings(s)
        except OSError:
            log.warning("Could not save section height", exc_info=True)

    # -- events ----------------------------------------------------------

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        t = event.type()
        if "view" not in self.__dict__:  # an event while Python is clearing it away
            return False
        if obj is self.view:
            if t == QEvent.Type.Resize:
                self.place_handle()
                if self.view.width() != self._width:
                    self._width = self.view.width()
                    self.schedule()  # wrapping / scrollbar need may change with width
            elif t in (QEvent.Type.Show, QEvent.Type.FontChange, QEvent.Type.StyleChange):
                self.schedule()
        elif t == QEvent.Type.Wheel and self.cap is None:
            parent = self.view.parentWidget()
            while parent is not None and not isinstance(parent, QAbstractScrollArea):
                parent = parent.parentWidget()
            if parent is not None:
                QApplication.sendEvent(parent.viewport(), event)
                return True
        return False


def fit_to_contents(view: QAbstractScrollArea, key: str | None = None) -> None:
    """Show every row/line of ``view``; recompute whenever its contents change.

    ``key`` is a stable section name; when given, a user-made shorter height is
    remembered across restarts. Call ``refit(view)`` to measure immediately.
    """
    if getattr(view, "_fit", None) is None:
        view._fit = _Fit(view, key)  # type: ignore[attr-defined]


def refit(view: QAbstractScrollArea) -> None:
    ctl = getattr(view, "_fit", None)
    if ctl is not None:
        ctl.fit()


def clear_section_cap(view: QAbstractScrollArea) -> None:
    """Show ``view`` in full again and forget its saved shorter height."""
    ctl = getattr(view, "_fit", None)
    if ctl is not None:
        ctl.clear_cap()
        ctl.persist()
