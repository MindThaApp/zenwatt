"""Shared pytest fixtures for CoreCycler tests."""

from __future__ import annotations

# Never open real windows or abort for want of a display.
import builtins
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Tests must never reach the desktop session bus (notifications, trash, power profiles).
os.environ["DBUS_SESSION_BUS_ADDRESS"] = "disabled:"
# Tests never see the owner's real home: settings, profiles, results and history stay untouched.
os.environ["HOME"] = tempfile.mkdtemp(prefix="zw-test-home-")
os.environ.pop("XDG_CONFIG_HOME", None)
os.environ.pop("XDG_DATA_HOME", None)
os.environ.pop("XDG_CACHE_HOME", None)
os.environ.pop("XDG_STATE_HOME", None)


# add src to path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

# Mock PySide6 if not installed — allows running state machine tests without Qt.
# TunerEngine inherits QObject and uses Signal/Slot, but the state machine logic
# (_advance_core, _apply_crash_penalty, etc.) is pure Python and testable without Qt.
if "PySide6" not in sys.modules:
    try:
        import PySide6  # noqa: F401
    except ImportError:
        _qt = ModuleType("PySide6")
        _qtcore = ModuleType("PySide6.QtCore")

        class _FakeSignal:
            def __init__(self, *args, **kwargs):
                self._slots = []

            def emit(self, *args):
                for slot in self._slots:
                    slot(*args)

            def connect(self, slot):
                self._slots.append(slot)

            def disconnect(self, slot=None):
                if slot is None:
                    self._slots.clear()
                elif slot in self._slots:
                    self._slots.remove(slot)

        class _FakeQObject:
            pass

        class _FakeQThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

            def wait(self, *args):
                return True

            def isRunning(self):
                return False

            def terminate(self):
                pass

            def deleteLater(self):
                pass

        class _FakeQTimer:
            @staticmethod
            def singleShot(ms, func):
                func()

        _qtcore.QObject = _FakeQObject
        _qtcore.QThread = _FakeQThread
        _qtcore.QTimer = _FakeQTimer
        _qtcore.Signal = _FakeSignal
        _qtcore.Slot = lambda *a, **k: lambda f: f
        _qt.QtCore = _qtcore

        sys.modules["PySide6"] = _qt
        sys.modules["PySide6.QtCore"] = _qtcore

from corecycler.engine.backends.base import StressBackend, StressConfig, StressMode
from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.smu.commands import CPUGeneration, SMUCommandSet
from tests import started_programs

# ---------------------------------------------------------------------------
# Mock cpuinfo data for various CPU configurations
# ---------------------------------------------------------------------------

CPUINFO_DUAL_CCD_SMT = """\
processor\t: 0
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 0
physical id\t: 0

processor\t: 1
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 1
physical id\t: 0

processor\t: 2
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 2
physical id\t: 0

processor\t: 3
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 3
physical id\t: 0

processor\t: 4
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 4
physical id\t: 0

processor\t: 5
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 5
physical id\t: 0

processor\t: 6
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 6
physical id\t: 0

processor\t: 7
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 7
physical id\t: 0

processor\t: 8
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 0
physical id\t: 0

processor\t: 9
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 1
physical id\t: 0

processor\t: 10
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 2
physical id\t: 0

processor\t: 11
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 3
physical id\t: 0

processor\t: 12
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 4
physical id\t: 0

processor\t: 13
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 5
physical id\t: 0

processor\t: 14
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 6
physical id\t: 0

processor\t: 15
vendor_id\t: AuthenticAMD
cpu family\t: 26
model\t\t: 68
model name\t: AMD Ryzen 9 9950X3D 16-Core Processor
stepping\t: 2
core id\t\t: 7
physical id\t: 0
"""

CPUINFO_SINGLE_CCD_NO_SMT = """\
processor\t: 0
vendor_id\t: AuthenticAMD
cpu family\t: 25
model\t\t: 33
model name\t: AMD Ryzen 7 5800X 8-Core Processor
stepping\t: 2
core id\t\t: 0
physical id\t: 0

processor\t: 1
vendor_id\t: AuthenticAMD
cpu family\t: 25
model\t\t: 33
model name\t: AMD Ryzen 7 5800X 8-Core Processor
stepping\t: 2
core id\t\t: 1
physical id\t: 0

processor\t: 2
vendor_id\t: AuthenticAMD
cpu family\t: 25
model\t\t: 33
model name\t: AMD Ryzen 7 5800X 8-Core Processor
stepping\t: 2
core id\t\t: 2
physical id\t: 0

processor\t: 3
vendor_id\t: AuthenticAMD
cpu family\t: 25
model\t\t: 33
model name\t: AMD Ryzen 7 5800X 8-Core Processor
stepping\t: 2
core id\t\t: 3
physical id\t: 0
"""

CPUINFO_INTEL_10CORE_SMT = """\
processor\t: 0
vendor_id\t: GenuineIntel
cpu family\t: 6
model\t\t: 167
model name\t: 11th Gen Intel(R) Core(TM) i9-10900K @ 3.70GHz
stepping\t: 1
core id\t\t: 0
physical id\t: 0

processor\t: 1
vendor_id\t: GenuineIntel
cpu family\t: 6
model\t\t: 167
model name\t: 11th Gen Intel(R) Core(TM) i9-10900K @ 3.70GHz
stepping\t: 1
core id\t\t: 1
physical id\t: 0

processor\t: 2
vendor_id\t: GenuineIntel
cpu family\t: 6
model\t\t: 167
model name\t: 11th Gen Intel(R) Core(TM) i9-10900K @ 3.70GHz
stepping\t: 1
core id\t\t: 0
physical id\t: 0

processor\t: 3
vendor_id\t: GenuineIntel
cpu family\t: 6
model\t\t: 167
model name\t: 11th Gen Intel(R) Core(TM) i9-10900K @ 3.70GHz
stepping\t: 1
core id\t\t: 1
physical id\t: 0
"""

CPUINFO_X3D_SINGLE_CCD = """\
processor\t: 0
vendor_id\t: AuthenticAMD
cpu family\t: 25
model\t\t: 33
model name\t: AMD Ryzen 7 7800X3D 8-Core Processor
stepping\t: 2
core id\t\t: 0
physical id\t: 0

processor\t: 1
vendor_id\t: AuthenticAMD
cpu family\t: 25
model\t\t: 33
model name\t: AMD Ryzen 7 7800X3D 8-Core Processor
stepping\t: 2
core id\t\t: 1
physical id\t: 0

processor\t: 2
vendor_id\t: AuthenticAMD
cpu family\t: 25
model\t\t: 33
model name\t: AMD Ryzen 7 7800X3D 8-Core Processor
stepping\t: 2
core id\t\t: 0
physical id\t: 0

processor\t: 3
vendor_id\t: AuthenticAMD
cpu family\t: 25
model\t\t: 33
model name\t: AMD Ryzen 7 7800X3D 8-Core Processor
stepping\t: 2
core id\t\t: 1
physical id\t: 0
"""


def _gen_cpuinfo(family: int, model: int, name: str, cores: list[tuple[int, int]]) -> str:
    """Generate mock /proc/cpuinfo text.

    cores: list of (core_id, physical_id) tuples. Each gets one processor entry.
    """
    lines = []
    for proc_id, (core_id, phys_id) in enumerate(cores):
        lines.append(
            f"processor\t: {proc_id}\n"
            f"vendor_id\t: AuthenticAMD\n"
            f"cpu family\t: {family}\n"
            f"model\t\t: {model}\n"
            f"model name\t: {name}\n"
            f"stepping\t: 2\n"
            f"core id\t\t: {core_id}\n"
            f"physical id\t: {phys_id}\n"
        )
    return "\n".join(lines) + "\n"


# Zen 1 Summit Ridge (1700) — family 23, model 1, 8 cores single CCD
CPUINFO_ZEN1_SUMMIT_RIDGE = _gen_cpuinfo(
    23,
    0x01,
    "AMD Ryzen 7 1700 Eight-Core Processor",
    [(i, 0) for i in range(8)],
)

# Zen+ Pinnacle Ridge (2600) — family 23, model 8, 6 cores
CPUINFO_ZEN_PLUS = _gen_cpuinfo(
    23,
    0x08,
    "AMD Ryzen 5 2600 Six-Core Processor",
    [(i, 0) for i in range(6)],
)

# Zen 3 Cezanne APU (5700G) — family 25, model 0x50, 8 cores single CCD
CPUINFO_ZEN3_CEZANNE_APU = _gen_cpuinfo(
    25,
    0x50,
    "AMD Ryzen 7 5700G with Radeon Graphics",
    [(i, 0) for i in range(8)],
)

# Zen 4 X3D single-CCD (7800X3D) — family 25, model 0x61, 8 cores
CPUINFO_ZEN4_7800X3D = _gen_cpuinfo(
    25,
    0x61,
    "AMD Ryzen 7 7800X3D 8-Core Processor",
    [(i, 0) for i in range(8)],
)

# Zen 4 X3D dual-CCD (7950X3D) — family 25, model 0x61, 16 cores (8+8)
CPUINFO_ZEN4_7950X3D = _gen_cpuinfo(
    25,
    0x61,
    "AMD Ryzen 9 7950X3D 16-Core Processor",
    [(i, 0) for i in range(8)] + [(i, 0) for i in range(8)],
)

# Zen 4 Phoenix APU (7840U) — family 25, model 0x74, 8 cores
CPUINFO_ZEN4_PHOENIX_APU = _gen_cpuinfo(
    25,
    0x74,
    "AMD Ryzen 7 7840U w/ Radeon 780M Graphics",
    [(i, 0) for i in range(8)],
)

# Zen 4 Storm Peak ThreadRipper (7980X) — family 25, model 0x18, 64 cores (8 CCDs)
CPUINFO_ZEN4_STORM_PEAK = _gen_cpuinfo(
    25,
    0x18,
    "AMD Ryzen Threadripper PRO 7980X 64-Core Processor",
    [(i % 8, 0) for i in range(64)],
)

# Zen 5 harvested (9900X) — family 26, model 0x44, 12 cores (6+6)
# Kernel renumbers: CCD0 cores 0-5, CCD1 cores 8-13 (skipping 6,7)
CPUINFO_ZEN5_9900X_HARVESTED = _gen_cpuinfo(
    26,
    0x44,
    "AMD Ryzen 9 9900X 12-Core Processor",
    [(i, 0) for i in range(6)] + [(i, 0) for i in range(8, 14)],
)

# Zen 5 Strix Point APU — family 26, model 0x24, 12 cores
CPUINFO_ZEN5_STRIX_POINT = _gen_cpuinfo(
    26,
    0x24,
    "AMD Ryzen AI 9 HX 370",
    [(i, 0) for i in range(12)],
)

# Zen 5 Shimada Peak ThreadRipper — family 26, different SMU cmds
CPUINFO_ZEN5_SHIMADA_PEAK = _gen_cpuinfo(
    26,
    0x44,
    "AMD Ryzen Threadripper 9980X 64-Core Processor",
    [(i % 8, 0) for i in range(64)],
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_sysfs(tmp_path):
    """Factory to create mock sysfs directory trees."""

    def _make_sysfs_tree(structure: dict, base: Path | None = None) -> Path:
        root = base or tmp_path / "sysfs"
        root.mkdir(parents=True, exist_ok=True)
        _write_tree(root, structure)
        return root

    return _make_sysfs_tree


def _write_tree(base: Path, tree: dict) -> None:
    for name, content in tree.items():
        path = base / name
        if isinstance(content, dict):
            path.mkdir(parents=True, exist_ok=True)
            _write_tree(path, content)
        elif isinstance(content, bytes):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(content))


def build_topology(
    cpuinfo_text: str,
    num_ccds: int = 1,
    l3_sizes: dict[int, str] | None = None,
) -> CPUTopology:
    """Build a CPUTopology from mock cpuinfo text by parsing it with the real parser.

    This patches file I/O so the real _parse_cpuinfo works on our fake data.
    Does NOT call _parse_sysfs or _detect_ccd_layout (those need sysfs mocking).
    """
    from corecycler.engine.topology import _parse_cpuinfo

    topo = CPUTopology()

    from unittest.mock import patch

    with patch("corecycler.engine.topology.CPUINFO", new_callable=lambda: MagicMock()):
        import corecycler.engine.topology as tmod

        orig_cpuinfo = tmod.CPUINFO
        mock_path = MagicMock()
        mock_path.exists.return_value = True
        mock_path.read_text.return_value = cpuinfo_text
        tmod.CPUINFO = mock_path
        try:
            _parse_cpuinfo(topo)
        finally:
            tmod.CPUINFO = orig_cpuinfo

    # build PhysicalCore entries manually (since we skip sysfs)
    # collect unique physical cores first, then assign CCDs
    core_lcpus: dict[int, tuple[int, ...]] = {}
    for lcpu in topo.logical_map.values():
        pc = lcpu.physical_core
        if pc not in core_lcpus:
            core_lcpus[pc] = lcpu.core_cpus

    sorted_cores = sorted(core_lcpus.keys())
    for pc in sorted_cores:
        topo.cores[pc] = PhysicalCore(
            core_id=pc,
            ccd=None,
            ccx=None,
            logical_cpus=core_lcpus[pc],
        )

    topo.ccds = num_ccds
    return topo


@pytest.fixture
def topo_dual_ccd_x3d():
    """Topology fixture: 8-core dual-CCD X3D with SMT (16 logical)."""
    topo = build_topology(CPUINFO_DUAL_CCD_SMT, num_ccds=2)
    # assign CCD manually: cores 0-3 = CCD0, cores 4-7 = CCD1
    for pc in topo.cores.values():
        ccd = 0 if pc.core_id < 4 else 1
        object.__setattr__(pc, "ccd", ccd)
    return topo


@pytest.fixture
def topo_single_ccd():
    """Topology fixture: 4-core single CCD, no SMT."""
    return build_topology(CPUINFO_SINGLE_CCD_NO_SMT, num_ccds=1)


@pytest.fixture
def topo_intel():
    """Topology fixture: 2-core Intel with SMT (4 logical)."""
    return build_topology(CPUINFO_INTEL_10CORE_SMT, num_ccds=1)


@pytest.fixture
def mock_backend():
    """A controllable mock StressBackend."""

    class ControllableMockBackend(StressBackend):
        name = "mock"

        def __init__(self):
            self.should_pass = True
            self.error_message = None
            self.prepared_dirs: list[Path] = []
            self.cleaned_dirs: list[Path] = []
            self.commands_generated: list[list[str]] = []
            self._available = True

        def is_available(self) -> bool:
            return self._available

        def get_command(self, config: StressConfig, work_dir: Path) -> list[str]:
            cmd = ["echo", "mock-stress"]
            self.commands_generated.append(cmd)
            return cmd

        def parse_output(self, stdout: str, stderr: str, returncode: int) -> tuple[bool, str | None]:
            return self.should_pass, self.error_message

        def get_supported_modes(self) -> list[StressMode]:
            return [StressMode.SSE, StressMode.AVX, StressMode.AVX2]

        def prepare(self, work_dir: Path, config: StressConfig) -> None:
            work_dir.mkdir(parents=True, exist_ok=True)
            self.prepared_dirs.append(work_dir)

        def cleanup(self, work_dir: Path, *, preserve_on_error: bool = False) -> None:
            self.cleaned_dirs.append(work_dir)

    return ControllableMockBackend()


@pytest.fixture
def zen3_commands():
    return SMUCommandSet(
        generation=CPUGeneration.ZEN3_VERMEER,
        set_co_cmd=0x35,
        get_co_cmd=0x48,
        set_all_co_cmd=0x36,
        mailbox="mp1",
        co_range=(-30, 30),
        encoding_scheme="zen3",
    )


@pytest.fixture
def zen5_commands():
    return SMUCommandSet(
        generation=CPUGeneration.ZEN5_GRANITE_RIDGE,
        set_co_cmd=0x06,
        get_co_cmd=0xD5,
        set_all_co_cmd=0x07,
        mailbox="rsmu",
        co_range=(-60, 10),
        encoding_scheme="zen4_5",
        set_boost_limit_cmd=0x70,
        get_boost_limit_cmd=0x6E,
    )


@pytest.fixture
def mock_ryzen_smu_sysfs(tmp_path):
    """Create a mock ryzen_smu_drv sysfs tree that responds to reads/writes."""
    smu_dir = tmp_path / "ryzen_smu_drv"
    smu_dir.mkdir()

    # create sysfs files with default content
    (smu_dir / "smu_args").write_bytes(struct.pack("<6I", 0, 0, 0, 0, 0, 0))
    # status=1 means success
    (smu_dir / "rsmu_cmd").write_bytes(struct.pack("<I", 1))
    (smu_dir / "mp1_smu_cmd").write_bytes(struct.pack("<I", 1))
    (smu_dir / "pm_table").write_bytes(b"")

    return smu_dir


@pytest.fixture(autouse=True)
def tool_search_roots(monkeypatch):
    """External-tool resolution must not depend on what the dev box installed.

    Clears every CORECYCLER_<TOOL>_BIN override and the configured paths, and
    owns the well-known search roots: they start empty, so a real ~/y-cruncher
    on a developer's machine can never decide a test. A test that needs
    discovery appends the roots it wants to the yielded list.
    """
    from corecycler.config import tools

    for key in tools.TOOLS:
        monkeypatch.delenv(tools.env_var(key), raising=False)
    tools.set_configured_paths({})
    roots: list = []
    monkeypatch.setattr(tools, "search_roots", lambda: tuple(roots))
    yield roots
    tools.set_configured_paths({})


@pytest.fixture(autouse=True)
def no_trust_co_writes_env(monkeypatch):
    """A developer's CORECYCLER_TRUST_CO_WRITES must never switch tests into
    trust-writes mode; tests that cover the env fallback set it themselves."""
    monkeypatch.delenv("CORECYCLER_TRUST_CO_WRITES", raising=False)


@pytest.fixture(autouse=True)
def no_blocking_dialogs(monkeypatch):
    """A modal dialog in a test hangs the suite forever -- fail loudly instead.

    Tests that exercise the missing-tool prompt patch ensure_tool, _run_dialog
    or _browse themselves; anything else reaching the real Qt modal is a bug in
    the test, and a named failure beats a stuck run.
    """
    try:
        from corecycler.gui import tool_prompt
    except ImportError:
        return

    def refuse(*_args, **_kwargs):
        raise AssertionError(
            "a test reached the real modal tool prompt -- patch "
            "tool_prompt.ensure_tool (or _run_dialog/_browse) in that test"
        )

    monkeypatch.setattr(tool_prompt, "_run_dialog", refuse)
    monkeypatch.setattr(tool_prompt, "_browse", refuse)


@pytest.fixture
def exec_tmp_path(tmp_path):
    """A temp dir where a chmod +x file really is executable.

    Tool resolution asks the kernel (os.access X_OK), which honours a noexec
    mount -- and /tmp is noexec on some systems, so pytest's tmp_path cannot
    hold a test binary there. Fall back to a scratch dir beside the repo.
    """
    import os
    import tempfile

    probe = tmp_path / ".exec-probe"
    probe.write_text("")
    probe.chmod(0o700)
    executable = os.access(probe, os.X_OK)
    probe.unlink()
    if executable:
        yield tmp_path
        return
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".exec-scratch-") as scratch:
        yield Path(scratch)


@pytest.fixture
def on_path(monkeypatch):
    """Declare exactly which tool names PATH resolves, and to what."""
    from corecycler.config import tools

    def install(mapping: dict[str, str]):
        monkeypatch.setattr(tools.shutil, "which", lambda name: mapping.get(name))

    return install


@pytest.fixture(autouse=True)
def assume_rebooted(monkeypatch):
    """Resume-time crash detection is gated on an actual reboot since the
    session's last write (tuner.engine._rebooted_since). A test process never
    rebooted, so default the gate to "rebooted" here; tests covering the
    no-reboot path override it explicitly.
    """
    import corecycler.tuner.engine as engine_mod

    real = engine_mod._rebooted_since
    monkeypatch.setattr(engine_mod, "_rebooted_since", lambda *a, **k: True)
    return real


@pytest.fixture(autouse=True)
def no_real_forensics(monkeypatch):
    """Resume runs a kernel-journal harvest (journalctl) on the host. Tests
    must stay hermetic: a dev machine's real journal could contain real MCE
    lines and nondeterministically penalize cores mid-test. Default to a
    clean, available harvest; forensics tests set engine._forensics directly.
    """
    import corecycler.tuner.engine as engine_mod

    monkeypatch.setattr(engine_mod, "harvest_kernel_mce", lambda since, timeout=15.0: ([], True))


@pytest.fixture(autouse=True)
def synthetic_memory_budget(monkeypatch, tmp_path_factory):
    """The memory stage sizes its stressors from the live machine
    (tuner.engine.memory_budget reads /proc/meminfo and the cgroup tree, and
    the containment probe launches a scope to learn the lanes' cgroup). A unit
    test never reads the real box: the real budget reader runs against an
    injected 32 GB desktop with 28 GB available and no cgroup limit, and the
    lanes' cgroup is unknown. Budget tests inject their own machines. Returns
    the injected bases and ``budget_for(instances, minimum)`` so a test can
    derive its expectations from the same machine.
    """
    import corecycler.tuner.engine as engine_mod
    from corecycler.engine.memory_budget import memory_budget as real_budget

    root = tmp_path_factory.mktemp("synthetic-machine")
    proc = root / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "meminfo").write_text(f"MemTotal:       {32 * 1024 * 1024} kB\nMemAvailable:   {28 * 1024 * 1024} kB\n")
    (proc / "self" / "cgroup").write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice\n")
    cgroup = root / "cgroup"
    cgroup.mkdir()

    def fake(instances, launch_minimum_mb, *, lane_cgroup=None, **_kw):
        return real_budget(instances, launch_minimum_mb, lane_cgroup=lane_cgroup, proc_base=proc, cgroup_base=cgroup)

    monkeypatch.setattr(engine_mod, "memory_budget", fake)
    monkeypatch.setattr(engine_mod, "lane_cgroup_parent", lambda: None)
    return SimpleNamespace(proc_base=proc, cgroup_base=cgroup, budget_for=fake)


@pytest.fixture(autouse=True)
def assume_clean_shutdown(monkeypatch):
    """Resume probes the host journal to tell a freeze from a deliberate
    reboot (tuner.engine.last_boot_ended_cleanly). Default it to clean so the
    unattributed-incident gate stays quiet; incident tests override with False.
    """
    import corecycler.tuner.engine as engine_mod

    monkeypatch.setattr(engine_mod, "last_boot_ended_cleanly", lambda timeout=15.0: True)


@pytest.fixture(autouse=True)
def isolated_service_state(tmp_path, monkeypatch):
    """The background-service lock, requests and the app settings live in a
    per-test folder: never the real ones (a real session may be running)."""
    from corecycler import service
    from corecycler.config import settings

    monkeypatch.delenv("CORECYCLER_USER", raising=False)
    monkeypatch.setattr(service, "state_dir", lambda: tmp_path / "service-state")
    monkeypatch.setattr(settings, "CONFIG_DIR", tmp_path / "config")
    from corecycler.profiles import results

    monkeypatch.setattr(results, "profiles_dir", lambda: tmp_path / "profiles")
    from corecycler.profiles import workload

    monkeypatch.setattr(workload, "profiles_dir", lambda: tmp_path / "profiles")
    yield tmp_path / "service-state"


@pytest.fixture(autouse=True)
def isolated_clock_caps(tmp_path, monkeypatch):
    """The clock-cap record (and its lock file) lives in a per-test folder,
    never the real per-user one, and the default sysfs is a missing folder:
    a test can never cap or restore the machine's own CPUs."""
    from corecycler.engine import freq_cap

    monkeypatch.setattr(freq_cap, "default_state_path", lambda: tmp_path / "clock-caps" / "freq_caps.json")
    monkeypatch.setattr(freq_cap.FreqCapper.__init__, "__defaults__", (tmp_path / "no-sysfs", None))


@pytest.fixture(autouse=True)
def no_real_igpu_startup_cap(monkeypatch):
    """The iGPU startup-cap hint reads /etc and systemctl: never in tests."""
    from corecycler.gui.widgets import limit_hint

    monkeypatch.setattr(limit_hint, "_read_igpu_boot", lambda: None)
    monkeypatch.setattr(limit_hint, "_IGPU_BOOT", [None])


@pytest.fixture(autouse=True)
def isolated_boot_profile(tmp_path, monkeypatch):
    """The boot profile record and units resolve under a per-test root, never /etc."""
    from corecycler.power import boot_profile

    monkeypatch.setattr(boot_profile, "ROOT", tmp_path / "boot-root")


@pytest.fixture(autouse=True)
def isolated_igpu_boot(tmp_path, monkeypatch):
    """The iGPU startup cap files and the re-check target resolve under a per-test root, never /etc or /run."""
    from corecycler.power import igpu_boot

    monkeypatch.setattr(igpu_boot, "ROOT", tmp_path / "igpu-root")


@pytest.fixture(autouse=True)
def isolated_zensmu_remembered(tmp_path, monkeypatch):
    """Values the ZenSMU tab remembers for this boot go to a per-test file."""
    from corecycler.gui import zensmu_tab

    monkeypatch.setattr(zensmu_tab, "_remembered_path", lambda: tmp_path / "zensmu-set.json")


@pytest.fixture(autouse=True, scope="session")
def _qt_gui_app():
    """Create the QApplication before any test can create a bare QCoreApplication.

    The CLI code makes a QCoreApplication when none exists; a later widget test would
    then get that instead of a QApplication and Qt aborts the whole run.
    """
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        yield None
        return
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _no_real_fan_service(monkeypatch):
    """A CoolerControl service on this machine, and the user's token for it, stay out of every test."""
    from corecycler.power import coolercontrol

    monkeypatch.setattr(coolercontrol, "PORT", 1)
    monkeypatch.setattr(coolercontrol, "load_token", lambda: "")


@pytest.fixture(autouse=True)
def _hardware_access_assumed(monkeypatch):
    """Tests run as a normal user on a machine that may or may not have the
    hardware access setup: privileged GUI actions must not open the setup
    dialog, and zensmu/systemctl must not route through a real installed
    helper. Tests of the access code restore the originals themselves."""
    import corecycler.access as acc

    monkeypatch.setattr(acc, "use_helper", lambda root=None: None)
    monkeypatch.setattr(acc, "in_group", lambda: True, raising=False)
    try:
        import corecycler.gui.access_dialog as ad
    except Exception:  # Qt not available: no GUI gate to stub
        return
    monkeypatch.setattr(ad, "ensure_access", lambda parent, reason: True)


# Tests must never reach real hardware. On a machine where hardware access is
# set up, the system's privileged tools work without a password, so starting
# one of them (or writing under /sys or /dev) is refused here; code under test
# sees a missing tool or a permission error. Fakes in test folders still run.
_REAL_TOOLS = frozenset(
    {
        "pkexec",
        "sudo",
        "zensmu",
        "zenwatt-hw",
        "zenwatt-admin",
        "zenwatt-extreme",
        "ryzenadj",
        "powerprofilesctl",
        "systemctl",
        "cpupower",
        "modprobe",
        "rmmod",
        "notify-send",
        "gio",
    }
)
_SYSTEM_DIRS = ("/usr/", "/bin/", "/sbin/", "/lib/", "/opt/", "/snap/")
_real_popen_init = subprocess.Popen.__init__
_real_open = builtins.open


def _is_real_tool(argv) -> bool:
    first = argv if isinstance(argv, str | bytes | os.PathLike) else (argv[0] if argv else "")
    first = os.fsdecode(first).split()[0] if isinstance(argv, str | bytes) else os.fsdecode(first)
    if os.path.basename(first) not in _REAL_TOOLS:
        return False
    if os.sep not in first:
        first = shutil.which(first) or ""
    return first.startswith(_SYSTEM_DIRS)


def _guarded_popen_init(self, args, *a, **kw):
    if _is_real_tool(args):
        raise FileNotFoundError(f"tests may not run the real {args!r}")
    _real_popen_init(self, args, *a, **kw)
    started_programs.limit(self.pid)


def _guarded_open(file, mode="r", *a, **kw):
    if isinstance(file, str | bytes | os.PathLike) and any(c in str(mode) for c in "wax+"):
        path = os.path.realpath(os.fsdecode(file))
        if path.startswith(("/sys/", "/proc/sys/", "/dev/cpu/", "/dev/mem", "/dev/port", "/dev/nvme", "/dev/sd")):
            raise PermissionError(f"tests may not write {path}")
    return _real_open(file, mode, *a, **kw)


subprocess.Popen.__init__ = _guarded_popen_init
builtins.open = _guarded_open
started_programs.adopt()
started_programs.stop_with_the_tests()


@pytest.fixture(autouse=True)
def _programs_end_with_their_test():
    """Whatever a test left running is stopped, also after a time limit or a failed check."""
    before = started_programs.running()
    yield
    started_programs.stop(keep=before)
    started_programs.reap_adopted(before)


@pytest.fixture(autouse=True)
def _helper_batch_off(monkeypatch):
    """Batching depends on the helper installed on this machine: off unless a test turns it on."""
    from corecycler import systemd_files

    monkeypatch.setattr(systemd_files, "_helper_can_batch", lambda: False)


@pytest.fixture(autouse=True)
def _no_real_leftover_clean_up(monkeypatch):
    """The start-up clean-up asks systemd for leftover loads, and the iGPU tab puts
    a clock back: neither may reach this machine. Their own tests pass stand-ins."""
    from corecycler.engine import containment
    from corecycler.tuner import igpu_guard, igpu_tuner

    monkeypatch.setattr(containment, "stop_leftover_scopes", lambda *a, **k: "")
    monkeypatch.setattr(containment, "stop_scope", lambda *a, **k: None)
    monkeypatch.setattr(igpu_guard, "start", lambda *a, **k: None)  # it would write to the real iGPU
    monkeypatch.setattr(igpu_tuner, "_set_cap", lambda mhz: (False, "not in tests"))
    monkeypatch.setattr(igpu_tuner, "_reset_cap", lambda: (False, "not in tests"))


@pytest.fixture(autouse=True)
def _limits_before_a_session_stay_in_the_test(monkeypatch, tmp_path):
    """The record of earlier power limits is per test, and nothing is written back to this machine."""
    from corecycler.tuner.session_limits import LimitsBefore

    monkeypatch.setattr(
        LimitsBefore, "path", property(lambda self: self._path or tmp_path / f"limits-before-{self.owner}.json")
    )
    from corecycler.tuner.cores_before import CoresBefore

    monkeypatch.setattr(CoresBefore, "path", property(lambda self: self._path or tmp_path / self.NAME))
    real = LimitsBefore._write
    monkeypatch.setattr(
        LimitsBefore, "_write", lambda self, want, ask: real(self, want, ask) if self._zen else (False, "not in tests")
    )


@pytest.fixture(autouse=True)
def _engines_end_with_their_test(monkeypatch):
    """A tuner step still queued in Qt when a test ends must not run in the next
    test that has an event loop: its database is closed by then."""
    from corecycler.tuner.engine import TunerEngine

    made = []
    real = TunerEngine.__init__

    def tracked(self, *args, **kwargs):
        made.append(self)
        real(self, *args, **kwargs)

    monkeypatch.setattr(TunerEngine, "__init__", tracked)
    yield
    for engine in made:
        engine._abort_requested = True
