"""The Updates window: what the last check found, and the one thing to do about it.

Checking and updating run on one worker thread. The window lives as long as the main window, so what it says
stays there when it is closed.
"""

from __future__ import annotations

import contextlib
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QStyle, QVBoxLayout

from corecycler import updates
from corecycler.gui import start_guard
from corecycler.gui.style import button_qss, theme
from corecycler.gui.widgets.service_page import CommandRow
from corecycler.power import zenwatt_profile
from corecycler.power.root_step import installer_step
from corecycler.updates import State

if TYPE_CHECKING:
    from collections.abc import Callable

BUSY_TIP = "Wait until the test or tuning is done"
FIRST = updates.Status(State.IDLE, "ZenWatt has not looked for updates since it was started.")
# The buttons of each state; the first one is what to do. A state with a command shows that first instead.
BUTTONS = {
    State.IDLE: ("check",),
    State.NO_RELEASE: ("check",),
    State.FAILED: ("check",),
    State.CURRENT: ("check",),
    State.PATCH: ("update", "page"),
    State.BLOCKED: ("check", "page"),
    State.ANNOUNCE: ("page", "check"),
    State.TOOLS: ("tools", "check"),
    State.UPDATED: ("quit",),
    State.KEPT: ("check", "page"),
    State.UNFINISHED: ("finish", "undo"),
    State.HALF: ("undo",),
    State.BACK: ("quit",),
    State.BROKEN: ("check",),
}
RESTART = (State.UPDATED, State.BACK)  # the files are of another version than the program that runs
CUT_OFF = (State.UNFINISHED, State.HALF, State.BROKEN)
AT_WORK = "ZenWatt is being updated. Wait until that is done."
CHANGED = "The files of ZenWatt changed since it was started. Settings > Check for updates says what to do."


class UpdateDialog(QDialog):
    news = Signal(str)  # the newer version that the last check found, or an empty string
    cut_off = Signal(bool)  # an update did not get to its end, and waits for the user
    quit_asked = Signal()
    _finished = Signal(object)
    _progress = Signal(str)

    def __init__(
        self,
        is_busy: Callable[[], bool] = lambda: False,
        copy: Callable[[], updates.Copy] = updates.this_copy,
        run_step: updates.RunStep = installer_step,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Updates")
        self._is_busy, self._copy, self._run_step = is_busy, copy, run_step
        self.status = FIRST
        self.running = ""  # "check" or "update" while the worker has it
        self.stale = False  # an update moved files under the program that runs
        self._ask_busy = start_guard.AskWindow(lambda: bool(self._waits_for()), self)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="updates")
        self._finished.connect(self._on_finished)
        self._progress.connect(self._show_text)

        column = QVBoxLayout(self)
        column.setSpacing(12)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.message.setMinimumWidth(460)
        self.message.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        column.addWidget(self.message)
        self.command_row = CommandRow()
        column.addWidget(self.command_row)
        row, icons = QHBoxLayout(), QStyle.StandardPixmap
        self.buttons: dict[str, QPushButton] = {}
        for key, icon, label, tip, act in (
            ("check", icons.SP_BrowserReload, "Check for updates", "Asks GitHub for a newer ZenWatt", self.check),
            ("update", icons.SP_ArrowDown, "Update", "", self.update_now),
            ("tools", icons.SP_ArrowDown, "Update tools", "", self.update_now),
            ("finish", icons.SP_ArrowDown, "Finish update", "", self.update_now),
            ("undo", icons.SP_ArrowBack, "Go back", "", self.go_back),
            ("quit", icons.SP_DialogCloseButton, "Quit ZenWatt",
             "Closes ZenWatt, also in the top bar. Then open it again from your app menu", self.quit_asked.emit),
            ("page", icons.SP_DialogOpenButton, "Release page", "Opens the release on GitHub in your browser",
             self._open_page),
        ):  # fmt: skip
            button = QPushButton(self.style().standardIcon(icon), label)
            button.setAutoDefault(False)
            button.setToolTip(tip)
            button.setAccessibleDescription(tip)
            button.clicked.connect(lambda _c=False, a=act: a())
            row.addWidget(button)
            self.buttons[key] = button
        row.addStretch(1)
        self.close_btn = QPushButton("Close")
        self.close_btn.setAutoDefault(False)
        self.close_btn.clicked.connect(self.reject)
        row.addWidget(self.close_btn)
        column.addLayout(row)

        self._ticks = QTimer(self)  # a test can end, or start by itself, while this is open
        self._ticks.setInterval(1000)
        self._ticks.timeout.connect(self._sync)
        self._show_text(self.status.text)
        self._sync()

    # -- work -----------------------------------------------------------
    def check(self) -> None:
        if self.running or self.status.state in RESTART:  # the files are of another version than what runs now
            return
        cut_off = self.status.state in CUT_OFF or updates.interrupted(updates.HERE)
        self._start(
            "check", "Looking at the interrupted update..." if cut_off else "Asking GitHub for updates...", self._look
        )

    def _look(self) -> updates.Status:
        if not self.stale:
            return updates.check(self._copy())
        whole = "ZenWatt's files are whole and pass the start-up check. Quit ZenWatt and open it again to use them."
        return updates.unfinished(self._copy().root) or updates.Status(State.BACK, whole)

    def look_at_start(self) -> None:
        """Without the network: is there an update that was cut off?"""
        if not self.running and updates.interrupted(updates.HERE):
            self._start(
                "check", "Looking at the interrupted update...",
                lambda: updates.unfinished(self._copy().root) or FIRST,
            )  # fmt: skip

    def _waits_for(self) -> str:
        """Why no update can start now, or an empty string."""
        return start_guard.reason(but=self) or (BUSY_TIP if self._is_busy() else "")

    def update_now(self) -> None:
        state, version, step, say, busy = (
            self.status.state, self.status.version, self._run_step, self._say, self._ask_busy
        )  # fmt: skip
        work = {
            State.PATCH: lambda: updates.update(self._copy(), version, step, say, busy),
            State.TOOLS: lambda: updates.update_tools(self._copy(), step, say, busy),
            State.UNFINISHED: lambda: updates.finish(self._copy(), step, say, busy),
        }.get(state)
        self._change(work)

    def go_back(self) -> None:
        possible = self.status.state in (State.UNFINISHED, State.HALF)
        self._change((lambda: updates.undo(self._copy(), self._say, self._ask_busy)) if possible else None)

    def _change(self, work: Callable[[], updates.Status] | None) -> None:
        if self.running or work is None or self._waits_for():
            self._sync()
            return
        self._start("update", "Preparing...", work)

    def _start(self, what: str, text: str, work: Callable[[], updates.Status]) -> None:
        def job() -> None:
            try:
                status = work()
            except Exception as e:  # noqa: BLE001 -- whatever it is, the window must not stay on "Checking"
                failed = "The check" if what == "check" else "The update"
                status = updates.Status(State.FAILED, f"{failed} stopped unexpectedly: {type(e).__name__}: {e}")
            with contextlib.suppress(RuntimeError):  # the window is gone
                self._finished.emit(status)

        self.running = what
        if what == "update":  # set here, on the GUI thread: from now on no test starts
            start_guard.hold(self, AT_WORK)
        self._show_text(text)
        self._sync()
        try:
            self._pool.submit(job)
        except RuntimeError:  # shut down
            self.running = ""
            start_guard.hold(self, "")

    def _say(self, text: str) -> None:
        with contextlib.suppress(RuntimeError):  # an update goes on when the window is gone
            self._progress.emit(text)

    def _on_finished(self, status: updates.Status) -> None:
        if self.running == "update" and (
            status.state in (*RESTART, *CUT_OFF) or (status.state is State.FAILED and updates.interrupted(updates.HERE))
        ):
            self.stale = True
        if self.running == "check" and status.state is State.FAILED and self.status.state in CUT_OFF:
            status = self.status  # that check found out nothing, and the way to repair it must stay
        self.running, self.status = "", status
        start_guard.hold(self, CHANGED if self.stale else "")
        self._show_text(status.text)
        self._sync()
        newer = status.state in (State.PATCH, State.BLOCKED, State.ANNOUNCE)
        self.news.emit(status.version if newer else "")
        self.cut_off.emit(status.state in CUT_OFF)

    # -- what is shown ----------------------------------------------------
    def _show_text(self, text: str) -> None:
        if text != self.message.text():
            self.message.setText(text)

    def _sync(self) -> None:
        shown = () if self.running else BUTTONS[self.status.state]
        self.command_row.show_command("" if self.running else self.status.command)
        for key, button in self.buttons.items():
            button.setVisible(key in shown)
            first = shown[:1] == (key,) and not self.status.command
            button.setStyleSheet(button_qss(theme.BTN_GREEN) if first else "")
        busy = self._waits_for()
        for key, tip in (
            ("update", f"Installs ZenWatt {self.status.version} and checks that it starts; if not, goes back to this "
             "version. Asks for your password only if LACT or ZenSMU needs its update too"),
            ("tools", "Installs the versions ZenWatt was tested with. Asks for your password"),
            ("finish", f"Sets up ZenWatt {self.status.version} and checks that it starts; if not, goes back"),
            ("undo", "Puts the previous version in place and checks that it starts. Files of yours stay"),
        ):  # fmt: skip
            self.buttons[key].setEnabled(not busy)
            self.buttons[key].setToolTip(busy or tip)
            self.buttons[key].setAccessibleDescription(busy or tip)
        updating = self.running == "update"
        self.close_btn.setVisible(self._can_close() or updating)
        self.close_btn.setEnabled(not updating)
        self.close_btn.setToolTip("Wait until the update is done" if updating else "")

    def _can_close(self) -> bool:
        return self.running != "update" and (bool(self.running) or self.status.state not in RESTART)

    def _open_page(self) -> None:
        opened, text = zenwatt_profile.open_page(updates.release_page(self.status.version))
        if not opened:
            self._show_text(f"{self.status.text}\n{text}")

    def showEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().showEvent(event)
        self._sync()
        self._ticks.start()

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().hideEvent(event)
        self._ticks.stop()

    def reject(self) -> None:
        if self._can_close():  # its window keeps the main window from working on files that change or changed
            super().reject()

    def shutdown(self) -> None:
        self._ticks.stop()
        start_guard.hold(self, "")
        self._pool.shutdown(wait=False, cancel_futures=True)
