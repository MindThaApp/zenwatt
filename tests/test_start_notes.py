"""What ZenWatt found or put right at start is said on the first page, and a killed undervolt check leaves a record."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

if not hasattr(sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QApplication

from corecycler.engine import containment
from corecycler.gui import igpu_tab
from corecycler.gui.widgets import start_notes as sn
from corecycler.gui.widgets.leftover_cores import LeftoverCores
from corecycler.power import boot_profile, co_effect, igpu_boot
from corecycler.tuner.cores_before import CoresBefore
from tests.test_co_effect import Rig
from tests.test_co_effect import run as run_check
from tests.test_cores_before import Smu
from tests.test_main_window_wiring import _build, _shutdown_windows, db, no_modal  # noqa: F401
from tests.test_service_runner import _service, _settings

STOP_LEFTOVER = containment.stop_leftover_scopes  # the shared set-up replaces it


def test_the_bar_shows_each_line_once_and_can_be_closed():
    QApplication.instance() or QApplication([])
    bar = sn.StartNotes()
    bar.add("")
    assert bar.isHidden()
    bar.add("one")
    bar.add("two")
    bar.add("one")
    assert not bar.isHidden() and bar.text.text() == "one\ntwo"
    bar.close_btn.click()
    assert bar.isHidden()
    bar.add("late")
    assert bar.text.text() == "late"


@pytest.mark.parametrize(
    ("line", "said"),
    [
        (None, False),
        ("Lifted the per-core CPU clock limits left over from an earlier boot.", False),
        ("CPU clock limit 4000 MHz (Fmax below the firmware floor) kept in force.", False),
        ("Lifted the CPU clock limit 4000 MHz: it is from an earlier boot.", False),
        ("Restored CPU clock limits (scaling_max_freq) left capped by an earlier run.", True),
        ("CPU clock limits left capped by an earlier run could not be restored; see /x.", True),
    ],
)
def test_only_what_the_user_should_know_is_said(line, said):
    assert bool(sn.worth_saying(line)) is said


def test_a_skipped_boot_value_and_a_paused_check_are_said(monkeypatch):
    status = boot_profile.BootProfileStatus("Daily", core_co={0: -10})
    monkeypatch.setattr(boot_profile.BootProfile, "status", lambda _s: status)
    monkeypatch.setattr(boot_profile.BootProfile, "has_units", lambda _s: True)
    monkeypatch.setattr(boot_profile, "co_guard_tripped", lambda: True)
    monkeypatch.setattr(igpu_boot.IgpuBoot, "status", lambda _s: igpu_boot.BootStatus(True, 2600, paused=True))
    skipped, paused = sn.boot_notes()
    assert "skipped after a crash" in skipped and "is paused" in paused
    monkeypatch.setattr(boot_profile, "co_guard_tripped", lambda: False)
    monkeypatch.setattr(boot_profile, "zensmu_guard_tripped", lambda *_: False)
    monkeypatch.setattr(igpu_boot.IgpuBoot, "status", lambda _s: igpu_boot.BootStatus(True, 2600))
    assert sn.boot_notes() == []


def test_no_note_about_what_is_not_installed(monkeypatch):
    status = boot_profile.BootProfileStatus("Daily", core_co={0: -10})
    monkeypatch.setattr(boot_profile.BootProfile, "status", lambda _s: status)
    monkeypatch.setattr(boot_profile, "co_guard_tripped", lambda: True)
    for off in (igpu_boot.BootStatus(False, 2600, paused=True), igpu_boot.BootStatus(True, 2600, 0, paused=True)):
        monkeypatch.setattr(igpu_boot.IgpuBoot, "status", lambda _s, off=off: off)
        assert sn.boot_notes() == []


def test_the_window_says_that_a_stress_test_was_cut_off(monkeypatch, tmp_path, db):  # noqa: F811
    monkeypatch.setattr(db, "recover_incomplete_runs", lambda: [(1, "2026-01-01")])
    win = _build(monkeypatch, tmp_path, db=db)
    assert "stress test was cut off" in win.start_notes.text.text()


def test_the_igpu_page_hands_its_start_lines_to_the_bar():
    tab = SimpleNamespace(start_notes=[], _append=MagicMock())
    igpu_tab.IgpuTab._note(tab, "setting it to 0 failed")
    assert tab.start_notes == ["setting it to 0 failed"]
    tab._append.assert_called_once()


def test_a_run_in_the_service_shows_what_it_tests():
    assert igpu_tab._since({"value": -5, "kind": "soak", "started": time.time() - 180}) == "Testing -5 (soak) for 3 min"
    assert igpu_tab._since({"value": -5, "kind": "soak"}) == "Testing -5 (soak)"


def test_the_service_looks_for_leftovers_in_the_users_own_systemd(monkeypatch):
    calls = []

    def run(cmd, **_kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(containment.shutil, "which", lambda _n: "/usr/bin/systemctl")
    monkeypatch.setattr(containment.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(containment.os, "getuid", lambda: 1000)
    assert STOP_LEFTOVER(run) == ""
    assert calls[0][:4] == ["env", "XDG_RUNTIME_DIR=/run/user/1000", "/usr/bin/systemctl", "--user"]


# -- the undervolt check -------------------------------------------------------


@pytest.fixture
def smu(monkeypatch):
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(CoresBefore, "_boot_id", lambda _s: "boot-1")
    monkeypatch.setattr(CoresBefore, "_asleep_s", lambda _s: 0.0)
    smu = Smu([0, 1, 2])
    smu.live.update({0: -20, 1: -15, 2: 0})
    smu.set_co_offsets = lambda values: [c for c, v in values.items() if not smu.set_co_offset(c, v)]
    return smu


def test_a_killed_undervolt_check_can_be_put_back(smu):
    write = co_effect.RecordedWriter(smu)
    assert write({0: 0, 1: 0}) and write({0: -10, 1: 0})  # killed here
    box = LeftoverCores(None, smu)
    box.refresh()
    assert not box.isHidden() and "undervolt check" in box.text.text()
    box._put_back()
    assert smu.live == {0: -20, 1: -15, 2: 0}


def test_a_finished_undervolt_check_leaves_no_record(smu):
    write = co_effect.RecordedWriter(smu)
    write({0: 0, 1: 0})
    write({0: -20, 1: -15})
    write.done()
    assert CoresBefore().load() is None


def test_an_undervolt_check_leaves_the_record_of_an_earlier_run(smu):
    CoresBefore().begin(7, smu, [2])
    CoresBefore().writing(2, -30, 0)
    before = CoresBefore().load()
    write = co_effect.RecordedWriter(smu)
    write({0: -10})
    write({0: -20})
    write.done()
    after = CoresBefore().load()
    assert all(after[k] == before[k] for k in ("session", "before", "wrote", "finished", "first"))


def test_the_timed_re_apply_stays_out_of_an_undervolt_check(smu):
    from corecycler.smu.reapply import CoReapplier

    smu.trust_writes = True
    smu.reapply_shadow = MagicMock(return_value=True)
    write = co_effect.RecordedWriter(smu)
    write({0: -10})
    lock = co_effect.default_lock()
    try:
        assert CoReapplier(smu, 60)._send()
    finally:
        lock.unlock()
    smu.reapply_shadow.assert_not_called()


def test_a_killed_check_after_a_finished_tuning_can_be_put_back(smu):
    record = CoresBefore()
    record.begin(7, smu, [0])
    record.writing(0, -25, -20)
    smu.live[0] = -25
    record.end([0], keep=True)
    write = co_effect.RecordedWriter(smu)
    write({0: -30, 1: 0})  # killed here
    box = LeftoverCores(None, smu)
    box.refresh()
    assert not box.isHidden()
    box._put_back()
    assert smu.live == {0: -25, 1: -15, 2: 0}


def _check(smu, monkeypatch, **kw):
    """The whole check with its own writer, on a stand-in chip."""
    monkeypatch.setattr("corecycler.cli._build_smu", lambda *_a, **_k: smu)
    monkeypatch.setattr("corecycler.engine.topology.detect_topology", lambda: None)
    rig = Rig(power_gain=0.06)
    return run_check(rig, writer=None, **kw)


def test_a_check_puts_back_what_the_chip_held_and_leaves_no_record(smu, monkeypatch):
    _check(smu, monkeypatch, previous=lambda: {})  # -20 was set by another program: no file knows it
    assert smu.live == {0: -20, 1: -15, 2: 0} and CoresBefore().load() is None


def test_a_check_that_cannot_put_back_leaves_the_record(smu, monkeypatch):
    real = smu.set_co_offsets
    smu.set_co_offsets = lambda values: [0] if values == {0: -20} else real(values)
    res = _check(smu, monkeypatch, previous=lambda: {0: -20})
    assert res.warnings and CoresBefore().pending() and not CoresBefore().ours()


def test_the_bar_asks_zensmu_when_its_guard_cannot_be_seen(monkeypatch):
    status = boot_profile.BootProfileStatus("Daily", core_co={0: -10})
    monkeypatch.setattr(boot_profile.BootProfile, "status", lambda _s: status)
    monkeypatch.setattr(boot_profile.BootProfile, "has_units", lambda _s: True)
    monkeypatch.setattr(igpu_boot.IgpuBoot, "status", lambda _s: igpu_boot.BootStatus(False, None))
    monkeypatch.setattr(boot_profile, "co_guard_tripped", lambda: False)
    guard = MagicMock()
    guard.stat.side_effect = PermissionError
    monkeypatch.setattr(boot_profile, "ZENSMU_GUARD", guard)
    monkeypatch.setattr("corecycler.power.zensmu.ZenSmu.persist_status", lambda _s: {"boot_guard_tripped": True})
    assert "ZenSMU's boot guard" in sn.boot_notes()[0]


def test_the_service_stops_what_a_crashed_window_left(db, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(containment, "stop_leftover_scopes", lambda: "Stopped a load left by a crash.")
    _settings()
    _service(db, monkeypatch=monkeypatch)
    assert "Stopped a load left by a crash." in capsys.readouterr().out


START = """
import sys
from PySide6.QtWidgets import QApplication, QWidget
from corecycler import main
from corecycler.engine import containment, freq_cap
from corecycler.gui import main_window
from corecycler.gui.widgets import start_notes as sn

class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.start_notes = sn.StartNotes(self)
    def show_window(self): pass
    def show(self): pass

def ended():
    app = QApplication.instance()
    for _ in range(200):
        app.processEvents()
        app.thread().msleep(10)
        if "boot line" in windows[0].start_notes.text.text():
            break
    print(windows[0].start_notes.text.text())
    return 0

windows = []
main_window.MainWindow = lambda: windows.append(Window()) or windows[0]
freq_cap.restore_stale = lambda: "Restored CPU clock limits."
containment.stop_leftover_scopes = lambda: "Stopped a load."
sn.boot_notes = lambda: ["boot line"]
main._on_exit = main._install_exception_hooks = lambda *_: None
main._listen_for_launches = lambda *_: None
QApplication.exec = staticmethod(ended)
sys.argv = ["corecycler"]
sys.exit(main.main())
"""


def test_the_app_says_at_start_what_it_found(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run([sys.executable, "-c", START], env=env, capture_output=True, text=True, timeout=60)
    assert done.stdout.splitlines()[-3:] == ["Restored CPU clock limits.", "Stopped a load.", "boot line"], done.stderr
