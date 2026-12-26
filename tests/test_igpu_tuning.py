"""iGPU Curve Optimizer tuning: monitor, load, search, crash recovery, CLI, service.

Everything is faked: zensmu, the load tool, the kernel log, the clock.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time

import pytest

from corecycler.engine import gpu_monitor as gm
from corecycler.engine.backends import gpu_load as gl
from corecycler.tuner import igpu_tuner as igt


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    import corecycler.config.paths as paths

    monkeypatch.setattr(paths, "user_home", lambda: tmp_path / "home")
    monkeypatch.setattr(igt, "LOAD_EXIT_GRACE_S", 0.01)


# --- fakes ------------------------------------------------------------------------------


class Zen:
    """Records every iGPU value written, and what the state file journaled at that moment."""

    def __init__(self, path=None, fail_zero=False):
        self.values: list[int] = []
        self.journal_at_write: list[object] = []
        self.path = path
        self.fail_zero = fail_zero

    def run_write(self, args, **_kw):
        assert args[:2] == ["co", "set"] and args[2] == "--igpu"
        v = int(args[3])
        self.values.append(v)
        if self.path is not None and v != 0:
            st = igt.load_state(self.path)
            self.journal_at_write.append(st.inflight["value"] if st and st.inflight else None)
        if v == 0 and self.fail_zero:
            return False, "smu busy"
        return True, "Done"

    def available(self):
        return True

    def capabilities(self):
        return frozenset({"igpu_co"})


class Load:
    def __init__(self, mixed, hw, value):
        self.mixed = mixed
        self.hw = hw
        self.value = value
        self.done = threading.Event()
        self.stops: list[bool] = []
        self.exit = None
        self.detail = ""

    def start(self):
        self.hw.loads.append(self)
        kind = igt.CONFIRM if self.mixed else igt.SOAK
        act = self.hw.script.get((kind, self.value), self.hw.script.get(self.value, "pass"))
        if act == "kernel":
            self.hw.monitor.on_warning(
                gm.GpuWarning(gm.KERNEL, "ring timeout", "amdgpu: ring gfx_0.0.0 timeout, signaled seq=1")
            )
        elif act == "temp":
            self.hw.monitor.on_warning(gm.GpuWarning(gm.TEMPERATURE, "GPU temperature 97 °C", ""))
        elif act in ("exit", "lost"):
            self.exit = 1
            self.detail = "VK_ERROR_DEVICE_LOST" if act == "lost" else "cannot open display"
            self.done.set()
        elif act == "stop":
            self.hw.tuner.request_stop()
        elif act == "pause":
            self.hw.pause_flag = True
        elif act == "boom":
            raise RuntimeError("load tool vanished")

    def stop(self, wait=True):
        self.stops.append(wait)

    def result(self):
        return gl.LoadResult(1.0, self.exit, 1, self.detail)


class Monitor:
    def __init__(self, on_warning, limit):
        self.on_warning = on_warning
        self.limit = limit
        self.last_temp = 60.0
        self.stopped = False

    def start(self):
        pass

    def stop(self):
        self.stopped = True


class Hw:
    def __init__(self, tmp_path, script=None, **cfg):
        self.path = tmp_path / "state" / igt.STATE_NAME
        self.zen = Zen(self.path)
        self.script = script or {}
        self.loads: list[Load] = []
        self.monitor = None
        self.tuner = None
        self.pause_flag = False
        self.t = 0.0
        self.boot = "boot-1"
        self.scan_hit = None  # what the log shows once a value is on record
        self.early_hit = None  # and before that
        self.results = tmp_path / "profiles"
        self.cap = None
        self.cap_writes: list[object] = []  # every cap the tuner set (None = reset to automatic)
        self.cap_fail: set = set()
        self.cap_times: list[float] = []
        self.power: list[list[int]] = []
        self.config = igt.IgpuTuneConfig(**{"soak_min": 5, "confirm_min": 20, **cfg})

    tick = 5000.0

    def clock(self):
        self.t += self.tick
        return self.t

    def load_factory(self, mixed):
        return Load(mixed, self, self.tuner.state.next_value)

    def monitor_factory(self, on_warning, limit):
        self.monitor = Monitor(on_warning, limit)
        return self.monitor

    def new(self):
        return igt.new_session(self.config, self.path, read_cap=lambda: self.cap, boot=lambda: self.boot)

    def set_cap(self, mhz):
        if mhz in self.cap_fail:
            return False, "write refused"
        self.cap_writes.append(mhz)
        self.cap_times.append(self.t)
        self.cap = mhz
        return True, "ok"

    def reset_cap(self):
        if None in self.cap_fail:
            return False, "reset refused"
        self.cap_writes.append(None)
        self.cap = None
        return True, "ok"

    def apply_power(self, watts):
        self.power.append(watts)
        return True, [f"Session power limits set to {'/'.join(map(str, watts))} W"]

    def scan(self, _since, after=None):
        st = igt.load_state(self.path)
        return self.scan_hit if st is not None and st.inflight else self.early_hit

    def tuner_for(self, st):
        self.tuner = igt.IgpuTuner(
            st,
            zen=self.zen,
            load_factory=self.load_factory,
            monitor_factory=self.monitor_factory,
            path=self.path,
            clock=self.clock,
            wall=lambda: 1_000_000.0,
            sleep=lambda _s: None,
            boot_id=lambda: self.boot,
            scan=self.scan,
            mark=lambda: 1.0,
            read_cap=lambda: self.cap,
            set_cap=self.set_cap,
            reset_cap=self.reset_cap,
            apply_power=self.apply_power,
            card_max=lambda: 2900,
            results_base=self.results,
            pause_requested=lambda: self.pause_flag,
        )
        return self.tuner

    def run(self, st=None):
        return self.tuner_for(st or self.new()).run()


def soaked(st):
    return [(t["kind"], t["value"], t["verdict"]) for t in st.tests]


# --- monitor -------------------------------------------------------------------------------


KERNEL_LINES = [
    ("[ 812.1] [drm:amdgpu_job_timedout [amdgpu]] *ERROR* ring gfx_0.0.0 timeout, signaled seq=1", "ring timeout"),
    ("[ 812.2] amdgpu 0000:c5:00.0: amdgpu: GPU reset begin!", "GPU reset"),
    ("[ 9.1] amdgpu 0000:c5:00.0: amdgpu: [gfxhub] page fault (src_id:0 ring:24 vmid:3)", "page fault"),
    ("[ 9.2] amdgpu 0000:c5:00.0: amdgpu: GCVM_L2_PROTECTION_FAULT_STATUS:0x00000000", None),
    ("[ 9.3] amdgpu 0000:c5:00.0: amdgpu:   VM_L2_PROTECTION_FAULT_STATUS:0x00301031", "VM protection fault"),
    ("[ 9.4] amdgpu 0000:c5:00.0: amdgpu: MES failed to respond to msg=MISC (WAIT_REG_MEM)", "MES failure"),
    ("[ 9.5] [drm:amdgpu_ring_test_helper [amdgpu]] *ERROR* ring kiq_0.2.1.0 test failed (-110)", "ring test failed"),
    ("[ 9.6] amdgpu 0000:c5:00.0: amdgpu: SMU: I'm not done with your previous command", "SMU failure"),
    ("[ 9.7] amdgpu 0000:c5:00.0: [drm] *ERROR* dc_dmub_srv_log_diagnostic_data", "amdgpu error"),
]


@pytest.mark.parametrize(("line", "label"), KERNEL_LINES)
def test_monitor_patterns(line, label):
    got = gm.match_line(line)
    if label is None:
        assert got in (None, "VM protection fault")  # GCVM_ lines also carry the fault name
    else:
        assert got == label


@pytest.mark.parametrize(
    "line",
    [
        "[ 1.0] amdgpu 0000:c5:00.0: amdgpu: SMU is initialized successfully!",
        "[ 2.0] usb 3-1: new high-speed USB device number 2",
        "[ 3.0] [drm] Initialized amdgpu 3.61.0 for 0000:c5:00.0",
    ],
)
def test_monitor_ignores_normal_lines(line):
    assert gm.match_line(line) is None


class Source:
    name = "fake"

    def __init__(self, lines, hold=False):
        self._lines = lines
        self._hold = hold
        self._closed = threading.Event()

    def lines(self):
        yield from self._lines
        if self._hold:
            self._closed.wait(5)

    def close(self):
        self._closed.set()


def _watch(**kw):
    got = []
    done = threading.Event()

    def on(w):
        got.append(w)
        done.set()

    m = gm.GpuMonitor(on, poll_s=0.01, **kw)
    m.start()
    done.wait(3)
    m.stop()
    return got, m


def test_monitor_reports_the_first_kernel_failure_once():
    got, m = _watch(
        source=Source(["[ 1.0] normal line", KERNEL_LINES[0][0], KERNEL_LINES[1][0]], hold=True),
    )
    assert len(got) == 1 and got[0].kind == gm.KERNEL and got[0].label == "ring timeout"
    assert "gfx_0.0.0" in got[0].line and m.warning is got[0]


def test_monitor_custom_patterns_are_injectable():
    got, _ = _watch(source=Source(["custom trouble here"], hold=True), patterns=[("mine", r"custom trouble")])
    assert got[0].label == "mine"


def test_monitor_temperature_limit():
    temps = iter([80.0, 94.0, 96.5])
    got, m = _watch(temp_reader=lambda: next(temps, 96.5), temp_limit_c=95)
    assert got[0].kind == gm.TEMPERATURE and "96" in got[0].label
    assert m.last_temp == 96.5


def test_monitor_reader_that_ends_is_a_warning():
    got, _ = _watch(source=Source(["[ 1.0] fine"]))
    assert got[0].kind == gm.MONITOR


def test_read_gpu_temp_takes_edge_and_junction(tmp_path):
    hw = tmp_path / "hwmon" / "hwmon3"
    hw.mkdir(parents=True)
    for i, (label, milli) in enumerate((("edge", 61000), ("junction", 72500), ("mem", 99000)), 1):
        (hw / f"temp{i}_label").write_text(label)
        (hw / f"temp{i}_input").write_text(str(milli))
    assert gm.read_gpu_temp(tmp_path) == 72.5
    assert gm.read_gpu_temp(None) is None


def test_scan_since_finds_a_survived_reset(monkeypatch):
    monkeypatch.setattr(gm, "read_kernel_log", lambda: None)
    out = subprocess.CompletedProcess(
        [], 0, stdout="[ 5.0] fine\n[ 6.0] amdgpu 0000:c5:00.0: amdgpu: GPU reset begin!\n"
    )
    calls = []

    def run(argv, **_kw):
        calls.append(argv)
        return out

    hit = gm.scan_since(1234.9, which=lambda _n: "/usr/bin/journalctl", run=run)
    assert hit.label == "GPU reset"
    assert "@1234" in calls[0] and "-b" in calls[0]
    assert gm.scan_since(1, which=lambda _n: None) is False


def test_scan_since_reads_the_kernel_log_when_the_journal_cannot_be_read(monkeypatch):
    booted = time.time() - time.monotonic()
    log = ["[    50.0] amdgpu 0000:c5:00.0: amdgpu: GPU reset begin!", "[   200.5] fine"]
    monkeypatch.setattr(gm, "read_kernel_log", lambda: list(log))
    assert gm.scan_since(booted + 100, which=lambda _n: None) is None  # that reset was before
    log.append("210.250000 amdgpu 0000:c5:00.0: amdgpu: GPU reset begin!")  # dmesg --time-format=raw
    assert gm.scan_since(booted + 100, which=lambda _n: None).label == "GPU reset"


def test_pick_source_prefers_a_readable_journal(tmp_path):
    ok = subprocess.CompletedProcess([], 0, stdout="[ 0.0] Linux version\n")
    empty = subprocess.CompletedProcess([], 0, stdout="")
    assert isinstance(gm.pick_source(lambda _n: "/bin/journalctl", lambda *a, **k: ok), gm.JournalSource)
    nothing = tmp_path / "kmsg"
    assert gm.pick_source(lambda _n: "/bin/journalctl", lambda *a, **k: empty, kmsg=nothing) is None


# --- load ------------------------------------------------------------------------------------


def test_find_tools_order_and_flags(tmp_path):
    model = tmp_path / "m.gguf"
    model.write_text("x")
    have = {"vkmark": "/usr/bin/vkmark", "glmark2-wayland": "/usr/bin/glmark2-wayland", "llama-bench": "/b/llama-bench"}
    tools = gl.find_tools(have.get, llama_model=str(model), headless=lambda _b: True, llama_gpu=lambda _b: True)
    assert list(tools) == [gl.VKMARK, gl.GLMARK2, gl.LLAMA]
    assert tools[gl.VKMARK].argv[1:] == (
        "--present-mode",
        "mailbox",
        "--run-forever",
        "--size",
        "3840x2160",
        "-b",
        "shading:shading=phong:duration=30",
        "-b",
        "effect2d:kernel=edge:duration=30",
        "--winsys",
        "headless",
    )
    assert tools[gl.GLMARK2].argv[1:] == ("--off-screen", "--size", "3840x2160", "--run-forever")
    assert tools[gl.LLAMA].argv[1:] == ("-m", str(model), "-ngl", "99", "-p", "512", "-n", "128")
    # without ggml's Vulkan backend llama-bench would run on the CPU: not offered
    assert gl.LLAMA not in gl.find_tools(have.get, llama_model=str(model), llama_gpu=lambda _b: False)
    assert gl.pick_tool(gl.AUTO, tools).key == gl.VKMARK
    # llama-bench needs a model file; nothing found disables the mode
    assert gl.LLAMA not in gl.find_tools(have.get, llama_model="", headless=lambda _b: False)
    assert gl.pick_tool(gl.AUTO, gl.find_tools(lambda _n: None)) is None
    lines = gl.doctor_lines(lambda _n: None)
    # without its headless part vkmark would open a 4K window on the desktop: not offered
    assert list(gl.find_tools(have.get, headless=lambda _b: False)) == [gl.GLMARK2]
    assert any("disabled" in line for line in lines)


class Proc:
    def __init__(self, code_after=None, code=0):
        self.polls = 0
        self.code_after = code_after
        self.code = code
        self.terminated = False

    def poll(self):
        self.polls += 1
        if self.terminated:
            return -15
        if self.code_after is not None and self.polls > self.code_after:
            return self.code
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return -15

    def kill(self):
        self.terminated = True


def test_load_restarts_a_tool_that_ends_cleanly_and_stops_on_request():
    procs = []

    def popen(argv, **_kw):
        procs.append(Proc(code_after=1, code=0) if len(procs) < 2 else Proc())
        return procs[-1]

    load = gl.GpuLoad(["vkmark"], popen=popen)
    load.start()
    for _ in range(100):
        if len(procs) >= 3:
            break
        threading.Event().wait(0.02)
    load.stop()
    assert load.done.is_set() and len(procs) == 3 and procs[-1].terminated
    assert load.result().exit_code is None and load.result().ok


def test_load_reports_a_tool_failure():
    def popen(argv, stderr=None, **_kw):
        stderr.write(b"vkmark: VK_ERROR_DEVICE_LOST\n")
        stderr.flush()
        return Proc(code_after=0, code=2)

    load = gl.GpuLoad(["vkmark"], popen=popen)
    load.start()
    assert load.done.wait(3)
    res = load.result()
    assert res.exit_code == 2 and not res.ok and res.device_lost


def test_mixed_load_alternates_bursts_and_gaps():
    procs = []
    t = {"now": 0.0}

    def clock():
        t["now"] += 10.0
        return t["now"]

    def popen(argv, **_kw):
        procs.append(Proc())
        return procs[-1]

    load = gl.GpuLoad(["glmark2"], mixed=True, popen=popen, clock=clock, heavy_s=15, gaps_s=(0.0,))
    load.start()
    for _ in range(100):
        if len(procs) >= 3:
            break
        threading.Event().wait(0.02)
    load.stop()
    assert len(procs) >= 3 and all(p.terminated for p in procs)


# --- config ------------------------------------------------------------------------------------


def test_config_limits():
    assert igt.IgpuTuneConfig().validate() == []
    assert igt.IgpuTuneConfig().floor == -15 and igt.IgpuTuneConfig().step == 2
    assert any("floor" in e for e in igt.IgpuTuneConfig(floor=-16).validate())
    assert igt.IgpuTuneConfig(floor=-20, allow_below_hard_floor=True).validate() == []
    assert any("floor" in e for e in igt.IgpuTuneConfig(floor=-31, allow_below_hard_floor=True).validate())
    assert any("step" in e for e in igt.IgpuTuneConfig(step=6).validate())
    assert any("step" in e for e in igt.IgpuTuneConfig(step=0).validate())
    assert any("start" in e for e in igt.IgpuTuneConfig(start=2).validate())
    assert any("load" in e for e in igt.IgpuTuneConfig(load="furmark").validate())
    cfg = igt.IgpuTuneConfig.from_json(json.dumps({"step": 3, "unknown": 1}))
    assert cfg.step == 3


# --- the search ---------------------------------------------------------------------------------


def test_clean_search_steps_to_the_floor_and_confirms(tmp_path):
    hw = Hw(tmp_path)
    assert hw.run() == igt.COMPLETED
    st = igt.load_state(hw.path)
    soaks = [v for k, v, r in soaked(st) if k == igt.SOAK]
    assert soaks == [0, -2, -4, -6, -8, -10, -12, -14, -15]
    assert soaked(st)[-1] == (igt.CONFIRM, -15, igt.PASS)
    assert st.result_value == -15
    assert min(hw.zen.values) == -15  # never below the floor
    assert hw.zen.values[-1] == 0
    assert [ld.mixed for ld in hw.loads] == [False] * 9 + [True]  # confirm runs the mixed load


def test_failure_backs_off_two_and_confirms_and_stores_the_result(tmp_path):
    from corecycler.profiles import results

    hw = Hw(tmp_path, script={-10: "kernel"})
    hw.cap = 2400
    assert hw.run() == igt.COMPLETED
    st = igt.load_state(hw.path)
    assert soaked(st)[-2:] == [(igt.SOAK, -10, igt.FAIL), (igt.CONFIRM, -8, igt.PASS)]
    assert "ring timeout" in st.tests[-2]["reason"]
    assert st.result_value == -8 and st.proven_igpu_mhz == 2400
    stored = results.load_store(hw.results)["gpu"]
    assert stored[-1]["offsets"] == {"igpu": -8} and stored[-1]["proven_igpu_mhz"] == 2400
    assert "failed at -10" in stored[-1]["tests"]


def test_auto_clock_records_the_card_max(tmp_path):
    hw = Hw(tmp_path, floor=-2)
    assert hw.run() == igt.COMPLETED
    assert igt.load_state(hw.path).proven_igpu_mhz == 2900


def test_confirm_failure_backs_off_again(tmp_path):
    hw = Hw(tmp_path, script={-10: "kernel", (igt.CONFIRM, -8): "kernel"})
    assert hw.run() == igt.COMPLETED
    st = igt.load_state(hw.path)
    assert soaked(st)[-3:] == [(igt.SOAK, -10, igt.FAIL), (igt.CONFIRM, -8, igt.FAIL), (igt.CONFIRM, -6, igt.PASS)]
    assert st.result_value == -6


def test_failure_at_stock_fails_the_session(tmp_path):
    hw = Hw(tmp_path, script={0: "kernel"})
    assert hw.run() == igt.FAILED
    assert "stock" in igt.load_state(hw.path).note


def test_failure_one_step_from_zero_keeps_zero(tmp_path):
    hw = Hw(tmp_path, script={-2: "kernel"})
    assert hw.run() == igt.COMPLETED
    st = igt.load_state(hw.path)
    assert st.result_value is None and st.result_id is None


def test_custom_step_and_start(tmp_path):
    hw = Hw(tmp_path, start=-4, step=3, floor=-12, script={-10: "kernel"})
    hw.run()
    st = igt.load_state(hw.path)
    assert [v for k, v, _ in soaked(st) if k == igt.SOAK] == [-4, -7, -10]
    assert st.result_value == -8


def test_first_warning_stops_load_writes_zero_and_records(tmp_path):
    hw = Hw(tmp_path, script={-4: "kernel"})
    st = hw.new()
    tuner = hw.tuner_for(st)
    st.next_value = -4
    out = tuner.run_slot(-4, igt.SOAK, 300)
    assert out.verdict == igt.FAIL and "gfx_0.0.0" in out.reason
    load = hw.loads[0]
    assert load.stops[0] is False  # signalled at once, without waiting
    i = hw.zen.values.index(-4)
    assert hw.zen.values[i + 1] == 0  # the warning path wrote 0 straight away
    assert hw.zen.values[-1] == 0 and hw.monitor.stopped


def test_value_is_journaled_before_it_is_written(tmp_path):
    hw = Hw(tmp_path, floor=-4)
    hw.run()
    assert [v for v in hw.zen.values if v] == [-2, -4, -4]
    assert hw.zen.journal_at_write == [-2, -4, -4]
    assert igt.load_state(hw.path).inflight is None


def test_temperature_pauses_without_penalising_the_value(tmp_path):
    hw = Hw(tmp_path, script={-6: "temp"})
    assert hw.run() == igt.PAUSED
    st = igt.load_state(hw.path)
    assert st.next_value == -6 and st.fail_bound is None and "temperature" in st.note.lower()
    assert hw.zen.values[-1] == 0


def test_load_tool_error_pauses_but_device_lost_fails(tmp_path):
    hw = Hw(tmp_path, script={-2: "exit"})
    assert hw.run() == igt.PAUSED
    st = igt.load_state(hw.path)
    assert st.next_value == -2 and "cannot open display" in st.note
    hw2 = Hw(tmp_path / "b", script={-2: "lost"})
    hw2.run()
    assert (igt.SOAK, -2, igt.FAIL) in soaked(igt.load_state(hw2.path))


def test_late_kernel_line_after_the_slot_fails_it(tmp_path):
    hw = Hw(tmp_path, floor=-2)
    hw.scan_hit = gm.GpuWarning(gm.KERNEL, "GPU reset", "amdgpu: GPU reset begin!")
    hw.run()
    assert soaked(igt.load_state(hw.path))[0] == (igt.SOAK, 0, igt.FAIL)


@pytest.mark.parametrize(("act", "status"), [("stop", igt.STOPPED), ("pause", igt.PAUSED)])
def test_stop_and_pause_write_zero_and_keep_the_value(tmp_path, act, status):
    hw = Hw(tmp_path, script={-4: act})
    assert hw.run() == status
    st = igt.load_state(hw.path)
    assert st.next_value == -4 and st.fail_bound is None and st.interrupted["value"] == -4
    assert hw.zen.values[-1] == 0 and hw.zen.values[-2] == 0


def test_an_error_mid_slot_still_writes_zero(tmp_path):
    hw = Hw(tmp_path, script={-2: "boom"})
    assert hw.run() == igt.PAUSED
    st = igt.load_state(hw.path)
    assert "vanished" in st.note and st.inflight is None
    assert hw.zen.values[-1] == 0 and hw.zen.values[-2] == 0


def test_a_clock_that_a_graphics_reset_changed_is_set_again_before_the_next_test(tmp_path):
    hw = Hw(tmp_path, floor=-4)
    hw.cap = 2200
    st = hw.new()
    tuner, caps = hw.tuner_for(st), []
    start = Load.start

    def reset_after(load):
        caps.append((load.value, hw.cap))
        start(load)
        hw.cap = None  # the reset put the clock back to automatic

    tuner._load_factory = lambda mixed: type("L", (Load,), {"start": reset_after})(mixed, hw, st.next_value)
    assert tuner.run() == igt.COMPLETED
    assert caps and {cap for _, cap in caps} == {2200}


def test_no_test_runs_when_the_session_clock_cannot_be_set_again(tmp_path):
    hw = Hw(tmp_path)
    hw.cap = 2200
    st = hw.new()
    tuner = hw.tuner_for(st)
    hw.cap, hw.cap_fail = None, {2200}
    out = tuner.run_slot(-4, igt.SOAK, 300)
    assert out.verdict == igt.PAUSE and "2200 MHz" in out.reason and "write refused" in out.reason
    assert hw.loads == [] and hw.zen.values == [] and st.inflight is None


def test_an_igpu_that_could_not_be_set_to_zero_is_remembered(tmp_path):
    hw = Hw(tmp_path, script={-4: "stop"})
    st = hw.new()
    tuner = hw.tuner_for(st)
    start = Load.start

    def fails_from_here(load):
        hw.zen.fail_zero = load.value == -4
        start(load)

    tuner._load_factory = lambda mixed: type("L", (Load,), {"start": fails_from_here})(mixed, hw, st.next_value)
    tuner.run()
    left = igt.load_state(hw.path)
    assert left.not_at_zero == "boot-1" and left.inflight is None
    assert "back at 0" not in left.note and "could not be set back to 0 (smu busy)" in left.note
    hw.zen.fail_zero, hw.script = False, {}
    assert hw.tuner_for(left).run() == igt.COMPLETED
    assert igt.load_state(hw.path).not_at_zero == ""


def test_a_crash_is_still_counted_when_zero_cannot_be_written_at_resume(tmp_path):
    hw = Hw(tmp_path)
    st = hw.new()
    st.inflight = {"value": -8, "kind": igt.SOAK, "started": 999.0, "boot_id": "boot-0"}
    hw.zen.fail_zero = True
    assert hw.tuner_for(st).run() == igt.PAUSED
    left = igt.load_state(hw.path)
    assert left.inflight["value"] == -8 and left.not_at_zero == "boot-1"
    hw.zen.fail_zero = False
    hw.tuner_for(left).run()
    assert (igt.SOAK, -8, igt.FAIL) in soaked(igt.load_state(hw.path))


def test_zero_write_failure_pauses(tmp_path):
    hw = Hw(tmp_path)
    hw.zen.fail_zero = True
    assert hw.run() == igt.PAUSED
    assert [v for v in hw.zen.values if v] == []  # nothing is tried when 0 cannot be written first


def test_automatic_session_resets_a_cap_set_since_and_puts_it_back(tmp_path):
    hw = Hw(tmp_path, floor=-2)
    st = hw.new()
    hw.cap = 2000  # the user capped the clock after the session started on automatic
    assert hw.tuner_for(st).run() == igt.COMPLETED
    assert hw.cap_writes == [None, 2000] and hw.cap == 2000
    st = igt.load_state(hw.path)
    assert st.clock_before is None and st.proven_igpu_mhz == 2900


def test_tool_problems_name_what_each_load_needs(tmp_path):
    model = tmp_path / "m.gguf"
    model.write_bytes(b"GGUF")
    none = gl.tool_problems(lambda _n: None)
    assert none == {
        gl.VKMARK: gl.NOT_INSTALLED,
        gl.GLMARK2: gl.NOT_INSTALLED,
        gl.LLAMA: gl.NOT_INSTALLED,
        gl.AUTO: gl.NOT_INSTALLED,
    }
    llama = {"llama-bench": "/usr/bin/llama-bench"}.get
    assert gl.tool_problems(llama, llama_gpu=lambda _b: False)[gl.LLAMA] == gl.NEEDS_VULKAN
    assert gl.tool_problems(llama, llama_gpu=lambda _b: True)[gl.LLAMA] == gl.NEEDS_MODEL
    ok = gl.tool_problems(llama, llama_model=str(model), llama_gpu=lambda _b: True)
    assert ok[gl.LLAMA] == "" and ok[gl.AUTO] == ""
    assert gl.tool_problems({"glmark2": "/usr/bin/glmark2"}.get)[gl.GLMARK2] == ""
    vk = {"vkmark": "/usr/bin/vkmark"}.get
    window = gl.tool_problems(vk, headless=lambda _b: False)
    assert window[gl.VKMARK] == window[gl.AUTO] == gl.NEEDS_HEADLESS
    assert gl.tool_problems(vk, headless=lambda _b: True)[gl.AUTO] == ""


def test_a_model_that_does_not_fit_in_free_memory_is_refused(tmp_path):
    """It is loaded into the PC's own memory: the desktop would stall or crash, and the value would fail for it."""
    model, info = tmp_path / "m.gguf", tmp_path / "meminfo"
    with model.open("wb") as f:
        f.truncate(6 * 1024**3)  # takes no room on the disk
    llama = {"llama-bench": "/usr/bin/llama-bench"}.get
    args = {"llama_model": str(model), "llama_gpu": lambda _b: True, "meminfo": info}
    info.write_text(f"MemTotal: {32 * 1024**2} kB\nMemAvailable: {7 * 1024**2} kB\n")
    assert gl.tool_problems(llama, **args)[gl.LLAMA] == gl.NEEDS_MEMORY and not gl.find_tools(llama, **args)
    info.write_text(f"MemTotal: {32 * 1024**2} kB\nMemAvailable: {20 * 1024**2} kB\n")
    assert gl.tool_problems(llama, **args)[gl.LLAMA] == "" and list(gl.find_tools(llama, **args)) == [gl.LLAMA]


@pytest.mark.parametrize("where", ["clock step", "monitor"])
def test_a_crash_before_the_value_is_set_does_not_fail_it(tmp_path, where):
    hw = Hw(tmp_path, clock_steps=[100, 50])
    tuner = hw.tuner_for(hw.new())
    journal = []

    def look(*_a):
        journal.append(igt.load_state(hw.path).inflight)
        return True, ""

    if where == "monitor":
        make = tuner._monitor_factory

        def factory(*a):
            m = make(*a)
            m.start = look
            return m

        tuner._monitor_factory = factory
    else:
        step = tuner._clock_step
        tuner._clock_step = lambda i, steps: (look() if i == 0 else None) and "" or step(i, steps)
    tuner._save()
    tuner.run_slot(-10, igt.SOAK, 60)
    assert journal and journal[0] is None
    assert hw.zen.journal_at_write[0] == -10  # and it is on record when it is set


@pytest.mark.parametrize("hit", [gm.GpuWarning(gm.KERNEL, "GPU reset", "amdgpu: GPU reset begin!"), False])
def test_an_error_before_the_watch_starts_does_not_fail_the_value(tmp_path, hit):
    """The watch only sees lines from its start on; the scan at the end saw older ones too."""
    hw = Hw(tmp_path)
    tuner = hw.tuner_for(hw.new())
    hw.early_hit = hit
    out = tuner.run_slot(-10, igt.SOAK, 60)
    assert out.verdict == igt.PAUSE and "Nothing was tested" in out.reason
    assert -10 not in hw.zen.values and not hw.loads


def test_the_scan_at_the_end_starts_where_the_watch_did(tmp_path):
    hw = Hw(tmp_path)
    tuner = hw.tuner_for(hw.new())
    marks, seen = iter([1.0, 2.0, 3.0]), []
    tuner._mark = lambda: next(marks)
    tuner._scan = lambda _since, after=None: seen.append(after)
    assert tuner.run_slot(-10, igt.SOAK, 60).verdict == igt.PASS
    assert seen == [1.0, 2.0]


@pytest.mark.parametrize("kind", [gm.TEMPERATURE, gm.KERNEL])
def test_no_value_is_set_after_a_warning_set_0(tmp_path, kind):
    hw = Hw(tmp_path)
    tuner = hw.tuner_for(hw.new())
    save = tuner._save

    def late():
        save()
        if tuner.state.inflight:
            hw.monitor.on_warning(gm.GpuWarning(kind, "GPU temperature 97 °C", ""))

    tuner._save = late
    assert tuner.run_slot(-10, igt.SOAK, 60).verdict == igt.PAUSE
    assert -10 not in hw.zen.values and not hw.loads


def test_a_saved_run_with_a_vkmark_that_needs_a_window_goes_on_with_glmark2(tmp_path, monkeypatch):
    st = Hw(tmp_path, load=gl.VKMARK).new()
    have = {"vkmark": "/usr/bin/vkmark", "glmark2": "/usr/bin/glmark2"}
    monkeypatch.setattr(gl, "_vkmark_headless", lambda *_a: True)
    assert igt.load_without_window(st, have.get) == "" and st.config.load == gl.VKMARK
    find, problems = gl.find_tools, gl.tool_problems
    monkeypatch.setattr(gl, "find_tools", lambda *a, **k: find(*a, **{**k, "headless": lambda _b: False}))
    monkeypatch.setattr(gl, "tool_problems", lambda *a, **k: problems(*a, **{**k, "headless": lambda _b: False}))
    source = {"zen": Zen(), "source_picker": lambda: "x"}
    only = {"vkmark": "/usr/bin/vkmark"}.get
    assert igt.load_without_window(st, only) == "" and st.config.load == gl.VKMARK
    assert any("glmark2" in p for p in igt.preflight(st.config, which=only, **source))
    auto = igt.IgpuTuneConfig()
    assert any("window" in p and "glmark2" in p for p in igt.preflight(auto, which=only, **source))
    assert "glmark2" in igt.load_without_window(st, have.get) and st.config.load == gl.GLMARK2


def test_all_parts_of_a_split_model_count(tmp_path):
    for n in (1, 2):
        with (tmp_path / f"m-0000{n}-of-00002.gguf").open("wb") as f:
            f.truncate(5 * 1024**3)
    info = tmp_path / "meminfo"
    info.write_text(f"MemTotal: {32 * 1024**2} kB\nMemAvailable: {9 * 1024**2} kB\n")
    assert not gl._model_fits(str(tmp_path / "m-00001-of-00002.gguf"), info)


def test_a_self_built_vkmark_with_its_headless_part_is_found():
    for folder in ("/opt/v/lib/x86_64-linux-gnu/vkmark", "/opt/v/lib64/vkmark"):
        import fnmatch

        assert gl._vkmark_headless("/opt/v/bin/vkmark", lambda p, d=folder: fnmatch.filter([f"{d}/headless.so"], p))


def test_doctor_says_that_a_vkmark_with_a_window_is_not_enough(monkeypatch):
    monkeypatch.setattr(gl, "_vkmark_headless", lambda *_a: False)
    text = "\n".join(gl.doctor_lines({"vkmark": "/usr/bin/vkmark"}.get))
    assert "disabled" in text and "install glmark2" in text


def test_an_error_before_the_value_is_set_does_not_fail_it(tmp_path):
    hw = Hw(tmp_path)
    tuner = hw.tuner_for(hw.new())
    make = tuner._monitor_factory

    def factory(on_warning, limit):
        m = make(on_warning, limit)
        m.start = lambda: on_warning(gm.GpuWarning(gm.KERNEL, "ring timeout", "amdgpu: ring gfx timeout"))
        return m

    tuner._monitor_factory = factory
    out = tuner.run_slot(-10, igt.SOAK, 60)
    assert out.verdict == igt.PAUSE and "ring timeout" in out.reason
    assert -10 not in hw.zen.values and not hw.loads


def test_llama_vulkan_backend_found_in_package_or_beside_the_binary(tmp_path):
    import glob

    seen = []

    def globber(pattern):
        seen.append(pattern)
        return ["x"] if pattern.startswith("/usr/lib/*/ggml/*/") else []

    assert gl._llama_vulkan("/usr/bin/llama-bench", globber)
    beside = tmp_path / "bin"
    beside.mkdir()
    (beside / "libggml-vulkan.so").write_text("")
    assert gl._llama_vulkan(str(beside / "llama-bench"), lambda p: [] if p.startswith("/usr") else glob.glob(p))
    assert not gl._llama_vulkan("/opt/x/llama-bench", lambda _p: [])


# --- session clock, clock steps, power limits ---------------------------------------------------


def test_session_options_default_to_todays_behaviour_and_validate():
    cfg = igt.IgpuTuneConfig()
    assert (cfg.session_igpu_mhz, cfg.clock_steps, cfg.session_power_w) == (0, [100], [])
    old = igt.IgpuTuneConfig.from_dict({"start": -2, "soak_min": 3})  # saved before these options existed
    assert old.clock_steps == [100] and old.session_igpu_mhz == 0 and old.validate() == []
    assert (
        igt.IgpuTuneConfig(clock_steps=[100, 80, 60], session_igpu_mhz=1800, session_power_w=[30, 35, 40]).validate()
        == []
    )
    for bad in (
        {"clock_steps": []},
        {"clock_steps": [0]},
        {"clock_steps": [100, 5]},
        {"clock_steps": [101]},
        {"clock_steps": [100, 90, 80, 70, 60, 50, 40, 30, 20]},
        {"clock_steps": [100, 80, 60, 40], "soak_min": 0.5},  # under 10 s per step
        {"session_igpu_mhz": 100},
        {"session_igpu_mhz": 9000},
        {"session_power_w": [30, 35]},
        {"session_power_w": [30, 35, 900]},
    ):
        assert igt.IgpuTuneConfig(**bad).validate(), bad


def test_old_state_file_without_the_new_fields_loads(tmp_path):
    hw = Hw(tmp_path)
    st = hw.new()
    data = st.to_dict()
    data.pop("clock_before")
    for k in ("session_igpu_mhz", "clock_steps", "session_power_w"):
        data["config"].pop(k)
    hw.path.write_text(json.dumps(data))
    st = igt.load_state(hw.path)
    assert st.clock_before is None and st.config.clock_steps == [100]
    assert hw.run(st) == igt.COMPLETED


def test_session_clock_is_set_kept_recorded_and_put_back(tmp_path):
    from corecycler.profiles import results

    hw = Hw(tmp_path, floor=-2, session_igpu_mhz=1800)
    hw.cap = 2400  # the user's own cap
    st = hw.new()
    assert st.igpu_cap_mhz == 1800
    assert hw.run(st) == igt.COMPLETED
    assert hw.cap_writes == [1800, 2400] and hw.cap == 2400
    st = igt.load_state(hw.path)
    assert st.proven_igpu_mhz == 1800 and st.clock_before is None
    assert results.load_store(hw.results)["gpu"][-1]["proven_igpu_mhz"] == 1800
    assert any("Session iGPU max clock: 1800 MHz (was 2400 MHz)" in line for line in st.log)
    assert any("iGPU max clock back to 2400 MHz" in line for line in st.log)


def test_session_clock_zero_keeps_the_cap_in_force(tmp_path):
    hw = Hw(tmp_path, floor=-2)
    hw.cap = 2400
    assert hw.run() == igt.COMPLETED
    assert hw.cap_writes == [] and igt.load_state(hw.path).proven_igpu_mhz == 2400


@pytest.mark.parametrize("act", ["pause", "stop", "boom"])
def test_session_clock_is_put_back_on_pause_stop_and_error(tmp_path, act):
    hw = Hw(tmp_path, script={-4: act}, session_igpu_mhz=1800)
    hw.cap = None  # automatic before the session
    hw.run()
    assert hw.cap_writes == [1800, None] and hw.cap is None
    assert igt.load_state(hw.path).clock_before is None


def test_session_clock_is_put_back_after_crash_recovery(tmp_path):
    hw = Hw(tmp_path, session_igpu_mhz=1800)
    st = _interrupted(hw, boot="boot-1")  # same boot: the app or desktop crashed mid-slot
    st.clock_before = {"mhz": 2400, "boot_id": "boot-1"}
    igt.save_state(st, hw.path)
    hw.cap = 1800  # left in force by the crashed run
    assert hw.run(igt.load_state(hw.path)) == igt.COMPLETED
    assert hw.cap == 2400 and hw.cap_writes == [2400]  # the user's cap, not the stale session one
    assert igt.load_state(hw.path).clock_before is None


def test_a_restart_drops_the_clock_record_of_the_old_boot(tmp_path):
    hw = Hw(tmp_path, session_igpu_mhz=1800)
    st = _interrupted(hw, boot="boot-0")
    st.clock_before = {"mhz": 2400, "boot_id": "boot-0"}
    igt.save_state(st, hw.path)
    hw.cap = None  # the reboot reset the clock to automatic
    hw.run(igt.load_state(hw.path))
    assert hw.cap is None and hw.cap_writes == [1800, None]


def test_a_cap_that_cannot_be_put_back_pauses_and_is_kept_for_the_next_run(tmp_path):
    hw = Hw(tmp_path, script={-2: "pause"}, session_igpu_mhz=1800)
    hw.cap = 2400
    hw.cap_fail = {2400}
    assert hw.run() == igt.PAUSED
    st = igt.load_state(hw.path)
    assert "could not be put back" in st.note and st.clock_before == {"mhz": 2400, "boot_id": "boot-1"}
    hw.cap_fail, hw.script, hw.pause_flag = set(), {}, False
    assert hw.run(st) == igt.COMPLETED
    assert hw.cap == 2400 and igt.load_state(hw.path).clock_before is None


def test_a_session_clock_that_cannot_be_set_pauses_before_any_value(tmp_path):
    hw = Hw(tmp_path, session_igpu_mhz=1800)
    hw.cap = 2400
    hw.cap_fail = {1800}
    assert hw.run() == igt.PAUSED
    st = igt.load_state(hw.path)
    assert "could not be restored" in st.note and st.clock_before is None
    assert [v for v in hw.zen.values if v] == [] and hw.cap == 2400


def test_clock_steps_split_each_slot_and_are_logged(tmp_path):
    hw = Hw(tmp_path, floor=-2, session_igpu_mhz=2000, clock_steps=[100, 80, 60])
    hw.cap = 2000
    assert hw.run() == igt.COMPLETED
    st = igt.load_state(hw.path)
    slots = len(st.tests)  # soak 0, soak -2, confirm -2
    assert slots == 3
    assert hw.cap_writes == [1600, 1200, 2000] * slots
    assert sum("Clock step 2/3: 80% = 1600 MHz" in line for line in st.log) == slots
    assert any("Clock steps: 100%, 80%, 60%" in line for line in st.log)
    assert st.proven_igpu_mhz == 2000  # the session's max clock, not a step
    assert "clock steps 100/80/60%" in igt.tests_summary(st)


def test_clock_steps_share_the_soak_time(tmp_path):
    hw = Hw(tmp_path, floor=-2, session_igpu_mhz=2000, clock_steps=[100, 50], soak_min=1)
    hw.tick = 20.0  # each clock read moves 20 s on
    hw.cap = 2000
    tuner = hw.tuner_for(hw.new())
    tuner.run_slot(-2, igt.SOAK, 60)
    start = 20.0
    assert hw.cap_writes[:2] == [1000, 2000]
    assert start + 30 <= hw.cap_times[0] < start + 60  # the 50% step starts half way


def test_clock_steps_on_an_automatic_session_use_the_card_max(tmp_path):
    hw = Hw(tmp_path, floor=-2, clock_steps=[100, 50])
    assert hw.run() == igt.COMPLETED
    assert hw.cap_writes[:2] == [1450, None]  # 50% of 2900, then back to automatic


def test_a_clock_step_that_cannot_be_set_pauses(tmp_path):
    hw = Hw(tmp_path, session_igpu_mhz=2000, clock_steps=[100, 80])
    hw.cap_fail = {1600}
    assert hw.run() == igt.PAUSED
    st = igt.load_state(hw.path)
    assert "Clock step 80%" in st.note and st.fail_bound is None and hw.zen.values[-1] == 0


def test_resume_keeps_the_steps_and_the_session_clock(tmp_path):
    hw = Hw(tmp_path, script={-4: "pause"}, session_igpu_mhz=1800, clock_steps=[100, 70])
    hw.cap = 2400
    assert hw.run() == igt.PAUSED
    assert hw.cap == 2400
    hw.script, hw.cap_writes, hw.pause_flag = {}, [], False
    st = igt.load_state(hw.path)
    assert st.config.clock_steps == [100, 70] and st.igpu_cap_mhz == 1800
    assert hw.run(st) == igt.COMPLETED
    assert hw.cap_writes[:3] == [1800, 1260, 1800] and hw.cap == 2400
    assert igt.load_state(hw.path).proven_igpu_mhz == 1800


def test_session_power_limits_are_applied_every_run(tmp_path):
    hw = Hw(tmp_path, script={-2: "pause"}, session_power_w=[40, 45, 50])
    hw.run()
    hw.script, hw.pause_flag = {}, False
    hw.run(igt.load_state(hw.path))
    assert hw.power == [[40, 45, 50], [40, 45, 50]]
    assert any("Session power limits set to 40/45/50 W" in line for line in igt.load_state(hw.path).log)


def test_session_power_limits_that_fail_pause(tmp_path):
    hw = Hw(tmp_path, session_power_w=[40, 45, 50])
    hw.apply_power = lambda w: (False, ["Session power limits 40/45/50 W could not be set: no"])
    assert hw.run() == igt.PAUSED
    assert "could not be set" in igt.load_state(hw.path).note and [v for v in hw.zen.values if v] == []


def test_power_limits_go_through_session_limits(tmp_path):
    class PowerZen(Zen):
        def __init__(self):
            super().__init__()
            self.limits = []

        def set_limits(self, *w, allow_extreme=False):
            self.limits.append((list(w), allow_extreme))
            return True, "ok"

    hw = Hw(tmp_path, session_power_w=[40, 45, 50])
    tuner = igt.IgpuTuner(hw.new(), zen=PowerZen(), load_factory=None, monitor_factory=None, path=hw.path)
    ok, lines = tuner._apply_power([40, 45, 50])
    assert ok and tuner._zen.limits == [([40, 45, 50], False)] and "40/45/50" in lines[0]


def test_new_options_survive_the_service_request(tmp_path):
    cfg = igt.IgpuTuneConfig(session_igpu_mhz=1800, clock_steps=[100, 60], session_power_w=[30, 35, 40])
    back = igt.IgpuTuneConfig.from_json(cfg.to_json())
    assert back == cfg


def test_new_session_carries_a_clock_to_restore_from_this_boot(tmp_path):
    hw = Hw(tmp_path)
    st = hw.new()
    st.clock_before = {"mhz": 2400, "boot_id": "boot-1"}
    igt.save_state(st, hw.path)
    assert hw.new().clock_before == {"mhz": 2400, "boot_id": "boot-1"}
    hw.boot = "boot-2"
    assert hw.new().clock_before is None


# --- crash recovery --------------------------------------------------------------------------------


def _interrupted(hw, value=-10, boot="boot-0", kind=igt.SOAK):
    st = hw.new()
    st.next_value, st.best = value, value + 2
    st.tests = [{"value": value + 2, "kind": igt.SOAK, "verdict": igt.PASS, "reason": "", "seconds": 300}]
    st.inflight = {"value": value, "kind": kind, "started": 999.0, "boot_id": boot}
    igt.save_state(st, hw.path)
    return igt.load_state(hw.path)


def test_resume_after_reboot_counts_the_journaled_value_as_failed(tmp_path):
    hw = Hw(tmp_path)
    st = _interrupted(hw)
    hw.run(st)
    st = igt.load_state(hw.path)
    crash = next(t for t in st.tests if t.get("crash"))
    assert crash["value"] == -10 and "restarted" in crash["reason"]
    assert hw.zen.values[0] == 0  # 0 first, before anything else
    assert hw.zen.values[1] == -8 and st.result_value == -8  # backed off 2 and confirmed


def test_resume_after_a_survived_gpu_reset(tmp_path):
    hw = Hw(tmp_path)
    st = _interrupted(hw, boot="boot-1")
    hw.scan_hit = gm.GpuWarning(gm.KERNEL, "GPU reset", "amdgpu: GPU reset(2) succeeded!")
    tuner = hw.tuner_for(st)
    tuner._recover()
    assert "kernel survived" in st.tests[-1]["reason"] and st.next_value == -8 and st.phase == igt.CONFIRM


def test_resume_after_an_app_or_desktop_crash(tmp_path):
    hw = Hw(tmp_path)
    st = _interrupted(hw, boot="boot-1")
    hw.tuner_for(st)._recover()
    assert "desktop ended" in st.tests[-1]["reason"] and st.next_value == -8


def test_three_crashes_in_a_row_pause(tmp_path):
    hw = Hw(tmp_path)
    st = _interrupted(hw)
    st.crash_streak = 2
    assert hw.run(st) == igt.PAUSED
    st = igt.load_state(hw.path)
    assert "3 crashes" in st.note
    assert [v for v in hw.zen.values if v] == []


def test_a_passing_slot_resets_the_crash_streak(tmp_path):
    hw = Hw(tmp_path)
    st = _interrupted(hw)
    st.crash_streak = 1
    hw.run(st)
    assert igt.load_state(hw.path).crash_streak == 0


# --- proven value, status, resume-from, restore, panic ---------------------------------------------


def _paused_after_fail(hw):
    hw.script = {-10: "kernel", (igt.CONFIRM, -8): "pause"}
    hw.run()
    return igt.load_state(hw.path)


def test_proven_value_and_status_lines(tmp_path):
    hw = Hw(tmp_path)
    st = _paused_after_fail(hw)
    assert igt.proven_value(st) == (-8, "passed a 5 min soak")
    assert igt.failed_values(st) == [-10]
    lines = igt.describe(st)
    assert lines[0].startswith("Proven: -8") and lines[1] == "Failed: -10"
    assert lines[2].startswith("Next: confirm -8 for 20 min")
    st.inflight = {"value": -8}
    assert "counts as failed" in igt.describe(st)[2]
    empty = Hw(tmp_path / "e").new()
    assert igt.proven_value(empty) == (0, "nothing proven yet")


def test_proven_value_ignores_passes_at_or_below_a_failure(tmp_path):
    st = Hw(tmp_path).new()
    st.tests = [
        {"value": -8, "kind": igt.SOAK, "verdict": igt.PASS},
        {"value": -8, "kind": igt.CONFIRM, "verdict": igt.FAIL},
    ]
    st.fail_bound = -8
    assert igt.proven_value(st)[0] == 0


def test_resume_testing_continues_to_the_confirm(tmp_path):
    hw = Hw(tmp_path)
    _paused_after_fail(hw)
    hw.script, hw.pause_flag = {}, False
    assert hw.run(igt.load_state(hw.path)) == igt.COMPLETED
    st = igt.load_state(hw.path)
    assert st.result_value == -8 and soaked(st)[-1] == (igt.CONFIRM, -8, igt.PASS)


def test_resume_from_closer_to_zero_searches_further(tmp_path):
    hw = Hw(tmp_path)
    st = _paused_after_fail(hw)
    line = igt.edit_resume(st, -4)
    assert "known good" in line and st.phase == igt.SEARCH and st.next_value == -6 and st.best == -4


def test_resume_from_deeper_is_confirmed_first(tmp_path):
    hw = Hw(tmp_path)
    st = _paused_after_fail(hw)
    line = igt.edit_resume(st, -12)
    assert "untested" in line and st.phase == igt.CONFIRM and st.next_value == -12


def test_resume_from_rules(tmp_path):
    hw = Hw(tmp_path)
    st = _paused_after_fail(hw)
    assert igt.edit_resume(st, -8) == ""  # the proven value: nothing changes
    with pytest.raises(ValueError):
        igt.edit_resume(st, -16)  # never below the floor
    with pytest.raises(ValueError):
        igt.edit_resume(st, 1)
    st.inflight = {"value": -8}
    with pytest.raises(ValueError):
        igt.edit_resume(st, -4)


def test_resume_from_reopens_a_completed_session(tmp_path):
    hw = Hw(tmp_path, script={-10: "kernel"})
    hw.run()
    st = igt.load_state(hw.path)
    igt.edit_resume(st, -9)
    assert st.status == igt.PAUSED and st.result_id is None and st.next_value == -9 and st.phase == igt.CONFIRM


def test_panic_during_a_slot_counts_it_failed(tmp_path):
    hw = Hw(tmp_path, script={-6: "stop"})
    hw.run()
    line = igt.note_panic(hw.path, now=1_000_010.0)
    st = igt.load_state(hw.path)
    assert "Panic" in line and st.status == igt.STOPPED and st.next_value == -4 and st.phase == igt.CONFIRM
    assert igt.note_panic(hw.path, now=1_000_020.0) == ""  # only once
    # a stop long before the panic is not blamed
    hw2 = Hw(tmp_path / "b", script={-6: "stop"})
    hw2.run()
    assert igt.note_panic(hw2.path, now=1_000_000.0 + 3600) == ""


def test_restore_value_prefers_the_session_then_a_stored_result(tmp_path):
    from corecycler.profiles import results

    hw = Hw(tmp_path)
    assert igt.restore_value(hw.path, hw.results) is None
    results.add_gpu_result("old", 2900, offsets={"igpu": -5}, base=hw.results)
    assert igt.restore_value(hw.path, hw.results) == (-5, "stored GPU result old")
    _paused_after_fail(hw)
    assert igt.restore_value(hw.path, hw.results) == (-8, "iGPU tuning session, passed a 5 min soak")


def test_restore_session_value_writes_proven_never_inflight(tmp_path):
    hw = Hw(tmp_path)
    st = _paused_after_fail(hw)
    st.inflight = {"value": -10}
    zen = Zen()
    ok, text = igt.restore_session_value(st, zen, hw.path)
    assert ok and zen.values == [-8] and "-8" in text
    assert "Restore last known good" in igt.load_state(hw.path).log[-1]
    fresh = Hw(tmp_path / "f").new()
    zen2 = Zen()
    igt.restore_session_value(fresh, zen2, Hw(tmp_path / "f").path)
    assert zen2.values == [0]


def test_new_session_keeps_the_old_state_file(tmp_path):
    hw = Hw(tmp_path)
    hw.new()
    hw.new()
    assert (hw.path.parent / "igpu-tune-1.json").exists() and hw.path.exists()


# --- one test's failure is not the next one's -------------------------------------------------


def test_scan_since_after_a_mark_skips_an_earlier_reset(monkeypatch):
    log = ["[   50.0] amdgpu 0000:c5:00.0: amdgpu: GPU reset begin!"]
    monkeypatch.setattr(gm, "read_kernel_log", lambda: list(log))
    nothing = {"which": lambda _n: None}
    mark = gm.log_mark(**nothing)
    assert mark == 50.0
    since = time.time() - time.monotonic() + 49.5  # a clock reading alone would find it again
    assert gm.scan_since(since, **nothing) and gm.scan_since(since, after=mark, **nothing) is None
    log.append("[   50.4] amdgpu 0000:c5:00.0: amdgpu: GPU reset begin!")
    assert gm.scan_since(since, after=mark, **nothing).label == "GPU reset"


def test_log_mark_reads_the_newest_journal_line(monkeypatch):
    monkeypatch.setattr(gm, "read_kernel_log", lambda: None)

    def run(argv, **_kw):
        assert argv[argv.index("-n") + 1] == "1"
        return subprocess.CompletedProcess(argv, 0, stdout="[ 812.250000] pc kernel: fine\n")

    assert gm.log_mark(which=lambda _n: "/usr/bin/journalctl", run=run) == 812.25
    assert gm.log_mark(which=lambda _n: None) is None


def _with_log(hw, lines, noisy=0):
    """The tuner reads a kernel log in which a reset goes on for some seconds."""
    hw.waits = []

    def sleep(s):
        hw.waits.append(s)
        if hw.noise:
            hw.noise -= 1
            lines.append(lines[-1] + 1)

    hw.noise = noisy
    hw.tuner._sleep = sleep
    hw.tuner._mark = lambda: float(max(lines))
    hw.tuner._scan = lambda _s, after=None: gm.GpuWarning(gm.KERNEL, "GPU reset", "x") if max(lines) > after else None


def test_the_next_value_waits_until_a_reset_is_over(tmp_path):
    hw = Hw(tmp_path)
    tuner = hw.tuner_for(hw.new())
    _with_log(hw, [1, 2], noisy=2)
    assert tuner._quiet_log(0.0) == 2.0 and hw.waits == []  # nothing failed before
    tuner.state.tests.append({"kind": igt.SOAK, "value": -4, "verdict": igt.FAIL})
    assert tuner._quiet_log(0.0) == 4.0 and len(hw.waits) == 3


def test_a_gpu_that_keeps_failing_pauses_instead_of_failing_the_next_value(tmp_path):
    hw = Hw(tmp_path)
    tuner = hw.tuner_for(hw.new())
    _with_log(hw, [1], noisy=99)
    tuner.state.tests.append({"kind": igt.SOAK, "value": -4, "verdict": igt.FAIL})
    assert tuner._quiet_log(0.0) is None
    outcome = tuner.run_slot(-2, igt.SOAK, 60)
    assert outcome.verdict == igt.PAUSE and tuner.state.inflight is None


@pytest.mark.parametrize("zero_fails", [False, True])
def test_power_limits_from_before_go_back_when_a_run_ends(tmp_path, monkeypatch, zero_fails):
    from corecycler.tuner import session_limits

    hw = Hw(tmp_path, session_power_w=[40, 45, 50])
    now = [54.0, 60.0, 65.0]
    monkeypatch.setattr(
        "corecycler.tuner.retest.read_limits",
        lambda *_a, **_k: (None, dict(zip(session_limits.POWER, now, strict=True))),
    )
    wrote = []
    monkeypatch.setattr(
        session_limits.LimitsBefore,
        "_write",
        lambda _s, want, _ask: (wrote.append(list(want.values())), (True, "Done"))[1],
    )

    def apply(watts):
        now[:] = map(float, watts)
        hw.zen.fail_zero = zero_fails
        return True, ["set"]

    hw.apply_power = apply
    if zero_fails:  # never under a tested value
        hw.run()
        assert wrote == [] and "stay set until the iGPU is back at 0" in igt.load_state(hw.path).note
        assert session_limits.LimitsBefore("igpu").load() is not None
        return
    assert hw.run() == igt.COMPLETED
    assert wrote == [[54.0, 60.0, 65.0]]
    assert any("before the session" in line for line in igt.load_state(hw.path).log)


def test_closing_the_window_or_panic_asks_for_no_password(tmp_path):
    from types import SimpleNamespace

    from corecycler.gui.igpu_tab import IgpuTab

    hw, asked = Hw(tmp_path, session_power_w=[40, 45, 50]), []

    class Before:
        def put_back(self, *, ask=True):
            asked.append(ask)
            return False, ["limits over 100 W need the administrator password"]

        load = igpu_left = remember = lambda self, *_a: {}
        in_force = lambda self: None

    def close(watts):
        worker = SimpleNamespace(isRunning=lambda: True, tuner=hw.tuner, wait=lambda _ms: True)
        IgpuTab.force_stop(SimpleNamespace(_worker=worker))
        return True, ["set"]

    hw.apply_power = close
    tuner = hw.tuner_for(hw.new())
    tuner._limits_before = Before()
    tuner.run()
    assert asked == [False] and "password" in igt.load_state(hw.path).note
