"""Shared base for the systemd files CoreCycler installs (root, or the access helper).

Every file it writes carries the marker line; files without it are never
overwritten or removed. systemctl runs with a list argv and a timeout, and
``dry_run`` only logs what would happen.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

MARKER = "# Managed by CoreCycler"
SYSTEMCTL_TIMEOUT = 30
_MUTATING = {"daemon-reload", "enable", "disable", "start", "stop", "restart", "reset-failed"}
_batch = threading.local()  # .ops: the admin helper commands queued by batched(); .run: their runner


def _helper_can_batch() -> bool:
    """The installed helper is this app's (an older one has no batch command)."""
    from corecycler import access

    try:
        return access.use_helper() is not None and not access.detect().update_available
    except Exception as e:  # unknown: send the commands one by one, as before
        log.info("hardware access state unreadable: %s", e)
        return False


def batched[T](fn: Callable[[], T]) -> tuple[T, str | None]:
    """Run ``fn`` with every admin-helper command it makes (boot-service
    files and systemctl) queued, then send them in ONE helper run, so the
    administrator password is asked once. Inside, those commands report
    success at once; the real outcome is the second value (None: all done,
    else the error). Without the helper (root, tests) or with an older helper
    nothing is queued and ``fn`` runs as before. Nested calls join the outer
    batch."""
    if getattr(_batch, "ops", None) is not None or os.geteuid() == 0 or not _helper_can_batch():
        return fn(), None
    _batch.ops, _batch.run, _batch.after = [], None, []
    try:
        out = fn()
        ops, run, after = _batch.ops, _batch.run, _batch.after
    finally:
        _batch.ops = None
    if not ops:
        for step in after:
            step()
        return out, None
    if _refusal():
        return out, _refusal()
    from corecycler.access.setup import PKEXEC_TIMEOUT_S, run_helper

    stdin = "".join(json.dumps(op) + "\n" for op in ops)
    code, so, err = run_helper(["batch"], run, timeout=PKEXEC_TIMEOUT_S, role="admin", stdin=stdin)
    _note_refusal(code, err)
    if code != 0:
        return out, (err or so).strip() or f"exit {code}"
    for step in after:
        step()
    return out, None


def once_done(step: Callable[[], None]) -> None:
    """Run ``step`` when the admin commands before it really went through: now,
    or inside batched() after its one helper run. Never when that run fails."""
    if in_batch():
        _batch.after.append(step)
    else:
        step()


@contextlib.contextmanager
def one_refusal():
    """Inside, a password prompt that is cancelled, refused or timed out ends every
    later admin command without asking again. Gives a function: that refusal, or ''."""
    seen: list[str] = []
    _batch.refusal = seen
    try:
        yield lambda: "".join(seen[:1])
    finally:
        _batch.refusal = None


def _refusal() -> str:
    return "".join((getattr(_batch, "refusal", None) or [])[:1])


def _note_refusal(code: int, err: str) -> None:
    seen = getattr(_batch, "refusal", None)
    unanswered = err.startswith("pkexec failed") and "timed out" in err
    if seen is not None and (code in (126, 127) or unanswered):  # 126 dismissed, 127 not authorized
        seen.append(err.strip() or f"exit {code}")


def in_batch() -> bool:
    """True inside batched(): admin-helper commands are queued, not yet sent."""
    return getattr(_batch, "ops", None) is not None


class SystemdManaged:
    def __init__(
        self,
        root: Path = Path("/"),
        run: Callable[..., Any] = subprocess.run,
        dry_run: bool = False,
    ) -> None:
        self._root = Path(root)
        self._run = run
        self._dry = dry_run

    @staticmethod
    def _ours(path: Path) -> bool:
        try:
            with open(path) as f:
                return any(line.strip() == MARKER for line in f)
        except OSError:
            return False

    def _via_helper(self) -> bool:
        """A normal user with the hardware access setup: root work goes through
        the helper (pkexec asks for the admin password; boot services only)."""
        if self._dry or self._root != Path("/") or os.geteuid() == 0:
            return False
        from corecycler import access

        return access.use_helper() is not None

    def helper_too_old(self) -> bool:
        """True when boot files go through an installed helper that differs from
        this app's: it builds them from its own, maybe older, templates."""
        if not self._via_helper():
            return False
        from corecycler import access

        try:
            return access.detect().update_available
        except Exception as e:  # unknown: the install itself reports a failure
            log.info("hardware access state unreadable: %s", e)
            return False

    def _helper(self, *args: str, role: str = "admin") -> tuple[bool, str]:
        """One admin-helper command (queued inside batched()). Another
        ``role`` (the extreme program: its password every time) runs at once."""
        if role == "admin" and getattr(_batch, "ops", None) is not None:  # sent later in one run (batched)
            _batch.ops.append(list(args))
            _batch.run = _batch.run or self._run
            return True, ""
        if _refusal():
            return False, _refusal()
        from corecycler.access.setup import PKEXEC_TIMEOUT_S, run_helper

        code, out, err = run_helper(list(args), self._run, timeout=PKEXEC_TIMEOUT_S, role=role)
        _note_refusal(code, err)
        return code == 0, (err or out).strip() or ("" if code == 0 else f"exit {code}")

    def _systemctl(self, *args: str) -> tuple[bool, str]:
        argv = ["systemctl", *args]
        if args and args[0] in _MUTATING and self._via_helper():
            return self._helper("systemctl", *args)
        if self._dry:
            log.info("dry-run: %s", " ".join(argv))
            return True, ""
        try:
            r = self._run(argv, capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            return False, str(e)
        if r.returncode != 0:
            return False, (getattr(r, "stderr", "") or "").strip() or f"exit {r.returncode}"
        return True, ""

    def _still_on(self, units: tuple[str, ...], folder: str) -> list[str]:
        """The ``units`` that start by themselves, or are there while systemd cannot say that they do not."""
        from corecycler.access.leftovers import unit_on

        on = {u: unit_on(u, self._run) for u in units}
        return [u for u in units if on[u] or (on[u] is None and (self._root / folder / u).exists())]

    def _batched(self, fn: Callable[[], tuple[bool, str]]) -> tuple[bool, str]:
        """``fn`` with its admin-helper commands sent in one run (see batched)."""
        if not self._via_helper():
            return fn()
        (ok, msg), err = batched(fn)
        return (False, err) if err else (ok, msg)

    def _install(self, kind: str, *fields: str, extreme: bool = False) -> None:
        """Install one kind of boot-service files, built from ``fields`` by the
        templates in the root helper (never from free text). As a normal user
        the helper builds and writes them; as root they are built the same way
        here. ``extreme``: values past the safe limits, installed through the
        extreme program (its password every time, never in a batch)."""
        from corecycler.access import zenwatt_helper as templates

        if self._via_helper():
            ok, err = self._helper("system-install", kind, *fields, role="extreme" if extreme else "admin")
            if not ok:
                raise OSError(f"could not install the {kind} files: {err}")
            return
        try:
            files = templates.render(kind, list(fields), self._root, extreme)
        except ValueError as e:
            raise OSError(str(e)) from e
        for rel, text, mode in files:
            self._write_file(self._root / rel, text, mode)

    def _write_file(self, path: Path, text: str, mode: int) -> None:
        """Write one managed file via a temp file and rename (logs only in dry run)."""
        if self._dry:
            log.info("dry-run: write %s", path)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        try:
            with open(tmp, "w") as f:
                f.write(text)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    def _remove_ours(self, path: Path) -> None:
        """Remove ``path`` only when it carries the marker line."""
        if self._ours(path):
            if self._dry:
                log.info("dry-run: remove %s", path)
            elif self._via_helper():
                ok, err = self._helper("system-remove", str(path.relative_to(self._root)))
                if not ok:
                    raise OSError(f"could not remove {path}: {err}")
            else:
                path.unlink(missing_ok=True)
