"""The Updates window: one status, and only buttons that work, in every state."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from corecycler import updates
from corecycler.config.settings import AppSettings
from corecycler.gui import start_guard
from corecycler.gui import update_dialog as ud
from corecycler.updates import Copy, Kind, State, Status

COPY = Copy(Kind.CHECKOUT, Path("/nowhere"), (0, 2, 0))
SHOWN = {
    State.IDLE: ["check"],
    State.NO_RELEASE: ["check"],
    State.FAILED: ["check"],
    State.CURRENT: ["check"],
    State.PATCH: ["update", "page"],
    State.BLOCKED: ["check", "page"],
    State.ANNOUNCE: ["check", "page"],
    State.TOOLS: ["check", "tools"],
    State.UPDATED: ["quit"],
    State.KEPT: ["check", "page"],
    State.UNFINISHED: ["finish", "undo"],
    State.HALF: ["undo"],
    State.BACK: ["quit"],
    State.BROKEN: ["check"],
}


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def make(app):
    made = []

    def build(**kw):
        made.append(ud.UpdateDialog(copy=lambda: COPY, **kw))
        return made[-1]

    yield build
    for dialog in made:
        dialog.shutdown()
        dialog.deleteLater()


def _wait(done) -> None:
    end = time.monotonic() + 5
    while not done():
        assert time.monotonic() < end, "timed out"
        QApplication.processEvents()


def _visible(dialog) -> list[str]:
    return sorted(k for k, b in dialog.buttons.items() if not b.isHidden())


def test_nothing_is_asked_until_a_check_is_wanted(make, monkeypatch):
    asked = []
    monkeypatch.setattr(updates, "check", lambda copy: asked.append(copy) or Status(State.CURRENT, "x"))
    assert AppSettings().check_updates is False
    dialog = make()
    dialog.show()
    QApplication.processEvents()
    assert not asked and dialog.status.state is State.IDLE and _visible(dialog) == ["check"]
    dialog.buttons["check"].click()
    assert _visible(dialog) == [] and "Asking GitHub" in dialog.message.text()
    _wait(lambda: not dialog.running)
    assert asked == [COPY] and dialog.message.text() == "x"


def test_every_state_shows_its_text_and_only_its_buttons(make):
    assert set(SHOWN) == set(State) == set(ud.BUTTONS)
    dialog, news = make(), []
    dialog.news.connect(news.append)
    for state, buttons in SHOWN.items():
        command = "do this" if state is State.BROKEN else ""
        dialog._on_finished(Status(state, f"text of {state.value}", "0.2.1", command))
        assert dialog.message.text() == f"text of {state.value}" and _visible(dialog) == sorted(buttons)
        assert dialog.command_row.isHidden() is not bool(command)
        styled = [k for k, b in dialog.buttons.items() if b.styleSheet()]
        assert styled == ([] if command else [ud.BUTTONS[state][0]])
        assert news[-1] == ("0.2.1" if state in (State.PATCH, State.BLOCKED, State.ANNOUNCE) else "")
    assert dialog.message.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse


def test_a_command_is_the_first_thing_to_do(make):
    dialog = make()
    dialog._on_finished(Status(State.BLOCKED, "x", "0.2.1", "install.sh app"))
    assert dialog.command_row.command.text() == "install.sh app"
    assert not any(b.styleSheet() for b in dialog.buttons.values())


@pytest.mark.parametrize(("state", "key"), [(State.PATCH, "update"), (State.TOOLS, "tools")])
def test_no_update_while_a_test_runs(make, monkeypatch, state, key):
    ran, busy = [], [True]
    monkeypatch.setattr(updates, "update", lambda *a: ran.append(a) or Status(State.UPDATED, "x"))
    monkeypatch.setattr(updates, "update_tools", lambda *a: ran.append(a) or Status(State.CURRENT, "x"))
    dialog = make(is_busy=lambda: busy[0])
    dialog._on_finished(Status(state, "x", "0.2.1"))
    assert not dialog.buttons[key].isEnabled() and dialog.buttons[key].toolTip() == ud.BUSY_TIP
    dialog.update_now()
    assert not ran and not dialog.running
    busy[0] = False
    dialog._sync()
    dialog.buttons[key].click()
    _wait(lambda: not dialog.running)
    assert len(ran) == 1


def test_the_window_stays_open_during_an_update(make, monkeypatch):
    go = threading.Event()

    def update(_copy, version, _run_step, say, _busy):
        say(f"Installing {version}")
        go.wait(5)
        return Status(State.UPDATED, "done", version)

    monkeypatch.setattr(updates, "update", update)
    dialog = make()
    dialog._on_finished(Status(State.PATCH, "x", "0.2.1"))
    dialog.show()
    dialog.update_now()
    try:
        _wait(lambda: dialog.message.text() == "Installing 0.2.1")
        dialog.reject()
        assert dialog.isVisible() and not dialog.close_btn.isEnabled() and _visible(dialog) == []
    finally:
        go.set()
    _wait(lambda: not dialog.running)
    dialog.check()  # the old program is still the one that runs, so there is nothing to compare
    assert not dialog.running and dialog.status.state is State.UPDATED
    assert _visible(dialog) == ["quit"] and dialog.close_btn.isHidden()
    dialog.reject()
    assert dialog.isVisible() and start_guard.reason() == ud.CHANGED  # nothing starts on the new files


def test_an_unexpected_error_is_shown(make, monkeypatch):
    def fails(_copy):
        raise ZeroDivisionError("odd")

    monkeypatch.setattr(updates, "check", fails)
    dialog = make()
    dialog.check()
    _wait(lambda: not dialog.running)
    assert dialog.status.state is State.FAILED and "odd" in dialog.message.text()


def test_the_release_page_is_the_one_of_that_version(make, monkeypatch):
    opened = []
    monkeypatch.setattr(ud.zenwatt_profile, "open_page", lambda url: opened.append(url) or (False, "no browser"))
    dialog = make()
    dialog._on_finished(Status(State.ANNOUNCE, "x", "0.3.0"))
    dialog.buttons["page"].click()
    assert opened == [f"{updates.PAGE}/tag/v0.3.0"] and dialog.message.text() == "x\nno browser"


def test_a_later_check_does_not_hide_what_is_broken(make, monkeypatch):
    broken = Status(State.BROKEN, "it is broken", "0.2.1", "install.sh app")
    monkeypatch.setattr(updates, "update", lambda *_a: broken)

    def fails(*_a):
        raise ZeroDivisionError("odd")

    dialog, told = make(), []
    dialog.cut_off.connect(told.append)
    dialog._on_finished(Status(State.PATCH, "x", "0.2.1"))
    dialog.update_now()
    _wait(lambda: not dialog.running)
    monkeypatch.setattr(updates, "check", lambda _c: Status(State.CURRENT, "all is well"))
    for unfinished in (lambda _r: broken, fails):
        monkeypatch.setattr(updates, "unfinished", unfinished)
        dialog.check()  # the daily one, or the button
        _wait(lambda: not dialog.running)
        assert dialog.status == broken and dialog.command_row.command.text() == "install.sh app"
    assert told[-1] is True and start_guard.reason() == ud.CHANGED
    monkeypatch.setattr(updates, "unfinished", lambda _r: None)  # repaired in a terminal
    dialog.check()
    _wait(lambda: not dialog.running)
    assert dialog.status.state is State.BACK and _visible(dialog) == ["quit"] and told[-1] is False


@pytest.mark.parametrize(("key", "work"), [("finish", "finish"), ("undo", "undo")])
def test_an_update_that_was_cut_off_is_offered_at_the_start(make, monkeypatch, key, work):
    ran = []
    monkeypatch.setattr(updates, "interrupted", lambda _r: True)
    monkeypatch.setattr(updates, "unfinished", lambda _r: Status(State.UNFINISHED, "cut off", "0.2.1"))
    monkeypatch.setattr(updates, "check", lambda _c: ran.append("network"))
    monkeypatch.setattr(updates, work, lambda *_a: ran.append(work) or Status(State.BACK, "x", "0.2.1"))
    dialog = make()
    dialog.look_at_start()
    _wait(lambda: not dialog.running)
    assert _visible(dialog) == ["finish", "undo"] and not ran and not start_guard.reason()
    dialog.buttons[key].click()
    _wait(lambda: not dialog.running)
    assert ran == [work]


def test_nothing_is_looked_at_when_no_update_was_cut_off(make, monkeypatch):
    monkeypatch.setattr(updates, "interrupted", lambda _r: False)
    dialog = make()
    dialog.look_at_start()
    assert not dialog.running and dialog.status is ud.FIRST


def test_the_update_asks_again_whether_a_test_runs_and_holds_tests_back(make, monkeypatch):
    busy, seen = [False], []

    def update(_copy, version, _step, _say, is_busy):
        seen.append((start_guard.reason(), is_busy()))
        busy[0] = True  # a test in the background service began
        seen.append((start_guard.reason(), is_busy()))
        return Status(State.PATCH, "a test runs", version)

    monkeypatch.setattr(updates, "update", update)
    dialog = make(is_busy=lambda: busy[0])
    dialog._on_finished(Status(State.PATCH, "x", "0.2.1"))
    dialog.update_now()
    _wait(lambda: not dialog.running)
    assert seen == [(ud.AT_WORK, False), (ud.AT_WORK, True)] and start_guard.reason() == ""


def test_an_install_elsewhere_holds_the_update_back(make):
    dialog = make()
    dialog._on_finished(Status(State.PATCH, "x", "0.2.1"))
    start_guard.hold("lact", "LACT is being installed.")
    try:
        dialog.update_now()
        assert not dialog.running and not dialog.buttons["update"].isEnabled()
        assert dialog.buttons["update"].toolTip() == "LACT is being installed."
    finally:
        start_guard.hold("lact", "")


def test_a_question_to_a_window_that_is_gone_counts_as_busy(app, monkeypatch):
    from PySide6.QtCore import QObject

    monkeypatch.setattr(start_guard, "ANSWER_S", 0.2)
    ask, got = start_guard.AskWindow(lambda: False, QObject()), []
    thread = threading.Thread(target=lambda: got.append(ask()))
    thread.start()
    thread.join(5)  # no event loop answers
    assert got == [True]
