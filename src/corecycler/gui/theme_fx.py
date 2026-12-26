"""Decorative theme backgrounds: faint patterns painted behind the main window.

A theme can name a ``pattern`` (see ``themes.py``). The Settings > Background menu picks
how it is shown: ``plain`` (nothing is drawn), ``pattern`` (one still frame) or
``animated`` (slow motion). Everything is painted in memory; the animation is one
low-rate timer that only runs while the window is on screen and no test is running, so
it never competes with a stability or power measurement.
"""

from __future__ import annotations

import math
import random
import time
import weakref
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWidgets import QWidget

from corecycler.gui import themes

if TYPE_CHECKING:
    from collections.abc import Callable

PLAIN, PATTERN, ANIMATED = "plain", "pattern", "animated"
MODES = (PLAIN, PATTERN, ANIMATED)
MODE_LABELS = {PLAIN: "Plain", PATTERN: "Pattern", ANIMATED: "Animated"}
MODE_TIPS = {
    PLAIN: "Flat theme colours, no background pattern",
    PATTERN: "A faint still pattern behind the panels (themes that have one)",
    ANIMATED: "The pattern moves slowly; pauses while a test runs or the window is in the background",
}

# The hard ceiling for how strongly any pattern is painted over the window colour.
INTENSITY_CAP = 0.5
INTENSITY = {
    "stars": 0.4,
    "synthgrid": 0.42,
    "code_rain": 0.4,
    "circuit": 0.3,
    "waves": 0.38,
    "aurora": 0.34,
}
PANEL_ALPHA = 0.9  # panels and charts let this much of their own colour through
FPS = 25
GUARD_MS = 1000

_state: dict = {"mode": PLAIN}
_instances: weakref.WeakSet = weakref.WeakSet()


def intensity(pattern: str | None) -> float:
    """How strongly a pattern is painted (0 for none), never above the cap."""
    return min(INTENSITY.get(pattern or "", 0.0), INTENSITY_CAP)


def mode() -> str:
    return _state["mode"]


def pattern_for(theme_name: str) -> str | None:
    t = themes.THEMES.get(theme_name)
    return t.get("pattern") if t else None


def active() -> bool:
    """True when a pattern is being shown for the current theme."""
    from corecycler.gui import style

    return _state["mode"] != PLAIN and pattern_for(style.active_theme()) is not None


def panel_alpha() -> float:
    """1.0 for the plain look; slightly below 1 when a pattern shows behind panels."""
    return PANEL_ALPHA if active() else 1.0


def set_mode(new: str) -> None:
    """Switch the shared background mode and bring every window and the stylesheet along."""
    from PySide6.QtWidgets import QApplication

    from corecycler.gui import style

    new = new if new in MODES else PLAIN
    if new == _state["mode"]:
        return
    _state["mode"] = new
    app = QApplication.instance()
    if app is not None:
        style.apply_theme(app, style.active_theme())  # also notifies the windows
    else:
        theme_changed()


def theme_changed() -> None:
    for fx in list(_instances):
        fx.reload()


def _col(hex_or_color, alpha: float = 1.0) -> QColor:
    c = QColor(hex_or_color)
    c.setAlphaF(max(0.0, min(1.0, alpha)))
    return c


class _Pattern:
    """One pattern: caches its still parts on build, then paints a frame for time ``t``."""

    def __init__(self, w: int, h: int, colors: dict, dpr: float) -> None:
        self.w, self.h, self.dpr = max(w, 1), max(h, 1), dpr
        self.c = colors
        self.rng = random.Random(7)
        self.build()

    def layer(self) -> QPixmap:
        pm = QPixmap(int(self.w * self.dpr), int(self.h * self.dpr))
        pm.setDevicePixelRatio(self.dpr)
        pm.fill(Qt.GlobalColor.transparent)
        return pm

    def build(self) -> None:  # pragma: no cover - overridden
        pass

    def paint(self, p: QPainter, t: float) -> None:  # pragma: no cover - overridden
        pass


class _Stars(_Pattern):
    def build(self) -> None:
        w, h, rng = self.w, self.h, self.rng
        accent = QColor(self.c["accent"])
        self.layers = []
        for count_div, size, speed in ((7000, 0.9, 3.0), (16000, 1.6, 8.0)):
            pm = self.layer()
            qp = QPainter(pm)
            qp.setRenderHint(QPainter.RenderHint.Antialiasing)
            for _ in range(max(40, w * h // count_div)):
                x, y = rng.uniform(0, w), rng.uniform(0, h)
                r = size * rng.uniform(0.5, 1.2)
                tint = QColor(Qt.GlobalColor.white) if rng.random() < 0.65 else accent
                tint.setAlphaF(rng.uniform(0.35, 0.95))
                qp.setPen(Qt.PenStyle.NoPen)
                qp.setBrush(tint)
                qp.drawEllipse(QPointF(x, y), r, r)
                if r > 1.2 and rng.random() < 0.5:  # a few get a soft cross flare
                    flare = _col(tint, 0.35)
                    qp.setPen(QPen(flare, 0.8))
                    qp.drawLine(QPointF(x - 4, y), QPointF(x + 4, y))
                    qp.drawLine(QPointF(x, y - 4), QPointF(x, y + 4))
            qp.end()
            self.layers.append((pm, speed))
        glow = self.layer()
        qp = QPainter(glow)
        for cx, cy, rad, col in ((0.8, 0.25, 0.5, self.c["chart"][1]), (0.15, 0.8, 0.45, self.c["chart"][0])):
            g = QRadialGradient(QPointF(cx * w, cy * h), rad * max(w, h))
            g.setColorAt(0, _col(col, 0.16))
            g.setColorAt(1, _col(col, 0.0))
            qp.fillRect(0, 0, w, h, g)
        qp.end()
        self.glow = glow

    def paint(self, p: QPainter, t: float) -> None:
        p.drawPixmap(0, 0, self.glow)
        for pm, speed in self.layers:
            off = (t * speed) % self.w
            p.drawPixmap(int(-off), 0, pm)
            p.drawPixmap(int(self.w - off), 0, pm)


class _SynthGrid(_Pattern):
    N = 16

    def build(self) -> None:
        w, h = self.w, self.h
        self.horizon = h * 0.6
        hz = self.horizon
        cyan, pink, gold = self.c["accent"], self.c["chart"][1], self.c["chart"][2]
        pm = self.layer()
        qp = QPainter(pm)
        qp.setRenderHint(QPainter.RenderHint.Antialiasing)
        # horizon glow
        glow = QLinearGradient(0, hz - h * 0.3, 0, hz + h * 0.08)
        glow.setColorAt(0, _col(pink, 0.0))
        glow.setColorAt(0.85, _col(pink, 0.28))
        glow.setColorAt(1, _col(cyan, 0.0))
        qp.fillRect(0, int(hz - h * 0.3), w, int(h * 0.38), glow)
        # sun: a disc with stripes cut out toward the bottom
        r = h * 0.17
        cx, cy = w * 0.5, hz - r * 0.55
        sun = QLinearGradient(0, cy - r, 0, cy + r)
        sun.setColorAt(0, _col(gold, 0.9))
        sun.setColorAt(1, _col(pink, 0.9))
        sun_px = self.layer()
        sp = QPainter(sun_px)
        sp.setRenderHint(QPainter.RenderHint.Antialiasing)
        sp.setPen(Qt.PenStyle.NoPen)
        sp.setBrush(sun)
        sp.drawEllipse(QPointF(cx, cy), r, r)
        sp.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        for i in range(6):
            band_h = 1.5 + i * 1.6
            y = cy + r * (0.05 + i * 0.16)
            sp.fillRect(int(cx - r), int(y), int(2 * r), max(1, int(band_h)), Qt.GlobalColor.black)
        sp.end()
        qp.drawPixmap(0, 0, sun_px)
        # neon strokes in the sky
        for i, (y, col, span) in enumerate(((0.16, cyan, 0.5), (0.24, pink, 0.38), (0.31, cyan, 0.28))):
            x0 = w * (0.08 if i % 2 == 0 else 0.55)
            stroke = QLinearGradient(x0, 0, x0 + w * span, 0)
            stroke.setColorAt(0, _col(col, 0.0))
            stroke.setColorAt(0.5, _col(col, 0.7))
            stroke.setColorAt(1, _col(col, 0.0))
            qp.setPen(QPen(stroke, 1.6))
            qp.drawLine(QPointF(x0, h * y), QPointF(x0 + w * span, h * y))
        # horizon line and vertical rays converging to the vanishing point
        qp.setPen(QPen(_col(cyan, 0.9), 1.6))
        qp.drawLine(QPointF(0, hz), QPointF(w, hz))
        for i in range(-14, 15):
            x_bottom = w * 0.5 + i * w * 0.075
            fade = QLinearGradient(0, hz, 0, h)
            fade.setColorAt(0, _col(cyan, 0.15))
            fade.setColorAt(1, _col(cyan, 0.8))
            qp.setPen(QPen(fade, 1.1))
            qp.drawLine(QPointF(w * 0.5 + (x_bottom - w * 0.5) * 0.04, hz), QPointF(x_bottom, h))
        qp.end()
        self.cache = pm

    def paint(self, p: QPainter, t: float) -> None:
        p.drawPixmap(0, 0, self.cache)
        hz, h, w = self.horizon, self.h, self.w
        depth = h - hz
        phase = (t * 0.22) % 1.0
        cyan = self.c["accent"]
        for k in range(self.N + 1):
            u = (k + phase) / (self.N + 1)
            y = hz + depth * (u**2.2)
            p.setPen(QPen(_col(cyan, 0.15 + 0.7 * u), 1.0 + u))
            p.drawLine(QPointF(0, y), QPointF(w, y))


class _CodeRain(_Pattern):
    CELL = 18
    GLYPHS = "ｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾅﾆﾇﾈﾉﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜ0123456789ABCDEF$>_/|:;#"

    def build(self) -> None:
        w, h, rng, cell = self.w, self.h, self.rng, self.CELL
        accent = QColor(self.c["accent"])
        head = QColor(accent).lighter(170)
        font = QFont("monospace")
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setPixelSize(cell - 4)
        self.columns = []
        for i in range(w // cell + 1):
            if rng.random() < 0.45:
                continue
            n = rng.randint(7, 22)
            strip_h = n * cell
            pm = QPixmap(cell, strip_h)
            pm.fill(Qt.GlobalColor.transparent)
            qp = QPainter(pm)
            qp.setFont(font)
            for j in range(n):  # j = n-1 is the head, at the bottom
                fade = (j / (n - 1)) ** 1.6
                col = head if j == n - 1 else accent
                qp.setPen(_col(col, 0.1 + 0.9 * fade if j < n - 1 else 1.0))
                ch = self.GLYPHS[rng.randrange(len(self.GLYPHS))]
                qp.drawText(0, j * cell, cell, cell, Qt.AlignmentFlag.AlignCenter, ch)
            qp.end()
            self.columns.append((i * cell, pm, rng.uniform(35, 110), rng.uniform(0, h + strip_h)))

    def paint(self, p: QPainter, t: float) -> None:
        h = self.h
        for x, pm, speed, start in self.columns:
            span = h + pm.height()
            y = (start + speed * t) % span - pm.height()
            p.drawPixmap(x, int(y), pm)


class _Circuit(_Pattern):
    def build(self) -> None:
        w, h, rng = self.w, self.h, self.rng
        step = 36
        cols, rows = w // step + 1, h // step + 1
        dirs = [(1, 0), (0, 1), (-1, 0), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]
        self.paths: list[list[QPointF]] = []
        for _ in range(max(14, w * h // 26000)):
            x, y = rng.randrange(cols), rng.randrange(rows)
            d = rng.choice(dirs[:4])
            pts = [QPointF(x * step, y * step)]
            for _ in range(rng.randint(3, 8)):
                if rng.random() < 0.5:
                    d = rng.choice(dirs)
                run = rng.randint(1, 4)
                x, y = x + d[0] * run, y + d[1] * run
                pts.append(QPointF(x * step, y * step))
            self.paths.append(pts)
        self.lengths = []
        for pts in self.paths:
            segs = [math.dist((a.x(), a.y()), (b.x(), b.y())) for a, b in zip(pts, pts[1:], strict=False)]
            self.lengths.append(segs)
        pm = self.layer()
        qp = QPainter(pm)
        qp.setRenderHint(QPainter.RenderHint.Antialiasing)
        trace, pad = _col(self.c["accent"], 0.55), _col(self.c["accent"], 0.85)
        for pts in self.paths:
            qp.setPen(QPen(trace, 1.2))
            qp.drawPolyline(QPolygonF(pts))
            qp.setPen(QPen(pad, 1.4))
            qp.setBrush(Qt.BrushStyle.NoBrush)
            for end in (pts[0], pts[-1]):
                qp.drawEllipse(end, 3.2, 3.2)
        qp.end()
        self.cache = pm

    def paint(self, p: QPainter, t: float) -> None:
        p.drawPixmap(0, 0, self.cache)
        spark = self.c["chart"][0]
        p.setPen(Qt.PenStyle.NoPen)
        for i, (pts, segs) in enumerate(zip(self.paths, self.lengths, strict=True)):
            if i % 3:
                continue
            total = sum(segs) or 1.0
            pos = (t * (28 + (i % 5) * 6) + i * 53) % (total + 60)
            if pos > total:
                continue
            for a, b, seg in zip(pts, pts[1:], segs, strict=False):
                if pos <= seg:
                    f = pos / seg if seg else 0
                    c = QPointF(a.x() + (b.x() - a.x()) * f, a.y() + (b.y() - a.y()) * f)
                    g = QRadialGradient(c, 9)
                    g.setColorAt(0, _col(spark, 0.95))
                    g.setColorAt(1, _col(spark, 0.0))
                    p.setBrush(g)
                    p.drawEllipse(c, 9, 9)
                    break
                pos -= seg


class _Waves(_Pattern):
    def build(self) -> None:
        rng = self.rng
        chart = self.c["chart"]
        self.curves = []
        for i in range(7):
            self.curves.append(
                (
                    self.h * (0.2 + 0.1 * i) + rng.uniform(-10, 10),  # centre line
                    self.h * rng.uniform(0.03, 0.07),  # amplitude
                    rng.uniform(0.6, 1.6) * 2 * math.pi / max(self.w, 1),  # wavelength
                    rng.uniform(0, 6.28),  # phase
                    rng.uniform(0.15, 0.5) * rng.choice((-1, 1)),  # speed (rad/s)
                    QColor(chart[i % 2]),
                    1.0 + (i % 3) * 0.7,
                )
            )

    def paint(self, p: QPainter, t: float) -> None:
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for y0, amp, freq, ph, speed, col, width in self.curves:
            pts = [
                QPointF(
                    x, y0 + amp * math.sin(freq * x + ph + speed * t) + 0.4 * amp * math.sin(2.3 * freq * x - speed * t)
                )
                for x in range(0, self.w + 12, 12)
            ]
            poly = QPolygonF(pts)
            p.setPen(QPen(_col(col, 0.14), width * 5))
            p.drawPolyline(poly)
            p.setPen(QPen(_col(col, 0.8), width))
            p.drawPolyline(poly)


class _Aurora(_Pattern):
    def build(self) -> None:
        chart = self.c["chart"]
        self.ribbons = [
            (0.12, 0.10, 3.1, 0.00, 0.10, QColor(self.c["accent"])),
            (0.24, 0.12, 2.3, 1.90, -0.07, QColor(chart[3])),
            (0.38, 0.09, 4.0, 4.10, 0.05, QColor(chart[0])),
        ]

    def paint(self, p: QPainter, t: float) -> None:
        w, h = self.w, self.h
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        for base, amp, waves, ph, speed, col in self.ribbons:
            top = []
            for x in range(0, w + 24, 24):
                u = x / w
                top.append(QPointF(x, h * (base + amp * math.sin(waves * u * math.pi + ph + speed * t))))
            ymax = max(pt.y() for pt in top)
            ymin = min(pt.y() for pt in top)
            poly = QPolygonF([*top, QPointF(w + 24, ymax + h * 0.3), QPointF(0, ymax + h * 0.3)])
            g = QLinearGradient(0, ymin, 0, ymax + h * 0.3)
            g.setColorAt(0, _col(col, 0.55))
            g.setColorAt(0.35, _col(col, 0.22))
            g.setColorAt(1, _col(col, 0.0))
            p.setBrush(g)
            p.drawPolygon(poly)


BUILDERS: dict[str, type[_Pattern]] = {
    "stars": _Stars,
    "synthgrid": _SynthGrid,
    "code_rain": _CodeRain,
    "circuit": _Circuit,
    "waves": _Waves,
    "aurora": _Aurora,
}


def colors_for(theme_name: str) -> dict:
    t = themes.THEMES[theme_name]
    chart = t.get("chart") or (t["accent"],) * 4
    return {"accent": t["accent"], "window": t["window"], "chart": tuple(chart)}


def render_pattern(name: str, theme_name: str, w: int, h: int, t: float = 0.0, dpr: float = 1.0):
    """One frame of a pattern on transparent, as a QImage (for tests and previews)."""
    from PySide6.QtGui import QImage

    img = QImage(int(w * dpr), int(h * dpr), QImage.Format.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(dpr)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setOpacity(intensity(name))
    BUILDERS[name](w, h, colors_for(theme_name), dpr).paint(p, t)
    p.end()
    return img


class BackgroundFx(QWidget):
    """Sits behind the window's content, paints the theme's pattern, and animates it politely."""

    def __init__(self, parent: QWidget, busy: Callable[[], bool] | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._busy = busy or (lambda: False)
        self._pattern: _Pattern | None = None
        self._name: str | None = None
        self._t = 0.0
        self._last = 0.0
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._timer.setInterval(round(1000 / FPS))
        self._timer.timeout.connect(self._tick)
        # a slow guard that notices a test ending (or the window coming forward) while animated
        self._guard = QTimer(self)
        self._guard.setInterval(GUARD_MS)
        self._guard.timeout.connect(self.refresh)
        _instances.add(self)
        self.reload()

    # state
    def reload(self) -> None:
        """Theme or mode changed: pick the pattern, drop the cache, re-decide animation."""
        from corecycler.gui import style

        self._name = pattern_for(style.active_theme()) if mode() != PLAIN else None
        self._pattern = None
        self.setVisible(self._name is not None)
        self.refresh()
        self.update()

    def _window_on_screen(self) -> bool:
        """Shown somewhere, also beside another app the user is working in; not minimised or closed to the tray."""
        win = self.window()
        if not win.isVisible() or win.isMinimized():
            return False
        handle = win.windowHandle()
        return handle is None or handle.isExposed()

    def should_animate(self) -> bool:
        return mode() == ANIMATED and self._name is not None and self._window_on_screen() and not self._busy()

    def refresh(self) -> None:
        """Start or stop the frame timer: moving only when it is both visible and safe to."""
        if mode() == ANIMATED and self._name is not None:
            if not self._guard.isActive():
                self._guard.start()
        else:
            self._guard.stop()
        if self.should_animate():
            if not self._timer.isActive():
                self._last = time.monotonic()
                self._timer.start()
        else:
            self._timer.stop()

    @property
    def animating(self) -> bool:
        return self._timer.isActive()

    def _tick(self) -> None:
        now = time.monotonic()
        self._t += min(now - self._last, 0.2)
        self._last = now
        self.update()

    # painting
    def resizeEvent(self, event) -> None:
        self._pattern = None
        super().resizeEvent(event)

    def paintEvent(self, event) -> None:
        if self._name is None or mode() == PLAIN:
            return
        if self._pattern is None:
            from corecycler.gui import style

            name = style.active_theme()
            if self._name not in BUILDERS or name not in themes.THEMES:
                return
            self._pattern = BUILDERS[self._name](
                self.width(), self.height(), colors_for(name), self.devicePixelRatioF()
            )
        p = QPainter(self)
        p.setOpacity(intensity(self._name))
        self._pattern.paint(p, self._t if mode() == ANIMATED else 0.0)
        p.end()
