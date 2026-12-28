"""Limits that cannot be read, or changed after a sleep, are never overwritten with higher ones."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from corecycler import service as svc
from corecycler.gui.widgets.leftover_cores import LeftoverCores
from corecycler.history.db import HistoryDB
from corecycler.tuner.session_limits import POWER, LimitsBefore, apply_power_limits, reapply_recorded
from tests.test_limits_before import ALL, SESSION, Pc


def watts(w, fmax=5000.0):
    return (fmax, dict.fromkeys(POWER, float(w)))


UNKNOWN = (None, {})


@pytest.fixture
def pc(tmp_path):
    pc = Pc(tmp_path)
    pc.now = watts(90)
    return pc


def written(pc):
    """The watts sent, one number per write."""
    return [int(next(a for a in c if a.isdigit())) for c in pc.calls if c[0] == "apu"]


def test_nothing_is_written_while_the_limits_cannot_be_read(pc):
    pc.session()
    pc.now = UNKNOWN
    ok, lines = pc.limits().put_back()
    assert not ok and pc.calls == [] and pc.path.exists()
    assert len(lines) == 2 and all("nothing was changed" in line for line in lines)
    pc.now = SESSION  # readable again
    assert pc.limits().put_back()[0] and written(pc) == [90]


@pytest.mark.parametrize("died", [True, False])
def test_nothing_is_written_when_the_sessions_own_values_are_unknown(pc, died):
    pc.limits().remember(ALL)
    if not died:  # they could not be read once they were set
        pc.now = UNKNOWN
        pc.limits().in_force()
    pc.now = watts(35)  # a quiet profile since
    assert not pc.limits().put_back()[0] and pc.calls == []


def test_one_unreadable_value_is_enough_to_leave_the_group(pc):
    pc.session()
    pc.now = (SESSION[0], {**SESSION[1], "fast_w": None})
    pc.limits().put_back()
    assert [c[0] for c in pc.calls] == ["pbo"]


def test_a_new_session_does_not_inherit_values_it_cannot_vouch_for(pc):
    pc.limits().remember(ALL)  # died before its own values were noted
    pc.now = watts(35)
    pc.session()
    assert pc.limits().put_back()[0] and written(pc) == []


@pytest.mark.parametrize(("woke_at", "expected"), [(35, [35]), (54, [54]), (120, [90])])
def test_after_a_sleep_the_lower_limits_count(pc, woke_at, expected):
    pc.session()
    pc.asleep, pc.now = 600.0, watts(woke_at)
    pc.session()
    pc.limits().put_back()
    assert written(pc) == expected


def test_a_sleep_that_kept_the_limits_changes_nothing(pc):
    pc.session()
    pc.asleep = 600.0
    pc.session()
    pc.limits().put_back()
    assert written(pc) == [90]


def test_a_retry_after_a_sleep_does_not_take_the_sessions_values_for_the_users(pc):
    pc.session()
    pc.asleep, pc.now = 600.0, watts(120)

    def half(_limits):
        pc.now = SESSION
        return False, ["refused"]

    for _ in range(2):
        reapply_recorded(dict.fromkeys(ALL, 1.0), pc.limits(), half, known={})
    pc.limits().put_back()
    assert written(pc) == [90]


def test_a_session_for_fmax_alone_does_not_bring_back_older_power_limits(pc):
    pc.session()
    pc.now = watts(35, SESSION[0])  # the user's own since the first session
    pc.limits().remember(["fmax_mhz"])
    pc.limits().in_force()
    pc.limits().put_back()
    assert written(pc) == []


@pytest.mark.parametrize(("limit", "extreme"), [(100, False), (101, True)])
def test_only_limits_above_100_w_use_the_password_program(pc, limit, extreme):
    from corecycler.power.zensmu import ZenSmu

    zen = ZenSmu(binary="/x")
    zen.run_write = lambda args, allow_extreme=False: pc.run_write(args, allow_extreme)
    assert apply_power_limits([45, 45, limit], zen)[0] and pc.extreme == [extreme]


# --- setting a session's limits again, and failing halfway ------------------------------


class Zen:
    def __init__(self, pc, refuse=(), partly=False):
        self.pc, self.refuse, self.partly = pc, refuse, partly

    def run_write(self, args, allow_extreme=False):
        self.pc.calls.append(args)
        self.pc.extreme.append(allow_extreme)
        fmax, power = self.pc.now
        value = float(next(a for a in args if a.isdigit()))
        if args[0] == "pbo":
            self.pc.now = (value, power)
        elif value not in self.refuse:
            self.pc.now = (fmax, dict.fromkeys(POWER, value))
        elif self.partly:
            self.pc.now = (fmax, {**power, "stapm_w": value})
        return value not in self.refuse, "refused"


def test_a_half_set_session_goes_back_and_says_so(pc):
    pc.now = watts(45, 4200.0)
    zen = Zen(pc, refuse=(120.0,), partly=True)
    limits = {"fmax_mhz": 5200.0, **dict.fromkeys(POWER, 120.0)}
    ok, lines = svc.reapply_limits(limits, zen=zen, read=lambda: pc.now)
    assert not ok and pc.now == watts(45, 4200.0)
    assert any("Re-applied Fmax 5200" in line for line in lines)
    assert any("Fmax 4200 MHz" in line and "back" in line.lower() for line in lines)
    assert "Power limits could not be re-applied" in lines[-1]
    assert pc.extreme == [False, True, False, False]  # taking them back asks for nothing


def test_a_half_set_session_over_an_unknown_or_high_limit_says_what_stays(pc):
    pc.now = (None, dict.fromkeys(POWER, 110.0))
    zen = Zen(pc, refuse=(120.0,), partly=True)
    limits = {"fmax_mhz": 5200.0, **dict.fromkeys(POWER, 120.0)}
    ok, lines = svc.reapply_limits(limits, zen=zen, read=lambda: pc.now)
    assert not ok and len(pc.calls) == 2
    assert sum("stay" in line for line in lines) == 2


# --- the bar over the pages ---------------------------------------------------------------


@pytest.fixture
def bar(pc, monkeypatch):
    QApplication.instance() or QApplication([])
    from corecycler.tuner import retest

    monkeypatch.setattr(retest, "read_limits", lambda: pc.now)
    monkeypatch.setattr(LimitsBefore, "_boot_id", lambda _s: pc.boot)
    monkeypatch.setattr(LimitsBefore, "_asleep_s", lambda _s: pc.asleep)
    monkeypatch.setattr(LimitsBefore, "_write", lambda s, want, ask: _write(pc, want))
    db = HistoryDB(":memory:")
    yield lambda: LeftoverCores(db, None)
    db.close()


def _write(pc, want):
    pc.calls.append(want)
    if pc.answer[0]:
        fmax, power = pc.now
        pc.now = (want.get("fmax_mhz", fmax), {**power, **{k: v for k, v in want.items() if k in POWER}})
    return pc.answer


def _left(pc, owner):
    LimitsBefore(owner).remember(ALL)
    pc.now = SESSION
    LimitsBefore(owner).in_force()


@pytest.mark.parametrize("owner", ["cpu", "igpu"])
def test_limits_a_stopped_run_left_are_shown_with_a_button(pc, bar, owner):
    _left(pc, owner)
    LimitsBefore(owner).igpu_left(True)
    box = bar()
    box.refresh()
    assert not box.isHidden() and "90/90/90 W" in box.text.text() and not box.button.isHidden()
    assert pc.calls == []
    pc.answer = (False, "refused")
    box.button.click()
    assert "refused" in box.text.text() and not box.button.isHidden()
    pc.answer = (True, "Done")
    box.button.click()
    assert pc.now == watts(90) and "Back to the values" in box.text.text()
    box.refresh()
    assert box.isHidden()


def test_no_bar_for_the_users_own_limits_or_an_igpu_still_undervolted(pc, bar):
    _left(pc, "cpu")
    pc.now = watts(35)
    box = bar()
    box.refresh()
    assert box.isHidden()
    _left(pc, "igpu")
    LimitsBefore("igpu").igpu_left(False)
    pc.now = SESSION
    LimitsBefore("cpu").drop()
    box.refresh()
    assert box.isHidden()


def test_limits_that_cannot_be_checked_are_said_without_a_button(pc, bar):
    _left(pc, "cpu")
    pc.now = UNKNOWN
    box = bar()
    box.refresh()
    assert not box.isHidden() and box.button.isHidden() and "cannot be read" in box.text.text()


def test_limits_changed_between_the_look_and_the_press_stay(pc, bar):
    _left(pc, "cpu")
    box = bar()
    box.refresh()
    pc.now = watts(35)
    box.button.click()
    assert pc.calls == [] and "changed since" in box.text.text()


def test_the_page_says_what_became_of_the_limits():
    from tests.test_unified_settings import _tuner_tab

    QApplication.instance() or QApplication([])
    tab = _tuner_tab()
    tab._engine = SimpleNamespace(limits_note="The session's limits stay set.", status="completed")
    assert tab._show_limits_note() and tab._limits_note.text() == "The session's limits stay set."
    assert not tab._limits_note.isHidden()
    tab._engine.status = "running"
    assert tab._show_limits_note() == "" and tab._limits_note.isHidden()


@pytest.mark.parametrize("ended", ["finished", "refused"])
def test_the_engine_keeps_the_note_for_the_page(ended, topo_single_ccd, mock_backend, monkeypatch):
    from tests.test_tuner_retest_engine import make_engine

    db = HistoryDB(":memory:")
    eng = make_engine(db, topo_single_ccd, mock_backend)
    logged = []
    eng.log_message.connect(logged.append)
    monkeypatch.setattr(eng._limits_before, "text", lambda: "Fmax 5000 MHz")
    monkeypatch.setattr(eng._limits_before, "put_back", lambda **_k: (False, ["refused"]))
    if ended == "finished":
        assert eng._keep_limits() and "Fmax 5000 MHz" in eng.limits_note
    else:
        eng._write_limits_back()
        assert eng.limits_note == "refused"
    assert logged == [eng.limits_note]
    db.close()
