"""Profiles: the old store reader, proof, plan ordering, apply, rollback."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from corecycler import access
from corecycler.profiles import results as res
from corecycler.profiles import workload as wl

CPU = res.TuningResult("cpu-snap-1", "cpu", "T", offsets={"0": -20, "1": -10}, proven_fmax_mhz=4500.0)
GPU = res.TuningResult("gpu-1", "gpu", "G", offsets={"igpu": -8}, proven_igpu_mhz=2400)
RESULTS = [res.stock_result("cpu"), CPU, res.stock_result("gpu"), GPU]


def _p(**kw):
    base = {"name": "p", "cpu_result": CPU.id, "gpu_result": GPU.id, "fmax_mhz": 4400, "igpu_max_mhz": 2400}
    return wl.WorkloadProfile(**{**base, **kw})


# --- store (the one-time copy and profile files: tests/test_profile_store.py) ---------


def test_old_store_is_read_without_writing(tmp_path):
    assert wl.read_legacy(tmp_path) is None
    assert not list(tmp_path.iterdir())
    (tmp_path / "workloads.json").write_text('{"seeded": false}')
    profiles, auto = wl.read_legacy(tmp_path)
    assert profiles == [] and auto == {"enabled": False, "rules": [], "default": None}
    assert (tmp_path / "workloads.json").read_text() == '{"seeded": false}'


def test_corrupt_old_store_raises_and_stays(tmp_path):
    (tmp_path / "workloads.json").write_text("{broken")
    with pytest.raises(ValueError):
        wl.read_legacy(tmp_path)
    assert (tmp_path / "workloads.json").read_text() == "{broken"


# --- proof ---------------------------------------------------------------------


def test_check_rules():
    assert wl.check(_p(), RESULTS).proven
    assert wl.check(_p(fmax_mhz=4500), RESULTS).proven
    st = wl.check(_p(fmax_mhz=4600), RESULTS)
    assert not st.proven and "4600" in st.reasons[0]
    assert not wl.check(_p(igpu_max_mhz=2500), RESULTS).proven
    stock = _p(cpu_result=res.STOCK_CPU, gpu_result=res.STOCK_GPU, fmax_mhz=9000, igpu_max_mhz=None)
    assert wl.check(stock, RESULTS).proven


def test_auto_igpu_counts_as_card_max():
    auto = _p(igpu_max_mhz=None)
    assert not wl.check(auto, RESULTS, card_max_mhz=2900).proven
    assert wl.check(auto, RESULTS, card_max_mhz=2400).proven
    assert not wl.check(auto, RESULTS, card_max_mhz=None).proven


def test_missing_result_unproven():
    assert not wl.check(_p(cpu_result="cpu-snap-9"), RESULTS).proven


# --- plan ------------------------------------------------------------------------


def _kinds(plan):
    out = []
    for s in plan.steps:
        if s.argv is None:
            out.append("igpu")
        elif s.argv[:2] == ("pbo", "set"):
            out.append("fmax")
        elif s.argv[:2] == ("co", "set") and "--core" in s.argv:
            out.append("cpuco")
        elif s.argv[:2] == ("co", "set"):
            out.append("gpuco")
        elif s.argv[:2] == ("apu", "set"):
            out.append("limits")
        else:
            out.append(" ".join(s.argv))
    return out


def test_plan_lowering_clocks_then_co_last():
    cur = wl.CurrentState(4800, 2900, (120, 120, 120))
    plan = wl.plan_apply(_p(stapm_w=45, slow_w=45, fast_w=55), RESULTS, cur)
    assert _kinds(plan) == ["limits", "fmax", "cpuco", "igpu", "gpuco"]
    assert plan.steps[0].argv[:2] == ("apu", "set")


def test_plan_raising_co_first_limits_last():
    cur = wl.CurrentState(3500, 1500, (45, 45, 55))
    plan = wl.plan_apply(_p(stapm_w=120, slow_w=120, fast_w=120), RESULTS, cur)
    assert _kinds(plan) == ["cpuco", "fmax", "gpuco", "igpu", "limits"]


def test_plan_mixed_domains_ordered_independently():
    cur = wl.CurrentState(4800, 1500, (120, 120, 120))
    plan = wl.plan_apply(_p(stapm_w=120, flat_power=True), RESULTS, cur)
    k = _kinds(plan)
    assert k.index("fmax") < k.index("cpuco") and k.index("gpuco") < k.index("igpu")


def test_unknown_current_treated_as_raising():
    k = _kinds(wl.plan_apply(_p(), RESULTS))
    assert k.index("cpuco") < k.index("fmax") and k[-1] == "limits"


def test_stock_resets_and_auto_igpu():
    stock = _p(cpu_result=res.STOCK_CPU, gpu_result=res.STOCK_GPU, igpu_max_mhz=None)
    plan = wl.plan_apply(stock, RESULTS, wl.CurrentState(4400, 2900, (45, 45, 55)), card_max_mhz=2900)
    assert ("co", "reset") in [s.argv for s in plan.steps]
    assert any(s.igpu == ("reset",) for s in plan.steps)


def test_flat_power_uses_stapm_for_all():
    plan = wl.plan_apply(_p(stapm_w=100, slow_w=30, fast_w=30, flat_power=True), RESULTS)
    argv = next(s.argv for s in plan.steps if s.argv and s.argv[:2] == ("apu", "set"))
    assert argv.count("100") == 3


def test_unproven_refused_unless_allowed():
    prof = _p(fmax_mhz=4700)
    plan = wl.plan_apply(prof, RESULTS)
    assert plan.refused and not plan.steps
    assert not wl.plan_apply(prof, RESULTS, allow_unproven=True).refused


def test_bad_limits_refused():
    assert wl.plan_apply(_p(stapm_w=500, flat_power=True), RESULTS).refused


# --- apply -------------------------------------------------------------------------


def _hw(fail_on=None):
    zen = MagicMock()
    calls = []

    def run_write(args, allow_extreme=False, preview=False):
        calls.append((tuple(args), preview))
        if fail_on and tuple(args)[:2] == fail_on and not preview:
            return False, "boom"
        return True, "ok"

    zen.run_write.side_effect = run_write
    igpu = MagicMock()
    igpu.set_max.return_value = (True, "ok")
    igpu.reset.return_value = (True, "ok")
    return zen, igpu, calls


def test_apply_previews_then_writes():
    zen, igpu, calls = _hw()
    rep = wl.apply(_p(), zen, igpu, RESULTS, is_tuning=lambda: False)
    assert rep.ok and len(rep.done) == 5
    flags = [pv for _, pv in calls]
    assert flags[:4] == [True] * 4 and flags[4:] == [False] * 4
    igpu.set_max.assert_called_once_with(2400)


def test_apply_rolls_back_on_failure():
    zen, igpu, calls = _hw(fail_on=("pbo", "set"))
    rep = wl.apply(_p(), zen, igpu, RESULTS, is_tuning=lambda: False, current=wl.CurrentState(4800, 2900, (45, 45, 55)))
    assert not rep.ok and rep.rolled_back
    assert (("rollback",), False) in calls
    igpu.reset.assert_not_called()  # the failed Fmax came first: the iGPU clock was never written


def test_rollback_resets_the_igpu_clock_only_after_this_apply_set_it():
    zen, igpu, calls = _hw(fail_on=("co", "set"))
    prof = _p(cpu_result=None, fmax_mhz=None)
    rep = wl.apply(prof, zen, igpu, RESULTS, is_tuning=lambda: False, current=wl.CurrentState(4800, 2900, (45, 45, 55)))
    assert not rep.ok and rep.rolled_back
    igpu.set_max.assert_called_once_with(2400)
    igpu.reset.assert_called_once()
    assert (("rollback",), False) in calls


def test_apply_preview_failure_changes_nothing():
    zen, igpu, _ = _hw()
    zen.run_write.side_effect = lambda *a, **k: (False, "bad")
    rep = wl.apply(_p(), zen, igpu, RESULTS, is_tuning=lambda: False)
    assert not rep.ok and "nothing was changed" in rep.message
    igpu.set_max.assert_not_called()


def test_apply_refused_while_tuning_and_unproven():
    zen, igpu, calls = _hw()
    assert not wl.apply(_p(), zen, igpu, RESULTS, is_tuning=lambda: True).ok
    assert not wl.apply(_p(fmax_mhz=4700), zen, igpu, RESULTS, is_tuning=lambda: False).ok
    assert calls == []


def test_default_is_tuning_reads_lock(tmp_path, monkeypatch):
    import os

    import corecycler.service as svc

    monkeypatch.setattr(svc, "state_dir", lambda: tmp_path)
    assert not wl.default_is_tuning()
    (tmp_path / svc.LOCK_NAME).write_text(f"{os.getpid()}\nhost\napp\n")
    assert wl.default_is_tuning()
    (tmp_path / svc.LOCK_NAME).write_text("99999999\n")
    assert not wl.default_is_tuning()


def test_power_step_lifts_zensmu_100w_guard_only_for_power():
    # The app bounds watts itself (15-200 W) and the firmware clamps to the
    # board; zensmu's generic 100 W guard would refuse a stock 132 W STAPM.
    zen = MagicMock()
    seen = []

    def run_write(args, allow_extreme=False, preview=False):
        seen.append((args[0], allow_extreme))
        return True, "ok"

    zen.run_write.side_effect = run_write
    igpu = MagicMock()
    igpu.set_max.return_value = (True, "ok")
    igpu.reset.return_value = (True, "ok")
    wl.apply(_p(), zen, igpu, RESULTS, is_tuning=lambda: False)
    assert ("apu", True) in seen
    assert all(extreme is False for group, extreme in seen if group != "apu")


@pytest.mark.parametrize(
    ("kw", "word"),
    [
        ({"co_all": -15}, "CPU"),
        ({"co_per_core": {0: 0, 3: -20}}, "CPU"),
        ({"co_igpu": -10}, "iGPU"),
    ],
)
def test_file_offsets_without_a_result_are_unproven(kw, word):
    st = wl.check(_p(cpu_result=None, gpu_result=None, **kw), RESULTS, 2900)
    assert not st.proven and any(word in r and "offset" in r for r in st.reasons)


def test_zero_file_offsets_or_offsets_from_a_result_stay_proven():
    zero = _p(cpu_result=None, gpu_result=None, co_all=0, co_per_core={0: 0}, co_igpu=0)
    assert wl.check(zero, RESULTS, 2900).proven
    # A chosen result replaces the file offsets, so they are not judged.
    tuned = _p(co_all=-30, co_igpu=-30)
    assert wl.check(tuned, RESULTS, 2400).proven


def test_unproven_file_offsets_are_never_applied_without_allow(tmp_path):
    p = _p(cpu_result=None, gpu_result=None, co_all=-15)
    plan = wl.plan_apply(p, RESULTS, None, False, 2900, cpu_base=tmp_path)
    assert plan.refused and "unproven" in plan.refused.lower()


# --- soft limit guard: asked once, then written only for the refused steps -----------

SOFT = "error: value -50 for co_margin exceeds conservative safety threshold (>= -35); pass --allow-extreme to override"
HARD = "error: value out of safe bounds for apu.tdc_soc_a: 225A (allowed: 5A..=100A)"
CPU50 = res.TuningResult("cpu-50", "cpu", "T50", offsets={"0": -50, "1": -50}, proven_fmax_mhz=4500.0)


def _guarded(hard=False):
    zen, igpu, calls = _hw()

    def run_write(args, allow_extreme=False, preview=False):
        calls.append((tuple(args), preview, allow_extreme))
        if tuple(args)[:2] == ("co", "set") and not allow_extreme:
            return False, SOFT
        if hard and "--tdc-soc" in args:
            return False, HARD
        return True, "ok"

    zen.run_write.side_effect = run_write
    return zen, igpu, calls


def _go(zen, igpu, **kw):
    prof = _p(cpu_result=CPU50.id, fmax_mhz=None, gpu_result=None, igpu_max_mhz=None, **kw.pop("prof", {}))
    return wl.apply(prof, zen, igpu, [*RESULTS, CPU50], is_tuning=lambda: False, allow_unproven=True, **kw)


def test_soft_guard_refusal_asks_and_writes_nothing():
    zen, igpu, calls = _guarded()
    rep = _go(zen, igpu)
    assert not rep.ok and len(rep.needs_extreme) == 1
    label, words = rep.needs_extreme[0]
    assert "core offsets" in label and "Curve optimizer" in words and "50" in words and "35" in words
    assert all(pv for _, pv, _ in calls)  # only dry runs
    igpu.set_max.assert_not_called()


def test_confirmed_soft_guard_escalates_only_the_refused_steps():
    zen, igpu, calls = _guarded()
    rep = _go(zen, igpu, confirm_extreme=True, prof={"tdc_soc_a": 50})
    assert rep.ok and not rep.needs_extreme
    writes = [(a, ext) for a, pv, ext in calls if not pv]
    assert (("co", "set"), True) in [(a[:2], ext) for a, ext in writes]
    assert (("apu", "set", "--tdc-soc", "50"), False) in writes  # not refused, so no flag


def test_hard_bound_refusal_stays_a_failure():
    zen, igpu, calls = _guarded(hard=True)
    rep = _go(zen, igpu, confirm_extreme=True, prof={"tdc_soc_a": 225})
    assert not rep.ok and not rep.needs_extreme
    assert "SoC tdc" in rep.message or "225A" in rep.message
    assert "5A to 100A" in rep.message and not any(not pv for _, pv, _ in calls)


# --- extreme writes: one privileged run per apply ---------------------------------------


def _extreme_apply(batch_lines):
    """apply() of a profile with three zensmu writes, all with --allow-extreme, as a
    user with the hardware helper; returns (report, every subprocess argv)."""
    import json
    import subprocess
    from pathlib import Path
    from unittest.mock import patch

    from corecycler import access
    from corecycler.power import zensmu as zs

    calls = []

    def run(argv, **kw):
        calls.append(list(argv))
        if argv[:3] == ["pkexec", access.EXTREME_PATH, "zensmu-batch"]:
            sent = [json.loads(line) for line in kw["input"].splitlines()]
            assert all(a[-1] == "--allow-extreme" for a in sent) and len(sent) == 3
            out = "\n".join(json.dumps(x) for x in batch_lines)
            code = 0 if all(c == 0 for c, _ in batch_lines) and len(batch_lines) == 3 else 1
            return subprocess.CompletedProcess(argv, code, out + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    prof = wl.WorkloadProfile(
        "x", cpu_result=None, gpu_result=None, fmax_mhz=None, igpu_set=False, cores=None,
        stapm_w=60, slow_w=60, fast_w=70, apu_slow_w=40, ppt_w=90,
    )  # fmt: skip
    zen = zs.ZenSmu()
    with (
        patch.object(zs.ZenSmu, "binary", return_value="/usr/bin/zensmu"),
        patch.object(access, "use_helper", return_value=Path(access.HW_PATH)),
        patch.object(zs.subprocess, "run", side_effect=run),
        patch.object(zs.power_writes, "mark"),
        patch.object(wl.fmax_floor, "sync", return_value=True),
    ):
        cur = wl.CurrentState(fmax_mhz=None, igpu_max_mhz=None, limits=(100, 100, 100))
        rep = wl.apply(prof, zen, MagicMock(), [], allow_extreme=True, is_tuning=lambda: False, current=cur)
    return rep, calls


def _privileged(calls):
    return [c for c in calls if c[:1] == ["pkexec"]]


def test_three_extreme_steps_make_one_privileged_call():
    rep, calls = _extreme_apply([[0, "Done"]] * 3)
    assert rep.ok, rep.message
    assert _privileged(calls) == [["pkexec", "/usr/local/lib/zenwatt/zenwatt-extreme", "zensmu-batch"]]
    assert len(rep.done) == 3


def test_a_failed_extreme_batch_rolls_back_with_at_most_one_more_call():
    rep, calls = _extreme_apply([[0, "Done"], [1, "busy"]])
    assert not rep.ok and "busy" in rep.message and rep.rolled_back is not None
    priv = _privileged(calls)
    assert priv[0][2] == "zensmu-batch" and len(priv) == 2  # the batch, then the rollback
    # The rollback goes to the hardware helper first: no second password.
    assert priv[1][1:] == [access.HW_PATH, "zensmu", "rollback", "-y", "-q"]
    assert len(rep.done) == 1


# --- per-core CO through the app's own SMU driver ------------------------------------------


class FakeSmu:
    """The app's SMU driver as apply() uses it: a per-core set and a trust-mode shadow."""

    def __init__(self, fail=(), co_range=(-50, 10)):
        self.commands = SimpleNamespace(set_co_cmd=0x4B, has_co=True, co_range=co_range)
        self.core_map_error = None
        self.known_core_ids = [0, 1, 2, 3]
        self.shadow = {0: -45, 1: -45}
        self.sets: list[dict[int, int]] = []
        self.fail = set(fail)

    def set_co_offsets(self, values):
        self.sets.append(dict(values))
        self.shadow.update({c: v for c, v in values.items() if c not in self.fail})
        return [c for c in values if c in self.fail]

    def get_co_offsets(self, cores):
        return {c: self.shadow.get(c, 0) for c in cores}

    def shadow_offsets(self):
        return dict(self.shadow)

    def co_unknown(self):
        return False

    def remember_co(self, offsets, written=(), unknown=False):
        self.shadow = dict(offsets)


def _zen_co(calls):
    return [c for c in calls if c[0][:2] == ("co", "set")]


def test_per_core_co_goes_through_the_app_driver_and_the_shadow_follows(tmp_path):
    import json

    from corecycler.smu.commands import CPUGeneration, get_commands
    from corecycler.smu.driver import RyzenSMU, SMUResponse

    shadow = tmp_path / "co_shadow.json"
    cmds = get_commands(CPUGeneration.ZEN5_STRIX_HALO)
    smu = RyzenSMU(cmds, sysfs_path=tmp_path, trust_writes=True, shadow_path=shadow)
    smu.remember_co({0: -45, 1: -45})  # what an older apply left
    sent = []

    def send(cmd, args=(0,) * 6):
        sent.append((cmd, args[0]))
        return SMUResponse(True, (0,) * 6, b"")

    zen, igpu, calls = _guarded()
    with (
        patch.object(smu, "_send_command", side_effect=send),
        patch.object(smu, "check_writable", return_value=(True, "")),
    ):
        rep = _go(zen, igpu, smu=smu, confirm_extreme=True)
        assert rep.ok, rep.message
        assert _zen_co(calls) == []  # neither a dry run nor a write through zensmu
        assert {(c, a & 0xFFFF) for c, a in sent} == {(cmds.set_co_cmd, -50 & 0xFFFF)}
        assert smu.shadow_offsets() == {0: -50, 1: -50}
        assert json.loads(shadow.read_text())["offsets"] == {"0": -50, "1": -50}
        sent.clear()
        assert smu.reapply_shadow()  # the 5-minute re-apply holds the profile's values
    assert sorted(a & 0xFFFF for _, a in sent) == [-50 & 0xFFFF] * 2


def test_app_co_past_the_safe_limit_still_asks_without_a_password():
    zen, igpu, calls = _guarded()
    smu = FakeSmu()
    rep = _go(zen, igpu, smu=smu)
    assert not rep.ok and not rep.extreme_password
    assert rep.needs_extreme == [("Set 2 core offsets", "Curve optimizer −50 (safe limit −35)")]
    assert smu.sets == [] and _zen_co(calls) == [] and all(pv for _, pv, _ in calls)
    # Confirmed, or with "Allow extreme values" ticked: written, never with --allow-extreme.
    for kw in ({"confirm_extreme": True}, {"allow_extreme": True}):
        smu = FakeSmu()
        rep = _go(zen, igpu, smu=smu, **kw)
        assert rep.ok and smu.sets == [{0: -50, 1: -50}] and _zen_co(calls) == []


def test_app_co_past_the_chip_range_is_refused():
    zen, igpu, calls = _guarded()
    bad = res.TuningResult("cpu-55", "cpu", "T55", offsets={"0": -55}, proven_fmax_mhz=4500.0)
    smu = FakeSmu()
    prof = _p(cpu_result=bad.id, fmax_mhz=None, gpu_result=None, igpu_max_mhz=None)
    rep = wl.apply(
        prof, zen, igpu, [*RESULTS, bad], is_tuning=lambda: False, smu=smu, allow_extreme=True, allow_unproven=True
    )
    assert not rep.ok and "-55" in rep.message and "-50 to 10" in rep.message and "nothing was changed" in rep.message
    assert smu.sets == [] and calls == []


def test_a_failed_app_co_write_puts_the_previous_offsets_back():
    zen, igpu, calls = _guarded()
    smu = FakeSmu(fail=(1,))
    rep = _go(zen, igpu, smu=smu, confirm_extreme=True)
    assert not rep.ok and rep.rolled_back is False  # core 1 did not take the restore either
    assert smu.sets == [{0: -50, 1: -50}, {0: -45, 1: -45}]
    assert smu.shadow[0] == -45
    smu = FakeSmu()
    igpu.reset.return_value = (False, "no card")  # a later step fails
    rep = _go(zen, igpu, smu=smu, confirm_extreme=True)
    assert not rep.ok and smu.sets[-1] == {0: -45, 1: -45} and smu.shadow == {0: -45, 1: -45}


def test_all_core_co_still_goes_through_zensmu_and_the_shadow_follows():
    zen, igpu, calls = _hw()
    smu = FakeSmu()
    prof = _p(cpu_result=None, gpu_result=None, co_all=-20, fmax_mhz=None, igpu_max_mhz=None)
    rep = wl.apply(prof, zen, igpu, RESULTS, is_tuning=lambda: False, allow_unproven=True, smu=smu)
    assert rep.ok, rep.message
    assert (("co", "set", "--all", "-20"), False) in calls and smu.sets == []
    assert smu.shadow == dict.fromkeys(range(4), -20)
    # A stock CPU result resets through zensmu; the re-applier then has nothing to put back.
    zen, igpu, calls = _hw()
    smu = FakeSmu()
    prof = _p(cpu_result=res.STOCK_CPU, fmax_mhz=None, igpu_max_mhz=None)
    assert wl.apply(prof, zen, igpu, RESULTS, is_tuning=lambda: False, allow_unproven=True, smu=smu).ok
    assert (("co", "reset"), False) in calls and smu.shadow == dict.fromkeys(range(4), 0)


def test_without_the_app_path_per_core_co_stays_with_zensmu():
    zen, igpu, calls = _guarded()
    smu = FakeSmu()
    smu.core_map_error = "core map unknown"
    rep = _go(zen, igpu, smu=smu, confirm_extreme=True)
    assert rep.ok and smu.sets == [] and any(not pv for _, pv, _ in _zen_co(calls))
    assert smu.shadow == {0: -50, 1: -50}


# --- password prompts: at most one per apply, ticked or not ---------------------------------


def _priv_apply(tmp_path, *, allow_extreme, fmax=4400, batch_fail=False, rollback_guard=False):
    """apply() of a profile with power limits, PPT, Fmax and per-core CO -50 as a user with
    the hardware helper. Returns (report, every subprocess argv, the fake SMU driver)."""
    import json
    import subprocess

    from corecycler.engine.freq_cap import FreqCapper
    from corecycler.power import zensmu as zs

    guard = "error: value exceeds conservative safety threshold; pass --allow-extreme to override"
    calls = []

    def run(argv, **kw):
        calls.append(list(argv))
        if argv[:3] == ["pkexec", access.EXTREME_PATH, "zensmu-batch"]:
            n = len(kw["input"].splitlines())
            lines = [[0, "Done"], [1, "busy"]] if batch_fail else [[0, "Done"]] * n
            out = "".join(json.dumps(x) + "\n" for x in lines)
            return subprocess.CompletedProcess(argv, 1 if batch_fail else 0, out, "")
        flagged = "--allow-extreme" in argv
        if fmax > 5000 and "--fmax" in argv and not flagged:
            return subprocess.CompletedProcess(argv, 1, "", guard)
        if rollback_guard and "rollback" in argv and not flagged:
            return subprocess.CompletedProcess(argv, 1, "", guard)
        return subprocess.CompletedProcess(argv, 0, "", "")

    prof = wl.WorkloadProfile(
        "x", cpu_result=CPU50.id, gpu_result=None, fmax_mhz=fmax, igpu_set=False, cores=None,
        stapm_w=60, slow_w=60, fast_w=70, ppt_w=90,
    )  # fmt: skip
    smu = FakeSmu()
    capper = FreqCapper(tmp_path / "none", tmp_path / "c.json")
    with (
        patch.object(zs.ZenSmu, "binary", return_value="/usr/bin/zensmu"),
        patch.object(access, "use_helper", return_value=Path(access.HW_PATH)),
        patch.object(zs.subprocess, "run", side_effect=run),
        patch.object(zs.power_writes, "mark"),
    ):
        cur = wl.CurrentState(fmax_mhz=None, igpu_max_mhz=None, limits=(100, 100, 100))
        rep = wl.apply(
            prof, zs.ZenSmu(), MagicMock(), [*RESULTS, CPU50], allow_extreme=allow_extreme, confirm_extreme=True,
            allow_unproven=True, is_tuning=lambda: False, current=cur, capper=capper, smu=smu,
        )  # fmt: skip
    return rep, calls, smu


def _passwords(calls):
    return [c for c in calls if c[:2] in (["pkexec", access.EXTREME_PATH], ["pkexec", access.ADMIN_PATH])]


@pytest.mark.parametrize("allow_extreme", [False, True])
def test_a_successful_apply_asks_for_one_password_at_most(tmp_path, allow_extreme):
    rep, calls, smu = _priv_apply(tmp_path, allow_extreme=allow_extreme)
    assert rep.ok, rep.message
    assert len(_passwords(calls)) == 1, _passwords(calls)
    assert smu.sets == [{0: -50, 1: -50}]
    assert not [c for c in calls if "co" in c and "set" in c]  # per-core CO never reaches zensmu
    fmax = [c for c in calls if "--fmax" in c and "--dry-run" not in c]
    assert fmax and all(c[1] == access.HW_PATH and "--allow-extreme" not in c for c in fmax)


def test_an_fmax_past_zensmus_soft_range_joins_the_one_batch(tmp_path):
    rep, calls, _ = _priv_apply(tmp_path, allow_extreme=True, fmax=5300)
    assert rep.ok, rep.message
    assert [c[2] for c in _passwords(calls)] == ["zensmu-batch"]
    assert not [c for c in calls if "--fmax" in c and "--dry-run" not in c]  # sent inside the batch


def test_a_failed_apply_rolls_back_without_another_password(tmp_path):
    rep, calls, smu = _priv_apply(tmp_path, allow_extreme=True, batch_fail=True)
    assert not rep.ok and "busy" in rep.message
    assert [c[2] for c in _passwords(calls)] == ["zensmu-batch"]
    assert [access.HW_PATH, "zensmu", "rollback", "-y", "-q"] in [c[1:] for c in calls]
    # Only when the soft-limit guard refuses the plain rollback does it take the password.
    rep, calls, _ = _priv_apply(tmp_path, allow_extreme=True, batch_fail=True, rollback_guard=True)
    assert [c[2:4] for c in _passwords(calls)] == [["zensmu-batch"], ["zensmu", "rollback"]]
