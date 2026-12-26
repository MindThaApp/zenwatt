"""Extra sensors for the Monitor tab's engine: CPU package power, the APU power split and the power limits."""

from __future__ import annotations

from typing import TYPE_CHECKING

from corecycler.monitor import gpu_metrics, limits
from corecycler.smu import pmtable
from corecycler.vendor.corex.core.model import Device, DeviceKind, Group, Kind, Reading

if TYPE_CHECKING:
    from pathlib import Path

DEVICE_ID = "power"
SPLIT_IDS = {
    "package": "power/split/package",
    "cpu": "power/split/cpu",
    "gpu": "power/split/gpu",
    "rest": "power/split/rest",
}
CPU_PACKAGE_ID = "cpu/power/package"
CPU_LIMIT_ID = "cpu/power/limit"


def core_power_id(slot: int) -> str:
    return f"power/core/{slot}"


def limit_ids(key: str) -> tuple[str, str, str]:
    """(value, limit, used) reading ids of one zensmu limit."""
    return f"power/limit/{key}/value", f"power/limit/{key}/limit", f"power/limit/{key}/used"


class PowerSource:
    """Engine source (``sample(now, pool)``) for one device, "Power and limits".

    ``metrics_path`` is detected by driver when not given; ``poller`` is a TelemetryPoller or None
    (zensmu missing). A desktop CPU has no split; its package power comes from ryzen_smu's PM table
    and is listed under the CPU itself. Whatever is not available is left out, and a device with
    nothing is not shown.
    """

    def __init__(
        self,
        metrics_path: Path | None = None,
        poller: limits.TelemetryPoller | None = None,
        drm_root: str = gpu_metrics.DRM_ROOT,
        smu_root: Path = pmtable.SYSFS_BASE,
    ):
        self._path = metrics_path if metrics_path is not None else gpu_metrics.find_amdgpu_metrics(drm_root)
        self.poller = poller
        self._smu_root = smu_root

    @property
    def has_split(self) -> bool:
        return self._path is not None

    def sample(self, now: float, pool) -> list[Device]:
        groups = []
        split = gpu_metrics.read_split(self._path) if self._path else None
        if split is not None:
            groups.append(
                Group(
                    "Power split",
                    (
                        Reading(SPLIT_IDS["package"], "Package", Kind.POWER, split.package_w),
                        Reading(SPLIT_IDS["cpu"], "CPU cores", Kind.POWER, split.cpu_w),
                        Reading(SPLIT_IDS["gpu"], "Built-in GPU", Kind.POWER, split.gpu_w),
                        Reading(SPLIT_IDS["rest"], "Memory & SoC", Kind.POWER, split.rest_w),
                    ),
                )
            )
            cores = tuple(
                Reading(core_power_id(i), f"Core {i}", Kind.POWER, w)
                for i, w in enumerate(split.core_w)
                if w is not None
            )
            groups.append(Group("CPU core power", cores))
        data = self.poller.latest() if self.poller else None
        if data:
            readings = []
            for row in limits.parse_limits(data):
                value_id, limit_id, used_id = limit_ids(row.key)
                readings += [
                    Reading(value_id, row.label, Kind.POWER, row.value_w),
                    Reading(limit_id, f"{row.label} limit", Kind.POWER, row.limit_w),
                    Reading(used_id, f"{row.label} in use", Kind.LOAD, 100.0 * row.used),
                ]
            groups.append(Group("Power limits", tuple(readings)))
        device = Device(DEVICE_ID, "Power and limits", DeviceKind.SYSTEM, "amdgpu gpu_metrics · zensmu")
        out = [device.with_groups(groups)] if any(g.readings for g in groups) else []
        return out if split is not None else out + self._cpu_power()

    def _cpu_power(self) -> list[Device]:
        package = pmtable.read_package_power(self._smu_root)
        if package is None:
            return []
        watts, limit = package
        readings = [Reading(CPU_PACKAGE_ID, "Package", Kind.POWER, watts)]
        if limit is not None:
            readings.append(Reading(CPU_LIMIT_ID, "Package limit (PPT)", Kind.POWER, limit))
        return [Device("cpu", "CPU", DeviceKind.CPU, groups=(Group("Power", tuple(readings)),))]
