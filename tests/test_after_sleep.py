"""Waking up keeps what was chosen last, not what the startup profile says."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from corecycler import service as svc
from corecycler.power import boot_profile
from corecycler.power.boot_profile import BootProfileStatus
from corecycler.tuner.cores_before import CoresBefore

BOOT = BootProfileStatus("Daily", "/x.toml", 4000, None, None, False, {0: -20, 1: -15})


class Capper:
    def __init__(self, ceiling):
        self.ceiling, self.set = ceiling, []

    def ceiling_khz(self):
        return self.ceiling

    def set_ceiling(self, khz):
        self.set.append(khz)

    def core_set(self):
        return {}

    held_set = core_limits = core_set


@pytest.fixture(autouse=True)
def no_guard(monkeypatch):
    monkeypatch.setattr(boot_profile, "co_guard_tripped", lambda: False)
    monkeypatch.setattr(boot_profile, "zensmu_guard_tripped", lambda: False)
    monkeypatch.setattr("corecycler.engine.freq_cap.recorded_earlier_boot", lambda _c: False)
    monkeypatch.setattr("corecycler.power.core_limits.current", lambda _c: {})


@pytest.mark.parametrize(("ceiling", "sent"), [(5_100_000, [5_100_000]), (None, [])])
def test_the_clock_limit_after_sleep_is_the_one_from_before(ceiling, sent):
    capper = Capper(ceiling)
    assert boot_profile._apply_clock("resume", BOOT, capper) == 0
    assert capper.set == sent


def test_the_clock_limit_at_boot_is_the_startup_profiles():
    capper = Capper(None)
    boot_profile._apply_clock("apply", BOOT, capper)
    assert capper.set == [4_000_000]


def _smu(recorded, trust=False):
    smu = MagicMock(trust_writes=trust)
    smu.recorded_co.return_value = recorded
    smu.set_co_offsets.return_value = []
    return smu


@pytest.mark.parametrize("trust", [False, True])
@pytest.mark.parametrize(
    ("recorded", "sent"),
    [({0: -5, 1: 0, 2: -8}, {0: -5, 2: -8}), ({0: 0, 1: 0}, None), ({}, None)],
)
def test_the_core_values_after_sleep_are_the_ones_from_before(trust, recorded, sent):
    smu = _smu(recorded, trust)
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0
    assert [c.args[0] for c in smu.set_co_offsets.call_args_list] == ([sent] if sent else [])


def test_without_a_record_the_startup_values_are_sent():
    smu = _smu(None)
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0
    smu.set_co_offsets.assert_called_once_with({0: -20, 1: -15})


def _crashed_run(record, wrote, monkeypatch):
    record.begin(1, MagicMock(get_co_offsets=lambda cores: {c: {0: -20, 1: -15}[c] for c in cores}), [0, 1])
    for core, value in wrote.items():
        record.writing(core, value, {0: -20, 1: -15}[core])
    monkeypatch.setattr(CoresBefore, "_asleep_s", lambda _s: 1e9)


class Remembering:
    """The driver's own record of the last written values, and what is sent."""

    def __init__(self, recorded, trust=False):
        self.recorded, self.trust_writes, self.sent = dict(recorded), trust, []

    def recorded_co(self):
        return dict(self.recorded)

    def co_unknown(self):
        return False

    shadow_offsets = recorded_co

    def remember_co(self, offsets, written=()):
        self.recorded = dict(offsets)

    def set_co_offsets(self, values):
        self.sent.append(dict(values))
        return []

    def reapply_shadow(self, skip=()):
        self.sent.append({c: v for c, v in self.recorded.items() if c not in skip})
        return True


@pytest.mark.parametrize("trust", [False, True])
@pytest.mark.parametrize(
    ("recorded", "sent"),
    [
        ({0: -20, 1: -40}, {0: -20, 1: -15}),  # what the crashed run left on core 1 is not sent
        ({0: -3, 1: -40}, {0: -3, 1: -15}),  # also when another core was changed since
        ({0: -3, 1: -3}, {0: -3, 1: -3}),  # chosen after the crash
    ],
)
def test_values_of_a_run_that_crashed_are_not_sent_again(trust, recorded, sent, monkeypatch):
    _crashed_run(CoresBefore(), {1: -40}, monkeypatch)
    smu = Remembering(recorded, trust)
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0
    assert smu.sent == [sent] and smu.recorded == sent


def test_nothing_is_sent_while_a_run_holds_the_cores(monkeypatch):
    from corecycler.smu.reapply import CoReapplier

    _crashed_run(CoresBefore(), {1: -40}, monkeypatch)
    monkeypatch.setattr(boot_profile, "RESUME_LOCK_WAIT_MS", 0)
    lock = svc.acquire_tuner_lock()
    try:
        smu = Remembering({0: -20, 1: -40})
        assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0
        assert CoReapplier(smu, 5).run_once() and smu.sent == []
    finally:
        lock.unlock()


def _finished_run(monkeypatch):
    record = CoresBefore()
    record.begin(1, MagicMock(get_co_offsets=lambda cores: dict.fromkeys(cores, -7)), [0, 1])
    for core in (0, 1):
        record.writing(core, -30, -7)
    record.end([0, 1], keep=True)
    assert not record.in_force() and record.find(MagicMock()) is None


def test_values_proven_under_a_sessions_own_limits_do_not_outlive_them(monkeypatch):
    _finished_run(monkeypatch)
    monkeypatch.setattr(CoresBefore, "_asleep_s", lambda _s: 1e9)
    smu = Remembering({0: -30, 1: -30})
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0 and smu.sent == [{0: -7, 1: -7}]


def test_the_same_values_applied_from_a_profile_are_kept(monkeypatch):
    _finished_run(monkeypatch)
    CoresBefore().end([0, 1])  # what applying a profile does
    monkeypatch.setattr(CoresBefore, "_asleep_s", lambda _s: 1e9)
    smu = Remembering({0: -30, 1: -30})
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0 and smu.sent == [{0: -30, 1: -30}]


def test_the_driver_records_verified_writes_without_trust_mode(tmp_path, monkeypatch):
    from corecycler.smu.commands import CPUGeneration, get_commands
    from corecycler.smu.driver import RyzenSMU

    path = tmp_path / "co.json"
    cmds = get_commands(CPUGeneration.ZEN3_VERMEER)

    def driver():
        smu = RyzenSMU(cmds, shadow_path=path)
        smu.check_writable = lambda: (True, "")
        smu._via_helper = lambda: False
        smu._send_command = lambda *_a: MagicMock(success=True)
        return smu

    first = driver()
    assert first.recorded_co() is None
    first.get_co_offset = lambda _c: -9
    assert first.set_co_offset(0, -9) and not first.set_co_offset(1, -30)  # core 1 reads back -9: not taken
    second = driver()
    second.get_co_offset = lambda _c: -4
    assert second.set_co_offset(2, -4)
    assert first.recorded_co() == second.recorded_co() == {0: -9, 2: -4}
    assert not first.co_from_before_sleep()
    with monkeypatch.context() as asleep:
        asleep.setattr("corecycler.engine.execution._suspended_seconds", lambda: 1e9)
        assert first.co_from_before_sleep()
        assert second.set_co_offset(2, -4) and first.co_from_before_sleep()  # core 0 is still from before
        assert first.set_co_offset(0, -9) and first.recorded_co() == {0: -9, 2: -4}
        second._trust_writes = True
        assert second.reapply_shadow() and not first.co_from_before_sleep()
    with monkeypatch.context() as asleep:  # another sleep
        asleep.setattr("corecycler.engine.execution._suspended_seconds", lambda: 2e9)
        first.remember_co({0: -9, 2: -4})
        assert first.co_from_before_sleep()  # nothing was sent
        first.remember_co({0: -9, 2: -4}, [0, 2])  # another program just set them
        assert not second.co_from_before_sleep()
    path.write_text(json.dumps({"boot_id": "earlier", "offsets": {"0": -9}}))
    assert first.recorded_co() is None


def test_the_periodic_re_apply_does_not_send_a_crashed_runs_values_after_sleep(monkeypatch):
    from corecycler.smu.reapply import CoReapplier

    _crashed_run(CoresBefore(), {1: -40}, monkeypatch)
    smu = Remembering({0: -20, 1: -40}, trust=True)
    assert CoReapplier(smu, 5).run_once() and smu.sent == [{0: -20, 1: -15}]
    assert CoReapplier(smu, 5).run_once() and smu.sent[1] == smu.sent[0]


def test_use_at_boot_says_what_only_apply_sets(tmp_path):
    from corecycler.gui.zensmu_tab import _not_at_boot_text
    from corecycler.power.zenwatt_profile import Extras, sidecar_path

    toml = tmp_path / "p.toml"
    sidecar_path(toml).write_text('{"cores": "smt_off"}')
    text = _not_at_boot_text(toml, Extras(None, None, os_power_mode="balanced"))
    assert "OS power mode Balanced and Cores SMT off" in text and "Not set at boot" in text
    sidecar_path(toml).write_text('{"cores": "all"}')
    assert _not_at_boot_text(toml, Extras(None, None)) == ""


def test_values_set_before_a_sleep_are_not_called_current(tmp_path, monkeypatch):
    import corecycler.gui.zensmu_tab as zt

    asleep = [0.0]
    monkeypatch.setattr(zt, "_remembered_path", lambda: tmp_path / "set.json")
    monkeypatch.setattr(zt, "_suspended_seconds", lambda: asleep[0])
    zt._remember("apu", {"stapm_time": 300, "slow_time": 5})
    assert zt._before_sleep("apu") == set()
    asleep[0] = 600.0
    zt._remember("apu", {"slow_time": 6})
    assert zt._before_sleep("apu") == {"stapm_time"}


@pytest.mark.parametrize(
    ("units", "co", "named"),
    [(False, False, []), (True, False, ["clock"]), (True, True, ["clock", "Curve"])],
)
def test_the_boot_text_promises_only_what_this_profile_brings_back(units, co, named):
    from corecycler.gui.zensmu_tab import _after_sleep_text

    text = _after_sleep_text(units, co)
    assert [w for w in ("clock", "Curve") if w in text] == named


def test_the_driver_knows_values_that_nobody_can_tell(tmp_path):
    """After a rollback on a chip that cannot be read: not the old values, and not stock either."""
    from corecycler.smu import driver as drv
    from corecycler.smu.commands import CPUGeneration, get_commands

    path = tmp_path / "home" / "co.json"
    smu = drv.RyzenSMU(get_commands(CPUGeneration.ZEN3_VERMEER), shadow_path=path, trust_writes=True)
    assert not smu.co_unknown()
    smu.remember_co({0: -9})
    assert drv.mark_co_unknown(path) and smu.co_unknown()
    assert smu.recorded_co() is None and smu.shadow_offsets() == {}
    smu.remember_co({1: -4})
    assert smu.recorded_co() == {1: -4} and not smu.co_unknown()
    assert drv.mark_co_unknown(path)
    smu._known_core_ids = [0, 1]
    smu.is_available = lambda *_a: True
    smu._shadow = {}
    smu._shadow_mtime = drv._mtime(path)
    smu._shadow[1] = -4
    smu._save_shadow([1])
    assert smu.recorded_co() == {1: -4} and smu.co_unknown()  # core 0 can hold anything
    smu._shadow[0] = -2
    smu._save_shadow([0])
    assert not smu.co_unknown()
    path.write_text(json.dumps({"boot_id": "earlier", "unknown": True}))
    assert not smu.co_unknown()  # a restart put them at 0
    path.unlink()
    assert drv.clear_shadow_file(path) and smu.recorded_co() == {}


def test_a_failed_save_leaves_nothing_old_in_memory(tmp_path, monkeypatch):
    from corecycler.smu import driver as drv
    from corecycler.smu.commands import CPUGeneration, get_commands

    smu = drv.RyzenSMU(get_commands(CPUGeneration.ZEN3_VERMEER), shadow_path=tmp_path / "co.json", trust_writes=True)

    def full(*_a):
        raise OSError(28, "full")

    monkeypatch.setattr("corecycler.config.paths.atomic_write", full)
    smu.remember_co({0: -25})
    assert smu.shadow_offsets() == {0: -25}
    smu.forget_values()
    assert smu.shadow_offsets() == {}
