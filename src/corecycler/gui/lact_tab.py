"""LACT page: live GPU values and the main GPU settings, through the LACT service.

Requests run on one worker thread, so a slow or missing service never blocks
the window. Nothing is read until the page is shown, and nothing is written
until Apply; LACT then waits for Keep and reverts by itself without it.
"""

from __future__ import annotations

import functools
import math
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from corecycler.gui import start_guard
from corecycler.gui.style import theme
from corecycler.gui.widgets.app_row import AppRow
from corecycler.gui.widgets.service_page import POLL_MS, RETRY_MS, CommandRow, Notices, ServicePage
from corecycler.power import companion, lact, service_state
from corecycler.power.root_step import installer_step

if TYPE_CHECKING:
    from collections.abc import Callable

ROWS = (
    ("power_cap", "Power limit", " W", "The most power the card may draw."),
    ("voltage_offset", "Voltage offset", " mV", "Negative is an undervolt. Too low crashes the GPU under load."),
    ("core_offset", "Core clock offset", " MHz", "Shifts the core clock the card aims for."),
    ("max_memory_clock", "Maximum memory clock", " MHz", "Too high causes errors or a crash."),
)
KEPT = "Settings kept. LACT sets them again after sleep and a restart, also without ZenWatt."
UNCONFIRMED = "The last change was not confirmed, so check the card's settings when they are shown again."
OTHER_MAKERS = ("10DE:", "8086:")  # NVIDIA and Intel, which the AMD driver says nothing about
BUSY_TEXT = "Settings are locked while a test or tuning runs."
INSTALL_TIP = "Installs LACT and its background service. Asks for your password"
LACT_UNIT = Path("/etc/systemd/system/lactd.service")
LACT_SAVED = Path("/etc/lact/config.yaml")


@functools.cache
def _card_supported(script: str) -> bool:
    """install.sh decides which systems it has a LACT package for."""
    try:
        done = subprocess.run(  # noqa: S603, S607
            ["bash", script, "card-check"], capture_output=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def install_blocker() -> tuple[str, bool]:
    """Why ZenWatt cannot install LACT from here (empty: it can), and whether the terminal command still works."""
    if LACT_UNIT.is_file():
        return "LACT's service file is on this PC, but the lact program was not found, so nothing is installed.", False
    script = service_state.install_script()
    if script is None:
        return "This copy of ZenWatt has no installer, so it cannot add LACT.", False
    if shutil.which("apt-get") is None:
        return "ZenWatt's installer needs apt-get, which this system does not have.", False
    if not _card_supported(str(script)):
        return "ZenWatt's installer has no LACT package for this version of this system.", False
    if shutil.which("pkexec") is None:
        return "pkexec is missing, so ZenWatt cannot ask for your password. Use the command below instead.", True
    return "", True


def install_lact(busy: Callable[[], bool] = lambda: False) -> str:
    """Runs on the worker thread; returns what to say afterwards."""
    if busy():
        raise RuntimeError("a test or tuning runs now. Nothing was changed")
    saved = LACT_SAVED.exists() or (LACT_SAVED.parent.is_dir() and not os.access(LACT_SAVED.parent, os.X_OK))
    installer_step("card", timeout=1800)
    if shutil.which("lact") is None:
        raise RuntimeError("the installer finished, but the lact program is not there")
    done = "LACT is installed."
    if saved:
        done += f" Settings saved in {LACT_SAVED} are used again."
    try:
        companion.hide(companion.LACT)  # as the terminal installer does: ZenWatt opens it from here
    except OSError as e:
        return f"{done} Its app menu entry was not hidden: {e}"
    return done


class LactTab(ServicePage):
    def __init__(self, client: lact.LactClient | None = None, is_busy: Callable[[], bool] = lambda: False, parent=None):
        super().__init__("lact", parent)
        self._client = client or lact.LactClient()
        self._is_busy = is_busy
        self._reading = False
        self._applying = False
        self._installing = False
        self._ask_busy = start_guard.AskWindow(lambda: bool(self._install_waits_for()), self)
        self._blocker = ("", True)  # from install_blocker(), read with "not installed"
        self._confirming = False  # Keep or Revert is on its way to LACT
        self._gpu = ""  # the card the user chose; it stays chosen when it disappears
        self._gpu_name = ""
        self._shown = ""  # the card whose settings are in the boxes
        self._changes: dict = {}
        self._seconds_left = 0
        self._service = lact.State()
        self._cooler_cards: tuple[str, ...] = ()  # cards whose fan CoolerControl drives, as the Fans page saw it
        self._fancontrol = False
        self._build()
        self._countdown = QTimer(self)
        self._countdown.setInterval(1000)
        self._countdown.timeout.connect(self._tick)

    # -- layout ---------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll)
        host = QWidget()
        scroll.setWidget(host)
        page = QVBoxLayout(host)
        page.setContentsMargins(16, 14, 16, 14)
        page.setSpacing(12)

        self.message = QLabel("Connecting to LACT...")
        self.message.setWordWrap(True)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        page.addWidget(self.message)

        install_row = QHBoxLayout()
        icon = self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowDown)
        self.install_btn = QPushButton(icon, "Install LACT")
        self.install_btn.clicked.connect(self.install)
        self.install_btn.hide()
        install_row.addWidget(self.install_btn)
        install_row.addStretch(1)
        page.addLayout(install_row)
        self.install_status = QLabel()
        self.install_status.setWordWrap(True)
        self.install_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.install_status.hide()
        page.addWidget(self.install_status)

        self.command_row = CommandRow()
        page.addWidget(self.command_row)
        self.notices = Notices()
        page.addWidget(self.notices)
        self.app_row = AppRow(companion.LACT)
        self.app_row.open_clicked.connect(self._open_lact)
        self.open_btn = self.app_row.open_btn
        page.addWidget(self.app_row)

        self.content = QWidget()
        page.addWidget(self.content)
        page.addStretch(1)
        box = QVBoxLayout(self.content)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(12)

        head = QHBoxLayout()
        self.gpu_combo = QComboBox()
        self.gpu_combo.setPlaceholderText("Choose a card")
        self.gpu_combo.currentIndexChanged.connect(self._on_gpu_changed)
        head.addWidget(self.gpu_combo)
        head.addStretch(1)
        box.addLayout(head)

        self.live_box = QGroupBox("Now")
        self._live_grid = QGridLayout(self.live_box)
        self._live_grid.setHorizontalSpacing(24)
        self._live: dict[str, QLabel] = {}
        box.addWidget(self.live_box)

        self.settings_box = QGroupBox("Limits and clocks")
        grid = QGridLayout(self.settings_box)
        grid.setColumnStretch(3, 1)
        self._rows: dict[str, tuple[QLabel, QSpinBox, QPushButton, QLabel]] = {}
        for i, (key, name, unit, tip) in enumerate(ROWS):
            spin = QSpinBox()
            spin.setSuffix(unit)
            spin.setAccessibleName(name)
            spin.valueChanged.connect(lambda v, k=key: self._change(k, v))
            reset = QPushButton("Default")
            reset.setToolTip("Give this back to the card's own default")
            reset.clicked.connect(lambda _c=False, k=key: self._change(k, None))
            row = (QLabel(name), spin, reset, QLabel(tip))
            for column, widget in enumerate(row):
                grid.addWidget(widget, i, column)
            self._rows[key] = row
        box.addWidget(self.settings_box)

        self.fan_box = QGroupBox("Fan")
        fan_column = QVBoxLayout(self.fan_box)
        self.fan_host = QWidget()  # what can be locked; the text below it can always be copied
        fan_column.addWidget(self.fan_host)
        fan = QGridLayout(self.fan_host)
        fan.setContentsMargins(0, 0, 0, 0)
        self.fan_mode = QComboBox()
        for text, mode in (
            ("Automatic", lact.FAN_AUTO),
            ("Fixed speed", lact.FAN_STATIC),
            ("Curve", lact.FAN_CURVE),
        ):
            self.fan_mode.addItem(text, mode)
        self.fan_mode.currentIndexChanged.connect(self._fan_changed)
        fan.addWidget(self.fan_mode, 0, 0)
        self.fan_speed = QSpinBox()
        self.fan_speed.setSuffix(" %")
        self.fan_speed.setAccessibleName("Fan speed")
        self.fan_speed.valueChanged.connect(self._fan_changed)
        fan.addWidget(self.fan_speed, 0, 1)
        self._curve_host = QWidget()
        self._curve_grid = QGridLayout(self._curve_host)
        self._curve_grid.setContentsMargins(0, 0, 0, 0)
        self._curve: dict[int, QSpinBox] = {}
        fan.addWidget(self._curve_host, 1, 0, 1, 3)
        self.follows = QLabel()
        self.follows.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        fan_column.addWidget(self.follows)
        fan.setColumnStretch(2, 1)
        box.addWidget(self.fan_box)

        foot = QHBoxLayout()
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.clicked.connect(self.apply)
        self.undo_btn = QPushButton("Undo changes")
        self.undo_btn.clicked.connect(self._drop_changes)
        self.keep_btn = QPushButton("Keep")
        self.keep_btn.clicked.connect(lambda: self._answer(True))
        self.revert_btn = QPushButton("Revert")
        self.revert_btn.clicked.connect(lambda: self._answer(False))
        self.status = QLabel()
        self.status.setWordWrap(True)
        for button in (self.apply_btn, self.undo_btn, self.keep_btn, self.revert_btn):
            foot.addWidget(button)
        foot.addWidget(self.status, 1)
        box.addLayout(foot)
        self.content.hide()
        self._sync_buttons()

    # -- worker ---------------------------------------------------------
    def _on_finished(self, what: str, result, error) -> None:
        if what == "read":
            self._reading = False
            if self._installing:  # asked before the install began
                return
            if error is not None:
                self._show_unavailable(error)
            else:
                self._service, self._fancontrol, *card = result
                self._show(*card)
        elif what == "install":
            self._installing = False
            start_guard.hold(self, "")
            if error is not None:
                self._say_install(f"LACT was not installed: {error}", bad=True)
            else:
                self._say_install(result)
            self._show_install()
            self.refresh()
        elif what == "apply":
            self._applying = False
            if isinstance(error, lact.LactLocked):
                self._service = error.state
                self._changes.clear()
                self._shown = ""  # the boxes hold the dropped changes until the next reading
                self._say(f"Not applied: {error}. The changes were dropped.", bad=True)
                self.refresh()
            elif error is not None:
                self._say(f"Not applied: {error}", bad=True)
            else:
                self._changes.clear()
                if self._shown == self._gpu:
                    self._seconds_left = result
                    self._countdown.start()
                    self._say_countdown()
                else:
                    self._say(UNCONFIRMED, bad=True)  # the card or LACT went away meanwhile
        elif what in ("keep", "revert"):
            self._confirming = False
            if isinstance(error, lact.LactUnavailable):
                self._say(f"LACT did not confirm this, so check the settings: {error}", bad=True)
            elif error is not None:
                self._say(f"LACT went back to the previous settings: {error}", bad=True)
            else:
                self._say(KEPT if what == "keep" else "Previous settings are back.")
            self.refresh()
        self._sync_buttons()

    # -- installing -----------------------------------------------------
    def install(self) -> None:
        if self._installing or self._install_waits_for() or service_state.install_script() is None:
            self._show_install()
            return
        self._installing = True
        start_guard.hold(self, "LACT is being installed. Wait until that is done.")
        self._say_install("")
        self.message.setText("Installing LACT (may take a few minutes)...")
        self.command_row.hide()
        self._show_install()
        self._run("install", lambda: install_lact(self._ask_busy))

    def _install_waits_for(self) -> str:
        """Why LACT cannot be installed now, or an empty string."""
        return start_guard.reason(but=self) or ("Wait until the test or tuning is done" if self._is_busy() else "")

    def _show_install(self) -> None:
        offered = self._installing or (self.message.text() == lact.NOT_INSTALLED and not self._blocker[0])
        busy = self._install_waits_for()
        self.install_btn.setVisible(offered)
        self.install_btn.setEnabled(not self._installing and not busy)
        saved = f". Settings an earlier LACT saved in {LACT_SAVED} are used again" if LACT_SAVED.exists() else ""
        if self._installing:
            self.install_btn.setToolTip("LACT is being installed")
        elif busy:
            self.install_btn.setToolTip(busy)
        else:
            self.install_btn.setToolTip(INSTALL_TIP + saved)

    def _say_install(self, text: str, bad: bool = False) -> None:
        self.install_status.setStyleSheet(f"color: {theme.COLOR_FAIL};" if bad else "")
        self.install_status.setText(text)
        self.install_status.setVisible(bool(text))

    # -- reading --------------------------------------------------------
    def refresh(self) -> None:
        if self._reading or self._installing:
            return
        self._reading = True
        wanted = self._gpu

        def read():
            try:
                return self._client.state(), service_state.fancontrol_runs(), *read_card()
            except lact.LactUnavailable as e:
                if str(e) == lact.NOT_INSTALLED:
                    self._blocker = install_blocker()
                raise

        def read_card():
            devices = self._client.devices()
            ids = [d["id"] for d in devices]
            gpu = wanted or (ids[0] if ids else "")
            if gpu not in ids:
                return devices, gpu, None
            try:
                return devices, gpu, self._client.read(gpu)
            except lact.LactUnavailable:  # LACT itself, not this card
                raise
            except lact.LactError as e:  # only this card: the others can still be chosen
                return devices, gpu, e

        self._run("read", read)

    def _show_unavailable(self, error) -> None:
        text, command = str(error), getattr(error, "command", "")
        if text == lact.NOT_INSTALLED and self._blocker[0]:
            why, terminal_works = self._blocker
            text = f"{text.splitlines()[0]}\n{why} Its own page: {lact.PAGE}"
            command = command if terminal_works else ""
        if self._countdown.isActive() or self._applying:
            self._countdown.stop()
            text += "\nThe last change was not confirmed. Check the settings when LACT is back."
            self._say(UNCONFIRMED, bad=True)
        elif self._changes:
            text += "\nThe changes you had not applied were dropped."
            self._say("The changes you had not applied were dropped.", bad=True)
        if text != self.message.text():  # else a poll would drop what the user is selecting
            self.message.setText(text)
        self.message.show()
        self.command_row.show_command(command)
        self._show_install()
        self._show_app(answers=isinstance(error, str))  # a text is about the cards: LACT itself answered
        self.notices.hide()
        self.content.hide()
        self._changes.clear()
        self._shown = ""
        self._poll_every(RETRY_MS)

    def _show(self, devices: list[dict], gpu: str, data: dict | lact.LactError | None) -> None:
        if not devices:
            why = "for example because its driver is not loaded"
            self._show_unavailable(f"LACT is running but found no graphics card, {why}.")
            return
        if self._gpu and gpu != self._gpu:
            self.refresh()  # another GPU was picked while this answer was on its way
            return
        self._poll_every(POLL_MS)
        readable = isinstance(data, dict)
        self.message.setVisible(not readable)
        self.install_btn.hide()
        self.content.show()
        self._gpu = gpu
        with QSignalBlocker(self.gpu_combo):
            self.gpu_combo.clear()
            for d in devices:
                self.gpu_combo.addItem(lact.card_label(d), d["id"])
            self.gpu_combo.setCurrentIndex(self.gpu_combo.findData(gpu))
        self._show_app(answers=True)
        self.live_box.setVisible(readable)
        self.command_row.hide()
        self._show_service()
        if not readable:
            self._show_gone(data)
            return
        self._gpu_name = self.gpu_combo.currentText()
        self._show_live(lact.readings(data["stats"]))
        if self._changes and self._service.locked and not self._applying:  # they would look like the card's own
            self._changes.clear()
            self._say("The changes you had not applied were dropped.", bad=True)
        if not self._applying and (not self._changes or self._shown != gpu):
            self._changes.clear()
            self._show_settings(data)
            self._shown = gpu
        self._sync_buttons()

    def _show_app(self, answers: bool) -> None:
        installed, entry = shutil.which("lact") is not None, companion.entry_state(companion.LACT)
        self.app_row.show_offer(companion.offer(companion.LACT, installed=installed, opens=answers, entry=entry))

    def set_cooler_cards(self, names: tuple[str, ...]) -> None:
        """Cards whose fan CoolerControl drives; the Fans page tells."""
        self._cooler_cards = names
        if not self.content.isHidden():
            self._show_service()

    def _show_service(self) -> None:
        now, lines = self._service, [self._service.locked]
        if now.age == service_state.NEWER:
            lines.append(
                f"LACT {now.version} is newer than ZenWatt was tested with, so check the values here after a change."
            )
        if now.profile:
            lines.append(f"LACT's own profile {now.profile} is active: what you change here goes into that profile.")
        if not now.overclocking and not self._gpu.upper().startswith(OTHER_MAKERS):
            lines.append("Overclocking support is off, so some settings are missing. You can switch it on in LACT.")
        if self._cooler_cards:
            lines.append(
                f"When the Fans page last looked, CoolerControl also set the fan of {', '.join(self._cooler_cards)}. "
                "Set that fan in one place only: there, or on this page."
            )
        lines.append(service_state.FANCONTROL if self._fancontrol else "")
        self.notices.show_lines(lines)

    def _show_gone(self, error: lact.LactError | None) -> None:
        """The chosen card is not there, or cannot be read (``error``). Its settings never
        move to another card, and only the user chooses one."""
        name = self.gpu_combo.currentText() or self._gpu_name or "The chosen card"
        if error is None:
            what = f"{name} has disappeared from LACT, for example because of a graphics reset."
        else:
            what = f"{name} cannot be read: {error}."
        self.message.setText(f"{what}\nIt is shown again when it is back. You can also choose another card.")
        if self._countdown.isActive():
            self._countdown.stop()
            self._say(UNCONFIRMED, bad=True)
        elif self._changes and not self._applying and not self._confirming:
            why = "disappeared" if error is None else "cannot be read"
            self._say(f"{name} {why}, so the changes you had not applied were dropped.", bad=True)
        self._changes.clear()
        self._shown = ""
        self.settings_box.hide()
        self.fan_box.hide()
        self._sync_buttons()

    def _show_live(self, values: list[tuple[str, str]]) -> None:
        if list(self._live) != [name for name, _ in values]:
            while (item := self._live_grid.takeAt(0)) is not None:
                item.widget().deleteLater()
            self._live = {}
            for i, (name, _) in enumerate(values):
                row, column = divmod(i, 3)
                self._live_grid.addWidget(QLabel(name), row, column * 2)
                self._live[name] = QLabel()
                self._live_grid.addWidget(self._live[name], row, column * 2 + 1)
        for name, text in values:
            self._live[name].setText(text)

    def _show_settings(self, data: dict) -> None:
        found = lact.settings(data)
        self.settings_box.setVisible(bool(found))
        for key, row in self._rows.items():
            setting = found.get(key)
            for widget in row:
                widget.setVisible(setting is not None)
            if setting is not None:
                with QSignalBlocker(row[1]):
                    row[1].setRange(setting.minimum, setting.maximum)
                    row[1].setValue(setting.value)
                row[2].setEnabled(setting.is_set)
        fan = lact.fan_state(data)
        self.fan_box.setVisible(fan is not None)
        if fan is None:
            return
        if list(self._curve) != list(fan["curve"]):
            while (item := self._curve_grid.takeAt(0)) is not None:
                item.widget().deleteLater()
            self._curve = {}
            for column, temp in enumerate(fan["curve"]):
                spin = QSpinBox()
                spin.setSuffix(" %")
                spin.setAccessibleName(f"Fan speed at {temp} °C")
                spin.valueChanged.connect(self._fan_changed)
                self._curve_grid.addWidget(QLabel(f"{temp} °C"), 0, column)
                self._curve_grid.addWidget(spin, 1, column)
                self._curve[temp] = spin
        with QSignalBlocker(self.fan_mode):
            self.fan_mode.setCurrentIndex(self.fan_mode.findData(fan["mode"]))
        for spin, value in [(self.fan_speed, fan["speed"]), *((self._curve[t], v) for t, v in fan["curve"].items())]:
            with QSignalBlocker(spin):
                spin.setRange(min(fan["minimum"], value), 100)
                spin.setValue(value)
        self.follows.setText(fan["follows"])
        self._show_fan_mode()

    def _show_fan_mode(self) -> None:
        mode = self.fan_mode.currentData()
        self.fan_speed.setVisible(mode == lact.FAN_STATIC)
        self._curve_host.setVisible(mode == lact.FAN_CURVE)
        self.follows.setVisible(mode == lact.FAN_CURVE)

    # -- changing -------------------------------------------------------
    def _change(self, key: str, value: int | None) -> None:
        self._changes[key] = value
        self._rows[key][2].setEnabled(value is not None)
        self._say(f"{dict((r[0], r[1]) for r in ROWS)[key]}: back to default on Apply." if value is None else "")
        self._sync_buttons()

    def _fan_changed(self, *_args) -> None:
        self._show_fan_mode()
        self._changes["fan"] = {
            "mode": self.fan_mode.currentData(),
            "speed": self.fan_speed.value() / 100,
            "curve": {t: s.value() / 100 for t, s in self._curve.items()},
        }
        self._say("")
        self._sync_buttons()

    def _drop_changes(self) -> None:
        self._changes.clear()
        self._say("")
        self._sync_buttons()
        self.refresh()

    def reset_target(self) -> str:
        """The first card with a setting that can go back to its default now, or "". Asks LACT: not for the
        window's thread."""
        if self._is_busy() or self._client.state().locked:
            return ""
        for device in self._client.devices():
            try:
                data = self._client.read(device["id"])
            except lact.LactUnavailable:  # LACT itself, not this card
                raise
            except lact.LactError:
                continue
            fan = lact.fan_state(data)
            if any(s.is_set for s in lact.settings(data).values()) or (fan and fan["mode"] != lact.FAN_AUTO):
                return device["id"]
        return ""

    def show_card(self, gpu: str) -> None:
        """Choose this card, unless the user is in the middle of something on another one."""
        if not (self._changes or self._applying or self._confirming or self._countdown_active()):
            self._gpu = gpu
            self.refresh()

    def _on_gpu_changed(self, _index: int) -> None:
        self._gpu = self.gpu_combo.currentData() or ""
        self._drop_changes()

    def apply(self) -> None:
        if not self._changes or self._is_busy() or self._shown != self._gpu or self._service.locked:
            self._sync_buttons()
            return
        fan = self._changes.get("fan")
        if fan and fan["mode"] == lact.FAN_CURVE:
            speeds = [s for _, s in sorted(fan["curve"].items())]
            if speeds != sorted(speeds):
                self._say("Not applied: the fan must not slow down as the GPU gets hotter.", bad=True)
                return
        gpu, changes = self._gpu, dict(self._changes)
        self._applying = True
        self._say("Applying...")
        self._sync_buttons()
        self._run("apply", lambda: self._client.apply(gpu, changes))

    def _tick(self) -> None:
        self._seconds_left -= 1
        if self._seconds_left > 0:
            self._say_countdown()
            return
        self._countdown.stop()
        self._say("Not confirmed in time, so LACT put the previous settings back.")
        self._sync_buttons()
        QTimer.singleShot(1000, self.refresh)

    def _say_countdown(self) -> None:
        self._say(f"Applied. Keep these settings? LACT reverts them in {math.ceil(self._seconds_left)} s.")

    def _answer(self, keep: bool) -> None:
        self._countdown.stop()
        self._confirming = True
        self._say("Keeping these settings..." if keep else "Putting the previous settings back...")
        self._sync_buttons()
        self._run("keep" if keep else "revert", lambda: self._client.confirm(keep))

    def _say(self, text: str, bad: bool = False) -> None:
        self.status.setStyleSheet(f"color: {theme.COLOR_FAIL};" if bad else "")
        self.status.setText(text)

    def _sync_buttons(self) -> None:
        waiting, busy = self._countdown_active() or self._confirming, self._is_busy()
        self.keep_btn.setVisible(waiting)
        self.revert_btn.setVisible(waiting)
        self.keep_btn.setEnabled(not self._confirming)
        self.revert_btn.setEnabled(not self._confirming)
        self.apply_btn.setVisible(not waiting)
        self.undo_btn.setVisible(not waiting)
        # Without this the boxes hold another card's values, or none.
        shown = self._shown == self._gpu and not self._service.locked
        self.apply_btn.setEnabled(bool(self._changes) and shown and not self._applying and not busy)
        self.undo_btn.setEnabled(bool(self._changes) and not self._applying)
        self.apply_btn.setToolTip(BUSY_TEXT if busy else "")
        self.gpu_combo.setEnabled(not waiting and not self._applying)
        for box in (self.settings_box, self.fan_host):
            box.setEnabled(shown and not waiting and not self._applying)

    def _countdown_active(self) -> bool:
        return hasattr(self, "_countdown") and self._countdown.isActive()

    def _open_lact(self) -> None:
        try:
            subprocess.Popen(  # noqa: S603, S607
                ["lact", "gui"], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except OSError as e:
            self.app_row.say(f"Could not open LACT: {e}", bad=True)
        else:
            self.app_row.say("")

    def shutdown(self) -> None:
        self._countdown.stop()
        super().shutdown()
