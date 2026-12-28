"""Board power ceilings learned from zensmu's clamp reports.

zensmu cannot read the board's VRM/BIOS power ceilings; it only reports one
when a write is clamped ("firmware clamped apu.stapm_w (req 140W cap 132)").
Each such report is kept, so the power boxes can show when a value is above
what this board accepts. The firmware's Fmax floor is learned the same way
from a read-back (see corecycler.power.fmax_floor) and kept here too.
Nothing here writes to the hardware.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger(__name__)

_CLAMP = re.compile(r"clamped\s+apu\.(\w+?)_w\s*\(req\s*\d+\s*W?\s*cap\s*(\d+)", re.IGNORECASE)


def default_path() -> Path:
    from corecycler.config.settings import CONFIG_DIR

    return CONFIG_DIR / "board-limits.json"


def parse(message: str) -> dict[str, int]:
    """{field: ceiling W} for every clamp named in a zensmu message."""
    return {m.group(1).lower(): int(m.group(2)) for m in _CLAMP.finditer(message or "")}


def load(path: Path | None = None) -> dict[str, int]:
    path = path or default_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): int(v) for k, v in data.items() if isinstance(v, int) and not isinstance(v, bool) and v > 0}


def _store(known: dict[str, int], path: Path) -> None:
    from corecycler.config.paths import atomic_write, mkdir_for_user

    try:
        mkdir_for_user(path.parent)
        atomic_write(path, json.dumps(known, indent=2, sort_keys=True))
    except OSError as e:  # the write that reported it already happened
        log.info("Board limits not saved: %s", e)


def record(message: str, path: Path | None = None) -> dict[str, int]:
    """Keep any ceilings a zensmu message reports; returns what it found."""
    found = parse(message)
    if not found:
        return found
    path = path or default_path()
    known = load(path)
    known.update(found)
    _store(known, path)
    return found


def remember(key: str, value: int | None, path: Path | None = None) -> None:
    """Keep one learned value under ``key``; None forgets it."""
    path = path or default_path()
    known = load(path)
    if value is None:
        if key not in known:
            return
        known.pop(key)
    elif known.get(key) == int(value):
        return
    else:
        known[key] = int(value)
    _store(known, path)


def over(field: str, value: float, path: Path | None = None) -> int | None:
    """The known ceiling when ``value`` is above it, else None."""
    cap = load(path).get(field)
    return cap if cap is not None and value > cap else None
