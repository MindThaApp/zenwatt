"""Auto-Tuner tab with the background service: the option, handing sessions
over, following a service-run session read-only, and pause/abort requests."""

from __future__ import annotations

import json
import sys as _sys
from unittest.mock import MagicMock

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QMessageBox

from corecycler import service as svc
from corecycler.config.settings import AppSettings, load_settings, save_settings
from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.gui import tuner_tab as tt
from corecycler.history.db import HistoryDB
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.state import CoreState, TunerPhase


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


class FakeService:
    instances: list[FakeService] = []

    def __init__(self, *a, **k) -> None:
        self.calls: list[tuple] = []
        self.result = (True, "")
        FakeService.instances.append(self)

    def enable(self, spec):
        self.calls.append(("enable", spec))
        return self.result

    def last_failure(self):
        return None

    def disable(self):
        self.calls.append(("disable",))
        return self.result

    def start(self, spec=None):
        self.calls.append(("start", spec))
        return self.result

    def stop(self):
        self.calls.append(("stop",))
        return self.result


@pytest.fixture(autouse=True)
def fake_service(monkeypatch):
    FakeService.instances = []
    monkeypatch.setattr(tt, "TunerService", FakeService)
    monkeypatch.setattr(tt, "current_spec", lambda: "SPEC")
    return FakeService


def _calls():
    return [c for inst in FakeService.instances for c in inst.calls]


def _tab(db):
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    topo = CPUTopology(model_name="Test", family=26, model=0x44, physical_cores=2, ccds=1)
    for c in range(2):
        topo.cores[c] = PhysicalCore(core_id=c, ccd=0, ccx=None, logical_cpus=(c,))
    tab = tt.TunerTab(db=db, topology=topo, smu=MagicMock(is_available=lambda: True))
    tab._service_timer.stop()
    return tab


def _session(db, status="running"):
    sid = tp.create_session(db, TunerConfig(cores_to_test=[0, 1]), "1", "Test")
    tp.update_session_status(db, sid, status)
    tp.save_core_state(db, sid, CoreState(core_id=0, phase=TunerPhase.COARSE_SEARCH, current_offset=-10))
    tp.save_core_state(db, sid, CoreState(core_id=1, phase=TunerPhase.CONFIRMED, current_offset=-5))
    return sid


class TestOption:
    def test_checkbox_has_tooltip_and_follows_settings(self, db):
        save_settings(AppSettings(auto_resume_service=True))
        tab = _tab(db)
        box = tab._auto_resume_check
        assert box.text() == "Continue automatically after a crash"
        assert box.isChecked()
        assert "background service" in box.toolTip()

    def test_enable_installs_after_confirmation(self, db, monkeypatch):
        tab = _tab(db)
        monkeypatch.setattr(tt.QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
        tab._auto_resume_check.setChecked(True)
        assert ("enable", "SPEC") in _calls()
        assert load_settings().auto_resume_service is True

    def test_declined_confirmation_changes_nothing(self, db, monkeypatch):
        tab = _tab(db)
        monkeypatch.setattr(tt.QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
        tab._auto_resume_check.setChecked(True)
        assert _calls() == []
        assert not tab._auto_resume_check.isChecked()
        assert load_settings().auto_resume_service is False

    def test_failed_install_reverts_the_box(self, db, monkeypatch, fake_service):
        tab = _tab(db)
        monkeypatch.setattr(tt.QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
        warned = []
        monkeypatch.setattr(tt.QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))
        monkeypatch.setattr(FakeService, "enable", lambda self, spec: (False, "no root"))
        tab._auto_resume_check.setChecked(True)
        assert not tab._auto_resume_check.isChecked()
        assert warned == ["no root"]
        assert load_settings().auto_resume_service is False

    def test_another_helper_version_offers_the_way_out(self, db, monkeypatch):
        tab = _tab(db)
        offered = []
        monkeypatch.setattr(tt.access_dialog, "offer_update", lambda parent, title, text, reason: offered.append(text))
        monkeypatch.setattr(tt.QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
        for name in ("enable", "start"):
            monkeypatch.setattr(FakeService, name, lambda self, spec: (False, tt.HELPER_TOO_OLD))
        tab._auto_resume_check.setChecked(True)
        assert not tab._auto_resume_check.isChecked() and load_settings().auto_resume_service is False
        assert tab._start_via_service("start", config="{}") is False
        assert len(offered) == 2 and all(tt.HELPER_TOO_OLD in text for text in offered)

    def test_disable_refused_while_the_service_tunes(self, db, monkeypatch):
        save_settings(AppSettings(auto_resume_service=True))
        tab = _tab(db)
        monkeypatch.setattr(svc, "service_running", lambda: True)
        monkeypatch.setattr(tt.QMessageBox, "warning", lambda *a, **k: None)
        tab._auto_resume_check.setChecked(False)
        assert tab._auto_resume_check.isChecked()
        assert _calls() == []


class TestHandOver:
    def _start(self, tab, monkeypatch):
        monkeypatch.setattr(tt.QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Yes)
        monkeypatch.setattr(tab, "_get_backend", lambda: object())
        tab._on_start()

    def test_start_goes_through_the_service_when_on(self, db, monkeypatch):
        save_settings(AppSettings(auto_resume_service=True))
        tab = _tab(db)
        self._start(tab, monkeypatch)
        request = json.loads((svc.state_dir() / svc.REQUEST_NAME).read_text())
        assert request["action"] == "start"
        assert TunerConfig.from_json(request["config"]).validate() == []
        assert ("start", "SPEC") in _calls()
        assert tab._engine is None
        assert tab._service_view
        tab._poll_service()  # the service has not taken the lock yet: stay in view
        assert tab._service_view

    def test_failed_service_start_drops_the_request(self, db, monkeypatch):
        save_settings(AppSettings(auto_resume_service=True))
        tab = _tab(db)
        monkeypatch.setattr(FakeService, "start", lambda self, spec=None: (False, "unit missing"))
        self._start(tab, monkeypatch)
        assert not (svc.state_dir() / svc.REQUEST_NAME).exists()
        assert not tab._service_view

    def test_resume_goes_through_the_service_when_on(self, db, monkeypatch):
        save_settings(AppSettings(auto_resume_service=True))
        sid = _session(db, "paused")
        tab = _tab(db)
        tab._resume_session(sid)
        request = json.loads((svc.state_dir() / svc.REQUEST_NAME).read_text())
        assert request["action"] == "resume" and request["session_id"] == sid

    def test_in_window_start_refused_while_another_tuner_holds_the_lock(self, db, monkeypatch):
        tab = _tab(db)
        held = svc.acquire_tuner_lock()
        warned = []
        monkeypatch.setattr(
            tt.QMessageBox, "warning", lambda *a, **k: warned.append(a) or QMessageBox.StandardButton.Yes
        )
        monkeypatch.setattr(tab, "_get_backend", lambda: object())
        try:
            tab._on_start()
        finally:
            held.unlock()
        assert tab._engine is None
        assert any("Another tuner is running" in str(w) for w in warned)

    def test_start_refused_while_the_service_runs(self, db, monkeypatch):
        tab = _tab(db)
        monkeypatch.setattr(svc, "service_running", lambda: True)
        warned = []
        monkeypatch.setattr(tt.QMessageBox, "warning", lambda *a, **k: warned.append(a))
        assert not tab._can_start_session()
        assert "background service" in warned[0][2]


class TestViewer:
    def test_follows_the_service_session_from_the_database(self, db, monkeypatch):
        sid = _session(db)
        monkeypatch.setattr(svc, "service_running", lambda: True)
        tab = _tab(db)
        running = []
        tab.tuner_running_changed.connect(running.append)
        tab._poll_service()  # already in view: refresh only
        assert tab._service_view
        assert "background service" in tab._status_label.text()
        assert f"#{sid}" in tab._status_label.text()
        assert tab._core_table.rowCount() == 2
        assert not tab._start_btn.isEnabled()
        assert tab._pause_btn.isEnabled() and tab._abort_btn.isEnabled()
        assert tab._summary_panel.isHidden()
        assert not tab.is_running  # closing the window must not abort the service

        tp.save_core_state(db, sid, CoreState(core_id=0, phase=TunerPhase.CONFIRMED, current_offset=-12))
        tp.log_test_result(db, sid, 0, -12, "confirm", True, duration=60.0)
        tab._poll_service()
        row = tab._find_core_row(0)
        assert tab._core_table.item(row, 3).text() == "-12"
        assert tab._log_table.rowCount() == 1

        monkeypatch.setattr(svc, "service_running", lambda: False)
        tab._poll_service()
        assert not tab._service_view
        assert tab._start_btn.isEnabled()
        assert running == [False]

    def test_pause_writes_a_request_and_abort_stops_the_service(self, db, monkeypatch):
        _session(db)
        monkeypatch.setattr(svc, "service_running", lambda: True)
        tab = _tab(db)
        tab._on_pause()
        assert (svc.state_dir() / svc.PAUSE_NAME).exists()
        assert not tab._pause_btn.isEnabled()
        tab._on_abort()
        assert ("stop",) in _calls()

    def test_summary_mentions_auto_resume_state(self, db):
        save_settings(AppSettings(auto_resume_service=True, service_max_auto_resumes=6))
        sid = _session(db)
        tp.set_service_state(db, sid, resumes=2, note="Stopped continuing automatically.")
        tab = _tab(db)
        text = tab._summary_service.text()
        assert "on" in text and "2 of 6" in text and "Stopped continuing" in text

    def test_summary_says_off(self, db):
        _session(db)
        tab = _tab(db)
        assert "off" in tab._summary_service.text()


class TestViewerSidebarAndProgress:
    def test_side_panel_follows_the_service_session(self, db, monkeypatch):
        sid = _session(db)
        tp.save_core_state(
            db, sid, CoreState(core_id=0, phase=TunerPhase.COARSE_SEARCH, current_offset=-10, in_test=True)
        )
        monkeypatch.setattr(svc, "service_running", lambda: True)
        tab = _tab(db)
        states, infos = {}, {}
        tab.tuner_core_testing.connect(lambda c, s: states.__setitem__(c, s))
        tab.tuner_core_info.connect(lambda c, o, p: infos.__setitem__(c, o))
        tab._poll_service()
        assert states[0] == "testing"  # the core under test, not "pending"
        assert states[1] != "pending"  # confirmed
        assert infos == {0: -10, 1: -5}

    def test_status_says_how_far_the_session_is(self, db, monkeypatch):
        sid = _session(db)
        tp.save_core_state(
            db, sid, CoreState(core_id=0, phase=TunerPhase.COARSE_SEARCH, current_offset=-10, in_test=True)
        )
        monkeypatch.setattr(svc, "service_running", lambda: True)
        tab = _tab(db)
        tab._poll_service()
        text = tab._status_label.text()
        assert "1 of 2 cores done" in text
        assert "testing core 0" in text
