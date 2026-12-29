"""Fans page: speeds of the case and CPU fans, and how each one is driven, through CoolerControl.

Requests run on one worker thread, so a slow or missing service never blocks
the window. Nothing is read until the page is shown, and nothing is written
until Apply. A fan given back to Automatic is run by the BIOS again.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import replace

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from corecycler.gui.style import button_qss, theme
from corecycler.gui.widgets.app_row import AppRow
from corecycler.gui.widgets.fit import page_layout
from corecycler.gui.widgets.service_page import POLL_MS, RETRY_MS, CommandRow, Notices, ServicePage
from corecycler.power import coolercontrol as cc
from corecycler.power import companion, fan_driver, service_state, zenwatt_profile

log = logging.getLogger(__name__)

AUTO_TIP = (
    "The BIOS runs this fan with its own curve.\n"
    "On some Gigabyte boards that curve is only fully back after a restart."
)
CONNECT_STEPS = (
    "1. Open CoolerControl and go to Access, then Access Tokens.\n"
    "2. Create a token with write access and copy it.\n"
    "3. Paste it here."
)

KEPT = "Applied. CoolerControl keeps this after sleep and a restart, also without ZenWatt."
KEPT_FOR_NOW = "Applied, until the PC restarts: CoolerControl is set not to set the fans at start."
NOT_IN_FORCE = (
    "Some settings below were changed here and are not applied, so the fans do not use them. "
    "Undo changes shows what they really use."
)
NOT_AT_BOOT = "CoolerControl is set not to set the fans when the PC starts, so the BIOS runs them then."
POWER_LINK = "CoolerControl switches fan settings with the power mode of Linux, which can replace what you set here."


def installer_step(script: str, step: str, timeout: int) -> None:
    """Run one step of install.sh as root, after the password window. Raises RuntimeError with the reason."""
    proc = subprocess.run(  # noqa: S603, S607
        ["pkexec", "/bin/bash", script, step, "--as-root"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines() or [f"exit code {proc.returncode}"]
        # What apt says went wrong tells more than the last line, which only points to it.
        raise RuntimeError(next((line for line in reversed(lines) if line.startswith("E: ")), lines[-1]))


class FanBox(QGroupBox):
    """One fan: its speed now and how it is driven."""

    changed = Signal()
    rename = Signal(object)

    def __init__(self, fan: cc.Fan, parent=None):
        super().__init__(parent)
        self.fan = fan
        self.edited = False
        self._shown = fan.plan  # what the settings below started from
        # After an Apply that went wrong: the plan that may be in use, or True when the fan took another one.
        # A reading that fits is ZenWatt's own work, not a change from outside.
        self.sent: cc.Plan | bool = False
        self.trouble = ""  # what CoolerControl noticed about this fan
        self._temps: list[cc.Temp] = []
        grid = QGridLayout(self)
        grid.setColumnStretch(3, 1)
        self.now = QLabel()
        self.now.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        grid.addWidget(self.now, 0, 0, 1, 4)
        self.rename_btn = QPushButton("Rename")
        self.rename_btn.setToolTip("Give this fan a name you recognise, such as CPU or Front")
        self.rename_btn.clicked.connect(lambda: self.rename.emit(self.fan))
        grid.addWidget(self.rename_btn, 0, 4)
        self.mode = QComboBox()
        self.mode.setAccessibleName("How the fan is driven")
        for text, mode, tip in (
            ("Automatic", cc.AUTO, AUTO_TIP),
            ("Fixed speed", cc.FIXED, "Always the same speed, however hot it gets"),
            ("Curve", cc.CURVE, "Faster as the chosen temperature rises"),
        ):
            self.mode.addItem(text, mode)
            self.mode.setItemData(self.mode.count() - 1, tip, Qt.ItemDataRole.ToolTipRole)
        self.mode.currentIndexChanged.connect(self._edit)
        grid.addWidget(self.mode, 1, 0)
        low = cc.lowest(fan)
        self.speed = QSpinBox()
        self.speed.setRange(low, fan.highest)
        self.speed.setSuffix(" %")
        self.speed.setAccessibleName("Fan speed")
        self.speed.valueChanged.connect(self._edit)
        grid.addWidget(self.speed, 1, 1)
        self.source = QComboBox()
        self.source.setAccessibleName("Temperature the curve follows")
        self.source.setToolTip("The temperature this curve follows")
        self.source.setPlaceholderText("Choose a temperature")
        self.source.currentIndexChanged.connect(self._edit)
        grid.addWidget(self.source, 1, 2)
        self.points_host = QWidget()
        row = QGridLayout(self.points_host)
        row.setContentsMargins(0, 0, 0, 0)
        self.points: dict[int, QSpinBox] = {}
        for column, temp in enumerate(cc.CURVE_TEMPS):
            spin = QSpinBox()
            spin.setRange(low, fan.highest)
            spin.setSuffix(" %")
            spin.setAccessibleName(f"Fan speed at {temp} °C")
            if temp == cc.FULL_AT:
                spin.setRange(100, 100)
                spin.setEnabled(False)
                spin.setToolTip("Always full speed here, to protect the hardware")
            spin.valueChanged.connect(self._edit)
            row.addWidget(QLabel(f"{temp} °C"), 0, column)
            row.addWidget(spin, 1, column)
            self.points[temp] = spin
        grid.addWidget(self.points_host, 2, 0, 1, 5)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        self.notice.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.notice.setStyleSheet(f"color: {theme.COLOR_WARN};")
        grid.addWidget(self.notice, 3, 0, 1, 5)
        self.show_fan(fan)

    def show_fan(self, fan: cc.Fan, temps: list[cc.Temp] | None = None, trouble: str | None = None) -> None:
        """New live values; the settings follow too unless the user is changing them."""
        if trouble is not None:
            self.trouble = trouble
        self.fan = fan
        self.setTitle(fan.name)
        if fan.rpm:
            text = f"{fan.rpm:,} RPM"
        else:
            text = "Not turning, or nothing connected" if fan.rpm == 0 else "Speed not reported"
        if fan.duty is not None:
            text += f"  ·  {fan.duty:.0f}%"
        if not fan.controllable:
            text += "  ·  shown only; this fan cannot be controlled"
        self.now.setText(text)
        self.now.setToolTip(f"{fan.device_name}, {fan.channel}")
        if temps is not None:
            self._temps = temps
            self._show_temps(temps)
        self._show_other(fan.plan)
        if temps is not None and self.sent in (True, fan.plan):
            self._shown, self.sent = fan.plan, False
        self.edited = self.edited and self.plan() != fan.plan
        if not self.edited and not self._typing():
            self._show_plan(fan.plan)
        self._show_mode()

    def set_locked(self, locked: bool) -> None:
        """Nothing can be changed, and the texts stay readable and can be copied."""
        for part in (self.mode, self.speed, self.source, self.points_host, self.rename_btn):
            part.setEnabled(not locked)

    def _typing(self) -> bool:
        """A number is half typed, such as the 7 of 75: too low to count as a change yet."""
        return any(s.hasFocus() and not s.hasAcceptableInput() for s in (self.speed, *self.points.values()))

    def _show_temps(self, temps: list[cc.Temp]) -> None:
        with QSignalBlocker(self.source):
            if [self.source.itemData(i) for i in range(self.source.count())] != [t.key for t in temps]:
                chosen = self.source.currentData()
                self.source.clear()
                for t in temps:
                    self.source.addItem(t.label, t.key)
                # A sensor that went away is never swapped for another one: the user chooses again.
                self.source.setCurrentIndex(self._find_source(chosen))
            for i, t in enumerate(temps):
                now = "no reading" if t.celsius is None else f"{t.celsius:.0f} °C"
                self.source.setItemText(i, f"{t.label} ({now})")

    def _first_choice(self) -> int:
        """The processor's sensor, which sorts first; without one that works the user has to choose."""
        return 0 if self._temps and self._temps[0].cpu and self._temps[0].celsius is not None else -1

    def _find_source(self, key) -> int:
        return next((i for i in range(self.source.count()) if self.source.itemData(i) == key), -1)

    def _show_other(self, plan: cc.Plan) -> None:
        """A list entry for a CoolerControl profile, only while the fan really runs on it."""
        with QSignalBlocker(self.mode):
            other = self.mode.findData(cc.OTHER)
            if plan.mode != cc.OTHER:
                if other >= 0:
                    self.mode.removeItem(other)
                return
            if other < 0:
                self.mode.addItem("", cc.OTHER)
                other = self.mode.count() - 1
            self.mode.setItemText(other, f"CoolerControl: {plan.other}")

    def _show_plan(self, plan: cc.Plan) -> None:
        self._shown = plan
        widgets = (self.mode, self.speed, self.source, *self.points.values())
        _blockers = [QSignalBlocker(w) for w in widgets]
        self.mode.setCurrentIndex(self.mode.findData(plan.mode))
        # Wide enough for the speed it really has: a box would show another number instead.
        speeds = [cc.lowest(self.fan), self.fan.highest] + [plan.speed] * (plan.mode == cc.FIXED)
        self.speed.setRange(min(speeds), max(speeds))
        self.speed.setValue(plan.speed)
        for temp, spin in self.points.items():
            spin.setValue(plan.curve[temp])
        self.source.setCurrentIndex(self._first_choice() if plan.source is None else self._find_source(plan.source))
        del _blockers

    def _show_mode(self) -> None:
        mode = self.mode.currentData()
        self.mode.setVisible(self.fan.controllable)
        self.speed.setVisible(self.fan.controllable and mode == cc.FIXED)
        self.source.setVisible(self.fan.controllable and mode == cc.CURVE)
        self.points_host.setVisible(self.fan.controllable and mode == cc.CURVE)
        self.mode.setToolTip(self.mode.currentData(Qt.ItemDataRole.ToolTipRole) or "")
        about = (self._meanwhile(), self._notice(mode)) if self.fan.controllable else ()
        notice = " ".join(filter(None, (self.trouble, *about)))
        self.notice.setText(notice)
        self.notice.setVisible(bool(notice))

    def _meanwhile(self) -> str:
        """The fan runs on something else than when the user began to change these settings."""
        now = self.fan.plan
        if not self.edited or now == self._shown:
            return ""
        if now.changed:
            text = "a curve that may be too slow when it gets hot"
        elif now.mode == cc.OTHER:
            text = f"the CoolerControl profile {now.other}"
        else:
            text = {cc.AUTO: "Automatic", cc.FIXED: f"a fixed speed of {now.speed}%"}.get(now.mode, "another curve")
        return f"Changed outside ZenWatt meanwhile: this fan now runs on {text}. Apply replaces that."

    def _notice(self, mode: str) -> str:
        """What the user has to know about the settings shown now."""
        if mode == cc.OTHER and self.fan.plan.changed:
            return (
                "This curve was changed outside ZenWatt and may be too slow when it gets hot. "
                "Choose Curve and Apply to replace it."
            )
        if mode == cc.FIXED:
            text = "The fan keeps this speed however hot it gets, also after ZenWatt is closed or the PC restarts."
            low = cc.lowest(self.fan)
            return f"This speed is below {low}%, so the fan may stop. {text}" if self.speed.value() < low else text
        if mode == cc.CURVE:
            if self._has_reading():
                return ""
            if self.source.currentIndex() >= 0:
                return "The chosen temperature gives no reading, so the curve cannot work. Choose another one."
            if self.edited or self.fan.plan.mode != cc.CURVE:
                return "Choose which temperature this curve follows."
            return "The temperature this curve follows is missing. Choose another one and Apply."
        return ""

    def _has_reading(self) -> bool:
        return any(t.key == self.source.currentData() and t.celsius is not None for t in self._temps)

    def problem(self) -> str:
        """Why these settings cannot be applied, or an empty string."""
        plan = self.plan()
        text = cc.problem(plan, self.fan)
        if not text and plan.mode == cc.CURVE and not self._has_reading():
            return f"{self.fan.name}: the chosen temperature gives no reading. Choose another one."
        return text

    def _edit(self, *_args) -> None:
        self.edited = self.plan() != self.fan.plan
        self._show_mode()
        self.changed.emit()

    def plan(self) -> cc.Plan:
        mode = self.mode.currentData()
        if mode in (cc.AUTO, cc.OTHER):
            return self.fan.plan if mode == self.fan.plan.mode else cc.Plan(mode)
        if mode == cc.FIXED:
            return cc.Plan(mode, speed=self.speed.value())
        return cc.Plan(mode, curve={t: s.value() for t, s in self.points.items()}, source=self.source.currentData())

    def applied(self, plan: cc.Plan) -> None:
        """*plan* drives the fan now: known already, before the next reading."""
        self.fan = replace(self.fan, plan=plan)
        self.edited = False
        self._show_other(plan)
        self._show_plan(plan)
        self._show_mode()

    def drop_changes(self) -> None:
        self.edited = False
        self.show_fan(self.fan)


class FansTab(ServicePage):
    card_fans = Signal(object)  # names of the graphics cards whose fan CoolerControl drives

    def __init__(self, client: cc.CoolerControl | None = None, parent=None):
        super().__init__("fans", parent)
        self._service = cc.State()
        self._fancontrol = False
        self._driver_diag: fan_driver.DriverDiagnosis | None = None
        self._client = client or cc.CoolerControl()
        self._reading = False
        self._applying = False
        self._just_said = False  # the status line is about the action before this reading
        self._state = ""
        self._answers = False  # CoolerControl answers, whatever it says about the fans
        self._new_token = False  # the user is putting in another token while the fans are shown
        self._boxes: dict[tuple[str, str], FanBox] = {}
        self._build()

    # -- layout ---------------------------------------------------------
    def _build(self) -> None:
        page = page_layout(self, (16, 14, 16, 14))
        page.setSpacing(12)
        self.message = QLabel("Connecting to CoolerControl...")
        self.message.setWordWrap(True)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        page.addWidget(self.message)

        # What fixes the state named in the message: a command to run, or the token.
        self.command_row = CommandRow()
        self.command_row.copied.connect(lambda: self._say("Copied. Paste it into a terminal and press Enter."))
        self.command, self.copy_btn = self.command_row.command, self.command_row.copy_btn
        self.notices = Notices()
        page.addWidget(self.notices)
        page.addWidget(self.command_row)

        self.driver_box = QGroupBox("Motherboard fan driver")
        drv_layout = QVBoxLayout(self.driver_box)
        self.driver_label = QLabel()
        self.driver_label.setWordWrap(True)
        self.driver_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        drv_layout.addWidget(self.driver_label)
        drv_row = QHBoxLayout()
        self.driver_install_btn = QPushButton("Install fan driver")
        self.driver_install_btn.setStyleSheet(button_qss(theme.BTN_GREEN))
        self.driver_install_btn.clicked.connect(self._install_driver)
        drv_row.addWidget(self.driver_install_btn)
        drv_row.addStretch(1)
        drv_layout.addLayout(drv_row)
        self.driver_box.hide()
        page.addWidget(self.driver_box)

        self.app_row = AppRow(companion.COOLERCONTROL)
        self.app_row.open_clicked.connect(self._open)
        self.app_row.install_clicked.connect(self._install_app)
        self.open_btn = self.app_row.open_btn
        page.addWidget(self.app_row)

        self.connect_box = QGroupBox("Connect")
        connect = QGridLayout(self.connect_box)
        auto_label = QLabel(
            "Automatic: click Auto-connect to create a ZenWatt access token in CoolerControl "
            "(uses CoolerControl's default password if left empty)."
        )
        auto_label.setWordWrap(True)
        connect.addWidget(auto_label, 0, 0, 1, 3)
        self.cc_password = QLineEdit()
        self.cc_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.cc_password.setPlaceholderText("CoolerControl password (empty = default)")
        self.cc_password.setAccessibleName("CoolerControl password")
        self.cc_password.returnPressed.connect(self._auto_connect)
        self.auto_connect_btn = QPushButton("Auto-connect")
        self.auto_connect_btn.setStyleSheet(button_qss(theme.BTN_GREEN))
        self.auto_connect_btn.clicked.connect(self._auto_connect)
        connect.addWidget(self.cc_password, 1, 0)
        connect.addWidget(self.auto_connect_btn, 1, 1, 1, 2)
        steps = QLabel("Or paste a token manually:\n" + CONNECT_STEPS)
        steps.setWordWrap(True)
        connect.addWidget(steps, 2, 0, 1, 3)
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.token.setPlaceholderText("Access token")
        self.token.setAccessibleName("CoolerControl access token")
        self.token.textChanged.connect(self._sync_buttons)
        self.token.returnPressed.connect(self._connect)
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setStyleSheet(button_qss(theme.BTN_GREEN))
        self.connect_btn.clicked.connect(self._connect)
        self.connect_open_btn = QPushButton("Open CoolerControl")
        self.connect_open_btn.clicked.connect(self._open)
        connect.addWidget(self.token, 3, 0)
        connect.addWidget(self.connect_btn, 3, 1)
        connect.addWidget(self.connect_open_btn, 3, 2)
        connect.setColumnStretch(0, 1)
        page.addWidget(self.connect_box)

        self.content = QWidget()
        page.addWidget(self.content)
        box = QVBoxLayout(self.content)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(12)
        foot = QHBoxLayout()
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.clicked.connect(self.apply)
        self.undo_btn = QPushButton("Undo changes")
        self.undo_btn.setToolTip("Drop what you changed here and have not applied")
        self.undo_btn.clicked.connect(self._drop_changes)
        self.auto_btn = QPushButton("All fans automatic")
        self.auto_btn.setToolTip(AUTO_TIP.replace("this fan", "every fan"))
        self.auto_btn.clicked.connect(self._all_auto)
        self.token_btn = QPushButton("Change token")
        self.token_btn.setToolTip("Connect with another CoolerControl access token, such as one with write access")
        self.token_btn.clicked.connect(lambda: self._ask_token(not self._new_token))
        for button in (self.apply_btn, self.undo_btn, self.auto_btn):
            foot.addWidget(button)
        foot.addStretch(1)
        foot.addWidget(self.token_btn)
        box.addLayout(foot)
        self._fans = QVBoxLayout()
        self._fans.setSpacing(12)
        box.addLayout(self._fans)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        page.insertWidget(1, self.status)
        page.addStretch(1)
        for part in (self.connect_box, self.content, self.status):
            part.hide()

    # -- worker ---------------------------------------------------------
    def _on_finished(self, what: str, result, error) -> None:
        if what == "read":
            self._reading = False
            if error is not None:
                self._show_problem(error)
            else:
                self._show(*result)
        elif what == "connect":
            self._applying = False
            if error is not None:
                self._say(f"Not connected: {error}", bad=True)
                self._read_after()
            else:
                fans, unsaved = result
                self.token.clear()
                self.cc_password.clear()
                self._new_token = False
                self._show(*fans)
                self._say(unsaved or "Connected.", bad=bool(unsaved))
        elif what == "install_driver":
            self._applying = False
            if error is not None:
                self._say(f"Fan driver not installed: {error}", bad=True)
            else:
                self._say(result or "Fan driver installed. Checking for fans...")
            self._read_after()
        elif what == "install_app":
            self._applying = False
            if error is not None:
                self._say(f"Desktop app not installed: {error}", bad=True)
            else:
                self._say(result)
            self._show_app()
            self._read_after()
        elif what == "apply":
            self._applying = False
            done, unsure, failed, rest, read_only = result or ([], [], [f"{error}."], [], False)
            for fan, plan in done:
                if box := self._boxes.get(fan.key):  # it may be gone by now
                    box.applied(plan)
            for fan, sent, _text in unsure:
                if box := self._boxes.get(fan.key):
                    box.sent = sent
            parts = [("Applied: ", ", ".join(fan.name for fan, _ in done) + "." if done else "")]
            parts.append(("Not confirmed: ", " ".join(text for *_, text in unsure if text)))
            parts.append(("Not applied: ", " ".join(failed)))
            parts.append(("Not tried: ", ", ".join(rest) + "." if rest else ""))
            wrong = bool(unsure or failed)
            kept = KEPT if self._service.at_boot else KEPT_FOR_NOW
            self._say(" ".join(head + text for head, text in parts if text) if wrong else kept, bad=wrong)
            if read_only:
                self._ask_token(True)
            self._read_after()
        elif what == "rename":
            self._applying = False
            if error is not None:
                self._say(f"Not renamed: {error}", bad=True)
                if isinstance(error, cc.FansReadOnly):
                    self._ask_token(True)
            self._read_after()
        self._sync_buttons()

    def _read_after(self) -> None:
        """Read again after an action, whose result stays on screen."""
        self._just_said = True
        self.refresh()

    def refresh(self) -> None:
        if not self._reading and not self._applying:
            self._reading = True
            self._run("read", lambda: (*self._client.look(), service_state.fancontrol_runs(), fan_driver.diagnose()))

    # -- showing --------------------------------------------------------
    def _show_problem(
        self, error, cards: tuple[str, ...] = (), driver_diag: fan_driver.DriverDiagnosis | None = None
    ) -> None:
        state = getattr(error, "state", cc.FAILED)
        if state != self._state and not self._just_said:  # that was about something else
            self._say("")
        self._just_said = False
        self._state = state
        for box in self._boxes.values():
            if box.sent is True:  # by the time the fans are back, anything can have changed them
                box.sent = False
        self.notices.hide()
        self.card_fans.emit(cards)
        text = str(error)
        if state == cc.FAILED and isinstance(error, cc.FansError):
            text = f"{text}.\nZenWatt keeps trying.".replace("..", ".")
        if text != self.message.text():
            self.message.setText(text)
        self.message.show()
        self.content.hide()
        self._driver_diag = driver_diag
        show_driver = bool(driver_diag and driver_diag.needs_driver)
        if show_driver and driver_diag is not None:
            self.driver_label.setText(driver_diag.summary)
            self.driver_install_btn.setText(f"Install {driver_diag.driver} fan driver")
            can_run = driver_diag.install_script is not None and shutil.which("pkexec") is not None
            self.driver_install_btn.setVisible(can_run)
            self.driver_install_btn.setEnabled(not self._applying)
        self.driver_box.setVisible(show_driver)
        command = {
            cc.NOT_INSTALLED: service_state.install_command("fans"),
            cc.NOT_RUNNING: cc.START_COMMAND,
        }.get(self._state, "")
        self.command_row.show_command(command)
        self.connect_box.setVisible(self._state == cc.NO_TOKEN)
        self._answers = isinstance(error, str)  # a text is about the fans: CoolerControl itself answered
        self._show_app()
        self._poll_every(RETRY_MS)

    def _show(
        self,
        fans: list[cc.Fan],
        temps: list[cc.Temp],
        service: cc.State | None = None,
        fancontrol: bool = False,
        driver_diag: fan_driver.DriverDiagnosis | None = None,
    ) -> None:
        self._service = service = service or cc.State()
        self._fancontrol = fancontrol
        if not fans:
            none = "CoolerControl found no case or CPU fans. The board's fan driver may be missing."
            self._show_problem(
                cc.SAFE_MODE if service.safe_mode else none,
                service.card_fans,
                None if service.safe_mode else driver_diag,
            )
            return
        if self._state:  # what was said about the earlier trouble is over
            self._say("")
        self._state, self._just_said = "", False
        self._poll_every(POLL_MS)
        self.message.hide()
        self.driver_box.hide()
        self.card_fans.emit(service.card_fans)
        self._show_service()
        self.connect_box.setVisible(self._new_token)
        self.content.show()
        self._answers = True
        self._show_app()
        for key in set(self._boxes) - {f.key for f in fans}:
            old = self._boxes.pop(key)
            self._fans.removeWidget(old)
            old.deleteLater()
        for fan in fans:  # the ones already shown stay, with what the user has not applied yet
            if fan.key not in self._boxes:
                box = FanBox(fan)
                box.changed.connect(self._on_edit)
                box.rename.connect(self._rename)
                self._fans.addWidget(box)
                self._boxes[fan.key] = box
        for fan in fans:
            self._boxes[fan.key].show_fan(fan, temps, service.trouble.get(fan.key, ""))
        self._sync_buttons()

    def _show_app(self) -> None:
        """What works with CoolerControl's own window now. While a token is asked for, the box for that opens it."""
        app, installed = companion.COOLERCONTROL, shutil.which("coolercontrol") is not None
        installable = os.path.exists(cc.SERVICE) and service_state.install_script() is not None
        installable = installable and all(shutil.which(tool) for tool in ("pkexec", "apt-get"))
        offer = companion.offer(
            app,
            installed=installed,
            page=cc.PAGE,
            opens=self._answers,
            installable=installable,
            entry=companion.entry_state(app),
        )
        self.app_row.show_offer(offer, "Wait until what ZenWatt is doing now is done" if self._applying else "")
        self.connect_open_btn.setVisible(not offer.open_tip)
        self.connect_open_btn.setToolTip(
            "Opens CoolerControl's own window" if installed else f"Opens {cc.PAGE} in your browser"
        )

    def _show_service(self) -> None:
        now, lines = self._service, [self._service.locked]
        if now.locked and self._changed():
            lines.append(NOT_IN_FORCE)
        old = now.age == service_state.OLDER and not now.safe_mode
        if now.age == service_state.NEWER:
            lines.append(
                f"CoolerControl {now.version} is newer than ZenWatt was tested with. "
                "Every change is read back, so the page says when one is not kept."
            )
        lines.append("" if now.at_boot else NOT_AT_BOOT)
        lines.append(POWER_LINK if now.power_link else "")
        if now.card_fans:
            lines.append(
                f"CoolerControl also sets the fan of {', '.join(now.card_fans)}. "
                "Set that fan in one place only: there, or on the Graphics card page."
            )
        lines.append(service_state.FANCONTROL if self._fancontrol else "")
        self.notices.show_lines(lines)
        command = (
            cc.update_command(desktop_app=shutil.which("coolercontrol") is not None)
            if old and shutil.which("apt")
            else ""
        )
        self.command_row.show_command(command)

    # -- changing -------------------------------------------------------
    def _on_edit(self) -> None:
        self._say("")
        if self._service.locked:
            self._show_service()
        self._sync_buttons()

    def _changed(self) -> list[FanBox]:
        return [b for b in self._boxes.values() if b.edited]

    def _drop_changes(self) -> None:
        for box in self._changed():
            box.drop_changes()
        self._on_edit()

    def apply(self) -> None:
        boxes = self._changed()
        self._apply([(b.fan, b.plan()) for b in boxes], [text for b in boxes if (text := b.problem())])

    def _all_auto(self) -> None:
        if self._service.locked:
            return
        driven = {k: b for k, b in self._boxes.items() if b.fan.controllable and b.fan.plan.mode != cc.AUTO}
        edited = {k: b for k, b in self._boxes.items() if b.edited}
        if not driven or self._applying or not self._may_reset(list(driven.values()), list(edited.values())):
            return
        # A reading may have come in while the question was open: only what it named, and still there.
        for box in [b for k, b in self._boxes.items() if b is driven.get(k) or b is edited.get(k)]:
            box.drop_changes()
        fans = [b.fan for k, b in self._boxes.items() if b is driven.get(k)]
        self._apply([(f, cc.Plan()) for f in fans if f.controllable and f.plan.mode != cc.AUTO], [])

    def reset_target(self) -> bool:
        """All fans automatic would change something now. Asks CoolerControl: not for the window's thread."""
        fans, _temps, state = self._client.look()
        return not state.locked and any(f.controllable and f.plan.mode != cc.AUTO for f in fans)

    def _may_reset(self, driven: list[FanBox], edited: list[FanBox]) -> bool:
        text = (
            f"Give {', '.join(b.fan.name for b in driven)} back to the BIOS?\n\n"
            "The speeds and curves set now are not kept here. To use them again you have to set them again."
        )
        if edited:
            text += f"\n\nChanges you have not applied are dropped too: {', '.join(b.fan.name for b in edited)}."
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        return QMessageBox.question(self, "All fans automatic", text, yes | no, no) == yes

    def _apply(self, work: list[tuple[cc.Fan, cc.Plan]], wrong: list[str]) -> None:
        if not work or self._applying or self._service.locked:
            return
        if wrong:
            self._say("Not applied: " + " ".join(wrong), bad=True)
            return

        def job():
            done, unsure, failed = [], [], []
            for i, (fan, plan) in enumerate(work):
                try:
                    self._client.apply(fan, plan)
                    done.append((fan, plan))
                except cc.FansError as e:
                    if e.unsure:
                        text = f"{fan.name} may already use its new setting, but {e}.".replace("..", ".")
                        unsure.append((fan, plan, text))
                    else:
                        failed.append(f"{fan.name}: {e}.".replace("..", "."))
                        if isinstance(e, cc.FansNotKept):
                            unsure.append((fan, True, ""))
                    # the next ones would fail the same way
                    if isinstance(e, cc.FansUnavailable | cc.FansReadOnly | cc.FansLocked):
                        return done, unsure, failed, [f.name for f, _ in work[i + 1 :]], isinstance(e, cc.FansReadOnly)
                except Exception as e:  # a fault in ZenWatt: what went before it still counts
                    log.exception("a fan setting could not be applied")
                    unsure.append((fan, plan, f"{fan.name} may already use its new setting, but {e}."))
                    return done, unsure, failed, [f.name for f, _ in work[i + 1 :]], False
            return done, unsure, failed, [], False

        self._applying = True
        self._say("Applying...")
        self._sync_buttons()
        self._run("apply", job)

    def _rename(self, fan: cc.Fan) -> None:
        if self._applying or self._service.locked:
            return
        name, ok = QInputDialog.getText(self, "Rename fan", "Name (empty brings back the original):", text=fan.name)
        if ok and name.strip() != fan.name and not self._service.locked:
            self._applying = True
            self._sync_buttons()
            self._run("rename", lambda: self._client.rename(fan, name))

    def _ask_token(self, show: bool) -> None:
        self._new_token = show
        self.connect_box.setVisible(show or self._state == cc.NO_TOKEN)
        if show:
            self.token.setFocus()

    def _connect(self) -> None:
        token = self.token.text().strip()
        if not token or self._applying:
            return

        def job():
            result, runs, diag = self._client.connect(token), service_state.fancontrol_runs(), fan_driver.diagnose()
            try:
                cc.save_token(token)  # only one that works
            except OSError as e:
                unsaved = f"Connected, but the token could not be saved: {e}. ZenWatt will ask for it again."
                return (*result, runs, diag), unsaved
            return (*result, runs, diag), ""

        self._applying = True
        self._sync_buttons()
        self._run("connect", job)

    def _auto_connect(self) -> None:
        if self._applying:
            return
        password = self.cc_password.text() or cc.DEFAULT_PASSWORD

        def job():
            token, *result = self._client.connect_with_password(password)
            runs, diag = service_state.fancontrol_runs(), fan_driver.diagnose()
            try:
                cc.save_token(token)
            except OSError as e:
                unsaved = f"Connected, but the token could not be saved: {e}. ZenWatt will ask for it again."
                return (*result, runs, diag), unsaved
            return (*result, runs, diag), ""

        self._applying = True
        self._say("Connecting to CoolerControl...")
        self._sync_buttons()
        self._run("connect", job)

    def _install_driver(self) -> None:
        diag = self._driver_diag
        if self._applying or diag is None or not diag.needs_driver or diag.install_script is None:
            return
        detail = (
            f"build and install the '{diag.driver}' DKMS kernel driver"
            if diag.kind == fan_driver.DKMS
            else f"load the '{diag.driver}' kernel module"
        )
        text = (
            f"ZenWatt detected {diag.board_label}.\n\n"
            f"This will ask for your administrator password, {detail}, "
            f"configure it to load at boot, and restart CoolerControl so your CPU and case fans appear.\n\n"
            "Proceed?"
        )
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        if QMessageBox.question(self, f"Install {diag.driver} fan driver", text, yes | no, yes) != yes:
            return
        script = str(diag.install_script)

        def job():
            installer_step(script, "fan-driver", timeout=300)
            return f"Installed and loaded the '{diag.driver}' fan driver. CoolerControl restarted."

        self._applying = True
        self._say(f"Installing {diag.driver} fan driver (may take a minute)...")
        self._sync_buttons()
        self._run("install_driver", job)

    def _install_app(self) -> None:
        script = service_state.install_script()
        if self._applying or script is None:
            return
        text = (
            "ZenWatt opens CoolerControl in your browser, so it does not need the desktop app.\n\n"
            "This will ask for your administrator password and install the desktop app with an icon in your app "
            "menu. It can also update the CoolerControl service, which restarts it. The fans here are locked "
            "until it is done.\n\nProceed?"
        )
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        answer = QMessageBox.question(self, "Install CoolerControl's desktop app", text, yes | no, yes)
        if answer != yes or self._applying:  # another change may have started while the question was open
            return

        def job():
            installer_step(str(script), "fans-app", timeout=1800)
            done = "CoolerControl's desktop app is installed."
            try:
                companion.show(companion.COOLERCONTROL)  # hidden here before: whoever installs it wants to see it
            except OSError as e:
                return f"{done} Its app menu entry is still hidden: {e}"
            shown = companion.entry_state(companion.COOLERCONTROL) == companion.SHOWN
            return f"{done} It is in your app menu." if shown else done

        self._applying = True
        self._say("Installing CoolerControl's desktop app (may take a few minutes)...")
        self._sync_buttons()
        self._run("install_app", job)

    def _say(self, text: str, bad: bool = False) -> None:
        self.status.setStyleSheet(f"color: {theme.COLOR_FAIL};" if bad else "")
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def _sync_buttons(self, *_args) -> None:
        changed, free, open_ = bool(self._changed()), not self._applying, not self._service.locked
        self.apply_btn.setEnabled(changed and free and open_)
        self.undo_btn.setEnabled(changed and free)
        driven = [b for b in self._boxes.values() if b.fan.controllable and b.fan.plan.mode != cc.AUTO]
        self.auto_btn.setEnabled(free and open_ and bool(driven))
        self.connect_btn.setEnabled(bool(self.token.text().strip()) and free)
        self.auto_connect_btn.setEnabled(free)
        self.driver_install_btn.setEnabled(free)
        self._show_app()
        for box in self._boxes.values():
            box.set_locked(not (free and open_))

    def _open(self) -> None:
        if shutil.which("coolercontrol") is None:
            opened, text = zenwatt_profile.open_page(cc.PAGE)
            if not opened:
                self._say(text, bad=True)
            return
        try:
            subprocess.Popen(  # noqa: S603, S607
                ["coolercontrol"], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except OSError as e:
            self._say(f"Could not open CoolerControl: {e}", bad=True)
