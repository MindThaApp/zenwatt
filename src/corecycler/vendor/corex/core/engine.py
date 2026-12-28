"""
The sensor engine: one call to sample() reads every source once and
returns a new, immutable Snapshot. No sleeping inside: rates come from
the time between two calls.
"""

from __future__ import annotations

import logging

import fnmatch
import os
import time
from dataclasses import replace

from corecycler.vendor.corex.core.cpu import CpuSource
from corecycler.vendor.corex.core.gpu import GpuSource
from corecycler.vendor.corex.core.hwmon import HwmonChip, HwmonPool, read_chips
from corecycler.vendor.corex.core.memory import MemorySource
from corecycler.vendor.corex.core.model import Device, DeviceKind, Group, Kind, Snapshot
from corecycler.vendor.corex.core.network import NetworkSource
from corecycler.vendor.corex.core.storage import StorageSource
from corecycler.vendor.corex.core.sysfs import Roots, read_text

log = logging.getLogger(__name__)

RAM_TEMP_DRIVERS = ("jc42", "spd5118")

# Leftover hwmon chips: driver pattern -> device kind
_BOARD_CHIPS = ("nct6*", "it8*", "it87*", "w83*", "f71*", "asus*", "gigabyte_wmi", "dell_smm", "thinkpad",
                "nzxt*", "corsair*", "aquacomputer*", "applesmc")
_SYSTEM_NAMES = {"acpitz": "ACPI thermal zone", "pch_*": "Chipset (PCH)", "BAT*": "Battery",
                 "ucsi_source_psy_*": "USB-C port", "iwlwifi*": "Wi-Fi adapter", "AC*": "AC adapter"}


class Engine:
    def __init__(self, roots: Roots | None = None, labels: dict[str, str] | None = None, extras=(),
                 **source_kwargs):
        self.roots = roots or Roots()
        self.cpu = CpuSource(self.roots)
        self.gpu = GpuSource(self.roots, **source_kwargs.get("gpu", {}))
        self.memory = MemorySource(self.roots)
        self.storage = StorageSource(self.roots, **source_kwargs.get("storage", {}))
        self.network = NetworkSource(self.roots, **source_kwargs.get("network", {}))
        self.labels = dict(labels or {})        # user renames: reading id -> label
        self._minmax: dict[str, tuple[float, float]] = {}
        self.extras = list(extras)              # more sources: sample(now, pool) -> [Device]
        self._reset = False
        self._board = self._board_name()

    # ------------------------------------------------------------------
    def sample(self, now: float | None = None) -> Snapshot:
        now = time.monotonic() if now is None else now
        if self._reset:                          # asked from the GUI thread, done here to stay single-threaded
            self._minmax.clear()
            self._reset = False
        chips = read_chips(self.roots)
        pool = HwmonPool(chips)

        devices: list[Device] = []
        devices += self.cpu.sample(now, pool)
        devices += self.gpu.sample(now, pool)
        mem = self.memory.sample(now, pool)
        ram_temps = [r for c in pool.take_by_name(*RAM_TEMP_DRIVERS) for r in c.readings(Kind.TEMP)]
        if mem and ram_temps:
            mem[0] = mem[0].with_groups((Group("Temperatures", tuple(ram_temps)),) + mem[0].groups)
        devices += mem
        devices += self.storage.sample(now, pool)
        devices += self.network.sample(now, pool)
        devices += self._leftovers(pool.remaining())
        for extra in self.extras:
            try:
                for device in extra.sample(now, pool):
                    self._add(devices, device)
            except Exception:               # one broken extra source must not hide the real sensors
                log.exception("extra sensor source %r failed", extra)

        devices = [self._finish(d) for d in devices]
        status = {"hwmon": bool(chips)}
        return Snapshot(tuple(d for d in devices if d.groups), time.time(), status)

    def reset_minmax(self) -> None:
        self._reset = True

    def close(self) -> None:
        self.gpu.close()

    # ------------------------------------------------------------------
    def _finish(self, device: Device) -> Device:
        """Apply user labels and session min/max to every reading."""
        groups = []
        for g in device.groups:
            readings = []
            for r in g.readings:
                label = self.labels.get(r.id, r.label)
                if r.value is None:
                    lo_hi = self._minmax.get(r.id)
                else:
                    lo, hi = self._minmax.get(r.id, (r.value, r.value))
                    lo_hi = (min(lo, r.value), max(hi, r.value))
                    self._minmax[r.id] = lo_hi
                readings.append(replace(r, label=label, min=lo_hi[0] if lo_hi else None,
                                        max=lo_hi[1] if lo_hi else None))
            groups.append(Group(g.name, tuple(readings)))
        return device.with_groups(groups)

    @staticmethod
    def _add(devices: list[Device], device: Device) -> None:
        """Append a device, or put its groups into the one already listed under that id,
        right after the temperatures."""
        for i, known in enumerate(devices):
            if known.id == device.id:
                at = 1 if known.groups and known.groups[0].name == "Temperatures" else 0
                devices[i] = known.with_groups(known.groups[:at] + device.groups + known.groups[at:])
                return
        devices.append(device)

    def _leftovers(self, chips: list[HwmonChip]) -> list[Device]:
        out = []
        for chip in chips:
            if not chip.groups:
                continue
            if any(fnmatch.fnmatch(chip.name, pat) for pat in _BOARD_CHIPS):
                out.append(Device(chip.id, self._board or "Motherboard", DeviceKind.BOARD, chip.name,
                                  tuple(chip.groups)))
                continue
            name = next((n for pat, n in _SYSTEM_NAMES.items() if fnmatch.fnmatch(chip.name, pat)), chip.name)
            out.append(Device(chip.id, name, DeviceKind.SYSTEM, chip.name, tuple(chip.groups)))
        return out

    def _board_name(self) -> str | None:
        dmi = self.roots.s("class", "dmi", "id")
        vendor = read_text(os.path.join(dmi, "board_vendor")) or ""
        name = read_text(os.path.join(dmi, "board_name")) or ""
        junk = {"", "Default string", "To be filled by O.E.M.", "System Product Name"}
        if name in junk:
            return None
        # Lenovo keeps the model ("ThinkPad T480") in product_version; board_name is a part number
        product = read_text(os.path.join(dmi, "product_version")) or ""
        if vendor.upper().startswith("LENOVO") and product and product not in junk:
            return product
        for long, short in (("ASUSTeK COMPUTER INC.", "ASUS"), ("Micro-Star International Co., Ltd.", "MSI"),
                            ("Gigabyte Technology Co., Ltd.", "Gigabyte"), ("ASRock", "ASRock")):
            if vendor.startswith(long):
                vendor = short
        return f"{vendor} {name}".strip() if vendor not in junk else name


__all__ = ["Engine", "DeviceKind"]
