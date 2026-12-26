"""A per-boot marker: this app wrote to the firmware (power limits, PBO, profiles) this boot.

Set before every non-CO zensmu write. The firmware's own defaults can only be recorded
from a reading taken before any such write, so the marker keeps a later reading out.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from corecycler.config.paths import atomic_write, user_home

log = logging.getLogger(__name__)

MARKER_NAME = "power-written.json"
# zensmu commands that do not change power limits.
NOT_POWER = frozenset({"co", "shaper"})


def data_dir() -> Path:
    return user_home() / ".local" / "share" / "corecycler"


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


_UNMARKED = False  # a write this boot could not be marked: no reading is clean any more
TRACKING_NAME = "power-tracking.json"
CLEAN_WINDOW_S = 600  # tracking must have started within 10 minutes of the restart


def uptime_s() -> float | None:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def start_tracking(base: Path | None = None) -> None:
    """On the first start of a version that tracks writes: note the boot and how long the machine
    had been up. An existing file is never replaced. Writes made earlier by older builds are
    invisible, so only a start soon after a restart can vouch for the readings of that boot."""
    d = base or data_dir()
    path = d / TRACKING_NAME
    if path.exists():
        return
    try:
        d.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps({"boot_id": boot_id(), "uptime_s": uptime_s()}))
    except OSError as e:
        log.info("power write tracking not started: %s", e)


def tracking_problem(base: Path | None = None) -> str | None:
    """Why writes of this boot may be unseen, or None when tracking covers the whole boot."""
    try:
        data = json.loads(((base or data_dir()) / TRACKING_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "write tracking has not started"
    if not isinstance(data, dict) or not boot_id():
        return "write tracking is unreadable"
    if data.get("boot_id") != boot_id():
        return None  # it began in an earlier boot: every write of this one was tracked
    up = data.get("uptime_s")
    if isinstance(up, int | float) and up < CLEAN_WINDOW_S:
        return None
    return "write tracking began more than 10 minutes after this boot started"


def mark(base: Path | None = None) -> None:
    """Record, before the write, that firmware settings change this boot."""
    global _UNMARKED
    d = base or data_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        atomic_write(d / MARKER_NAME, json.dumps({"boot_id": boot_id()}))
    except OSError as e:
        _UNMARKED = True
        log.info("power write marker not written: %s", e)


def written_this_boot(base: Path | None = None) -> bool:
    """True when a write was marked this boot, or one could not be marked.
    An unreadable marker counts as written."""
    if _UNMARKED:
        return True
    path = (base or data_dir()) / MARKER_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return not isinstance(data, dict) or not boot_id() or data.get("boot_id") == boot_id()
