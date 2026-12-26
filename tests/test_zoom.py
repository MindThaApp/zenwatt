"""Ctrl + scroll zooms the whole app, keeps windows in place and is remembered."""

import contextlib
import sys as _sys

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtCore import QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from corecycler.config import settings
from corecycler.gui.widgets import zoom


class FakeLive:
    def __init__(self, available=True):
        self.available = available
        self.factors = []

    def apply(self, factor):
        self.factors.append(factor)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "CONFIG_DIR", tmp_path)
    app = QApplication.instance() or QApplication([])
    for window in app.topLevelWidgets():
        window.hide()  # one left open by another test file would limit the zoom
    with contextlib.suppress(Exception):
        QTest.qWait(50)  # and its late timers would cut into these tests
    made = []

    def start(**kw):
        z = zoom.Zoom(app, **kw)
        app.installEventFilter(z)
        made.append(z)
        return z

    yield start
    for z in made:
        app.removeEventFilter(z)
        z.deleteLater()


def wheel(widget, dy, mods=Qt.KeyboardModifier.ControlModifier):
    p = QPointF(5, 5)
    ev = QWheelEvent(p, p, QPoint(), QPoint(0, dy), Qt.MouseButton.NoButton, mods, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, ev)


@pytest.mark.parametrize(
    ("raw", "want"),
    [(100, 100), (114.0, 110), (5, 70), (900, 200), ("big", 100), (None, 100), (True, 100), (float("nan"), 100)],
)
def test_clamp(raw, want):
    assert zoom.clamp(raw) == want


@pytest.mark.parametrize(
    ("own", "percent", "during", "base"),
    [
        (None, 100, None, 1.0),
        (None, 130, "1.3", 1.0),
        ("2", 150, "3", 2.0),
        ("x", 120, "1.2", 1.0),
        ("-1", 100, "-1", 1.0),
    ],
)
def test_the_saved_level_is_only_in_the_environment_while_qt_starts(own, percent, during, base):
    env = {} if own is None else {zoom.SCALE_ENV: own}
    before = dict(env)
    got, old = zoom.scale_start(env, percent)
    assert (got, env.get(zoom.SCALE_ENV)) == (base, during)
    zoom.restore_env(env, old)
    assert env == before


def test_ctrl_scroll_zooms_and_is_saved(app):
    live = FakeLive()
    z = app(base=2.0, live=live)
    seen = []
    z.changed.connect(lambda *a: seen.append(a))
    box = QPlainTextEdit("text")
    wheel(box.viewport(), 120)
    wheel(box.viewport(), 120)
    QTest.qWait(20)
    assert live.factors == [pytest.approx(2.4)]  # two quick notches, one change
    assert seen == [(120, True)]
    assert settings.load_settings().zoom_percent == 120
    z.reset()
    QTest.qWait(20)
    assert z.percent == 100
    z.reset()  # already there: still answers, changes nothing
    QTest.qWait(20)
    assert seen[-1] == (100, True) and len(live.factors) == 2


def test_plain_scroll_and_part_notches_do_not_zoom(app):
    z = app(live=FakeLive())
    box = QPlainTextEdit("text")
    wheel(box.viewport(), 120, Qt.KeyboardModifier.NoModifier)
    wheel(box.viewport(), 80)
    wheel(box.viewport(), -80)  # turned back: does not add up with the first part
    QTest.qWait(20)
    assert z.percent == 100
    wheel(box.viewport(), -40)
    QTest.qWait(20)
    assert z.percent == 90


def test_without_live_scaling_the_level_is_kept_for_the_next_start(app):
    z = app(live=FakeLive(available=False))
    seen = []
    z.changed.connect(lambda *a: seen.append(a))
    z.step(3)
    QTest.qWait(20)
    assert seen == [(130, False)]
    assert settings.load_settings().zoom_percent == 130


def test_an_unknown_qt_reports_no_live_scaling():
    assert not zoom._LiveScale("libdoesnotexist.so").available


def test_a_failed_save_still_zooms(app, monkeypatch):
    def refuse(_settings):
        raise OSError("read-only home")

    monkeypatch.setattr(zoom, "save_settings", refuse)
    z = app(live=FakeLive())
    z.step(1)
    QTest.qWait(20)
    assert z.percent == 110


def test_it_stops_where_the_smallest_window_no_longer_fits(app):
    z = app(live=FakeLive())
    w = QPlainTextEdit()
    room = w.screen().availableGeometry()
    w.setMinimumSize(int(room.width() / 1.35), 100)
    w.show()
    assert z.highest() == 130
    z.set_percent(200)
    QTest.qWait(20)
    assert z.percent == 130
    w.close()


def test_real_scaling_keeps_the_window_on_its_spot(app):
    from PySide6.QtCore import Signal

    class Moving(QPlainTextEdit):
        moved = Signal(int, int)

    live = zoom._LiveScale()
    if not live.available:
        pytest.skip("this Qt cannot change its scale while running")
    z = app(live=live)
    w = Moving()
    spots = []
    w.moved.connect(lambda *a: spots.append(a))
    w.setGeometry(100, 100, 400, 300)
    w.show()
    try:
        z.set_percent(200)
        QTest.qWait(30)
        assert w.devicePixelRatio() == pytest.approx(2.0)
        assert w.geometry() == QRect(50, 50, 200, 150)
        assert len(spots) == 1 and spots[0] == pytest.approx((w.x(), w.y()), abs=2)
        w.showMaximized()
        QTest.qWait(30)
        z.set_percent(150)
        QTest.qWait(30)
        assert w.isMaximized()
    finally:
        z.reset()
        QTest.qWait(30)
        w.close()
    assert QApplication.primaryScreen().devicePixelRatio() == pytest.approx(1.0)


def test_a_window_that_had_to_grow_shrinks_back(app):
    live = zoom._LiveScale()
    if not live.available:
        pytest.skip("this Qt cannot change its scale while running")
    z = app(live=live)
    w = QPlainTextEdit()
    w.setMinimumSize(300, 200)
    w.resize(330, 220)
    w.show()
    try:
        for percent, size in ((130, (300, 200)), (150, (300, 200)), (100, (330, 220))):
            z.set_percent(percent)
            QTest.qWait(30)
            assert w.size().toTuple() == size
        z.set_percent(150)
        QTest.qWait(30)
        w.resize(400, 300)  # the user's own choice is kept
        z.reset()
        QTest.qWait(30)
        assert w.size().toTuple() == (600, 450)
    finally:
        z.reset()
        QTest.qWait(30)
        w.close()


def test_install_uses_the_saved_level(app):
    qapp = QApplication.instance()
    z = zoom.install(qapp, 1.0, 120)
    try:
        assert z.percent == 120
    finally:
        qapp.removeEventFilter(z)
        z.deleteLater()
