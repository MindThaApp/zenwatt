"""The limits from before a tuning session: kept, put back, or said to stay."""

from __future__ import annotations

import json
import subprocess

import pytest

from corecycler import service
from corecycler.access import leftovers
from corecycler.tuner.session_limits import POWER, LimitsBefore, reapply_recorded

ALL = ("fmax_mhz", *POWER)
BEFORE = (5000.0, {"stapm_w": 54.0, "slow_w": 60.0, "fast_w": 65.0})
SESSION = (4500.0, {"stapm_w": 40.0, "slow_w": 45.0, "fast_w": 50.0})


class Pc:
    def __init__(self, tmp_path):
        self.path, self.boot, self.now = tmp_path / "limits.json", "boot-1", BEFORE
        self.calls: list[list[str]] = []
        self.answer = (True, "Done")
        self.extreme: list[bool] = []
        self.asleep = 0.0

    def run_write(self, args, allow_extreme=False):
        self.calls.append(args)
        self.extreme.append(allow_extreme)
        return self.answer

    def limits(self, owner="cpu"):
        fakes = {"read": lambda: self.now, "boot": lambda: self.boot, "asleep": lambda: self.asleep}
        return LimitsBefore(owner, self.path, zen=self, **fakes)

    def session(self, *keys):
        """A session that set its limits; the record is what a new process would find."""
        self.limits().remember(keys or ALL)
        self.now = SESSION
        self.limits().in_force()


@pytest.fixture
def pc(tmp_path):
    return Pc(tmp_path)


def test_both_go_back_and_the_record_goes(pc):
    pc.session()
    ok, lines = pc.limits().put_back()
    assert ok and len(lines) == 2
    assert pc.calls[0] == ["pbo", "set", "--fmax", "5000"]
    assert pc.calls[1][:2] == ["apu", "set"] and [a for a in pc.calls[1] if a.isdigit()] == ["54", "60", "65"]
    assert pc.extreme == [False, False] and not pc.path.exists()
    assert pc.limits().put_back() == (True, [])


def test_only_what_the_session_set_is_touched(pc):
    pc.session(*POWER)
    pc.limits().put_back()
    assert [c[0] for c in pc.calls] == ["apu"]


def test_a_restart_already_reset_them(pc):
    pc.session()
    pc.boot = "boot-2"
    assert pc.limits().put_back() == (True, []) and pc.calls == []


def test_a_change_made_since_is_left_alone(pc):
    pc.session()
    pc.now = (4500.0, {"stapm_w": 30.0, "slow_w": 45.0, "fast_w": 50.0})
    ok, lines = pc.limits().put_back()
    assert ok and [c[0] for c in pc.calls] == ["pbo"]
    assert any("changed since" in line for line in lines)


def test_a_refused_write_says_so_and_is_tried_again(pc):
    pc.session()
    pc.answer = (False, "refused")
    ok, lines = pc.limits().put_back()
    assert not ok and all("may still be set" in line and "refused" in line for line in lines)
    assert pc.path.exists()
    pc.answer = (True, "Done")
    assert pc.limits().put_back()[0] and not pc.path.exists()


def test_unknown_earlier_values_are_said_to_stay(pc):
    pc.now = (None, {})
    pc.session()
    ok, lines = pc.limits().put_back()
    assert ok and pc.calls == [] and all("could not be read" in line for line in lines)


def test_only_limits_over_100_w_ask_for_the_password(pc):
    pc.now = (5000.0, {"stapm_w": 120.0, "slow_w": 130.0, "fast_w": 140.0})
    pc.session(*POWER)
    ok, lines = pc.limits().put_back(ask=False)
    assert not ok and pc.calls == [] and "password" in lines[0] and pc.path.exists()
    assert pc.limits().put_back()[0] and pc.extreme == [True]


def test_half_put_back_does_not_blame_the_user_later(pc):
    pc.session()
    pc.answer = (False, "busy")
    pc.limits().put_back()
    pc.now = (5000.0, SESSION[1])  # Fmax is back, the power limits are not
    pc.answer = (True, "Done")
    ok, lines = pc.limits().put_back()
    assert ok and len(lines) == 1 and "changed since" not in lines[0]


def test_what_the_user_set_after_a_session_becomes_the_value_to_go_back_to(pc):
    pc.session()
    pc.now = (4500.0, {"stapm_w": 35.0, "slow_w": 35.0, "fast_w": 35.0})
    pc.session()
    before = json.loads(pc.path.read_text())["before"]
    assert (before["fmax_mhz"], before["stapm_w"]) == (5000.0, 35.0)


DEFAULTS = (5750.0, {"stapm_w": 88.0, "slow_w": 92.0, "fast_w": 95.0})


def test_a_sleep_is_not_the_users_change(pc):
    pc.session()
    pc.asleep, pc.now = 600.0, DEFAULTS
    pc.session()
    assert pc.limits().put_back()[0]
    assert "5000" in pc.calls[0] and "54" in pc.calls[1]


def test_limits_the_session_did_not_choose_are_not_replaced_after_a_sleep(pc):
    pc.now = DEFAULTS  # the sleep reset them; the session recorded the user's own at its start

    def reapply(_limits):
        pc.now = BEFORE
        return True, []

    limits = {"fmax_mhz": 5000.0, **BEFORE[1]}
    assert reapply_recorded(limits, pc.limits(), reapply, known=limits)[0]
    assert pc.limits().put_back() == (True, []) and pc.calls == []


def test_cpu_and_igpu_sessions_keep_their_own_record():
    assert LimitsBefore("cpu").path != LimitsBefore("igpu").path


def test_a_session_over_100_w_can_be_set_again():
    zen = Pc.__new__(Pc)
    zen.calls, zen.extreme, zen.answer = [], [], (True, "Done")
    seen = [(None, {}), (None, {"stapm_w": 120.0, "slow_w": 130.0, "fast_w": 140.0})]
    limits = {"stapm_w": 120.0, "slow_w": 130.0, "fast_w": 140.0}
    assert service.reapply_limits(limits, zen=zen, read=lambda: seen.pop(0))[0] and zen.extreme == [True]


def test_limits_set_again_after_a_restart_remember_what_the_restart_gave(pc):
    def reapply(_limits):
        pc.now = SESSION
        return True, []

    limits = {"fmax_mhz": 4500.0, "stapm_w": 40.0, "slow_w": 45.0, "fast_w": 50.0}
    # The background service sets them, then the session it resumes does so again.
    for _ in range(2):
        assert reapply_recorded(limits, pc.limits(), reapply)[0]
    assert pc.limits().put_back()[0]
    assert "5000" in pc.calls[0] and "54" in pc.calls[1]


def test_a_second_session_keeps_the_users_own_values(pc):
    pc.session()
    pc.session()
    assert json.loads(pc.path.read_text())["before"]["fmax_mhz"] == 5000.0


@pytest.mark.parametrize("text", ["", "[]", "{", '{"before": 3}'])
def test_a_damaged_record_changes_nothing(pc, text):
    pc.path.write_text(text)
    assert pc.limits().put_back() == (True, []) and pc.calls == []


def _systemctl(*enabled):
    def run(argv, **_kw):
        assert argv[:2] == ["systemctl", "is-enabled"]
        return subprocess.CompletedProcess(argv, 0, stdout="enabled\n" if argv[2] in enabled else "disabled\n")

    return run


def test_leftovers_name_only_what_is_there():
    assert leftovers.lines(_systemctl(), lambda _n: None) == [leftovers.LIVE]
    others = ("lactd.service", "coolercontrold.service")
    text = "\n".join(leftovers.lines(_systemctl(*leftovers.ZENSMU_UNITS, *others), lambda n: n))
    assert "sudo systemctl disable zensmu-apply.service zensmu-enforce.service" in text
    assert "LACT" in text and "CoolerControl" in text and "power mode" in text


def test_leftovers_without_systemd():
    def run(*_a, **_kw):
        raise FileNotFoundError

    assert leftovers.lines(run, lambda _n: None) == [leftovers.LIVE]
