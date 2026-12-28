"""Core values a tuning run left behind: noticed, and put back only on request."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from corecycler import service as svc
from corecycler.gui.widgets.leftover_cores import LeftoverCores
from corecycler.history.db import HistoryDB
from corecycler.tuner import persistence as tp
from corecycler.tuner.cores_before import CoresBefore
from tests.test_tuner_retest_engine import make_engine

STARTED_WITH = -7


class Smu:
    """Core offsets that stay when the program that wrote them dies."""

    def __init__(self, cores):
        self.trust_writes = self.dry_run = False
        self.live = dict.fromkeys(cores, STARTED_WITH)
        self.fail: set[int] = set()
        self.commands = SimpleNamespace(co_range=(-60, 30))
        self.last_error = "refused"
        self.writes: list[tuple[int, int]] = []

    def set_co_offset(self, core, value):
        self.writes.append((core, value))
        if core in self.fail:
            return False
        self.live[core] = value
        return True

    def get_co_offsets(self, cores):
        return {c: self.live[c] for c in cores}

    def get_co_offset(self, core):
        return self.live[core]

    def recorded_co(self):
        return dict(self.live)

    def co_unknown(self):
        return False

    def remember_co(self, offsets, written=()):
        self.live = dict(offsets)


class Pc:
    def __init__(self, db, topo, backend, monkeypatch):
        self.db, self.topo, self.backend = db, topo, backend
        self.boot, self.asleep = "boot-1", 0.0
        monkeypatch.setattr(CoresBefore, "_boot_id", lambda _s: self.boot)
        monkeypatch.setattr(CoresBefore, "_asleep_s", lambda _s: self.asleep)
        self.smu = Smu(topo.cores)

    def engine(self):
        eng = make_engine(self.db, self.topo, self.backend)
        eng._smu = self.smu
        eng._run_next = lambda: None
        return eng

    def crash(self, value=-30):
        """Killed while core 1 is under test; every other core is at its baseline."""
        eng = self.engine()
        eng.start()
        assert eng._apply_co_isolation(1, value)
        self.smu.writes.clear()
        return eng

    def banner(self):
        self.box = LeftoverCores(self.db, self.smu)
        self.box.refresh()
        return self.box

    @property
    def shown(self):
        return not self.box.isHidden()


@pytest.fixture
def pc(topo_single_ccd, mock_backend, monkeypatch):
    QApplication.instance() or QApplication([])
    db = HistoryDB(":memory:")
    yield Pc(db, topo_single_ccd, mock_backend, monkeypatch)
    db.close()


def test_a_crash_is_said_and_nothing_is_written_until_the_button_is_pressed(pc):
    pc.crash()
    box = pc.banner()
    assert pc.shown and "core 1 at -30" in box.text.text() and pc.smu.writes == []
    assert not box.button.isHidden() and box.button.isEnabled()
    box.button.click()
    assert set(pc.smu.live.values()) == {STARTED_WITH}
    assert not box.isVisible() or "put back" in box.text.text().lower()
    box.refresh()
    pc.smu.writes.clear()
    assert CoresBefore().load() is None and pc.smu.writes == []


@pytest.mark.parametrize("what", ["restart", "sleep", "user"])
def test_nothing_is_offered_when_the_values_are_no_longer_the_runs(pc, what):
    pc.crash()
    if what == "restart":
        pc.boot = "boot-2"
    elif what == "sleep":
        pc.asleep = 600.0
        pc.smu.live = dict.fromkeys(pc.smu.live, 0)
    else:
        pc.smu.live = dict.fromkeys(pc.smu.live, -15)
    pc.banner()
    assert not pc.shown and pc.smu.writes == []


@pytest.mark.parametrize("what", ["sleep", "user"])
def test_a_change_after_the_notice_is_noticed_at_the_press(pc, what):
    pc.crash()
    box = pc.banner()
    if what == "sleep":
        pc.asleep = 600.0
        pc.smu.live = dict.fromkeys(pc.smu.live, 0)
    else:
        pc.smu.live = dict.fromkeys(pc.smu.live, -5)
    box.button.click()
    assert pc.smu.writes == [] and box.button.isHidden() and "changed" in box.text.text()


@pytest.mark.parametrize("end", ["abort", "complete"])
def test_a_run_that_ended_itself_leaves_no_notice(pc, end):
    eng = pc.crash()
    if end == "abort":
        eng.abort()
    else:
        eng._finalize_session({})
    pc.banner()
    assert CoresBefore().load() is None and not pc.shown


def test_a_run_that_could_not_put_a_core_back_still_says_so(pc):
    eng = pc.crash()
    pc.smu.fail = {1}
    eng.abort()
    box = pc.banner()
    assert pc.shown and "core 1 at -30" in box.text.text()


def test_a_run_paused_by_a_refused_write_and_then_closed_is_noticed(pc):
    eng = pc.engine()
    eng.start()
    assert eng._apply_co_isolation(1, -20)
    pc.smu.fail = {2}
    eng._core_states[2].best_offset = -25
    assert not eng._apply_co_isolation(2, -30)
    pc.smu.fail = set()
    box = pc.banner()
    assert eng.status == "paused" and pc.shown
    box.button.click()
    assert set(pc.smu.live.values()) == {STARTED_WITH}


def test_a_refused_write_keeps_the_offer(pc):
    pc.crash()
    box = pc.banner()
    pc.smu.fail = {1}
    box.button.click()
    assert pc.shown and not box.button.isHidden() and "core 1" in box.text.text()
    assert pc.smu.live[0] == STARTED_WITH and pc.smu.live[1] == -30
    pc.smu.fail = set()
    box.refresh()
    box.button.click()
    assert set(pc.smu.live.values()) == {STARTED_WITH}


def test_resuming_after_a_crash_keeps_the_values_from_before_the_first_run(pc):
    sid = pc.crash().session_id
    again = pc.engine()
    again.resume(sid)
    assert again._apply_co_isolation(2, -25)
    assert set(CoresBefore().load()["before"].values()) == {STARTED_WITH}


def test_a_run_after_the_users_own_change_keeps_that_change(pc):
    sid = pc.crash().session_id
    pc.smu.live = dict.fromkeys(pc.smu.live, -12)
    again = pc.engine()
    again.resume(sid)
    assert again._apply_co_isolation(2, -25)
    assert set(CoresBefore().load()["before"].values()) == {-12}


def test_a_core_the_next_run_does_not_touch_is_not_forgotten(pc):
    pc.crash()
    eng = pc.engine()
    eng._config.cores_to_test = [0]
    eng.start()
    assert eng._apply_co_isolation(0, -20)
    eng.abort()
    box = pc.banner()
    assert pc.shown and "core 1 at -30" in box.text.text()


def test_values_that_cannot_be_read_offer_no_button(pc):
    pc.crash()
    pc.smu.live[1] = None
    box = pc.banner()
    assert pc.shown and box.button.isHidden() and "Restart the PC" in box.text.text()


def test_a_running_tuner_or_test_is_left_alone(pc):
    pc.crash()
    held = svc.acquire_tuner_lock()
    try:
        pc.banner()
        assert not pc.shown
    finally:
        held.unlock()
    box = pc.banner()
    box.set_busy(True)
    assert not box.button.isEnabled() and box.button.toolTip()


def test_a_sleep_during_the_run_does_not_end_the_notice(pc):
    eng = pc.crash()
    pc.asleep = 600.0
    eng._sleep = type("S", (), {"slept": lambda _s: True, "reset": lambda _s: None})()
    assert eng._apply_co_isolation(1, -30)
    box = pc.banner()
    assert pc.shown and "core 1 at -30" in box.text.text()


def test_the_limits_of_the_run_go_back_after_the_cores(pc, monkeypatch):
    from corecycler.tuner.session_limits import LimitsBefore

    order = []
    monkeypatch.setattr(LimitsBefore, "put_back", lambda _s, **_k: (order.append(dict(pc.smu.live)), (True, []))[1])
    pc.crash()
    pc.banner().button.click()
    assert order and set(order[0].values()) == {STARTED_WITH}


def test_the_history_keeps_what_was_put_back(pc):
    sid = pc.crash().session_id
    pc.banner().button.click()
    assert any("put back" in e["message"] for e in tp.get_events(pc.db, sid))


def test_a_crash_between_the_record_and_the_write_is_still_noticed(pc):
    eng = pc.crash()
    pc.smu.set_co_offset = lambda *_a: (_ for _ in ()).throw(SystemExit)
    with pytest.raises(SystemExit):
        eng._apply_co(1, -35)
    pc.banner()
    assert pc.shown and "core 1 at -30" in pc.box.text.text()


def test_a_crash_early_in_a_resumed_run_is_noticed(pc):
    """Its journal still names values of the first run for cores it has not reached."""
    sid = pc.crash().session_id
    pc.smu.live = dict.fromkeys(pc.smu.live, -12)
    again = pc.engine()
    again._session_id = sid
    assert again._apply_co(0, -20)
    box = pc.banner()
    assert "core 0 at -20" in box.text.text() and "core 0 at -12" in box.text.text()


@pytest.mark.parametrize("text", ["", "[]", '{"before": {"x": 1}, "wrote": 3, "boot_id": "boot-1"}'])
def test_a_damaged_record_changes_nothing(pc, text):
    CoresBefore().path.write_text(text)
    pc.banner()
    assert not pc.shown and pc.smu.writes == []


def test_one_change_by_the_user_does_not_make_a_test_value_the_earlier_one(pc):
    pc.crash()
    pc.smu.live[0] = -3
    eng = pc.engine()
    eng.start()
    assert eng._apply_co(1, 0)
    pc.banner().button.click()
    assert pc.smu.live == {0: -3, 1: STARTED_WITH, 2: STARTED_WITH, 3: STARTED_WITH}


def test_a_value_that_arrived_unconfirmed_is_put_back_at_stop(pc):
    eng = pc.engine()
    eng.start()
    assert eng._apply_co_isolation(2, -20) and eng._apply_co_isolation(0, -20)
    took = Smu.set_co_offset

    def unconfirmed(core, value):
        took(pc.smu, core, value)
        return False

    pc.smu.set_co_offset = unconfirmed
    assert not eng._apply_co(1, -30) and pc.smu.live[1] == -30
    del pc.smu.set_co_offset
    eng.abort()
    assert pc.smu.live[1] == eng.core_states[1].baseline_offset


def test_trust_mode_keeps_the_earlier_value_over_a_sleep(pc):
    pc.smu.trust_writes = True
    pc.crash()
    pc.asleep = 600.0  # the last written values are still what is shown and sent again
    eng = pc.engine()
    eng.start()
    assert eng._apply_co(0, -20)
    assert CoresBefore().load()["before"]["1"] == STARTED_WITH


def test_limits_stay_while_an_earlier_runs_core_may_be_in_force(pc, monkeypatch):
    pc.crash()
    eng = pc.engine()
    eng._config.cores_to_test = [0]
    eng.start()
    assert eng._apply_co_isolation(0, -20)
    back = []
    monkeypatch.setattr(eng._limits_before, "load", lambda: {"before": {}})
    monkeypatch.setattr(eng, "_write_limits_back", lambda **_k: back.append(1))
    eng.abort()
    assert not back and pc.smu.live[1] == -30


def test_a_run_resumed_after_put_back_is_recorded_again(pc):
    eng = pc.crash()
    pc.smu.fail = {1}
    eng.abort()
    pc.smu.fail = set()
    pc.banner().button.click()
    eng.resume(eng.session_id)
    assert eng._apply_co_isolation(1, -30)
    assert pc.banner() and pc.shown


def test_a_failed_put_back_never_hides_the_bar(pc):
    pc.crash()
    box = pc.banner()

    def odd(core, _value):
        pc.smu.live[core] = -12
        return False

    pc.smu.set_co_offset = odd
    box.button.click()
    assert pc.shown and "Not put back: core" in box.text.text() and "Restart" in box.text.text()


def test_an_unread_earlier_value_is_not_called_zero(pc):
    pc.smu.live[1] = None
    pc.crash()
    box = pc.banner()
    assert "core 1 unknown" in box.text.text() and "stock" in box.text.text()
    box.button.click()
    assert pc.smu.live[1] == 0
