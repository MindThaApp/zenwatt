"""Uninstalling from inside ZenWatt: what it says afterwards."""

from __future__ import annotations

import pytest

qt = pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt  # noqa: E402

from corecycler.gui import main_window as mw  # noqa: E402
from corecycler.power import uninstall_text  # noqa: E402


@pytest.fixture
def app():
    return qt.QApplication.instance() or qt.QApplication([])


def test_the_package_message_starts_with_done_and_ends_with_the_choices():
    there = {"/usr/bin/coolercontrold", "/usr/bin/coolercontrol", "/usr/bin/lact"}
    text = uninstall_text.after_package(["Kept."], there.__contains__)
    done, stays, optional = text.split("\n\n")
    assert done == uninstall_text.DONE
    assert "- Kept." in stays and "- CoolerControl" in stays and "- LACT" in stays and "sudo" not in stays
    assert optional.startswith("Optional, only if you want")
    assert "before removing CoolerControl, set your fans to automatic" in optional
    assert "    sudo apt remove coolercontrol coolercontrold\n" in optional
    assert "before removing LACT, set the graphics card to its defaults" in optional


def test_nothing_optional_is_named_when_there_is_nothing():
    text = uninstall_text.after_package([], lambda _p: False)
    assert "Optional" not in text and "sudo" not in text


def test_the_final_message_can_be_selected_and_puts_done_first(app, monkeypatch):
    shown = []
    monkeypatch.setattr(mw.QMessageBox, "exec", lambda self: shown.append(self))
    page = qt.QWidget()
    mw.MainWindow._say_uninstalled(page, "Done here.\n\nWhat stays:\n- a <b>\n    sudo x")
    (box,) = shown
    assert box.text() == "Done here." and "sudo x" in box.informativeText()
    assert box.informativeText().endswith("ZenWatt closes when you press OK.")
    assert box.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse
    assert box.textFormat() == Qt.TextFormat.PlainText
