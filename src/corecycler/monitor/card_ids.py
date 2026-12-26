"""Older versions named a graphics card's readings after its number (``gpu/card1/load``).

The kernel gives the numbers out anew at each start, so another card could take over the history,
alerts and widget values of the first. Now the name is the card's place on the PCI bus. This moves
what was kept under a number to the card it was about."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict
from typing import TYPE_CHECKING

from corecycler.config import user_db
from corecycler.vendor.corex.app.recorder import data_dir
from corecycler.vendor.corex.core.gpu import GpuSource

if TYPE_CHECKING:
    from pathlib import Path

    from corecycler.vendor.corex.app.settings import Settings
    from corecycler.vendor.corex.core.sysfs import Roots

log = logging.getLogger(__name__)

_OLD = re.compile(r"gpu/(card\d+)(?!\d)((?:/\w+)?)")
WAIT_S = 1.0  # the window is opening: a history in use for longer is for the next start


def where(cards: dict[str, tuple[str, str]], rows: list[tuple[str, str]]) -> dict[str, str]:
    """Old id -> new id, for each reading in the history and each card as a whole.

    ``cards``: number -> (new id, name) now; ``rows``: (old reading id, name of its card when last
    recorded). The name decides, for each reading on its own: the numbers may have changed before.
    Only for cards of the same name, or without a history, the number does."""

    def slot(card: str, name: str | None) -> str | None:
        now = cards.get(card)
        if name is None or (now is not None and now[1] == name):
            return now[0] if now is not None else None
        same = [i for i, n in cards.values() if n == name]
        if not same and len(cards) == 1 and len(recorded) == 1 and now is not None:
            return now[0]  # one card then and now: only its name is written differently
        return same[0] if len(same) == 1 else None

    recorded: dict[str, dict[str, str]] = {}  # number -> reading -> name
    for rid, name in rows:
        if m := _OLD.fullmatch(rid):
            recorded.setdefault(m[1], {})[m[2]] = name
    out: dict[str, str | None] = {}
    for card in cards.keys() | recorded.keys():
        readings = recorded.get(card, {})
        for reading, name in readings.items():
            new = slot(card, name)
            out[f"gpu/{card}{reading}"] = new and new + reading
        # What every card has; a fan or a clock can be left from the card that had the number before.
        name = readings.get("/load") or next(iter(readings.values()), None)
        out[f"gpu/{card}"] = slot(card, name)
    return {old: new for old, new in out.items() if new and new != old}


def _new_id(m: re.Match, new: dict[str, str], known: set[str]) -> str:
    if m[0] in new:
        return new[m[0]]
    if m[0] in known:  # recorded, but of a card that is not here now
        return m[0]
    card = new.get(f"gpu/{m[1]}")
    return card + m[2] if card else m[0]


def _moved(value, change, then=None):
    if isinstance(value, str):
        return _OLD.sub(change, value)
    if isinstance(value, dict):
        # Under both names: the older version was used again since, so its entry is the later choice.
        # Unless this version could not move them last time (``then``: what it found) and the new one
        # was changed since.
        before = then if isinstance(then, dict) else value

        def later(entry) -> int:
            key, now = entry
            return 1 if _moved(key, change) != key else 0 if before.get(key) == now else 2

        entries = sorted(value.items(), key=later)
        order = {_moved(k, change): None for k in value}
        return order | {_moved(k, change): _moved(v, change, before.get(k)) for k, v in entries}
    if isinstance(value, list):
        got = [_moved(v, change) for v in value]
        return got if got == value else [v for n, v in enumerate(got) if v not in got[:n]]
    return value


def move(settings: Settings, settings_path: Path | None, db_path: Path | None, roots: Roots) -> None:
    """Settings first: when this breaks off in between, the history still says which card it was."""
    db_path = db_path or data_dir() / "history.db"
    rows: list[tuple[str, str]] = []
    if db_path.exists():
        try:
            with closing(user_db.connect(db_path, timeout=WAIT_S)) as db:
                rows = db.execute("SELECT id, device FROM sensors WHERE id LIKE 'gpu/card%' ORDER BY num").fetchall()
        except sqlite3.OperationalError as e:  # in use, or not readable now: at the next start
            log.warning("graphics cards in the history not looked at: %s", e)
            if settings.cards_not_moved is None and _OLD.search(json.dumps(found := asdict(settings))):
                settings.cards_not_moved = found
                settings.save(settings_path)
            return
        except sqlite3.Error as e:
            log.warning("the history is damaged; its graphics cards are not known: %s", e)
    old = asdict(settings)
    then = old.pop("cards_not_moved")
    if not rows and then is None and not _OLD.search(json.dumps(old)):
        return
    new = where(GpuSource(roots).cards(), rows)
    known = {rid for rid, _ in rows}
    moved = _moved(old, lambda m: _new_id(m, new, known), then)
    if moved != old or then is not None:
        settings.cards_not_moved = None
        for key, value in moved.items():
            setattr(settings, key, value)
        settings.save(settings_path)
    todo = [(new[rid], rid) for rid, _ in rows if rid in new]
    if not todo:
        return
    with closing(user_db.connect(db_path, timeout=WAIT_S)) as db:
        for to, rid in todo:
            if db.execute("SELECT 1 FROM sensors WHERE id = ?", (to,)).fetchone():
                # Recorded under both: the recorder reads this one as an earlier part of the other.
                db.execute("UPDATE sensors SET id = ? || '#' || num WHERE id = ?", (to, rid))
            else:
                db.execute("UPDATE sensors SET id = ? WHERE id = ?", (to, rid))
        db.commit()
