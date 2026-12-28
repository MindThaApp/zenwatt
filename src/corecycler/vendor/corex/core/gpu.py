"""
Graphics cards.

* AMD (amdgpu), Intel and NVIDIA (nouveau / nvidia hwmon) through
  /sys/class/drm, with temperatures, fan and power from the card's hwmon
  chip. (Upstream also reads NVIDIA cards through NVML; that needs a
  third-party package and is not vendored.)
"""

from __future__ import annotations

import os
import re

from corecycler.vendor.corex.core.hwmon import HwmonPool
from corecycler.vendor.corex.core.model import Device, DeviceKind, Group, Kind, Reading
from corecycler.vendor.corex.core.sysfs import Roots, list_dir, read_int, read_text, real

_VENDORS = {"0x1002": "AMD", "0x8086": "Intel", "0x10de": "NVIDIA"}
_PCI_IDS = ("/usr/share/hwdata/pci.ids", "/usr/share/misc/pci.ids", "/usr/share/pci.ids")


def pci_device_name(vendor: str, device: str, paths=_PCI_IDS) -> str | None:
    """Marketing name from pci.ids: ('0x1002', '0x73bf') -> 'Radeon RX 6800/6800 XT / 6900 XT'."""
    v, d = vendor.lower().removeprefix("0x"), device.lower().removeprefix("0x")
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                in_vendor = False
                for line in f:
                    if not line.strip() or line.startswith("#"):
                        continue
                    if not line.startswith("\t"):
                        if in_vendor:
                            return None           # left the vendor block without a match
                        in_vendor = line[:4].lower() == v
                    elif in_vendor and not line.startswith("\t\t") and line[1:5].lower() == d:
                        name = line[5:].strip()
                        m = re.search(r"\[(.+)\]", name)
                        return m.group(1) if m else name
        except OSError:
            continue
    return None


def _current_dpm_mhz(path: str) -> float | None:
    """amdgpu pp_dpm_sclk: the line ending in '*' is the active level ('1: 2400Mhz *')."""
    for line in (read_text(path) or "").splitlines():
        if line.rstrip().endswith("*"):
            m = re.search(r"(\d+)\s*Mhz", line, re.IGNORECASE)
            if m:
                return float(m.group(1))
    return None


class GpuSource:
    def __init__(self, roots: Roots, pci_ids=_PCI_IDS):
        self.roots = roots
        self.pci_ids = pci_ids
        self._names: dict[str, str] = {}

    def close(self):
        pass

    def sample(self, now: float, pool: HwmonPool) -> list[Device]:
        found = list(self._found())
        names = [self._name(*f) for f in found]
        devices: list[Device] = []
        for (card, dev, vendor), name in zip(found, names):
            if names.count(name) > 1:                        # charts, alerts and exports show only the name
                name += f" ({_slot(card, dev).removeprefix('0000:')})"
            devices.append(self._sysfs_card(card, dev, vendor, name, pool))
        return devices

    def cards(self) -> dict[str, tuple[str, str]]:
        """The kernel's number of each card -> (its id here, its name)."""
        return {card: (f"gpu/{_slot(card, dev)}", self._name(card, dev, vendor)) for card, dev, vendor in self._found()}

    def _found(self):
        base = self.roots.s("class", "drm")
        for card in list_dir(base):
            if not re.fullmatch(r"card\d+", card):
                continue
            dev = os.path.join(base, card, "device")
            vendor = read_text(os.path.join(dev, "vendor"))
            if vendor in _VENDORS:
                yield card, dev, vendor

    def _name(self, card: str, dev: str, vendor: str) -> str:
        card = _slot(card, dev)
        if card not in self._names:
            device_id = read_text(os.path.join(dev, "device")) or ""
            nice = pci_device_name(vendor, device_id, self.pci_ids)
            self._names[card] = nice or f"{_VENDORS[vendor]} GPU"
        return self._names[card]

    def _sysfs_card(self, card: str, dev: str, vendor: str, name: str, pool: HwmonPool) -> Device:
        slot = _slot(card, dev)
        p = f"gpu/{slot}"
        chips = pool.take_by_device(real(dev))
        groups = []
        hw = [r for c in chips for r in c.readings()]
        temps = [r for r in hw if r.kind == Kind.TEMP]
        if temps:
            groups.append(Group("Temperatures", tuple(temps)))

        load = []
        busy = read_int(os.path.join(dev, "gpu_busy_percent"))
        if busy is not None:
            load.append(Reading(f"{p}/load", "GPU", Kind.LOAD, float(busy)))
        used = read_int(os.path.join(dev, "mem_info_vram_used"))
        total = read_int(os.path.join(dev, "mem_info_vram_total"))
        if used is not None and total:
            load.append(Reading(f"{p}/vram_load", "VRAM", Kind.LOAD, 100.0 * used / total))
        groups.append(Group("Load", tuple(load)))
        if used is not None and total:
            groups.append(Group("Memory", (
                Reading(f"{p}/vram_used", "VRAM used", Kind.DATA, float(used)),
                Reading(f"{p}/vram_total", "VRAM total", Kind.DATA, float(total)),
            )))
        groups.append(Group("Power", tuple(r for r in hw if r.kind == Kind.POWER)))

        clocks = []
        sclk = _current_dpm_mhz(os.path.join(dev, "pp_dpm_sclk"))
        mclk = _current_dpm_mhz(os.path.join(dev, "pp_dpm_mclk"))
        if sclk is None:                                     # Intel i915
            i915 = read_int(os.path.join(base_card(dev), "gt_cur_freq_mhz"))
            sclk = float(i915) if i915 else None
        if sclk:
            clocks.append(Reading(f"{p}/clock_core", "Core", Kind.CLOCK, sclk))
        if mclk:
            clocks.append(Reading(f"{p}/clock_mem", "Memory", Kind.CLOCK, mclk))
        groups.append(Group("Clocks", tuple(clocks)))
        groups.append(Group("Fans", tuple(r for r in hw if r.kind == Kind.FAN)))
        groups.append(Group("Voltages", tuple(r for r in hw if r.kind == Kind.VOLT)))

        place = "" if slot == card else f" · {slot.removeprefix('0000:')}"
        return Device(p, name, DeviceKind.GPU, f"{_VENDORS[vendor]} · {card}{place}").with_groups(groups)


def _slot(card: str, dev: str) -> str:
    """Where the card sits on the PCI bus: its number can change at the next start."""
    slot = os.path.basename(real(dev))
    return slot if re.fullmatch(r"[0-9a-f]{4,}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", slot) else card


def base_card(dev: str) -> str:
    """/sys/class/drm/card0/device -> /sys/class/drm/card0"""
    return os.path.dirname(dev)
