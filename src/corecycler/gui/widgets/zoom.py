"""Zoom the whole app: Ctrl + scroll, Ctrl + plus / minus, Ctrl + 0.

Zoom is Qt's own display scale, so text, icons, charts and spacing grow
together. At start the saved level goes in through ``QT_SCALE_FACTOR``. Qt has
no public call to change it while windows are open, so ``_LiveScale`` uses two
functions that Qt exports for its own plugins; when they are missing the new
level is saved and used at the next start instead.
"""

from __future__ import annotations

import ctypes
import logging
import math
from typing import TYPE_CHECKING

import shiboken6
from PySide6.QtCore import QEvent, QObject, QRect, QSize, Qt, QTimer, Signal, qInstallMessageHandler
from PySide6.QtWidgets import QApplication

from corecycler.config.settings import load_settings, save_settings

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    from PySide6.QtWidgets import QWidget

log = logging.getLogger(__name__)

MIN_PERCENT, MAX_PERCENT, STEP = 70, 200, 10
NOTCH = 120  # angleDelta of one wheel notch
SCALE_ENV = "QT_SCALE_FACTOR"


def clamp(percent: object, highest: int = MAX_PERCENT) -> int:
    """A usable zoom level; anything that is not a number counts as 100."""
    if isinstance(percent, bool) or not isinstance(percent, (int, float)) or not math.isfinite(percent):
        percent = 100
    return max(MIN_PERCENT, min(max(highest, MIN_PERCENT), round(percent / STEP) * STEP))


def _env_factor(env: MutableMapping[str, str]) -> float:
    try:
        value = float(env.get(SCALE_ENV, ""))
    except ValueError:
        return 1.0
    return value if math.isfinite(value) and value > 0 else 1.0


def scale_start(env: MutableMapping[str, str], percent: object) -> tuple[float, str | None]:
    """Put the saved zoom into ``env`` before the QApplication exists.

    Returns (the user's own scale factor, the variable's old value); hand the
    old value to ``restore_env`` afterwards so programs started from ZenWatt
    are not zoomed as well.
    """
    old, base = env.get(SCALE_ENV), _env_factor(env)
    if clamp(percent) != 100:
        env[SCALE_ENV] = f"{base * clamp(percent) / 100:g}"
    return base, old


def restore_env(env: MutableMapping[str, str], old: str | None) -> None:
    if old is None:
        env.pop(SCALE_ENV, None)
    else:
        env[SCALE_ENV] = old


class _LiveScale:
    """Changes Qt's scale while windows are open."""

    def __init__(self, library: str = "libQt6Gui.so.6") -> None:
        self.available = False
        try:
            gui = ctypes.CDLL(library)
            self._set_factor = gui._ZN15QHighDpiScaling15setGlobalFactorEd
            self._update_window = gui._ZN14QWindowPrivate22updateDevicePixelRatioEv
        except (OSError, AttributeError):
            log.info("This Qt cannot change its scale while running; zoom applies at the next start")
            return
        self._set_factor.argtypes, self._set_factor.restype = [ctypes.c_double], None
        self._update_window.argtypes, self._update_window.restype = [ctypes.c_void_p], ctypes.c_bool
        self.available = True

    def apply(self, factor: float) -> None:
        # Qt warns on every call that windows are open; that is the point here.
        previous = qInstallMessageHandler(lambda *_a: None)
        try:
            self._set_factor(factor)
        finally:
            qInstallMessageHandler(previous)
        for window in QApplication.topLevelWindows():
            address = shiboken6.getCppPointer(window)[0]
            # A QObject is its vtable pointer followed by its private data pointer.
            private = ctypes.c_void_p.from_address(address + ctypes.sizeof(ctypes.c_void_p)).value
            self._update_window(private)


class Zoom(QObject):
    changed = Signal(int, bool)  # percent, whether it is on screen already

    def __init__(self, app: QApplication, base: float = 1.0, percent: object = 100, live: _LiveScale | None = None):
        super().__init__(app)
        self._base = base
        self._live = live or _LiveScale()
        self.percent = clamp(percent)
        self._wanted = self.percent
        self._turned = 0
        self._grown: dict[QWidget, tuple[QSize, QSize]] = {}  # window: size on screen before and after it grew
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._apply)

    def step(self, steps: int) -> None:
        self.set_percent(self._wanted + steps * STEP)

    def reset(self) -> None:
        self.set_percent(100)

    def set_percent(self, percent: int) -> None:
        self._wanted = clamp(percent, self.highest())
        self._timer.start()  # after the current event; quick notches join into one change

    def highest(self) -> int:
        """The largest level at which every open window's minimum size still fits its screen."""
        top = MAX_PERCENT
        for w in QApplication.topLevelWidgets():
            least = w.minimumSize()
            if not w.isVisible() or least.isEmpty():
                continue
            room = w.screen().availableGeometry().size()
            shown = self.percent if self._live.available else 100
            fits = min(room.width() / least.width(), room.height() / least.height()) * shown
            top = min(top, int(fits // STEP) * STEP)
        return max(top, 100)

    def _apply(self) -> None:
        if self._wanted == self.percent:
            self.changed.emit(self.percent, True)
            return
        old, self.percent = self.percent, self._wanted
        if self._live.available:
            windows = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
            places = [(w, w.geometry(), w.windowState()) for w in windows]
            self._live.apply(self._base * self.percent / 100)
            grown, self._grown = self._grown, {}
            for w, box, state in places:
                shown = box.size() * (old / 100)
                before, after = grown.get(w, (shown, shown))
                want = before if after == shown else shown  # a size the user chose since then wins
                self._keep_place(w, QRect(box.topLeft() * (old / self.percent), want * (100 / self.percent)), state)
                now = w.size() * (self.percent / 100)
                if now.width() > want.width() + 2 or now.height() > want.height() + 2:
                    self._grown[w] = (want, now)  # its minimum size made it larger; undo that on the way back
        try:
            settings = load_settings()
            settings.zoom_percent = self.percent
            save_settings(settings)
        except OSError:
            log.warning("Could not save the zoom level", exc_info=True)
        self.changed.emit(self.percent, self._live.available)

    @staticmethod
    def _keep_place(w: QWidget, box: QRect, state: Qt.WindowState) -> None:
        """The same spot and size on the screen, now counted in the new scale."""
        window = w.windowHandle()
        least = window.minimumSize()
        window.setMinimumSize(QSize(0, 0))  # sent again below: the window manager holds the old scale's minimum
        window.setMinimumSize(least)
        w.setGeometry(box)
        if w.windowState() != state:
            w.setWindowState(state)  # setGeometry ends maximised and full screen
        if hasattr(w, "moved"):  # the desktop widget remembers where it was put
            w.moved.emit(w.x(), w.y())

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt override)
        if event.type() != QEvent.Type.Wheel or not event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            return False
        delta = event.angleDelta().y()
        if self._turned * delta < 0:
            self._turned = 0  # turning back starts afresh
        self._turned += delta
        steps = int(self._turned / NOTCH)
        if steps:
            self._turned -= steps * NOTCH
            self.step(steps)
        event.accept()
        return True


def install(app: QApplication, base: float = 1.0, percent: object = 100) -> Zoom:
    """Install app-wide, after the other filters so that it sees the wheel first."""
    zoom = Zoom(app, base, percent)
    app.installEventFilter(zoom)
    return zoom
