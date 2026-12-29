"""What ZenWatt says after it uninstalled its own .deb package (install.sh words its own uninstall)."""

from __future__ import annotations

import os

DONE = "ZenWatt is uninstalled. You do not need to do anything else."
_PROGRAMS = (
    ("CoolerControl", "/usr/bin/coolercontrold", "set your fans to automatic in it", "coolercontrold"),
    ("LACT", "/usr/bin/lact", "set the graphics card to its defaults in it", "lact"),
)


def after_package(leftovers: list[str], there=os.path.exists) -> str:
    """Done first, then what stays, then what can be removed as well, clearly as a choice."""
    stays, extra = ["Your ZenWatt settings.", *leftovers], []
    for name, program, first, package in _PROGRAMS:
        if there(program):
            if name == "CoolerControl" and there("/usr/bin/coolercontrol"):
                package = f"coolercontrol {package}"
            stays.append(f"{name}, with the settings saved in it.")
            extra += [f"- {name} (before removing {name}, {first}):", f"    sudo apt remove {package}"]
    parts = [DONE, "What stays on this PC:\n" + "\n".join(f"- {line}" for line in stays)]
    if extra:
        parts.append("Optional, only if you want to remove these too:\n" + "\n".join(extra))
    return "\n\n".join(parts)
