"""Top-bar tray: closing hides the window, Quit runs the full shutdown path."""

from __future__ import annotations

import sys as _sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

_sys.path.insert(0, str(Path(__file__).parent))

from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QSystemTrayIcon
from test_main_window_wiring import _build, _shutdown_windows  # noqa: F401 (stops each window's sensor thread)

from corecycler.config.settings import AppSettings
from corecycler.gui import main_window as mw
from corecycler.history.db import HistoryDB


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture(autouse=True)
def _stubs(monkeypatch):
    monkeypatch.setattr(mw, "QMessageBox", MagicMock())
    monkeypatch.setattr("corecycler.vendor.corex.app.alerts.notify", MagicMock())
    yield
    QApplication.setQuitOnLastWindowClosed(True)


def _win(monkeypatch, tmp_path, db, *, tray=True, keep=True):
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: tray))
    stored = AppSettings(work_dir=str(tmp_path), keep_running_in_tray=keep)
    monkeypatch.setattr(mw, "load_settings", lambda: stored)
    monkeypatch.setattr(mw, "save_settings", MagicMock())
    win = _build(monkeypatch, tmp_path, db=db, settings=stored)
    win._history_db = None
    return win, stored


def _close(win) -> QCloseEvent:
    ev = QCloseEvent()
    win.closeEvent(ev)
    return ev


def test_close_hides_when_setting_on(monkeypatch, tmp_path, db):
    win, _ = _win(monkeypatch, tmp_path, db)
    win.show()
    ev = _close(win)
    assert not ev.isAccepted()
    assert not win.isVisible()
    assert win._tray is not None
    assert not QApplication.quitOnLastWindowClosed()


@pytest.mark.parametrize("tray,keep", [(True, False), (False, True)])
def test_close_quits_when_off_or_no_tray(monkeypatch, tmp_path, db, tray, keep):
    win, _ = _win(monkeypatch, tmp_path, db, tray=tray, keep=keep)
    ev = _close(win)
    assert ev.isAccepted()


def test_quit_runs_shutdown_checks(monkeypatch, tmp_path, db):
    win, _ = _win(monkeypatch, tmp_path, db)
    win._worker = MagicMock()
    win._worker.isRunning.return_value = True
    mw.QMessageBox.question.return_value = mw.QMessageBox.StandardButton.No
    quit_mock = MagicMock()
    monkeypatch.setattr(QApplication, "quit", quit_mock)
    win.quit_app()
    assert mw.QMessageBox.question.called
    assert not quit_mock.called
    assert win._quitting is False
    win._worker = None
    win.quit_app()
    assert quit_mock.called


def test_first_close_notifies_once(monkeypatch, tmp_path, db):
    win, stored = _win(monkeypatch, tmp_path, db)
    notify = MagicMock()
    monkeypatch.setattr("corecycler.vendor.corex.app.alerts.notify", notify)
    _close(win)
    _close(win)
    assert notify.call_count == 1
    assert stored.tray_notice_shown


def test_menu_widget_toggle_syncs(monkeypatch, tmp_path, db):
    win, _ = _win(monkeypatch, tmp_path, db)
    ctl = win._hw_monitor_tab.controller
    act = win._tray_widget_action
    win._sync_tray_menu()
    assert act.text() == "Show widget" and not act.isChecked()
    act.trigger()
    assert ctl.overlay.isVisible()
    ctl.set_widget_visible(False)
    win._sync_tray_menu()
    assert act.text() == "Show widget" and not act.isChecked()
    ctl.set_widget_visible(True)
    win._sync_tray_menu()
    assert act.text() == "Hide widget" and act.isChecked()
    ctl.set_widget_visible(False)


def test_settings_menu_holds_theme_and_tray_choices(monkeypatch, tmp_path, db):
    from corecycler.gui import themes

    win, stored = _win(monkeypatch, tmp_path, db, keep=False)
    assert win._tray_action.isCheckable()
    assert not win._tray_action.isChecked()
    win._tray_action.setChecked(True)
    assert stored.keep_running_in_tray
    assert set(win._theme_actions) == {"system", *themes.THEMES}
    assert sum(a.isChecked() for a in win._theme_actions.values()) == 1
