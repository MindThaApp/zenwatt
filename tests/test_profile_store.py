"""Profiles on disk (ZenSMU TOML + sidecar) and the one-time copy of workloads.json."""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

import pytest

from corecycler.power import zenwatt_profile
from corecycler.profiles import store
from corecycler.profiles import workload as wl
from corecycler.profiles.results import STOCK_CPU, STOCK_GPU, TuningResult, stock_result

CPU = TuningResult("cpu-snap-1", "cpu", "Tuned", {"0": -20, "1": -15}, proven_fmax_mhz=4500)
GPU = TuningResult("gpu-1", "gpu", "iGPU tune", {"igpu": -10}, proven_igpu_mhz=2400)
RESULTS = [stock_result("cpu"), CPU, stock_result("gpu"), GPU]
TARGET = {"codename": "strix-halo", "physical_cores": 16}

# What an owner's workloads.json looks like: older entries lack cores/os_power_mode.
WORKLOADS = {
    "seeded": True,
    "autoswitch": {
        "enabled": True,
        "rules": [
            {"pattern": "Cities2.exe", "profile": "Game CPU-heavy"},
            {"pattern": "lm-studio|llama-server", "profile": "corecycler"},
        ],
        "default": "Quiet",
    },
    "profiles": [
        {
            "name": "Game CPU-heavy",
            "cpu_result": "cpu-snap-1",
            "gpu_result": "gpu-1",
            "fmax_mhz": 4400,
            "igpu_max_mhz": 2400,
            "stapm_w": 120,
            "slow_w": 120,
            "fast_w": 120,
            "mode": None,
            "flat_power": True,
        },
        {
            "name": "Quiet",
            "cpu_result": STOCK_CPU,
            "gpu_result": STOCK_GPU,
            "fmax_mhz": 3800,
            "igpu_max_mhz": 1800,
            "stapm_w": 45,
            "slow_w": 45,
            "fast_w": 55,
            "mode": "power-saving",
            "flat_power": False,
            "cores": "one_ccd",
            "os_power_mode": "power-saver",
        },
        {
            "name": "AI GPU",
            "cpu_result": STOCK_CPU,
            "gpu_result": STOCK_GPU,
            "fmax_mhz": 3500,
            "igpu_max_mhz": None,
            "stapm_w": 120,
            "slow_w": 120,
            "fast_w": 120,
            "mode": None,
            "flat_power": True,
        },
        # Same name as the boot profile below: must not overwrite it.
        {
            "name": "corecycler",
            "cpu_result": STOCK_CPU,
            "gpu_result": STOCK_GPU,
            "fmax_mhz": 4800,
            "igpu_max_mhz": None,
            "stapm_w": 140,
            "slow_w": 140,
            "fast_w": 160,
            "mode": "max-performance",
            "flat_power": False,
        },
    ],
}

BOOT_TOML = """schema = 1

[target]
codename = "strix-halo"
physical_cores = 16

[curve_optimizer]
igpu = -20

[curve_optimizer.per_core]
0 = -17
1 = -17

[pbo]
ppt_w = 154
tdc_a = 160
tctl_c = 95
scalar = 1
fmax_mhz = 5150

[apu]
stapm_w = 132
slow_w = 146
fast_w = 154
apu_slow_w = 120
"""
BOOT_SIDECAR = json.dumps({"schema": 1, "cpu_clock_limit_mhz": None, "igpu_max_mhz": 2600, "os_power_mode": None})


@pytest.fixture
def home(tmp_path):
    """A fake home: the old workloads.json plus one boot profile (TOML + sidecar)."""
    legacy = tmp_path / "share" / "profiles"
    legacy.mkdir(parents=True)
    (legacy / wl.WORKLOADS_NAME).write_text(json.dumps(WORKLOADS, indent=2))
    pdir = tmp_path / "config" / "zensmu-profiles"
    pdir.mkdir(parents=True)
    (pdir / "corecycler.toml").write_text(BOOT_TOML)
    (pdir / "corecycler.zenwatt.json").write_text(BOOT_SIDECAR)
    (pdir / "plain.toml").write_text(BOOT_TOML.replace("fmax_mhz = 5150", "fmax_mhz = 4000"))
    return legacy, pdir


def _snapshot(*dirs: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for d in dirs for p in sorted(d.rglob("*")) if p.is_file()}


def test_migration_copies_every_profile_once_and_leaves_originals(home):
    legacy, pdir = home
    before = _snapshot(legacy, pdir)

    msg = store.migrate(pdir, legacy, RESULTS)
    assert msg and "Copied 4" in msg

    # Originals byte-identical (workloads.json, the boot TOML and its sidecar).
    after = _snapshot(legacy, pdir)
    for path, data in before.items():
        assert after[path] == data, path
    names = {e.name for e in store.list_entries(pdir)}
    assert names == {"Game CPU-heavy", "Quiet", "AI GPU", "corecycler", "corecycler (2)", "plain"}

    game = store.find("Game CPU-heavy", pdir).profile
    assert (game.cpu_result, game.gpu_result, game.fmax_mhz, game.igpu_max_mhz) == ("cpu-snap-1", "gpu-1", 4400, 2400)
    assert game.flat_power and game.limits() == (120, 120, 120)
    quiet = store.find("Quiet", pdir).profile
    assert (quiet.stapm_w, quiet.slow_w, quiet.fast_w, quiet.mode) == (45, 45, 55, "power-saving")
    assert (quiet.cores, quiet.os_power_mode, quiet.igpu_max_mhz) == ("one_ccd", "power-saver", 1800)
    ai = store.find("AI GPU", pdir).profile
    assert ai.igpu_set and ai.igpu_max_mhz is None  # automatic, not "not set"
    copied = store.find("corecycler (2)", pdir).profile
    assert (copied.stapm_w, copied.slow_w, copied.fast_w, copied.mode) == (140, 140, 160, "max-performance")

    # The tuned results' CO values are in the TOML, so the boot profile has them too.
    data = tomllib.loads((pdir / "Game CPU-heavy.toml").read_text())
    assert data["curve_optimizer"] == {"per_core": {"0": -20, "1": -15}, "igpu": -10}
    assert data["target"] == TARGET  # taken from the existing profile

    # The boot profile reads as a profile too, with its own values.
    boot = store.find("corecycler", pdir).profile
    assert (boot.fmax_mhz, boot.ppt_w, boot.tdc_a, boot.tctl_c, boot.apu_slow_w) == (5150, 154, 160, 95, 120)
    assert (boot.igpu_set, boot.igpu_max_mhz, boot.cpu_result, boot.co_per_core, boot.co_igpu) == (
        True,
        2600,
        None,
        {0: -17, 1: -17},
        -20,
    )
    plain = store.find("plain", pdir).profile
    assert not plain.igpu_set and plain.cores is None  # no sidecar: leaves those alone

    # Auto-switch rules point at the same profiles (the clashing one under its new name).
    auto = store.load_autoswitch(pdir)
    assert auto["enabled"] is True and auto["default"] == "Quiet"
    assert [r["profile"] for r in auto["rules"]] == ["Game CPU-heavy", "corecycler (2)"]

    # Second start: nothing happens.
    second = _snapshot(legacy, pdir)
    assert store.migrate(pdir, legacy, RESULTS) is None
    assert _snapshot(legacy, pdir) == second


def test_migration_resumes_after_an_interrupted_run(home):
    legacy, pdir = home
    store.migrate(pdir, legacy, RESULTS)
    (legacy / store.MARKER_NAME).unlink()  # as if it stopped before the marker
    (pdir / "Quiet.toml").unlink()  # ... and between Quiet's sidecar and its TOML
    (pdir / store.AUTOSWITCH_NAME).unlink()
    assert store.migrate(pdir, legacy, RESULTS) is not None
    names = [e.name for e in store.list_entries(pdir)]
    assert sorted(names) == sorted(["Game CPU-heavy", "Quiet", "AI GPU", "corecycler", "corecycler (2)", "plain"])
    assert store.find("Quiet", pdir).profile.mode == "power-saving"


def test_unreadable_workloads_file_is_left_alone_and_retried(tmp_path):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / wl.WORKLOADS_NAME).write_text("{ not json")
    pdir = tmp_path / "p"
    assert "not copied" in store.migrate(pdir, legacy, RESULTS)
    assert (legacy / wl.WORKLOADS_NAME).read_text() == "{ not json"
    assert not (legacy / store.MARKER_NAME).exists()


def test_fresh_install_ships_no_profiles_or_rules(tmp_path):
    """Limits that suit one processor are wrong for another: only the built-in Stock is offered."""
    pdir = tmp_path / "p"
    assert store.migrate(pdir, tmp_path / "legacy", RESULTS, TARGET) is None
    assert store.list_profiles(pdir) == []
    assert store.load_autoswitch(pdir) == {"enabled": False, "rules": [], "default": None}
    assert not (tmp_path / "legacy" / wl.WORKLOADS_NAME).exists()


def test_round_trip_keeps_every_field_and_unedited_parts(tmp_path):
    pdir = tmp_path
    (pdir / "x.toml").write_text(BOOT_TOML + "\n[curve_shaper]\nall = -3\n")
    prof = wl.WorkloadProfile(
        "x",
        cpu_result=None,
        gpu_result=None,
        fmax_mhz=4600,
        igpu_max_mhz=None,
        igpu_set=False,
        stapm_w=90,
        slow_w=95,
        fast_w=100,
        mode="max-performance",
        cores=None,
        os_power_mode="balanced",
        stapm_time_s=300,
        slow_time_s=30,
        apu_slow_w=80,
        tdc_soc_a=60,
        edc_soc_a=80,
        apu_skin_c=50,
        dgpu_skin_c=55,
        ppt_w=100,
        tdc_a=150,
        edc_a=200,
        tctl_c=90,
        scalar=2,
        co_per_core={0: -17, 1: -17},
        co_igpu=-20,
        clock_limit_mhz=4600,  # floor unknown: the limit holds the Fmax too
    )
    path = store.save(pdir / "x.toml", prof, RESULTS, TARGET)
    back = store.load(path)
    assert back == prof
    data = tomllib.loads(path.read_text())
    assert data["curve_shaper"] == {"all": -3} and data["target"] == TARGET
    assert data["apu"]["power_mode"] == "max-performance"
    side = json.loads(zenwatt_profile.sidecar_path(path).read_text())
    assert "igpu_max_mhz" not in side  # not set: the boot path treats it as automatic


def test_unset_fields_leave_the_file_without_them(tmp_path):
    prof = wl.WorkloadProfile(
        "bare",
        cpu_result=None,
        gpu_result=None,
        fmax_mhz=None,
        stapm_w=None,
        slow_w=None,
        fast_w=None,
        cores=None,
        igpu_set=False,
    )
    path = store.create(tmp_path, prof, RESULTS, TARGET)
    data = tomllib.loads(path.read_text())
    assert set(data) == {"schema", "target"}
    assert store.load(path) == prof
    plan = wl.plan_apply(prof, RESULTS)
    assert plan.steps == ()  # nothing set: nothing touched


def test_ppt_and_fast_must_agree(tmp_path):
    with pytest.raises(ValueError, match="same limit"):
        store.create(tmp_path, wl.WorkloadProfile("p", ppt_w=100, fast_w=90), RESULTS, TARGET)
    path = store.create(tmp_path, wl.WorkloadProfile("q", ppt_w=100, fast_w=None), RESULTS, TARGET)
    assert tomllib.loads(path.read_text())["apu"]["fast_w"] == 100


def test_fmax_below_floor_goes_to_the_sidecar(tmp_path, monkeypatch):
    from corecycler.power import fmax_floor

    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: 3000)
    path = store.create(tmp_path, wl.WorkloadProfile("low", fmax_mhz=2500), RESULTS, TARGET)
    assert tomllib.loads(path.read_text())["pbo"]["fmax_mhz"] == 3000
    assert zenwatt_profile.load_sidecar(path)[0].cpu_clock_limit_mhz == 2500
    assert store.load(path).fmax_mhz == 2500


def test_create_never_overwrites_and_rename_follows_rules(tmp_path):
    first = store.create(tmp_path, wl.WorkloadProfile("a"), RESULTS, TARGET)
    second = store.create(tmp_path, wl.WorkloadProfile("a", fmax_mhz=4000), RESULTS, TARGET)
    assert second.name == "a (2).toml" and store.load(first).fmax_mhz == 4800
    store.save_autoswitch({"enabled": False, "rules": [{"pattern": "x", "profile": "a"}], "default": "a"}, tmp_path)
    moved = store.save(first, wl.WorkloadProfile("b", fmax_mhz=4100), RESULTS, TARGET)
    assert moved.name == "b.toml" and not first.exists() and store.load(moved).fmax_mhz == 4100
    auto = store.load_autoswitch(tmp_path)
    assert auto["default"] == "b" and auto["rules"][0]["profile"] == "b"
    with pytest.raises(ValueError, match="already exists"):
        store.save(moved, wl.WorkloadProfile("a (2)"), RESULTS, TARGET)


def test_profile_with_file_co_applies_it_and_extra_settings():
    prof = wl.WorkloadProfile(
        "f", cpu_result=None, gpu_result=None, co_all=-10, co_igpu=-5, tdc_soc_a=60, tdc_a=150, igpu_set=False
    )
    assert wl.plan_apply(prof, RESULTS, wl.CurrentState(4800, 2900, (45, 45, 55))).refused  # unproven
    plan = wl.plan_apply(prof, RESULTS, wl.CurrentState(4800, 2900, (45, 45, 55)), allow_unproven=True)
    argvs = [s.argv for s in plan.steps if s.argv]
    assert ("co", "set", "--all", "-10") in argvs
    assert ("co", "set", "--igpu", "-5") in argvs
    assert ("apu", "set", "--tdc-soc", "60") in argvs
    assert ("pbo", "set", "--tdc", "150") in argvs
    assert not [s for s in plan.steps if s.igpu]


def test_extra_apu_settings_keep_zensmu_soft_limits():
    assert wl._extreme(("apu", "set", "--stapm", "140"), False)
    assert not wl._extreme(("apu", "set", "--tdc-soc", "300"), False)
    assert wl._extreme(("apu", "set", "--tdc-soc", "300"), True)


def test_two_copies_at_once_make_one_set_of_profiles(home):
    import threading

    legacy, prof_dir = home
    out = []
    threads = [threading.Thread(target=lambda: out.append(store.migrate(prof_dir, legacy, RESULTS))) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for m in out if m and m.startswith("Copied")) == 1
    assert not [m for m in out if m and "not" in m]
    names = [e.name for e in store.list_entries(prof_dir)]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("bad", [b"{not json", b"[1, 2]", b"\xff\xfe", None])
def test_an_unreadable_autoswitch_file_is_never_written(tmp_path, bad):
    path = tmp_path / store.AUTOSWITCH_NAME
    if bad is None:  # too big to read
        bad = b'{"enabled": true, "rules": [], "default": "a"' + b" " * store.MAX_FILE_BYTES + b"}"
    path.write_bytes(bad)
    before = path.read_bytes()
    auto = store.load_autoswitch(tmp_path)
    assert auto["broken"] and auto["enabled"] is False
    with pytest.raises(ValueError, match="could not be read"):
        store.save_autoswitch({"enabled": True, "rules": [], "default": None}, tmp_path)
    first = store.create(tmp_path, wl.WorkloadProfile("a"), RESULTS, TARGET)
    moved = store.save(first, wl.WorkloadProfile("b"), RESULTS, TARGET)  # the rename itself still works
    assert moved.name == "b.toml"
    assert store.rename_references(tmp_path, "b", "c") is not None  # a warning, not a write
    assert path.read_bytes() == before


# --- saving keeps what the user did not change ------------------------------------

ODD_TOML = """schema = 1

[target]
codename = "strix-halo"

[apu]
stapm_w = 132.5
slow_w = 146
fast_w = 154
stapm_time_s = 9999
power_mode = "turbo"

[pbo]
ppt_w = 154
tdc_a = 999
scalar = 2.5
fmax_mhz = 4150
"""
ODD_SIDE = {"schema": 1, "cpu_clock_limit_mhz": 3550, "os_power_mode": "performance", "cores": "weird", "mine": [1, 2]}


@pytest.fixture
def odd(tmp_path):
    path = tmp_path / "odd.toml"
    path.write_text(ODD_TOML)
    zenwatt_profile.sidecar_path(path).write_text(json.dumps(ODD_SIDE))
    return path


def _files(path):
    return tomllib.loads(path.read_text()), json.loads(zenwatt_profile.sidecar_path(path).read_text())


@pytest.mark.parametrize("floor", [None, 4150])
def test_an_untouched_field_is_saved_exactly_as_it_was(odd, monkeypatch, floor):
    from corecycler.power import fmax_floor

    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: floor)
    toml_before, side_before = _files(odd)
    prof = store.load(odd)
    assert prof.fmax_mhz == 3550 and prof.stapm_w == 132.5 and prof.scalar == 2.5
    prof.slow_w = 140
    store.save(odd, prof)
    toml_after, side_after = _files(odd)
    toml_before["apu"]["slow_w"] = 140
    assert toml_after == toml_before
    assert side_after == side_before  # the clock limit, unknown modes and foreign keys stay


def test_a_cleared_fmax_clears_the_clock_limit(odd):
    prof = store.load(odd)
    prof.fmax_mhz = None
    store.save(odd, prof)
    toml, side = _files(odd)
    assert "fmax_mhz" not in toml["pbo"] and side["cpu_clock_limit_mhz"] is None


def test_a_changed_fmax_with_an_unknown_floor_also_sets_the_clock_limit(odd, monkeypatch):
    from corecycler.power import fmax_floor

    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: None)
    prof = store.load(odd)
    prof.fmax_mhz = 3400
    store.save(odd, prof)
    toml, side = _files(odd)
    assert toml["pbo"]["fmax_mhz"] == 3400 and side["cpu_clock_limit_mhz"] == 3400
    assert store.load(odd).fmax_mhz == 3400


def test_a_changed_fmax_with_a_known_floor_is_split(odd, monkeypatch):
    from corecycler.power import fmax_floor

    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: 4150)
    prof = store.load(odd)
    prof.fmax_mhz = 3400
    store.save(odd, prof)
    toml, side = _files(odd)
    assert toml["pbo"]["fmax_mhz"] == 4150 and side["cpu_clock_limit_mhz"] == 3400
    prof.fmax_mhz = 4800
    store.save(odd, prof)
    toml, side = _files(odd)
    assert toml["pbo"]["fmax_mhz"] == 4800 and side["cpu_clock_limit_mhz"] is None


def test_apply_always_sets_or_clears_the_clock_limit_the_profile_asks_for():
    prof = wl.WorkloadProfile("f", cpu_result=None, gpu_result=None, fmax_mhz=4800, igpu_set=False)
    plan = wl.plan_apply(prof, RESULTS, wl.CurrentState(4800, 2900, (45, 45, 55)))
    assert [s.fmax for s in plan.steps if s.fmax] == [4800]  # SMU already at 4800: the Linux limit still follows


@pytest.mark.parametrize("bad", ["schema = 1\n[apu\n", "schema = 2\n"])
def test_a_file_that_does_not_read_back_the_same_is_never_written(odd, monkeypatch, bad):
    before = odd.read_bytes(), zenwatt_profile.sidecar_path(odd).read_bytes()
    prof = store.load(odd)
    prof.slow_w = 140
    monkeypatch.setattr(store, "dump_toml", lambda data: bad)
    with pytest.raises(ValueError, match="could not be written exactly"):
        store.save(odd, prof)
    with pytest.raises(ValueError, match="could not be written exactly"):
        store.create(odd.parent, prof)
    assert (odd.read_bytes(), zenwatt_profile.sidecar_path(odd).read_bytes()) == before
    assert sorted(p.name for p in odd.parent.iterdir()) == ["odd.toml", "odd.zenwatt.json"]


def test_keys_and_lists_from_the_file_survive_a_save(tmp_path):
    path = tmp_path / "k.toml"
    path.write_text('schema = 1\nnotes = ["a", "b"]\n\n[apu]\nstapm_w = 100\n\n[extra."my key"]\n"a.b" = [1, 2]\n')
    prof = store.load(path)
    prof.stapm_w = 90
    store.save(path, prof)
    data = tomllib.loads(path.read_text())
    assert data["notes"] == ["a", "b"] and data["extra"] == {"my key": {"a.b": [1, 2]}} and data["apu"]["stapm_w"] == 90


# --- one bad old profile never blocks the others ---------------------------------


def _old(tmp_path, profiles):
    legacy = tmp_path / "share"
    legacy.mkdir()
    (legacy / wl.WORKLOADS_NAME).write_text(json.dumps({"seeded": True, "profiles": profiles}))
    return legacy, tmp_path / "profiles"


def test_a_bad_old_profile_is_skipped_and_the_rest_copied_once(tmp_path):
    legacy, pdir = _old(
        tmp_path,
        [
            {"name": "A", "fmax_mhz": 4000},
            {"name": "B", "fmax_mhz": "fast"},
            {"name": "C", "stapm_w": [1]},
            {"name": "D", "fmax_mhz": 4200},
        ],
    )
    before = (legacy / wl.WORKLOADS_NAME).read_bytes()
    msg = store.migrate(pdir, legacy, RESULTS, TARGET)
    assert "Copied 2" in msg and "B" in msg and "C" in msg
    assert sorted(e.name for e in store.list_entries(pdir)) == ["A", "D"]
    marker = json.loads((legacy / store.MARKER_NAME).read_text())
    assert sorted(marker["skipped"]) == ["B", "C"]
    (pdir / "A.toml").unlink()  # the user deleted a copy: it is not made again
    assert store.migrate(pdir, legacy, RESULTS, TARGET) is None
    assert sorted(e.name for e in store.list_entries(pdir)) == ["D"]
    assert (legacy / wl.WORKLOADS_NAME).read_bytes() == before


def test_a_failing_copy_does_not_stop_the_others(tmp_path, monkeypatch):
    legacy, pdir = _old(tmp_path, [{"name": "A"}, {"name": "B"}])
    real = store.create

    def create(directory, prof, *a, **kw):
        if prof.name == "A":
            raise TypeError("boom")
        return real(directory, prof, *a, **kw)

    monkeypatch.setattr(store, "create", create)
    msg = store.migrate(pdir, legacy, RESULTS, TARGET)
    assert "Copied 1" in msg and "A" in msg
    assert [e.name for e in store.list_entries(pdir)] == ["B"]


def test_migrate_never_raises(tmp_path, monkeypatch):
    legacy, pdir = _old(tmp_path, [{"name": "A"}])

    def boom(*_a, **_kw):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(store, "list_entries", boom)
    msg = store.migrate(pdir, legacy, RESULTS, TARGET)
    assert "not copied" in msg and "disk on fire" in msg
    assert not (legacy / store.MARKER_NAME).exists()


def test_a_name_with_dots_is_kept(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("Quiet v1.2"), RESULTS, TARGET)
    assert path.name == "Quiet v1.2.toml" and zenwatt_profile.sidecar_path(path).exists()
    assert [e.name for e in store.list_entries(tmp_path)] == ["Quiet v1.2"]


# --- file ownership, modes and partial writes -------------------------------------


@pytest.fixture
def as_sudo_root(monkeypatch):
    """Root under sudo: the names of files opened while root had the user's rights."""
    from corecycler.config import paths

    opened: list[str] = []
    now = {"uid": 0}

    def set_fs_ids(uid, _gid):
        before, now["uid"] = now["uid"], uid
        return before, 0

    real_open = open

    def spy(path, *a, **kw):
        if now["uid"] == os.getuid():
            opened.append(Path(path).name)
        return real_open(path, *a, **kw)

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(paths, "_set_fs_ids", set_fs_ids)
    monkeypatch.setattr(paths, "_set_groups", lambda _groups: None)
    monkeypatch.setattr("builtins.open", spy)
    monkeypatch.setenv("SUDO_USER", "alice")
    monkeypatch.setenv("SUDO_UID", str(os.getuid()))
    monkeypatch.setenv("SUDO_GID", "1001")
    return opened


def test_the_copy_lock_file_is_handed_to_the_user_under_sudo(tmp_path, as_sudo_root):
    legacy, pdir = _old(tmp_path, [{"name": "A"}])
    assert "Copied 1" in store.migrate(pdir, legacy, RESULTS, TARGET)
    assert store.LOCK_NAME in as_sudo_root


def test_a_saved_file_keeps_its_mode_and_new_ones_are_readable(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("a"), RESULTS, TARGET)
    side = zenwatt_profile.sidecar_path(path)
    path.chmod(0o640)
    side.unlink()  # saved anew below: a new file
    store.save(path, wl.WorkloadProfile("a", fmax_mhz=4000), RESULTS, TARGET)
    assert path.stat().st_mode & 0o777 == 0o640
    assert side.stat().st_mode & 0o444 == 0o444  # made anew: readable, not 0600
    store.save_autoswitch({"enabled": False, "rules": [], "default": None}, tmp_path)
    auto = tmp_path / store.AUTOSWITCH_NAME
    auto.chmod(0o604)
    store.save_autoswitch({"enabled": True, "rules": [], "default": None}, tmp_path)
    assert auto.stat().st_mode & 0o777 == 0o604
    fresh = tmp_path / "fresh.json"
    store._replace(fresh, "{}")
    assert fresh.stat().st_mode & 0o777 == 0o644


def test_create_writes_the_toml_first_and_cleans_up_only_its_own_file(tmp_path, monkeypatch):
    stray = tmp_path / "a.zenwatt.json"
    real = store._create_exclusive
    made = []

    def create_exclusive(path, text):
        made.append(path.name)
        if path.name.endswith(".zenwatt.json"):
            stray.write_text("someone else's")  # appears between the two writes
        return real(path, text)

    monkeypatch.setattr(store, "_create_exclusive", create_exclusive)
    with pytest.raises(FileExistsError):
        store.create(tmp_path, wl.WorkloadProfile("a"), RESULTS, TARGET)
    assert made == ["a.toml", "a.zenwatt.json"]
    assert not (tmp_path / "a.toml").exists() and stray.read_text() == "someone else's"


def test_a_decimal_fmax_with_an_unknown_floor_still_stores_a_clock_limit(tmp_path, monkeypatch):
    from corecycler.power import fmax_floor

    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: None)
    path = store.create(tmp_path, wl.WorkloadProfile("d", fmax_mhz=3400.4), RESULTS, TARGET)
    assert zenwatt_profile.load_sidecar(path)[0].cpu_clock_limit_mhz == 3400


def test_a_copy_cut_off_after_its_toml_gets_its_sidecar_not_a_duplicate(tmp_path):
    legacy, pdir = _old(tmp_path, [{"name": "A", "fmax_mhz": 4000}, {"name": "B"}])
    pdir.mkdir()
    old = wl.read_legacy(legacy)[0][0]
    toml_text, _side = store.to_files(old, None, {"migrated_from": "A"}, RESULTS, TARGET)
    orphan = pdir / "A.toml"
    orphan.write_text(toml_text)  # the run before stopped here
    before = orphan.read_bytes()
    assert "Copied 2" in store.migrate(pdir, legacy, RESULTS, TARGET)
    assert sorted(e.name for e in store.list_entries(pdir)) == ["A", "B"]
    assert orphan.read_bytes() == before
    assert json.loads(zenwatt_profile.sidecar_path(orphan).read_text())["migrated_from"] == "A"


def test_a_users_own_toml_with_the_same_name_is_never_taken_over(tmp_path):
    legacy, pdir = _old(tmp_path, [{"name": "A", "fmax_mhz": 4000}])
    pdir.mkdir()
    mine = pdir / "A.toml"
    mine.write_text(BOOT_TOML)
    store.migrate(pdir, legacy, RESULTS, TARGET)
    assert mine.read_text() == BOOT_TOML and not zenwatt_profile.sidecar_path(mine).exists()
    assert sorted(e.name for e in store.list_entries(pdir)) == ["A", "A (2)"]


def test_fast_ppt_follows_a_lowered_ppt_it_was_copied_from(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("p", ppt_w=152, fast_w=None), RESULTS, TARGET)
    for ppt in (140, 130):
        prof = store.load(path)
        prof.ppt_w = ppt
        store.save(path, prof)
        data = tomllib.loads(path.read_text())
        assert data["pbo"]["ppt_w"] == ppt and data["apu"]["fast_w"] == ppt


def test_an_explicit_fast_ppt_below_ppt_is_still_refused(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("p", ppt_w=152, fast_w=None), RESULTS, TARGET)
    prof = store.load(path)
    prof.fast_w = 120
    with pytest.raises(ValueError, match="same limit"):
        store.save(path, prof)
    prof = store.load(path)
    prof.ppt_w, prof.fast_w = 140, 120
    with pytest.raises(ValueError, match="same limit"):
        store.save(path, prof)


@pytest.mark.parametrize("name", ["@stock", "@x"])
def test_names_starting_with_at_are_refused(home, name):
    _legacy, pdir = home
    with pytest.raises(ValueError, match="reserved"):
        store.create(pdir, wl.WorkloadProfile(name=name), RESULTS, TARGET)
    toml = pdir / "plain.toml"
    ok, msg, _new = zenwatt_profile.rename(toml, name)
    assert not ok and "reserved" in msg and toml.exists()
    assert not list(pdir.glob("@*"))


def test_duplicate_of_an_at_named_file_is_refused(tmp_path):
    (tmp_path / "@old.toml").write_text(BOOT_TOML)
    ok, msg, new = zenwatt_profile.duplicate(tmp_path / "@old.toml")
    assert not ok and new is None and "reserved" in msg
    assert [p.name for p in tmp_path.iterdir()] == ["@old.toml"]


def test_migration_gives_an_at_name_a_safe_unique_name_and_keeps_rules(home):
    legacy, pdir = home
    data = json.loads((legacy / wl.WORKLOADS_NAME).read_text())
    data["profiles"].append({**data["profiles"][1], "name": "@Fast"})
    data["profiles"].append({**data["profiles"][1], "name": "Fast"})
    data["autoswitch"]["rules"].append({"pattern": "fast.exe", "profile": "@Fast"})
    (legacy / wl.WORKLOADS_NAME).write_text(json.dumps(data))
    store.migrate(pdir, legacy, RESULTS)
    names = {e.name for e in store.list_entries(pdir)}
    assert {"Fast", "Fast (2)"} <= names and not any(n.startswith("@") for n in names)
    rules = {r["pattern"]: r["profile"] for r in store.load_autoswitch(pdir)["rules"]}
    assert store.find(rules["fast.exe"], pdir).profile is not None
    assert rules["fast.exe"].startswith("Fast")
