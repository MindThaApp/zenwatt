"""Text in the monitor, tables and pop-ups is shown whole, also in the smallest window."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMessageBox, QPushButton, QTableWidget, QVBoxLayout

from corecycler.gui import main_window, style
from corecycler.gui.co_effect_dialog import CoEffectDialog
from corecycler.gui.widgets import dialog_fit
from corecycler.gui.widgets.columns import fit_headers, resizable_columns
from corecycler.vendor.corex.app.poller import History
from corecycler.vendor.corex.app.settings import Settings
from corecycler.vendor.corex.core.model import Device, Group, Kind, Reading, Snapshot
from corecycler.vendor.corex.ui.dashboard import MonitorView

NAMES = ("AMD Ryzen 9 7900X", "Example NVMe Drive 1024GB", "Example Board X670 PRO WIFI")


@pytest.fixture(scope="module")
def app():
    app = QApplication.instance() or QApplication([])
    font, sheet = app.font(), app.styleSheet()
    with style._no_collection():
        app.setFont(QFont("Ubuntu Sans", 11))
    style.follow(app, "dark")
    yield app
    with style._no_collection():
        app.setFont(font)
        app.setStyleSheet(sheet)


def _snapshot() -> Snapshot:
    devices = [
        Device(
            id=f"d{i}",
            kind="cpu",
            name=name,
            detail="12 cores · 24 threads",
            groups=[
                Group("Load", [Reading(id=f"d{i}/load", label="Total", kind=Kind.LOAD, value=12.0)]),
                Group(
                    "Space",
                    [
                        Reading(
                            id=f"d{i}/temp",
                            label="/run/media/someone/0123456789ABCDEF free",
                            kind=Kind.TEMP,
                            value=50.0,
                        )
                    ],
                ),
                Group("Link", [Reading(id=f"d{i}/info", label="Link", kind=Kind.INFO, text="Connected · 1 Gbit/s")]),
            ],
        )
        for i, name in enumerate(NAMES)
    ]
    return Snapshot(timestamp=1.0, devices=devices)


def _view(app, mode: str, width: int) -> MonitorView:
    history, snap = History(), _snapshot()
    history.add(snap)
    view = MonitorView(history, Settings(view_mode=mode))
    view.resize(width, 640)
    view.show()
    view.on_snapshot(snap)
    for _ in range(10):
        app.processEvents()
    return view


@pytest.mark.parametrize("width", [1000, 1280, 1900])
def test_sidebar_rows_show_every_line_whole(app, width):
    view = _view(app, "dashboard", width)
    for entry in view._entries.values():
        for label in (entry.name, entry.detail, entry.summary):
            if label.isVisible():
                assert label.height() >= label.sizeHint().height(), label.text()
                assert label.width() >= label.sizeHint().width(), label.text()
    view.close()


@pytest.mark.parametrize("mode", ["list", "hybrid", "dashboard"])
@pytest.mark.parametrize("width", [1000, 1280, 1900])
def test_toolbar_shows_whole_words_or_an_icon(app, mode, width):
    view = _view(app, mode, width)
    for b in [*view.view_buttons.values(), view.widget_btn]:
        assert b.width() >= b.sizeHint().width(), b.text()
        assert b.toolTip()
    view.close()


def test_a_wide_toolbar_gets_its_words_back(app):
    view = _view(app, "dashboard", 1000)
    view.resize(1600, 640)
    app.processEvents()
    assert view.widget_btn.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonTextBesideIcon
    assert view.interval.currentText().startswith("Update every")
    view.close()


@pytest.mark.parametrize("width", [1000, 1280])
def test_sensor_names_keep_room_beside_the_values(app, width):
    view = _view(app, "hybrid", width)
    tree = view.hybrid.tree
    assert tree.columnWidth(0) >= 140
    assert tree.columnWidth(tree.WIDGET) >= tree.header().sectionSizeHint(tree.WIDGET)
    view.close()


@pytest.mark.parametrize("mode", ["hybrid", "dashboard"])
def test_charts_and_buttons_stay_inside_the_page(app, mode):
    view = _view(app, mode, 1000)
    page = view.overview if mode == "dashboard" else view.hybrid.overview
    assert page.horizontalScrollBar().maximum() == 0
    view.select("d1")
    for _ in range(10):
        app.processEvents()
    device = view.device_page if mode == "dashboard" else view.hybrid.device
    for tile in device.tiles:
        assert tile.mapTo(device, tile.rect().topRight()).x() < device.width()
    view.close()


def test_narrow_columns_are_not_saved_as_the_users_choice(app):
    view = _view(app, "hybrid", 1000)
    tree, saved = view.hybrid.tree, []
    tree.widths_changed.connect(saved.append)
    tree.set_widths([150, 150, 150])
    tree.resize(500, 400)
    app.processEvents()
    assert tree.columnWidth(tree.VALUE) < 150 and not tree._width_timer.isActive() and not saved
    assert tree._wanted == [150, 150, 150]
    view.close()


def test_headers_are_never_narrower_than_their_title(app):
    table = QTableWidget(0, 3)
    table.setHorizontalHeaderLabels(["Duration", "PBO Scalar", "Notes"])
    resizable_columns(table, {0: 20, 1: 300})
    fit_headers(table)
    assert table.columnWidth(0) >= table.horizontalHeader().sectionSizeHint(0)
    assert table.columnWidth(1) == 300  # a wider choice stays


def test_tabs_tighten_before_any_scrolls_away(app):
    tabs = main_window._SideTabWidget()
    for name in (
        "Monitor",
        "Stress Test",
        "Results",
        "Curve Optimizer",
        "Auto-Tuner",
        "History",
        "Memory",
        "Graphics card",
    ):
        tabs.addTab(QLabel(name), name)
    tabs.resize(1600, 300)
    tabs.show()
    app.processEvents()
    assert tabs._tab_padding == main_window.TAB_PADDING
    tabs.resize(sum(tabs.tabBar().tabRect(i).width() for i in range(8)) - 60, 300)
    for _ in range(5):
        app.processEvents()
    assert tabs._tab_padding < main_window.TAB_PADDING
    assert tabs.tabBar().tabRect(7).right() <= tabs.width()
    tabs.close()


def test_an_open_dialog_grows_with_its_text(app):
    fit = dialog_fit.install(app)
    try:
        dlg = QDialog()
        lay = QVBoxLayout(dlg)
        label = QLabel("Short")
        label.setWordWrap(True)
        button = QPushButton("OK")
        lay.addWidget(label)
        lay.addWidget(button)
        dlg.resize(300, 80)
        dlg.show()
        app.processEvents()
        label.setText("The setup did not finish because the password prompt was closed. " * 6)
        for _ in range(5):
            app.processEvents()
        assert label.height() >= label.heightForWidth(label.width())
        assert button.geometry().top() >= label.geometry().bottom()
        dlg.close()
    finally:
        app.removeEventFilter(fit)


@pytest.mark.parametrize("text", ["Stop?", "The tuned values are untested at the higher clock. " * 8])
def test_message_boxes_fit_their_title_and_still_wrap(app, text):
    fit = dialog_fit.install(app)
    try:
        box = QMessageBox(QMessageBox.Icon.Warning, "Hardware access is not available", text)
        box.show()
        app.processEvents()
        label = box.findChild(QLabel, "qt_msgbox_label")
        need = label.heightForWidth(label.width()) if label.wordWrap() else label.sizeHint().height()
        assert label.height() >= need
        assert label.wordWrap() or label.width() >= label.sizeHint().width()
        assert box.width() >= box.fontMetrics().horizontalAdvance(box.windowTitle()) + 100
        box.close()
    finally:
        app.removeEventFilter(fit)


def test_undervolt_check_shows_its_whole_table(app):
    dlg = CoEffectDialog()
    dlg.show()
    app.processEvents()
    assert dlg._table.verticalScrollBar().maximum() == 0
    assert dlg._table.horizontalScrollBar().maximum() == 0
    dlg.close()
