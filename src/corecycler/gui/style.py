"""Display standards -- the one source for colors, labels, fonts and value formats.

Colors resolve against the desktop's current color scheme: the semantic hues come
from the scheme table, the neutrals from the live QPalette, so the app renders in
the desktop's own colors. Read them through ``theme`` -- importing a color name by
value freezes it at import time and a scheme change is then never seen.
"""

from __future__ import annotations

import contextlib
import gc
import os
import re
import stat
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPalette

from corecycler.config.paths import user_home
from corecycler.gui import theme_fx, themes
from corecycler.tuner.state import TunerPhase

DARK = "dark"
LIGHT = "light"

_SEMANTIC: dict[str, dict[str, str]] = {
    DARK: {
        "COLOR_PASS": "#4caf50",
        "COLOR_FAIL": "#ef5350",
        "COLOR_WARN": "#ffa726",
        "COLOR_WARN_SOFT": "#ffb74d",
        "COLOR_ORANGE": "#ff9800",
        "COLOR_ACTIVE": "#4fc3f7",
        "COLOR_PASS_DARK": "#2e7d32",
        "COLOR_FAIL_DARK": "#c62828",
        "COLOR_BLUE_DEEP": "#2196f3",
        "COLOR_MEM_STRESS": "#ce93d8",
        "BTN_GREEN": "#1b5e20",
        "BTN_RED": "#b71c1c",
        "CHART_TEMP": "#ff7043",
        "CHART_POWER": "#66bb6a",
        "CHART_VOLT": "#ab47bc",
        "BG_TESTING": "#1a3a5c",
        "BG_PASS": "#1b3a1b",
        "BG_FAIL": "#2f1717",
        "BG_WARN": "#3a3a1b",
        "BG_BACKOFF": "#3a2a1a",
        "BG_MEM_STRESS": "#2a1a2e",
        "BG_ACTIVE_TINT": "#1a2a1a",
        "PHASE_COARSE": "#b4b432",
        "PHASE_FINE": "#c8c832",
        "PHASE_SETTLED": "#c89632",
        "PHASE_CONFIRMING": "#3296c8",
        "PHASE_CONFIRMED": "#32b432",
        "PHASE_FAILED_CONFIRM": "#dc8050",
        "PHASE_HARDENING_T1": "#b39ddb",
        "PHASE_HARDENING_T2": "#a084d6",
        "PHASE_HARDENED": "#66bb6a",
    },
    LIGHT: {
        "COLOR_PASS": "#266b2a",
        "COLOR_FAIL": "#c62828",
        "COLOR_WARN": "#8f5000",
        "COLOR_WARN_SOFT": "#9c5800",
        "COLOR_ORANGE": "#8f5000",
        "COLOR_ACTIVE": "#01579b",
        "COLOR_PASS_DARK": "#1b5e20",
        "COLOR_FAIL_DARK": "#8e0000",
        "COLOR_BLUE_DEEP": "#1565c0",
        "COLOR_MEM_STRESS": "#6a1b9a",
        "BTN_GREEN": "#2e7d32",
        "BTN_RED": "#c62828",
        "CHART_TEMP": "#c53d13",
        "CHART_POWER": "#266b2a",
        "CHART_VOLT": "#6a1b9a",
        "BG_TESTING": "#e3eef8",
        "BG_PASS": "#e4f0e5",
        "BG_FAIL": "#fbe7e7",
        "BG_WARN": "#f4f1dc",
        "BG_BACKOFF": "#f9eedd",
        "BG_MEM_STRESS": "#f1e6f6",
        "BG_ACTIVE_TINT": "#e9f3ea",
        "PHASE_COARSE": "#6b6b1e",
        "PHASE_FINE": "#5f5f1a",
        "PHASE_SETTLED": "#7a5216",
        "PHASE_CONFIRMING": "#1f5f80",
        "PHASE_CONFIRMED": "#1f7a1f",
        "PHASE_FAILED_CONFIRM": "#8f3a10",
        "PHASE_HARDENING_T1": "#5e35b1",
        "PHASE_HARDENING_T2": "#4527a0",
        "PHASE_HARDENED": "#266b2a",
    },
}

ABSENT = "-"
PENDING_VALUE = "--"
NOT_AVAILABLE = "N/A"

PHASE_LABELS: dict[TunerPhase, str] = {
    TunerPhase.NOT_STARTED: "Not started",
    TunerPhase.COARSE_SEARCH: "Coarse search",
    TunerPhase.FINE_SEARCH: "Fine search",
    TunerPhase.SETTLED: "Settled",
    TunerPhase.CONFIRMING: "Confirming",
    TunerPhase.CONFIRMED: "Confirmed",
    TunerPhase.FAILED_CONFIRM: "Failed confirm",
    TunerPhase.BACKOFF_PRECONFIRM: "Backing off",
    TunerPhase.BACKOFF_CONFIRMING: "Backoff confirm",
    TunerPhase.HARDENING_T1: "Hardening 1",
    TunerPhase.HARDENING_T2: "Hardening 2",
    TunerPhase.HARDENED: "Hardened",
}

PHASE_TO_GRID: dict[TunerPhase, str] = {
    TunerPhase.NOT_STARTED: "pending",
    TunerPhase.COARSE_SEARCH: "queued",
    TunerPhase.FINE_SEARCH: "queued",
    TunerPhase.SETTLED: "queued",
    TunerPhase.CONFIRMING: "queued",
    TunerPhase.CONFIRMED: "passed",
    TunerPhase.FAILED_CONFIRM: "backoff",
    TunerPhase.BACKOFF_PRECONFIRM: "backoff",
    TunerPhase.BACKOFF_CONFIRMING: "backoff",
    TunerPhase.HARDENING_T1: "queued",
    TunerPhase.HARDENING_T2: "queued",
    TunerPhase.HARDENED: "passed",
}

GRID_STATE_LABELS: dict[str, str] = {
    "pending": "Pending",
    "queued": "Queued",
    "testing": "Testing",
    "passed": "Passed",
    "failed": "Failed",
    "skipped": "Skipped",
    "warned": "Warned",
    "backoff": "Backoff",
    "mem_stress": "Mem stress",
}

SESSION_STATUS_LABELS: dict[str, str] = {
    "completed": "Completed",
    "running": "Running",
    "validating": "Validating",
    "paused": "Paused",
    "quarantined": "Quarantined",
    "aborted": "Aborted",
    "crashed": "Crashed",
    "stopped": "Stopped",
    "idle": "Idle",
}


def _mix(a: QColor, b: QColor, t: float) -> str:
    return QColor(
        round(a.red() * (1 - t) + b.red() * t),
        round(a.green() * (1 - t) + b.green() * t),
        round(a.blue() * (1 - t) + b.blue() * t),
    ).name()


_DIM_STEPS: dict[str, tuple[float, float, float, float]] = {
    DARK: (0.28, 0.40, 0.46, 0.52),
    LIGHT: (0.20, 0.30, 0.38, 0.45),
}


def _neutrals(scheme: str, palette: QPalette) -> dict[str, str]:
    """The colors taken from the desktop rather than chosen by CoreCycler."""
    role = QPalette.ColorRole
    text = palette.color(role.WindowText)
    window = palette.color(role.Window)
    dim, muted, muted_dark, muted_darker = _DIM_STEPS[scheme]
    return {
        "COLOR_TEXT_BRIGHT": text.name(),
        "COLOR_TEXT_DIM": _mix(text, window, dim),
        "COLOR_MUTED": _mix(text, window, muted),
        "COLOR_MUTED_DARK": _mix(text, window, muted_dark),
        "COLOR_MUTED_DARKER": _mix(text, window, muted_darker),
        "BG_WINDOW": window.name(),
        "BG_PANEL_DARK": palette.color(role.Base).name(),
        "BG_PANEL": palette.color(role.AlternateBase).name(),
        "BG_DEFAULT": palette.color(role.AlternateBase).name(),
        "BG_SELECTED": palette.color(role.Highlight).name(),
        "COLOR_ON_SELECTED": palette.color(role.HighlightedText).name(),
        "BORDER_DIM": palette.color(role.Mid).name(),
        "BORDER_DARKER": _mix(palette.color(role.Mid), window, 0.45),
    }


def _state_colors(c: dict[str, str]) -> dict[str, tuple[str, str, str]]:
    return {
        "pending": (c["BG_DEFAULT"], c["COLOR_MUTED"], c["BORDER_DIM"]),
        "testing": (c["BG_TESTING"], c["COLOR_ACTIVE"], c["COLOR_ACTIVE"]),
        "passed": (c["BG_PASS"], c["COLOR_PASS"], c["COLOR_PASS"]),
        "failed": (c["BG_FAIL"], c["COLOR_FAIL"], c["COLOR_FAIL"]),
        "skipped": (c["BG_DEFAULT"], c["COLOR_MUTED_DARKER"], c["BORDER_DIM"]),
        "warned": (c["BG_WARN"], c["COLOR_WARN_SOFT"], c["COLOR_WARN_SOFT"]),
        "queued": (c["BG_DEFAULT"], c["COLOR_TEXT_DIM"], c["COLOR_MUTED_DARKER"]),
        "backoff": (c["BG_BACKOFF"], c["COLOR_WARN_SOFT"], c["COLOR_ORANGE"]),
        "mem_stress": (c["BG_MEM_STRESS"], c["COLOR_MEM_STRESS"], c["CHART_VOLT"]),
    }


def _phase_colors(c: dict[str, str]) -> dict[TunerPhase, str]:
    return {
        TunerPhase.NOT_STARTED: c["COLOR_MUTED_DARK"],
        TunerPhase.COARSE_SEARCH: c["PHASE_COARSE"],
        TunerPhase.FINE_SEARCH: c["PHASE_FINE"],
        TunerPhase.SETTLED: c["PHASE_SETTLED"],
        TunerPhase.CONFIRMING: c["PHASE_CONFIRMING"],
        TunerPhase.CONFIRMED: c["PHASE_CONFIRMED"],
        TunerPhase.FAILED_CONFIRM: c["PHASE_FAILED_CONFIRM"],
        TunerPhase.BACKOFF_PRECONFIRM: c["COLOR_ORANGE"],
        TunerPhase.BACKOFF_CONFIRMING: c["COLOR_WARN_SOFT"],
        TunerPhase.HARDENING_T1: c["PHASE_HARDENING_T1"],
        TunerPhase.HARDENING_T2: c["PHASE_HARDENING_T2"],
        TunerPhase.HARDENED: c["PHASE_HARDENED"],
    }


def _status_colors(c: dict[str, str]) -> dict[str, str]:
    return {
        "completed": c["COLOR_PASS"],
        "crashed": c["COLOR_FAIL"],
        "quarantined": c["COLOR_FAIL"],
        "stopped": c["COLOR_WARN"],
        "aborted": c["COLOR_WARN"],
        "running": c["COLOR_ACTIVE"],
        "validating": c["COLOR_ACTIVE"],
        "paused": c["COLOR_MUTED"],
        "idle": c["COLOR_MUTED"],
    }


def resolve(
    scheme: str,
    palette: QPalette,
    accent: str | None = None,
    chart: tuple[str, str, str, str] | None = None,
    chart_bg: str | None = None,
) -> dict[str, object]:
    """Every display color for one scheme against one palette (the desktop's or a theme's)."""
    if scheme not in _SEMANTIC:
        raise ValueError(f"unknown color scheme {scheme!r}")
    colors: dict[str, str] = dict(_SEMANTIC[scheme])
    colors.update(_neutrals(scheme, palette))
    colors["CHART_FREQ"] = colors["COLOR_ACTIVE"]
    if chart:
        colors["CHART_FREQ"], colors["CHART_TEMP"], colors["CHART_POWER"], colors["CHART_VOLT"] = chart
    colors["CHART_BG"] = chart_bg or colors["BG_PANEL_DARK"]
    colors["ACCENT"] = accent or colors["BG_SELECTED"]
    values: dict[str, object] = dict(colors)
    values["STATE_COLORS"] = _state_colors(colors)
    values["PHASE_COLORS"] = _phase_colors(colors)
    values["STATUS_COLORS"] = _status_colors(colors)
    values["scheme"] = scheme
    return values


class _Theme:
    """The resolved display colors; every attribute comes from :func:`resolve`."""

    scheme: str


theme = _Theme()


def scheme_for(color_scheme: Qt.ColorScheme, palette: QPalette) -> str:
    """The scheme to render in: what the desktop reports, else what its palette shows."""
    if color_scheme == Qt.ColorScheme.Dark:
        return DARK
    if color_scheme == Qt.ColorScheme.Light:
        return LIGHT
    return DARK if palette.color(QPalette.ColorRole.Window).lightness() < 128 else LIGHT


def use_scheme(scheme: str, palette: QPalette) -> None:
    resolved = resolve(scheme, palette)
    vars(theme).clear()
    vars(theme).update(resolved)


_THEME_GROUPS = (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled)


def theme_palette(name: str) -> QPalette:
    """The Qt palette for a named theme (so native widgets and the neutrals follow it)."""
    t = themes.THEMES[name]
    role = QPalette.ColorRole
    p = QPalette()
    text, window = QColor(t["text"]), QColor(t["window"])
    dim = QColor(_mix(text, window, 0.5))
    pairs = {
        role.Window: t["window"],
        role.Base: t["base_bg"],
        role.AlternateBase: t["alt"],
        role.WindowText: t["text"],
        role.Text: t["text"],
        role.ButtonText: t["text"],
        role.Button: t["alt"],
        role.Mid: t["mid"],
        role.Highlight: t["highlight"],
        role.HighlightedText: t["on_highlight"],
        role.Link: t["accent"],
        role.ToolTipBase: t["alt"],
        role.ToolTipText: t["text"],
        role.PlaceholderText: _mix(text, window, 0.5),
    }
    pairs.update(
        {
            # bevel/frame roles: Fusion draws the tab-bar base and frames with these
            role.Light: t["window"],
            role.Midlight: _mix(window, text, 0.12),
            role.Dark: _mix(window, QColor("#000000"), 0.4),
            role.Shadow: _mix(window, QColor("#000000"), 0.7),
        }
    )
    for group in _THEME_GROUPS:
        for r, color in pairs.items():
            p.setColor(group, r, QColor(color))
    for r in (role.WindowText, role.Text, role.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, r, dim)
    return p


def resolve_theme(name: str) -> dict[str, object]:
    """Every display color for a named theme."""
    t = themes.THEMES[name]
    return _resolve_entry(t, theme_palette(name))


def _resolve_entry(t: dict, palette: QPalette) -> dict[str, object]:
    return resolve(t["base"], palette, t["accent"], t.get("chart"), t.get("chart_bg"))


def _icon_folder() -> str | None:
    """A private per-user folder for the SVG icons, or None when it can't be trusted."""
    uid = os.getuid()
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = None
    if runtime and os.path.isdir(runtime) and os.stat(runtime).st_uid == uid:
        base = os.path.join(runtime, "corecycler-style")
    if base is None:
        base = str(user_home() / ".cache" / "corecycler" / "style")
    try:
        os.makedirs(base, mode=0o700, exist_ok=True)
        st = os.lstat(base)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or st.st_mode & 0o022:
        return None
    return base


def _write_icon(folder: str | None, name: str, svg: str) -> str:
    """Write one icon atomically without following symlinks; returns its path either way."""
    path = os.path.join(folder or str(user_home() / ".cache" / "corecycler" / "style"), name)
    if folder is None:
        return path.replace(os.sep, "/")
    with contextlib.suppress(OSError), open(path, encoding="utf-8") as f:
        if f.read() == svg:
            return path.replace(os.sep, "/")
    tmp = os.path.join(folder, f".{name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(svg)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    return path.replace(os.sep, "/")


def _arrow_files(color: str) -> tuple[str, str]:
    """Up / down chevrons as SVG files: stylesheets can only take images from files."""
    folder = _icon_folder()
    out = []
    for which, d in (("up", "M3 8l4-4 4 4"), ("down", "M3 5l4 4 4-4")):
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 14 14"><path d="{d}" fill="none" '
            f'stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>'
        )
        out.append(_write_icon(folder, f"{which}-{color.lstrip('#')}.svg", svg))
    return out[0], out[1]


def _tick_file(color: str) -> str:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 14 14"><path d="M3 7.5l3 3 5-6.5" fill="none" '
        f'stroke="{color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    return _write_icon(_icon_folder(), f"tick-{color.lstrip('#')}.svg", svg)


def scrollbar_qss(colors) -> str:
    """Thick, rounded, arrow-less scrollbars in the scheme's neutrals."""
    c = colors if isinstance(colors, dict) else vars(colors)
    out = []
    for orient, thick, length, edge in (
        ("vertical", "width", "min-height", "height"),
        ("horizontal", "height", "min-width", "width"),
    ):
        out.append(
            f"QScrollBar:{orient} {{ background: {c['BG_PANEL']}; {thick}: 12px; margin: 0; border: none; }}"
            f"QScrollBar::handle:{orient} {{ background: {c['COLOR_MUTED_DARK']}; {length}: 32px; "
            f"border-radius: 5px; margin: 1px; }}"
            f"QScrollBar::handle:{orient}:hover {{ background: {c['COLOR_MUTED']}; }}"
            f"QScrollBar::handle:{orient}:pressed {{ background: {c['COLOR_TEXT_DIM']}; }}"
            f"QScrollBar::add-line:{orient}, QScrollBar::sub-line:{orient} {{ {edge}: 0; {thick}: 0; }}"
            f"QScrollBar::add-page:{orient}, QScrollBar::sub-page:{orient} {{ background: none; }}"
        )
    return "".join(out)


def app_qss(colors, gradient: tuple[str, str] | None = None) -> str:
    """The shared look: 8px rhythm, 6-8px corners, one accent, calm borders, soft hover states."""
    c = colors if isinstance(colors, dict) else vars(colors)
    text, window = QColor(c["COLOR_TEXT_BRIGHT"]), QColor(c["BG_WINDOW"])
    raised = c["BG_PANEL"]
    hover = _mix(QColor(raised), text, 0.08)
    pressed = _mix(QColor(raised), text, 0.16)
    border = _mix(window, text, 0.18)
    accent = c["ACCENT"]
    tint = _mix(window, QColor(accent), 0.05)
    if (alpha := theme_fx.panel_alpha()) < 1.0:  # let a background pattern show faintly through
        t = QColor(tint)
        tint = f"rgba({t.red()}, {t.green()}, {t.blue()}, {round(alpha * 255)})"
    tab_on = _mix(window, QColor(accent), 0.16)
    up, down = _arrow_files(c["COLOR_MUTED"])
    bg = ""
    if gradient:
        bg = (
            "QMainWindow, QDialog { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, "
            f"stop:0 {gradient[0]}, stop:1 {gradient[1]}); }}"
        )
    return (
        bg + f"QToolTip {{ background: {raised}; color: {c['COLOR_TEXT_BRIGHT']}; border: 1px solid {border}; "
        f"border-radius: 6px; padding: 4px 8px; }}"
        f"QGroupBox {{ border: 1px solid {border}; border-radius: 8px; margin-top: 16px; padding: 8px; "
        f"background: {tint}; }}"
        f"QGroupBox::title {{ subcontrol-origin: margin; subcontrol-position: top left; left: 12px; "
        f"padding: 0 6px; color: {accent}; font-weight: bold; }}"
        f"QPushButton, QToolButton {{ background: {raised}; border: 1px solid {border}; border-radius: 6px; "
        f"padding: 5px 12px; }}"
        f"QPushButton:hover, QToolButton:hover {{ background: {hover}; border-color: {accent}; }}"
        f"QPushButton:pressed, QToolButton:pressed {{ background: {pressed}; }}"
        f"QPushButton:checked, QToolButton:checked {{ border-color: {accent}; }}"
        f"QPushButton:focus {{ border-color: {accent}; }}"
        f"QPushButton:disabled, QToolButton:disabled {{ color: {c['COLOR_MUTED']}; border-color: {border}; }}"
        f"QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{ "
        f"background: {c['BG_PANEL_DARK']}; border: 1px solid {border}; border-radius: 6px; padding: 4px 8px; "
        f"selection-background-color: {c['BG_SELECTED']}; selection-color: {c['COLOR_ON_SELECTED']}; }}"
        f"QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, "
        f"QComboBox:focus, QComboBox:on {{ border-color: {accent}; }}"
        f"QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {{ border-color: {accent}; }}"
        f"QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{ "
        f"color: {c['COLOR_MUTED']}; }}"
        f"QComboBox::drop-down {{ border: none; width: 22px; }}"
        f"QComboBox::down-arrow {{ image: url({down}); width: 12px; height: 12px; }}"
        f"QComboBox QAbstractItemView {{ background: {c['BG_PANEL_DARK']}; border: 1px solid {border}; "
        f"selection-background-color: {c['BG_SELECTED']}; selection-color: {c['COLOR_ON_SELECTED']}; outline: 0; }}"
        f"QSpinBox, QDoubleSpinBox {{ padding-right: 22px; }}"
        f"QSpinBox::up-button, QDoubleSpinBox::up-button {{ subcontrol-origin: border; "
        f"subcontrol-position: top right; width: 20px; border: none; background: transparent; }}"
        f"QSpinBox::down-button, QDoubleSpinBox::down-button {{ subcontrol-origin: border; "
        f"subcontrol-position: bottom right; width: 20px; border: none; background: transparent; }}"
        f"QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url({up}); width: 10px; height: 10px; }}"
        f"QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url({down}); width: 10px; height: 10px; }}"
        f"QCheckBox::indicator, QRadioButton::indicator {{ width: 16px; height: 16px; "
        f"border: 1px solid {_mix(window, text, 0.4)}; background: {c['BG_PANEL_DARK']}; }}"
        f"QCheckBox::indicator {{ border-radius: 4px; }}"
        f"QRadioButton::indicator {{ border-radius: 9px; }}"
        f"QCheckBox::indicator:hover, QRadioButton::indicator:hover {{ border-color: {accent}; }}"
        f"QCheckBox::indicator:checked {{ background: {accent}; border-color: {accent}; "
        f"image: url({_tick_file(c['BG_WINDOW'])}); }}"
        f"QRadioButton::indicator:checked {{ border: 5px solid {accent}; background: {c['BG_PANEL_DARK']}; }}"
        f"QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {{ border-color: {border}; }}"
        f"QTabWidget::pane {{ border: none; border-top: 1px solid {border}; }}"
        f"QTabBar::tab {{ background: transparent; color: {c['COLOR_TEXT_DIM']}; padding: 8px 16px; "
        f"border: none; border-bottom: 2px solid transparent; margin-right: 2px; "
        f"border-top-left-radius: 6px; border-top-right-radius: 6px; }}"
        f"QTabBar::tab:hover:!selected {{ background: {raised}; color: {c['COLOR_TEXT_BRIGHT']}; }}"
        f"QTabBar::tab:selected {{ color: {c['COLOR_TEXT_BRIGHT']}; background: {tab_on}; "
        f"border-bottom: 2px solid {accent}; font-weight: bold; }}"
        f"QHeaderView::section {{ background: {raised}; color: {c['COLOR_TEXT_DIM']}; border: none; "
        f"border-bottom: 1px solid {border}; border-right: 1px solid {border}; padding: 6px 8px; "
        f"font-weight: bold; }}"
        f"QTableView, QTreeView, QListView, QTableWidget, QTreeWidget, QListWidget {{ "
        f"background: {c['BG_PANEL_DARK']}; alternate-background-color: {raised}; border: 1px solid {border}; "
        f"border-radius: 6px; gridline-color: {border}; outline: 0; "
        f"selection-background-color: {c['BG_SELECTED']}; selection-color: {c['COLOR_ON_SELECTED']}; }}"
        f"QTableView::item, QTreeView::item, QListView::item {{ padding: 3px 4px; }}"
        f"QMenu {{ background: {raised}; border: 1px solid {border}; border-radius: 8px; padding: 4px; }}"
        f"QMenu::item {{ padding: 6px 18px; border-radius: 5px; }}"
        f"QMenu::item:selected {{ background: {c['BG_SELECTED']}; color: {c['COLOR_ON_SELECTED']}; }}"
        f"QMenu::separator {{ height: 1px; background: {border}; margin: 4px 6px; }}"
        f"QProgressBar {{ background: {c['BG_PANEL_DARK']}; border: 1px solid {border}; border-radius: 6px; "
        f"text-align: center; }}"
        f"QProgressBar::chunk {{ background: {accent}; border-radius: 5px; }}"
        f"QStatusBar {{ border-top: 1px solid {border}; }}"
        f"QSplitter::handle {{ background: {border}; }}" + scrollbar_qss(c)
    )


_state: dict = {"name": themes.SYSTEM, "system_palette": None}


def active_theme() -> str:
    return _state["name"]


def theme_choices() -> list[tuple[str, str, str]]:
    """(id, label, tooltip) for the picker, System first."""
    out = [(themes.SYSTEM, "System", "Follow the desktop's light or dark setting")]
    out += [(k, t["label"], t["tooltip"]) for k, t in themes.THEMES.items()]
    return out


@contextlib.contextmanager
def _no_collection():
    """Qt restyles from a list of all widgets, and crashes when Python's garbage
    collector deletes a closed window on that list meanwhile. So collect first."""
    was_on = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        if was_on:
            gc.enable()


def apply_theme(app, name: str) -> None:
    """Switch the whole app to a named theme (or back to System) right now."""
    with _no_collection():
        _apply_theme(app, name)


def _apply_theme(app, name: str) -> None:
    if name != themes.SYSTEM and name not in themes.THEMES:
        name = themes.SYSTEM
    _state["name"] = name
    old = {k: v for k, v in vars(theme).items() if isinstance(v, str) and v.startswith("#")}
    gradient = None
    if name == themes.SYSTEM:
        palette = _state["system_palette"] or QPalette(app.palette())
        if app.palette() != palette:
            app.setPalette(palette)
        use_scheme(scheme_for(app.styleHints().colorScheme(), palette), palette)
    else:
        t = themes.THEMES[name]
        palette = theme_palette(name)
        app.setPalette(palette)
        resolved = _resolve_entry(t, palette)
        vars(theme).clear()
        vars(theme).update(resolved)
        gradient = t["gradient"]
    qss = app_qss(theme, gradient)
    if qss != app.styleSheet():  # a global restyle repolishes every widget: skip when nothing changed
        app.setStyleSheet(qss)
    # several keys can share one hex (e.g. BTN_RED and COLOR_FAIL): the COLOR_* meaning wins
    order = sorted(old, key=lambda k: k.startswith("COLOR_"))
    swap = {old[k].lower(): vars(theme)[k] for k in order if k in vars(theme) and vars(theme)[k] != old[k]}
    if swap:
        for widget in _widgets(app):
            _recolor(widget, swap)
    theme_fx.theme_changed()


def _widgets(app) -> list:
    return app.allWidgets()


def _recolor(widget, swap: dict[str, str]) -> None:
    """Widgets bake theme colors into their own stylesheets when built; carry those over."""
    sheet = widget.styleSheet()
    if "#" not in sheet:
        return
    fresh = _HEX.sub(lambda m: swap.get(m.group(0).lower(), m.group(0)), sheet)
    if fresh != sheet:
        widget.setStyleSheet(fresh)


_HEX = re.compile(r"#[0-9a-fA-F]{6}\b")


def follow(app, name: str = themes.SYSTEM) -> None:
    """Render in the chosen theme; under System, follow the desktop's scheme as it changes."""
    hints = app.styleHints()
    if _state["system_palette"] is None:
        _state["system_palette"] = QPalette(app.palette())

    def _on_desktop_change() -> None:
        if _state["name"] != themes.SYSTEM:
            return
        # the desktop repainted app.palette() itself: take it as the new system palette
        _state["system_palette"] = QPalette(app.palette())
        apply_theme(app, themes.SYSTEM)

    # one handler per app: repeated follow() calls only re-apply
    old = _state.get("slot")
    if old is not None:
        with contextlib.suppress(RuntimeError, TypeError):
            hints.colorSchemeChanged.disconnect(old)
    slot = lambda _scheme: _on_desktop_change()  # noqa: E731
    _state["slot"] = slot
    hints.colorSchemeChanged.connect(slot)
    apply_theme(app, name)


use_scheme(LIGHT, QPalette())


def font_mono(size: int = 9, bold: bool = False) -> QFont:
    return QFont("monospace", size, QFont.Weight.Bold if bold else QFont.Weight.Normal)


def button_qss(bg: str) -> str:
    lift = QColor(bg).lighter(115).name()
    sink = QColor(bg).darker(115).name()
    return (
        f"QPushButton {{ background: {bg}; color: white; padding: 6px 14px; border: 1px solid {bg}; "
        f"border-radius: 6px; font-weight: bold; }}"
        f"QPushButton:hover {{ background: {lift}; border-color: {lift}; }}"
        f"QPushButton:pressed {{ background: {sink}; border-color: {sink}; }}"
        f"QPushButton:disabled {{ background: {theme.COLOR_MUTED_DARKER}; "
        f"color: {theme.COLOR_MUTED}; }}"
    )


def scheduler_phase_label(phase: str) -> str:
    return phase.capitalize() if phase else ""


def phase_label(phase: TunerPhase | str) -> str:
    try:
        return PHASE_LABELS[TunerPhase(phase)]
    except ValueError:
        return str(phase)


def state_label(state: str) -> str:
    return GRID_STATE_LABELS.get(state, state)


def status_label(status: str) -> str:
    return SESSION_STATUS_LABELS.get(status, status)


def duration_str(seconds: float | None) -> str:
    if seconds is None or seconds <= 0:
        return ABSENT
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h {(s % 3600) // 60:02d}m"
    return f"{s // 86400}d {(s % 86400) // 3600:02d}h"


def span_str(start_iso: str | None, end_iso: str | None) -> str:
    if not start_iso or not end_iso:
        return ABSENT
    try:
        start = datetime.fromisoformat(start_iso)
        end = datetime.fromisoformat(end_iso)
    except (ValueError, TypeError):
        return ABSENT
    return duration_str((end - start).total_seconds())


def _assert_complete() -> None:
    for scheme in _SEMANTIC:
        resolved = resolve(scheme, QPalette())
        for name, mapping in (
            ("PHASE_LABELS", PHASE_LABELS),
            ("PHASE_TO_GRID", PHASE_TO_GRID),
            ("PHASE_COLORS", resolved["PHASE_COLORS"]),
        ):
            missing = set(TunerPhase) - set(mapping)
            if missing:
                raise AssertionError(f"{name} is missing phases: {sorted(missing)}")
        if set(resolved["STATE_COLORS"]) != set(GRID_STATE_LABELS):
            raise AssertionError("STATE_COLORS and GRID_STATE_LABELS disagree on states")
        unmapped = {s for s in PHASE_TO_GRID.values() if s not in resolved["STATE_COLORS"]}
        if unmapped:
            raise AssertionError(f"PHASE_TO_GRID targets unknown grid states: {unmapped}")
        unstyled = set(SESSION_STATUS_LABELS) - set(resolved["STATUS_COLORS"])
        if unstyled:
            raise AssertionError(f"STATUS_COLORS is missing statuses: {sorted(unstyled)}")


_assert_complete()
