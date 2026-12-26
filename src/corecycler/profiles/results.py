"""Tuning results: tested setups (from tuner snapshots) and iGPU results.

CPU results are derived from the tuner's tested-setup snapshots, which are
only ever read. User renames, hidden flags and iGPU results live in a small
JSON file next to the other app data; nothing here changes snapshot data.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.config.paths import atomic_write, mkdir_for_user, user_home

if TYPE_CHECKING:
    from collections.abc import Iterable

log = logging.getLogger(__name__)

STOCK_CPU = "cpu-stock"
STOCK_GPU = "gpu-stock"


def profiles_dir() -> Path:
    return user_home() / ".local" / "share" / "corecycler" / "profiles"


@dataclass(frozen=True)
class TuningResult:
    id: str
    kind: str  # "cpu" | "gpu"
    name: str
    offsets: dict[str, int] = field(default_factory=dict)  # {"0": -20, ...} or {"igpu": -10}
    proven_fmax_mhz: float | None = None
    proven_igpu_mhz: int | None = None
    tests: str = ""
    created: str = ""
    session_id: int | None = None
    history: tuple[str, ...] = ()
    hidden: bool = False
    stock: bool = False
    power: dict = field(default_factory=dict)
    # Set when its values were run above the proven clock without a re-test.
    unproven: str = ""

    @property
    def proven_clock(self) -> float | int | None:
        return self.proven_fmax_mhz if self.kind == "cpu" else self.proven_igpu_mhz


def stock_result(kind: str) -> TuningResult:
    return TuningResult(
        id=STOCK_CPU if kind == "cpu" else STOCK_GPU, kind=kind, name="Stock", stock=True, tests="No offsets"
    )


# --- store ----------------------------------------------------------------


def _path(base: Path | None) -> Path:
    return (base or profiles_dir()) / "results.json"


def load_store(base: Path | None = None) -> dict:
    try:
        data = json.loads(_path(base).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    for key, empty in (("names", {}), ("hidden", []), ("gpu", []), ("snapshots", {}), ("unproven", {})):
        if not isinstance(data.get(key), type(empty)):
            data[key] = empty
    return data


def save_store(data: dict, base: Path | None = None) -> None:
    path = _path(base)
    mkdir_for_user(path.parent)
    atomic_write(path, json.dumps(data, indent=2, sort_keys=True))


# --- snapshots -> results -------------------------------------------------


def _int_offsets(raw: object) -> dict[str, int]:
    out: dict[str, int] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, int) and not isinstance(v, bool):
                out[str(k)] = v
    return out


def _tests_summary(snap: dict) -> str:
    recipe = snap.get("recipe") if isinstance(snap.get("recipe"), dict) else {}
    work = recipe.get("workloads")
    parts = [f"{len(_int_offsets(snap.get('offsets')))} cores"]
    if isinstance(work, list) and work:
        parts.append(", ".join(str(w) for w in work))
    return "; ".join(parts)


def derive_snapshot(row: dict) -> dict | None:
    """Plain, JSON-safe summary of one snapshot row; None when unusable."""
    try:
        snap = json.loads(row.get("snapshot_json") or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(snap, dict) or not isinstance(snap.get("offsets"), dict):
        return None
    fmax = snap.get("fmax_mhz")
    power = snap.get("power") if isinstance(snap.get("power"), dict) else {}
    return {
        "id": row.get("id"),
        "session_id": row.get("session_id"),
        "created": str(row.get("created_at") or ""),
        "offsets": _int_offsets(snap["offsets"]),
        "fmax_mhz": float(fmax) if isinstance(fmax, (int, float)) and not isinstance(fmax, bool) else None,
        "power": {k: v for k, v in power.items() if isinstance(v, (int, float))},
        "tests": _tests_summary(snap),
    }


def default_cpu_name(fmax: float | None, created: str) -> str:
    clock = f"{int(fmax)} MHz" if fmax else "unknown clock"
    return f"CPU @ {clock} ({created[:10] or 'undated'})"


def read_snapshot_rows(db=None) -> list[dict]:
    """Snapshot rows through the history DB's read APIs (newest the DB can list)."""
    own = db is None
    try:
        if own:
            from corecycler.history.db import DEFAULT_DB_PATH, HistoryDB

            if not Path(DEFAULT_DB_PATH).is_file():
                return []
            db = HistoryDB()
        lister = getattr(db, "list_tuner_snapshots", None)
        if callable(lister):
            return list(lister())
        row = db.get_latest_tuner_snapshot()
        return [row] if row else []
    except Exception:
        log.exception("could not read tuner snapshots")
        return []
    finally:
        if own and db is not None:
            db.close()


def refresh_snapshots(rows: Iterable[dict], base: Path | None = None) -> dict:
    """Remember every readable snapshot in the store (adds only), return the store."""
    data = load_store(base)
    changed = False
    for row in rows:
        d = derive_snapshot(row)
        if d is None or d["id"] is None:
            continue
        key = str(d["id"])
        if key not in data["snapshots"]:
            data["snapshots"][key] = d
            changed = True
    if changed:
        save_store(data, base)
    return data


def _cpu_result(key: str, d: dict, data: dict) -> TuningResult:
    rid = f"cpu-snap-{key}"
    if d.get("source") == "user":
        history = [f"Saved by you {d.get('created') or ''}".rstrip()]
    else:
        history = [f"Created {d.get('created') or 'undated'} by session {d.get('session_id')}"]
    custom = data["names"].get(rid)
    if custom:
        history.append(f"Renamed to {custom}")
    return TuningResult(
        id=rid,
        kind="cpu",
        name=custom or default_cpu_name(d.get("fmax_mhz"), d.get("created") or ""),
        offsets=dict(d.get("offsets") or {}),
        proven_fmax_mhz=d.get("fmax_mhz"),
        tests=d.get("tests") or "",
        created=d.get("created") or "",
        session_id=d.get("session_id"),
        history=tuple(history),
        hidden=rid in data["hidden"],
        power=dict(d.get("power") or {}),
        unproven=str(data["unproven"].get(rid) or ""),
    )


def _gpu_result(d: dict, data: dict) -> TuningResult | None:
    rid = d.get("id")
    if not isinstance(rid, str):
        return None
    return TuningResult(
        id=rid,
        kind="gpu",
        name=data["names"].get(rid) or d.get("name") or rid,
        offsets=_int_offsets(d.get("offsets")),
        proven_igpu_mhz=d.get("proven_igpu_mhz") if isinstance(d.get("proven_igpu_mhz"), int) else None,
        tests=str(d.get("tests") or ""),
        created=str(d.get("created") or ""),
        session_id=d.get("session_id") if isinstance(d.get("session_id"), int) else None,
        history=tuple(str(h) for h in d.get("history") or []),
        hidden=rid in data["hidden"],
        unproven=str(data["unproven"].get(rid) or ""),
    )


def list_results(db=None, base: Path | None = None, rows: Iterable[dict] | None = None) -> list[TuningResult]:
    """Stock first, then CPU results (newest first), then GPU results."""
    data = refresh_snapshots(read_snapshot_rows(db) if rows is None else rows, base)
    cpu = sorted(
        (_cpu_result(k, d, data) for k, d in data["snapshots"].items() if isinstance(d, dict)),
        key=lambda r: (r.created, r.id),
        reverse=True,
    )
    gpu = [r for r in (_gpu_result(d, data) for d in data["gpu"] if isinstance(d, dict)) if r]
    return [stock_result("cpu"), *cpu, stock_result("gpu"), *gpu]


def add_user_cpu_result(
    name: str, offsets: dict[int, int], fmax_mhz: float | None, tests: str, base: Path | None = None
) -> str:
    """Keep a CPU result the user saved themselves; returns its id. Never replaces one."""
    data = load_store(base)
    created = time.strftime("%Y-%m-%d %H:%M")
    n = 1
    while f"user-{n}" in data["snapshots"]:
        n += 1
    key = f"user-{n}"
    data["snapshots"][key] = {
        "id": key,
        "session_id": None,
        "created": created,
        "offsets": {str(k): int(v) for k, v in offsets.items()},
        "fmax_mhz": float(fmax_mhz) if fmax_mhz else None,
        "power": {},
        "tests": tests,
        "source": "user",
    }
    data["names"][f"cpu-snap-{key}"] = name
    save_store(data, base)
    return f"cpu-snap-{key}"


def find_result(results: Iterable[TuningResult], rid: str) -> TuningResult | None:
    return next((r for r in results if r.id == rid), None)


def rename_result(rid: str, name: str, base: Path | None = None) -> bool:
    name = name.strip()
    if not name or rid in (STOCK_CPU, STOCK_GPU):
        return False
    data = load_store(base)
    data["names"][rid] = name
    save_store(data, base)
    return True


def set_hidden(rid: str, hidden: bool, base: Path | None = None) -> bool:
    if rid in (STOCK_CPU, STOCK_GPU):
        return False
    data = load_store(base)
    cur = set(data["hidden"])
    (cur.add if hidden else cur.discard)(rid)
    data["hidden"] = sorted(cur)
    save_store(data, base)
    return True


def set_unproven(rid: str, note: str, base: Path | None = None) -> bool:
    """Flag a result whose values now run above their proven clock (kept
    until a re-test makes a new result); an empty note clears the flag."""
    if rid in (STOCK_CPU, STOCK_GPU):
        return False
    data = load_store(base)
    if note:
        data["unproven"][rid] = note
    else:
        data["unproven"].pop(rid, None)
    save_store(data, base)
    return True


def add_gpu_result(
    name: str,
    proven_igpu_mhz: int,
    offsets: dict[str, int] | None = None,
    tests: str = "",
    session_id: int | None = None,
    base: Path | None = None,
) -> str:
    """Add an iGPU result (never replaces one); returns its id."""
    data = load_store(base)
    n = 1 + max(
        (int(str(d.get("id", "")).rsplit("-", 1)[-1] or 0) for d in data["gpu"] if isinstance(d, dict)), default=0
    )
    rid = f"gpu-{n}"
    created = time.strftime("%Y-%m-%dT%H:%M:%S")
    data["gpu"].append(
        {
            "id": rid,
            "name": name.strip() or f"iGPU @ {proven_igpu_mhz} MHz",
            "proven_igpu_mhz": int(proven_igpu_mhz),
            "offsets": _int_offsets(offsets),
            "tests": tests,
            "created": created,
            "session_id": session_id,
            "history": [f"Created {created[:10]}"],
        }
    )
    save_store(data, base)
    return rid
