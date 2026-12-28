"""Turn a monitor snapshot into the rows the Power & cores page shows (no Qt here, so it is testable)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from corecycler.monitor import hw_source, limits

if TYPE_CHECKING:
    from corecycler.vendor.corex.core.model import Snapshot


@dataclass(frozen=True)
class CoreRow:
    core_id: int
    clock_mhz: float | None  # highest clock of its threads
    load_pct: float | None  # busiest of its threads
    power_w: float | None


@dataclass(frozen=True)
class SplitView:
    package_w: float
    cpu_w: float
    gpu_w: float
    rest_w: float


def find_tctl(snap: Snapshot) -> float | None:
    """Tctl (or Tdie) of the CPU, from k10temp / the CPU device."""
    cpu = snap.device("cpu")
    if cpu is None:
        return None
    wanted = [r for g in cpu.groups for r in g.readings if r.value is not None and re.search(r"Tctl|Tdie", r.label)]
    wanted.sort(key=lambda r: "Tctl" not in r.label)
    return wanted[0].value if wanted else None


def split_view(snap: Snapshot) -> SplitView | None:
    ids = hw_source.SPLIT_IDS
    values = [snap.reading(ids[k]) for k in ("package", "cpu", "gpu", "rest")]
    if any(r is None or r.value is None for r in values):
        return None
    return SplitView(*(r.value for r in values))


def limit_rows(snap: Snapshot) -> list[limits.LimitRow]:
    rows = []
    for key, label in limits.LIMITS:
        value_id, limit_id, _ = hw_source.limit_ids(key)
        value, limit = snap.reading(value_id), snap.reading(limit_id)
        if value and limit and value.value is not None and limit.value:
            rows.append(limits.LimitRow(key, label, value.value, limit.value))
    return rows


def core_rows(snap: Snapshot, topology, places: dict[int, int] | None = None) -> list[CoreRow]:
    """One row per physical core: clock and load of its threads, and its slot in the APU power table.

    Power slot ``i`` is taken to be the i-th physical core, counted with the ones that are off (the SMU
    numbers cores that way). ``places`` gives it for each CPU (``core_limits.core_places``); without it
    every core is taken to be on. When the topology is unknown there are no rows."""
    if topology is None or not getattr(topology, "cores", None):
        return []
    rows = []
    for order, cid in enumerate(sorted(topology.cores)):
        threads = topology.cores[cid].logical_cpus
        slot = next((places[t] for t in threads if t in places), -1) if places else order
        clocks = [r.value for t in threads if (r := snap.reading(f"cpu/clock/{t}")) and r.value is not None]
        loads = [r.value for t in threads if (r := snap.reading(f"cpu/load/{t}")) and r.value is not None]
        power = snap.reading(hw_source.core_power_id(slot))
        rows.append(
            CoreRow(cid, max(clocks) if clocks else None, max(loads) if loads else None, power.value if power else None)
        )
    return rows
