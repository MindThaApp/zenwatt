"""Watch the iGPU while a tuning slot runs, and raise the first sign of trouble.

Two watchers run side by side:

* the kernel log (``journalctl -k -f``, else ``/dev/kmsg``), matched line by
  line against amdgpu failure patterns: ring timeouts, GPU resets, page
  faults, MES and SMU failures, amdgpu ``*ERROR*`` lines;
* the GPU temperature from the card's hwmon (edge/junction), against a limit.

The first warning calls ``on_warning`` once, from the watcher's own thread,
so the caller can stop the load and write the safe value without waiting for
its main loop. A kernel-log reader that dies counts as a warning too: tuning
never continues blind.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import select
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.engine.detector import read_kernel_log
from corecycler.engine.execution import make_preexec

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

log = logging.getLogger(__name__)

KERNEL, TEMPERATURE, MONITOR = "kernel", "temperature", "monitor"
UNCLEAR = "unclear"  # a kernel line that names no card, on a PC where it can be another card's
DEFAULT_TEMP_LIMIT_C = 95.0
KMSG = Path("/dev/kmsg")

# (label, pattern). Matched case-insensitively against one kernel log line.
DEFAULT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("ring timeout", r"ring \S+ timeout"),
    ("GPU reset", r"amdgpu.*gpu reset|gpu reset.*amdgpu"),
    ("page fault", r"amdgpu.*page fault"),
    ("VM protection fault", r"VM_L2_PROTECTION_FAULT"),
    ("MES failure", r"MES failed"),
    ("ring test failed", r"ring \S+ test failed"),
    ("SMU failure", r"amdgpu.*SMU.*(fail|hang|not done)"),
    ("amdgpu error", r"amdgpu.*\*ERROR\*"),
)


@dataclass(frozen=True)
class GpuWarning:
    kind: str  # KERNEL | UNCLEAR | TEMPERATURE | MONITOR
    label: str
    line: str

    def text(self) -> str:
        return f"{self.label}: {self.line}" if self.line else self.label


def compile_patterns(patterns: Iterable[tuple[str, str]] | None = None) -> list[tuple[str, re.Pattern]]:
    return [(label, re.compile(rx, re.I)) for label, rx in (DEFAULT_PATTERNS if patterns is None else patterns)]


_FROM_CARD = re.compile(r"\bamdgpu ([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7])", re.I)


def match_line(line: str, patterns: list[tuple[str, re.Pattern]] | None = None, card: str | None = None) -> str | None:
    """The label of the first pattern the line matches, else None. ``card``: the
    PCI address watched; a line that names another card is that one's trouble."""
    named = _FROM_CARD.search(line)
    if card and named and named.group(1).lower() != card.lower():
        return None
    for label, rx in patterns if patterns is not None else compile_patterns():
        if rx.search(line):
            return label
    return None


def kernel_warning(line: str, patterns, card: str | None, shared: bool) -> GpuWarning | None:
    """The warning a kernel line gives. ``shared``: other cards use the same driver."""
    label = match_line(line, patterns, card)
    if label is None:
        return None
    return GpuWarning(UNCLEAR if card and shared and not _FROM_CARD.search(line) else KERNEL, label, line.strip())


# --- kernel log sources -----------------------------------------------------------


class JournalSource:
    """``journalctl -k -f`` from now on."""

    name = "journalctl -k (kernel journal)"

    def __init__(self, binary: str = "journalctl", popen: Callable[..., subprocess.Popen] = subprocess.Popen) -> None:
        self._binary = binary
        self._popen = popen
        self._proc = None

    def lines(self) -> Iterator[str]:
        self._proc = self._popen(
            [self._binary, "-k", "-f", "-n", "0", "-q", "--no-pager", "-o", "short-monotonic"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            preexec_fn=make_preexec(),
        )
        yield from self._proc.stdout

    def close(self) -> None:
        if self._proc is not None:
            with contextlib.suppress(OSError):
                self._proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                self._proc.wait(timeout=2)


class KmsgSource:
    """``/dev/kmsg`` from its current end (needs root when dmesg is restricted)."""

    name = "/dev/kmsg"

    def __init__(self, path: Path = KMSG) -> None:
        self._path = path
        self._closed = threading.Event()

    def lines(self) -> Iterator[str]:
        fd = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            os.lseek(fd, 0, os.SEEK_END)
            while not self._closed.is_set():
                ready, _, _ = select.select([fd], [], [], 0.5)
                if not ready:
                    continue
                try:
                    raw = os.read(fd, 8192)
                except BlockingIOError:
                    continue
                except OSError as e:  # EPIPE: records were overwritten; keep reading
                    log.debug("kmsg read: %s", e)
                    continue
                # "prio,seq,usec,flags;message"
                yield raw.decode(errors="replace").split(";", 1)[-1].rstrip("\n")
        finally:
            os.close(fd)

    def close(self) -> None:
        self._closed.set()


def _journal_readable(binary: str, run: Callable[..., subprocess.CompletedProcess]) -> bool:
    """The kernel journal of this boot shows at least one line to us (an
    unprivileged user outside the journal groups sees nothing, silently)."""
    try:
        out = run(
            [binary, "-k", "-b", "0", "-n", "1", "-q", "--no-pager"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.debug("journalctl probe failed: %s", e)
        return False
    return out.returncode == 0 and bool(out.stdout.strip())


def pick_source(
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    kmsg: Path = KMSG,
):
    """A fresh kernel-log source, or None when the kernel log cannot be read."""
    jc = which("journalctl")
    if jc and _journal_readable(jc, run):
        return JournalSource(jc)
    if os.access(kmsg, os.R_OK):
        return KmsgSource(kmsg)
    return None


def doctor_lines(source=None) -> list[str]:
    src = source if source is not None else pick_source()
    detail = (
        src.name if src is not None else "none readable: iGPU tuning is disabled (run as root, or join systemd-journal)"
    )
    return ["iGPU tuning monitor", f"  kernel log   {detail}"]


def scan_since(
    since_epoch: float,
    patterns: list[tuple[str, re.Pattern]] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    after: float | None = None,
    card: str | None = None,
    shared: bool = False,
) -> GpuWarning | None | bool:
    """The first amdgpu failure line in this boot's kernel log since a time.

    ``after`` is :func:`log_mark` from that moment: only lines newer than it
    count, so an earlier test's failure is never found again. Returns the
    warning, None when the log is clean, or False when the log could not be
    read (the caller then cannot rule a failure out). With ``shared``, a line
    that names the card goes before one that names none.
    """
    compiled = patterns if patterns is not None else compile_patterns()
    lines = _lines_since(since_epoch, which, run, after)
    if lines is None:
        return False
    found = [w for line in lines if (w := kernel_warning(line, compiled, card, shared))]
    return next((w for w in found if w.kind == KERNEL), found[0] if found else None)


def log_mark(
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> float | None:
    """The kernel's own time of the newest line in its log; 0 for an empty log, None when it cannot be read."""
    jc = which("journalctl")
    out = _journal(jc, ["-n", "1"], run) if jc else None
    lines = out.splitlines() if out else read_kernel_log()
    if lines is None:
        return None
    return max((t for t in map(_line_time, lines) if t is not None), default=0.0)


def _line_time(line: str) -> float | None:
    m = re.match(r"\s*(?:<\d+>)?\[?\s*(\d+(?:\.\d+)?)", line)
    return float(m.group(1)) if m else None


def _lines_since(since_epoch: float, which, run, after: float | None) -> list[str] | None:
    jc = which("journalctl")
    text = _journal(jc, ["--since", f"@{int(since_epoch)}"], run) if jc else None
    if text is not None:
        lines = text.splitlines()
        return lines if after is None else [ln for ln in lines if (t := _line_time(ln)) is None or t > after]
    lines = read_kernel_log()
    if lines is None:
        return None
    if after is not None:
        return [ln for ln in lines if (t := _line_time(ln)) is not None and t > after]
    since = since_epoch - (time.time() - time.monotonic())
    return [ln for ln in lines if (t := _line_time(ln)) is not None and t >= since]


def _journal(jc: str, args: list[str], run: Callable[..., subprocess.CompletedProcess]) -> str | None:
    try:
        out = run(
            [jc, "-k", "-b", "0", *args, "-q", "--no-pager", "-o", "short-monotonic"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("kernel log scan failed: %s", e)
        return None
    return out.stdout if out.returncode == 0 else None


# --- temperature ---------------------------------------------------------------------


def read_gpu_temp(device: Path | None) -> float | None:
    """Hottest of the card's edge/junction temperatures in °C, else None."""
    if device is None:
        return None
    temps = []
    for inp in sorted(device.glob("hwmon/hwmon*/temp*_input")):
        label_file = inp.with_name(inp.name.replace("_input", "_label"))
        try:
            label = label_file.read_text().strip().lower() if label_file.exists() else "edge"
            if label not in ("edge", "junction", "hotspot"):
                continue
            temps.append(int(inp.read_text().strip()) / 1000.0)
        except (OSError, ValueError):
            continue
    return max(temps) if temps else None


# --- monitor ---------------------------------------------------------------------------


class GpuMonitor:
    def __init__(
        self,
        on_warning: Callable[[GpuWarning], None],
        *,
        source=None,
        temp_reader: Callable[[], float | None] | None = None,
        temp_limit_c: float = DEFAULT_TEMP_LIMIT_C,
        patterns: Iterable[tuple[str, str]] | None = None,
        poll_s: float = 1.0,
        card: str | None = None,
        shared: bool = False,
    ) -> None:
        self._card, self._shared = card, shared
        self._on_warning = on_warning
        self._source = source
        self._temp = temp_reader
        self._limit = temp_limit_c
        self._patterns = compile_patterns(patterns)
        self._poll = poll_s
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.warning: GpuWarning | None = None
        self.last_temp: float | None = None
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        if self._source is not None:
            self._threads.append(threading.Thread(target=self._read_kernel, name="gpu-kernel-log", daemon=True))
        if self._temp is not None:
            self._threads.append(threading.Thread(target=self._watch_temp, name="gpu-temp", daemon=True))
        for t in self._threads:
            t.start()

    def stop(self) -> None:
        self._stop.set()
        if self._source is not None:
            self._source.close()
        for t in self._threads:
            t.join(3)

    def fire(self, warning: GpuWarning) -> None:
        """Report one warning; only the first one counts."""
        with self._lock:
            if self.warning is not None or self._stop.is_set():
                return
            self.warning = warning
        log.warning("iGPU monitor: %s", warning.text())
        self._on_warning(warning)

    def _read_kernel(self) -> None:
        try:
            for line in self._source.lines():
                if self._stop.is_set():
                    return
                warning = kernel_warning(line, self._patterns, self._card, self._shared)
                if warning:
                    self.fire(warning)
                    return
        except Exception as e:  # any reader fault: tuning must not continue blind
            if not self._stop.is_set():
                self.fire(GpuWarning(MONITOR, "kernel log reader failed", str(e)))
            return
        if not self._stop.is_set():
            self.fire(GpuWarning(MONITOR, "kernel log reader stopped", ""))

    def _watch_temp(self) -> None:
        while not self._stop.is_set():
            try:
                t = self._temp()
            except OSError as e:
                log.debug("GPU temperature read failed: %s", e)
                t = None
            if t is not None:
                self.last_temp = t
                if t >= self._limit:
                    self.fire(
                        GpuWarning(TEMPERATURE, f"GPU temperature {t:.0f} °C at or over {self._limit:.0f} °C", "")
                    )
                    return
            self._stop.wait(self._poll)
