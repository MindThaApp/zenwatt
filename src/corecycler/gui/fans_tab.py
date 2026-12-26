"""Fans page: speeds of the case and CPU fans, and how each one is driven, through CoolerControl.

Requests run on one worker thread, so a slow or missing service never blocks
the window. Nothing is read until the page is shown, and nothing is written
until Apply. A fan given back to Automatic is run by the BIOS again.
"""

from __future__ import annotations

import shutil
import subprocess

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from corecycler.gui.style import button_qss, theme
from corecycler.gui.widgets.fit import page_layout
from corecycler.gui.widgets.service_page import POLL_MS, RETRY_MS, ServicePage
from corecycler.power import coolercontrol as cc

AUTO_TIP = (
    "The BIOS runs this fan with its own curve.\n"
    "On some Gigabyte boards that curve is only fully back after a restart."
)
CONNECT_STEPS = (
    "1. Open CoolerControl and go to Access, then Access Tokens.\n"
    "2. Create a token with write access and copy it.\n"
    "3. Paste it here."
)


class FanBox(QGroupBox):
    """One fan: its speed now and how it is driven."""

    changed = Signal()
    rename = Signal(object)

    def __init__(self, fan: cc.Fan, parent=None):
        super().__init__(parent)
        self.fan = fan
        self.edited = False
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
        low = max(cc.MIN_SPEED, fan.lowest)
        self.speed = QSpinBox()
        self.speed.setRange(low, fan.highest)
        self.speed.setSuffix(" %")
        self.speed.setAccessibleName("Fan speed")
        self.speed.valueChanged.connect(self._edit)
        grid.addWidget(self.speed, 1, 1)
        self.source = QComboBox()
        self.source.setAccessibleName("Temperature the curve follows")
        self.source.setToolTip("The temperature this curve follows")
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
        self.show_fan(fan)

    def show_fan(self, fan: cc.Fan, temps: list[cc.Temp] | None = None) -> None:
        """New live values; the settings follow too unless the user is changing them."""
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
            self._show_temps(temps)
        if not self.edited:
            self._show_plan(fan.plan)
        self._show_mode()

    def _show_temps(self, temps: list[cc.Temp]) -> None:
        with QSignalBlocker(self.source):
            if [self.source.itemData(i) for i in range(self.source.count())] != [t.key for t in temps]:
                chosen = self.source.currentData()
                self.source.clear()
                for t in temps:
                    self.source.addItem(t.label, t.key)
                self.source.setCurrentIndex(max(0, self._find_source(chosen)) if temps else -1)
            for i, t in enumerate(temps):
                self.source.setItemText(i, t.label if t.celsius is None else f"{t.label} ({t.celsius:.0f} °C)")

    def _find_source(self, key) -> int:
        return next((i for i in range(self.source.count()) if self.source.itemData(i) == key), -1)

    def _show_plan(self, plan: cc.Plan) -> None:
        widgets = (self.mode, self.speed, self.source, *self.points.values())
        blockers = [QSignalBlocker(w) for w in widgets]
        other = self.mode.findData(cc.OTHER)
        if plan.mode == cc.OTHER:
            if other < 0:
                self.mode.addItem("", cc.OTHER)
                other = self.mode.count() - 1
            self.mode.setItemText(other, f"CoolerControl: {plan.other}")
        elif other >= 0:
            self.mode.removeItem(other)
        self.mode.setCurrentIndex(self.mode.findData(plan.mode))
        self.speed.setValue(plan.speed)
        for temp, spin in self.points.items():
            spin.setValue(plan.curve[temp])
        if plan.source is not None:
            self.source.setCurrentIndex(self._find_source(plan.source))
        del blockers

    def _show_mode(self) -> None:
        mode = self.mode.currentData()
        self.mode.setVisible(self.fan.controllable)
        self.speed.setVisible(self.fan.controllable and mode == cc.FIXED)
        self.source.setVisible(self.fan.controllable and mode == cc.CURVE)
        self.points_host.setVisible(self.fan.controllable and mode == cc.CURVE)
        self.mode.setToolTip(self.mode.currentData(Qt.ItemDataRole.ToolTipRole) or "")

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

    def drop_changes(self) -> None:
        self.edited = False
        self.show_fan(self.fan)


class FansTab(ServicePage):
    def __init__(self, client: cc.CoolerControl | None = None, parent=None):
        super().__init__("fans", parent)
        self._client = client or cc.CoolerControl()
        self._reading = False
        self._applying = False
        self._state = ""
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
        self.command_row = QWidget()
        row = QHBoxLayout(self.command_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.command = QLineEdit()
        self.command.setReadOnly(True)
        self.command.setAccessibleName("Command to run in a terminal")
        self.copy_btn = QPushButton("Copy command")
        self.copy_btn.setToolTip("Then paste it into a terminal and press Enter")
        self.copy_btn.setStyleSheet(button_qss(theme.BTN_GREEN))
        self.copy_btn.clicked.connect(self._copy_command)
        row.addWidget(self.command, 1)
        row.addWidget(self.copy_btn)
        page.addWidget(self.command_row)

        self.connect_box = QGroupBox("Connect")
        connect = QGridLayout(self.connect_box)
        steps = QLabel(CONNECT_STEPS)
        steps.setWordWrap(True)
        connect.addWidget(steps, 0, 0, 1, 3)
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
        connect.addWidget(self.token, 1, 0)
        connect.addWidget(self.connect_btn, 1, 1)
        connect.addWidget(self.connect_open_btn, 1, 2)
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
        self.open_btn = QPushButton("Open CoolerControl")
        self.open_btn.setToolTip("Every other fan setting, in CoolerControl's own window")
        self.open_btn.clicked.connect(self._open)
        for button in (self.apply_btn, self.undo_btn, self.auto_btn):
            foot.addWidget(button)
        foot.addStretch(1)
        foot.addWidget(self.open_btn)
        box.addLayout(foot)
        self._fans = QVBoxLayout()
        self._fans.setSpacing(12)
        box.addLayout(self._fans)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        page.insertWidget(1, self.status)
        page.addStretch(1)
        for part in (self.command_row, self.connect_box, self.content, self.status):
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
                self._show_problem(error)
            else:
                self.token.clear()
                self._say("Connected.")
                self._show(*result)
        elif what == "apply":
            self._applying = False
            done, failed = result
            for key in done:
                self._boxes[key].edited = False
            self._say("Not applied: " + " ".join(failed) if failed else "Applied.", bad=bool(failed))
            self.refresh()
        elif what == "rename":
            self._applying = False
            if error is not None:
                self._say(f"Not renamed: {error}", bad=True)
            self.refresh()
        self._sync_buttons()

    def refresh(self) -> None:
        if not self._reading and not self._applying:
            self._reading = True
            self._run("read", self._client.read)

    # -- showing --------------------------------------------------------
    def _show_problem(self, error) -> None:
        self._state = getattr(error, "state", cc.FAILED)
        self.message.setText(str(error))
        self.message.show()
        self.content.hide()
        command = {cc.NOT_INSTALLED: cc.install_command(), cc.NOT_RUNNING: cc.START_COMMAND}.get(self._state, "")
        self.command.setText(command)
        self.command_row.setVisible(bool(command))
        self.connect_box.setVisible(self._state == cc.NO_TOKEN)
        self.connect_open_btn.setVisible(shutil.which("coolercontrol") is not None)
        self._poll_every(RETRY_MS)

    def _show(self, fans: list[cc.Fan], temps: list[cc.Temp]) -> None:
        if not fans:
            self._show_problem("CoolerControl found no case or CPU fans. The board's fan driver may be missing.")
            return
        self._state = ""
        self._poll_every(POLL_MS)
        for part in (self.message, self.command_row, self.connect_box):
            part.hide()
        self.content.show()
        self.open_btn.setVisible(shutil.which("coolercontrol") is not None)
        if set(self._boxes) != {f.key for f in fans}:
            for old in self._boxes.values():
                self._fans.removeWidget(old)
                old.deleteLater()
            self._boxes = {}
            for fan in fans:
                box = FanBox(fan)
                box.changed.connect(self._on_edit)
                box.rename.connect(self._rename)
                self._fans.addWidget(box)
                self._boxes[fan.key] = box
        for fan in fans:
            self._boxes[fan.key].show_fan(fan, temps)
        self._sync_buttons()

    # -- changing -------------------------------------------------------
    def _on_edit(self) -> None:
        self._say("")
        self._sync_buttons()

    def _changed(self) -> list[FanBox]:
        return [b for b in self._boxes.values() if b.edited]

    def _drop_changes(self) -> None:
        for box in self._changed():
            box.drop_changes()
        self._on_edit()

    def apply(self) -> None:
        self._apply([(b.fan, b.plan()) for b in self._changed()])

    def _all_auto(self) -> None:
        boxes = [b for b in self._boxes.values() if b.fan.controllable]
        for box in boxes:
            box.drop_changes()
        self._apply([(b.fan, cc.Plan()) for b in boxes if b.fan.plan.mode != cc.AUTO])

    def _apply(self, work: list[tuple[cc.Fan, cc.Plan]]) -> None:
        if not work or self._applying:
            return
        if wrong := [text for fan, plan in work if (text := cc.problem(plan, fan))]:
            self._say("Not applied: " + " ".join(wrong), bad=True)
            return

        def job():
            done, failed = [], []
            for fan, plan in work:
                try:
                    self._client.apply(fan, plan)
                    done.append(fan.key)
                except cc.FansError as e:
                    failed.append(f"{fan.name}: {e}.".replace("..", "."))
            return done, failed

        self._applying = True
        self._say("Applying...")
        self._sync_buttons()
        self._run("apply", job)

    def _rename(self, fan: cc.Fan) -> None:
        name, ok = QInputDialog.getText(self, "Rename fan", "Name (empty brings back the original):", text=fan.name)
        if ok and name.strip() != fan.name:
            self._applying = True
            self._run("rename", lambda: self._client.rename(fan, name))

    def _connect(self) -> None:
        token = self.token.text().strip()
        if not token or self._applying:
            return

        def job():
            self._client.set_token(token)
            result = self._client.read()
            cc.save_token(token)  # only one that works
            return result

        self._applying = True
        self._sync_buttons()
        self._run("connect", job)

    def _say(self, text: str, bad: bool = False) -> None:
        self.status.setStyleSheet(f"color: {theme.COLOR_FAIL};" if bad else "")
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def _sync_buttons(self, *_args) -> None:
        changed, free = bool(self._changed()), not self._applying
        self.apply_btn.setEnabled(changed and free)
        self.undo_btn.setEnabled(changed and free)
        self.auto_btn.setEnabled(free and any(b.fan.plan.mode != cc.AUTO for b in self._boxes.values()))
        self.connect_btn.setEnabled(bool(self.token.text().strip()) and free)
        for box in self._boxes.values():
            box.setEnabled(free)

    def _copy_command(self) -> None:
        QGuiApplication.clipboard().setText(self.command.text())
        self._say("Copied. Paste it into a terminal and press Enter.")

    def _open(self) -> None:
        try:
            subprocess.Popen(  # noqa: S603, S607
                ["coolercontrol"], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except OSError as e:
            self._say(f"Could not open CoolerControl: {e}", bad=True)
