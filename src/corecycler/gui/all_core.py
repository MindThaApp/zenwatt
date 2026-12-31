"""The all-cores-at-once load test: its worker thread and what to say when it ends.

The run itself is ``ParallelStress``. Nothing here records per-core results:
an error under a load on every core cannot always be traced to one core.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import QThread, Signal

from corecycler.engine.containment import lane_cgroup_parent
from corecycler.engine.execution import SuperviseHooks
from corecycler.engine.memory_budget import memory_budget
from corecycler.gui.style import duration_str

if TYPE_CHECKING:
    from corecycler.engine.backends.base import StressResult
    from corecycler.engine.parallel import ParallelStress

log = logging.getLogger(__name__)

_YCRUNCHER_MAX_MB = 1024
_YCRUNCHER_MIN_MB = 64
NOT_TRACED = "An all-core load cannot always tell which core is at fault; test cores one at a time to find it."


def memory_per_load_mb(backend_name: str, loads: int) -> int | None:
    """Memory for each y-cruncher process so that all of them fit at once.

    None leaves the size to the backend. Raises when free memory is unknown or too small.
    """
    if backend_name != "y-cruncher":
        return None
    budget = memory_budget(loads, _YCRUNCHER_MIN_MB, lane_cgroup=lane_cgroup_parent())
    if budget.per_instance_mb < _YCRUNCHER_MIN_MB:
        raise RuntimeError(f"Not enough free memory to run y-cruncher on {loads} cores at once")
    return min(_YCRUNCHER_MAX_MB, budget.per_instance_mb)


class AllCoreWorker(QThread):
    progressed = Signal(float)  # seconds run
    finished_run = Signal(object)  # dict[core_id, StressResult]
    crashed = Signal(str)

    def __init__(self, runner: ParallelStress, cores: list[int], duration: float) -> None:
        super().__init__()
        self.scheduler = runner  # the window stops any stress worker through this name
        self.cores = cores
        self.duration = duration
        first = min(cores)
        runner.hooks = SuperviseHooks(
            on_status=lambda core, elapsed: self.progressed.emit(elapsed) if core == first else None
        )

    def run(self) -> None:
        try:
            self.finished_run.emit(self.scheduler.run())
        except Exception as exc:
            log.exception("All-core worker crashed")
            self.crashed.emit(str(exc))


def verdict(
    results: dict[int, StressResult],
    *,
    cores: list[int],
    elapsed: float,
    duration: float,
    stopped: bool,
    over_temperature: bool,
    sensor_lost: bool,
    limit_c: float,
) -> tuple[str, list[str]]:
    """(status line, log lines) for a run that ended."""
    ran = duration_str(elapsed)
    if over_temperature:
        line = f"All-core load stopped at the {limit_c:g} °C stop temperature after {ran}. No core is blamed"
        return line, [line]
    if sensor_lost:
        line = f"All-core load stopped after {ran}: the CPU temperature could no longer be read"
        return line, [line]
    failed = [r for _, r in sorted(results.items()) if not r.passed]
    unrun = next((r for r in failed if r.error_type == "startup"), None)
    if unrun is not None:
        line = f"All-core load could not be completed: {unrun.error_message}"
        return line, [line]
    if failed:
        lines = []
        for r in failed:
            if r.error_type == "mce_unattributed":
                lines.append(f"Hardware error with no core named: {r.error_message}")
            elif r.error_type in ("killed", "thermal"):
                lines.append(f"A load process was ended: {r.error_message}")
            else:
                lines.append(f"Reported by the load on core {r.core_id}: {r.error_message}")
        return f"All-core load failed after {ran}. {lines[0]}", [*lines, NOT_TRACED]
    if stopped:
        line = f"All-core load stopped after {ran}. No errors seen up to then"
    elif len(results) == len(cores):
        line = f"All-core load finished: {len(cores)} cores for {duration_str(duration)}, no errors seen"
    else:
        line = f"All-core load ended early after {ran}: no verdict"
    return line, [line]
