"""What an unfinished run left is never sent again, taken for a choice, or left under higher limits."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from corecycler import service as svc
from corecycler.power import boot_profile
from corecycler.smu.reapply import CoReapplier
from corecycler.tuner import engine as engine_mod
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.cores_before import CoresBefore
from corecycler.tuner.session_limits import POWER, LimitsBefore
from corecycler.tuner.state import CoreState, TunerPhase
from tests.test_after_sleep import BOOT, Remembering, no_guard  # noqa: F401
from tests.test_cores_before import STARTED_WITH, pc  # noqa: F401


def _values(watts, fmax=5000.0):
    return fmax, dict.fromkeys(POWER, float(watts))


def _run(before, wrote):
    record = CoresBefore()
    record.begin(1, MagicMock(get_co_offsets=lambda cores: {c: before[c] for c in cores}), before)
    for core, value in wrote.items():
        record.writing(core, value, before[core])
    return record


def _sleep(monkeypatch):
    monkeypatch.setattr(CoresBefore, "_asleep_s", lambda _s: 1e9)


@pytest.fixture
def limits(pc, monkeypatch):  # noqa: F811
    """A session at 45 W crashed; 90 W was set before it."""
    from corecycler.tuner import retest

    state = SimpleNamespace(now=_values(90), wrote=[])

    def write(_s, want, _ask):
        state.wrote.append(want)
        state.now = _values(want["stapm_w"])
        return True, "Done"

    monkeypatch.setattr(retest, "read_limits", lambda: state.now)
    monkeypatch.setattr(LimitsBefore, "_boot_id", lambda _s: pc.boot)
    monkeypatch.setattr(LimitsBefore, "_asleep_s", lambda _s: pc.asleep)
    monkeypatch.setattr(LimitsBefore, "_write", write)
    LimitsBefore("cpu").remember(POWER)
    state.now = _values(45)
    LimitsBefore("cpu").in_force()
    return state


# --- after sleep ------------------------------------------------------------------


@pytest.mark.parametrize("trust", [False, True])
def test_a_core_that_was_at_0_is_set_to_0_after_sleep(trust, monkeypatch):
    """Not every kind of sleep takes the values off the chip."""
    record = _run({0: 0, 1: 0}, {1: -29})
    _sleep(monkeypatch)
    smu = Remembering({0: 0, 1: -29}, trust)
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0
    assert smu.sent == [{1: 0}] and smu.recorded[1] == 0 and record.load() is None


def test_a_refused_write_after_sleep_is_tried_again(monkeypatch):
    record = _run({0: -7, 1: -7}, {1: -29})
    record.writing(1, -30, -29)
    _sleep(monkeypatch)
    smu = Remembering({0: -7, 1: -30})
    good, smu.set_co_offsets = smu.set_co_offsets, lambda values: list(values)
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 1 and record.load() is not None
    smu.set_co_offsets = good
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0
    assert smu.sent == [{0: -7, 1: -7}] and record.load() is None


def test_the_timed_re_apply_also_sets_a_core_back_to_0(monkeypatch):
    record = _run({0: -7, 1: 0}, {1: -29})
    _sleep(monkeypatch)
    smu = Remembering({0: -7, 1: -29}, trust=True)
    assert CoReapplier(smu, 5).run_once()
    assert smu.sent[0] == {1: 0} and smu.sent[1][0] == -7 and record.load() is None


def test_values_that_survived_a_sleep_are_still_noticed(pc, limits):  # noqa: F811
    pc.crash()
    pc.asleep = 600.0
    box = pc.banner()
    assert "core 1 at -30" in box.text.text()
    box.button.click()
    assert pc.smu.live[1] == STARTED_WITH and limits.wrote


def test_no_limit_is_offered_when_nothing_can_tell_whether_the_values_survived(pc, limits):  # noqa: F811
    pc.smu.trust_writes = True
    pc.crash()
    pc.asleep = 600.0
    box = pc.banner()
    assert pc.shown and box.button.isHidden() and "Restart the PC" in box.text.text()
    box._put_back()
    assert limits.wrote == []


# --- one core changed by the user --------------------------------------------------


def test_one_core_the_user_changed_does_not_hide_the_others(pc, limits):  # noqa: F811
    pc.crash()
    pc.smu.live[2] = -15
    box = pc.banner()
    assert "core 1 at -30" in box.text.text() and "-15" not in box.text.text()
    order = []
    real = pc.smu.set_co_offset
    pc.smu.set_co_offset = lambda c, v: (order.append(len(limits.wrote)), real(c, v))[1]
    box.button.click()
    assert pc.smu.live[1] == STARTED_WITH and pc.smu.live[2] == -15
    assert order and not any(order) and len(limits.wrote) == 1  # the limits only after the cores


# --- the timed re-apply ------------------------------------------------------------


def test_the_timed_re_apply_leaves_a_crashed_runs_values_alone():
    _run({0: -7, 1: -7}, {1: -29})
    smu = Remembering({0: -7, 1: -29}, trust=True)
    assert CoReapplier(smu, 5).run_once() and smu.sent == []


def test_the_timed_re_apply_sends_the_users_values():
    smu = Remembering({0: -7, 1: -9}, trust=True)
    assert CoReapplier(smu, 5).run_once() and smu.sent == [{0: -7, 1: -9}]


@pytest.mark.parametrize("own", [True, False])
def test_the_timed_re_apply_keeps_out_of_another_programs_run(own):
    record = _run({0: -7, 1: -7}, {1: -29})
    if not own:
        record._save({**record.load(), "pid": 1})
    lock = svc.acquire_tuner_lock()
    try:
        smu = Remembering({0: -7, 1: -29}, trust=True)
        assert CoReapplier(smu, 5).run_once() and bool(smu.sent) is own
    finally:
        lock.unlock()


# --- a new session -------------------------------------------------------------------


def test_a_new_session_does_not_inherit_an_untested_value(pc):  # noqa: F811
    pc.crash()
    eng = pc.engine()
    said = []
    eng.log_message.connect(said.append)
    eng._config.inherit_current = True
    eng.start()
    assert eng.core_states[1].baseline_offset == STARTED_WITH and any("left untested values" in s for s in said)
    assert eng._apply_co_isolation(0, -10)
    eng.abort()
    assert pc.smu.live[1] == STARTED_WITH


def _paused(pc, monkeypatch, recorded, now):  # noqa: F811
    calls = []
    monkeypatch.setattr(engine_mod, "_rebooted_since", lambda *_a, **_k: False)
    monkeypatch.setattr(engine_mod, "reapply_limits", lambda want: (calls.append(want), (True, []))[1])
    eng = pc.engine()
    eng.start()
    fmax, power = recorded
    tp.set_session_limits(pc.db, eng.session_id, json.dumps({"fmax_mhz": fmax, **power}))
    eng.pause()
    again = pc.engine()
    again._read_limits = lambda: now
    again.resume(eng.session_id)
    return again, calls


def test_resume_does_not_raise_limits_the_user_lowered(pc, monkeypatch):  # noqa: F811
    eng, calls = _paused(pc, monkeypatch, _values(88), _values(45))
    assert not eng._notice_sleep() and calls == [] and eng.status == "paused"
    assert "STAPM 45 W instead of 88" in eng.limits_note
    eng._read_limits = lambda: _values(88)
    eng.resume(eng.session_id)
    assert eng._notice_sleep() and len(calls) == 1


def test_a_sleep_during_a_run_raises_no_limit_by_itself(pc, monkeypatch):  # noqa: F811
    eng, calls = _paused(pc, monkeypatch, _values(88), _values(88))
    assert eng._notice_sleep() and len(calls) == 1
    eng._sleep = SimpleNamespace(slept=lambda: True, reset=lambda: setattr(eng._sleep, "slept", lambda: False))
    eng._read_limits = lambda: _values(45)
    assert not eng._notice_sleep() and len(calls) == 1 and eng.status == "paused"


def test_resume_writes_nothing_while_the_limits_cannot_be_read(pc, monkeypatch):  # noqa: F811
    eng, calls = _paused(pc, monkeypatch, _values(88), (None, dict.fromkeys(POWER)))
    assert not eng._notice_sleep() and calls == [] and "cannot be read" in eng.limits_note


def test_resume_goes_on_with_limits_that_are_higher_now(pc, monkeypatch):  # noqa: F811
    eng, calls = _paused(pc, monkeypatch, _values(45), _values(88))
    assert eng._notice_sleep() and len(calls) == 1  # down to the session's own


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_resume_in_the_window_asks_before_it_raises_limits(pc, monkeypatch, answer):  # noqa: F811
    from PySide6.QtWidgets import QMessageBox

    from corecycler.gui import tuner_tab as tt

    eng = pc.engine()
    eng.start()
    fmax, power = _values(88)
    tp.set_session_limits(pc.db, eng.session_id, json.dumps({"fmax_mhz": fmax, **power}))
    asked = []
    button = QMessageBox.StandardButton
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a, **_k: (asked.append(a[2]), button.Yes if answer == "yes" else button.No)[1]
    )
    monkeypatch.setattr(tt.rt, "read_limits", lambda: (None, _values(45)[1]))
    tab = SimpleNamespace(_db=pc.db)
    assert tt.TunerTab._limits_agreed(tab, eng.session_id) is None and not asked  # it waits and says so
    monkeypatch.setattr(tt.rt, "read_limits", lambda: _values(45))
    assert tt.TunerTab._limits_agreed(tab, eng.session_id) is (answer == "yes")
    assert "STAPM 45 W instead of 88" in asked[0]
    monkeypatch.setattr(tt.rt, "read_limits", lambda: _values(88))
    assert tt.TunerTab._limits_agreed(tab, eng.session_id) is None and len(asked) == 1


def test_limits_the_user_agreed_to_are_set(pc, monkeypatch):  # noqa: F811
    eng, calls = _paused(pc, monkeypatch, _values(88), _values(45))
    eng.limits_approved = True
    eng.resume(eng.session_id)
    assert eng._notice_sleep() and len(calls) == 1


def test_values_applied_during_a_pause_do_not_end_the_protection(pc):  # noqa: F811
    eng = pc.engine()
    eng.start()
    assert eng._apply_co_isolation(0, -10)
    pc.smu.live = dict.fromkeys(pc.smu.live, -12)
    CoresBefore().end(pc.smu.live)  # Apply All on the Curve Optimizer tab
    eng.pause()
    eng.resume(eng.session_id)
    assert eng._apply_co_isolation(1, -30)
    assert "core 1 at -30" in pc.banner().text.text() and CoresBefore().load()["before"]["1"] == -12


def test_the_timed_re_apply_leaves_out_what_an_earlier_run_left(pc):  # noqa: F811
    pc.crash()
    eng = pc.engine()
    eng._config.cores_to_test = [0]
    eng.start()
    assert eng._apply_co_isolation(0, -10)
    lock = svc.acquire_tuner_lock()
    try:
        smu = Remembering(pc.smu.live, trust=True)
        assert CoReapplier(smu, 5).run_once() and smu.sent[0][0] == -10 and 1 not in smu.sent[0]
        pc.smu.fail = {0}
        eng.abort()  # not every core went back: the run is over, its values stay out too
        assert CoReapplier(smu, 5).run_once() and len(smu.sent) == 1
    finally:
        lock.unlock()


@pytest.mark.parametrize("now", [45, 88])
def test_a_sessions_own_limits_lowered_since_are_not_raised_either(pc, monkeypatch, now):  # noqa: F811
    eng, calls = _paused(pc, monkeypatch, _values(88), _values(now))
    eng._config.session_power_w, eng._config.session_fmax_mhz = [88, 88, 88], 5000
    record = eng._limits_before
    monkeypatch.setattr(record, "load", lambda: {"before": {}, "session": {"fmax_mhz": 5000.0, **_values(88)[1]}})
    monkeypatch.setattr(engine_mod.session_limits, "reapply_recorded", lambda *_a: (calls.append(1), (True, []))[1])
    assert eng._notice_sleep() is (now == 88) and len(calls) == (now == 88)


# --- dry run, full disk, several sessions ---------------------------------------------


def test_a_dry_run_session_keeps_the_record_of_a_crash(pc):  # noqa: F811
    pc.crash()
    live = dict(pc.smu.live)
    pc.smu.dry_run = True
    pc.smu.set_co_offset = lambda _c, _v: True
    eng = pc.engine()
    eng.start()
    assert eng._apply_co_isolation(0, -10)
    eng.abort()
    assert pc.smu.live == live and "core 1 at -30" in pc.banner().text.text()


def test_a_record_that_could_not_be_saved_is_not_made_later_from_tested_values(pc, monkeypatch):  # noqa: F811
    def full(_s, _rec):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(CoresBefore, "_save", full)
        eng = pc.engine()
        eng.start()
        assert eng._apply_co_isolation(0, -10)
    eng.pause()
    eng.resume(eng.session_id)
    assert eng._apply_co_isolation(0, -11) and CoresBefore().load() is None


def test_trust_mode_without_its_file_does_not_take_a_tested_core_for_stock(pc, limits):  # noqa: F811
    pc.crash()
    pc.smu.trust_writes = True
    pc.smu.recorded_co = lambda: None
    pc.smu.live = dict.fromkeys(pc.smu.live, 0)  # what the driver then says
    box = pc.banner()
    assert pc.shown and box.button.isHidden() and "cannot be read" in box.text.text()
    CoresBefore().begin(9, pc.smu, [0])
    assert -30 in CoresBefore().load()["wrote"]["1"]


def test_put_back_keeps_what_is_known_about_finished_cores(monkeypatch):
    record = _run(dict.fromkeys(range(4), -7), {0: -29, 1: -29})
    record.end(range(4), keep=True)
    live = {0: -29, 1: -29, 2: -7, 3: -7}
    smu = Remembering(live)
    smu.get_co_offsets = lambda cores: {c: live[c] for c in cores}
    smu.set_co_offset = lambda c, v: live.update({c: v}) or True
    record.begin(2, smu, [2, 3])
    record.writing(2, -30, -7)
    live[2] = -30
    assert record.put_back(smu, record.find(smu)) == [] and live[2] == -7
    _sleep(monkeypatch)
    smu.recorded = dict(live)
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0
    assert smu.sent == [dict.fromkeys(range(4), -7)]


def test_a_second_session_under_the_first_ones_limits_does_not_outlive_them(pc, monkeypatch):  # noqa: F811
    record = _run(dict.fromkeys(pc.smu.live, -7), dict.fromkeys(pc.smu.live, -29))
    record.end(pc.smu.live, keep=True)
    pc.smu.live = dict.fromkeys(pc.smu.live, -29)
    eng = pc.engine()
    eng.start()
    assert eng._apply_co_isolation(1, -33)
    eng._finalize_session({})
    pc.asleep = 1e9
    assert set(CoresBefore().settle(pc.smu).values()) == {-7}


def test_restore_good_does_not_make_limit_bound_values_permanent():
    from corecycler import panic

    record = _run({0: -7, 1: -7}, {0: -29, 1: -29})
    record.end([0, 1], keep=True)
    smu = MagicMock(set_co_offset=lambda _c, _v: True, dry_run=False)
    assert panic._apply_offsets({0: -29, 1: -12}, smu, None)[0]
    assert record.load()["finished"] == [0]


def test_after_a_sleep_a_new_session_also_resets_a_core_it_does_not_tune(pc):  # noqa: F811
    pc.smu.trust_writes = True
    eng = pc.crash()
    assert eng._apply_co(1, -31) and eng._apply_co(1, -32)
    pc.asleep = 600.0
    pc.smu.writes.clear()
    new = pc.engine()
    new._config.cores_to_test = [0]
    new.start()
    assert new._apply_co_isolation(0, -10)
    assert (1, STARTED_WITH) in pc.smu.writes and pc.smu.live[1] == STARTED_WITH


def test_a_run_after_a_sleep_keeps_its_own_record(pc):  # noqa: F811
    """Setting the cores of an earlier run back must not end the record of the new one."""
    eng = pc.crash()
    assert eng._apply_co(1, -31) and eng._apply_co(1, -32)
    pc.asleep = 600.0
    pc.smu.live = dict.fromkeys(pc.smu.live, 0)
    new = pc.engine()
    new._config.cores_to_test = [0]
    new.start()
    assert new._apply_co_isolation(0, -40)
    assert "core 0 at -40" in pc.banner().text.text()


def test_a_new_session_leaves_what_another_program_set_after_a_sleep(pc):  # noqa: F811
    pc.crash()
    pc.asleep = 600.0
    pc.smu.live = {**dict.fromkeys(pc.smu.live, 0), 1: -15}
    new = pc.engine()
    new._config.cores_to_test = [0]
    new.start()
    assert new._apply_co_isolation(0, -10) and pc.smu.live[1] == -15


def test_a_dry_run_between_two_pauses_hides_nothing(pc):  # noqa: F811
    eng = pc.crash()
    eng.pause()
    real = pc.smu.set_co_offset
    pc.smu.dry_run, pc.smu.set_co_offset = True, lambda _c, _v: True
    eng.resume(eng.session_id)
    eng.pause()
    pc.smu.dry_run, pc.smu.set_co_offset = False, real
    eng.abort()
    assert pc.smu.live[1] == eng.core_states[1].baseline_offset


@pytest.mark.parametrize("zensmu", [True, False])
def test_limit_bound_values_restored_after_panic_end_with_the_next_sleep(zensmu, monkeypatch):
    from corecycler import panic

    record = _run({0: -7, 1: -7}, {0: -29, 1: -29})
    record.end([0, 1], keep=True)
    zen = SimpleNamespace(available=lambda: zensmu, run_write=lambda _a: (True, "Done"))
    smu = MagicMock(
        set_co_offset=lambda _c, _v: True, dry_run=False, get_all_co_offsets=lambda _n: {0: -29, 1: -29}
    )
    panic._reset_co(zen, smu)
    assert panic._apply_offsets({0: -29, 1: -29}, smu, zen)[0]
    _sleep(monkeypatch)
    after = Remembering({0: -29, 1: -29})
    assert boot_profile.apply_co("resume", BOOT, lambda: after) == 0 and after.sent == [{0: 0, 1: 0}]


@pytest.mark.parametrize("own", [True, False])
@pytest.mark.parametrize("zensmu", [True, False])
def test_restore_after_panic_during_a_session_with_its_own_limits(pc, monkeypatch, own, zensmu):  # noqa: F811
    """Panic ends the run and its record; the restored values still end with the limits."""
    from corecycler import panic

    cfg = TunerConfig(cores_to_test=[0], **({"session_power_w": [54, 65, 80]} if own else {}))
    sid = tp.create_session(pc.db, cfg, "", "")
    done = CoreState(core_id=0, phase=TunerPhase.CONFIRMED, best_offset=-29, current_offset=-29)
    tp.save_core_state(pc.db, sid, done)
    plan = panic.plan_restore(pc.db)
    assert plan.offsets == {0: -29} and plan.bound == ({0} if own else set())
    zen = SimpleNamespace(run_write=lambda _a: (True, "Done"))
    smu = None if zensmu else MagicMock(set_co_offset=lambda _c, _v: True, dry_run=False)
    assert panic._apply_offsets(plan.offsets, smu, zen, plan.bound)[0]
    _sleep(monkeypatch)
    after = Remembering({0: -29})
    assert boot_profile.apply_co("resume", BOOT, lambda: after) == 0 and after.sent == [{0: 0 if own else -29}]


def test_values_restored_after_a_sleep_stay_until_the_next_one(monkeypatch):
    from corecycler import panic

    record = _run({0: -7, 1: -7}, {0: -29, 1: -29})
    record.end([0, 1], keep=True)
    _sleep(monkeypatch)
    smu = MagicMock(set_co_offset=lambda _c, _v: True, dry_run=False)
    assert panic._apply_offsets({0: -29, 1: -29}, smu, None, {0, 1})[0]
    after = Remembering({0: -29, 1: -29})
    assert record.earlier({0: -29, 1: -29}) == {} and record.settle(after) == {}
    monkeypatch.setattr(CoresBefore, "_asleep_s", lambda _s: 2e9)
    assert record.settle(after) == {0: -7, 1: -7}


def test_agreeing_to_higher_limits_does_not_cover_unreadable_ones(pc, monkeypatch):  # noqa: F811
    eng, calls = _paused(pc, monkeypatch, _values(88), (None, _values(45)[1]))
    eng.limits_approved = True
    assert not eng._notice_sleep() and calls == [] and "Fmax cannot be read" in eng.limits_note


def test_a_crashed_core_still_counts_after_a_sleep(monkeypatch):
    record = _run({0: -7}, {0: -30})
    _sleep(monkeypatch)
    assert record.pending() and not record.in_force()


# --- records -------------------------------------------------------------------------


def test_a_full_disk_leaves_no_outdated_values_for_after_sleep(tmp_path, monkeypatch):
    import corecycler.config.paths as paths
    from corecycler.smu.commands import CPUGeneration, get_commands
    from corecycler.smu.driver import RyzenSMU

    smu = RyzenSMU(get_commands(CPUGeneration.ZEN3_VERMEER), shadow_path=tmp_path / "co.json")
    smu.remember_co({0: -7, 1: -29})
    assert smu.recorded_co() == {0: -7, 1: -29}

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(paths, "atomic_write", full)
    smu.remember_co({0: -7, 1: -7})
    assert smu.recorded_co() is None


def test_applying_one_core_keeps_what_is_known_about_the_other(monkeypatch):
    record = _run({0: -7, 1: -7}, {0: -30, 1: -30})
    record.end([0, 1], keep=True)
    record.end([0])
    _sleep(monkeypatch)
    smu = Remembering({0: -20, 1: -30})
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0 and smu.sent == [{0: -20, 1: -7}]


def test_a_run_on_other_cores_keeps_what_is_known_about_finished_ones(monkeypatch):
    record = _run({0: -7, 1: -7}, {0: -30, 1: -30})
    record.end([0, 1], keep=True)
    record.begin(2, MagicMock(get_co_offsets=lambda cores: dict.fromkeys(cores, -30)), [0])
    record.writing(0, -31, -30)
    record.end([0])
    assert record.load()["finished"] == [1] and not record.in_force()
    _sleep(monkeypatch)
    smu = Remembering({0: -30, 1: -30})
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0 and smu.sent == [{0: -30, 1: -7}]


@pytest.mark.parametrize("crash", [False, True])
def test_finished_cores_tuned_again_go_back_to_the_values_before_the_first_session(crash, monkeypatch):
    """The first session's limits, and so the proof for its values, are gone after a sleep."""
    record = _run({0: -7, 1: -7}, {0: -29, 1: -29})
    record.end([0, 1], keep=True)
    record.begin(2, MagicMock(get_co_offsets=lambda cores: dict.fromkeys(cores, -29)), [0, 1])
    record.writing(1, -30, -29)
    live = {0: -29, 1: -30}
    if crash:
        assert record.find(MagicMock(get_co_offsets=lambda _c: live)).before == {1: -29}
    else:
        live[1] = -29
        record.end([0, 1], back=True)
        assert not record.in_force()
    _sleep(monkeypatch)
    smu = Remembering(live)
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0 and smu.sent == [{0: -7, 1: -7}]


def test_without_a_file_of_written_values_the_tested_core_is_still_set(monkeypatch):
    record = _run({0: 0, 1: -7}, {1: -29})
    _sleep(monkeypatch)
    smu = Remembering({})
    smu.recorded_co = lambda: None
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0
    assert smu.sent == [{0: -20, 1: -7}] and record.load() is None


def test_a_failed_save_forgets_no_other_core_and_not_in_another_program(tmp_path, monkeypatch):
    import corecycler.config.paths as paths
    from corecycler.smu.commands import CPUGeneration, get_commands
    from corecycler.smu.driver import RyzenSMU

    def driver(**kw):
        return RyzenSMU(get_commands(CPUGeneration.ZEN3_VERMEER), shadow_path=tmp_path / "co.json", **kw)

    smu, other = driver(), driver(trust_writes=True)
    smu._record_verified(dict.fromkeys(range(4), -10))
    assert other.shadow_offsets()[1] == -10
    real = paths.atomic_write

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(paths, "atomic_write", full)
    smu._record_verified({0: -11})
    assert smu.recorded_co() is None and other.shadow_offsets() == {}
    monkeypatch.setattr(paths, "atomic_write", real)
    smu._record_verified({0: -12})
    assert smu.recorded_co() == {0: -12, 1: -10, 2: -10, 3: -10}


@pytest.mark.parametrize("session", [[1], "x", 3])
def test_a_damaged_limits_record_writes_nothing(pc, limits, session):  # noqa: F811
    record = LimitsBefore("cpu")
    record._save({**record.load(), "session": session})
    pc.banner()
    assert record.put_back()[0] is False and limits.wrote == []
    record.remember(POWER)


# --- boxes and buttons -----------------------------------------------------------------


@pytest.mark.parametrize("dry", [False, True])
def test_values_applied_by_hand_are_the_users_own(dry, qapp_smu_tab):
    record = _run({0: -7, 1: -7}, {0: -30, 1: -30})
    qapp_smu_tab._smu.dry_run = dry
    qapp_smu_tab._apply_all_co()
    assert (record.load() is None) is not dry


def test_proven_values_restored_are_the_users_choice():
    from corecycler import panic

    record = _run({0: 0, 1: 0}, {0: -25, 1: -25})
    smu = MagicMock(set_co_offset=lambda _c, _v: True, dry_run=False)
    assert panic._apply_offsets({0: -25, 1: -25}, smu, None)[0] and record.load() is None


def test_nothing_goes_back_after_panic():
    from corecycler import panic

    record = _run({0: -7, 1: -7}, {0: -25})
    zen = SimpleNamespace(available=lambda: True, run_write=lambda _a: (True, "Done"))
    assert panic._reset_co(zen, None)[0] and record.load() is None


def test_put_back_in_a_dry_run_keeps_the_offer(pc):  # noqa: F811
    pc.crash()
    pc.smu.dry_run = True
    box = pc.banner()
    box.button.click()
    assert pc.smu.writes == [] and "Dry Run" in box.text.text() and not box.button.isHidden()


@pytest.fixture
def qapp_smu_tab(monkeypatch):
    from PySide6.QtWidgets import QApplication

    from corecycler.gui import access_dialog, smu_tab

    QApplication.instance() or QApplication([])
    monkeypatch.setattr(access_dialog, "ensure_access", lambda *_a, **_k: True)
    fake = SimpleNamespace(
        _smu=MagicMock(set_co_offsets=lambda _v: [], dry_run=False),
        _driver_or_warn=lambda: True,
        _tuner_active=False,
        _spinboxes={c: SimpleNamespace(value=lambda: -30) for c in (0, 1)},
        _confirm_co_write=lambda _t: True,
        _apply_all_btn=MagicMock(),
        _reset_btn=MagicMock(),
        _read_all_co=lambda: None,
        _profile_banner=MagicMock(),
        _sync_write_buttons=lambda: None,
    )
    fake._apply_all_co = lambda: smu_tab.SMUTab._apply_all_co(fake)
    return fake


@pytest.mark.parametrize(("now", "sent"), [(45, [40, 45, 45]), (None, None)])
def test_one_chosen_power_box_goes_with_the_limits_in_force_at_the_start(now, sent, monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox

    from corecycler.gui import tuner_tab as tt

    QApplication.instance() or QApplication([])
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **_k: warned.append(a[-1]))
    tab = tt.TunerTab(None, None, None)
    for spin in tab._session_power_spins:
        spin.show_current(88)
    tab._session_power_spins[0].setValue(40)
    read = SimpleNamespace(fmax_mhz=None, limits=(now,) * 3) if now else None
    monkeypatch.setattr(tt, "_read_current_limits", lambda: (read, None) if read else None)
    config = tab._config_to_start()
    if sent:
        assert config.session_power_w == sent and not warned
    else:
        assert config is None and tt.LIMIT_MISSING in warned[0]


def _real_driver(tmp_path, monkeypatch, chip):
    """The real driver in trust mode, on a stand-in chip that keeps its values over the sleep."""
    from corecycler.smu import driver as driver_mod
    from tests.test_smu_trust_writes import OK, STRIX_HALO

    monkeypatch.setattr(driver_mod, "_read_boot_id", lambda path=None: "boot-A")
    smu = driver_mod.RyzenSMU(
        STRIX_HALO, MagicMock(), dry_run=False, trust_writes=True, shadow_path=tmp_path / "co.json"
    )
    topo = MagicMock()
    topo.cores = {i: MagicMock(ccd=i // 8) for i in range(4)}
    monkeypatch.setattr(driver_mod, "encode_co_arg", lambda core, value, *_a, **_k: (core, value))
    smu._via_helper = lambda: False
    smu.check_writable = lambda: (True, "OK")
    smu.check_smn_readable = lambda: (False, "no SMN in tests")
    smu.set_topology(topo)

    def send(_cmd, args=((None, None),)):
        core, value = args[0]
        chip[core] = value
        return OK

    smu._send_command = smu._send_rsmu_command = send
    return smu


@pytest.mark.parametrize("same_process", [True, False])
def test_the_timed_re_apply_puts_earlier_values_back_without_the_file_of_written_ones(
    tmp_path, monkeypatch, same_process
):
    """A failed save (full disk) removes that file; a sleep need not reset the chip."""
    chip = {}
    smu = _real_driver(tmp_path, monkeypatch, chip)
    assert smu.set_co_offset(1, -7)
    record = _run({0: 0, 1: -7}, {1: -29})
    with monkeypatch.context() as m:
        m.setattr("corecycler.config.paths.atomic_write", MagicMock(side_effect=OSError("disk full")))
        assert smu.set_co_offset(1, -29)
    assert smu.recorded_co() is None and chip[1] == -29
    _sleep(monkeypatch)
    if not same_process:
        smu = _real_driver(tmp_path, monkeypatch, chip)
    assert CoReapplier(smu, 5).run_once()
    assert chip[1] == -7 and record.load() is None
    assert CoReapplier(smu, 5).run_once() and chip[1] == -7  # and it stays


def test_a_refused_earlier_value_is_kept_for_the_next_timed_re_apply(tmp_path, monkeypatch):
    chip = {}
    smu = _real_driver(tmp_path, monkeypatch, chip)
    smu._shadow = {1: -29}  # what the failed save left in this program only
    record = _run({1: -7}, {1: -29})
    _sleep(monkeypatch)
    good, smu.set_co_offset = smu.set_co_offset, lambda _c, _v: False
    assert not CoReapplier(smu, 5).run_once()
    assert chip == {} and record.load() is not None  # the run's value is not sent either
    smu.set_co_offset = good
    assert CoReapplier(smu, 5).run_once() and chip == {1: -7} and record.load() is None


def test_a_dry_run_leaves_the_record_for_the_timed_re_apply(tmp_path, monkeypatch):
    chip = {}
    smu = _real_driver(tmp_path, monkeypatch, chip)
    record = _run({1: -7}, {1: -29})
    _sleep(monkeypatch)
    smu.dry_run = True
    assert CoReapplier(smu, 5).run_once() and chip == {} and record.load() is not None


@pytest.mark.parametrize("first", ["timed", "resume"])
@pytest.mark.parametrize("helper", [True, False])
@pytest.mark.parametrize("refused", [{2}, {1, 2}])
def test_earlier_values_survive_a_refused_write_in_a_new_process(tmp_path, monkeypatch, first, helper, refused):
    """The first pass writes a new file of written values: a core it could not set must not count as 0 there."""
    from corecycler.smu.driver import SMUResponse

    chip = {1: -29, 2: -30}
    record = _run({1: -7, 2: -9}, {1: -29, 2: -30})
    _sleep(monkeypatch)
    smu = _real_driver(tmp_path, monkeypatch, chip)
    good = smu._send_command

    def refuse(cmd, args=((None, None),)):
        return SMUResponse(success=False, args=(0,) * 6, raw=b"") if args[0][0] in refused else good(cmd, args)

    def connect(smu, send):
        smu._send_command = smu._send_rsmu_command = send
        if helper:
            smu._via_helper = lambda: True
            smu._send_many = lambda reqs: [send(cmd, args) for _box, cmd, args in reqs]

    connect(smu, refuse)
    if first == "timed":
        assert not CoReapplier(smu, 5).run_once()
    else:
        assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 1
    assert record.load() is not None and chip[2] == -30
    smu = _real_driver(tmp_path, monkeypatch, chip)
    connect(smu, smu._send_command)
    assert CoReapplier(smu, 5).run_once()
    assert (chip[1], chip[2]) == (-7, -9) and record.load() is None
