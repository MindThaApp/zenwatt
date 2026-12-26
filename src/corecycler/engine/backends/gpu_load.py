"""GPU load for iGPU tuning slots: vkmark, glmark2 or llama-bench.

Nothing is installed or downloaded here: the tools found on PATH are used as
they are. A slot runs one tool either steadily (restarted whenever it ends by
itself) or as a mixed load that alternates heavy bursts with idle gaps of
varying length, because load transitions are where a marginal undervolt
tends to fail.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.engine.execution import make_preexec

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

AUTO = "auto"
VKMARK = "vkmark"
GLMARK2 = "glmark2"
LLAMA = "llama-bench"
LOADS = (AUTO, VKMARK, GLMARK2, LLAMA)
_GLMARK2_NAMES = ("glmark2", "glmark2-wayland", "glmark2-drm")
# Where distributions put vkmark's window-system plugins; the headless one
# lets the load run without a window.
_VKMARK_WINSYS_DIRS = ("/usr/lib/vkmark", "/usr/lib64/vkmark", "/usr/local/lib/vkmark", "/usr/lib/*/vkmark")
# Where ggml's Vulkan backend lives: distribution packages load it as a module,
# release builds ship it beside the binary. Without it llama-bench runs on the CPU.
_GGML_VULKAN_GLOBS = (
    "/usr/lib/*/ggml/*/libggml-vulkan*.so*",
    "/usr/lib/*/ggml/libggml-vulkan*.so*",
    "/usr/lib/*/libggml-vulkan*.so*",
    "/usr/lib64/libggml-vulkan*.so*",
    "/usr/lib64/ggml/*/libggml-vulkan*.so*",
    "/usr/local/lib/libggml-vulkan*.so*",
    "/usr/local/lib/ggml/*/libggml-vulkan*.so*",
)
# Distribution packages for each load (Debian/Ubuntu names).
INSTALL_PACKAGES = {
    VKMARK: ("vkmark",),
    GLMARK2: ("glmark2-x11",),
    LLAMA: ("llama.cpp-tools", "libggml0-backend-vulkan"),
}
NOT_INSTALLED = "not installed"
NEEDS_VULKAN = "needs the Vulkan backend"
NEEDS_MODEL = "needs a model file"

MIXED_HEAVY_S = 45.0
MIXED_GAPS_S = (2.0, 5.0, 15.0, 30.0)
STOP_WAIT_S = 3.0
_STDERR_TAIL = 600
_DEVICE_LOST = ("device_lost", "device lost", "gpu hang", "ring timeout")


@dataclass(frozen=True)
class LoadTool:
    key: str
    path: str
    argv: tuple[str, ...]


@dataclass(frozen=True)
class LoadResult:
    seconds: float
    exit_code: int | None  # the tool's own exit code when it ended by itself, else None
    runs: int
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code in (None, 0)

    @property
    def device_lost(self) -> bool:
        low = self.detail.lower()
        return any(word in low for word in _DEVICE_LOST)


def _vkmark_headless(binary: str, globber: Callable[[str], list[str]] | None = None) -> bool:
    import glob

    globber = globber or glob.glob
    dirs = [*_VKMARK_WINSYS_DIRS, str(Path(binary).resolve().parent.parent / "lib" / "vkmark")]
    return any(globber(f"{d}/headless.so") for d in dirs)


def _llama_vulkan(binary: str, globber: Callable[[str], list[str]] | None = None) -> bool:
    """ggml's Vulkan backend is installed for this llama-bench."""
    import glob

    globber = globber or glob.glob
    here = Path(binary).resolve().parent
    patterns = [*_GGML_VULKAN_GLOBS, f"{here}/libggml-vulkan*.so*", f"{here.parent}/lib/libggml-vulkan*.so*"]
    return any(globber(p) for p in patterns)


def find_tools(
    which: Callable[[str], str | None] = shutil.which,
    llama_model: str = "",
    headless: Callable[[str], bool] = _vkmark_headless,
    llama_gpu: Callable[[str], bool] = _llama_vulkan,
) -> dict[str, LoadTool]:
    """Every usable load tool, keyed by name, in preference order."""
    found: dict[str, LoadTool] = {}
    vk = which(VKMARK)
    if vk:
        # Mailbox renders flat out without waiting for vsync and, unlike immediate,
        # is offered by every driver tried (RADV headless lacks immediate). Phong
        # shading and the edge filter at 4K keep the iGPU fully busy at full power.
        argv = [vk, "--present-mode", "mailbox", "--run-forever", "--size", "3840x2160"]
        argv += ["-b", "shading:shading=phong:duration=30", "-b", "effect2d:kernel=edge:duration=30"]
        if headless(vk):
            argv += ["--winsys", "headless"]
        found[VKMARK] = LoadTool(VKMARK, vk, tuple(argv))
    for name in _GLMARK2_NAMES:
        gl = which(name)
        if gl:
            found[GLMARK2] = LoadTool(GLMARK2, gl, (gl, "--off-screen", "--size", "3840x2160", "--run-forever"))
            break
    llama = which(LLAMA)
    if llama and llama_model and Path(llama_model).is_file() and llama_gpu(llama):
        # -ngl 99 offloads every layer to the GPU backend ggml loads at start.
        found[LLAMA] = LoadTool(LLAMA, llama, (llama, "-m", llama_model, "-ngl", "99", "-p", "512", "-n", "128"))
    return found


def tool_problems(
    which: Callable[[str], str | None] = shutil.which,
    llama_model: str = "",
    llama_gpu: Callable[[str], bool] = _llama_vulkan,
) -> dict[str, str]:
    """Why each load choice cannot run: '' when it can, else NOT_INSTALLED,
    NEEDS_VULKAN or NEEDS_MODEL (auto: '' when any tool can run)."""
    out = {
        VKMARK: "" if which(VKMARK) else NOT_INSTALLED,
        GLMARK2: "" if any(which(n) for n in _GLMARK2_NAMES) else NOT_INSTALLED,
    }
    llama = which(LLAMA)
    if not llama:
        out[LLAMA] = NOT_INSTALLED
    elif not llama_gpu(llama):
        out[LLAMA] = NEEDS_VULKAN
    elif not (llama_model and Path(llama_model).is_file()):
        out[LLAMA] = NEEDS_MODEL
    else:
        out[LLAMA] = ""
    out[AUTO] = "" if not all(out[k] for k in (VKMARK, GLMARK2, LLAMA)) else NOT_INSTALLED
    return out


def pick_tool(choice: str, tools: dict[str, LoadTool]) -> LoadTool | None:
    """The tool for a load choice; ``auto`` takes the first found (vkmark first)."""
    if choice == AUTO:
        return next(iter(tools.values()), None)
    return tools.get(choice)


def doctor_lines(which: Callable[[str], str | None] = shutil.which) -> list[str]:
    """GPU load tools for iGPU tuning: found or missing."""
    lines = ["iGPU tuning load"]
    vk = which(VKMARK)
    lines.append(f"  {VKMARK:<12} {vk or 'missing'}")
    gl = next((p for p in (which(n) for n in _GLMARK2_NAMES) if p), None)
    lines.append(f"  {GLMARK2:<12} {gl or 'missing'}")
    llama = which(LLAMA)
    if llama:
        lines.append(
            f"  {LLAMA:<12} {llama} ({NEEDS_MODEL}" + ("" if _llama_vulkan(llama) else f", {NEEDS_VULKAN}") + ")"
        )
    else:
        lines.append(f"  {LLAMA:<12} missing (optional AI-like load)")
    if not (vk or gl or llama):
        lines.append("  no GPU load tool found: iGPU tuning is disabled (install vkmark or glmark2)")
    return lines


class GpuLoad:
    """Runs one load tool in a background thread until stopped.

    ``done`` is set when the runner ends: stopped by us, or the tool exited
    with an error by itself (``result().exit_code`` then holds its code).
    """

    def __init__(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        mixed: bool = False,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
        heavy_s: float = MIXED_HEAVY_S,
        gaps_s: tuple[float, ...] = MIXED_GAPS_S,
    ) -> None:
        self.argv = tuple(argv)
        self.mixed = mixed
        self._popen = popen
        self._clock = clock
        self._heavy_s = heavy_s
        self._gaps = gaps_s or (0.0,)
        self._stop = threading.Event()
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._proc = None
        self._thread: threading.Thread | None = None
        self._started = 0.0
        self._ended: float | None = None
        self._exit: int | None = None
        self._detail = ""
        self._runs = 0

    def start(self) -> None:
        self._started = self._clock()
        self._thread = threading.Thread(target=self._run, name="gpu-load", daemon=True)
        self._thread.start()

    def stop(self, wait: bool = True) -> None:
        """Stop now. ``wait=False`` only signals the tool (for the warning path,
        which must not block before it writes the safe value)."""
        self._stop.set()
        with self._lock:
            proc = self._proc
        if proc is not None:
            with contextlib.suppress(OSError):
                proc.terminate()
        if wait and self._thread is not None:
            self._thread.join(STOP_WAIT_S * 2 + 1)

    def result(self) -> LoadResult:
        end = self._ended if self._ended is not None else self._clock()
        return LoadResult(max(0.0, end - self._started), self._exit, self._runs, self._detail)

    # --- runner ---------------------------------------------------------------

    def _run(self) -> None:
        try:
            gap = 0
            while not self._stop.is_set():
                code, detail = self._one_burst()
                if code is not None:
                    self._exit, self._detail = code, detail
                    log.warning("GPU load %s exited with code %s: %s", self.argv[0], code, detail)
                    return
                if self.mixed and not self._stop.is_set():
                    self._stop.wait(self._gaps[gap % len(self._gaps)])
                    gap += 1
        except OSError as e:
            self._exit, self._detail = -1, f"could not start {self.argv[0]}: {e}"
            log.warning("GPU load: %s", self._detail)
        finally:
            self._ended = self._clock()
            self.done.set()

    def _one_burst(self) -> tuple[int | None, str]:
        """Run the tool for one heavy period (mixed) or until stopped (steady).

        Returns (exit code, stderr tail) when the tool failed by itself, else
        (None, ""). A clean exit 0 before the period ends just restarts it.
        """
        deadline = self._clock() + self._heavy_s if self.mixed else None
        while not self._stop.is_set():
            with tempfile.TemporaryFile() as err:
                proc = self._popen(
                    list(self.argv),
                    stdout=subprocess.DEVNULL,
                    stderr=err,
                    stdin=subprocess.DEVNULL,
                    preexec_fn=make_preexec(),  # it must not outlive a crash of the app
                )
                with self._lock:
                    self._proc = proc
                self._runs += 1
                code = self._wait(proc, deadline)
                with self._lock:
                    self._proc = None
                if code is None:  # we ended it: stop, or the heavy period is over
                    return None, ""
                if code != 0:
                    err.seek(0)
                    tail = err.read().decode(errors="replace")[-_STDERR_TAIL:].strip()
                    return code, tail
            if deadline is not None and self._clock() >= deadline:
                return None, ""
        return None, ""

    def _wait(self, proc, deadline: float | None) -> int | None:
        """The tool's exit code when it ended by itself; None when we ended it."""
        while True:
            code = proc.poll()
            if code is not None:
                return None if self._stop.is_set() else code
            if self._stop.is_set() or (deadline is not None and self._clock() >= deadline):
                _end(proc)
                return None
            self._stop.wait(0.2)


def _end(proc) -> None:
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=STOP_WAIT_S)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=STOP_WAIT_S)
