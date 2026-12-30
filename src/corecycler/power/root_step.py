"""Runs one step of install.sh as root, for every page that sets something up.

The checkout can be changed by any program running as the user, so root never runs the file in it. The text of the
installer is taken before the password window opens: as it was when ZenWatt started, or out of the release that is
being installed. Root gets that text with its SHA-256, checks it, writes it to a folder in /run that only root can
open, and runs that copy.

What this does not stop: a program running as the user that changed the checkout before ZenWatt started, or that
changes ZenWatt itself or git's own files. In a checkout of a release a changed install.sh is noticed and refused.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from corecycler import updates
from corecycler.access.setup import NOT_AUTHORIZED, SYSTEM_PYTHON, refused
from corecycler.power import service_state

BOOTSTRAP = """\
import hashlib, os, shutil, subprocess, sys, tempfile
if len(sys.argv) != 4:
    sys.exit("zenwatt: bad arguments; nothing was run")
want, step, shown = sys.argv[1:]
data = sys.stdin.buffer.read(1 << 22)
if hashlib.sha256(data).hexdigest() != want:
    sys.exit("zenwatt: the installer is not the expected one; nothing was run")
os.chdir("/")
os.umask(0o022)
folder = tempfile.mkdtemp(prefix="zenwatt-install.", dir="/run")
try:
    script = folder + "/install.sh"
    with open(script, "xb") as f:
        f.write(data)
    code = subprocess.call(["/bin/bash", script, step, "--as-root", shown], stdin=subprocess.DEVNULL)
finally:
    shutil.rmtree(folder)
sys.exit(code if code >= 0 else 1)
"""


def _read() -> bytes | None:
    path = service_state.install_script()
    try:
        return path.read_bytes() if path is not None else None
    except OSError:
        return None


AT_START = _read()  # this module is loaded with the window


def _own_script() -> bytes:
    """The installer of this copy, as it was when ZenWatt started. Raises RuntimeError with the reason."""
    if AT_START is None:
        raise RuntimeError("this copy of ZenWatt has no installer")
    try:
        release = updates.release_script(Path(__file__).resolve().parents[3])
    except updates.UpdateError as e:
        raise RuntimeError(f"the installer could not be compared with its release: {e}") from e
    if release is not None and release != AT_START:
        raise RuntimeError("install.sh was changed and is not the one of this release, so it was not run as root")
    return AT_START


def installer_step(step: str, timeout: int, script: bytes | None = None) -> None:
    """Run that step as root, after the password window: of *script*, else of this copy's own installer.
    Raises RuntimeError with the reason."""
    if script is None:
        script = _own_script()
    shown = str((service_state.install_script() or Path("install.sh")).parent)
    argv = ["pkexec", SYSTEM_PYTHON, "-I", "-S", "-c", BOOTSTRAP, hashlib.sha256(script).hexdigest(), step, shown]
    proc = subprocess.Popen(  # noqa: S603
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        out, err = (text.decode(errors="replace") for text in proc.communicate(script, timeout))
    except subprocess.TimeoutExpired:
        # It runs as root, and stopping apt halfway leaves half installed packages.
        raise RuntimeError(
            f"it did not finish within {timeout // 60} minutes. It was not stopped and may still be running"
        ) from None
    if proc.returncode == 0:
        return
    if refused(proc.returncode, err):
        raise RuntimeError(NOT_AUTHORIZED.rstrip("."))
    lines = (err or out).strip().splitlines() or [f"exit code {proc.returncode}"]
    # What apt says went wrong tells more than the last line, which only points to it.
    raise RuntimeError(next((line for line in reversed(lines) if line.startswith("E: ")), lines[-1]))
