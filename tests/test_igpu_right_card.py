"""With a separate graphics card next to the processor's own, only the latter is tested."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from corecycler.engine import gpu_monitor as gm
from corecycler.engine.backends import gpu_load as gl
from corecycler.power import igpu_clock
from corecycler.tuner import igpu_tuner as igt

OWN, OTHER = "0000:10:00.0", "0000:05:00.0"


@pytest.fixture
def cards(tmp_path, monkeypatch):
    """Built-in graphics as card0 and a separate card as card1."""
    drm = tmp_path / "drm"
    for i, (pci, did) in enumerate(((OWN, "0x164e"), (OTHER, "0x7550"))):
        dev = tmp_path / "pci" / pci
        dev.mkdir(parents=True)
        (dev / "vendor").write_text("0x1002\n")
        (dev / "device").write_text(did + "\n")
        for name in (f"card{i}", f"renderD{128 + i}"):
            (drm / name).mkdir(parents=True)
            (drm / name / "device").symlink_to(dev)
    monkeypatch.setattr(igpu_clock, "_DRM", drm)
    for name in ("device", "sure_device"):
        monkeypatch.setattr(igpu_clock.IgpuClock, name, lambda _s: drm / "card0" / "device")
    return drm


def _fdinfo(proc, pid, **ns):
    """Kernel lines of a program that opened both cards; ``ns`` = graphics time on each."""
    base = proc / str(pid) / "fdinfo"
    base.mkdir(parents=True, exist_ok=True)
    for i, (pci, key) in enumerate(((OWN, "own"), (OTHER, "other"))):
        text = f"drm-driver:\tamdgpu\ndrm-client-id:\t{i}\ndrm-pdev:\t{pci}\n"
        text += f"drm-engine-gfx:\t{ns[key]} ns\n" if ns.get(key) else ""
        (base / str(i)).write_text(text)
        (base / f"{i}9").write_text(text)  # the same client through a second handle


def _run(tmp_path, own, other, seconds=100, fdinfo=True):
    """A load that runs ``seconds``; own/other: the share of that time each card worked."""
    now = [0.0]
    proc = tmp_path / "proc"
    seen = {}

    class Tool:
        pid = 7

        def poll(self):
            now[0] += 0.5
            if fdinfo:
                _fdinfo(proc, 7, own=int(own * now[0] * 1e9), other=int(other * now[0] * 1e9))
            if now[0] >= seconds:
                load._stop.set()
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    def popen(argv, **kw):
        seen.update(kw)
        return Tool()

    card = gl.Card(OWN, "1002", "164e")
    load = gl.GpuLoad(["vkmark"], popen=popen, clock=lambda: now[0], card=card, proc_root=proc)
    flag = threading.Event()
    load._stop = SimpleNamespace(is_set=flag.is_set, set=flag.set, wait=lambda _t=None: flag.is_set())
    load.start()
    load._thread.join(10)
    return load, seen, now[0]


def test_the_load_is_told_which_card_to_use(tmp_path):
    _load, seen, _ = _run(tmp_path, own=0.9, other=0)
    assert seen["env"]["DRI_PRIME"] == "pci-0000_10_00_0"
    assert seen["env"]["MESA_VK_DEVICE_SELECT"] == "1002:164e!"  # and no other card is offered


def test_no_other_way_to_a_graphics_card_is_offered(tmp_path, monkeypatch):
    """ROCm and CUDA do not listen to Mesa's choice, and the user's own settings can undo it."""
    monkeypatch.setenv("NODEVICE_SELECT", "1")
    monkeypatch.setenv("GGML_VK_VISIBLE_DEVICES", "1")
    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "0")
    monkeypatch.setenv("KEPT", "yes")
    monkeypatch.setenv("__NV_PRIME_RENDER_OFFLOAD", "1")
    monkeypatch.setenv("__GLX_VENDOR_LIBRARY_NAME", "nvidia")
    monkeypatch.setenv("VK_DRIVER_FILES", "/other.json")
    env = _run(tmp_path, own=0.9, other=0)[1]["env"]
    assert env["HIP_VISIBLE_DEVICES"] == env["CUDA_VISIBLE_DEVICES"] == "-1" and env["KEPT"] == "yes"
    assert "NODEVICE_SELECT" not in env and "GGML_VK_VISIBLE_DEVICES" not in env
    assert "__NV_PRIME_RENDER_OFFLOAD" not in env and "VK_DRIVER_FILES" not in env
    assert env["__GLX_VENDOR_LIBRARY_NAME"] == "mesa"


def test_work_on_a_card_of_another_make_is_seen(tmp_path):
    base = tmp_path / "7" / "fdinfo"
    base.mkdir(parents=True)
    text = f"drm-pdev:\t{OTHER}\ndrm-client-id:\t3\ndrm-engine-render:\t9000000000 ns\ndrm-engine-capacity-video:\t2\n"
    (base / "4").write_text(text)
    assert gl.seconds_per_card(7, tmp_path) == {OTHER: 9}


def test_a_load_on_another_card_ends_within_seconds(tmp_path):
    load, _, ran = _run(tmp_path, own=0, other=0.9)
    assert ran <= 5 and load.done.is_set()
    assert "another graphics card" in load.result().not_tested


def test_a_little_work_on_another_card_is_no_reason_to_stop(tmp_path):
    load, _, ran = _run(tmp_path, own=0.9, other=0.1)  # the picture goes to a screen on that card
    assert load.result().not_tested == "" and ran >= 100


def test_a_load_on_the_right_card_counts(tmp_path):
    load, _, ran = _run(tmp_path, own=0.9, other=0)
    assert load.result().not_tested == "" and ran >= 100


@pytest.mark.parametrize(("own", "other"), [(0, 0.9), (0.2, 0.9), (0, 0)])
def test_a_load_that_leaves_the_card_idle_ends_early_and_counts_for_nothing(tmp_path, own, other):
    load, _, ran = _run(tmp_path, own=own, other=other)
    assert "not tested" in load.result().not_tested and load.done.is_set() and ran < 60


def test_an_unknown_card_use_counts_for_nothing(tmp_path):
    """Also with one card: the load may have run on the processor cores instead."""
    load, _, _ = _run(tmp_path, 0, 0, fdinfo=False)
    assert "cannot be seen" in load.result().not_tested


def test_the_work_of_a_tool_started_by_a_script_is_seen(tmp_path):
    (tmp_path / "7" / "task" / "7").mkdir(parents=True)
    (tmp_path / "7" / "task" / "7" / "children").write_text("8 ")
    _fdinfo(tmp_path, 8, own=5_000_000_000, other=0)
    assert gl.card_seconds(7, OWN, tmp_path) == 5


@pytest.mark.parametrize(("worked", "verdict"), [(False, igt.PAUSE), (True, igt.FAIL)])
def test_a_lost_card_fails_the_value_only_when_it_was_the_own_one(tmp_path, worked, verdict):
    from tests.test_igpu_tuning import Hw

    hw = Hw(tmp_path)
    tuner = hw.tuner_for(hw.new())
    lost = gl.LoadResult(9, 1, 1, "VK_ERROR_DEVICE_LOST", "busy only 20% of the time, not tested", worked)
    load = SimpleNamespace(done=threading.Event(), result=lambda: lost)
    load.done.set()
    assert tuner._verdict([], None, load, 1_000_000.0, 1.0, 9).verdict == verdict


def test_no_result_when_the_card_was_idle(tmp_path):
    from tests.test_igpu_tuning import Hw

    hw = Hw(tmp_path)
    hw.tuner_for(hw.new())
    tuner = hw.tuner
    load = SimpleNamespace(done=threading.Event(), result=lambda: gl.LoadResult(60, None, 1, "", "not tested: idle"))
    load.done.set()
    out = tuner._verdict([], None, load, 1_000_000.0, 1.0, 60)
    assert out.verdict == igt.PAUSE and "idle" in out.reason


def test_the_card_comes_from_the_processors_own_graphics(cards):
    assert igt.own_card() == gl.Card(OWN, "1002", "164e")


def test_tuning_does_not_start_when_the_card_cannot_be_told_apart(cards, monkeypatch):
    for name in ("device", "sure_device"):
        monkeypatch.setattr(igpu_clock.IgpuClock, name, lambda _s: None)
    assert "which graphics" in igt.card_problem()
    (cards / "renderD129" / "device").unlink()
    (cards / "renderD129").rmdir()
    assert "were not found" in igt.card_problem()


LINE = "[ 12.5] amdgpu {}: amdgpu: ring gfx_0.0.0 timeout, signaled seq=1"


@pytest.mark.parametrize(
    ("line", "hit"),
    [
        (LINE.format(OWN), True),
        (LINE.format(OTHER), False),
        ("[ 12.5] amdgpu 0000:05:00.0: [drm] *ERROR* flip_done timed out", False),
        ("[ 12.5] [drm:amdgpu_job_timedout [amdgpu]] *ERROR* ring gfx timeout", True),  # it names no card
    ],
)
def test_an_error_of_the_other_card_is_not_this_ones(line, hit, monkeypatch):
    assert bool(gm.match_line(line, card=OWN)) is hit
    assert gm.match_line(line)  # without a known card every error counts
    monkeypatch.setattr(gm, "_lines_since", lambda *_a: [line])
    assert bool(gm.scan_since(0, card=OWN)) is hit
    seen = []
    src = SimpleNamespace(lines=lambda: iter([line]), close=lambda: None)
    mon = gm.GpuMonitor(seen.append, source=src, card=OWN)
    mon._read_kernel()
    assert (seen[0].kind == gm.KERNEL) is hit


# --- which card is the processor's own ----------------------------------------------------


def _card(tmp_path, n, *, kind, clock):
    """``kind``: gpu_metrics format (1 = a separate card, 2 or 3 = in the processor), None = the kernel does not say."""
    dev = tmp_path / "drm" / f"card{n}" / "device"
    dev.mkdir(parents=True)
    (tmp_path / "amdgpu").mkdir(exist_ok=True)
    (dev / "driver").symlink_to(tmp_path / "amdgpu")
    if kind is not None:
        (dev / "gpu_metrics").write_bytes(bytes([64, 0, kind, 0]))
    if clock:
        (dev / "pp_od_clk_voltage").write_text("OD_SCLK:\n")
    (dev / "hwmon" / "hwmon1").mkdir(parents=True)
    (dev / "hwmon" / "hwmon1" / "temp1_input").write_text(f"{40 + n}000\n")
    return dev


def _script_finds(tmp_path):
    """The start-up script's own search, on the same folders."""
    import subprocess

    from corecycler.access import zenwatt_helper as helper

    text = helper.IGPU_APPLY_SCRIPT
    body = text[text.index("find_dev() {") : text.index("\n}\n", text.index("find_dev() {")) + 3]
    run = subprocess.run(["bash", "-c", f'SYS="{tmp_path / "drm"}"\n{body}find_dev'], capture_output=True, text=True)
    return run.stdout.strip()


@pytest.mark.parametrize("own_first", [True, False])
@pytest.mark.parametrize("own_kind", [2, None])
@pytest.mark.parametrize("other_kind", [1, None])
def test_a_processor_without_clock_control_never_gives_the_other_card(tmp_path, own_first, own_kind, other_kind):
    own = _card(tmp_path, 0 if own_first else 1, kind=own_kind, clock=False)
    _card(tmp_path, 1 if own_first else 0, kind=other_kind, clock=True)
    clock = igpu_clock.IgpuClock(tmp_path / "drm")
    assert clock.find() is None and _script_finds(tmp_path) == ""
    known = own_kind is not None or other_kind is not None
    assert clock.device() == (own if known else None)  # its temperature is still watched
    if known:
        assert gm.read_gpu_temp(clock.device()) == (40 if own_first else 41)


@pytest.mark.parametrize("own_kind", [3, None])
def test_the_card_that_can_be_told_or_is_alone_is_found(tmp_path, own_kind):
    own = _card(tmp_path, 1, kind=own_kind, clock=True)
    _card(tmp_path, 0, kind=1, clock=True)
    assert igpu_clock.IgpuClock(tmp_path / "drm").find() == own and _script_finds(tmp_path) == str(own)


@pytest.mark.parametrize("beside", [None, 1])
def test_a_card_that_is_only_guessed_is_never_tested(tmp_path, monkeypatch, beside):
    """The processor's own graphics are switched off, and an old kernel does not say what the card is."""
    dev = _card(tmp_path, 0, kind=None, clock=True)
    (dev / "vendor").write_text("0x1002\n")
    (dev / "device").write_text("0x67df\n")
    if beside is not None:
        _card(tmp_path, 1, kind=beside, clock=True)
    monkeypatch.setattr(igpu_clock, "_DRM", tmp_path / "drm")
    assert igpu_clock.IgpuClock().device() == dev  # enough for its clock, not for a test result
    assert igt.own_card() is None and "own" in igt.card_problem()
    monkeypatch.setattr(gl, "pick_tool", lambda *_a: gl.LoadTool("vkmark", "/bin/true", ("/bin/true",)))
    with pytest.raises(RuntimeError, match="own"):
        igt.default_factories(igt.IgpuTuneConfig())


def test_the_other_graphics_are_the_processors_when_the_kernel_marks_cards(tmp_path):
    own = _card(tmp_path, 0, kind=None, clock=False)
    (_card(tmp_path, 1, kind=None, clock=True) / "board_info").write_text("type : cem\n")
    assert igpu_clock.IgpuClock(tmp_path / "drm").sure_device() == own
