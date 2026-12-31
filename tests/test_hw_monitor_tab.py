"""Hardware tab with Qt (offscreen): polling follows visibility, the pause works, the tab renders a snapshot."""

from __future__ import annotations

import sys as _sys
import threading
import time

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QApplication

from corecycler.monitor import limits
from corecycler.vendor.corex.app.poller import Poller
from corecycler.vendor.corex.core.model import Device, DeviceKind, Group, Kind, Reading, Snapshot
from tests import test_hw_monitor_logic as logic

_app = QApplication.instance() or QApplication([])


class FakeEngine:
    """Stands in for the sensor engine: counts samples, returns a fixed snapshot with power and cores."""

    def __init__(self):
        self.count = 0
        self.labels = {}
        self.closed = False
        self.threads: set[int] = set()

    def sample(self, now=None):
        self.count += 1
        self.threads.add(threading.get_ident())
        r = Reading
        cpu = Device("cpu", "Test CPU", DeviceKind.CPU).with_groups(
            [
                Group("Temperatures", (r("cpu/temp", "CPU (Tctl)", Kind.TEMP, 50.0),)),
                Group(
                    "Load",
                    (
                        r("cpu/load/total", "Total", Kind.LOAD, 10.0),
                        r("cpu/load/0", "T0", Kind.LOAD, 20.0),
                        r("cpu/load/1", "T1", Kind.LOAD, 5.0),
                    ),
                ),
                Group(
                    "Clocks", (r("cpu/clock/0", "T0", Kind.CLOCK, 3000.0), r("cpu/clock/1", "T1", Kind.CLOCK, 3100.0))
                ),
            ]
        )
        power = Device("power", "Power and limits", DeviceKind.SYSTEM).with_groups(
            [
                Group(
                    "Power split",
                    (
                        r("power/split/package", "Package", Kind.POWER, 20.0),
                        r("power/split/cpu", "CPU cores", Kind.POWER, 5.0),
                        r("power/split/gpu", "GPU", Kind.POWER, 3.0),
                        r("power/split/rest", "Memory & SoC", Kind.POWER, 12.0),
                    ),
                ),
                Group("CPU core power", (r("power/core/0", "Core 0", Kind.POWER, 2.5),)),
                Group(
                    "Power limits",
                    (
                        r("power/limit/stapm/value", "STAPM", Kind.POWER, 130.0),
                        r("power/limit/stapm/limit", "STAPM limit", Kind.POWER, 132.0),
                    ),
                ),
            ]
        )
        return Snapshot((cpu, power), time.time(), {"hwmon": True})

    def reset_minmax(self):
        pass

    def close(self):
        self.closed = True


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        _app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def make_tab(tmp_path, record=False, topology=None):
    from corecycler.gui.hw_monitor_tab import HardwareMonitorTab, MonitorController

    settings = tmp_path / "settings.json"
    if record:
        settings.write_text('{"record": true, "interval_s": 0.5}')
    engine = FakeEngine()
    telemetry = limits.TelemetryPoller(
        "zensmu", runner=lambda b: dict(logic.TestLimits.DATA), interval_s=0.05, min_interval_s=0.05
    )
    ctl = MonitorController(settings_path=settings, db_path=tmp_path / "h.db", engine=engine, telemetry=telemetry)
    tab = HardwareMonitorTab(topology=topology or logic.fake_topology(), controller=ctl)
    return tab, ctl, engine


def test_poller_pause_and_resume():
    eng = FakeEngine()
    p = Poller(eng, 0.02)
    p.start()
    assert wait_for(lambda: eng.count >= 2)
    p.set_paused(True)
    time.sleep(0.1)
    frozen = eng.count
    time.sleep(0.25)
    assert eng.count == frozen and p.paused
    p.set_paused(False)
    assert wait_for(lambda: eng.count > frozen)
    p.stop()
    assert eng.closed


def test_hidden_tab_reads_nothing(tmp_path):
    tab, ctl, engine = make_tab(tmp_path)
    _app.processEvents()
    time.sleep(0.1)
    assert ctl.poller is None and engine.count == 0 and not ctl.telemetry.running
    ctl.shutdown()


def test_shown_tab_polls_off_the_gui_thread_and_hiding_pauses(tmp_path):
    tab, ctl, engine = make_tab(tmp_path)
    tab.show()
    assert wait_for(lambda: engine.count >= 1)
    assert threading.get_ident() not in engine.threads  # never sampled on the GUI thread
    assert ctl.telemetry.running
    tab.hide()
    _app.processEvents()
    assert ctl.poller.paused and not ctl.telemetry.running
    time.sleep(0.15)
    frozen = engine.count
    time.sleep(0.3)
    assert engine.count == frozen
    tab.show()
    assert wait_for(lambda: engine.count > frozen)
    ctl.shutdown()
    assert engine.closed


def test_recording_keeps_sampling_while_hidden(tmp_path):
    tab, ctl, engine = make_tab(tmp_path, record=True)
    assert ctl.wants_polling()
    assert wait_for(lambda: engine.count >= 2)  # nothing shown, still sampling
    assert not tab.isVisible()
    ctl.shutdown()


def test_alerts_and_widget_keep_it_running(tmp_path):
    tab, ctl, engine = make_tab(tmp_path)
    assert not ctl.wants_polling()
    ctl.settings.alerts = {"cpu/temp": {"above": 90}}
    assert ctl.wants_polling()
    ctl.settings.alerts = {}
    ctl.set_widget_visible(True)
    assert ctl.wants_polling()
    ctl.set_widget_visible(False)
    assert not ctl.wants_polling()
    ctl.shutdown()


def test_tab_renders_power_cores_and_badge(tmp_path):
    tab, ctl, engine = make_tab(tmp_path)
    tab.resize(1100, 800)
    tab.show()
    panel = tab.panel
    assert wait_for(lambda: panel.table.rowCount() == 2)
    assert panel.split_card.isVisibleTo(tab) and "20.0 W" in panel.split_text.text()
    assert panel.limits_card.isVisibleTo(tab)
    assert panel.badge.text() == "power-limited"  # 130 of 132 W: within 3%
    assert panel.table.item(0, 1).text() == "3.10 GHz"  # highest clock of its two threads
    assert panel.table.item(0, 2).text() == "20 %"  # busiest thread
    assert panel.table.item(0, 3).text() == "2.5 W"
    assert "50" in panel.tctl.text()
    tab.pages.setCurrentIndex(1)  # the CoreX view builds and takes snapshots
    assert wait_for(lambda: tab.view.sidebar.count() >= 3)
    ctl.shutdown()


def test_panel_hides_what_the_machine_lacks(tmp_path):
    from corecycler.gui.power_panel import PowerPanel

    panel = PowerPanel(None)
    snap = Snapshot((Device("cpu", "CPU", DeviceKind.CPU),), time.time(), {})
    panel.refresh(snap)
    assert not panel.split_card.isVisibleTo(panel) or panel.split_card.isHidden()
    assert panel.split_card.isHidden() and panel.limits_card.isHidden() and panel.cores_card.isHidden()


def test_settings_and_history_live_under_the_monitor_folder(tmp_path, monkeypatch):
    from corecycler.config import paths

    monkeypatch.setattr(paths, "user_home", lambda: tmp_path)
    assert paths.monitor_config_dir() == tmp_path / ".config" / "corecycler" / "monitor"
    assert paths.monitor_data_dir() == tmp_path / ".local" / "share" / "corecycler" / "monitor"


def test_vendored_engine_needs_no_third_party_package():
    import corecycler.vendor.corex.ui.dashboard  # noqa: F401

    for banned in ("psutil", "numpy", "pyqtgraph", "pynvml", "distro", "colorama"):
        assert banned not in _sys.modules


def test_the_monitor_icons_are_not_written_to_a_shared_folder(monkeypatch, tmp_path):
    import tempfile

    from corecycler.vendor.corex.ui import theme

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    theme.apply()
    assert list(tmp_path.iterdir()) == [] and str(tmp_path) not in theme.STYLESHEET


def test_wants_polling_handles_deleted_overlay(tmp_path):
    import shiboken6

    tab, ctl, _engine = make_tab(tmp_path)
    try:
        shiboken6.delete(ctl.overlay)
        ctl.tab_visible = False
        assert ctl.wants_polling() is False
    finally:
        tab.shutdown()
