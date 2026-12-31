"""Uninstalling from inside ZenWatt: the question before, the pages it offers, and what it says afterwards."""

from __future__ import annotations

from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

qt = pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from corecycler.gui import main_window as mw  # noqa: E402
from corecycler.gui import uninstall_dialog as ud  # noqa: E402
from corecycler.gui import zensmu_tab as zt  # noqa: E402
from corecycler.gui.fans_tab import FansTab  # noqa: E402
from corecycler.gui.lact_tab import LactTab  # noqa: E402
from corecycler.power import coolercontrol as cc  # noqa: E402
from corecycler.power import lact, uninstall_text  # noqa: E402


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


# --- the question before -----------------------------------------------------------


def _answer(value=None, error=None, done=True) -> Future:
    f = Future()
    if error:
        f.set_exception(error)
    elif done:
        f.set_result(value)
    return f


def _place(label="Fans", future=None, opened=None, note=""):
    go = (lambda t: opened.append((label, t))) if opened is not None else (lambda _t: None)
    return ud.Place(label, f"Open {label}", lambda: future or _answer(True), go, note)


def test_only_pages_with_something_to_set_back_are_offered(app):
    places = [
        _place("set", _answer("card 1")),
        _place("nothing", _answer("")),
        _place("stopped", _answer(error=OSError("no service"))),
        _place("slow", _answer(done=False)),
    ]
    assert [(p.label, t) for p, t in ud.found(places, 0.1)] == [("set", "card 1")]


def test_cancel_is_the_default_and_only_uninstall_accepts(app):
    def dialog():
        d = ud.UninstallDialog("Sure?", [(_place("Power & Clocks", note="It stays."), True)])
        d.show()
        return d

    d = dialog()
    assert d.focusWidget() is d.cancel_btn and d.cancel_btn.isDefault() and not d.uninstall_btn.isDefault()
    assert d.page_buttons[0].text() == "Power && Clocks" and not d.page_buttons[0].icon().isNull()
    assert d.page_buttons[0].toolTip()
    texts = [lab for lab in d.findChildren(qt.QLabel) if lab.text()]
    assert any(ud.NOT_RESET in lab.text() and "It stays." in lab.text() for lab in texts)
    assert all(lab.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse for lab in texts)
    for key in (Qt.Key.Key_Return, Qt.Key.Key_Escape):
        d = dialog()
        QTest.keyClick(d, key)
        assert not d.isVisible() and d.result() == qt.QDialog.DialogCode.Rejected and d.chosen is None
    d = dialog()
    d.uninstall_btn.click()
    assert d.result() == qt.QDialog.DialogCode.Accepted
    d = dialog()
    d.page_buttons[0].click()
    assert d.result() == qt.QDialog.DialogCode.Rejected and d.chosen[1] is True


def test_without_a_page_to_offer_the_line_still_says_what_is_not_reset(app):
    d = ud.UninstallDialog("Sure?", [])
    assert not d.page_buttons and any(lab.text() == ud.NOT_RESET for lab in d.findChildren(qt.QLabel))


def _press(monkeypatch, what):
    def run(self):
        what(self).click()
        return self.result()

    monkeypatch.setattr(ud.UninstallDialog, "exec", run)


def test_a_page_button_opens_the_page_and_uninstalls_nothing(app, monkeypatch):
    opened = []
    _press(monkeypatch, lambda d: d.page_buttons[0])
    assert ud.ask("Sure?", [_place("Graphics card", _answer("card"), opened)]) is False
    assert opened == [("Graphics card", "card")]
    _press(monkeypatch, lambda d: d.uninstall_btn)
    assert ud.ask("Sure?", [_place(opened=opened)]) is True and len(opened) == 1


@pytest.mark.parametrize("deb", [True, False])
@pytest.mark.parametrize("sure", [True, False])
def test_nothing_runs_unless_uninstall_was_pressed(app, monkeypatch, deb, sure):
    from corecycler.power import companion, service_state

    if deb:
        monkeypatch.setattr(mw, "__file__", "/usr/lib/zenwatt/corecycler/gui/main_window.py")
    monkeypatch.setattr(service_state, "install_script", lambda: "/x/install.sh")
    monkeypatch.setattr(companion, "show_all", MagicMock())
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("corecycler.access.leftovers.lines", lambda: [])
    ran = MagicMock(return_value=SimpleNamespace(returncode=0, stdout="Done.", stderr=""))
    monkeypatch.setattr("subprocess.run", ran)
    monkeypatch.setattr(mw.QApplication, "quit", MagicMock())
    asked = MagicMock(return_value=sure)
    monkeypatch.setattr(ud, "ask", asked)
    win = SimpleNamespace(_reset_places=lambda: ["places"], _say_uninstalled=MagicMock())
    mw.MainWindow._on_uninstall_zenwatt(win)
    assert asked.call_args.args[1] == ["places"]
    assert ran.called is sure and win._say_uninstalled.called is sure
    if sure:
        assert ran.call_args.args[0] == (
            ["pkexec", "apt-get", "purge", "-y", "zenwatt"] if deb else ["/bin/bash", "/x/install.sh", "uninstall"]
        )


def _fan(mode, controllable=True):
    return SimpleNamespace(controllable=controllable, plan=SimpleNamespace(mode=mode))


@pytest.mark.parametrize(
    ("fans", "locked", "offered"),
    [
        ([_fan(cc.AUTO), _fan(cc.FIXED)], "", True),
        ([_fan(cc.AUTO)], "", False),
        ([_fan(cc.CURVE, controllable=False)], "", False),
        ([_fan(cc.CURVE)], "read only", False),
        ([], "", False),
    ],
)
def test_fans_are_offered_only_when_one_can_go_back(fans, locked, offered):
    client = SimpleNamespace(look=lambda: (fans, [], SimpleNamespace(locked=locked)))
    assert FansTab.reset_target(SimpleNamespace(_client=client)) is offered


def test_the_card_with_something_set_is_found_and_shown(monkeypatch):
    data = {"a": {}, "b": {"set": True}, "c": {"fan": lact.FAN_CURVE}}
    monkeypatch.setattr(lact, "settings", lambda d: {"x": SimpleNamespace(is_set=d.get("set", False))})
    monkeypatch.setattr(lact, "fan_state", lambda d: {"mode": d.get("fan", lact.FAN_AUTO)})
    state = SimpleNamespace(locked="")
    cards = ["gone", "a", "b"]

    def read(gpu):
        if gpu == "gone":
            raise lact.LactError("no answer")
        return data[gpu]

    client = SimpleNamespace(state=lambda: state, devices=lambda: [{"id": c} for c in cards], read=read)
    page = SimpleNamespace(_client=client, _is_busy=lambda: False)
    assert LactTab.reset_target(page) == "b"
    cards[:] = ["a", "c"]
    assert LactTab.reset_target(page) == "c"
    cards[:] = ["a"]
    assert LactTab.reset_target(page) == ""
    cards[:] = ["b"]
    state.locked = "too old"
    assert LactTab.reset_target(page) == ""
    state.locked, page._is_busy = "", lambda: True
    assert LactTab.reset_target(page) == ""


@pytest.mark.parametrize("busy", ["_changes", "_applying", "_confirming", "counting", ""])
def test_a_card_is_not_switched_under_unfinished_work(busy):
    page = SimpleNamespace(_changes={}, _applying=False, _confirming=False, _gpu="a", refresh=MagicMock())
    page._countdown_active = lambda: busy == "counting"
    if busy.startswith("_"):
        setattr(page, busy, True)
    LactTab.show_card(page, "b")
    assert page._gpu == ("a" if busy else "b") and page.refresh.called is not bool(busy)


@pytest.mark.parametrize(("ready", "on", "offered"), [(True, True, True), (True, False, False), (False, True, False)])
def test_power_is_offered_only_while_zensmu_applies_at_boot(monkeypatch, ready, on, offered):
    monkeypatch.setattr(zt.access, "detect", lambda: SimpleNamespace(ready=ready))
    monkeypatch.setattr(zt, "unit_on", lambda _u, _run: on)
    assert zt.ZenSmuTab.reset_target() is offered
