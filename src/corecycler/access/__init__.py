"""Hardware access without running the whole app as root.

A one-time setup (through pkexec) installs root-owned helper programs under
/usr/local/lib/zenwatt, a group ``zenwatt`` with the desktop user in it, a udev
rule and a boot unit that give the group the CPU clock-limit, core and amdgpu
clock files, and polkit rules that let the group run the hardware helper
(zenwatt-hw: allowlisted SMU commands, zensmu writes) without a password.
Without the setup the app runs read-only. Running as root keeps working.
"""

from __future__ import annotations

import contextlib
import grp
import hashlib
import os
import pwd
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from corecycler.access import zenwatt_helper as helper

GROUP = helper.GROUP
HW_PATH = helper.HW_PATH
EXTREME_PATH = helper.EXTREME_PATH
ADMIN_PATH = helper.ADMIN_PATH
HELPER_SOURCE = Path(helper.__file__)
ROLE_PATHS = {"hw": HW_PATH, "extreme": EXTREME_PATH, "admin": ADMIN_PATH}


def helper_bytes() -> bytes:
    """The exact bytes the setup would install as the root helper programs."""
    return HELPER_SOURCE.read_bytes()


def helper_sha256() -> str:
    return hashlib.sha256(helper_bytes()).hexdigest()


def _trusted(path: Path, owner: int, want_dir: bool) -> bool:
    """Owned by ``owner`` (root), the right type, not writable by group/others."""
    try:
        st = path.lstat()
    except OSError:
        return False
    kind_ok = stat.S_ISDIR(st.st_mode) if want_dir else stat.S_ISREG(st.st_mode)
    return kind_ok and st.st_uid == owner and not st.st_mode & 0o022


def installed_helper(root: Path = Path("/"), owner: int = 0) -> Path | None:
    """The installed hardware helper when it is safe to run (root-owned, all
    three programs present). Returns the zenwatt-hw path."""
    lib = root / helper.LIB_DIR
    if not _trusted(lib, owner, want_dir=True):
        return None
    for name, role in helper.PROGRAMS.items():
        if not _trusted(lib / name, owner, want_dir=False):
            return None
        try:
            if helper.role_line(role) not in (lib / name).read_bytes():
                return None  # a copy without its own role baked in
        except OSError:
            return None
    return lib / "zenwatt-hw"


def setup_files_present(root: Path = Path("/")) -> bool:
    """False when a rule or unit of the setup is missing (it stopped halfway).
    One in a folder this user cannot look into counts as present."""
    for rel in helper.SETUP_FILES:
        try:
            (root / rel).lstat()
        except FileNotFoundError:
            return False
        except OSError:
            continue
    return True


def source_protected() -> bool:
    """Only root can change the helper this app would install (a packaged install)."""
    return helper.path_trusted(HELPER_SOURCE)


def installed_sha256(root: Path = Path("/")) -> str | None:
    """Checksum of the installed helper with its role line undone, to compare
    with this app's copy."""
    try:
        data = (root / helper.LIB_DIR / "zenwatt-hw").read_bytes()
    except OSError:
        return None
    return hashlib.sha256(helper.unbake_role(data)).hexdigest()


def installed_version(root: Path = Path("/")) -> int | None:
    """The version number of the installed helper, read from it without running it."""
    try:
        found = re.search(rb"^HELPER_VERSION = (\d+)$", (root / helper.LIB_DIR / "zenwatt-hw").read_bytes(), re.M)
    except OSError:
        return None
    return int(found[1]) if found else None


def _writable(paths: list[Path]) -> bool:
    return bool(paths) and all(os.access(p, os.W_OK) for p in paths)


@dataclass(frozen=True, slots=True)
class AccessState:
    """What the app may do right now, and what the setup would change."""

    is_root: bool
    helper_installed: bool  # root-owned helper programs and the setup's rules present
    helper_current: bool  # and byte-identical to this app's copy
    group_exists: bool
    user_listed: bool  # user is a member in the group database
    process_in_group: bool  # this process already carries the group
    smu_present: bool
    cpufreq_writable: bool
    msr_readable: bool
    installed_version: int | None = None  # of the helper; None: none installed, or it does not say

    @property
    def ready(self) -> bool:
        """Privileged actions can run: root, or setup done and in effect.
        An older installed helper still counts: updating is never forced."""
        return self.is_root or (self.helper_installed and self.process_in_group)

    @property
    def setup_done(self) -> bool:
        return self.helper_installed and self.user_listed

    @property
    def update_available(self) -> bool:
        """This app carries a different helper. Only offered, never pushed: the
        app's copy comes from a user-writable folder."""
        return self.helper_installed and not self.helper_current

    @property
    def installed_newer(self) -> bool:
        """This is an older ZenWatt than the one that set up the access. Its helper is not
        offered over the newer one: that would undo later protections, and leave boot
        services behind that only the newer one removes."""
        return self.update_available and (self.installed_version or 0) > helper.HELPER_VERSION

    @property
    def update_text(self) -> str:
        """Another copy is only called an update where nobody but root could have changed it."""
        if self.installed_newer:
            return "the installed helper is newer than this ZenWatt"
        return "helper update available" if source_protected() else "another helper version is installed"

    @property
    def needs_restart(self) -> bool:
        """Setup is done, but this login session predates the group."""
        return not self.is_root and self.setup_done and not self.process_in_group

    @property
    def summary(self) -> str:
        if self.is_root:
            return "Running as root: full hardware access"
        if self.ready:
            extra = f" ({self.update_text})" if self.update_available else ""
            return f"Hardware access set up (group zenwatt){extra}"
        if self.needs_restart:
            return "Read-only until ZenWatt restarts (new group zenwatt)"
        return "Read-only mode: hardware access is not set up"

    def capability_lines(self) -> list[str]:
        def mark(ok: bool) -> str:
            return "yes" if ok else "no"

        return [
            f"Curve Optimizer and SMU writes (allowlisted helper): {mark(self.ready and self.smu_present)}",
            f"CPU clock limit (cpufreq): {mark(self.is_root or self.cpufreq_writable)}",
            f"Package energy counter (RAPL): {mark(self.is_root)}",
            f"MSR (clock stretch, per-core power): {mark(self.msr_readable)}",
        ]


def current_user() -> str:
    from corecycler.config.paths import invoking_uid

    try:
        return pwd.getpwuid(invoking_uid()).pw_name
    except KeyError:
        return ""


def detect(
    root: Path = Path("/"),
    *,
    euid: int | None = None,
    groups: list[int] | None = None,
    user: str | None = None,
    owner: int = 0,
    expected_sha: str | None = None,
) -> AccessState:
    """Probe what works now. Cheap: stat/access calls only, no subprocesses."""
    euid = os.geteuid() if euid is None else euid
    groups = os.getgroups() + [os.getegid()] if groups is None else groups
    user = current_user() if user is None else user
    inst = installed_helper(root, owner) if setup_files_present(root) else None
    current = inst is not None and installed_sha256(root) == (expected_sha or helper_sha256())
    try:
        g = grp.getgrnam(GROUP)
        group_exists, listed, in_group = True, user in g.gr_mem, g.gr_gid in groups
    except KeyError:
        group_exists, listed, in_group = False, False, False
    cpufreq = sorted(root.glob("sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_max_freq"))
    msr_ok = False
    with contextlib.suppress(OSError):  # unreadable MSR: msr_ok stays False
        os.close(os.open(root / "dev/cpu/0/msr", os.O_RDONLY))
        msr_ok = True
    return AccessState(
        is_root=euid == 0,
        helper_installed=inst is not None,
        helper_current=current,
        group_exists=group_exists,
        user_listed=listed,
        process_in_group=in_group,
        smu_present=(root / helper.SMU / "smu_args").exists(),
        cpufreq_writable=_writable(cpufreq),
        msr_readable=msr_ok,
        installed_version=installed_version(root) if inst is not None else None,
    )


def in_group() -> bool:
    """This process may run the hardware helper without a password prompt."""
    try:
        return grp.getgrnam(GROUP).gr_gid in (*os.getgroups(), os.getegid())
    except KeyError:
        return False


def use_helper(root: Path = Path("/")) -> Path | None:
    """The hardware helper to route root-only commands through, or None (root,
    or no setup)."""
    if os.geteuid() == 0:
        return None
    return installed_helper(root)
