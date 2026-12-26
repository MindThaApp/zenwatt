"""Hardware tab logic without Qt: gpu_metrics parser and split, zensmu limits and badge, sources, rows."""

from __future__ import annotations

import os
import struct
import time
from types import SimpleNamespace

import pytest

from corecycler.monitor import gpu_metrics, hw_source, hw_view, limits
from corecycler.vendor.corex.core.engine import Engine
from corecycler.vendor.corex.core.sysfs import Roots
from corecycler.vendor.corex.ui import pick


def make_blob(package=18021, gpu=2919, cpu=4690, cores=None, fmt=3, content=0, size=264):
    blob = bytearray(size)
    struct.pack_into("<HBB", blob, 0, size, fmt, content)
    struct.pack_into("<I", blob, 112, package)
    struct.pack_into("<I", blob, 124, gpu)
    struct.pack_into("<I", blob, 132, cpu)
    cores = cores if cores is not None else [1000] * 16
    struct.pack_into("<16H", blob, 136, *cores)
    return bytes(blob)


class TestParser:
    def test_split_math(self):
        s = gpu_metrics.parse_metrics(make_blob())
        assert s.package_w == pytest.approx(18.021)
        assert s.gpu_w == pytest.approx(2.919)
        assert s.cpu_w == pytest.approx(4.69)
        assert s.rest_w == pytest.approx(18.021 - 4.69 - 2.919)
        assert s.core_w[0] == pytest.approx(1.0) and len(s.core_w) == 16

    def test_rest_never_negative(self):
        s = gpu_metrics.parse_metrics(make_blob(package=1000, gpu=900, cpu=900))
        assert s.rest_w == 0.0

    def test_unreported_core_slot_is_none(self):
        s = gpu_metrics.parse_metrics(make_blob(cores=[0xFFFF] + [5] * 15))
        assert s.core_w[0] is None and s.core_w[1] == pytest.approx(0.005)

    @pytest.mark.parametrize(
        "blob",
        [
            make_blob(fmt=2),
            make_blob(content=1),
            make_blob(fmt=1, content=3),
            b"",
            b"\x00" * 100,
            make_blob(package=0xFFFFFFFF),
            make_blob(cpu=0xFFFFFFFF),
        ],
    )
    def test_other_formats_and_damage_hide_the_split(self, blob):
        assert gpu_metrics.parse_metrics(blob) is None

    def test_declared_size_larger_than_blob(self):
        blob = bytearray(make_blob())
        struct.pack_into("<H", blob, 0, 400)
        assert gpu_metrics.parse_metrics(bytes(blob)) is None


def fake_drm(tmp_path, cards):
    """cards: {name: (driver, blob or None)} -> a drm root."""
    root = tmp_path / "drm"
    for name, (driver, blob) in cards.items():
        dev = root / name / "device"
        dev.mkdir(parents=True)
        target = tmp_path / "drivers" / driver
        target.mkdir(parents=True, exist_ok=True)
        os.symlink(target, dev / "driver")
        if blob is not None:
            (dev / "gpu_metrics").write_bytes(blob)
    (root / "card1-DP-1").mkdir()  # connector entries are not cards
    return str(root)


class TestCardDetection:
    def test_picks_the_amdgpu_card_by_driver_not_by_number(self, tmp_path):
        root = fake_drm(tmp_path, {"card0": ("i915", make_blob()), "card2": ("amdgpu", make_blob())})
        assert gpu_metrics.find_amdgpu_metrics(root).parts[-3] == "card2"

    def test_amdgpu_without_metrics_file(self, tmp_path):
        assert gpu_metrics.find_amdgpu_metrics(fake_drm(tmp_path, {"card0": ("amdgpu", None)})) is None

    def test_missing_root(self, tmp_path):
        assert gpu_metrics.find_amdgpu_metrics(str(tmp_path / "nope")) is None

    def test_read_split_unreadable_file(self, tmp_path):
        assert gpu_metrics.read_split(tmp_path / "missing") is None


def rows(**kw):
    """kw: key=(value, limit)"""
    return [limits.LimitRow(k, k, v, lim) for k, (v, lim) in kw.items()]


class TestLimits:
    DATA = {
        "stapm_value_w": 39.4,
        "stapm_limit_w": 132.0,
        "slow_value_w": 10.7,
        "slow_limit_w": 152.0,
        "ppt_value_w": 9.6,
        "ppt_limit_w": 154.0,
        "apu_slow_value_w": 0.0,
        "apu_slow_limit_w": 154.0,
        "tdc_value_a": 5.7,
        "tctl_value_c": 42.1,
    }

    def test_parse_keeps_only_pairs_with_a_limit(self):
        got = {r.key: r for r in limits.parse_limits(self.DATA)}
        assert set(got) == {"stapm", "slow", "ppt", "apu_slow"}
        assert got["ppt"].limit_w == 154.0
        data = dict(self.DATA, ppt_limit_w=None, slow_limit_w=0, stapm_value_w=True)
        assert {r.key for r in limits.parse_limits(data)} == {"apu_slow"}

    def test_badge_within_limits(self):
        st = limits.limit_state(rows(stapm=(39, 132)), 60)
        assert st.kind == limits.NONE and st.text == "within limits"

    def test_badge_power_limited_at_97_percent(self):
        assert limits.limit_state(rows(stapm=(96.9, 100)), 50).kind == limits.NONE
        st = limits.limit_state(rows(stapm=(97.0, 100), slow=(10, 152)), 50)
        assert st.kind == limits.POWER and st.rows[0].key == "stapm" and "stapm" in st.detail

    def test_badge_heat_limited_from_94(self):
        assert limits.limit_state(rows(stapm=(10, 100)), 93.9).kind == limits.NONE
        assert limits.limit_state(rows(stapm=(10, 100)), 94.0).kind == limits.HEAT

    def test_heat_wins_but_mentions_power(self):
        st = limits.limit_state(rows(ppt=(154, 154)), 95)
        assert st.kind == limits.HEAT and "ppt" in st.detail

    def test_unknown_tctl_and_no_rows(self):
        assert limits.limit_state([], None).kind == limits.NONE


class TestTelemetryPoller:
    def test_unavailable_binary_never_starts(self):
        p = limits.TelemetryPoller(None, runner=lambda b: {"x": 1})
        p.start()
        assert not p.available and not p.running and p.latest() is None

    def test_polls_in_background_and_goes_stale(self):
        calls = []

        def runner(binary):
            calls.append(binary)
            return {"ppt_value_w": 1.0}

        p = limits.TelemetryPoller("zensmu", runner=runner, interval_s=0.02, min_interval_s=0.02)
        p.start()
        deadline = time.monotonic() + 2
        while not calls and time.monotonic() < deadline:
            time.sleep(0.01)
        p.stop()
        assert calls and p.latest() == {"ppt_value_w": 1.0}
        assert p.latest(now=time.monotonic() + limits.STALE_S + 1) is None

    def test_interval_is_floored_at_one_second_by_default(self):
        p = limits.TelemetryPoller("zensmu", runner=lambda b: None, interval_s=0.0)
        assert p._interval == limits.POLL_S

    def test_failed_run_keeps_nothing(self):
        p = limits.TelemetryPoller("zensmu", runner=lambda b: None, interval_s=0.02, min_interval_s=0.02)
        p.start()
        time.sleep(0.1)
        p.stop()
        assert p.latest() is None

    def test_start_twice_runs_one_thread(self):
        p = limits.TelemetryPoller("zensmu", runner=lambda b: None, interval_s=0.05, min_interval_s=0.05)
        p.start()
        first = p._thread
        p.start()
        assert p._thread is first
        p.stop()


def fake_system(tmp_path, tctl_milli=45000):
    """A /proc and /sys with 4 logical CPUs (2 cores, SMT), k10temp, and an amdgpu card."""
    proc, sys_ = tmp_path / "proc", tmp_path / "sys"
    proc.mkdir()
    (proc / "cpuinfo").write_text("".join(f"processor\t: {i}\nmodel name\t: AMD Test CPU\n" for i in range(4)))
    (proc / "stat").write_text(
        "cpu  100 0 100 800 0 0 0 0 0 0\n" + "".join(f"cpu{i} 25 0 25 200 0 0 0 0 0 0\n" for i in range(4))
    )
    hw = sys_ / "class" / "hwmon" / "hwmon0"
    hw.mkdir(parents=True)
    (hw / "name").write_text("k10temp\n")
    (hw / "temp1_input").write_text(f"{tctl_milli}\n")
    (hw / "temp1_label").write_text("Tctl\n")
    cpu = sys_ / "devices" / "system" / "cpu"
    for i in range(4):
        (cpu / f"cpu{i}" / "cpufreq").mkdir(parents=True)
        (cpu / f"cpu{i}" / "cpufreq" / "scaling_cur_freq").write_text(f"{3000000 + i * 100000}\n")
    return Roots(str(proc), str(sys_))


def fake_topology():
    return SimpleNamespace(cores={0: SimpleNamespace(logical_cpus=(0, 1)), 1: SimpleNamespace(logical_cpus=(2, 3))})


class FakePoller:
    def __init__(self, data):
        self.data = data

    def latest(self):
        return self.data


class TestSourceAndRows:
    def test_snapshot_carries_split_limits_and_core_power(self, tmp_path):
        metrics = tmp_path / "gpu_metrics"
        metrics.write_bytes(make_blob(package=20000, gpu=3000, cpu=5000, cores=[2500, 2400] + [0] * 14))
        src = hw_source.PowerSource(metrics, FakePoller(TestLimits.DATA))
        eng = Engine(roots=fake_system(tmp_path), extras=[src])
        eng.sample(now=1.0)
        (tmp_path / "proc" / "stat").write_text(
            "cpu  200 0 200 1600 0 0 0 0 0 0\n" + "".join(f"cpu{i} 100 0 50 250 0 0 0 0 0 0\n" for i in range(4))
        )  # +100 busy of +150 per thread
        snap = eng.sample(now=2.0)
        dev = snap.device("power")
        assert dev.reading("power/split/package").value == pytest.approx(20.0)
        assert dev.reading("power/split/rest").value == pytest.approx(12.0)
        assert dev.reading("power/limit/ppt/value").value == pytest.approx(9.6)
        assert dev.reading("power/limit/ppt/used").value == pytest.approx(100 * 9.6 / 154)
        view = hw_view.split_view(snap)
        assert (view.package_w, view.cpu_w, view.gpu_w) == pytest.approx((20.0, 5.0, 3.0))

        got = hw_view.core_rows(snap, fake_topology())
        assert [c.core_id for c in got] == [0, 1]
        assert got[0].power_w == pytest.approx(2.5) and got[1].power_w == pytest.approx(2.4)
        assert got[0].clock_mhz == pytest.approx(3100.0)  # highest of its threads (0, 1)
        assert got[1].clock_mhz == pytest.approx(3300.0)
        assert got[0].load_pct == pytest.approx(100 * 100 / 150)
        assert hw_view.find_tctl(snap) == pytest.approx(45.0)
        assert {r.key for r in hw_view.limit_rows(snap)} == {"stapm", "slow", "ppt", "apu_slow"}

    def test_no_amdgpu_and_no_zensmu_means_no_power_device(self, tmp_path):
        src = hw_source.PowerSource(None, None, drm_root=str(tmp_path / "none"), smu_root=tmp_path / "none")
        eng = Engine(roots=fake_system(tmp_path), extras=[src])
        snap = eng.sample(now=1.0)
        assert snap.device("power") is None and snap.device("cpu") is not None
        assert hw_view.split_view(snap) is None and hw_view.limit_rows(snap) == []

    @pytest.mark.parametrize(
        ("version", "watts", "limit", "expected"),
        [
            (0x620205, 110.5, 162.0, (110.5, 162.0)),
            (0x620205, 110.5, 0.0, (110.5, None)),  # a limit that cannot be real is left out
            (0x620205, float("nan"), 162.0, None),
            (0x620205, 5000.0, 162.0, None),
            (0x540104, 110.5, 162.0, None),  # power header unknown for this generation
        ],
    )
    def test_a_desktop_cpu_gets_its_package_power_from_ryzen_smu(self, tmp_path, version, watts, limit, expected):
        smu = tmp_path / "smu"
        smu.mkdir()
        floats = [0.0] * 420
        floats[2], floats[3] = limit, watts
        (smu / "pm_table").write_bytes(struct.pack("<420f", *floats))
        (smu / "pm_table_version").write_bytes(struct.pack("<I", version))
        src = hw_source.PowerSource(None, None, drm_root=str(tmp_path / "none"), smu_root=smu)
        snap = Engine(roots=fake_system(tmp_path), extras=[src]).sample(now=1.0)
        assert snap.device("power") is None
        assert [d.id for d in snap.devices].count("cpu") == 1
        dev = snap.device("cpu")
        names = [g.name for g in dev.groups]
        if expected is None:
            assert "Power" not in names
            return
        assert names[:2] == ["Temperatures", "Power"] and "Load" in names
        assert dev.reading(hw_source.CPU_PACKAGE_ID).value == pytest.approx(expected[0])
        held = dev.reading(hw_source.CPU_LIMIT_ID)
        assert (held.value if held else None) == expected[1]
        assert [hw_source.CPU_PACKAGE_ID] in pick.tiles(dev)
        assert pick.summary(dev).endswith(pick.format_reading(dev.reading(hw_source.CPU_PACKAGE_ID)))
        assert ("cpu", [hw_source.CPU_PACKAGE_ID]) in pick.overview_tiles(snap)

    def test_unsupported_metrics_format_hides_the_split_only(self, tmp_path):
        metrics = tmp_path / "gpu_metrics"
        metrics.write_bytes(make_blob(fmt=2))
        src = hw_source.PowerSource(metrics, FakePoller(TestLimits.DATA), smu_root=tmp_path / "none")
        snap = Engine(roots=fake_system(tmp_path), extras=[src]).sample(now=1.0)
        assert hw_view.split_view(snap) is None
        assert len(hw_view.limit_rows(snap)) == 4

    def test_broken_extra_source_does_not_hide_real_sensors(self, tmp_path):
        class Bad:
            def sample(self, now, pool):
                raise RuntimeError("boom")

        snap = Engine(roots=fake_system(tmp_path), extras=[Bad()]).sample(now=1.0)
        assert snap.device("cpu") is not None

    def test_core_rows_without_topology(self, tmp_path):
        snap = Engine(roots=fake_system(tmp_path)).sample(now=1.0)
        assert hw_view.core_rows(snap, None) == []

    def test_heat_badge_from_snapshot(self, tmp_path):
        src = hw_source.PowerSource(
            None, FakePoller(TestLimits.DATA), drm_root=str(tmp_path / "none"), smu_root=tmp_path / "none"
        )
        snap = Engine(roots=fake_system(tmp_path, tctl_milli=95000), extras=[src]).sample(now=1.0)
        st = limits.limit_state(hw_view.limit_rows(snap), hw_view.find_tctl(snap))
        assert st.kind == limits.HEAT


def test_unique_file_never_returns_an_existing_path(tmp_path):
    from corecycler.config.paths import unique_file

    target = tmp_path / "export.csv"
    assert unique_file(target) == target
    target.write_text("mine")
    (tmp_path / "export (2).csv").write_text("also mine")
    assert unique_file(target) == tmp_path / "export (3).csv"
    assert target.read_text() == "mine"
