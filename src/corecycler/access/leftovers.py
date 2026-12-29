"""What stays set on this PC after ZenWatt's hardware access is removed, in plain words.

Only the standard library: ``install.sh uninstall`` also runs this file on its
own, when ZenWatt's Python no longer works. It reads and changes nothing."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

ZENSMU_UNITS = ("zensmu-apply.service", "zensmu-enforce.service")
LIVE = (
    "Voltage, power, clock and core settings that are in force now stay until the PC restarts "
    "(sleep resets most of them, not cores that are switched off)."
)


def unit_on(unit: str, run: Callable[..., subprocess.CompletedProcess]) -> bool | None:
    """Whether systemd starts ``unit`` by itself; None when it cannot be asked."""
    try:
        env = {**os.environ, "LC_ALL": "C"}  # its words are compared below
        proc = run(["systemctl", "is-enabled", unit], capture_output=True, text=True, timeout=10, check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    state = (proc.stdout or "").strip()
    if not state and "No such file" not in (proc.stderr or ""):
        return None
    return state in ("enabled", "enabled-runtime")


def lines(
    run: Callable[..., subprocess.CompletedProcess] | None = None, which: Callable[[str], str | None] | None = None
) -> list[str]:
    run, which = run or subprocess.run, which or shutil.which
    out = [LIVE]
    units = [u for u in ZENSMU_UNITS if unit_on(u, run)]
    if units:
        out.append(
            "ZenSMU is a separate program and still sets its saved voltage, power and clock settings at every "
            "start. ZenWatt's own limits no longer go with them. If you want to stop that: "
            f"sudo systemctl disable {' '.join(units)}"
        )
    if unit_on("lactd.service", run):
        out.append(
            "LACT still sets the graphics card settings you kept, after every start. They can be changed in LACT."
        )
    if unit_on("coolercontrold.service", run):
        out.append(
            "CoolerControl still sets the fan speeds you applied, after every start. "
            "They can be changed in CoolerControl."
        )
    if which("powerprofilesctl"):
        out.append("The desktop's power mode stays as it was last set.")
    return out


if __name__ == "__main__":
    print("\n".join(lines()))
