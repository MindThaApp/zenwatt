"""User-chosen offsets: resume-from edits, per-core start values and
per-session limits."""

from __future__ import annotations

import json
import sqlite3

import pytest

from corecycler.history.db import HistoryDB
from corecycler.tuner import manual
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.state import CoreState, TunerPhase
from tests.test_tuner_retest_engine import make_engine


@pytest.fixture
def db(tmp_path):
    d = HistoryDB(tmp_path / "h.db")
    yield d
    d.close()


def _session(db, states: list[CoreState], **cfg) -> int:
    sid = tp.create_session(db, TunerConfig(**cfg), "bios", "cpu")
    tp.update_session_status(db, sid, "paused")
    for cs in states:
        tp.save_core_state(db, sid, cs)
    return sid


class TestProvenValue:
    def test_confirmed_core_uses_best(self):
        cs = CoreState(core_id=0, phase=TunerPhase.HARDENED, best_offset=-20, current_offset=-20)
        assert manual.proven_value(cs) == -20

    def test_searching_core_uses_last_pass_never_the_value_in_test(self):
        cs = CoreState(core_id=0, phase=TunerPhase.COARSE_SEARCH, best_offset=-10, current_offset=-15, in_test=True)
        assert manual.proven_value(cs) == -10

    def test_backoff_core_uses_pass_bound_else_baseline(self):
        cs = CoreState(core_id=0, phase=TunerPhase.BACKOFF_PRECONFIRM, best_offset=-14, current_offset=-14)
        assert manual.proven_value(cs) == 0
        cs.backoff_pass_bound = -12
        assert manual.proven_value(cs) == -12

    def test_failed_confirm_and_not_started_use_baseline(self):
        assert manual.proven_value(CoreState(core_id=0, phase=TunerPhase.FAILED_CONFIRM, best_offset=-20)) == 0
        assert manual.proven_value(CoreState(core_id=0)) == 0


class TestResumeEdits:
    def test_closer_to_zero_is_accepted_and_searches_on(self, db):
        cs = CoreState(core_id=0, phase=TunerPhase.CONFIRMED, best_offset=-20, current_offset=-20)
        sid = _session(db, [cs])
        lines = manual.apply_resume_edits(db, sid, {0: -12})
        got = tp.load_core_states(db, sid)[0]
        assert got.phase == TunerPhase.COARSE_SEARCH
        assert got.best_offset == -12
        assert got.current_offset == -17  # one coarse step deeper than the accepted value
        assert got.user_offset == -12
        assert "searching further" in lines[0]
        assert any("User edit: core 0" in e["message"] for e in tp.get_events(db, sid))

    def test_more_negative_is_untested_and_confirmed_first(self, db):
        cs = CoreState(core_id=1, phase=TunerPhase.HARDENED, best_offset=-20, current_offset=-20)
        sid = _session(db, [cs])
        manual.apply_resume_edits(db, sid, {1: -26})
        got = tp.load_core_states(db, sid)[1]
        assert got.phase == TunerPhase.CONFIRMING
        assert got.current_offset == got.best_offset == -26
        assert got.backoff_pass_bound == -20  # the confirmed value stays the back-off floor
        assert got.user_offset == -26

    def test_beyond_a_search_pass_keeps_no_unconfirmed_floor(self, db):
        cs = CoreState(core_id=0, phase=TunerPhase.FINE_SEARCH, best_offset=-15, current_offset=-16)
        sid = _session(db, [cs])
        manual.apply_resume_edits(db, sid, {0: -22})
        got = tp.load_core_states(db, sid)[0]
        assert got.phase == TunerPhase.CONFIRMING and got.backoff_pass_bound is None

    def test_same_value_changes_nothing(self, db):
        cs = CoreState(core_id=0, phase=TunerPhase.CONFIRMED, best_offset=-20, current_offset=-20)
        sid = _session(db, [cs])
        assert manual.apply_resume_edits(db, sid, {0: -20}) == []
        got = tp.load_core_states(db, sid)[0]
        assert got.phase == TunerPhase.CONFIRMED and got.user_offset is None

    @pytest.mark.parametrize("value", [-51, 1, 5])
    def test_out_of_range_refuses_everything(self, db, value):
        a = CoreState(core_id=0, phase=TunerPhase.CONFIRMED, best_offset=-20, current_offset=-20)
        b = CoreState(core_id=1, phase=TunerPhase.CONFIRMED, best_offset=-20, current_offset=-20)
        sid = _session(db, [a, b])
        with pytest.raises(ValueError):
            manual.apply_resume_edits(db, sid, {0: -10, 1: value})
        assert tp.load_core_states(db, sid)[0].phase == TunerPhase.CONFIRMED

    def test_driver_limits_narrow_the_range(self, db):
        sid = _session(db, [CoreState(core_id=0, phase=TunerPhase.CONFIRMED, best_offset=-5, current_offset=-5)])
        with pytest.raises(ValueError):
            manual.apply_resume_edits(db, sid, {0: -35}, limits=(-30, 0))

    def test_unknown_core_refused(self, db):
        sid = _session(db, [CoreState(core_id=0)])
        with pytest.raises(ValueError):
            manual.apply_resume_edits(db, sid, {7: -5})

    def test_engine_resumes_an_untested_edit_in_confirming(self, db, topo_single_ccd, mock_backend):
        states = [
            CoreState(core_id=c, phase=TunerPhase.CONFIRMED, best_offset=-20, current_offset=-20) for c in range(4)
        ]
        sid = _session(db, states, cores_to_test=[0, 1, 2, 3])
        manual.apply_resume_edits(db, sid, {2: -28})
        eng = make_engine(db, topo_single_ccd, mock_backend)
        eng.resume(sid)
        cs = eng.core_states[2]
        assert cs.phase == TunerPhase.CONFIRMING and cs.current_offset == -28 and cs.user_offset == -28


class TestBackOff:
    def test_moves_toward_zero_never_past(self):
        assert manual.back_off({0: -20, 1: -3, 2: 0}, 5) == {0: -15, 1: 0, 2: 0}

    def test_only_chosen_cores(self):
        assert manual.back_off({0: -20, 1: -20}, 5, cores=[1]) == {0: -20, 1: -15}

    def test_positive_values_move_down_to_zero(self):
        assert manual.back_off({0: 3}, 5) == {0: 0}


class TestPerCoreStart:
    def test_config_validates_entries(self):
        assert TunerConfig(start_offsets={"0": -10}).validate() == []
        assert TunerConfig(start_offsets={"x": -10}).validate()
        assert TunerConfig(start_offsets={"0": -99}).validate()
        assert TunerConfig(start_offsets={"0": "5"}).validate()

    def test_from_json_drops_a_non_dict(self):
        assert TunerConfig.from_json(json.dumps({"start_offsets": [1]})).start_offsets == {}

    def test_core_starts_from_its_own_value_with_stock_as_floor(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, start_offsets={"1": -12})
        eng.start()
        cs = eng.core_states[1]
        assert cs.baseline_offset == 0  # untested: stock is the only proven floor
        assert cs.current_offset == -12
        assert eng.core_states[2].baseline_offset == 0
        eng._advance_core(1, passed=False)  # NOT_STARTED -> first coarse step from the typed start
        assert cs.phase == TunerPhase.COARSE_SEARCH and cs.current_offset == -17

    def test_failing_untested_start_retreats_toward_stock(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, start_offsets={"1": -12})
        eng.start()
        cs = eng.core_states[1]
        cs.phase, cs.current_offset = TunerPhase.COARSE_SEARCH, -17
        eng._advance_core(1, passed=False)
        assert cs.current_offset == -12  # the start itself first
        eng._advance_core(1, passed=False)
        assert cs.current_offset == -7  # then toward stock

    def test_nothing_passing_settles_at_stock_not_the_failed_start(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, start_offset=-10)
        eng.start()
        cs = eng.core_states[0]
        cs.phase, cs.current_offset, cs.baseline_offset = TunerPhase.SETTLED, 0, 0
        eng._advance_core(0, passed=False)
        assert cs.phase == TunerPhase.CONFIRMED and cs.best_offset == 0


class TestSessionLimits:
    def test_applied_before_start_and_recorded(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, session_fmax_mhz=4500, session_igpu_mhz=1800)
        applied = []
        eng._apply_session_limits = lambda cfg: (applied.append(cfg.session_fmax_mhz) or True, ["Session Fmax set"])
        del eng._log_zensmu_limits  # use the real recorder
        eng._read_limits = lambda: (4500.0, {"stapm_w": 50.0, "slow_w": 50.0, "fast_w": 60.0})
        eng._read_igpu_cap = lambda: 1800
        eng.start()
        assert applied == [4500]
        stored = json.loads(tp.get_session(db, eng.session_id).limits_json)
        assert stored["fmax_mhz"] == 4500.0 and stored["igpu_clock_mhz"] == 1800

    def test_a_failed_apply_refuses_the_start(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, session_power_w=[40, 40, 50])
        eng._apply_session_limits = lambda cfg: (False, ["no"])
        eng.start()
        assert eng.session_id is None and eng.status != "running"

    def _limited(self, db, topo, backend, monkeypatch):
        from corecycler.tuner.session_limits import LimitsBefore

        eng = make_engine(db, topo, backend, session_fmax_mhz=4500)
        now, wrote = [5000.0], []
        eng._read_limits = lambda: (now[0], {})
        eng._apply_session_limits = lambda cfg: (now.__setitem__(0, float(cfg.session_fmax_mhz)) or True, [])
        monkeypatch.setattr(LimitsBefore, "_write", lambda _s, want, _ask: (wrote.append(want), (True, "Done"))[1])
        logged: list[str] = []
        eng.log_message.connect(logged.append)
        eng.start()
        assert eng.session_id is not None and wrote == []
        return eng, wrote, logged

    def test_stop_puts_the_earlier_limits_back(self, db, topo_single_ccd, mock_backend, monkeypatch):
        eng, wrote, logged = self._limited(db, topo_single_ccd, mock_backend, monkeypatch)
        eng.pause()
        assert wrote == [] and any("while it is paused" in line for line in logged)
        eng.abort()
        assert wrote == [{"fmax_mhz": 5000.0}]

    def test_a_session_that_cannot_be_created_leaves_no_limits(self, db, topo_single_ccd, mock_backend, monkeypatch):
        from corecycler.history import context as mod

        def full(*_a, **_k):
            raise OSError("disk full")

        monkeypatch.setattr(mod, "capture_system_context", full)
        with pytest.raises(OSError):
            self._limited(db, topo_single_ccd, mock_backend, monkeypatch)
        from corecycler.tuner.session_limits import LimitsBefore

        assert LimitsBefore("cpu").load() is None

    def test_a_core_still_at_a_tested_value_keeps_the_limits(self, db, topo_single_ccd, mock_backend, monkeypatch):
        eng, wrote, logged = self._limited(db, topo_single_ccd, mock_backend, monkeypatch)
        eng._smu = eng._smu or object()
        core = next(iter(eng._core_states))
        eng._co_applied[core] = -30
        eng._put_limits_back()
        assert wrote == [] and any("some cores may still hold tested values" in line for line in logged)

    def test_a_finished_session_says_that_its_limits_stay(self, db, topo_single_ccd, mock_backend, monkeypatch):
        eng, wrote, logged = self._limited(db, topo_single_ccd, mock_backend, monkeypatch)
        eng._keep_limits()
        assert wrote == [] and any("Before the session: Fmax 5000 MHz" in line for line in logged)
        assert eng._limits_before.load() is None

    def test_resume_sets_the_limits_again(self, db, topo_single_ccd, mock_backend, monkeypatch):
        eng, _wrote, _logged = self._limited(db, topo_single_ccd, mock_backend, monkeypatch)
        sid = eng.session_id
        eng.abort()
        again = make_engine(db, topo_single_ccd, mock_backend, session_fmax_mhz=4500)
        monkeypatch.setattr(again, "_run_next", lambda: None)
        again.resume(sid)
        assert again._limits_owed

    def test_apply_session_limits_writes_in_order(self):
        from corecycler.tuner.session_limits import apply_session_limits

        class Zen:
            def __init__(self):
                self.calls = []

            def run_write(self, args, **_):
                self.calls.append(args)
                return True, "Done"

            def set_limits(self, *w, **_):
                self.calls.append(list(w))
                return True, "ok"

        zen = Zen()
        # An old config's iGPU clock is not applied: the iGPU Tuning tab owns that clock.
        ok, lines = apply_session_limits(
            TunerConfig(session_fmax_mhz=4400, session_power_w=[30, 35, 40], session_igpu_mhz=1500), zen
        )
        assert ok and len(lines) == 2 and not any("iGPU" in line for line in lines)
        assert zen.calls == [["pbo", "set", "--fmax", "4400"], [30, 35, 40]]

    def test_an_old_igpu_clock_alone_changes_nothing_and_is_logged(self, db, topo_single_ccd, mock_backend):
        from corecycler.tuner import session_limits

        cfg = TunerConfig(session_igpu_mhz=1800)
        assert not session_limits.wanted(cfg)
        assert "ignored" in session_limits.ignored_igpu_note(cfg)
        assert session_limits.ignored_igpu_note(TunerConfig()) == ""
        eng = make_engine(db, topo_single_ccd, mock_backend, session_igpu_mhz=1800)
        applied, logged = [], []
        eng._apply_session_limits = lambda cfg: (applied.append(cfg) or True, [])
        eng.log_message.connect(logged.append)
        eng.start()
        assert applied == [] and eng.session_id is not None
        assert any("1800 MHz; it is ignored" in line for line in logged)
        # Resuming the saved session logs it again and still leaves the iGPU clock alone.
        sid = eng.session_id
        eng.pause()
        again = make_engine(db, topo_single_ccd, mock_backend)
        again._apply_session_limits = lambda cfg: (applied.append(cfg) or True, [])
        later: list[str] = []
        again.log_message.connect(later.append)
        again.resume(sid)
        assert any("1800 MHz; it is ignored" in line for line in later)
        assert applied == []

    def test_config_validation(self):
        assert TunerConfig(session_power_w=[30, 35]).validate()
        assert TunerConfig(session_fmax_mhz=50).validate()
        assert TunerConfig(session_fmax_mhz=4400, session_power_w=[30, 35, 40]).validate() == []


class TestUserOffsetColumn:
    def test_old_database_opens_unchanged_and_gains_the_column(self, tmp_path):
        path = tmp_path / "old.db"
        d = HistoryDB(path)
        sid = tp.create_session(d, TunerConfig(), "b", "c")
        tp.save_core_state(d, sid, CoreState(core_id=0, phase=TunerPhase.CONFIRMED, best_offset=-20))
        d.close()
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE tuner_core_states DROP COLUMN user_offset")
        conn.execute("UPDATE schema_version SET version=17")
        conn.commit()
        conn.close()
        d = HistoryDB(path)
        got = tp.load_core_states(d, sid)[0]
        assert (got.phase, got.best_offset, got.user_offset) == (TunerPhase.CONFIRMED, -20, None)
        assert (
            d._HistoryDB__conn.execute("SELECT version FROM schema_version").fetchone()[0] == HistoryDB.SCHEMA_VERSION
        )
        d.close()
