"""Full-height tables and text boxes with a drag handle to make them shorter."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QTableWidget, QWidget

from corecycler.config import settings as cfg
from corecycler.gui.widgets.fit import HANDLE_HEIGHT, fit_to_contents, page_layout, refit


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _config(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "CONFIG_DIR", tmp_path)


def _table(rows: int = 30) -> QTableWidget:
    t = QTableWidget(rows, 2)
    fit_to_contents(t, "test.table")
    t.resize(300, 100)
    t.show()
    QApplication.processEvents()
    return t


def _mouse(widget, kind, pos: QPoint) -> None:
    glob = widget.mapToGlobal(pos)
    ev = QMouseEvent(
        kind,
        QPointF(pos),
        QPointF(glob),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(widget, ev)


def test_default_is_full_height_without_scrollbar(qapp):
    t = _table()
    assert t.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert t.height() >= t.verticalHeader().length() + t.horizontalHeader().height()
    t.setRowCount(5)
    QApplication.processEvents()
    assert t.height() < 400  # follows the row count
    t.setRowCount(0)
    QApplication.processEvents()
    assert t.height() <= t.horizontalHeader().height() + 2 * t.frameWidth() + HANDLE_HEIGHT + 2


def test_text_box_shows_every_line(qapp):
    box = QPlainTextEdit()
    fit_to_contents(box)
    box.resize(300, 50)
    box.show()
    box.setPlainText("\n".join(str(i) for i in range(40)))
    QApplication.processEvents()
    assert box.height() >= 40 * box.fontMetrics().lineSpacing()
    assert box.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff


def test_drag_caps_height_and_double_click_restores(qapp):
    t = _table()
    full = t.height()
    h = t._fit.handle
    mid = QPoint(h.width() // 2, 2)
    _mouse(h, QEvent.Type.MouseButtonPress, mid)
    _mouse(h, QEvent.Type.MouseMove, QPoint(mid.x(), mid.y() - 200))
    _mouse(h, QEvent.Type.MouseButtonRelease, mid)
    assert t.height() < full
    assert t.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert cfg.load_settings().section_heights["test.table"] == t.height()
    _mouse(h, QEvent.Type.MouseButtonDblClick, mid)
    assert t.height() == full
    assert t.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert "test.table" not in cfg.load_settings().section_heights


def test_dragging_back_to_full_height_removes_the_cap(qapp):
    t = _table()
    full = t.height()
    t._fit.drag_to(100)
    assert t.height() == 100
    t._fit.drag_to(full + 50)
    assert t.height() == full
    assert t.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff


def test_saved_cap_is_applied_on_install(qapp):
    s = cfg.load_settings()
    s.section_heights["test.table"] = 120
    cfg.save_settings(s)
    t = _table()
    assert t.height() == 120
    assert t.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    refit(t)


def test_page_layout_gives_one_scrolling_page(qapp):
    tab = QWidget()
    lay = page_layout(tab)
    lay.addWidget(QWidget())
    assert tab.page_scroll.widget().layout() is lay
    assert tab.page_scroll.widgetResizable()


def test_scheduled_refit_ignores_deleted_view(qapp):
    import shiboken6

    t = _table(rows=4)
    ctl = t._fit
    ctl.schedule()
    assert ctl._pending
    shiboken6.delete(t)
    QApplication.processEvents()
    assert not ctl._pending
