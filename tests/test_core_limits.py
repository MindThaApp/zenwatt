"""Per-core clock limits: topology, record, profile files, apply, boot, fill from results."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from corecycler.engine import freq_cap
from corecycler.engine.freq_cap import FreqCapper
from corecycler.power import boot_profile, core_limits, zenwatt_profile
from corecycler.power.boot_profile import BootProfileStatus
from corecycler.power.zenwatt_profile import Extras
from corecycler.profiles import store
from corecycler.profiles import workload as wl
from corecycler.profiles.results import STOCK_CPU, STOCK_GPU, TuningResult, stock_result
from tests import sample_profiles

STOCKS = [stock_result("cpu"), stock_result("gpu")]
MAX = 5_187_500
MIN = 625_000


def make_sysfs(tmp_path, cores=4, smt=True, current=MAX, offline=(), smt_control=None):
    """cpuN and cpuN+cores are SMT siblings (the AMD layout). ``offline`` CPUs
    read online=0 and have no cpufreq or topology (as in sysfs); an online
    CPU lists only its online siblings."""
    base = tmp_path / "cpu"
    for c in range(cores):
        sib = [c, c + cores] if smt else [c]
        for cpu in sib:
            d = base / f"cpu{cpu}"
            d.mkdir(parents=True)
            if cpu in offline:
                (d / "online").write_text("0\n")
                continue
            if cpu:
                (d / "online").write_text("1\n")
            bring_online(base, cpu, [n for n in sib if n not in offline], current)
    if smt_control:
        (base / "smt").mkdir()
        (base / "smt" / "control").write_text(smt_control + "\n")
    return base


def bring_online(base, cpu, siblings, current=MAX):
    d = base / f"cpu{cpu}"
    (d / "cpufreq").mkdir(exist_ok=True)
    (d / "topology").mkdir(exist_ok=True)
    if cpu:
        (d / "online").write_text("1\n")
    for n in siblings:
        if (base / f"cpu{n}" / "topology").is_dir():
            (base / f"cpu{n}" / "topology" / "thread_siblings_list").write_text(",".join(map(str, siblings)) + "\n")
    for name, v in (("cpuinfo_max_freq", MAX), ("cpuinfo_min_freq", MIN), ("scaling_max_freq", current)):
        if not (d / "cpufreq" / name).exists():
            (d / "cpufreq" / name).write_text(f"{v}\n")


def take_offline(base, cpu, sibling):
    """As the kernel does: online=0, cpufreq and topology gone, the sibling alone."""
    d = base / f"cpu{cpu}"
    for sub in ("cpufreq", "topology"):
        for f in (d / sub).iterdir():
            f.unlink()
        (d / sub).rmdir()
    (d / "online").write_text("0\n")
    (base / f"cpu{sibling}" / "topology" / "thread_siblings_list").write_text(f"{sibling}\n")


def khz(base, cpu):
    return int((base / f"cpu{cpu}" / "cpufreq" / "scaling_max_freq").read_text())


@pytest.fixture
def sysfs(tmp_path):
    return make_sysfs(tmp_path)


@pytest.fixture
def capper(tmp_path, sysfs):
    return FreqCapper(sysfs, tmp_path / "state" / "caps.json")


# --- topology and "now" ------------------------------------------------------------


def test_sixteen_cores_map_to_their_two_threads(tmp_path):
    base = make_sysfs(tmp_path, cores=16)
    threads = core_limits.core_threads(base)
    assert len(threads) == 16
    assert threads[0] == (0, 16) and threads[15] == (15, 31)


def test_siblings_are_read_from_sysfs_not_assumed(tmp_path):
    base = make_sysfs(tmp_path, cores=2)
    for cpu, text in ((0, "0,3"), (3, "0,3"), (1, "1-2"), (2, "1-2")):
        (base / f"cpu{cpu}" / "topology" / "thread_siblings_list").write_text(text + "\n")
    assert core_limits.core_threads(base) == {0: (0, 3), 1: (1, 2)}


def test_no_topology_gives_no_cores(tmp_path):
    assert core_limits.core_threads(tmp_path / "nowhere") == {}
    assert core_limits.now_mhz(tmp_path / "nowhere") == {}


def test_now_is_the_lowest_thread_limit_in_mhz(sysfs):
    (sysfs / "cpu5" / "cpufreq" / "scaling_max_freq").write_text("4000000\n")
    now = core_limits.now_mhz(sysfs)
    assert now[0] == 5187 and now[1] == 4000


def test_one_parser_refuses_every_bad_entry():
    assert core_limits.parse(None) == {}
    assert core_limits.parse({"1": 4000}) == {1: 4000}
    for bad in (
        [1],
        {"x": 4000},
        {"1": 4000.5},
        {"1": True},
        {"1": 50},
        {"1": 99999},
        {"-1": 4000},
        {"1": 4000, "x": 1},
    ):
        with pytest.raises(core_limits.InvalidLimits, match="core_max_mhz"):
            core_limits.parse(bad)


def test_cpu_khz_hits_both_threads_and_refuses_unknown_cores(sysfs):
    assert core_limits.cpu_khz({1: 4800}, sysfs) == {1: 4_800_000, 5: 4_800_000}
    with pytest.raises(ValueError, match="core 9"):
        core_limits.cpu_khz({9: 4800}, sysfs)


# --- the record and the write ------------------------------------------------------


def test_limits_write_both_threads_and_nothing_else(capper, sysfs):
    ok, _ = core_limits.apply({1: 4_000, 2: 3_500}, capper)
    assert ok
    assert [khz(sysfs, c) for c in (1, 5, 2, 6)] == [4_000_000, 4_000_000, 3_500_000, 3_500_000]
    assert [khz(sysfs, c) for c in (0, 4, 3, 7)] == [MAX] * 4


def test_the_lower_of_all_core_limit_and_core_limit_wins(capper, sysfs):
    assert capper.set_ceiling(4_200_000) is None
    core_limits.apply({0: 4_800, 1: 3_800}, capper)
    assert khz(sysfs, 0) == 4_200_000  # the all-core limit is lower
    assert khz(sysfs, 1) == 3_800_000  # the core limit is lower
    assert khz(sysfs, 2) == 4_200_000
    assert capper.clear_ceiling()
    assert khz(sysfs, 0) == 4_800_000 and khz(sysfs, 2) == MAX and khz(sysfs, 1) == 3_800_000  # core limits stay


def test_a_new_set_replaces_the_old_one_and_empty_lifts_all(capper, sysfs):
    core_limits.apply({1: 4_000}, capper)
    core_limits.apply({2: 4_100}, capper)
    assert khz(sysfs, 1) == MAX and khz(sysfs, 2) == 4_100_000
    ok, _ = core_limits.apply({}, capper)
    assert ok and khz(sysfs, 2) == MAX
    assert not (capper.state_file).exists()  # nothing recorded any more


def test_a_limit_survives_a_test_cap_restore_and_all_lifts_with_restore_all(capper, sysfs):
    core_limits.apply({1: 4_000}, capper)
    assert capper.apply((1,), 50) is None
    assert capper.restore()
    assert khz(sysfs, 1) == 4_000_000
    assert capper.restore_all()
    assert khz(sysfs, 1) == MAX and capper.core_limits() == {}


def test_an_unwritable_cpu_refuses_and_leaves_nothing(capper, sysfs):
    (sysfs / "cpu5" / "cpufreq" / "scaling_max_freq").chmod(0o444)
    try:
        ok, msg = core_limits.apply({1: 4_000}, capper)
    finally:
        (sysfs / "cpu5" / "cpufreq" / "scaling_max_freq").chmod(0o644)
    assert not ok and "not writable" in msg
    assert khz(sysfs, 1) == MAX and capper.core_limits() == {}


def test_a_limit_from_an_earlier_boot_is_lifted_at_start(capper, sysfs, monkeypatch):
    monkeypatch.setattr(freq_cap, "_boot_id", lambda: "old")
    core_limits.apply({1: 4_000}, capper)
    monkeypatch.setattr(freq_cap, "_boot_id", lambda: "new")
    assert "per-core" in freq_cap.restore_stale(capper)
    assert khz(sysfs, 1) == MAX and capper.core_limits() == {}


# --- profile files -----------------------------------------------------------------


def test_sidecar_round_trip_and_validation():
    ex = Extras(core_max_mhz={1: 4000, 5: 3900})
    back = zenwatt_profile.parse_sidecar(zenwatt_profile.sidecar_text(ex))
    assert back.core_max_mhz == {1: 4000, 5: 3900}
    assert "core_max_mhz" not in zenwatt_profile.sidecar_text(Extras())
    bad = json.dumps({"schema": 1, "core_max_mhz": {"1": "fast"}})
    with pytest.raises(ValueError, match="core_max_mhz"):
        zenwatt_profile.parse_sidecar(bad)


def test_save_and_load_only_the_changed_cores(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("p", fmax_mhz=4500))
    assert "core_max_mhz" not in json.loads(zenwatt_profile.sidecar_path(path).read_text())
    prof = store.load(path)
    assert prof.core_max_mhz is None
    prof.core_max_mhz = {1: 4000, 5: 3900}
    store.save(path, prof)
    again = store.load(path)
    assert again.core_max_mhz == {1: 4000, 5: 3900}
    assert json.loads(zenwatt_profile.sidecar_path(path).read_text())["core_max_mhz"] == {"1": 4000, "5": 3900}
    again.core_max_mhz = None
    store.save(path, again)
    assert "core_max_mhz" not in json.loads(zenwatt_profile.sidecar_path(path).read_text())


def test_a_save_that_leaves_the_limits_alone_keeps_the_files_byte_identical(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("p", fmax_mhz=4500, igpu_max_mhz=2000))
    side = zenwatt_profile.sidecar_path(path)
    prof = store.load(path)
    prof.core_max_mhz = {1: 4000}
    store.save(path, prof)
    before = (path.read_bytes(), side.read_bytes())
    store.save(path, store.load(path))
    assert (path.read_bytes(), side.read_bytes()) == before


def test_a_profile_without_the_key_is_untouched_by_an_unrelated_save(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("p", fmax_mhz=4500))
    side = zenwatt_profile.sidecar_path(path)
    before = side.read_bytes()
    prof = store.load(path)
    store.save(path, prof)
    assert side.read_bytes() == before


# --- apply -------------------------------------------------------------------------


def test_the_plan_has_one_per_core_step_and_none_without_limits():
    plan = wl.plan_apply(
        wl.WorkloadProfile("p", cpu_result=STOCK_CPU, gpu_result=STOCK_GPU, core_max_mhz={5: 3900, 1: 4000}),
        STOCKS,
        allow_unproven=True,
    )
    steps = [s for s in plan.steps if s.core_mhz is not None]
    assert len(steps) == 1 and steps[0].core_mhz == ((1, 4000), (5, 3900))
    plain = wl.plan_apply(wl.WorkloadProfile("p"), STOCKS, allow_unproven=True)
    assert not any(s.core_mhz is not None for s in plain.steps)
    bad = wl.plan_apply(
        wl.WorkloadProfile("p", cpu_result=STOCK_CPU, gpu_result=STOCK_GPU, core_max_mhz={1: 20}),
        STOCKS,
        allow_unproven=True,
    )
    assert bad.refused


def test_apply_sends_the_limits_to_the_capper(capper, sysfs):
    zen, igpu = MagicMock(), MagicMock()
    zen.run_write.return_value = (True, "ok")
    prof = wl.WorkloadProfile(
        "p",
        cpu_result=None,
        gpu_result=None,
        fmax_mhz=None,
        stapm_w=None,
        slow_w=None,
        fast_w=None,
        igpu_set=False,
        core_max_mhz={1: 4000},
    )
    rep = wl.apply(prof, zen, igpu, STOCKS, preview=False, allow_unproven=True, is_tuning=lambda: False, capper=capper)
    assert rep.ok and any("C1 4000 MHz" in d for d in rep.done)
    assert khz(sysfs, 1) == 4_000_000 and khz(sysfs, 5) == 4_000_000
    zen.run_write.assert_not_called()


def test_apply_helper_calls_are_the_capper_only():
    cap = MagicMock()
    cap.base = "/nonexistent"
    cap.set_core_limits.return_value = None
    with patch.object(core_limits, "cpu_khz", return_value={1: 4_000_000, 5: 4_000_000}) as m:
        assert core_limits.apply({1: 4000}, cap)[0]
    m.assert_called_once()
    cap.set_core_limits.assert_called_once_with({1: 4_000_000, 5: 4_000_000}, {1: 4000})


def test_apply_reports_a_failed_write(capper):
    zen, igpu = MagicMock(), MagicMock()
    prof = wl.WorkloadProfile(
        "p",
        cpu_result=None,
        gpu_result=None,
        fmax_mhz=None,
        stapm_w=None,
        slow_w=None,
        fast_w=None,
        igpu_set=False,
        core_max_mhz={9: 4000},
    )
    rep = wl.apply(prof, zen, igpu, STOCKS, preview=False, allow_unproven=True, is_tuning=lambda: False, capper=capper)
    assert not rep.ok and "core 9" in rep.message


# --- boot --------------------------------------------------------------------------


def test_boot_run_applies_the_per_core_limits_kept_in_the_boot_conf(tmp_path, capper, sysfs):
    boot = boot_profile.parse_conf("PROFILE=daily\nSOURCE=/nowhere/daily.toml\nCORE_MAX_MHZ=1:3800\n")
    assert boot.core_mhz == {1: 3800}
    with patch.object(freq_cap, "recorded_earlier_boot", return_value=False):
        assert boot_profile.run(["apply"], capper, boot) == 0
    assert khz(sysfs, 1) == 3_800_000 and khz(sysfs, 5) == 3_800_000 and khz(sysfs, 0) == MAX


def test_boot_run_keeps_the_all_core_limit_and_adds_the_core_limit(tmp_path, capper, sysfs):
    boot = BootProfileStatus("daily", "/nowhere/daily.toml", 4500, None, {1: 3800})
    with patch.object(freq_cap, "recorded_earlier_boot", return_value=False):
        assert boot_profile.run(["apply"], capper, boot) == 0
    assert khz(sysfs, 0) == 4_500_000 and khz(sysfs, 1) == 3_800_000


def test_boot_run_without_any_limit_does_nothing(tmp_path):
    capper = MagicMock()
    toml = tmp_path / "daily.toml"
    toml.write_text("")
    assert boot_profile.run(["apply"], capper, BootProfileStatus("daily", str(toml), None, None)) == 0
    capper.set_ceiling.assert_not_called()
    capper.set_core_limits.assert_not_called()


def test_use_at_boot_installs_the_units_for_core_limits_alone(tmp_path):
    runs = []

    def run(argv, **kw):
        runs.append(argv)
        return MagicMock(returncode=0, stdout="", stderr="")

    bp = boot_profile.BootProfile(tmp_path / "root", run)
    installs = []
    bp._install = lambda *a: installs.append(a)  # type: ignore[method-assign]
    kw = {"python": "/py", "pythonpath": "/src", "owner": "alice"}
    ok, msg = bp.enable("daily", "/p.toml", None, None, core_mhz={1: 3800, 5: 3600}, **kw)
    assert ok and "per-core" in msg
    assert installs == [
        ("boot-conf", "daily", "/p.toml", "", "", "1:3800,5:3600"),
        ("cpu-clock", "alice", "/py", "/src"),
    ]
    installs.clear()
    ok, _ = bp.enable("daily", "/p.toml", None, None, has_co=True, **kw)  # CO alone: the units still come
    assert ok and [i[0] for i in installs] == ["boot-conf", "cpu-clock"] and len(installs[0]) == 5
    installs.clear()
    ok, _ = bp.enable("daily", "/p.toml", None, None, **kw)
    assert ok and [i[0] for i in installs] == ["boot-conf"]


def test_set_boot_passes_the_core_limits_snapshot(tmp_path):
    toml = tmp_path / "p.toml"
    toml.write_text("[curve_optimizer]\nall = -10\n")
    zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(Extras(core_max_mhz={1: 3800})))
    bp = MagicMock()
    bp.enable.return_value = (True, "ok")
    igpu = MagicMock()
    igpu.status.return_value = MagicMock(enabled=False)
    spec = MagicMock(python="/py", pythonpath="/src", owner="alice")
    res = zenwatt_profile.set_boot(toml, lambda: (True, "ok"), igpu, bp, spec)
    assert not res.failed
    assert bp.enable.call_args.kwargs["core_mhz"] == {1: 3800}
    assert bp.enable.call_args.kwargs["has_co"] is True


# --- fill from results -------------------------------------------------------------


def _result(offsets, fmax=4500.0, rid="r1", created="2026-01-01"):
    return TuningResult(rid, "cpu", "Tuned", offsets, proven_fmax_mhz=fmax, created=created)


NOW = {c: 5187 for c in range(16)}


def test_fill_lowers_the_cores_the_result_did_not_prove():
    good = {str(c): -20 for c in (0, 2, 3, 4, 6, 11, 12)}
    out, msg = core_limits.fill_from_results([_result(good)], "r1", NOW)
    assert sorted(out) == [1, 5, 7, 8, 9, 10, 13, 14, 15]
    assert set(out.values()) == {4500} and "9 core" in msg


def test_fill_never_raises_a_limit_and_prefers_the_chosen_result():
    now = dict(NOW)
    now[1] = 4000  # already lower than the proven clock
    a = _result({"0": -1}, 4500.0, "a", "2026-01-01")
    b = _result({"0": -1}, 4300.0, "b", "2026-02-01")
    out, _ = core_limits.fill_from_results([a, b], "a", now)
    assert 1 not in out and out[2] == 4500
    out, _ = core_limits.fill_from_results([a, b], None, now)  # the newest
    assert out[2] == 4300


@pytest.mark.parametrize(
    "results",
    [[], [TuningResult("s", "cpu", "Stock", stock=True)], [_result({})], [_result({"0": -1}, fmax=None)]],
)
def test_fill_with_no_result_data_changes_nothing_and_says_so(results):
    out, msg = core_limits.fill_from_results(results, None, NOW)
    assert out == {} and "nothing filled" in msg


def test_fill_with_every_core_passed_changes_nothing():
    out, msg = core_limits.fill_from_results([_result({str(c): -5 for c in range(16)})], "r1", NOW)
    assert out == {} and "nothing filled" in msg


# --- the editor ----------------------------------------------------------------------

ROW = {
    "id": 1,
    "session_id": 1,
    "created_at": "2026-03-01T10:00:00",
    "snapshot_json": json.dumps({"offsets": {"0": -20, "2": -10}, "fmax_mhz": 4000.0, "recipe": {}}),
}
QUESTION = "corecycler.gui.profiles_panel.QMessageBox.question"


@pytest.fixture
def panel(tmp_path, sysfs):
    from PySide6.QtWidgets import QApplication

    from corecycler.gui.profiles_panel import ProfilesPanel

    QApplication.instance() or QApplication([])
    zen, ig = MagicMock(), MagicMock()
    zen.pbo_get.return_value = MagicMock(fmax_mhz=4800.0)
    zen.telemetry.return_value = None
    zen.run_write.return_value = (True, "ok")
    ig.read.return_value = MagicMock(range_max=2900, od_max=2900)
    ig.set_max.return_value = (True, "ok")
    ig.reset.return_value = (True, "ok")
    cap = FreqCapper(sysfs, tmp_path / "state" / "caps.json")
    sample_profiles.write(tmp_path / "profiles")
    p = ProfilesPanel(
        zen,
        ig,
        base=tmp_path,
        snapshot_rows=lambda: [ROW],
        is_tuning=lambda: False,
        async_io=False,
        directory=tmp_path / "profiles",
        capper=lambda: cap,
        cpu_sysfs=sysfs,
    )
    return p


def _row(panel, core):
    return panel._core_spins[core]


def _select(panel, name):
    for i in range(panel._list.count()):
        if panel._list.itemData(i) == name:
            panel._list.setCurrentIndex(i)
            return
    raise AssertionError(name)


def test_every_core_row_is_prefilled_with_what_the_profile_gives_it(panel, sysfs):
    assert sorted(panel._core_spins) == [0, 1, 2, 3]
    assert {_row(panel, c).value() for c in range(4)} == {4800}  # the profile's own Fmax
    assert panel._now["core2"].text() == "now 5187 MHz"
    assert panel._sections["core_limits"].toggle.text() == "Per-core limits"


def test_a_core_limit_in_the_profile_shows_instead_of_the_current_one(panel, tmp_path):
    path = store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", fmax_mhz=None, core_max_mhz={1: 4000}))
    panel.reload("Mine")
    assert path.exists()
    assert _row(panel, 1).value() == 4000 and _row(panel, 0).value() == 5187  # no Fmax: the hardware maximum
    assert panel._now["core1"].text() == "now 5187 MHz"


def test_save_stores_only_the_changed_cores(panel, tmp_path):
    _select(panel, "Quiet")
    _row(panel, 2).setValue(4300)
    _row(panel, 3).setValue(5000)
    panel._save()
    prof = store.find("Quiet", tmp_path / "profiles").profile
    assert prof.core_max_mhz == {2: 4300, 3: 5000}
    panel.reload("Quiet")
    _row(panel, 3).setValue(4100)
    panel._save()
    assert store.find("Quiet", tmp_path / "profiles").profile.core_max_mhz == {2: 4300, 3: 4100}


def test_an_unrelated_save_does_not_add_limits(panel, tmp_path):
    _select(panel, "Quiet")
    panel._save()
    side = zenwatt_profile.sidecar_path(store.find("Quiet", tmp_path / "profiles").path)
    assert "core_max_mhz" not in json.loads(side.read_text())


def test_clear_limits_removes_the_stored_ones(panel, tmp_path):
    store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", core_max_mhz={1: 4000}))
    panel.reload("Mine")
    panel._clear_core_limits()
    assert _row(panel, 1).value() == 4800  # the profile's Fmax, not the live limit
    panel._save()
    assert store.find("Mine", tmp_path / "profiles").profile.core_max_mhz is None


def test_try_now_writes_the_limit_to_both_threads_without_saving(panel, tmp_path, sysfs):
    _select(panel, "Quiet")
    _row(panel, 1).setValue(3500)
    with patch(QUESTION, return_value=QMessageBox_YES()):
        panel._try_now()
    # Quiet's own Fmax holds every core at 3800; core 1 goes lower still
    assert khz(sysfs, 1) == 3_500_000 and khz(sysfs, 5) == 3_500_000 and khz(sysfs, 0) == 3_800_000
    assert panel._now["core1"].text() == "now 3500 MHz"
    assert store.find("Quiet", tmp_path / "profiles").profile.core_max_mhz is None


def test_apply_uses_the_saved_limit(panel, tmp_path, sysfs):
    store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", core_max_mhz={2: 4100}))
    panel.reload("Mine")
    with patch(QUESTION, return_value=QMessageBox_YES()):
        panel._apply()
    assert khz(sysfs, 2) == 4_100_000 and khz(sysfs, 6) == 4_100_000


def test_fill_from_results_lowers_the_weak_cores(panel):
    panel._cpu.setCurrentIndex(max(panel._cpu.findData(next(r.id for r in panel._results if not r.stock)), 0))
    panel._fill_core_from_results()
    # the snapshot proved cores 0 and 2 at 4000 MHz; 1 and 3 are weak
    assert [_row(panel, c).value() for c in range(4)] == [4800, 4000, 4800, 4000]
    assert panel._core_edits == {1: 4000, 3: 4000}


def test_fill_from_results_without_data_does_nothing_and_says_so(tmp_path, sysfs):
    from PySide6.QtWidgets import QApplication

    from corecycler.gui.profiles_panel import ProfilesPanel

    QApplication.instance() or QApplication([])
    sample_profiles.write(tmp_path / "profiles")
    p = ProfilesPanel(
        MagicMock(),
        MagicMock(),
        base=tmp_path,
        snapshot_rows=lambda: [],
        is_tuning=lambda: False,
        async_io=False,
        directory=tmp_path / "profiles",
        cpu_sysfs=sysfs,
    )
    p._fill_core_from_results()
    assert not p._core_edits and "nothing filled" in p._status.text()
    assert {_row(p, c).value() for c in range(4)} == {4800}


def QMessageBox_YES():  # noqa: N802
    from PySide6.QtWidgets import QMessageBox

    return QMessageBox.StandardButton.Yes


# --- per-core limits travel with Curve Optimizer --------------------------------------


def _bare(**kw):
    """A profile that sets nothing but what ``kw`` gives (no CO, no Fmax, no power)."""
    base = {
        "cpu_result": None,
        "gpu_result": None,
        "fmax_mhz": None,
        "stapm_w": None,
        "slow_w": None,
        "fast_w": None,
        "igpu_set": False,
        "cores": None,
    }
    return wl.WorkloadProfile("p", **{**base, **kw})


KW = {"preview": False, "allow_unproven": True, "is_tuning": lambda: False}


def test_a_co_profile_without_limits_lifts_those_an_earlier_one_left(capper, sysfs):
    zen, igpu = MagicMock(), MagicMock()
    zen.run_write.return_value = (True, "ok")
    assert wl.apply(_bare(core_max_mhz={1: 4000}), zen, igpu, STOCKS, capper=capper, **KW).ok
    assert khz(sysfs, 1) == 4_000_000
    co = _bare(co_all=-10)
    plan = wl.plan_apply(co, STOCKS, allow_unproven=True, capper=capper)
    assert [s.label for s in plan.steps] == ["Set all-core offset to -10", "Lift per-core clock limits"]
    rep = wl.apply(co, zen, igpu, STOCKS, capper=capper, **KW)
    assert rep.ok and khz(sysfs, 1) == MAX and khz(sysfs, 5) == MAX and capper.core_set() == {}
    assert [s.label for s in wl.plan_apply(co, STOCKS, allow_unproven=True, capper=capper).steps] == [
        "Set all-core offset to -10"
    ]  # nothing left to lift


def test_a_profile_without_co_or_limits_leaves_the_set_as_it_is(capper, sysfs):
    core_limits.apply({1: 4000}, capper)
    plain = _bare(stapm_w=40, slow_w=40, fast_w=50)
    plan = wl.plan_apply(plain, STOCKS, allow_unproven=True, capper=capper)
    assert not any(s.core_mhz is not None for s in plan.steps)
    zen, igpu = MagicMock(), MagicMock()
    zen.run_write.return_value = (True, "ok")
    assert wl.apply(plain, zen, igpu, STOCKS, capper=capper, **KW).ok
    assert khz(sysfs, 1) == 4_000_000 and capper.core_set() == {1: 4000}


def test_a_profile_with_other_limits_replaces_the_set_exactly(capper, sysfs):
    core_limits.apply({1: 4000}, capper)
    core_limits.apply({2: 3900}, capper)
    assert khz(sysfs, 1) == MAX and capper.core_limits() == {2: 3_900_000, 6: 3_900_000}
    assert capper.core_set() == {2: 3900}


def test_auto_switch_follows_the_co_rule(panel, tmp_path, sysfs):
    cap = panel._capper()
    core_limits.apply({1: 4000}, cap)
    d = tmp_path / "profiles"
    plain = _bare(stapm_w=40, slow_w=40, fast_w=50)
    plain.name = "Plain"
    store.create(d, plain)
    store.create(d, wl.WorkloadProfile("Tuned", cpu_result=STOCK_CPU, gpu_result=None, fmax_mhz=None, cores=None))
    panel._results = STOCKS
    apply_fn = panel._make_switcher()._apply
    assert apply_fn("Plain")
    assert khz(sysfs, 1) == 4_000_000  # no CO, no limits: the set stays
    assert apply_fn("Tuned")
    assert khz(sysfs, 1) == MAX and cap.core_set() == {}  # a CO profile without limits lifts them


# --- order and rollback ----------------------------------------------------------------


def test_limits_go_down_before_co_and_fmax_and_up_after(capper, sysfs):
    core_limits.apply({1: 4000, 2: 3000}, capper)
    prof = _bare(co_all=-15, fmax_mhz=4500, stapm_w=40, slow_w=40, fast_w=50, core_max_mhz={1: 3500, 2: 4500, 3: 4000})
    with patch.object(wl.fmax_floor, "floor_mhz", return_value=None):
        plan = wl.plan_apply(prof, STOCKS, allow_unproven=True, capper=capper)
    labels = [s.label for s in plan.steps]
    cores = [s.core_mhz for s in plan.steps if s.core_mhz is not None]
    assert cores == [((1, 3500), (2, 3000), (3, 4000)), ((1, 3500), (2, 4500), (3, 4000))]
    first = next(i for i, s in enumerate(plan.steps) if s.core_mhz is not None)
    last = max(i for i, s in enumerate(plan.steps) if s.core_mhz is not None)
    co = labels.index("Set all-core offset to -15")
    fmax = next(i for i, t in enumerate(labels) if t.startswith("Set Fmax"))
    power = next(i for i, t in enumerate(labels) if t.startswith("Set power limits"))
    assert first < min(co, fmax, power) and last > max(co, fmax, power)


def test_only_lower_limits_need_no_raise_step_and_only_raised_ones_go_last(capper, sysfs):
    core_limits.apply({1: 4000}, capper)
    down = wl.plan_apply(_bare(co_all=-5, core_max_mhz={1: 3500}), STOCKS, allow_unproven=True, capper=capper)
    assert [s.label for s in down.steps] == ["Limit core clocks: C1 3500 MHz", "Set all-core offset to -5"]
    up = wl.plan_apply(_bare(co_all=-5, core_max_mhz={1: 4500}), STOCKS, allow_unproven=True, capper=capper)
    assert [s.label for s in up.steps] == ["Set all-core offset to -5", "Limit core clocks: C1 4500 MHz"]


def test_a_failed_first_lowering_step_rolls_back_nothing_it_did_not_write(capper, sysfs):
    zen, igpu = MagicMock(), MagicMock()
    zen.run_write.return_value = (True, "ok")
    igpu.reset.return_value = (True, "ok")
    (sysfs / "cpu6" / "cpufreq" / "scaling_max_freq").chmod(0o444)
    try:
        rep = wl.apply(_bare(co_all=-10, core_max_mhz={1: 4500, 2: 3900}), zen, igpu, STOCKS, capper=capper, **KW)
    finally:
        (sysfs / "cpu6" / "cpufreq" / "scaling_max_freq").chmod(0o644)
    assert not rep.ok and "Limit core clocks" in rep.message and "Nothing else was changed" in rep.message
    zen.run_write.assert_not_called()  # no CO write, so no ZenSMU rollback
    igpu.reset.assert_not_called()
    assert khz(sysfs, 1) == MAX and capper.core_set() == {}


def test_a_failed_raise_after_the_co_rolls_back(capper, sysfs):
    from corecycler.power.zensmu import ROLLBACK

    core_limits.apply({1: 3500}, capper)
    zen, igpu = MagicMock(), MagicMock()
    zen.run_write.return_value = (True, "ok")
    igpu.reset.return_value = (True, "ok")
    real = capper._write

    def write(cpu, value):
        if cpu == 5 and value > 3_500_000:
            raise OSError("busy")
        real(cpu, value)

    with patch.object(capper, "_write", side_effect=write):
        rep = wl.apply(_bare(co_all=-10, core_max_mhz={1: 4500}), zen, igpu, STOCKS, capper=capper, **KW)
    calls = [c.args[0] for c in zen.run_write.call_args_list]
    assert not rep.ok and calls[-1] == list(ROLLBACK) and len(calls) == 2
    # the earlier, lower set stays in force on both threads
    assert khz(sysfs, 1) == 3_500_000 and khz(sysfs, 5) == 3_500_000 and capper.core_set() == {1: 3500}


def test_a_write_failure_part_way_keeps_the_previous_set(capper, sysfs):
    assert core_limits.apply({1: 4000}, capper)[0]
    real = capper._write

    def write(cpu, value):
        if cpu == 6:
            raise OSError("busy")
        real(cpu, value)

    with patch.object(capper, "_write", side_effect=write):
        ok, msg = core_limits.apply({1: 3500, 2: 3000}, capper)
    assert not ok and "earlier limits stay" in msg
    assert [khz(sysfs, c) for c in (1, 5, 2, 6)] == [4_000_000, 4_000_000, MAX, MAX]
    assert capper.core_set() == {1: 4000} and capper.core_limits() == {1: 4_000_000, 5: 4_000_000}


def test_a_refusal_and_an_unknown_core_keep_the_previous_set(capper, sysfs):
    assert core_limits.apply({1: 4000}, capper)[0]
    (sysfs / "cpu6" / "cpufreq" / "scaling_max_freq").chmod(0o444)
    try:
        ok, msg = core_limits.apply({2: 3000}, capper)
    finally:
        (sysfs / "cpu6" / "cpufreq" / "scaling_max_freq").chmod(0o644)
    assert not ok and "not writable" in msg and "earlier limits stay" in msg
    ok, msg = core_limits.apply({9: 3000}, capper)
    assert not ok and "core 9 does not exist" in msg and "earlier limits stay" in msg
    assert khz(sysfs, 1) == 4_000_000 and capper.core_set() == {1: 4000}


def test_a_key_for_a_core_the_cpu_lacks_is_refused_before_anything_is_written(capper, sysfs):
    zen, igpu = MagicMock(), MagicMock()
    rep = wl.apply(_bare(co_all=-10, core_max_mhz={1: 4000, 40: 4000}), zen, igpu, STOCKS, capper=capper, **KW)
    assert not rep.ok and "core 40 does not exist" in rep.message
    zen.run_write.assert_not_called()
    assert khz(sysfs, 1) == MAX


# --- offline CPUs and SMT off ----------------------------------------------------------


def test_cores_map_with_smt_off(tmp_path):
    base = make_sysfs(tmp_path, cores=16, offline=range(16, 32), smt_control="off")
    threads = core_limits.core_threads(base)
    assert len(threads) == 16 and threads[0] == (0,) and threads[15] == (15,)


def test_whole_cores_offline_keep_their_numbers(tmp_path):
    base = make_sysfs(tmp_path, cores=4, offline=(1, 5))
    assert core_limits.core_threads(base) == {0: (0, 4), 1: (), 2: (2, 6), 3: (3, 7)}


def test_first_ccd_with_smt_off_keeps_every_core(tmp_path):
    base = make_sysfs(tmp_path, cores=16, offline=[*range(8, 16), *range(16, 32)], smt_control="on")
    threads = core_limits.core_threads(base)
    assert len(threads) == 16 and threads[3] == (3,) and threads[12] == ()


def test_limits_reach_online_threads_and_offline_ones_once_back(tmp_path):
    base = make_sysfs(tmp_path, cores=4, offline=range(4, 8), smt_control="off")
    cap = FreqCapper(base, tmp_path / "state" / "caps.json")
    ok, msg = core_limits.apply({1: 4000}, cap)
    assert ok and khz(base, 1) == 4_000_000 and cap.core_set() == {1: 4000}
    (base / "smt" / "control").write_text("on\n")
    bring_online(base, 5, [1, 5])
    assert khz(base, 5) == MAX
    assert core_limits.reapply(cap)[0]
    assert khz(base, 5) == 4_000_000 and khz(base, 1) == 4_000_000


def test_lifting_skips_offline_cpus_and_puts_them_back_later(capper, sysfs):
    assert core_limits.apply({1: 4000}, capper)[0]
    take_offline(sysfs, 5, 1)
    ok, _ = core_limits.apply({}, capper)
    assert ok and khz(sysfs, 1) == MAX and capper.core_set() == {}
    bring_online(sysfs, 5, [1, 5], current=4_000_000)  # the policy kept the old limit
    assert core_limits.apply({2: 3900}, capper)[0]
    assert khz(sysfs, 5) == MAX  # put back to its recorded original


def test_the_cores_step_runs_first_and_a_limits_failure_does_not_block_it(tmp_path):
    base = make_sysfs(tmp_path, cores=4, offline=range(4, 8), smt_control="off")
    cap = FreqCapper(base, tmp_path / "state" / "caps.json")
    zen, igpu = MagicMock(), MagicMock()
    zen.run_write.return_value = (True, "ok")
    igpu.reset.return_value = (True, "ok")
    prof = _bare(cores="all", co_all=-10, core_max_mhz={1: 4000})
    plan = wl.plan_apply(prof, STOCKS, allow_unproven=True, cpu_base=base, capper=cap)
    assert plan.steps[0].cores == "all" and plan.steps[1].core_mhz == ((1, 4000),)
    # The onlined threads have no cpufreq in this fake tree: the limits step fails after the cores step.
    rep = wl.apply(prof, zen, igpu, STOCKS, cpu_base=base, capper=cap, **KW)
    assert not rep.ok and rep.done == [plan.steps[0].label] and "Nothing else was changed" in rep.message
    zen.run_write.assert_not_called()
    assert (base / "cpu5" / "online").read_text().strip() == "1"


def test_a_cores_step_without_co_puts_the_set_on_the_threads_it_brings_back(tmp_path):
    base = make_sysfs(tmp_path, cores=4, offline=range(4, 8), smt_control="off")
    cap = FreqCapper(base, tmp_path / "state" / "caps.json")
    assert core_limits.apply({1: 4000}, cap)[0]
    plan = wl.plan_apply(_bare(cores="all"), STOCKS, allow_unproven=True, cpu_base=base, capper=cap)
    assert [s.cores or s.core_mhz for s in plan.steps] == ["all", ((1, 4000),)]


def test_the_editor_works_with_smt_off(tmp_path):
    from PySide6.QtWidgets import QApplication

    from corecycler.gui.profiles_panel import ProfilesPanel

    QApplication.instance() or QApplication([])
    base = make_sysfs(tmp_path, cores=4, offline=range(4, 8), smt_control="off")
    sample_profiles.write(tmp_path / "profiles")
    p = ProfilesPanel(
        MagicMock(),
        MagicMock(),
        base=tmp_path,
        snapshot_rows=lambda: [],
        is_tuning=lambda: False,
        async_io=False,
        directory=tmp_path / "profiles",
        cpu_sysfs=base,
    )
    assert sorted(p._core_spins) == [0, 1, 2, 3] and all(sp.isEnabled() for sp in p._core_spins.values())
    assert p._now["core3"].text() == "now 5187 MHz"


# --- Fill weak, Clear, the floor, an unreadable profile ------------------------------------


def test_fill_weak_ignores_another_profiles_limit_in_force(panel, sysfs):
    (sysfs / "cpu1" / "cpufreq" / "scaling_max_freq").write_text("3000000\n")  # left by another profile
    panel._cpu.setCurrentIndex(max(panel._cpu.findData(next(r.id for r in panel._results if not r.stock)), 0))
    panel._fill_core_from_results()
    assert panel._core_edits == {1: 4000, 3: 4000}  # this profile gives core 1 its Fmax, 4800


def test_fill_weak_never_raises_a_stored_limit(panel, tmp_path):
    store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", core_max_mhz={1: 3500}))
    panel.reload("Mine")
    panel._cpu.setCurrentIndex(max(panel._cpu.findData(next(r.id for r in panel._results if not r.stock)), 0))
    panel._fill_core_from_results()
    assert panel._core_edits == {3: 4000} and _row(panel, 1).value() == 3500


def test_fill_after_clear_uses_the_profile_baseline(panel, tmp_path):
    store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", fmax_mhz=3900, core_max_mhz={1: 3500}))
    panel.reload("Mine")
    panel._clear_core_limits()
    assert _row(panel, 1).value() == 3900
    panel._cpu.setCurrentIndex(max(panel._cpu.findData(next(r.id for r in panel._results if not r.stock)), 0))
    panel._fill_core_from_results()
    assert "nothing filled" in panel._status.text()  # Fmax 3900 already below the proven 4000


def test_clear_also_drops_limits_of_cores_that_have_no_box(panel, tmp_path):
    store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", core_max_mhz={1: 3500, 99: 3600}))
    panel.reload("Mine")
    panel._clear_core_limits()
    assert panel._from_editor().core_max_mhz is None
    panel._core_edits[1] = 3900  # a limit set after Clear counts
    assert panel._from_editor().core_max_mhz == {1: 3900}


def test_the_boxes_start_at_the_real_floor(tmp_path):
    from PySide6.QtWidgets import QApplication

    from corecycler.gui.profiles_panel import ProfilesPanel

    QApplication.instance() or QApplication([])
    base = make_sysfs(tmp_path)
    (base / "cpu5" / "cpufreq" / "scaling_min_freq").write_text("1200000\n")
    assert core_limits.floor_mhz(base) == {0: 625, 1: 1200, 2: 625, 3: 625}
    sample_profiles.write(tmp_path / "profiles")
    p = ProfilesPanel(
        MagicMock(),
        MagicMock(),
        base=tmp_path,
        snapshot_rows=lambda: [],
        is_tuning=lambda: False,
        async_io=False,
        directory=tmp_path / "profiles",
        cpu_sysfs=base,
    )
    assert p._core_spins[1].minimum() == 1200 and p._core_spins[0].minimum() == 625


def test_an_unreadable_profile_resets_the_core_boxes(panel, tmp_path):
    store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", fmax_mhz=None, core_max_mhz={1: 4000}))
    (tmp_path / "profiles" / "Broken.toml").write_text("not = [valid")
    panel.reload("Mine")
    _row(panel, 2).setValue(3000)
    assert panel._core_edits == {2: 3000}
    with patch("corecycler.gui.profiles_panel._confirm_unsaved", return_value="discard"):  # leaving asks first
        _select(panel, "Broken")
    assert panel._core_edits == {} and _row(panel, 1).value() == 5187 and _row(panel, 2).value() == 5187


# --- fail closed on a bad core_max_mhz ---------------------------------------------------


def _bad_profile(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("p", fmax_mhz=4500))
    side = zenwatt_profile.sidecar_path(path)
    data = json.loads(side.read_text())
    data["core_max_mhz"] = {"1": "fast"}
    side.write_text(json.dumps(data, indent=2) + "\n")
    return path, side


def test_a_bad_entry_is_refused_the_same_way_everywhere(tmp_path):
    path, _side = _bad_profile(tmp_path)
    prof = store.load(path)
    assert prof.core_max_error == core_limits.INVALID
    assert wl.plan_apply(prof, STOCKS, allow_unproven=True).refused == core_limits.INVALID
    bp = MagicMock()
    res = zenwatt_profile.set_boot(path, lambda: (True, "ok"), MagicMock(), bp, MagicMock())
    assert res.failed == ("ZenWatt settings file", core_limits.INVALID)
    bp.enable.assert_not_called()


def test_an_unrelated_save_keeps_a_bad_entry_untouched(tmp_path):
    path, side = _bad_profile(tmp_path)
    prof = store.load(path)
    prof.stapm_w = 40
    store.save(path, prof)
    assert json.loads(side.read_text())["core_max_mhz"] == {"1": "fast"}
    assert store.load(path).stapm_w == 40
    prof = store.load(path)
    prof.core_max_mhz = {2: 4000}  # an edit of the limits replaces them
    prof.core_max_error = None
    store.save(path, prof)
    assert store.load(path).core_max_mhz == {2: 4000}


def test_the_gui_refuses_a_bad_entry(panel, tmp_path):
    _bad_profile(tmp_path / "profiles")
    panel.reload("p")
    assert core_limits.INVALID in panel._status.text()
    with patch(QUESTION, return_value=QMessageBox_YES()):
        panel._apply()
    assert core_limits.INVALID in panel._status.text()
    panel._zen.run_write.assert_not_called()


def test_boot_with_a_bad_or_missing_per_core_line_leaves_the_limits(capper, sysfs):
    core_limits.apply({1: 3800}, capper)
    bad = boot_profile.parse_conf("PROFILE=daily\nSOURCE=/x.toml\nCORE_MAX_MHZ=1:fast\n")
    assert bad.core_invalid and bad.core_mhz is None
    with patch.object(freq_cap, "recorded_earlier_boot", return_value=False):
        assert boot_profile.run(["apply"], capper, bad) == 1
        assert khz(sysfs, 1) == 3_800_000 and capper.core_set() == {1: 3800}
        old = boot_profile.parse_conf("PROFILE=daily\nSOURCE=/x.toml\nCPU_CLOCK_MAX_MHZ=4500\n")
        assert old.core_mhz is None and not old.core_invalid
        assert boot_profile.run(["apply"], capper, old) == 0
    assert khz(sysfs, 1) == 3_800_000 and capper.core_set() == {1: 3800}


def test_resume_reapplies_the_set_in_force_before_sleep(capper, sysfs):
    core_limits.apply({2: 3900}, capper)
    for cpu in range(8):  # sleep reset the limits
        (sysfs / f"cpu{cpu}" / "cpufreq" / "scaling_max_freq").write_text(f"{MAX}\n")
    boot = BootProfileStatus("daily", "/x.toml", None, None, {1: 3800})
    with patch.object(freq_cap, "recorded_earlier_boot", return_value=False):
        assert boot_profile.run(["resume"], capper, boot) == 0
    assert khz(sysfs, 2) == 3_900_000 and khz(sysfs, 6) == 3_900_000 and khz(sysfs, 1) == MAX
    assert capper.core_set() == {2: 3900}


def test_the_boot_conf_keeps_a_checked_snapshot():
    from corecycler.access import zenwatt_helper as helper

    files = helper.render("boot-conf", ["daily", "/p.toml", "4500", "", "1:3800,5:3600"])
    text = files[0][1]
    assert "CORE_MAX_MHZ=1:3800,5:3600" in text
    assert boot_profile.parse_conf(text).core_mhz == {1: 3800, 5: 3600}
    assert "CORE_MAX_MHZ" not in helper.render("boot-conf", ["daily", "/p.toml", "", ""])[0][1]
    for bad in ("1:3800,1:3600", "1:30", "x:3800", "1:3800\nPROFILE=evil", "1:3800,", "999:3800"):
        with pytest.raises(helper.HelperError):
            helper.render("boot-conf", ["daily", "/p.toml", "", "", bad])


# --- restore_stale -------------------------------------------------------------------------


def test_a_stale_ceiling_does_not_lift_this_boots_per_core_limits(capper, sysfs):
    assert capper.set_ceiling(4_500_000) is None
    core_limits.apply({1: 3800}, capper)
    note = freq_cap.restore_stale(capper, keep_ceiling=lambda _k: False)
    assert "4500 MHz" in note
    assert khz(sysfs, 0) == MAX and khz(sysfs, 1) == 3_800_000 and capper.core_set() == {1: 3800}


def test_only_kept_per_core_limits_log_nothing(capper, sysfs):
    core_limits.apply({1: 3800}, capper)
    assert freq_cap.restore_stale(capper) is None
    assert khz(sysfs, 1) == 3_800_000


# --- a tuning run with limits in force ----------------------------------------------------


PROMPT = "corecycler.gui.core_limits_prompt"


def test_a_run_asks_to_lift_the_limits_and_yes_lifts_them(capper, sysfs):
    from corecycler.gui import core_limits_prompt

    core_limits.apply({1: 3800, 3: 3600}, capper)
    with patch(f"{PROMPT}.ask", return_value=True) as ask:
        assert core_limits_prompt.clear_for_run(None, capper)
    assert "active on C1, C3." in ask.call_args.args[2] and "full clock" in ask.call_args.args[2]
    assert khz(sysfs, 1) == MAX and capper.core_set() == {}


def test_a_run_with_no_answer_does_not_start_and_keeps_the_limits(capper, sysfs):
    from corecycler.gui import core_limits_prompt

    core_limits.apply({1: 3800}, capper)
    with patch(f"{PROMPT}.ask", return_value=False):
        assert not core_limits_prompt.clear_for_run(None, capper)
    assert khz(sysfs, 1) == 3_800_000
    with patch(f"{PROMPT}.ask") as ask:  # nothing in force: no question
        core_limits.apply({}, capper)
        assert core_limits_prompt.clear_for_run(None, capper)
    ask.assert_not_called()


def test_every_tuning_start_asks_first():
    from corecycler.gui import main_window, tuner_tab

    with patch(f"{PROMPT}.clear_for_run", return_value=False) as gate:
        tab = MagicMock()
        assert tuner_tab.TunerTab._run_engine(tab, MagicMock(), MagicMock()) is False
        tab._start_via_service.assert_not_called()
        tab._take_tuner_lock.assert_not_called()
        tab = MagicMock(_service_view=False)
        with (
            patch.object(tuner_tab.cpu_online, "cores_blocked", return_value=None),
            patch.object(tuner_tab.svc, "service_running", return_value=False),
        ):
            tuner_tab.TunerTab._resume_session(tab, 3)
        tab._auto_resume_check.isChecked.assert_not_called()
        win = MagicMock(_history_db=None)
        win._memory_tab._stress_worker = None
        main_window.MainWindow._start_test(win)
        win._config_tab.get_profile.assert_not_called()
    assert gate.call_count == 3


# --- lifted for a run, back when it ends ---------------------------------------------------


class _Engine:
    """A stand-in tuner engine: records the clock of cpu1 when it starts, then completes."""

    def __init__(self, sysfs, seen):
        from PySide6.QtCore import QObject, QTimer, Signal

        class E(QObject):
            log_message = Signal(str)
            session_completed = Signal(str)
            status_changed = Signal(str)

            def start(self_inner):
                seen.append(khz(sysfs, 1))
                self_inner.status = "running"
                QTimer.singleShot(0, lambda: self_inner.session_completed.emit("{}"))

            def abort(self_inner):
                self_inner.status = "idle"

        self.engine = E()
        self.engine.status = "idle"


@pytest.fixture
def cli_env(tmp_path, capper, monkeypatch):
    from PySide6.QtWidgets import QApplication

    import corecycler.config.paths as paths
    from corecycler.history.db import HistoryDB
    from corecycler.power import fmax_floor

    QApplication.instance() or QApplication([])
    monkeypatch.setattr(paths, "user_home", lambda: tmp_path)
    monkeypatch.setattr(fmax_floor, "_capper", lambda: capper)
    db = HistoryDB(":memory:")
    yield db
    db.close()


def test_a_cli_or_service_run_lifts_the_limits_and_puts_them_back(cli_env, capper, sysfs):
    from corecycler import cli

    core_limits.apply({1: 3800}, capper)
    seen: list[int] = []
    code = cli.cmd_run(None, None, False, engine_factory=lambda *_: _Engine(sysfs, seen).engine, db=cli_env)
    assert code == cli.EXIT_COMPLETED
    assert seen == [MAX]  # the run itself never ran under the limit
    assert khz(sysfs, 1) == 3_800_000 and capper.core_set() == {1: 3800} and capper.held_set() == {}


def test_a_cli_run_refuses_when_the_limits_cannot_be_lifted(cli_env, capper, sysfs):
    from corecycler import cli

    core_limits.apply({1: 3800}, capper)
    seen: list[int] = []
    (sysfs / "cpu5" / "cpufreq" / "scaling_max_freq").chmod(0o444)
    try:
        code = cli.cmd_run(None, None, False, engine_factory=lambda *_: _Engine(sysfs, seen).engine, db=cli_env)
    finally:
        (sysfs / "cpu5" / "cpufreq" / "scaling_max_freq").chmod(0o644)
    assert code == cli.EXIT_REFUSED and seen == []
    assert khz(sysfs, 1) == 3_800_000 and capper.held_set() == {}


def test_a_gui_run_gets_its_limits_back_when_it_ends(capper, sysfs):
    from corecycler.gui import core_limits_prompt

    core_limits.apply({1: 3800}, capper)
    with patch(f"{PROMPT}.ask", return_value=True) as ask:
        assert core_limits_prompt.clear_for_run(None, capper)
    assert "come back when the run ends" in ask.call_args.args[2]
    assert khz(sysfs, 1) == MAX and capper.held_set() == {1: 3800}
    assert core_limits_prompt.put_back(None, capper)
    assert khz(sysfs, 1) == 3_800_000 and capper.core_set() == {1: 3800} and capper.held_set() == {}


def test_a_failed_put_back_says_so_and_keeps_the_set_recorded(capper, sysfs):
    from corecycler.gui import core_limits_prompt

    core_limits.apply({1: 3800}, capper)
    assert core_limits.suspend_for_run(capper)[0]
    (sysfs / "cpu5" / "cpufreq" / "scaling_max_freq").chmod(0o444)
    try:
        with patch(f"{PROMPT}.warn") as warn:
            assert not core_limits_prompt.put_back(None, capper)
    finally:
        (sysfs / "cpu5" / "cpufreq" / "scaling_max_freq").chmod(0o644)
    assert "could not be put back" in warn.call_args.args[2]
    assert capper.held_set() == {1: 3800}
    assert core_limits.put_back(capper)[0] and khz(sysfs, 1) == 3_800_000  # tried again later


def test_put_back_waits_for_a_run_in_another_process(capper, sysfs):
    core_limits.apply({1: 3800}, capper)
    assert core_limits.suspend_for_run(capper)[0]
    with patch.object(core_limits, "tuner_elsewhere", return_value=True):
        assert core_limits.put_back(capper) == (True, "")
        assert freq_cap.restore_stale(capper) is None
    assert khz(sysfs, 1) == MAX and capper.held_set() == {1: 3800}


def test_a_run_that_died_gets_its_limits_back_at_the_next_start(capper, sysfs):
    core_limits.apply({1: 3800}, capper)
    assert core_limits.suspend_for_run(capper)[0]
    assert capper.apply((2, 6), 50) is None  # a test cap the dead run left
    note = freq_cap.restore_stale(capper, tuning_elsewhere=lambda: False)
    assert "back after the run" in note
    assert khz(sysfs, 2) == MAX and khz(sysfs, 1) == 3_800_000 and capper.held_set() == {}


def test_every_run_end_puts_the_limits_back():
    from corecycler.gui import main_window, tuner_tab

    with patch(f"{PROMPT}.put_back") as back:
        tuner_tab.TunerTab._set_running_state(MagicMock(), False)
        main_window.MainWindow._cleanup_worker(MagicMock())
        with patch(f"{PROMPT}.clear_for_run", return_value=True):
            tab = MagicMock()
            tab._start_engine.return_value = False  # the run did not start
            assert tuner_tab.TunerTab._run_engine(tab, MagicMock(), MagicMock()) is False
    assert back.call_count == 3


# --- rollback only what this apply wrote ---------------------------------------------------


def test_a_failed_co_after_lowering_puts_the_earlier_set_back_after_the_rollback(capper, sysfs):
    from corecycler.power.zensmu import ROLLBACK

    core_limits.apply({1: 4000}, capper)
    order = []
    zen, igpu = MagicMock(), MagicMock()

    def run_write(argv, **_kw):
        order.append(tuple(argv[:2]))
        return (False, "boom") if argv[:2] == ["co", "set"] else (True, "ok")

    zen.run_write.side_effect = run_write
    real = capper._write
    with patch.object(capper, "_write", side_effect=lambda c, v: (order.append(("write", c, v)), real(c, v))):
        rep = wl.apply(_bare(co_all=-10, core_max_mhz={1: 3500}), zen, igpu, STOCKS, capper=capper, **KW)
    assert not rep.ok and rep.rolled_back and "Rolled back" in rep.message
    rb = order.index(tuple(ROLLBACK[:2]))
    assert ("write", 1, 3_500_000) in order[:rb] and ("write", 1, 4_000_000) in order[rb:]
    assert khz(sysfs, 1) == 4_000_000 and capper.core_set() == {1: 4000}
    igpu.reset.assert_not_called()


def test_an_incomplete_firmware_rollback_keeps_the_lower_limits(capper, sysfs):
    core_limits.apply({1: 4000}, capper)
    zen, igpu = MagicMock(), MagicMock()
    zen.run_write.return_value = (False, "boom")
    rep = wl.apply(_bare(co_all=-10, core_max_mhz={1: 3500}), zen, igpu, STOCKS, capper=capper, **KW)
    assert not rep.ok and not rep.rolled_back and "incomplete" in rep.message
    assert khz(sysfs, 1) == 3_500_000


# --- offline CPUs in restore and after a cores step -------------------------------------------


def test_restore_skips_offline_cpus_and_keeps_them_recorded(capper, sysfs):
    assert capper.apply((1, 5), 50) is None
    take_offline(sysfs, 5, 1)
    assert capper.restore()
    assert khz(sysfs, 1) == MAX and capper.has_recorded()
    assert "could not" not in (freq_cap.restore_stale(capper) or "")


def _cores_step_brings_back(base, cpu, siblings, current):
    from corecycler.power.cpu_online import CoresReport

    def apply_mode(_mode, _base):
        bring_online(base, cpu, siblings, current=current)
        return CoresReport(True, "All cores online")

    return patch.object(wl.cpu_online, "apply_mode", side_effect=apply_mode)


def test_a_cpu_back_online_gets_its_original_or_the_set(capper, sysfs):
    zen, igpu = MagicMock(), MagicMock()
    assert core_limits.apply({1: 4000, 2: 3900}, capper)[0]
    take_offline(sysfs, 5, 1)
    take_offline(sysfs, 6, 2)
    assert core_limits.apply({2: 3900}, capper)[0]  # C1 lifted while cpu5 was offline
    (sysfs / "cpu5" / "online").write_text("0\n")
    with _cores_step_brings_back(sysfs, 5, [1, 5], current=4_000_000):
        rep = wl.apply(_bare(cores="all"), zen, igpu, STOCKS, cpu_base=sysfs, capper=capper, **KW)
    assert rep.ok and khz(sysfs, 5) == MAX  # no limit any more: its original
    with _cores_step_brings_back(sysfs, 6, [2, 6], current=MAX):
        rep = wl.apply(_bare(cores="all"), zen, igpu, STOCKS, cpu_base=sysfs, capper=capper, **KW)
    assert rep.ok and khz(sysfs, 6) == 3_900_000  # its core's limit


# --- editing a bad stored map, the helper ------------------------------------------------------


def test_editing_one_core_of_a_bad_map_is_refused_until_cleared(tmp_path):
    path, side = _bad_profile(tmp_path)
    before = side.read_bytes()
    prof = store.load(path)
    prof.core_max_mhz = {2: 4000}
    with pytest.raises(ValueError, match="Clear limits"):
        store.save(path, prof)
    assert side.read_bytes() == before


def test_the_editor_refuses_one_core_over_a_bad_map_and_clear_lets_it(panel, tmp_path):
    _bad_profile(tmp_path / "profiles")
    panel.reload("p")
    _row(panel, 2).setValue(4000)
    panel._save()
    assert core_limits.EDIT_INVALID in panel._status.text()
    panel._clear_core_limits()
    _row(panel, 2).setValue(4000)
    panel._save()
    assert store.find("p", tmp_path / "profiles").profile.core_max_mhz == {2: 4000}


def test_the_helper_takes_the_same_per_core_bounds_and_a_new_version():
    from corecycler.access import zenwatt_helper as helper

    assert helper.HELPER_VERSION >= 3
    helper.render("boot-conf", ["daily", "/p.toml", "", "", "1:7000"])
    with pytest.raises(helper.HelperError):
        helper.render("boot-conf", ["daily", "/p.toml", "", "", "1:7001"])


def test_an_old_helper_is_named_before_anything_is_written(tmp_path):
    bp = boot_profile.BootProfile(tmp_path / "root", MagicMock())
    bp.helper_too_old = lambda: True  # type: ignore[method-assign]
    bp._install = MagicMock()  # type: ignore[method-assign]
    kw = {"python": "/py", "pythonpath": "/src", "owner": "alice"}
    assert bp.enable("daily", "/p.toml", None, None, core_mhz={1: 3800}, **kw) == (False, boot_profile.HELPER_TOO_OLD)
    bp._install.assert_not_called()
    toml = tmp_path / "p.toml"
    toml.write_text("")
    zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(Extras(core_max_mhz={1: 3800})))
    persist = MagicMock(return_value=(True, "ok"))
    fake = MagicMock()
    fake.helper_too_old.return_value = True
    res = zenwatt_profile.set_boot(toml, persist, MagicMock(), fake, MagicMock())
    assert res.failed == ("Hardware access", boot_profile.HELPER_TOO_OLD)
    persist.assert_not_called()
    fake.enable.assert_not_called()


# --- last round: validation, runs block profiles, a stale lock, restore_stale -------------


def test_validation_asks_first_and_puts_back_when_it_does_not_start():
    from corecycler.gui import tuner_tab

    tab = MagicMock()
    tab._engine.session_id = 7
    with patch(f"{PROMPT}.clear_for_run", return_value=False):
        tuner_tab.TunerTab._on_validate(tab)
    tab._engine.validate_profile.assert_not_called()
    tab._engine.status = "idle"
    with (
        patch(f"{PROMPT}.clear_for_run", return_value=True),
        patch(f"{PROMPT}.put_back") as back,
        patch.object(tuner_tab.QMessageBox, "warning"),
    ):
        tuner_tab.TunerTab._on_validate(tab)
    tab._engine.validate_profile.assert_called_once_with(7)
    back.assert_called_once()


def test_an_open_run_blocks_apply_and_try_now(panel, tmp_path, sysfs):
    from corecycler.gui.profiles_panel import RUN_ACTIVE

    panel._is_tuning = lambda: True
    store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", core_max_mhz={2: 4100}))
    panel.reload("Mine")
    with patch(QUESTION, return_value=QMessageBox_YES()):
        panel._apply()
    assert panel._status.text() == RUN_ACTIVE and khz(sysfs, 2) == MAX
    _row(panel, 1).setValue(3500)
    with patch(QUESTION, return_value=QMessageBox_YES()):
        panel._try_now()
    assert panel._status.text() == RUN_ACTIVE and khz(sysfs, 1) == MAX


def test_a_paused_session_counts_as_an_open_run():
    from corecycler.gui import tuner_tab

    tab = MagicMock()
    tab._engine.status = "paused"
    assert tuner_tab.TunerTab.has_open_run.fget(tab)
    assert not tuner_tab.TunerTab.is_running.fget(tab)
    tab._engine = None
    assert not tuner_tab.TunerTab.has_open_run.fget(tab)


def test_a_stale_lock_with_a_reused_pid_does_not_count(tmp_path, monkeypatch):
    import os

    from corecycler import service

    monkeypatch.setattr(service, "state_dir", lambda: tmp_path)
    proc = tmp_path / "proc"
    (proc / "4242").mkdir(parents=True)
    (tmp_path / service.LOCK_NAME).write_text("4242\nhost\n")
    (proc / "4242" / "cmdline").write_bytes(b"/usr/bin/firefox\0--new-tab\0")
    assert not core_limits.tuner_elsewhere(proc)
    (proc / "4242" / "cmdline").write_bytes(b"/usr/bin/python3\0-m\0corecycler\0service\0")
    assert core_limits.tuner_elsewhere(proc)
    (tmp_path / service.LOCK_NAME).write_text(f"{os.getpid()}\nhost\n")
    (proc / str(os.getpid())).mkdir()
    (proc / str(os.getpid()) / "cmdline").write_bytes(b"python3\0-m\0corecycler\0")
    assert not core_limits.tuner_elsewhere(proc)  # this process itself


def test_only_offline_cpus_left_recorded_log_nothing(capper, sysfs):
    assert capper.apply((1, 5), 50) is None
    take_offline(sysfs, 5, 1)
    assert capper.restore() and capper.has_recorded()  # cpu5 kept for when it is back
    assert freq_cap.restore_stale(capper, tuning_elsewhere=lambda: False) is None


def test_a_live_run_elsewhere_keeps_its_test_caps(capper, sysfs):
    assert capper.apply((2, 6), 50) is None
    assert freq_cap.restore_stale(capper, tuning_elsewhere=lambda: True) is None
    assert khz(sysfs, 2) < MAX and capper.has_recorded()
    assert "Restored" in freq_cap.restore_stale(capper, tuning_elsewhere=lambda: False)
    assert khz(sysfs, 2) == MAX
