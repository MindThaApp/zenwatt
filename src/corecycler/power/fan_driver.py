"""Detect missing motherboard fan sensor drivers (e.g. it87 on Gigabyte, nct6775/nct6683 on ASUS/MSI/ASRock).

Only reads ``/sys`` and ``/proc``; never changes system state.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path

GPU_HWMON_NAMES = frozenset({"amdgpu", "nouveau", "i915", "xe", "nvidia"})
SUPERIO_DRIVERS = ("it87", "nct6775", "nct6683", "asus_ec_sensors", "asus-ec-sensors")
DKMS = "dkms"
INTREE = "intree"


@dataclass(frozen=True)
class DriverDiagnosis:
    """What ZenWatt found about the motherboard's fan sensor driver."""

    board_vendor: str
    board_name: str
    driver: str  # kernel module name, e.g. "it87", "nct6775", "nct6683", or "" if unknown
    kind: str  # DKMS, INTREE, or ""
    loaded: bool
    has_board_fans: bool
    install_script: Path | None = None

    @property
    def board_label(self) -> str:
        vendor = _short_vendor(self.board_vendor)
        if vendor and self.board_name:
            if self.board_name.lower().startswith(vendor.lower()):
                return self.board_name
            return f"{vendor} {self.board_name}"
        return self.board_name or vendor or "this motherboard"

    @property
    def needs_driver(self) -> bool:
        return not self.has_board_fans and bool(self.driver) and not self.loaded

    @property
    def install_command(self) -> str:
        if self.install_script is None:
            return ""
        return f"{shlex.quote(str(self.install_script))} fan-driver"

    @property
    def summary(self) -> str:
        if not self.needs_driver:
            return ""
        detail = (
            "an out-of-tree DKMS kernel module"
            if self.kind == DKMS
            else "a Linux kernel sensor module"
        )
        return (
            f"Detected {self.board_label}: the '{self.driver}' motherboard fan driver ({detail}) "
            "is not loaded, so CoolerControl cannot see your CPU or case fans."
        )


def _short_vendor(vendor: str) -> str:
    clean = vendor.strip()
    low = clean.lower()
    for token, label in (
        ("gigabyte", "Gigabyte"),
        ("asustek", "ASUS"),
        ("asus", "ASUS"),
        ("micro-star", "MSI"),
        ("msi", "MSI"),
        ("asrock", "ASRock"),
        ("biostar", "Biostar"),
    ):
        if token in low:
            return label
    return clean


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def read_board(root: Path = Path("/")) -> tuple[str, str]:
    dmi = root / "sys/class/dmi/id"
    return _read_text(dmi / "board_vendor"), _read_text(dmi / "board_name")


def has_board_fan_sensors(root: Path = Path("/")) -> bool:
    """True if any non-GPU hwmon device exposes fan RPM or PWM controls."""
    hwmon_dir = root / "sys/class/hwmon"
    if not hwmon_dir.is_dir():
        return False
    try:
        entries = sorted(hwmon_dir.iterdir())
    except OSError:
        return False
    for entry in entries:
        name = _read_text(entry / "name").lower()
        if not name or name in GPU_HWMON_NAMES:
            continue
        try:
            for child in entry.iterdir():
                if re.fullmatch(r"(fan\d+_input|pwm\d+)", child.name):
                    return True
        except OSError:
            continue
    return False


def loaded_modules(root: Path = Path("/")) -> set[str]:
    text = _read_text(root / "proc/modules")
    if text:
        return {line.split()[0].replace("-", "_") for line in text.splitlines() if line.strip()}
    mod_dir = root / "sys/module"
    if not mod_dir.is_dir():
        return set()
    try:
        return {p.name.replace("-", "_") for p in mod_dir.iterdir()}
    except OSError:
        return set()


def recommended_driver(board_vendor: str, board_name: str) -> tuple[str, str]:
    """Return ``(module_name, kind)`` for a known motherboard vendor/model, or ``("", "")``."""
    vendor = board_vendor.lower()
    board = board_name.upper()
    if "gigabyte" in vendor:
        return "it87", DKMS
    if "micro-star" in vendor or "msi" in vendor:
        # Modern MSI AM4/AM5 boards (B550, B650, B850, X570, X670, X870, A520, A620) use NCT6687/NCT6683.
        if re.search(r"\b[ABX][5678]\d0\b", board) or any(
            tag in board for tag in ("B550", "B650", "B850", "X570", "X670", "X870")
        ):
            return "nct6683", INTREE
        return "nct6775", INTREE
    if "asus" in vendor or "asrock" in vendor:
        return "nct6775", INTREE
    return "", ""


def _default_install_script() -> Path | None:
    for candidate in (Path(__file__).resolve().parents[3] / "install.sh", Path("/usr/lib/zenwatt/install.sh")):
        if candidate.is_file():
            return candidate
    return None


def diagnose(root: Path = Path("/"), install_script: Path | None = None) -> DriverDiagnosis:
    """Inspect the motherboard, hwmon sensors, and loaded modules."""
    vendor, name = read_board(root)
    driver, kind = recommended_driver(vendor, name)
    modules = loaded_modules(root)
    loaded = bool(driver) and driver.replace("-", "_") in modules
    has_fans = has_board_fan_sensors(root)
    script = install_script if install_script is not None else _default_install_script()
    return DriverDiagnosis(
        board_vendor=vendor,
        board_name=name,
        driver=driver,
        kind=kind,
        loaded=loaded,
        has_board_fans=has_fans,
        install_script=script,
    )
