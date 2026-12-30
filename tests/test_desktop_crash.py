"""What is left, and what is offered, after the desktop crashed or the user was logged out during tuning."""

from __future__ import annotations

import errno
import os
import signal
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

if not hasattr(sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler import main as app_main
from corecycler.engine import containment, freq_cap
from corecycler.gui import fans_tab
from corecycler.gui.widgets.leftover_cores import LeftoverCores
from corecycler.power import coolercontrol as cc
from corecycler.power import core_limits, lact
from corecycler.tuner import persistence as tp
from tests.test_cores_before import pc  # noqa: F401
from tests.test_crash_attribution import BASELINES, BEST, _make_engine, _seed_hardened_validating, db  # noqa: F401

STOP_SCOPE = containment.stop_scope  # the shared set-up replaces it, so that no test stops a real one

# -- the run itself -----------------------------------------------------------


def test_a_run_cut_off_during_a_crash_hunt_can_be_continued(db, topo_dual_ccd_x3d, mock_backend):  # noqa: F811
    """ "hunting" is only the live label: what is saved stays a status that is offered."""
    eng = _make_engine(db, topo_dual_ccd_x3d, mock_backend)
    _seed_hardened_validating(eng, db, BEST, BASELINES)
    eng._forensics = lambda since, timeout=15.0: ([], True)
    eng._start_worker = lambda *a, **k: None
    sid = eng._session_id
    with patch("corecycler.tuner.engine._rebooted_since", return_value=True):
        eng.resume(sid)
    assert eng.status == "hunting" and tp.get_session(db, sid).hunting_core is not None
    assert [s.id for s in db.list_resumable_tuner_sessions()] == [sid]
    assert tp.pick_auto_resume_session(db).id == sid


def test_untested_values_are_named_also_without_a_history(pc):  # noqa: F811
    pc.crash()
    box = LeftoverCores(None, pc.smu)
    box.refresh()
    assert not box.isHidden() and "Still set" in box.text.text()
    box._put_back()
    assert "were put back" in box.text.text()


# -- the end of the app -------------------------------------------------------


@pytest.mark.parametrize("service_runs", [True, False])
def test_closing_leaves_the_clock_limit_of_a_service_run(monkeypatch, service_runs):
    restored = []
    monkeypatch.setattr(core_limits, "tuner_elsewhere", lambda *_: service_runs)
    monkeypatch.setattr(core_limits, "put_back", lambda *_: (True, ""))
    monkeypatch.setattr(freq_cap.FreqCapper, "restore", lambda _s: restored.append(1) or True)
    window = MagicMock(_worker=None)
    window._tuner_tab.needs_stop = False
    app_main._stop_everything(window)
    assert bool(restored) is not service_runs
    window.shut_down.assert_called_once()


def test_every_part_of_the_window_ends_also_when_one_fails():
    from corecycler.gui.main_window import MainWindow

    window = MagicMock(_shut=False)
    window._hw_monitor_tab.shutdown.side_effect = RuntimeError("stuck")
    MainWindow.shut_down(window)
    MainWindow.shut_down(window)
    for part in (window._co_reapplier.stop, window._fans_tab.shutdown, window._history_db.close, window._save_size):
        part.assert_called_once()


def test_a_manual_test_ended_by_a_logout_is_not_a_crash(monkeypatch):
    monkeypatch.setattr(core_limits, "tuner_elsewhere", lambda *_: True)
    monkeypatch.setattr(core_limits, "put_back", lambda *_: (True, ""))
    window = MagicMock()
    app_main._stop_everything(window)
    window._logger.on_test_stopped.assert_called_once()
    window._worker.scheduler.force_stop.assert_called_once()


APP = """
import os, signal, sys, threading
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialog, QWidget
from corecycler.main import _on_exit

class Tray(QWidget):
    def closeEvent(self, event):
        event.ignore()  # stays in the tray

app = QApplication(sys.argv)
window = Tray()
window.show()
lock = threading.Lock()

def clean_up():
    with lock:
        print("clean", flush=True)

_on_exit(app, clean_up)

def busy():
    with lock:  # the signal comes while this is held
        os.kill(os.getpid(), getattr(signal, sys.argv[1]))
        sum(range(1000))
    if sys.argv[2] == "dialog":
        QDialog().exec()

QTimer.singleShot(50, busy)
QTimer.singleShot(10000, lambda: os._exit(9))
sys.exit(app.exec())
"""


@pytest.mark.parametrize(("name", "state"), [("SIGTERM", "tray"), ("SIGHUP", "dialog"), ("SIGINT", "tray")])
def test_a_logout_ends_the_app_and_cleans_up_once(name, state):
    assert hasattr(signal, name)
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    done = subprocess.run([sys.executable, "-c", APP, name, state], capture_output=True, text=True, timeout=30, env=env)
    assert (done.returncode, done.stdout) == (0, "clean\n"), done.stderr


# -- the background service without a login ------------------------------------


@pytest.fixture
def service_cgroup(tmp_path, monkeypatch):
    """A stand-in cgroup tree handed to the background service."""
    own = tmp_path / "system.slice" / "corecycler-tuner.service"
    own.mkdir(parents=True)
    (own / "cgroup.procs").write_text("4242\n")
    monkeypatch.setattr(containment, "_CGROUPS", tmp_path)
    monkeypatch.setattr(containment, "_service_cgroup", lambda *_: own)
    monkeypatch.setattr(containment.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(containment, "_probe_cache", {})
    return own


def _status(cpus: str):
    return subprocess.CompletedProcess([], 0, f"Cpus_allowed_list:\t{cpus}\n", "")


def test_the_service_locks_cores_without_a_login(service_cgroup, monkeypatch):
    commands = []
    monkeypatch.setattr(containment.subprocess, "run", lambda cmd, **_: commands.append(cmd) or _status("0"))
    held = containment.contain((3, 2))
    assert (service_cgroup / "main" / "cgroup.procs").read_text() == "4242"
    assert (service_cgroup / "cgroup.subtree_control").read_text() == "+cpuset"
    lane = service_cgroup / f"{held.unit}.scope"
    assert (lane / "cpuset.cpus").read_text() == "2,3"
    assert held.prefix[:2] == ["/bin/sh", "-c"] and str(lane / "cgroup.procs") in held.prefix
    assert held.prefix[-3:] == ["--pdeathsig", "SIGKILL", "--"]
    assert not any("systemd-run" in word for cmd in commands for word in cmd)
    assert containment.lane_cgroup_parent() == "/system.slice/corecycler-tuner.service"
    STOP_SCOPE(held.unit)
    assert (lane / "cgroup.kill").read_text() == "1"


@pytest.mark.parametrize("fault", ["ignored", "not handed over"])
def test_a_service_that_cannot_lock_says_what_to_do(service_cgroup, monkeypatch, fault):
    monkeypatch.setattr(containment.subprocess, "run", lambda *_a, **_k: _status("0-15"))
    says = "did not keep a trial program"
    if fault == "not handed over":
        says = "off and on again"
        monkeypatch.setattr(containment, "_take_over", MagicMock(side_effect=PermissionError("cgroup.procs")))
    with pytest.raises(containment.ContainmentUnavailable, match=says):
        containment.contain((0,))


def test_a_lane_that_waits_for_its_test_is_not_removed(service_cgroup, monkeypatch):
    removed = []
    monkeypatch.setattr(containment.Path, "rmdir", lambda path: removed.append(path.name))
    clock = [1000.0]
    monkeypatch.setattr(containment.time, "monotonic", lambda: clock[0])
    containment._service_lane(service_cgroup, "corecycler-1-1", [0])
    containment._service_lane(service_cgroup, "corecycler-1-2", [1])
    assert removed == []
    clock[0] += containment._LANE_KEPT_S + 1
    containment._service_lane(service_cgroup, "corecycler-1-3", [2])
    assert sorted(removed) == ["corecycler-1-1.scope", "corecycler-1-2.scope"]


def test_a_program_started_during_the_hand_over_is_moved_too(tmp_path, monkeypatch):
    (tmp_path / "cgroup.procs").write_text("4242\n")
    real, tries = containment.Path.write_text, []

    def write(path, text):
        if path.name == "cgroup.subtree_control":
            tries.append(text)
            if len(tries) == 1:
                raise OSError(errno.EBUSY, "busy")
        return real(path, text)

    monkeypatch.setattr(containment.Path, "write_text", write)
    monkeypatch.setattr(containment.time, "sleep", lambda _s: None)
    containment._take_over(tmp_path)
    assert len(tries) == 2


def test_an_older_helper_is_not_asked_for_a_service_that_cannot_test(tmp_path, monkeypatch):
    from corecycler import service_install as si
    from tests.test_service_install import SPEC

    run = MagicMock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    service = si.TunerService(root=tmp_path, run=run)
    monkeypatch.setattr(service, "helper_too_old", lambda: True)
    assert service.enable(SPEC) == (False, si.HELPER_TOO_OLD)
    assert not service.unit_path.exists()
    service.unit_path.parent.mkdir(parents=True)
    service.unit_path.write_text(si.unit_text(SPEC).replace("Delegate=cpu cpuset memory pids\n", ""))
    assert service.start(SPEC) == (False, si.HELPER_TOO_OLD)
    run.assert_not_called()
    service.unit_path.write_text(si.unit_text(SPEC))  # already right: the helper has nothing to build
    assert service.start(SPEC)[0]


def test_a_payload_that_cannot_enter_its_lane_never_starts(tmp_path):
    marker = tmp_path / "started"
    prefix = containment._service_lane(tmp_path, "corecycler-1-1", [0])
    (tmp_path / "corecycler-1-1.scope" / "cgroup.procs").mkdir()  # writing to it fails
    assert subprocess.run([*prefix, "touch", str(marker)], capture_output=True).returncode != 0
    assert not marker.exists()


def test_only_the_background_service_uses_its_own_cgroup(tmp_path):
    (tmp_path / "self").mkdir()
    record = tmp_path / "self" / "cgroup"
    record.write_text("0::/user.slice/user-1000.slice/session-2.scope\n")
    assert containment._service_cgroup(tmp_path) is None
    for tail in ("", "/main"):
        record.write_text(f"0::/system.slice/corecycler-tuner.service{tail}\n")
        assert str(containment._service_cgroup(tmp_path)) == "/sys/fs/cgroup/system.slice/corecycler-tuner.service"


def test_the_unit_asks_for_its_own_cgroup():
    from corecycler.service_install import unit_text
    from tests.test_service_install import SPEC

    assert "\nDelegate=cpu cpuset memory pids\n" in unit_text(SPEC)


# -- the rest of two earlier fixes ---------------------------------------------


def test_a_fan_that_left_and_came_back_during_the_question_is_not_reset():
    class Box:
        def __init__(self, name):
            plan = SimpleNamespace(mode=cc.FIXED)
            self.fan, self.edited = SimpleNamespace(name=name, controllable=True, plan=plan), True
            self.drop_changes = MagicMock()

    asked, new, kept = Box("asked"), Box("new"), Box("kept")
    tab = SimpleNamespace(_boxes={"a": asked, "b": kept}, _applying=False, _apply=MagicMock(), _service=cc.State())

    def question(_driven, _edited):
        tab._boxes = {"a": new, "b": kept}
        return True

    tab._may_reset = question
    fans_tab.FansTab._all_auto(tab)
    assert [fan.name for fan, _ in tab._apply.call_args.args[0]] == ["kept"]
    new.drop_changes.assert_not_called()


def test_lact_that_stops_during_a_read_is_not_one_card_that_is_gone():
    from corecycler.gui.lact_tab import LactTab

    client = MagicMock()
    client.devices.return_value = [{"id": "card"}]
    client.read.side_effect = lact.LactUnavailable("LACT stopped")
    jobs = []
    tab = SimpleNamespace(
        _reading=False, _installing=False, _gpu="card", _client=client, _run=lambda _what, job: jobs.append(job)
    )
    LactTab.refresh(tab)
    with pytest.raises(lact.LactUnavailable):
        jobs[0]()
    client.read.side_effect = lact.LactError("this card only")
    assert isinstance(jobs[0]()[-1], lact.LactError)


def test_history_opens_also_when_the_last_minute_cannot_be_saved(monkeypatch):
    from corecycler.gui import hw_monitor_tab

    dialog = MagicMock()
    dialog.return_value.keep_days = 30
    monkeypatch.setattr(hw_monitor_tab, "HistoryDialog", dialog)
    me = MagicMock()
    me.settings.history_days = 30
    me.recorder.flush.side_effect = sqlite3.OperationalError("database is locked")
    hw_monitor_tab.MonitorController.show_history(me)
    dialog.return_value.exec.assert_called_once()
    assert "database is locked" in me.view.show_message.call_args.args[0]
