"""With a separate graphics card next to the processor's own, only the latter is tested."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from corecycler.engine import gpu_monitor as gm
from corecycler.engine.backends import gpu_load as gl
from corecycler.power import igpu_clock
from corecycler.tuner import igpu_tuner as igt

OWN, OTHER = "0000:76:00.0", "0000:03:00.0"


@pytest.fixture
def cards(tmp_path, monkeypatch):
    """Built-in graphics as card0 and a separate card as card1."""
    drm = tmp_path / "drm"
    for i, (pci, did) in enumerate(((OWN, "0x13c0"), (OTHER, "0x7551"))):
        dev = tmp_path / "pci" / pci
        dev.mkdir(parents=True)
        (dev / "vendor").write_text("0x1002\n")
        (dev / "device").write_text(did + "\n")
        for name in (f"card{i}", f"renderD{128 + i}"):
            (drm / name).mkdir(parents=True)
            (drm / name / "device").symlink_to(dev)
    monkeypatch.setattr(igpu_clock, "_DRM", drm)
    monkeypatch.setattr(igpu_clock.IgpuClock, "find", lambda _s: drm / "card0" / "device")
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


def _run(tmp_path, own, other, seconds=100, fdinfo=True, required=True):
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

    card = gl.Card(OWN, "1002", "13c0", required)
    load = gl.GpuLoad(["vkmark"], popen=popen, clock=lambda: now[0], card=card, proc_root=proc)
    flag = threading.Event()
    load._stop = SimpleNamespace(is_set=flag.is_set, set=flag.set, wait=lambda _t=None: flag.is_set())
    load.start()
    load._thread.join(10)
    return load, seen, now[0]


def test_the_load_is_told_which_card_to_use(tmp_path):
    _load, seen, _ = _run(tmp_path, own=0.9, other=0)
    assert seen["env"]["DRI_PRIME"] == "pci-0000_76_00_0"
    assert seen["env"]["MESA_VK_DEVICE_SELECT"] == "1002:13c0!"  # and no other card is offered


def test_a_load_on_the_right_card_counts(tmp_path):
    load, _, ran = _run(tmp_path, own=0.9, other=0)
    assert load.result().not_tested == "" and ran >= 100


@pytest.mark.parametrize(("own", "other"), [(0, 0.9), (0.2, 0.9), (0, 0)])
def test_a_load_that_leaves_the_card_idle_ends_early_and_counts_for_nothing(tmp_path, own, other):
    load, _, ran = _run(tmp_path, own=own, other=other)
    assert "not tested" in load.result().not_tested and load.done.is_set() and ran < 60


@pytest.mark.parametrize("required", [True, False])
def test_an_unknown_card_use_only_counts_where_there_is_one_card(tmp_path, required):
    load, _, _ = _run(tmp_path, 0, 0, fdinfo=False, required=required)
    assert bool(load.result().not_tested) is required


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
    assert igt.own_card() == gl.Card(OWN, "1002", "13c0", True)


def test_tuning_does_not_start_when_the_card_cannot_be_told_apart(cards, monkeypatch):
    monkeypatch.setattr(igpu_clock.IgpuClock, "find", lambda _s: None)
    assert "which graphics" in igt.card_problem()
    (cards / "renderD129" / "device").unlink()
    (cards / "renderD129").rmdir()
    assert igt.card_problem() == ""


LINE = "[ 12.5] amdgpu {}: amdgpu: ring gfx_0.0.0 timeout, signaled seq=1"


@pytest.mark.parametrize(
    ("line", "hit"),
    [
        (LINE.format(OWN), True),
        (LINE.format(OTHER), False),
        ("[ 12.5] amdgpu 0000:03:00.0: [drm] *ERROR* flip_done timed out", False),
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
