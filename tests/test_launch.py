"""How the window is launched: X11 on Wayland desktops, and one instance that reopens."""

from __future__ import annotations

import sys as _sys

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtCore import QCoreApplication, QDeadlineTimer
from PySide6.QtWidgets import QApplication

from corecycler import main as m


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"}, "xcb;wayland"),
        ({"WAYLAND_DISPLAY": "wayland-0"}, None),
        ({"DISPLAY": ":0"}, None),
        ({"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "QT_QPA_PLATFORM": "wayland"}, "wayland"),
    ],
)
def test_x11_is_preferred_only_when_both_are_there(env, expected):
    m._prefer_x11(env)
    assert env.get("QT_QPA_PLATFORM") == expected


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def test_second_launch_shows_the_running_window(app, tmp_path):
    shown = []
    path = str(tmp_path / "zw.sock")
    server = m._listen_for_launches(path, lambda: shown.append(True))
    try:
        assert m._ask_running_instance(path)
        deadline = QDeadlineTimer(2000)
        while not shown and not deadline.hasExpired():
            QCoreApplication.processEvents()
        assert shown == [True]
    finally:
        server.close()


def test_a_leftover_socket_file_does_not_block_listening(app, tmp_path):
    path = tmp_path / "zw.sock"
    path.write_text("")
    server = m._listen_for_launches(str(path), lambda: None)
    try:
        assert server.isListening()
    finally:
        server.close()


def test_nobody_listening_is_reported(app, tmp_path):
    assert not m._ask_running_instance(str(tmp_path / "none.sock"))
