"""Filesystem identity for persistent state — always the INVOKING user.

Under ``sudo corecycler``, ``Path.home()`` is ``/root``, which silently splits
the history database and settings into a second root-owned tree (sudo and
non-sudo runs then see different data). All persistent app state resolves
through :func:`user_home`, and :func:`fix_sudo_ownership` hands root-created
files back to the user so a later non-sudo run can still write them.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import stat
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

# The background service runs as root with no SUDO_USER; it names the user whose
# data it works on here, so it shares the GUI's database, settings and logs.
OWNER_ENV = "CORECYCLER_USER"
ROOT_UID = 0


def _service_owner():
    """passwd entry named by CORECYCLER_USER, only for root without SUDO_USER."""
    if os.environ.get("SUDO_USER"):
        return None
    name = os.environ.get(OWNER_ENV, "").strip()
    if not name or name == "root":
        return None
    import pwd

    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def user_home() -> Path:
    """Home directory of the invoking user — SUDO_USER-aware under sudo."""
    if os.geteuid() == 0:
        sudo_user = os.environ.get("SUDO_USER")
        if sudo_user and sudo_user != "root":
            import pwd

            with contextlib.suppress(KeyError):
                return Path(pwd.getpwnam(sudo_user).pw_dir)
        owner = _service_owner()
        if owner is not None:
            return Path(owner.pw_dir)
    return Path.home()


def monitor_config_dir() -> Path:
    """Settings of the Monitor tab (``~/.config/corecycler/monitor``)."""
    return user_home() / ".config" / "corecycler" / "monitor"


def monitor_data_dir() -> Path:
    """Recorded sensor history of the Monitor tab (``~/.local/share/corecycler/monitor``)."""
    return user_home() / ".local" / "share" / "corecycler" / "monitor"


def unique_file(path: Path) -> Path:
    """``path`` if nothing is there, else ``name (2).ext``, ``name (3).ext``... so an export never overwrites a file."""
    if not path.exists():
        return path
    n = 2
    while (candidate := path.with_name(f"{path.stem} ({n}){path.suffix}")).exists():
        n += 1
    return candidate


def atomic_write(path: Path, content: str) -> None:
    """Write via a new temp file + rename. As root for another user the write
    has that user's own rights (as_user), so a link they placed leads nowhere new."""
    hand_back_tree(path)
    with as_user():
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                os.fchmod(f.fileno(), 0o644)
                f.write(content)
                f.flush()
                os.fsync(f.fileno())  # else a crash right after can leave an empty file
            os.replace(name, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(name)  # only the temp file made above
            raise


def invoking_uid() -> int:
    """Uid of the user who started the run — SUDO_UID-aware under sudo."""
    if os.geteuid() == 0:
        sudo_uid = os.environ.get("SUDO_UID", "")
        if sudo_uid.isdigit():
            return int(sudo_uid)
        owner = _service_owner()
        if owner is not None:
            return owner.pw_uid
    return os.geteuid()


def resolve_work_dir(configured: str = "") -> Path:
    """The stress work root: configured path, else a per-user default.

    The default is never a shared world-writable location — a root-owned
    /tmp/corecycler left by one sudo run made every later plain run unable to
    write its backend config. The runtime directory is used only when it belongs
    to the INVOKING user, like every other path here: under sudo it is root's
    own private one, which is Qt's to keep its runtime files in, not a work root
    the user could reach afterwards."""
    if configured:
        return Path(configured)
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime:
        root = Path(runtime)
        with contextlib.suppress(OSError):
            if root.is_dir() and root.stat().st_uid == invoking_uid():
                return root / "corecycler" / "work"
    return user_home() / ".cache" / "corecycler" / "work"


def ensure_work_dir(configured: str = "") -> Path:
    work = resolve_work_dir(configured)
    mkdir_for_user(work)
    return work


def _user_ids() -> tuple[int, int] | None:
    """(uid, gid) of the user root is working for; None when not root, or root for itself."""
    if os.geteuid() != 0:
        return None
    uid = os.environ.get("SUDO_UID", "")
    gid = os.environ.get("SUDO_GID", "")
    if uid.isdigit() and gid.isdigit():
        return int(uid), int(gid)
    owner = _service_owner()
    return None if owner is None else (owner.pw_uid, owner.pw_gid)


_SETGROUPS = {"x86_64": 116, "aarch64": 159}  # the system call itself: libc's version changes every thread


def _set_groups(groups: list[int]) -> None:
    """Set this thread's extra groups (root's own would still open what group root may write)."""
    number = _SETGROUPS.get(os.uname().machine)
    ids = (ctypes.c_uint * len(groups))(*groups)
    if number is None or ctypes.CDLL(None).syscall(number, len(groups), ids) != 0:
        raise PermissionError("cannot write files as the desktop user")


def _set_fs_ids(uid: int, gid: int) -> tuple[int, int]:
    """Set this thread's file-access user and group; returns the ones before.
    Other threads, and hardware writes on them, keep their rights."""
    libc = ctypes.CDLL(None)
    ask = ctypes.c_uint(0xFFFFFFFF)  # not a valid id: only reports the current one
    before = libc.setfsuid(ask), libc.setfsgid(ask)
    libc.setfsgid(ctypes.c_uint(gid))
    libc.setfsuid(ctypes.c_uint(uid))
    if (libc.setfsuid(ask), libc.setfsgid(ask)) != (uid, gid):
        libc.setfsuid(ctypes.c_uint(before[0]))
        libc.setfsgid(ctypes.c_uint(before[1]))
        raise PermissionError("cannot write files as the desktop user")
    return before


@contextlib.contextmanager
def as_user() -> Iterator[None]:
    """Inside this block, root opens and creates files with the invoking user's
    rights, and they belong to that user. Does nothing for a normal run."""
    ids = _user_ids()
    if ids is None:
        yield
        return
    groups = os.getgroups()
    _set_groups([ids[1]])
    try:
        before = _set_fs_ids(*ids)
        try:
            yield
        finally:
            _set_fs_ids(*before)
    finally:
        _set_groups(groups)


def fix_sudo_ownership(*paths: Path) -> None:
    """Hand root-created state files/dirs back to the invoking user.

    No-op unless running as root under sudo (or as the background service,
    which names its user in CORECYCLER_USER). Only a plain file or folder that
    belongs to root and sits in a folder of that user is handed over: never a
    link, a hard-linked file, or anything in a system folder. Never raises:
    ownership repair must not break the write that just succeeded.
    """
    ids = _user_ids()
    if ids is None:
        return
    for p in paths:
        with contextlib.suppress(OSError):
            folder = os.open(p.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                if os.fstat(folder).st_uid != ids[0]:
                    continue
                st = os.stat(p.name, dir_fd=folder, follow_symlinks=False)
                plain = stat.S_ISDIR(st.st_mode) or (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
                if plain and st.st_uid == ROOT_UID:
                    os.chown(p.name, *ids, dir_fd=folder, follow_symlinks=False)
            finally:
                os.close(folder)


def hand_back_tree(path: Path) -> None:
    """fix_sudo_ownership for ``path`` and every folder above it inside the user's home."""
    if _user_ids() is None:
        return
    home = user_home()
    fix_sudo_ownership(*(p for p in reversed(path.parents) if home in p.parents), path)


def in_users_hands(path: Path) -> bool:
    """Whether ``path`` lies in the user's home or in another folder of theirs, as
    written: a link on the way is theirs too, wherever it leads."""
    if user_home() in path.parents:
        return True
    ids = _user_ids()
    if ids is None:
        return False
    for folder in path.parents:
        with contextlib.suppress(OSError):
            if folder.lstat().st_uid == ids[0]:
                return True
    return False


def rights_for(path: Path) -> contextlib.AbstractContextManager[None]:
    """The user's own rights for work on ``path`` where they can change the way
    there, so a link they placed leads nowhere new; else no change."""
    return as_user() if in_users_hands(Path(path)) else contextlib.nullcontext()


def mkdir_for_user(path: Path) -> None:
    """``mkdir -p`` whose new folders belong to the invoking user, also under sudo.
    Where that user can change the way there, it has only their rights, so a link
    they placed leads nowhere new. Raises OSError like ``Path.mkdir``."""
    if in_users_hands(Path(path)):
        hand_back_tree(Path(path))
        with as_user():
            Path(path).mkdir(parents=True, exist_ok=True)
        return
    created = []
    p = Path(path)
    while not p.exists() and p != p.parent:
        created.append(p)
        p = p.parent
    Path(path).mkdir(parents=True, exist_ok=True)
    fix_sudo_ownership(*reversed(created))
