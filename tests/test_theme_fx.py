"""Decorative theme backgrounds: off by default, capped faint, and polite about animating."""

from __future__ import annotations

import sys as _sys
from unittest.mock import MagicMock

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QWidget

from corecycler.config import settings as cfg
from corecycler.gui import style, theme_fx, themes
from tests.test_main_window_wiring import (
    _build,  # noqa: F401  (also provides the window cleanup fixture)
    _shutdown_windows,  # noqa: F401
)
from tests.test_theme import (
    _lean_session,  # noqa: F401  (recolour only probe widgets)
    contrast,
)


@pytest.fixture(autouse=True)
def _reset_fx():
    yield
    theme_fx._state["mode"] = theme_fx.PLAIN
    style.apply_theme(QApplication.instance() or QApplication([]), themes.SYSTEM)


def _app():
    return QApplication.instance() or QApplication([])


def test_default_is_plain_and_persists(monkeypatch, tmp_path):
    assert cfg.AppSettings().background_fx == "plain"
    monkeypatch.setattr(cfg, "CONFIG_DIR", tmp_path)
    s = cfg.AppSettings(background_fx="animated")
    cfg.save_settings(s)
    assert cfg.load_settings().background_fx == "animated"


def test_every_pattern_name_in_themes_has_a_painter():
    used = {t["pattern"] for t in themes.THEMES.values() if t.get("pattern")}
    assert used <= set(theme_fx.BUILDERS)
    assert set(theme_fx.BUILDERS) <= set(theme_fx.INTENSITY)


def test_assigned_patterns():
    want = {
        "space": "stars",
        "synthwave": "synthgrid",
        "matrix": "code_rain",
        "team_blue": "circuit",
        "team_red": "waves",
        "nord": "aurora",
        "mint": "aurora",
        "dracula": "stars",
    }
    for name, pat in want.items():
        assert theme_fx.pattern_for(name) == pat


@pytest.mark.parametrize("pattern", list(theme_fx.BUILDERS))
@pytest.mark.parametrize("size", [(1, 1), (320, 200), (1400, 900), (2000, 700)])
def test_every_pattern_renders_at_several_sizes(pattern, size):
    _app()
    theme = next(k for k, t in themes.THEMES.items() if t.get("pattern") == pattern)
    for t in (0.0, 3.7):
        img = theme_fx.render_pattern(pattern, theme, *size, t=t)
        assert isinstance(img, QImage) and not img.isNull()
    if size[0] > 100:
        assert any(img.pixelColor(x, y).alpha() for x in range(0, size[0], 7) for y in range(0, size[1], 7))


def test_intensity_is_capped():
    for name, value in theme_fx.INTENSITY.items():
        assert value <= theme_fx.INTENSITY_CAP, name
    assert theme_fx.intensity("stars") <= theme_fx.INTENSITY_CAP
    assert theme_fx.intensity(None) == 0.0
    assert theme_fx.PANEL_ALPHA >= 0.85


@pytest.mark.parametrize("name", [k for k, t in themes.THEMES.items() if t.get("pattern")])
def test_text_stays_readable_over_the_strongest_pattern(name):
    """Even a fully opaque pattern pixel at the cap, over the window, keeps AA text contrast."""
    t = themes.THEMES[name]
    cap = theme_fx.intensity(t["pattern"])
    brightest = max((t["accent"], *t.get("chart", ())), key=lambda c: QColor(c).lightnessF())
    over, under = QColor(brightest), QColor(t["window"])
    mixed = QColor(*(round(over.getRgb()[i] * cap + under.getRgb()[i] * (1 - cap)) for i in range(3)))
    assert contrast(t["text"], mixed.name()) >= 4.5


def _fx_window(monkeypatch, tmp_path, db, mode, theme="matrix"):
    style.apply_theme(_app(), theme)
    theme_fx.set_mode(mode)
    s = cfg.AppSettings(work_dir=str(tmp_path), background_fx=mode)
    return _build(monkeypatch, tmp_path, db=db, settings=s)


@pytest.fixture
def db():
    from corecycler.history.db import HistoryDB

    return HistoryDB(":memory:")


def test_plain_draws_nothing(monkeypatch, tmp_path, db):
    win = _fx_window(monkeypatch, tmp_path, db, "plain")
    win.resize(400, 300)
    img = QImage(400, 300, QImage.Format.Format_ARGB32)
    img.fill(0)
    win._fx.render(img)
    assert not win._fx.isVisible() or all(
        img.pixelColor(x, y).alpha() == 0 for x in range(0, 400, 9) for y in range(0, 300, 9)
    )
    assert theme_fx.panel_alpha() == 1.0
    assert not win._fx.animating
    assert "rgba" not in style.app_qss(style.theme)  # panels keep their solid colours


def test_pattern_mode_paints_and_loosens_panels(monkeypatch, tmp_path, db):
    win = _fx_window(monkeypatch, tmp_path, db, "pattern")
    win.resize(500, 350)
    img = QImage(500, 350, QImage.Format.Format_ARGB32)
    img.fill(0)
    win._fx.setVisible(True)
    win._fx.render(img)
    assert any(img.pixelColor(x, y).alpha() for x in range(0, 500, 3) for y in range(0, 350, 3))
    assert theme_fx.panel_alpha() == theme_fx.PANEL_ALPHA
    assert "rgba(" in style.app_qss(style.theme)
    assert not win._fx.animating  # still: no timer


def test_background_menu_switches_live_and_saves(monkeypatch, tmp_path, db):
    win = _fx_window(monkeypatch, tmp_path, db, "plain")
    saved = MagicMock()
    monkeypatch.setattr("corecycler.gui.main_window.save_settings", saved)
    monkeypatch.setattr("corecycler.gui.main_window.load_settings", lambda: cfg.AppSettings())
    assert win._background_actions["plain"].isChecked()
    win._background_actions["animated"].trigger()
    assert theme_fx.mode() == "animated"
    assert saved.call_args.args[0].background_fx == "animated"
    win._background_actions["plain"].trigger()
    assert theme_fx.mode() == "plain"


def test_plain_theme_without_pattern_stays_plain(monkeypatch, tmp_path, db):
    win = _fx_window(monkeypatch, tmp_path, db, "animated", theme="zen")
    assert not win._fx.isVisible()
    assert not win._fx.animating
    assert theme_fx.panel_alpha() == 1.0


class TestAnimationIsPolite:
    @pytest.fixture
    def fx(self, monkeypatch):
        style.apply_theme(_app(), "matrix")
        theme_fx.set_mode("animated")
        host = QWidget()
        host.resize(300, 200)
        state = {"busy": False, "shown": True}
        fx = theme_fx.BackgroundFx(host, busy=lambda: state["busy"])
        monkeypatch.setattr(fx, "_window_on_screen", lambda: state["shown"])
        fx.state = state
        fx.host = host
        yield fx
        fx._timer.stop()
        fx._guard.stop()
        host.deleteLater()

    def test_runs_when_free(self, fx):
        fx.refresh()
        assert fx.animating
        assert fx._timer.interval() >= 33  # at most about 30 frames a second

    def test_stops_while_a_test_runs_and_resumes_after(self, fx):
        fx.refresh()
        assert fx.animating
        fx.state["busy"] = True
        fx.refresh()
        assert not fx.animating
        fx.state["busy"] = False
        fx.refresh()
        assert fx.animating

    def test_stops_when_not_on_screen(self, fx):
        fx.refresh()
        fx.state["shown"] = False
        fx.refresh()
        assert not fx.animating
        fx.state["shown"] = True
        fx.refresh()
        assert fx.animating

    def test_another_app_in_front_does_not_stop_it(self, fx, monkeypatch):
        monkeypatch.undo()
        style.apply_theme(_app(), "matrix")
        theme_fx.set_mode("animated")
        fx.host.show()
        _app().processEvents()
        monkeypatch.setattr(QWidget, "isActiveWindow", lambda self: False)
        assert fx.should_animate()
        fx.host.hide()
        assert not fx.should_animate()

    def test_still_pattern_mode_never_starts_a_timer(self, fx):
        theme_fx.set_mode("pattern")
        fx.refresh()
        assert not fx.animating
        assert not fx._guard.isActive()


def test_window_busy_probe_covers_every_running_flag(monkeypatch, tmp_path, db):
    win = _fx_window(monkeypatch, tmp_path, db, "animated")
    assert not win._fx_busy()
    running = MagicMock()
    running.isRunning.return_value = True
    win._worker = running
    assert win._fx_busy()
    win._worker = None
    for name in ("_tuner_tab", "_igpu_tab"):
        cls = type(getattr(win, name))
        with monkeypatch.context() as m:
            m.setattr(cls, "is_running", property(lambda self: True))
            assert win._fx_busy(), name
    win._memory_tab._stress_worker = running
    assert win._fx_busy()
    win._memory_tab._stress_worker = None
    assert not win._fx_busy()
