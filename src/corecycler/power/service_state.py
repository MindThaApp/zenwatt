"""What the CoolerControl and LACT pages both need to know about a service behind them. Only looks, changes nothing."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

OLDER, TESTED, NEWER, UNKNOWN = "older", "tested", "newer", "unknown"


def install_script() -> Path | None:
    """Path to install.sh in a source checkout or the .deb install directory, or None."""
    for candidate in (Path(__file__).resolve().parents[3] / "install.sh", Path("/usr/lib/zenwatt/install.sh")):
        if candidate.is_file():
            return candidate
    return None


def install_command(step: str) -> str:
    """The step of install.sh that adds a service, or an empty string outside a source/deb install."""
    script = install_script()
    return f"{shlex.quote(str(script))} {step}" if script is not None else ""


def compare(version: object, tested: tuple[int, int]) -> str:
    """How *version* stands to the *tested* one, by its first two numbers: the third only brings fixes."""
    found = re.match(r"v?(\d+)\.(\d+)(?!\d)", version.strip()) if isinstance(version, str) else None
    if found is None:
        return UNKNOWN
    here = int(found[1]), int(found[2])
    return OLDER if here < tested else NEWER if here > tested else TESTED


def fancontrol_runs(root: Path = Path("/")) -> bool:
    """The fancontrol service of lm-sensors is on: systemd keeps this folder only while it runs."""
    return (root / "sys/fs/cgroup/system.slice/fancontrol.service").is_dir()


FANCONTROL = (
    "The fancontrol service is running too and may set the same fans. Use only one of the two. "
    "To stop fancontrol: sudo systemctl disable --now fancontrol"
)
