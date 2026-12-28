"""Install, start and remove the background tuner service (systemd, root only)."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from corecycler.access import zenwatt_helper as templates
from corecycler.service import SERVICE_NAME
from corecycler.systemd_files import SYSTEMCTL_TIMEOUT, SystemdManaged

log = logging.getLogger(__name__)

_UNIT_DIR = "etc/systemd/system"

HELPER_TOO_OLD = (
    "The installed hardware access is another version than this ZenWatt needs, so it cannot set up a background "
    "service that works. Hardware access shows how to solve this; then try again."
)


@dataclass(frozen=True)
class ServiceSpec:
    """Everything the unit pins at install time (absolute paths only)."""

    python: str
    pythonpath: str
    owner: str
    trust_co_writes: bool = False
    co_reapply_minutes: int = 0
    tool_pins: dict[str, str] = field(default_factory=dict)


class ServiceStatus(NamedTuple):
    installed: bool
    enabled: bool
    active: bool


def unit_text(spec: ServiceSpec) -> str:
    """The tuner unit (the root helper's template; ValueError when a field is unsafe)."""
    return templates.tuner_unit_text(
        spec.owner, spec.python, spec.pythonpath, spec.trust_co_writes, spec.co_reapply_minutes, _pins(spec)
    )


def _pins(spec: ServiceSpec) -> dict[str, str]:
    return {k: v for k, v in spec.tool_pins.items() if templates.PIN_KEY.fullmatch(k)}


def install_fields(spec: ServiceSpec) -> list[str]:
    """The fields the helper builds the unit from (never the unit text)."""
    return [
        spec.owner,
        spec.python,
        spec.pythonpath,
        "1" if spec.trust_co_writes else "0",
        str(spec.co_reapply_minutes),
        *(f"{k}={v}" for k, v in sorted(_pins(spec).items())),
    ]


def current_spec() -> ServiceSpec:
    """The spec for this app as it runs now: its Python, its source tree, the
    user whose data it uses, the trust/re-apply settings and every tool path
    it resolves (pinned, so the root service never reads them from $HOME)."""
    import pwd

    import corecycler
    from corecycler.config import tools
    from corecycler.config.paths import OWNER_ENV, invoking_uid
    from corecycler.config.settings import load_settings, trust_co_writes_enabled

    owner = os.environ.get("SUDO_USER") or os.environ.get(OWNER_ENV) or pwd.getpwuid(invoking_uid()).pw_name
    settings = load_settings()
    tools.load_configured_paths()
    pins = {}
    for key in tools.TOOLS:
        resolution = tools.resolve(key)
        if resolution.path is not None:
            pins[tools.env_var(key)] = str(resolution.path)
    return ServiceSpec(
        python=os.path.abspath(sys.executable),
        pythonpath=str(Path(corecycler.__file__).resolve().parents[1]),
        owner=owner,
        trust_co_writes=trust_co_writes_enabled(settings),
        co_reapply_minutes=settings.co_reapply_minutes,
        tool_pins=pins,
    )


class TunerService(SystemdManaged):
    @property
    def unit_path(self) -> Path:
        return self._root / _UNIT_DIR / SERVICE_NAME

    def _write(self, spec: ServiceSpec) -> None:
        self._install("tuner", *install_fields(spec))

    def _has(self, text: str) -> bool:
        try:
            return self.unit_path.read_text() == text
        except OSError:
            return False

    def _refuse_foreign(self) -> str | None:
        p = self.unit_path
        if (p.exists() or p.is_symlink()) and not self._ours(p):
            return f"{p} exists and is not managed by ZenWatt; not overwriting"
        return None

    def status(self) -> ServiceStatus:
        installed = self._ours(self.unit_path)
        if not installed:
            return ServiceStatus(False, False, False)
        enabled, _ = self._systemctl("is-enabled", SERVICE_NAME)
        active, _ = self._systemctl("is-active", SERVICE_NAME)
        return ServiceStatus(True, enabled, active)

    def enable(self, spec: ServiceSpec) -> tuple[bool, str]:
        """Write the unit and enable it for the next boot. Does not start it.
        One helper run (one password)."""
        return self._batched(lambda: self._enable(spec))

    def _enable(self, spec: ServiceSpec) -> tuple[bool, str]:
        refusal = self._refuse_foreign()
        if refusal:
            return False, refusal
        try:
            text = unit_text(spec)
        except ValueError as e:
            return False, f"Cannot install the service: {e}"
        if self.helper_too_old() and not self._has(text):
            return False, HELPER_TOO_OLD
        try:
            self._write(spec)
        except OSError as e:
            return False, f"Could not write {self.unit_path}: {e}"
        for args in (("daemon-reload",), ("enable", SERVICE_NAME)):
            ok, err = self._systemctl(*args)
            if not ok:
                return False, f"systemctl {args[0]} failed: {err}"
        return True, "Tuning will continue automatically after a crash"

    def refresh(self, spec: ServiceSpec) -> tuple[bool, str]:
        """Rewrite our unit when the app's paths or settings changed since install."""
        return self._batched(lambda: self._refresh(spec))

    def _refresh(self, spec: ServiceSpec) -> tuple[bool, str]:
        if not self._ours(self.unit_path):
            return False, "The background service is not installed"
        try:
            text = unit_text(spec)
        except ValueError as e:
            return False, f"Cannot update the service: {e}"
        try:
            if self.unit_path.read_text() == text:
                return True, ""
            if self.helper_too_old():
                return False, HELPER_TOO_OLD
            self._write(spec)
        except OSError as e:
            return False, f"Could not update {self.unit_path}: {e}"
        ok, err = self._systemctl("daemon-reload")
        return (True, "") if ok else (False, f"systemctl daemon-reload failed: {err}")

    def start(self, spec: ServiceSpec | None = None) -> tuple[bool, str]:
        """Refresh the unit when ``spec`` is given, then start it: one helper run."""
        return self._batched(lambda: self._start(spec))

    def _start(self, spec: ServiceSpec | None) -> tuple[bool, str]:
        if spec is not None:
            ok, msg = self.refresh(spec)
            if not ok:
                return False, msg
        elif not self._ours(self.unit_path):
            return False, "The background service is not installed"
        ok, err = self._systemctl("start", "--no-block", SERVICE_NAME)
        return (True, "") if ok else (False, f"systemctl start failed: {err}")

    def last_failure(self) -> tuple[str, str] | None:
        """(run id, reason) when the service's last run ended in failure, else None.

        The reason is that one run's own messages from the journal, without the
        log-format lines and systemd's exit lines.
        """
        if self._dry:
            return None
        try:
            r = self._run(
                ["systemctl", "is-failed", SERVICE_NAME], capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT
            )
            if r.returncode != 0:
                return None
            r = self._run(
                ["systemctl", "show", "-p", "InvocationID", "--value", SERVICE_NAME],
                capture_output=True,
                text=True,
                timeout=SYSTEMCTL_TIMEOUT,
            )
            run_id = (r.stdout or "").strip()
            if not run_id:
                return run_id, "The background service stopped with an error."
            r = self._run(
                ["journalctl", f"_SYSTEMD_INVOCATION_ID={run_id}", "-o", "cat", "--no-pager", "-q"],
                capture_output=True,
                text=True,
                timeout=SYSTEMCTL_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as e:
            log.info("Service failure reason not readable: %s", e)
            return None
        lines = [
            ln.strip()
            for ln in (r.stdout or "").splitlines()
            if ln.strip()
            and not re.match(r"\d{4}-\d{2}-\d{2} \d", ln)  # log-format lines
            and SERVICE_NAME not in ln  # systemd's own exit lines
        ]
        return run_id, "\n".join(lines[-6:]) or "The background service stopped with an error."

    def stop(self) -> tuple[bool, str]:
        """Abort the running session: SIGTERM reverts every core to its baseline."""
        ok, err = self._systemctl("stop", "--no-block", SERVICE_NAME)
        return (True, "") if ok else (False, f"systemctl stop failed: {err}")

    def disable(self) -> tuple[bool, str]:
        """Disable and remove our unit. Never stops a running session (the app
        refuses to turn this off while one runs). One helper run."""
        return self._batched(self._disable)

    def _disable(self) -> tuple[bool, str]:
        problems = []
        if self._ours(self.unit_path):
            ok, err = self._systemctl("disable", SERVICE_NAME)
            if not ok:
                problems.append(err)
            try:
                self._remove_ours(self.unit_path)
            except OSError as e:
                return False, f"Could not remove {self.unit_path}: {e}"
            ok, err = self._systemctl("daemon-reload")
            if not ok:
                problems.append(err)
        if problems:
            return False, "Service removed, but systemctl reported: " + "; ".join(p for p in problems if p)
        return True, "Tuning no longer continues automatically after a crash"
