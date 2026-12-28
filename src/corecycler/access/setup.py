"""Run the one-time setup, its undo, and the root helper programs, through pkexec.

The setup never runs code from the app's own folder as root: that folder is
user-writable (a venv, an unpacked folder, an AppImage mount). Instead the
helper's bytes are staged in a private temp dir, and a short bootstrap run by
the system Python (isolated mode) reads them ONCE, checks their SHA-256
against the value shown to the user, copies them to /usr/local/lib/zenwatt as
three root-owned 0755 programs, and only then runs the installed admin copy.

The SHA-256 comes from the same user-writable folder, so it proves only that
what is installed is what was shown: a copy that changed since is refused. Installing or updating happens only on an
explicit click; packaged installs (deb, AUR) are the trusted source.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from corecycler import access

log = logging.getLogger(__name__)

SYSTEM_PYTHON = "/usr/bin/python3"
PKEXEC_TIMEOUT_S = 600  # the user may take a while to type the password
HELPER_TIMEOUT_S = 60

# pkexec exit codes when no command ran.
_PKEXEC_DISMISSED = 126
_PKEXEC_NOT_AUTHORIZED = 127

Run = Callable[..., subprocess.CompletedProcess]

BOOTSTRAP = """\
import hashlib, os, stat, sys
if len(sys.argv) != 3:
    sys.exit("zenwatt: bad arguments; nothing installed")
want, src = sys.argv[1], sys.argv[2]
fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
with os.fdopen(fd, "rb") as f:
    data = f.read(1 << 20)
if hashlib.sha256(data).hexdigest() != want:
    sys.exit("zenwatt: helper checksum mismatch; nothing installed")
os.chdir("/")
d = "/usr/local/lib/zenwatt"
os.makedirs(d, mode=0o755, exist_ok=True)
st = os.lstat(d)
if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
    sys.exit("zenwatt: " + d + " is not a root-owned directory; nothing installed")
none = b"ROLE: str | None = None  # zenwatt-role\\n"
if data.count(none) != 1:
    sys.exit("zenwatt: helper has no role line; nothing installed")
roles = {"zenwatt-hw": "hw", "zenwatt-extreme": "extreme", "zenwatt-admin": "admin"}
names = tuple(roles)
for name in names:
    dest = d + "/" + name
    if os.path.lexists(dest):
        st = os.lstat(dest)
        with open(dest, "rb") as f:
            ours = stat.S_ISREG(st.st_mode) and b"Managed by zenwatt-helper" in f.read(1 << 20)
        if not ours:
            sys.exit("zenwatt: " + dest + " exists and was not installed by ZenWatt; nothing installed")
for name in names:
    dest = d + "/" + name
    tmp = d + "/." + name + ".new"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755)
    body = data.replace(none, ('ROLE: str | None = "%s"  # zenwatt-role\\n' % roles[name]).encode(), 1)
    with os.fdopen(fd, "wb") as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o755)
    os.replace(tmp, dest)
admin = d + "/zenwatt-admin"
os.execv(admin, [admin, "install"])
"""


UNPROTECTED_NOTE = (
    "Any program running as you can change this file. Continue only if you installed or updated ZenWatt yourself."
)


def setup_argv(src: Path, sha: str, as_root: bool = False) -> list[str]:
    head = [] if as_root else ["pkexec"]
    return [*head, SYSTEM_PYTHON, "-I", "-S", "-c", BOOTSTRAP, sha, str(src)]


def helper_argv(role: str, *args: str) -> list[str]:
    """pkexec + the root helper program for ``role`` (hw, extreme, admin)."""
    return ["pkexec", access.ROLE_PATHS[role], *args]


NOT_AUTHORIZED = "Not authorized (the password prompt was cancelled or refused). Nothing was changed."

NO_ANSWER = "The password was not given in time, or the step took too long."


def refused(code: int, err: str) -> bool:
    """pkexec itself ended without running the program: dismissed, or not authorized."""
    ours = not err.strip() or "as another user" in err or "ot authorized" in err or "dismissed" in err
    return code in (_PKEXEC_DISMISSED, _PKEXEC_NOT_AUTHORIZED) and ours


def _result(proc: subprocess.CompletedProcess, done: str) -> tuple[bool, str]:
    if proc.returncode == 0:
        return True, (proc.stdout or "").strip() or done
    if proc.returncode in (_PKEXEC_DISMISSED, _PKEXEC_NOT_AUTHORIZED):
        return False, NOT_AUTHORIZED
    return False, (proc.stderr or proc.stdout or "").strip() or f"failed with code {proc.returncode}"


def missing_tools(which: Callable[[str], str | None] = shutil.which) -> list[str]:
    out = [] if which("pkexec") or os.geteuid() == 0 else ["pkexec (polkit)"]
    if not Path(SYSTEM_PYTHON).is_file():
        out.append(SYSTEM_PYTHON)
    return out


def source_description() -> tuple[str, str]:
    """(source path, SHA-256) of the helper this app would install: shown before installing."""
    return str(access.HELPER_SOURCE), access.helper_sha256()


def run_setup(
    run: Run | None = None,
    which: Callable[[str], str | None] = shutil.which,
    expected_sha: str | None = None,
) -> tuple[bool, str]:
    """Install or update the helper and the access rules. Asks for the admin
    password once (as root: no prompt; the caller is the invoking user).
    ``expected_sha``: the checksum the user was shown; any other copy is refused."""
    run = run or subprocess.run
    missing = missing_tools(which)
    if missing:
        return False, "Cannot set up hardware access: missing " + ", ".join(missing)
    data = access.helper_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if expected_sha is not None and sha != expected_sha:
        return False, (
            "The helper file changed after its checksum was shown. Nothing was installed. If you did not just "
            "update ZenWatt, another program changed it."
        )
    as_root = os.geteuid() == 0
    env = None
    if as_root:
        from corecycler.config.paths import invoking_uid

        uid = invoking_uid()
        if uid == 0:
            return False, "Run the setup from your desktop user (or with sudo), not as plain root"
        env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "PKEXEC_UID": str(uid)}
    stage = Path(tempfile.mkdtemp(prefix="zenwatt-setup-"))  # 0700, ours
    src = stage / "zenwatt-helper"
    try:
        with open(src, "xb") as f:
            f.write(data)
        try:
            proc = run(
                setup_argv(src, sha, as_root),
                capture_output=True,
                text=True,
                timeout=PKEXEC_TIMEOUT_S,
                check=False,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"pkexec failed: {e}"
        return _result(proc, "Hardware access set up")
    finally:
        src.unlink(missing_ok=True)
        stage.rmdir()


def _boot_service_removal(root: Path) -> list[list[str]]:
    """Admin commands for an older installed helper, whose own undo leaves the boot services behind."""
    helper = access.helper
    units = [u for u in helper.APP_UNITS if helper._app_file_ours(root / helper.UNIT_DIR / u)]
    files = [f"{helper.UNIT_DIR}/{u}" for u in units] + [f for f in helper.APP_FILES if helper._app_file_ours(root / f)]
    ops = [["systemctl", "disable", "--now", u] for u in units] + [["system-remove", f] for f in files]
    return [*ops, ["igpu-target-clear"]] if ops else []


def _remove_boot_services(ops: list[list[str]], run: Run) -> str | None:
    """The reason when it failed. The first helpers have no batch: they get one command at a time."""
    batch = "".join(json.dumps(op) + "\n" for op in ops)
    code, _, err = run_helper(["batch"], run, timeout=PKEXEC_TIMEOUT_S, role="admin", stdin=batch)
    if code != 0 and "not allowed in a batch: igpu-target-clear" in err:  # nothing ran; it never wrote that either
        batch = "".join(json.dumps(op) + "\n" for op in ops[:-1])
        code, _, err = run_helper(["batch"], run, timeout=PKEXEC_TIMEOUT_S, role="admin", stdin=batch)
    if code != 0 and "not allowed for admin: batch" in err:
        for op in ops[:-1]:  # they never wrote what igpu-target-clear removes
            code, _, err = run_helper(op, run, timeout=PKEXEC_TIMEOUT_S, role="admin")
            if code != 0:
                break
    return None if code == 0 else err.strip() or str(code)


def run_uninstall(run: Run | None = None, root: Path = Path("/")) -> tuple[bool, str]:
    """Undo the setup: boot services, rules, polkit rules, group membership, helper."""
    run = run or subprocess.run
    if access.installed_helper() is None:
        return False, "Hardware access is not set up (no helper installed)"
    if access.installed_sha256() != access.helper_sha256() and (ops := _boot_service_removal(root)):
        if error := _remove_boot_services(ops, run):
            return False, f"The boot services could not be removed, so nothing else was: {error}"
    try:
        proc = run(
            helper_argv("admin", "uninstall"), capture_output=True, text=True, timeout=PKEXEC_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"pkexec failed: {e}"
    return _result(proc, "Hardware access removed")


def run_helper(
    args: list[str],
    run: Run | None = None,
    timeout: int = HELPER_TIMEOUT_S,
    role: str = "hw",
    stdin: str | None = None,
) -> tuple[int, str, str]:
    """Run one helper command; (code, stdout, stderr). Never raises."""
    run = run or subprocess.run
    kw = {"input": stdin} if stdin is not None else {}
    try:
        proc = run(helper_argv(role, *args), capture_output=True, text=True, timeout=timeout, check=False, **kw)
    except (OSError, subprocess.SubprocessError) as e:
        return 1, "", f"pkexec failed: {e}"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def repair_perms(run: Run | None = None) -> bool:
    """Re-apply the file permissions (no password for group members)."""
    code, _, err = run_helper(["perms"], run)
    if code != 0:
        log.info("zenwatt-hw perms failed: %s", err.strip())
    return code == 0


def can_switch_group() -> bool:
    """True when ``sg`` exists, so a restart can pick up the new group without a new login."""
    return shutil.which("sg") is not None


def restart_argv() -> list[str]:
    """Relaunch this app with group zenwatt active (sg); a plain relaunch when sg is missing."""
    appimage = os.environ.get("APPIMAGE")
    cmd = [appimage, *sys.argv[1:]] if appimage else list(sys.orig_argv)
    if not can_switch_group():
        return cmd
    return ["sg", access.GROUP, "-c", shlex.join(cmd)]


LAUNCHER_TEMPLATE = """\
#!/bin/bash
# Launch ZenWatt as the desktop user, without sudo.
# Hardware access comes from the one-time setup inside the app (group zenwatt);
# without it the app opens read-only. No password is asked at startup.
APP={app}
PY={python}
# The setup added you to group zenwatt but this login predates it: use sg once
# (some distros ship no sg; then the group applies from the next login).
if [ -z "${{ZENWATT_SG:-}}" ] && command -v sg >/dev/null && ! id -nG | tr ' ' '\\n' | grep -qx zenwatt \\
   && getent group zenwatt | cut -d: -f4 | tr ',' '\\n' | grep -qx "$(id -un)"; then
  export ZENWATT_SG=1
  exec sg zenwatt -c "$(printf '%q ' "$0" "$@")"
fi
cd "$APP" && exec env {env}PYTHONPATH="$APP/src" "$PY" src/corecycler/main.py "$@"
"""


def launcher_script(app_dir: str, python: str, env: dict[str, str] | None = None) -> str:
    """A no-sudo launcher. Paths may use $HOME; they are double-quoted, not expanded here."""

    def q(v: str) -> str:
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`") + '"'

    env_text = "".join(f"{k}={q(v)} " for k, v in (env or {}).items() if k.isidentifier())
    return LAUNCHER_TEMPLATE.format(app=q(app_dir), python=q(python), env=env_text)
