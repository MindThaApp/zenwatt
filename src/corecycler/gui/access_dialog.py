"""The one-time hardware access setup, offered only when it is needed.

ZenWatt opens without asking for anything, in read-only mode when it is not
root and the setup is not done. The first privileged action (or the status-bar
button) shows this dialog: what will be granted, to which files and why, then
Set up (pkexec, admin password once), Not now (stay read-only) or Details.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from corecycler import access
from corecycler.access import leftovers
from corecycler.access import setup as access_setup
from corecycler.access import zenwatt_helper as helper
from corecycler.power import cpu_figures
from corecycler.power.igpu_boot import OWN_GRAPHICS_ONLY

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

SECURITY_NOTE = (
    "Security note: any program running as you can then change CPU power/voltage settings, like other tuning tools."
)

INTRO = (
    "ZenWatt is in read-only mode. Monitoring, sensors and live values work; changing power, "
    "voltage and clock settings needs hardware access.\n\n"
    "A one-time setup, confirmed with your administrator password, will:\n"
    "  \u2022 create the group \u201czenwatt\u201d and add you ({user}) to it\n"
    "  \u2022 let that group write the CPU clock limit and core switches (cpufreq) and the AMD GPU "
    "clock files\n"
    "  \u2022 install small helper programs that run as administrator, in /usr/local/lib/zenwatt. The group "
    "may run the one for the hardware without a password: it only takes Curve Optimizer and power-limit "
    "commands from a fixed list, checks their range, and lets ZenSMU change settings within its safe limits\n\n"
    "After that ZenWatt runs as a normal app, with no password at startup. Settings beyond the safe "
    "limits ask for the administrator password every time (once per apply); boot services ask once "
    "and keep it for a few minutes."
)
CARDS_TAKEN_BACK = 8  # the first helper version that leaves separate graphics cards alone
UPDATE_LIMITS = (
    "Most functions keep working. \u201cContinue automatically after a crash\u201d and values per core at boot "
    "can be refused until the versions match."
)
NEWER_INTRO = (
    "The installed hardware access helper is version {installed}, newer than version {own} of this ZenWatt. "
    "{limits}\n\nThe best way is to update ZenWatt. To stay with this older one, choose Remove setup and then set up "
    "hardware access again. That also removes the boot services, so set those again afterwards."
)
RESTART_INTRO = (
    "Hardware access is set up, but this login session started before you joined the group "
    "\u201czenwatt\u201d. Restart ZenWatt to use it now (or log out and back in)."
)
RELOGIN_INTRO = (
    "Hardware access is set up, but this login session started before you joined the group "
    "\u201czenwatt\u201d. Log out and back in (or restart the PC) to use it."
)
DONE_INTRO = "Hardware access is set up. ZenWatt can change hardware settings without a password."
RELOGIN_NOTE = "Group membership takes effect at your next login. ZenWatt can restart itself now to use it right away."


def update_intro(state: access.AccessState) -> str:
    """What is different, what does not work until then, and whom to trust."""
    installed, own = state.installed_version, helper.HELPER_VERSION
    if state.installed_newer:
        limits = UPDATE_LIMITS if state.ready else "ZenWatt is in read-only mode for your account."
        return NEWER_INTRO.format(installed=installed, own=own, limits=limits)
    if installed == own:
        what = f"The installed hardware access helper is a different copy of version {own} than this ZenWatt's."
    else:
        have = f"version {installed}" if installed else "another version"
        what = f"This ZenWatt needs version {own} of the hardware access helper, but {have} is installed."
    if installed is None:
        what += (
            " An older one also lets your programs change the clocks of separate graphics cards, and an iGPU clock "
            "limit used at boot can land on such a card; the update corrects both."
        )
    if installed and installed < CARDS_TAKEN_BACK:
        what += (
            " The installed one also lets your programs change the clocks of separate graphics cards; the update "
            "takes that back."
        )
    if installed and installed < OWN_GRAPHICS_ONLY:
        what += (
            " If an iGPU clock limit is used at boot, it can land on a separate graphics card instead; the update "
            "corrects that too."
        )
    if installed and installed < cpu_figures.HELPER_WITH_READ:
        what += " Read all in Power & Clocks needs the update."
    return (
        f"{what} {UPDATE_LIMITS}\n\nInstall this version only if you trust where this copy of ZenWatt came from "
        "(a packaged install is the trusted source)."
    )


def source_text(sha: str | None = None) -> str:
    path, now = access_setup.source_description()
    text = f"Installs helper version {helper.HELPER_VERSION} from:\n  {path}\nChecksum (SHA-256): {sha or now}"
    return text if access.source_protected() else f"{text}\n{access_setup.UNPROTECTED_NOTE}"


def details_text(state: access.AccessState, sha: str | None = None) -> str:
    """Every file, rule and command the setup installs, and what works now."""
    files = "\n".join(f"  /{p}  group mode {g:o}" for p, g, _ in helper.PERM_FILES)
    gpu = "\n".join(
        f"  /sys/class/drm/card*/device/{n}  group mode {g:o} (processor graphics only)" for n, g, _ in helper.GPU_FILES
    )
    return (
        "Files that group zenwatt gets (owner stays root):\n"
        f"{files}\n{gpu}\n\n"
        "Installed (root-owned copies; the app's own folder is never run as root):\n"
        f"  {helper.HW_PATH}: SMU commands from a fixed list with range checks, the SMU core-fuse\n"
        "    read, zensmu writes within its safe limits, OS power mode, the iGPU re-check target\n"
        "    (a clock in range or automatic). Group zenwatt, no password.\n"
        f"  {helper.EXTREME_PATH}: zensmu writes beyond the safe limits, and one command that reads\n"
        "    all CPU figures. Administrator password every time.\n"
        f"  {helper.ADMIN_PATH}: boot services, the zensmu boot profile, setup and undo.\n"
        "    Administrator password, kept for a few minutes.\n"
        f"  /{helper.UDEV_RULE} and /{helper.PERMS_UNIT} (re-apply the file permissions)\n"
        f"  /{helper.POLKIT_POLICY} and /{helper.POLKIT_RULES}\n\n"
        "Still for the administrator only: direct access to the processor's settings (the group only gets\n"
        "the helper's fixed list), clock stretch and power per core (the kernel asks for CAP_SYS_RAWIO),\n"
        "the CPU's energy counter, and the details of the memory sticks (dmidecode).\n"
        "Hardware errors are read from the kernel journal.\n\n"
        "Undo: open this dialog from the status bar and choose Remove setup.\n\n"
        + source_text(sha)
        + "\n\nWhat works now:\n  "
        + "\n  ".join([state.summary, *state.capability_lines()])
    )


class AccessSetupDialog(QDialog):
    """Set up / Not now / Details. ``run_setup`` etc. are injectable for tests."""

    def __init__(
        self,
        state: access.AccessState,
        reason: str = "",
        parent: QWidget | None = None,
        *,
        run_setup: Callable[[], tuple[bool, str]] | None = None,
        run_uninstall: Callable[[], tuple[bool, str]] = access_setup.run_uninstall,
        restart: Callable[[], None] | None = None,
        background: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Hardware access")
        self.setMinimumWidth(560)
        self._state = state
        sha = access.helper_sha256()  # shown below, and the only copy Set up installs
        self._run_setup = run_setup or (lambda: access_setup.run_setup(expected_sha=sha))
        self._run_uninstall = run_uninstall
        self._restart = restart or restart_app
        self._background = background
        self.result_ok = False
        self.message = ""

        lay = QVBoxLayout(self)
        if reason:
            needs = "a matching hardware access helper" if state.ready and state.update_available else "hardware access"
            r = QLabel(f"To {reason}, ZenWatt needs {needs}.")
            r.setWordWrap(True)
            r.setStyleSheet("font-weight: bold;")
            lay.addWidget(r)
        self._intro = QLabel(self._intro_text())
        self._intro.setWordWrap(True)
        lay.addWidget(self._intro)
        self._note = QLabel(SECURITY_NOTE)
        self._note.setWordWrap(True)
        self._note.setVisible(not state.ready and not state.needs_restart)
        lay.addWidget(self._note)
        offer = self._offers_install(state)
        self._source = QLabel(source_text(sha))
        self._source.setWordWrap(True)
        self._source.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._source.setStyleSheet("font: 10px monospace;")
        self._source.setVisible(offer)
        lay.addWidget(self._source)
        self._status = QLabel("")
        self._status.setWordWrap(True)
        lay.addWidget(self._status)
        self._details = QPlainTextEdit(details_text(state, sha))
        self._details.setReadOnly(True)
        self._details.setVisible(False)
        self._details.setMinimumHeight(260)
        lay.addWidget(self._details)

        row = QHBoxLayout()
        self.details_btn = QPushButton("Details")
        self.details_btn.setToolTip("Show every file and rule the setup touches")
        self.details_btn.clicked.connect(self._toggle_details)
        row.addWidget(self.details_btn)
        self.remove_btn = QPushButton("Remove setup")
        self.remove_btn.setToolTip(
            "Remove the boot services, the rules, the helper and your group membership (admin password)"
        )
        self.remove_btn.clicked.connect(self._remove)
        self.remove_btn.setVisible(state.helper_installed and not state.is_root)
        row.addWidget(self.remove_btn)
        row.addStretch(1)
        self.later_btn = QPushButton("Not now")
        self.later_btn.setToolTip("Stay in read-only mode")
        self.later_btn.clicked.connect(self.reject)
        row.addWidget(self.later_btn)
        self.setup_btn = QPushButton(self._primary_label())
        self.setup_btn.setDefault(True)
        self.setup_btn.clicked.connect(self._primary)
        self.setup_btn.setVisible(offer or state.needs_restart)
        row.addWidget(self.setup_btn)
        lay.addLayout(row)
        if state.ready:
            self.later_btn.setText("Close")
            self.later_btn.setToolTip("")

    @staticmethod
    def _offers_install(s: access.AccessState) -> bool:
        """Set up when nothing is installed; an update only as an offer (never pushed)."""
        if s.needs_restart or s.installed_newer:
            return False
        if s.is_root:
            return not s.setup_done
        return not s.ready or s.update_available

    def _intro_text(self) -> str:
        s = self._state
        if s.is_root:
            if s.setup_done:
                return "ZenWatt is running as root, so it has full hardware access."
            return (
                "ZenWatt is running as root, so it has full hardware access now. The boot and "
                "crash-resume services run as your user in group zenwatt: set up hardware access "
                "to use them."
            )
        if (s.ready and s.update_available) or (s.installed_newer and not s.needs_restart):
            return update_intro(s)
        if s.ready:
            return DONE_INTRO
        if s.needs_restart:
            return RESTART_INTRO if access_setup.can_switch_group() else RELOGIN_INTRO
        return INTRO.format(user=access.current_user() or "you")

    def _primary_label(self) -> str:
        s = self._state
        if s.ready and s.update_available:
            return "Install update"
        if s.needs_restart:
            return "Restart ZenWatt" if access_setup.can_switch_group() else "OK"
        return "Set up"

    def _toggle_details(self) -> None:
        self._details.setVisible(not self._details.isVisible())
        self.details_btn.setText("Hide details" if self._details.isVisible() else "Details")
        self.adjustSize()

    def _primary(self) -> None:
        if self._state.needs_restart:
            if access_setup.can_switch_group():
                self._restart()
            else:
                self.accept()
            return
        self._status.setText("Waiting for the administrator password…")
        self._run(self._run_setup, self._setup_done)

    def _remove(self) -> None:
        self._status.setText("Waiting for the administrator password…")
        self._run(self._run_uninstall, self._remove_done)

    def _run(self, work: Callable[[], tuple[bool, str]], done: Callable[[bool, str], None]) -> None:
        """pkexec blocks until the password prompt closes: keep the window alive meanwhile."""
        for b in (self.setup_btn, self.remove_btn, self.later_btn):
            b.setEnabled(False)
        if not self._background:
            done(*work())
            return
        box: list[tuple[bool, str]] = []
        threading.Thread(target=lambda: box.append(work()), daemon=True).start()
        timer = QTimer(self)

        def poll() -> None:
            if box:
                timer.stop()
                done(*box[0])

        timer.timeout.connect(poll)
        timer.start(200)

    def _enable_buttons(self) -> None:
        for b in (self.setup_btn, self.remove_btn, self.later_btn):
            b.setEnabled(True)

    def _setup_done(self, ok: bool, msg: str) -> None:
        self._enable_buttons()
        self.result_ok, self.message = ok, msg
        if not ok:
            self._status.setText(f"Setup did not finish: {msg}")
            return
        self._state = access.detect()
        self._intro.setText(DONE_INTRO if self._state.ready else RELOGIN_NOTE)
        self._note.setVisible(False)
        self._source.setVisible(False)
        self._status.setText(f"Helper version {helper.HELPER_VERSION} installed.")
        self.remove_btn.setVisible(True)
        if self._state.ready:
            self.setup_btn.setVisible(False)
            self.later_btn.setText("Close")
        else:
            self.setup_btn.setText("Restart ZenWatt")
            self.later_btn.setText("Later")

    def _remove_done(self, ok: bool, msg: str) -> None:
        self._enable_buttons()
        self.message = msg
        if not ok:
            self._status.setText(f"Could not remove the setup: {msg}")
            return
        self._status.setText(
            "Hardware access removed. ZenWatt stays in read-only mode until it is set up again "
            "(your group membership ends at the next login).\n\nWhat stays:\n- " + "\n- ".join(leftovers.lines())
        )
        self.remove_btn.setVisible(False)
        self.setup_btn.setVisible(False)
        self.later_btn.setText("Close")
        self._state = access.detect()


def restart_app() -> None:
    """Relaunch with group zenwatt active (sg), then quit this instance."""
    argv = access_setup.restart_argv()
    try:
        subprocess.Popen(argv, start_new_session=True, close_fds=True)
    except OSError as e:
        log.warning("restart via sg failed: %s", e)
        return
    app = QApplication.instance()
    if app is not None:
        app.quit()


def ensure_access(parent: QWidget | None, reason: str) -> bool:
    """True when a privileged action may go ahead now; otherwise offer the setup.

    Root, or setup done and in effect: True at once (re-applying file
    permissions first when the hardware files lost them, e.g. after a driver
    reload). Otherwise the dialog explains and offers Set up / Not now; the
    action goes ahead only if access works when it closes.
    """
    state = access.detect()
    if state.ready:
        if not state.is_root and not state.cpufreq_writable:
            access_setup.repair_perms()
        return True
    open_dialog(parent, reason, state)
    return access.detect().ready


def open_dialog(parent: QWidget | None, reason: str = "", state: access.AccessState | None = None) -> None:
    """Show the dialog; afterwards the main window's own note about it is brought up to date."""
    AccessSetupDialog(state or access.detect(), reason, parent).exec()
    refresh = getattr(parent.window(), "refresh_access_status", None) if parent is not None else None
    if refresh is not None:
        refresh()


def offer_update(parent: QWidget, title: str, text: str, reason: str) -> None:
    """Say what the other helper version prevents, and offer the dialog that can solve it."""
    try:
        new_login = access.detect().needs_restart
    except Exception as e:  # unknown: the question still helps
        log.info("hardware access state unreadable: %s", e)
        new_login = False
    if new_login:
        first = "Restart ZenWatt or log in again" if access_setup.can_switch_group() else "Log out and in again"
        text += f"\n\n{first} first: until then that window cannot solve this."
    ask = QMessageBox.question(parent, title, f"{text}\n\nOpen Hardware access now?")
    if ask == QMessageBox.StandardButton.Yes:
        open_dialog(parent, reason)


def read_only() -> bool:
    """Neither root nor a working setup: privileged controls are offered via the setup."""
    return os.geteuid() != 0 and not access.detect().ready
