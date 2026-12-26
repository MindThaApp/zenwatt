"""A value or a limit belongs to the core, card or module it is shown for; what is unknown is not shown as 0."""

from __future__ import annotations

import sys as _sys

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

import json
import os
import subprocess
from types import SimpleNamespace

from corecycler.access import zenwatt_helper as helper
from corecycler.engine.freq_cap import FreqCapper
from corecycler.monitor import gpu_metrics, hw_view
from corecycler.monitor.memory import SPD5118Reader
from corecycler.power import core_limits
from corecycler.power.igpu_clock import IgpuClock
from corecycler.profiles.results import TuningResult
from tests.test_charts import _chart
from tests.test_core_limits import bring_online, make_sysfs
from tests.test_hw_monitor_logic import fake_drm, make_blob
from tests.test_igpu_clock import make as make_card

GAPS = [0, 1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13]  # two chiplets with two of eight cores switched off each


def with_ids(tmp_path, ids):
    base = make_sysfs(tmp_path, cores=len(ids))
    for place, core in enumerate(ids):
        for cpu in (place, place + len(ids)):
            (base / f"cpu{cpu}" / "topology" / "core_id").write_text(f"{core}\n")
    return base


# -- cores --------------------------------------------------------------------


def test_limits_use_the_processors_own_core_numbers(tmp_path):
    base = with_ids(tmp_path, GAPS)
    threads = core_limits.core_threads(base)
    assert list(threads) == GAPS and threads[8] == (6, 18)
    assert core_limits.cpu_khz({8: 5000}, base) == {6: 5_000_000, 18: 5_000_000}
    with pytest.raises(ValueError, match="core 6 does not exist"):
        core_limits.cpu_khz({6: 5000}, base)


def test_only_the_core_that_failed_is_limited(tmp_path):
    result = TuningResult("r", "cpu", "Tuned", offsets={str(c): -20 for c in GAPS if c != 8}, proven_fmax_mhz=5000)
    baseline = core_limits.max_mhz(with_ids(tmp_path, GAPS))
    assert core_limits.fill_from_results([result], None, baseline)[0] == {8: 5000}


def test_a_core_that_is_off_keeps_its_number(tmp_path):
    base = with_ids(tmp_path, GAPS)
    whole_core_off(base, 3, 15)  # in the middle of a chiplet
    threads = core_limits.core_threads(base)
    assert list(threads) == GAPS and threads[3] == ()


def test_the_number_of_a_core_that_is_off_is_never_guessed(tmp_path):
    base = with_ids(tmp_path, GAPS)
    assert list(core_limits.core_threads(base)) == GAPS
    for place in range(6, 12):  # the second chiplet
        whole_core_off(base, place, place + 12)
    assert list(core_limits.core_threads(base)) == GAPS  # they were seen
    core_limits._SEEN.clear()  # started with them off
    assert list(core_limits.core_threads(base)) == GAPS[:6]
    # Limits for them wait, and the cores that are on get theirs.
    assert core_limits.cpu_khz({5: 4400, 12: 4500}, base) == {5: 4_400_000, 17: 4_400_000}
    ok, text = core_limits.apply({5: 4400, 12: 4500}, FreqCapper(base, tmp_path / "caps.json"))
    assert ok and "C12 offline" in text


def test_one_core_off_next_to_a_gap_does_not_stop_the_others(tmp_path):
    base = with_ids(tmp_path, GAPS)
    whole_core_off(base, 6, 18)
    assert list(core_limits.core_threads(base)) == [c for c in GAPS if c != 8]
    assert core_limits.cpu_khz({13: 4400}, base) == {11: 4_400_000, 23: 4_400_000}


def test_a_set_recorded_with_the_old_numbers_stays_with_its_cores(tmp_path):
    base = with_ids(tmp_path, GAPS)
    record = tmp_path / "caps.json"
    record.write_text(json.dumps({"scaling_max_freq": {"0": 5}, "core_set_mhz": {"5": 4400, "8": 4500}}))
    capper = FreqCapper(base, record)
    assert capper.core_set() == {5: 4400, 10: 4500}
    assert core_limits.apply({8: 4600}, capper)[0]
    assert FreqCapper(base, record).core_set() == {8: 4600}


def whole_core_off(base, *cpus):
    for cpu in cpus:
        for sub in ("cpufreq", "topology"):
            for f in (base / f"cpu{cpu}" / sub).iterdir():
                f.unlink()
            (base / f"cpu{cpu}" / sub).rmdir()
        (base / f"cpu{cpu}" / "online").write_text("0\n")


@pytest.mark.parametrize("side_by_side", [False, True])
@pytest.mark.parametrize("off", ["core 1", "second threads", "cpu 1"])
def test_core_power_stays_with_its_core(tmp_path, off, side_by_side):
    pairs = [(2 * c, 2 * c + 1) if side_by_side else (c, c + 4) for c in range(4)]
    gone = {"core 1": set(pairs[1]), "second threads": {b for _, b in pairs}, "cpu 1": {1}}[off]
    base = tmp_path / "cpu"
    for pair in pairs:
        for cpu in pair:
            (base / f"cpu{cpu}").mkdir(parents=True)
            (base / f"cpu{cpu}" / "online").write_text("0\n" if cpu in gone else "1\n")
        for cpu in set(pair) - gone:
            bring_online(base, cpu, sorted(set(pair) - gone))
    (base / "smt").mkdir()
    (base / "smt" / "control").write_text("off\n" if off == "second threads" else "on\n")
    watts = {f"power/core/{i}": w for i, w in enumerate((2.0, 0.5, 9.5, 3.0))}
    snap = SimpleNamespace(reading=lambda k: SimpleNamespace(value=watts[k]) if k in watts else None)
    on = {c: tuple(sorted(set(p) - gone)) for c, p in enumerate(pairs) if set(p) - gone}
    topology = SimpleNamespace(cores={c: SimpleNamespace(logical_cpus=t) for c, t in on.items()})
    rows = hw_view.core_rows(snap, topology, core_limits.core_places(base))
    assert {r.core_id: r.power_w for r in rows} == {c: watts[f"power/core/{c}"] for c in on}


# -- graphics cards -------------------------------------------------------------


def discrete_blob():
    blob = bytearray(make_blob())
    blob[2:4] = bytes((1, 3))
    return bytes(blob)


def test_the_power_split_comes_from_the_apu_not_the_first_card(tmp_path):
    root = fake_drm(tmp_path, {"card0": ("amdgpu", discrete_blob()), "card1": ("amdgpu", make_blob())})
    assert gpu_metrics.find_amdgpu_metrics(root).parts[-3] == "card1"


@pytest.mark.parametrize("apu_format", [2, 3])
def test_the_igpu_clock_is_never_the_graphics_cards(tmp_path, apu_format):
    card = make_card(tmp_path, "card0")
    (card / "gpu_metrics").write_bytes(discrete_blob())
    assert IgpuClock(tmp_path).find() is None  # only a graphics card: nothing to limit
    apu = make_card(tmp_path, "card1")
    (apu / "gpu_metrics").write_bytes(bytes((0x78, 0, apu_format, 1)) + bytes(100))
    assert IgpuClock(tmp_path).find() == apu


@pytest.mark.parametrize("told_by", ["board_info", "gpu_metrics"])
def test_the_boot_script_never_limits_the_graphics_card(tmp_path, told_by):
    drm = tmp_path / "sys" / "class" / "drm"
    card = make_card(drm, "card0")
    if told_by == "board_info":
        (card / "board_info").write_text("type : cem\n")
    else:
        (card / "gpu_metrics").write_bytes(discrete_blob())

    def run():
        (tmp_path / "etc" / "corecycler").mkdir(parents=True, exist_ok=True)
        (tmp_path / "etc" / "corecycler" / "igpu-clock.conf").write_text("MAX_MHZ=2200\n")
        env = {f"CORECYCLER_{k}_ROOT": str(tmp_path) for k in ("SYSFS", "ETC", "RUN")}
        env |= {"PATH": os.environ["PATH"], "CORECYCLER_WAIT": "0"}
        return subprocess.run(["sh", "-c", helper.IGPU_APPLY_SCRIPT], env=env, capture_output=True).returncode

    def level(dev):
        return (dev / "power_dpm_force_performance_level").read_text().strip()

    assert run() == 1 and level(card) == "auto"  # only a graphics card: nothing to limit
    apu = make_card(drm, "card1")
    assert run() == 0 and (level(card), level(apu)) == ("auto", "manual")  # alone among the ones not told
    other = make_card(drm, "card2")
    (apu / "power_dpm_force_performance_level").write_text("auto\n")
    assert run() == 1 and level(apu) == level(other) == "auto"
    (other / "gpu_metrics").write_bytes(bytes((0x78, 0, 2, 1)) + bytes(100))
    assert run() == 0 and (level(card), level(apu), level(other)) == ("auto", "auto", "manual")


# -- memory modules -------------------------------------------------------------


def test_a_module_that_gives_no_temperature_shows_none(tmp_path):
    from corecycler.gui.memory_tab import MemoryTab

    for i, milli in enumerate((41000, 47500)):
        dev = tmp_path / f"hwmon{i}"
        dev.mkdir()
        (dev / "name").write_text("spd5118\n")
        (dev / "temp1_input").write_text(f"{milli}\n")
    labels = [SimpleNamespace(text="", setText=lambda t, i=i: labels[i].__dict__.update(text=t)) for i in range(2)]
    tab = SimpleNamespace(_spd_reader=SPD5118Reader(hwmon_base=tmp_path), _temp_labels=labels)
    MemoryTab._update_temperatures(tab)
    assert [lbl.text for lbl in labels] == ["DIMM 1: 41.0C", "DIMM 2: 47.5C"]
    (tmp_path / "hwmon0" / "temp1_input").write_text("garbage\n")
    (tmp_path / "hwmon1" / "temp1_input").write_text("52000\n")
    MemoryTab._update_temperatures(tab)
    assert [lbl.text for lbl in labels] == ["DIMM 1: --", "DIMM 2: 52.0C"]
    (tmp_path / "hwmon1" / "temp1_input").unlink()
    MemoryTab._update_temperatures(tab)
    assert [lbl.text for lbl in labels] == ["DIMM 1: --", "DIMM 2: --"]


# -- unknown is not zero ----------------------------------------------------------


def test_a_current_that_is_not_known_is_not_zero():
    from corecycler.gui.monitor_tab import MonitorTab
    from corecycler.smu.pmtable import PMTableData

    class Label:
        def setText(self, text):  # noqa: N802
            self.text = text

    pm = PMTableData(ppt_limit_w=225, ppt_value_w=142, tdc_limit_a=190, tdc_value_a=95, edc_limit_a=230)
    table = SimpleNamespace(is_available=lambda: True, read=lambda: pm)
    tab = SimpleNamespace(_pmtable=table, _ppt_label=Label(), _tdc_label=Label(), _edc_label=Label())
    MonitorTab._update_power_limits(tab)
    assert tab._edc_label.text == "EDC: --/230A" and tab._tdc_label.text == "TDC: 95/190A (50%)"


def test_an_empty_chart_has_no_value():
    chart = _chart(title="Vcore", unit="V")
    assert chart.value_text() == "Vcore: --"
    chart.add_value(1.25)
    assert chart.value_text() == "Vcore: 1.2 V"
    chart.clear()
    assert chart.value_text() == "Vcore: --"
