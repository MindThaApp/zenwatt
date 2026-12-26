"""GUI wiring: Panic and Restore good buttons, clock-raise guard, panic
shortcut checkbox, resume-from table and the new start options. Every door
to the machine is faked; dialogs are stand-ins."""

from __future__ import annotations

import os
import sys as _sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

import json

import corecycler.config.paths as paths_mod
from corecycler import panic
from corecycler.gui import clock_raise_dialog as crd
from corecycler.gui import tuner_tab as tt
from corecycler.history.db import HistoryDB
from corecycler.profiles import results as res
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.retest import build_snapshot
from corecycler.tuner.state import CoreState, TunerPhase
from tests.test_main_window_wiring import _build
from tests.test_tuner_tab_actions import _backend, _smu, _tab, _topo


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(paths_mod, "user_home", lambda: home)
    monkeypatch.setattr(res, "user_home", lambda: home)
    return home


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture(autouse=True)
def no_modal(monkeypatch):
    box = MagicMock()
    box.StandardButton.Yes = "yes"
    box.question.return_value = "yes"
    from corecycler.gui import main_window as mw

    monkeypatch.setattr(tt, "QMessageBox", box)
    monkeypatch.setattr(crd, "QMessageBox", box)
    monkeypatch.setattr(mw, "QMessageBox", MagicMock())
    return box


def _qapp():
    from PySide6.QtWidgets import QApplication

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def with_snapshot(db, offsets=None, fmax=4800.0):
    sid = tp.create_session(db, TunerConfig(), "b", "c")
    snap = build_snapshot(TunerConfig(), offsets or {0: -20, 1: -10}, env={}, fmax_mhz=fmax, power={})
    tp.save_snapshot(db, sid, json.dumps(snap))
    return sid


# --- clock guard ------------------------------------------------------------------


class FakeDialog:
    def __init__(self, choice, cores=None, steps=5, deeper=False):
        self.choice, self._cores = choice, cores
        self.steps = SimpleNamespace(value=lambda: steps)
        self.deeper = SimpleNamespace(isChecked=lambda: deeper)

    def __call__(self, reasons, offsets, parent):
        self.reasons = reasons
        return self

    def exec(self):
        return self.choice is not None

    def chosen_cores(self):
        return self._cores


class Recorder:
    def __init__(self):
        self.order = []

    def set_co_offset(self, core, value):
        self.order.append(("co", core, value))
        return True


def guard(db, dialog, smu=None, tuner=None):
    _qapp()
    from PySide6.QtWidgets import QWidget

    return crd.ClockGuard(
        QWidget(), db_fn=lambda: db, smu_fn=lambda: smu, tuner_fn=lambda: tuner, dialog_factory=dialog
    )


class TestClockGuard:
    def test_no_raise_leaves_it_to_the_caller(self, db):
        with_snapshot(db)
        assert guard(db, FakeDialog("backoff"))(lambda _b: True, new_fmax=4800) is None

    def test_cancel_applies_nothing(self, db):
        with_snapshot(db)
        applied = []
        assert guard(db, FakeDialog(None))(lambda b: applied.append(b) or True, new_fmax=5200) is False
        assert applied == []

    def test_apply_anyway_flags_unproven(self, db):
        with_snapshot(db)
        applied = []
        assert guard(db, FakeDialog("anyway"))(lambda b: applied.append(b) or True, new_fmax=5200) is True
        assert applied == [None]
        assert any(r.unproven for r in res.list_results(db) if r.kind == "cpu")

    def test_back_off_lowers_values_before_the_clock_then_retests(self, db):
        with_snapshot(db)
        smu, tuner = Recorder(), MagicMock(is_running=False)

        def apply(backed):
            smu.order.append(("clock", backed))
            return True

        assert guard(db, FakeDialog("backoff"), smu, tuner)(apply, new_fmax=5200) is True
        assert smu.order == [("co", 0, -15), ("co", 1, -5), ("clock", {0: -15, 1: -5})]
        spec = tuner.start_clock_retest.call_args.args[0]
        assert spec["starts"] == {"0": -15, "1": -5}

    def test_back_off_selected_cores_and_search_deeper(self, db):
        with_snapshot(db)
        smu, tuner = Recorder(), MagicMock(is_running=False)
        g = guard(db, FakeDialog("backoff", cores=[1], steps=3, deeper=True), smu, tuner)
        assert g(lambda _b: True, new_fmax=5200) is True
        tuner.start_deeper.assert_called_once_with({0: -20, 1: -7})

    def test_back_off_refused_while_tuning(self, db):
        with_snapshot(db)
        smu = Recorder()
        g = guard(db, FakeDialog("backoff"), smu, MagicMock(is_running=True))
        assert g(lambda _b: True, new_fmax=5200) is False and smu.order == []

    def test_failed_clock_apply_starts_no_retest(self, db):
        with_snapshot(db)
        tuner = MagicMock(is_running=False)
        assert guard(db, FakeDialog("backoff"), Recorder(), tuner)(lambda _b: False, new_fmax=5200) is False
        assert not tuner.start_clock_retest.called

    def test_other_profile_results_are_left_to_their_proof_check(self, db):
        with_snapshot(db)
        assert guard(db, FakeDialog("backoff"))(lambda _b: True, new_fmax=5200, cpu_result="cpu-snap-999") is None


# --- ZenSMU tab ----------------------------------------------------------------------


class TestZenSmuTab:
    def test_profile_fmax_goes_through_the_guard(self):
        from tests.test_zensmu_settings import _only
        from tests.test_zensmu_settings import _tab as zen_tab

        tab, zen = zen_tab(_qapp(), frozenset({"pbo_limits", "fmax_boost_limit"}))
        seen = []
        panel = _only(tab, fmax=5300)
        panel._clock_guard = lambda apply, **kw: seen.append(kw) or False
        panel._try_now()
        assert seen == [{"new_fmax": 5300, "new_igpu": None, "cpu_result": None}]
        zen.run_write.assert_not_called()

    def test_an_unsafe_rule_from_an_earlier_version_is_shown(self, monkeypatch):
        from corecycler import panic_shortcut as ps
        from tests.test_zensmu_settings import _tab as zen_tab

        monkeypatch.setattr(ps, "unsafe_rule", lambda _rule: "not safe: /home/alice/app")
        monkeypatch.setattr(ps.PanicSudoers, "installed", lambda _self: True)
        monkeypatch.setattr(ps.PanicSudoers, "remove", lambda _self: (True, "Removed"))
        tab, _ = zen_tab(_qapp(), frozenset())
        assert "/home/alice/app" in tab._panic_warning.text() and not tab._panic_warning.isHidden()
        tab._panic_chk.setChecked(False)
        assert tab._panic_warning.isHidden()

    def test_panic_checkbox_installs_after_confirm_and_removes(self, monkeypatch):
        from corecycler import panic_shortcut as ps
        from corecycler.gui import zensmu_tab as zt
        from tests.test_zensmu_settings import _tab as zen_tab

        tab, _ = zen_tab(_qapp(), frozenset())
        inst = MagicMock()
        inst.install.return_value = (True, "Installed")
        inst.remove.return_value = (True, "Removed")
        tab._panic_sudoers = inst
        monkeypatch.setattr(ps, "invoking_user", lambda: "alice")
        monkeypatch.setattr(ps, "changeable_path", lambda _p: "/home/alice/app")
        box = MagicMock()
        box.StandardButton.Yes = "yes"
        box.question.return_value = "no"
        monkeypatch.setattr(zt, "QMessageBox", box)
        tab._panic_chk.setChecked(True)  # the user could change what root would run: never offered
        assert not box.question.called and not tab._panic_chk.isChecked()
        assert "without administrator rights" in tab._status.text()
        monkeypatch.setattr(ps, "changeable_path", lambda _p: None)
        tab._panic_chk.setChecked(True)
        assert not inst.install.called and not tab._panic_chk.isChecked()
        box.question.return_value = "yes"
        tab._panic_chk.setChecked(True)
        inst.install.assert_called_once_with("alice")
        assert "corecycler.main panic" in box.question.call_args.args[2]
        tab._panic_chk.setChecked(False)
        assert inst.remove.called


# --- tuner tab ---------------------------------------------------------------------------


class TestTunerTabOptions:
    def test_new_options_reach_the_config(self, db):
        tab = _tab(db=db, topology=_topo(), smu=_smu())
        tab._wobble_spin.setValue(5)
        tab._sweep_check.setChecked(True)
        tab._sweep_min_spin.setValue(50)
        tab._per_core_start_check.setChecked(True)
        tab._per_core_start_spins[1].setValue(-12)
        tab._session_fmax_spin.setValue(4500)
        for spin, w in zip(tab._session_power_spins, (40, 45, 50), strict=True):
            spin.setValue(w)
        cfg = tab._get_config()
        assert (cfg.clock_wobble_pct, cfg.clock_sweep, cfg.clock_sweep_min_pct) == (5, True, 50)
        assert cfg.start_offsets == {"0": 0, "1": -12}
        assert (cfg.session_fmax_mhz, cfg.session_power_w, cfg.session_igpu_mhz) == (4500, [40, 45, 50], 0)
        assert cfg.validate() == []
        tab._apply_config_to_ui(TunerConfig())
        assert tab._get_config().start_offsets == {} and tab._get_config().clock_wobble_pct == 0

    def test_partial_power_limits_are_left_alone(self, db):
        tab = _tab(db=db, topology=_topo(), smu=_smu())
        tab._session_power_spins[0].setValue(40)
        assert tab._get_config().session_power_w == []

    def test_start_deeper_runs_a_normal_tune_from_the_values(self, db, monkeypatch):
        tab = _tab(db=db, topology=_topo(), smu=_smu(), backend_factory=lambda _n: _backend())
        runs = []
        monkeypatch.setattr(tab, "_run_engine", lambda backend, cfg, spec=None: runs.append((cfg, spec)) or True)
        assert tab.start_deeper({0: -15, 1: -5})
        cfg, spec = runs[0]
        assert cfg.start_offsets == {"0": -15, "1": -5} and spec is None

    def test_clock_retest_passes_the_spec(self, db, monkeypatch):
        tab = _tab(db=db, topology=_topo(), smu=_smu(), backend_factory=lambda _n: _backend())
        runs = []
        monkeypatch.setattr(tab, "_run_engine", lambda backend, cfg, spec=None: runs.append(spec) or True)
        assert tab.start_clock_retest({"items": ["fmax"]})
        assert runs == [{"items": ["fmax"]}]


class TestResumeTable:
    def _session(self, db):
        sid = tp.create_session(db, TunerConfig(), "b", "c")
        tp.update_session_status(db, sid, "paused")
        tp.save_core_state(db, sid, CoreState(core_id=0, phase=TunerPhase.CONFIRMED, best_offset=-20))
        tp.save_core_state(db, sid, CoreState(core_id=1, phase=TunerPhase.COARSE_SEARCH, best_offset=-10))
        return sid

    def test_table_shows_proven_values_and_applies_edits(self, db, no_modal):
        sid = self._session(db)
        tab = _tab(db=db, topology=_topo(), smu=_smu())
        assert tab._summary_session_id == sid
        assert tab._resume_spins[0].value() == -20 and tab._resume_spins[1].value() == -10
        tab._resume_spins[0].setValue(-25)
        tab._resume_spins[1].setValue(-5)
        assert tab.resume_edits() == {0: -25, 1: -5}
        tab._apply_resume_edits()
        text = no_modal.question.call_args.args[2]
        assert "untested" in text and "closer to 0" in text
        states = tp.load_core_states(db, sid)
        assert states[0].phase == TunerPhase.CONFIRMING and states[0].user_offset == -25
        assert states[1].phase == TunerPhase.COARSE_SEARCH and states[1].best_offset == -5
        assert "untested" in tab._resume_grid.tiles()[0].note

    def test_declined_confirm_changes_nothing(self, db, no_modal):
        sid = self._session(db)
        tab = _tab(db=db, topology=_topo(), smu=_smu())
        tab._resume_spins[0].setValue(-25)
        no_modal.question.return_value = "no"
        tab._apply_resume_edits()
        assert tp.load_core_states(db, sid)[0].phase == TunerPhase.CONFIRMED


# --- main window ------------------------------------------------------------------------


class TestMainWindow:
    def test_panic_button_runs_panic_without_asking(self, monkeypatch, tmp_path, db):
        from corecycler.gui import main_window as mw

        win = _build(monkeypatch, tmp_path, db=db)
        try:
            assert "stock" in win._panic_btn.toolTip()
            calls = []
            monkeypatch.setattr(panic, "panic", lambda **kw: calls.append(kw) or panic.Report())
            win._tuner_tab._engine = MagicMock(status="running")
            win._panic()
            assert calls and calls[0]["abort_engine"] == win._tuner_tab.force_stop
            assert calls[0]["db"] is db
            assert not mw.QMessageBox.question.called
            assert mw.QMessageBox.information.call_args.args[1] == "Panic"
        finally:
            win._tuner_tab._engine = None
            win._history_db = None

    def test_restore_good_previews_and_asks(self, monkeypatch, tmp_path, db):
        from corecycler.gui import main_window as mw

        win = _build(monkeypatch, tmp_path, db=db)
        try:
            plan = panic.RestorePlan(offsets={0: -20}, sources={0: "confirmed in session 1"})
            monkeypatch.setattr(panic, "plan_restore", lambda _db: plan)
            applied = []
            monkeypatch.setattr(panic, "restore_good", lambda p, **kw: applied.append(p) or panic.Report())
            mw.QMessageBox.question.return_value = mw.QMessageBox.StandardButton.No
            win._restore_good()
            assert "core 0: -20" in mw.QMessageBox.question.call_args.args[2] and applied == []
            mw.QMessageBox.question.return_value = mw.QMessageBox.StandardButton.Yes
            win._restore_good()
            assert applied == [plan]
        finally:
            win._history_db = None

    def test_zensmu_tab_has_the_guard(self, monkeypatch, tmp_path, db):
        win = _build(monkeypatch, tmp_path, db=db)
        try:
            assert isinstance(win._zensmu_tab._clock_guard, crd.ClockGuard)
            with patch.object(crd.cr, "active_proven", side_effect=RuntimeError("x")):
                assert win._clock_guard(lambda _b: True, new_fmax=6000) is None
        finally:
            win._history_db = None


def test_profile_fmax_reads_the_profile_file(tmp_path):
    from corecycler.power.zensmu import profile_fmax

    p = tmp_path / "p.toml"
    p.write_text("[pbo]\nppt_w = 100\nfmax = 5200\n")
    assert profile_fmax(p) == 5200.0
    p.write_text("[pbo]\nppt_w = 100\n")
    assert profile_fmax(p) is None
    assert profile_fmax(tmp_path / "missing.toml") is None


def test_panic_tells_an_igpu_run_to_leave_the_clock(monkeypatch):
    from corecycler.gui import main_window as mw

    told = []
    monkeypatch.setattr(panic, "panic", lambda **kw: kw["abort_engine"]() or panic.Report())
    monkeypatch.setattr(mw, "QMessageBox", MagicMock())
    window = MagicMock()
    window._worker = None
    window._tuner_tab.needs_stop = False
    window._igpu_tab = SimpleNamespace(
        runs_here=True, last_igpu_co=None, force_stop=lambda *, panic=False: told.append(panic)
    )
    mw.MainWindow._panic(window)
    assert told == [True]
