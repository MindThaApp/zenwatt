"""The program behind a service page: open it, install its own window, and list it in the app menu or not."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QStyle, QWidget

from corecycler.gui.style import theme
from corecycler.power import companion


class AppRow(QWidget):
    """Shows what companion.offer() says works now; hidden when that is nothing."""

    open_clicked = Signal()
    install_clicked = Signal()

    def __init__(self, app: companion.App, parent=None):
        super().__init__(parent)
        self.app = app
        self.setAccessibleName(f"{app.name} itself")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(self.note, 1)
        icons = QStyle.StandardPixmap
        self.install_btn = self._button("Install desktop app", icons.SP_ArrowDown)
        self.install_btn.clicked.connect(self.install_clicked)
        self.menu_btn = self._button("", icons.SP_FileDialogListView)
        self.menu_btn.clicked.connect(self._switch_menu)
        self.open_btn = self._button(f"Open {app.name}", icons.SP_DialogOpenButton)
        self.open_btn.clicked.connect(self.open_clicked)
        for button in (self.install_btn, self.menu_btn, self.open_btn):
            row.addWidget(button)
        self.show_offer(companion.Offer())

    def _button(self, text: str, icon: QStyle.StandardPixmap) -> QPushButton:
        return QPushButton(self.style().standardIcon(icon), text)

    def show_offer(self, offer: companion.Offer, busy: str = "") -> None:
        """*busy*: why nothing can be installed right now, or an empty string."""
        self.install_btn.setVisible(offer.install)
        self.install_btn.setEnabled(not busy)
        self.install_btn.setToolTip(
            busy
            or f"Install {self.app.name}'s own window, with an icon in your app menu. "
            "ZenWatt works without it. Asks for your password"
        )
        menu_changed = (offer.menu, offer.menu_works) != (self.menu_btn.text(), self.menu_btn.isEnabled())
        open_gone = not offer.open_tip and self.note.text().startswith("Could not open")
        if menu_changed or open_gone:  # changed outside this page: what was said is over
            self.say("")
        self.menu_btn.setVisible(bool(offer.menu))
        self.menu_btn.setText(offer.menu)
        self.menu_btn.setToolTip(offer.menu_tip)
        self.menu_btn.setEnabled(offer.menu_works)
        self.open_btn.setVisible(bool(offer.open_tip))
        self.open_btn.setToolTip(offer.open_tip)
        self.setVisible(bool(offer.install or offer.menu or offer.open_tip or self.note.text()))

    def say(self, text: str, bad: bool = False) -> None:
        self.note.setStyleSheet(f"color: {theme.COLOR_FAIL};" if bad else "")
        self.note.setText(text)

    def _switch_menu(self) -> None:
        app = self.app
        try:
            if companion.entry_state(app) == companion.HIDDEN:
                companion.show(app)
            else:
                companion.hide(app)
        except OSError as e:
            self.say(f"The app menu was not changed: {e}", bad=True)
            return
        now = companion.entry_state(app)
        offer = companion.offer(app, installed=False, opens=False, entry=now)
        self.menu_btn.setText(offer.menu)
        self.menu_btn.setToolTip(offer.menu_tip)
        self.menu_btn.setEnabled(offer.menu_works)
        self.menu_btn.setVisible(bool(offer.menu))
        said = {
            companion.HIDDEN: f"{app.name} is no longer in your app menu.",
            companion.SHOWN: f"{app.name} is in your app menu.",
            companion.OWN: f"Not changed: {companion.user_entry(app)} is your own menu entry.",
            companion.ABSENT: f"{app.name} has no app menu entry any more.",
        }
        self.say(said[now], bad=now in (companion.OWN, companion.ABSENT))
