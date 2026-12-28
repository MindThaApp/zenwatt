"""Monitor settings in ~/.config/corecycler/monitor/settings.json (next to CoreCycler's own settings)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from corecycler.config.paths import atomic_write, mkdir_for_user, monitor_config_dir

INTERVALS_S = (0.5, 1.0, 2.0, 5.0)
KEEP_LONGEST = 365           # days of sensor history, the most the History window offers
VIEW_MODES = ("list", "hybrid", "dashboard")


def config_dir() -> Path:
    return monitor_config_dir()


@dataclass
class Settings:
    interval_s: float = 1.0
    labels: dict[str, str] = field(default_factory=dict)          # reading id -> user label
    widget_readings: list[str] | None = None                      # None = pick on first run
    widget_pos: list[int] | None = None
    widget_visible: bool = False
    widget_opacity: float = 0.92                                  # before 2.2: became widget_style background
    widget_style: dict = field(default_factory=dict)              # look and layout, see ui/overlay.py
    last_page: str = "overview"
    view_mode: str | None = None                                  # one of VIEW_MODES; None = ask on first run
    overview: list[list[str]] | None = None                       # charts on the Overview; None = automatic
    hidden: list[str] = field(default_factory=list)               # reading ids hidden from the tables
    show_hidden: bool = False
    collapsed: list[str] = field(default_factory=list)            # folded device / group rows
    charts: list[str] = field(default_factory=list)               # reading ids charted in the List view
    columns: dict[str, list[int]] = field(default_factory=dict)   # table -> widths of Value, Min, Max
    record: bool = False                                          # keep sampling and recording while the tab is hidden
    history_days: int = 30
    alerts: dict[str, dict] = field(default_factory=dict)         # reading id -> {"above": x, "below": y}

    cards_not_moved: dict | None = None                           # card_ids: these settings when it could not move them

    @classmethod
    def load(cls, path: Path | None = None) -> Settings:
        path = path or config_dir() / "settings.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            return cls(history_days=KEEP_LONGEST)         # the chosen time is unknown: delete nothing over that
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        s = cls(**known)
        if type(s.history_days) is not int or s.history_days < 1:
            s.history_days = KEEP_LONGEST
        if not isinstance(s.cards_not_moved, dict):
            s.cards_not_moved = None
        if s.interval_s not in INTERVALS_S:
            s.interval_s = 1.0
        if s.view_mode not in VIEW_MODES:
            s.view_mode = None
        return s

    def save(self, path: Path | None = None) -> None:
        path = path or config_dir() / "settings.json"
        mkdir_for_user(path.parent)
        atomic_write(path, json.dumps(asdict(self), indent=2, ensure_ascii=False))   # never a half-written file
