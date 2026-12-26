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
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.engine import memory_budget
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
NEEDS_HEADLESS = "would open a 4K window on the desktop"
NEEDS_MEMORY = "the model is too big for the free memory"
_KEPT_FREE_MIB = 2048  # for the desktop and what the model needs beside its file

MIXED_HEAVY_S = 45.0
MIXED_GAPS_S = (2.0, 5.0, 15.0, 30.0)
STOP_WAIT_S = 3.0
# The tools keep a card fully busy; below this share of the time it was not really tested.
MIN_BUSY = 0.5
BUSY_LOOK_S = 1.0
FIRST_VERDICT_S = 30.0  # tools need a few seconds to start
ELSEWHERE_S = 2.0  # so much more work on another card: the load runs there
# What the user may have set for other programs, and would undo the choice of the card.
_CARD_VARS = (
    "NODEVICE_SELECT",
    "GGML_VK_VISIBLE_DEVICES",
    "VK_LOADER_LAYERS_DISABLE",
    "VK_ICD_FILENAMES",
    "VK_DRIVER_FILES",
    "__NV_PRIME_RENDER_OFFLOAD",
    "__EGL_VENDOR_LIBRARY_FILENAMES",
)
_STDERR_TAIL = 600
_ENGINE_TIME = re.compile(r"drm-engine-(?!capacity)")
_DEVICE_LOST = ("device_lost", "device lost", "gpu hang", "ring timeout")


@dataclass(frozen=True)
class LoadTool:
    key: str
    path: str
    argv: tuple[str, ...]


@dataclass(frozen=True)
class Card:
    """The graphics card a load must run on."""

    pci: str  # 0000:10:00.0
    vendor: str  # 1002
    device: str  # 164e

    def env(self) -> dict[str, str]:
        """What makes Mesa's OpenGL and Vulkan use this card, and offer no other. ROCm and CUDA do not
        listen to that: they get no card at all."""
        return {k: v for k, v in os.environ.items() if k not in _CARD_VARS} | {
            "DRI_PRIME": "pci-" + self.pci.replace(":", "_").replace(".", "_"),
            "MESA_VK_DEVICE_SELECT": f"{self.vendor}:{self.device}!",
            "__GLX_VENDOR_LIBRARY_NAME": "mesa",
            "HIP_VISIBLE_DEVICES": "-1",
            "CUDA_VISIBLE_DEVICES": "-1",
        }


def _with_children(pid: int, proc_root: Path) -> list[int]:
    """The process and what it started: some tools are a script around the real program."""
    pids = [pid]
    for p in pids:
        with contextlib.suppress(OSError):
            pids += [int(c) for c in (proc_root / str(p) / "task" / str(p) / "children").read_text().split()]
    return pids


def card_seconds(pid: int, pci: str, proc_root: Path = Path("/proc")) -> float | None:
    """How long the card worked for this process so far, from the kernel's own
    count; None when the kernel gives none."""
    cards = seconds_per_card(pid, proc_root)
    return cards.get(pci.lower(), 0) if cards else None


def seconds_per_card(pid: int, proc_root: Path = Path("/proc")) -> dict[str, float]:
    """The same for every card the process has open, by PCI address."""
    clients: dict[tuple[str, str], int] = {}  # one client can be open through several handles
    files: list[Path] = []
    for p in _with_children(pid, proc_root):
        with contextlib.suppress(OSError):
            files += (proc_root / str(p) / "fdinfo").iterdir()
    for f in files:
        try:
            info = dict(ln.split(":", 1) for ln in f.read_text().splitlines() if ln.startswith("drm-") and ":" in ln)
        except (OSError, UnicodeDecodeError):
            continue  # closed meanwhile
        if "drm-pdev" not in info:
            continue
        card = info["drm-pdev"].strip().lower()
        # Other makes name their engines differently: there every kind of work counts.
        amd = info.get("drm-driver", "").strip() == "amdgpu"
        engines = ("drm-engine-gfx", "drm-engine-compute") if amd else [k for k in info if _ENGINE_TIME.match(k)]
        work = [info[k].split()[0] for k in engines if info.get(k, "").strip()]
        clients[card, info.get("drm-client-id", f.name).strip()] = sum(int(w) for w in work if w.isdigit())
    out: dict[str, float] = {}
    for (card, _), work in clients.items():
        out[card] = out.get(card, 0) + work / 1e9
    return out


@dataclass(frozen=True)
class LoadResult:
    seconds: float
    exit_code: int | None  # the tool's own exit code when it ended by itself, else None
    runs: int
    detail: str = ""
    not_tested: str = ""  # why the run says nothing about the card, although no error came
    worked: bool = False  # the card is known to have worked for the tool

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
    own = Path(binary).resolve().parent.parent
    dirs = [*_VKMARK_WINSYS_DIRS, *(f"{own}/{lib}/vkmark" for lib in ("lib", "lib64", "lib/*"))]
    return any(globber(f"{d}/headless.so") for d in dirs)


def _llama_vulkan(binary: str, globber: Callable[[str], list[str]] | None = None) -> bool:
    """ggml's Vulkan backend is installed for this llama-bench."""
    import glob

    globber = globber or glob.glob
    here = Path(binary).resolve().parent
    patterns = [*_GGML_VULKAN_GLOBS, f"{here}/libggml-vulkan*.so*", f"{here.parent}/lib/libggml-vulkan*.so*"]
    return any(globber(p) for p in patterns)


def _model_fits(model: str, meminfo: Path) -> bool:
    """The processor's graphics load a model into the PC's own memory. Too big, and the desktop stalls
    or crashes: that would count against the value under test."""
    try:
        _total, free = memory_budget._read_meminfo(meminfo)
        file = Path(model)
        parts = [file]
        if m := re.fullmatch(r"(.*-)\d{5}(-of-(\d{5})\.gguf)", file.name):  # all of them are loaded
            parts = [file.with_name(f"{m[1]}{n:05}{m[2]}") for n in range(1, int(m[3]) + 1)]
        size = sum(p.stat().st_size for p in parts if p.exists())
        return size // 1024**2 + _KEPT_FREE_MIB <= free
    except (OSError, memory_budget.MemoryBudgetUnavailable):
        return True  # not known: the tool itself says when it does not fit


def find_tools(
    which: Callable[[str], str | None] = shutil.which,
    llama_model: str = "",
    headless: Callable[[str], bool] = _vkmark_headless,
    llama_gpu: Callable[[str], bool] = _llama_vulkan,
    meminfo: Path = Path("/proc/meminfo"),
) -> dict[str, LoadTool]:
    """Every usable load tool, keyed by name, in preference order."""
    found: dict[str, LoadTool] = {}
    vk = which(VKMARK)
    if vk and headless(vk):  # without it, vkmark opens a window over the desktop
        # Mailbox renders flat out without waiting for vsync and, unlike immediate,
        # is offered by every driver tried (RADV headless lacks immediate). Phong
        # shading and the edge filter at 4K keep the iGPU fully busy at full power.
        argv = [vk, "--present-mode", "mailbox", "--run-forever", "--size", "3840x2160"]
        argv += ["-b", "shading:shading=phong:duration=30", "-b", "effect2d:kernel=edge:duration=30"]
        argv += ["--winsys", "headless"]
        found[VKMARK] = LoadTool(VKMARK, vk, tuple(argv))
    for name in _GLMARK2_NAMES:
        gl = which(name)
        if gl:
            found[GLMARK2] = LoadTool(GLMARK2, gl, (gl, "--off-screen", "--size", "3840x2160", "--run-forever"))
            break
    llama = which(LLAMA)
    usable = llama and llama_model and Path(llama_model).is_file() and llama_gpu(llama)
    if usable and _model_fits(llama_model, meminfo):
        # -ngl 99 offloads every layer to the GPU backend ggml loads at start.
        found[LLAMA] = LoadTool(LLAMA, llama, (llama, "-m", llama_model, "-ngl", "99", "-p", "512", "-n", "128"))
    return found


def tool_problems(
    which: Callable[[str], str | None] = shutil.which,
    llama_model: str = "",
    llama_gpu: Callable[[str], bool] = _llama_vulkan,
    headless: Callable[[str], bool] = _vkmark_headless,
    meminfo: Path = Path("/proc/meminfo"),
) -> dict[str, str]:
    """Why each load choice cannot run: '' when it can, else NOT_INSTALLED or one
    of the NEEDS_ reasons (auto: '' when any tool can run)."""
    vk = which(VKMARK)
    out = {
        VKMARK: NOT_INSTALLED if not vk else "" if headless(vk) else NEEDS_HEADLESS,
        GLMARK2: "" if any(which(n) for n in _GLMARK2_NAMES) else NOT_INSTALLED,
    }
    llama = which(LLAMA)
    if not llama:
        out[LLAMA] = NOT_INSTALLED
    elif not llama_gpu(llama):
        out[LLAMA] = NEEDS_VULKAN
    elif not (llama_model and Path(llama_model).is_file()):
        out[LLAMA] = NEEDS_MODEL
    elif not _model_fits(llama_model, meminfo):
        out[LLAMA] = NEEDS_MEMORY
    else:
        out[LLAMA] = ""
    out[AUTO] = "" if not all(out[k] for k in (VKMARK, GLMARK2, LLAMA)) else out[VKMARK]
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
    window = bool(vk) and not _vkmark_headless(vk)
    lines.append(f"  {VKMARK:<12} {vk or 'missing'}" + (f" ({NEEDS_HEADLESS}: not used)" if window else ""))
    gl = next((p for p in (which(n) for n in _GLMARK2_NAMES) if p), None)
    lines.append(f"  {GLMARK2:<12} {gl or 'missing'}")
    llama = which(LLAMA)
    if llama:
        lines.append(
            f"  {LLAMA:<12} {llama} ({NEEDS_MODEL}" + ("" if _llama_vulkan(llama) else f", {NEEDS_VULKAN}") + ")"
        )
    else:
        lines.append(f"  {LLAMA:<12} missing (optional AI-like load)")
    if not ((vk and not window) or gl or llama):
        what = "can be used" if window else "found"
        add = "glmark2" if window else "vkmark or glmark2"
        lines.append(f"  no GPU load tool {what}: iGPU tuning is disabled (install {add})")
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
        card: Card | None = None,
        proc_root: Path = Path("/proc"),
    ) -> None:
        self._card = card
        self._proc_root = proc_root
        self._ran = 0.0  # time the tool ran, and the card worked for it
        self._worked = 0.0
        self._work_known = False
        self._elsewhere = False  # the tool works on another card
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
        took = max(0.0, end - self._started)
        return LoadResult(took, self._exit, self._runs, self._detail, self._not_tested(), self._worked > 0)

    # --- runner ---------------------------------------------------------------

    def _run(self) -> None:
        try:
            gap = 0
            while not self._stop.is_set():
                code, detail = self._one_burst()
                if self._idle_card():
                    log.warning("GPU load: %s", self._not_tested())
                    return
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

    def _idle_card(self) -> bool:
        return self._elsewhere or (self._ran >= FIRST_VERDICT_S and bool(self._not_tested()))

    def _not_tested(self) -> str:
        if self._card is None or self._ran <= 0:
            return ""
        if self._elsewhere:
            return "The load ran on another graphics card and was stopped, so this value is not tested."
        if not self._work_known:
            return "It cannot be seen which graphics card the load ran on, so this value is not tested."
        share = self._worked / self._ran
        if share >= MIN_BUSY:
            return ""
        return (
            f"The load kept the processor's own graphics busy only {share:.0%} of the time, "
            "so this value is not tested."
        )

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
                    env=self._card.env() if self._card else None,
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
        begun, ran, worked, look = self._clock(), self._ran, self._worked, 0.0
        while True:
            code = proc.poll()
            took = self._clock() - begun
            if self._card is not None and took >= look:
                look = took + BUSY_LOOK_S
                self._ran = ran + took
                cards = seconds_per_card(proc.pid, self._proc_root)
                if cards:
                    work = cards.pop(self._card.pci.lower(), 0)
                    self._work_known = True
                    self._worked = max(self._worked, worked + work)
                    self._elsewhere = max(cards.values(), default=0) - work >= ELSEWHERE_S
                if self._idle_card():
                    _end(proc)
                    return None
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
