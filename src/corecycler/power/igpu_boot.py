"""Re-apply the iGPU clock cap at boot, after sleep and when it drifts (systemd, root only).

The cap held is the target: at boot the boot profile's cap (MAX_MHZ in the
conf); once a profile is applied, that profile's iGPU cap, kept in
/run/corecycler/igpu-target until the next reboot (a whole number of MHz or
"auto"). The target is written by the hardware helper without a password
(``zenwatt-hw igpu-target``), which takes only a number in range or a fixed
word; the root script checks it again and ignores anything else. Try now
pauses the periodic re-check (/run/corecycler/igpu-check-paused) until the
next Apply.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import NamedTuple

from corecycler.access import zenwatt_helper as templates
from corecycler.systemd_files import MARKER as MARKER  # re-exported
from corecycler.systemd_files import SystemdManaged

log = logging.getLogger(__name__)

_SCRIPT = templates.IGPU_SCRIPT
_CONF = templates.IGPU_CONF
_UNIT_DIR = templates.UNIT_DIR
_SVC = templates.IGPU_UNIT
_RESUME = templates.IGPU_RESUME_UNIT
_CHECK_SVC = templates.IGPU_CHECK_UNIT
_TIMER = templates.IGPU_TIMER
_TARGET = templates.IGPU_TARGET
_PAUSE = templates.IGPU_PAUSE
MIN_MHZ, MAX_MHZ, MAX_CHECK_MIN = templates.IGPU_MHZ_MIN, templates.IGPU_MHZ_MAX, templates.MINUTES_MAX

# The root-run files are built by the root helper's templates (the app never
# sends file text); the same templates are used here when running as root.
APPLY_SCRIPT = templates.IGPU_APPLY_SCRIPT
SERVICE = templates.IGPU_SERVICE
RESUME_SERVICE = templates.IGPU_RESUME_SERVICE
CHECK_SERVICE = templates.IGPU_CHECK_SERVICE
timer_unit = templates.igpu_timer_text

# Tests point this at a temp dir (conftest).
ROOT = Path("/")
HELPER_TOO_OLD = "update hardware access so the iGPU re-check can follow applied profiles"
OWN_GRAPHICS_ONLY = 7  # the first helper version whose boot script never takes a separate graphics card
WRONG_CARD = (
    "Not set: the installed hardware access helper is an older version, which can limit a separate graphics card "
    "at boot instead of the processor's graphics. Install the hardware access update first."
)
UNKNOWN_CARD = (
    "Not set: ZenWatt cannot tell which version of the hardware access helper is installed. An older one can limit a "
    "separate graphics card at boot instead of the processor's graphics. Install the hardware access update first."
)
INCOMPLETE = "Not set: the hardware access setup is not complete. Set it up again first."
CARD_REFUSALS = (WRONG_CARD, UNKNOWN_CARD, INCOMPLETE)  # all solved in the Hardware access window
_TARGET_LINE = re.compile(r"^TARGET=(auto|[1-9][0-9]{0,4})$", re.M)


class BootStatus(NamedTuple):
    enabled: bool
    mhz: int | None  # the boot profile's cap (the conf)
    check_minutes: int = 5
    follow: int | str | None = None  # the applied profile's cap this boot: MHz or "auto"; None: none
    paused: bool = False  # Try now paused the periodic re-check

    @property
    def auto(self) -> bool:
        """The re-check holds the iGPU clock at automatic."""
        return self.follow == "auto"

    @property
    def target(self) -> int | None:
        """The MHz the re-check holds (None: automatic, or no cap)."""
        if self.follow == "auto":
            return None
        return self.follow if isinstance(self.follow, int) else self.mhz


class IgpuBoot(SystemdManaged):
    def __init__(self, root: Path | None = None, *args, **kwargs) -> None:
        super().__init__(root if root is not None else ROOT, *args, **kwargs)

    def _p(self, rel: str) -> Path:
        return self._root / rel

    def _unit_p(self, name: str) -> Path:
        return self._p(f"{_UNIT_DIR}/{name}")

    def _all_paths(self) -> list[Path]:
        return [
            self._p(_CONF),
            self._p(_SCRIPT),
            *(self._unit_p(n) for n in (_SVC, _RESUME, _CHECK_SVC, _TIMER)),
        ]

    def status(self) -> BootStatus:
        conf = self._p(_CONF)
        if not self._ours(conf):
            return BootStatus(False, None, 5)
        try:
            text = conf.read_text()
        except OSError:
            return BootStatus(False, None, 5)
        m = re.search(r"^MAX_MHZ=(\d+)$", text, re.M)
        c = re.search(r"^CHECK_MINUTES=(\d+)$", text, re.M)
        mhz = int(m.group(1)) if m else None
        mins = int(c.group(1)) if c else 0
        ok, _ = self._systemctl("is-enabled", _SVC)
        return BootStatus(ok and mhz is not None, mhz, mins, self._follow(), self._ours(self._p(_PAUSE)))

    def _follow(self) -> int | str | None:
        """The applied profile's cap from the run file; anything invalid is ignored (and logged)."""
        path = self._p(_TARGET)
        if not path.exists() or path.is_symlink() or not self._ours(path):
            return None
        try:
            m = _TARGET_LINE.search(path.read_text())
        except OSError:
            m = None
        if m and m.group(1) == "auto":
            return "auto"
        if m and MIN_MHZ <= int(m.group(1)) <= MAX_MHZ:
            return int(m.group(1))
        log.warning("ignored the iGPU re-check target in %s: not a whole number in %d-%d MHz", path, MIN_MHZ, MAX_MHZ)
        return None

    def _clear_target(self) -> None:
        """The re-check target and pause go with the startup cap (in the batch
        through the helper; an older helper leaves them to the next reboot)."""
        if self._dry:
            return
        if self._via_helper():
            from corecycler.systemd_files import _batch

            if getattr(_batch, "ops", None) is not None:
                self._helper("igpu-target-clear")
            return
        templates.clear_igpu_target(self._root)

    def set_target(self, value: int | str) -> tuple[bool, str]:
        """Point the re-check at ``value`` (MHz or "auto"), or "pause"/"resume"
        it. As a normal user this runs the password-free hardware helper, never
        an admin one."""
        try:
            v = templates.igpu_target_value(str(value))
        except ValueError as e:
            return False, str(e)
        if self._dry:
            log.info("dry-run: iGPU re-check target %s", v)
            return True, f"iGPU re-check target {v}"
        if self._root == Path("/") and os.geteuid() != 0:
            from corecycler import access
            from corecycler.access.setup import run_helper

            if access.use_helper() is None:
                return False, "hardware access is not set up"
            code, out, err = run_helper(["igpu-target", v], self._run, role="hw")
            if code != 0:
                return False, HELPER_TOO_OLD if "not allowed" in err else (err.strip() or f"exit {code}")
            return True, out.strip()
        try:
            return True, templates.set_igpu_target(v, self._root)
        except (OSError, ValueError) as e:
            return False, str(e)

    def card_refusal(self) -> str:
        """Why the installed helper may not write the boot script, or an empty string. An older one's
        takes the first AMD card it finds; one whose version is not known counts as such."""
        if not self._via_helper():
            return ""
        from corecycler import access

        try:
            st = access.detect()
        except Exception as e:
            log.info("hardware access state unreadable: %s", e)
            return UNKNOWN_CARD
        if st.helper_current:
            return ""
        if not st.helper_installed:
            return INCOMPLETE
        if st.installed_version is None:
            return UNKNOWN_CARD
        return WRONG_CARD if st.installed_version < OWN_GRAPHICS_ONLY else ""

    def enable(self, mhz: object, check_minutes: object = 5) -> tuple[bool, str]:
        """Install the startup cap and its re-check: one helper run (one password)."""
        return self._batched(lambda: self._enable(mhz, check_minutes))

    def disable(self) -> tuple[bool, str]:
        """Remove the startup cap, its re-check and target: one helper run (one password)."""
        return self._batched(self._disable)

    def units_on(self) -> list[str]:
        return self._still_on((_SVC, _RESUME, _TIMER), _UNIT_DIR)

    def files_left(self) -> list[Path]:
        return [p for p in self._all_paths() if self._ours(p)]

    def sets(self) -> str:
        """What the units set at boot, in words."""
        mhz = self.status().mhz
        return "the iGPU clock" + (f" ({mhz} MHz)" if mhz else "")

    def _enable(self, mhz: object, check_minutes: object) -> tuple[bool, str]:
        if isinstance(mhz, bool) or not isinstance(mhz, int) or not (MIN_MHZ <= mhz <= MAX_MHZ):
            return False, f"Clock must be a whole number between {MIN_MHZ} and {MAX_MHZ} MHz"
        if (
            isinstance(check_minutes, bool)
            or not isinstance(check_minutes, int)
            or not (0 <= check_minutes <= MAX_CHECK_MIN)
        ):
            return False, f"Check interval must be 0 to {MAX_CHECK_MIN} minutes"
        if refusal := self.card_refusal():
            return False, refusal
        for p in self._all_paths():
            if (p.exists() or p.is_symlink()) and not self._ours(p):
                return False, f"{p} exists and is not managed by ZenWatt; not overwriting"
        try:
            self._install("igpu", str(mhz), str(check_minutes))
        except OSError as e:
            return False, f"Could not write startup files: {e}"
        if check_minutes == 0:
            self._systemctl("disable", "--now", _TIMER)
            self._remove_ours(self._unit_p(_TIMER))
            self._remove_ours(self._unit_p(_CHECK_SVC))
        steps = [("daemon-reload",), ("enable", _SVC, _RESUME)]
        if check_minutes > 0:
            steps.append(("enable", "--now", _TIMER))
        for args in steps:
            ok, err = self._systemctl(*args)
            if not ok:
                return False, f"systemctl {args[0]} failed: {err}"
        return True, f"iGPU clock will be applied at startup: {mhz} MHz"

    def _disable(self) -> tuple[bool, str]:
        problems = []
        self._systemctl("disable", "--now", _TIMER)  # absent when the check was off
        ok, err = self._systemctl("disable", _SVC, _RESUME)
        if not ok:
            problems.append(err)
        try:
            for p in reversed(self._all_paths()):  # the units first: without them the rest sets nothing
                self._remove_ours(p)
            self._clear_target()
        except OSError as e:
            return False, f"Could not remove startup files: {e}"
        ok, err = self._systemctl("daemon-reload")
        if not ok:
            problems.append(err)
        if problems:
            return False, "systemctl reported: " + "; ".join(p for p in problems if p)
        return True, "iGPU clock startup apply turned off"


def follow(igpu_set: bool, mhz: int | None, trying: bool = False, boot: IgpuBoot | None = None) -> str | None:
    """Make the re-check follow a profile that was just applied.

    A cap becomes the target, "Automatic" (``mhz`` None) makes it automatic,
    "Not set" (``igpu_set`` False) leaves it. ``trying`` (Try now) pauses the
    periodic re-check instead, when the tried values set the iGPU clock; the
    next Apply ends the pause. Returns a note when the target could not be
    updated, else None."""
    boot = boot or IgpuBoot()
    st = boot.status()
    if not st.enabled:  # nothing enforces a cap: nothing to follow
        return None
    if trying:
        if not igpu_set or st.paused:
            return None
        value: int | str = "pause"
    elif igpu_set:
        value = "auto" if mhz is None else mhz
    elif st.paused:
        value = "resume"
    else:
        return None
    ok, msg = boot.set_target(value)
    if ok:
        log.info("iGPU re-check: %s", msg)
        return None
    log.warning("iGPU re-check target not updated (%s): %s", value, msg)
    return f"iGPU re-check not updated: {msg}"


def _target_text(boot: BootStatus) -> str:
    return "automatic" if boot.target is None else f"{boot.target} MHz"


def enforced_text(boot: BootStatus | None, live_mhz: int | None = None) -> tuple[str, bool]:
    """(line for the UI, True when the live cap differs and will be put back).

    The cap is enforced by systemd, not by the app: at boot, after sleep and,
    with a check interval, by the check timer whenever the live cap differs
    from the target (the applied profile's cap, else the boot profile's).
    ``live_mhz`` None means the iGPU runs automatic (or is unknown).
    """
    if boot is None or not boot.enabled or boot.mhz is None:
        return "Off: an iGPU clock set here lasts until the PC sleeps or restarts.", False
    when = "at boot and after sleep"
    if boot.check_minutes:
        when = f"at boot, after sleep and every {boot.check_minutes} min"
    head = f"Enforced {when}: {_target_text(boot)} (follows the applied profile)"
    if boot.paused:
        return f"{head}. The re-check is paused until the next Apply.", False
    if live_mhz is not None and live_mhz != boot.target:
        if not boot.check_minutes:  # nothing puts it back before then: not an error
            return f"{head}. The live {live_mhz} MHz holds until the next sleep or reboot.", False
        return f"{head}. The live {live_mhz} MHz will be set back within {boot.check_minutes} min.", True
    return head, False


def enforced_note(boot: BootStatus | None, value: int) -> tuple[str, bool] | None:
    """(hint, True when the re-check will undo ``value``) beside another iGPU
    clock box, or None: no cap installed, nothing set, or ``value`` is the target."""
    if boot is None or not boot.enabled or boot.mhz is None or not value or value == boot.target:
        return None
    if boot.paused:
        return "re-check paused until the next Apply", False
    if not boot.check_minutes:
        return (
            f"startup cap {_target_text(boot)} set at boot and after sleep (re-check off); "
            f"{value} MHz holds until the next sleep or reboot",
            False,
        )
    return f"re-check holds {_target_text(boot)} every {boot.check_minutes} min until a profile sets another", True


def enforced_hint(boot: BootStatus | None, value: int) -> str | None:
    """The text of enforced_note, or None."""
    note = enforced_note(boot, value)
    return note[0] if note else None
