"""amdgpu iGPU maximum clock via the overdrive sysfs files (root only, volatile)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from corecycler.monitor.gpu_metrics import is_graphics_card

log = logging.getLogger(__name__)

_DRM = Path("/sys/class/drm")
_LEVEL = "power_dpm_force_performance_level"
_OD = "pp_od_clk_voltage"
_DPM = "pp_dpm_sclk"
_MHZ = r"(\d+)\s*Mhz"


@dataclass(frozen=True)
class IgpuClockState:
    level: str
    od_min: int
    od_max: int
    range_min: int
    range_max: int
    current_mhz: int | None


class IgpuClock:
    def __init__(self, base: Path | None = None, dry_run: bool = False) -> None:
        self._base = base or _DRM
        self._dry = dry_run

    def device(self) -> Path | None:
        """Device dir of the processor's own graphics (amdgpu), whether or not its
        clock can be set; never a separate graphics card's. Where the kernel does
        not say which it is, only a device that is alone counts."""
        own, unknown, _ = self._sorted()
        if own:
            return next((d for d in own if (d / _OD).is_file()), own[0])
        return unknown[0] if len(unknown) == 1 else None

    def sure_device(self) -> Path | None:
        """:meth:`device` only when the kernel proves that it is the processor's own.
        One that is alone may still be a separate card, with the processor's own
        graphics switched off or missing; a test there would say nothing."""
        own, unknown, kernel_marks_cards = self._sorted()
        return self.device() if own or (kernel_marks_cards and len(unknown) == 1) else None

    def _sorted(self) -> tuple[list[Path], list[Path], bool]:
        """The processor's own graphics, the devices the kernel does not tell apart, and
        whether this kernel gives separate cards a board_info (then the others are no cards)."""
        own, unknown, marks = [], [], False
        try:
            cards = sorted(self._base.glob("card[0-9]*"))
        except OSError:
            return own, unknown, marks
        for card in cards:
            dev = card / "device"
            try:
                driver = (dev / "driver").resolve().name
            except OSError:
                continue
            if driver != "amdgpu" or "-" in card.name:  # card0-DP-1 is a socket
                continue
            card_kind = is_graphics_card(dev)
            if card_kind is not True:
                (own if card_kind is False else unknown).append(dev)
            marks = marks or (dev / "board_info").exists()
        return own, unknown, marks

    def find(self) -> Path | None:
        """:meth:`device` when its clock can be set (pp_od_clk_voltage)."""
        dev = self.device()
        return dev if dev is not None and (dev / _OD).is_file() else None

    def read(self) -> IgpuClockState | None:
        dev = self.find()
        if dev is None:
            return None
        try:
            level = (dev / _LEVEL).read_text().strip()
            od = (dev / _OD).read_text()
            dpm = (dev / _DPM).read_text() if (dev / _DPM).exists() else ""
        except OSError:
            return None
        sclk = re.search(r"OD_SCLK:(.*?)(?:OD_RANGE:|$)", od, re.S)
        rng = re.search(r"SCLK:\s*" + _MHZ + r"\s+" + _MHZ, od.split("OD_RANGE:")[-1])
        if not sclk or not rng:
            return None
        lv = {int(i): int(m) for i, m in re.findall(r"^\s*(\d+):\s*" + _MHZ, sclk.group(1), re.M)}
        if 0 not in lv or 1 not in lv:
            return None
        cur = re.search(r"^\s*\d+:\s*" + _MHZ + r".*\*", dpm, re.M)
        return IgpuClockState(
            level, lv[0], lv[1], int(rng.group(1)), int(rng.group(2)), int(cur.group(1)) if cur else None
        )

    def _write(self, dev: Path, name: str, value: str) -> None:
        if self._dry:
            log.info("dry-run: write %r to %s", value, name)
            return
        with open(dev / name, "w") as f:
            f.write(value + "\n")
            f.flush()

    def set_max(self, mhz: object) -> tuple[bool, str]:
        st = self.read()
        dev = self.find()
        if st is None or dev is None:
            return False, "No supported iGPU found"
        if isinstance(mhz, bool) or not isinstance(mhz, int):
            return False, "Clock must be a whole number of MHz"
        if not (st.range_min <= mhz <= st.range_max) or mhz < st.od_min:
            return False, f"Clock must be between {max(st.range_min, st.od_min)} and {st.range_max} MHz"
        try:
            self._write(dev, _LEVEL, "manual")
            self._write(dev, _OD, f"s 1 {mhz}")
            self._write(dev, _OD, "c")
        except OSError as e:
            ok, _ = self.reset()
            return False, f"Could not set iGPU clock: {e}" + ("" if ok else " (reset also failed)")
        return True, f"iGPU max clock set to {mhz} MHz"

    def reset(self) -> tuple[bool, str]:
        dev = self.find()
        if dev is None:
            return False, "No supported iGPU found"
        try:
            self._write(dev, _OD, "r")
            self._write(dev, _OD, "c")
            self._write(dev, _LEVEL, "auto")
        except OSError as e:
            return False, f"Could not reset iGPU clock: {e}"
        return True, "iGPU clock reset to automatic"
