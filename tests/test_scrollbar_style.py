"""App-wide scrollbar stylesheet follows the color scheme."""

from __future__ import annotations

import pytest
from PySide6.QtGui import QPalette

from corecycler.gui import style


def test_rules_use_theme_colors_for_both_schemes():
    for scheme in (style.DARK, style.LIGHT):
        colors = style.resolve(scheme, QPalette())
        qss = style.scrollbar_qss(colors)
        assert "QScrollBar:vertical" in qss and "QScrollBar:horizontal" in qss
        assert "12px" in qss and "32px" in qss
        assert colors["COLOR_MUTED_DARK"] in qss and colors["BG_PANEL"] in qss
        assert "QScrollBar::add-line:vertical" in qss


def test_schemes_differ():
    d = style.scrollbar_qss(style.resolve(style.DARK, QPalette()))
    li = style.scrollbar_qss(style.resolve(style.LIGHT, QPalette()))
    assert d != li


@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_follow_applies_and_updates_on_scheme_change(qapp):
    old = qapp.styleSheet()
    try:
        style.follow(qapp)
        assert "QScrollBar" in qapp.styleSheet()
        style.use_scheme(style.DARK, qapp.palette())
        dark = style.scrollbar_qss(style.theme)
        style.use_scheme(style.LIGHT, qapp.palette())
        assert style.scrollbar_qss(style.theme) != dark
    finally:
        with style._no_collection():
            qapp.setStyleSheet(old)


def test_no_closed_window_is_deleted_while_qt_restyles(monkeypatch):
    """Qt walks a list of all widgets; a garbage collection in between crashed it."""
    import gc

    during = []
    monkeypatch.setattr(style, "_apply_theme", lambda *_a: during.append(gc.isenabled()))
    assert gc.isenabled()
    style.apply_theme(None, "x")
    assert during == [False] and gc.isenabled()
