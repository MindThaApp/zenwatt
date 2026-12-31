"""LACT page and client against a stand-in service; the real one is never touched."""

from __future__ import annotations

import copy
import json
import socket
import sys as _sys
import threading

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtCore import QDeadlineTimer
from PySide6.QtWidgets import QApplication

from corecycler.gui import lact_tab
from corecycler.gui.lact_tab import LactTab
from corecycler.power import companion, lact

IGPU, CARD = "igpu", "card"
CONFIG = {
    "fan_control_enabled": True,
    "fan_control_settings": {"mode": "curve", "curve": {"60": 0.2, "80": 0.31, "100": 1.0}, "interval_ms": 500},
    "gpu_clock_offsets": {"0": -100},
    "voltage_offset": -30,
    "pmfw_options": {"zero_rpm": False},
}
STATS = {
    "fan": {"pwm_max": 255, "pwm_min": 51, "speed_current": 1500},
    "power": {"average": 20.0, "cap_current": 300.0, "cap_min": 210.0, "cap_max": 330.0},
    "temps": {"edge": {"current": 36.0}},
    "vram": {"total": 17179869184, "used": 1073741824},
    "busy_percent": 0,
}
CLOCKS = {
    "table": {
        "type": "amd",
        "value": {
            "kind": "rdna",
            "data": {
                "sclk_offset": -100,
                "voltage_offset": -30,
                "current_mclk_range": {"min": 97, "max": 1259},
                "od_range": {
                    "sclk_offset": {"min": -500, "max": 1000},
                    "mclk": {"min": 97, "max": 1500},
                    "voltage_offset": {"min": -200, "max": 0},
                },
            },
        },
    }
}


class FakeLact:
    def __init__(self, path):
        self.path = str(path)
        self.config = copy.deepcopy(CONFIG)
        self.pending = None
        self.sent: list[str] = []
        self.refuse = False
        self.gone: set[str] = set()  # cards a graphics reset took away
        self.unreadable: set[str] = set()
        self.about: dict[str, dict] = {}  # without an entry it answers like a version that does not know the question
        self.stats = copy.deepcopy(STATS)
        self.waits = False
        self.hiccup: set[str] = set()  # commands that fail for once, though this version has them
        self.written_to: list[str] = []
        self._server = socket.socket(socket.AF_UNIX)
        self._server.bind(self.path)
        self._server.listen()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            with conn:
                raw = conn.makefile("rb").readline()
                if raw:
                    conn.sendall(json.dumps(self._answer(json.loads(raw))).encode() + b"\n")

    def _answer(self, message):
        command, args = message["command"], message.get("args", {})
        self.sent.append(command)
        if command in self.hiccup:
            return {"status": "error", "data": {"description": "try again", "source": None}}
        data = None
        if command == "list_devices":
            data = [
                {"id": IGPU, "name": "Integrated", "device_type": "Integrated"},
                {"id": CARD, "name": "RX 9070", "device_type": "Dedicated"},
            ]
            data = [d for d in data if d["id"] not in self.gone]
        elif args.get("id") in self.gone:
            return {"status": "error", "data": {"description": "no such device", "source": None}}
        elif command == "device_stats" and args["id"] in self.unreadable:
            return {"status": "error", "data": {"description": "no answer from the card", "source": None}}
        elif command == "device_stats":
            data = self.stats if args["id"] == CARD else {"fan": {"control_enabled": False}, "power": {"current": 0.1}}
        elif command == "device_clocks_info":
            if args["id"] == IGPU:
                return {"status": "error", "data": {"description": "no clocks", "source": None}}
            data = CLOCKS
        elif command == "get_gpu_config":
            data = self.config if args["id"] == CARD else None
        elif command in ("system_info", "list_profiles"):
            if command not in self.about:
                return {"status": "error", "data": {"description": "Failed to deserialize", "source": None}}
            if command == "list_profiles" and "args" not in message:  # the real one insists
                source = {"description": "missing field `args`", "source": None}
                return {"status": "error", "data": {"description": "Failed to deserialize", "source": source}}
            data = self.about[command]
        elif command == "set_gpu_config" and self.waits:
            source = {"description": "There is an unconfirmed configuration change pending", "source": None}
            return {"status": "error", "data": {"description": "Failed to edit GPU config", "source": source}}
        elif command == "set_gpu_config":
            if self.refuse:
                source = {"description": "out of range", "source": None}
                return {"status": "error", "data": {"description": "Could not apply settings", "source": source}}
            self.written_to.append(args["id"])
            self.pending, self.config = self.config, args["config"]
            data = 5
        elif command == "confirm_pending_config":
            if args["command"] == "revert":
                self.config = self.pending
            self.pending = None
        return {"status": "ok", "data": data}

    def close(self):
        self._server.close()


@pytest.fixture(autouse=True)
def can_install(monkeypatch):
    """Whatever system runs the tests, the page sees one where LACT can be installed."""
    monkeypatch.setattr(lact_tab, "install_blocker", lambda: ("", True))


@pytest.fixture
def daemon(tmp_path):
    d = FakeLact(tmp_path / "lactd.sock")
    yield d
    d.close()


def _wait(done, ms=5000):
    deadline = QDeadlineTimer(ms)
    while not done():
        assert not deadline.hasExpired(), "timed out"
        QApplication.processEvents()


@pytest.fixture
def tab(daemon):
    QApplication.instance() or QApplication([])
    t = LactTab(lact.LactClient(daemon.path))
    t.show()
    _wait(lambda: t.message.isHidden())
    yield t
    t.shutdown()
    t.hide()


def _value(tab, key):
    return tab._rows[key][1].value()


def test_shows_the_dedicated_card_with_its_limits(tab):
    assert tab.gpu_combo.currentText().startswith("RX 9070")
    assert [_value(tab, k) for k in ("power_cap", "voltage_offset", "core_offset", "max_memory_clock")] == [
        300,
        -30,
        -100,
        1259,
    ]
    assert tab._rows["power_cap"][1].minimum() == 210 and tab._rows["power_cap"][1].maximum() == 330
    assert tab.fan_mode.currentText() == "Curve"
    assert {t: s.value() for t, s in tab._curve.items()} == {60: 20, 80: 31, 100: 100}
    assert tab._live["VRAM"].text() == "1.0 of 16.0 GB"


def test_looking_never_writes(tab, daemon):
    tab.refresh()
    _wait(lambda: not tab._reading)
    assert not tab.apply_btn.isEnabled()
    assert not {"set_gpu_config", "confirm_pending_config"} & set(daemon.sent)


def test_apply_and_keep_changes_only_what_was_touched(tab, daemon):
    tab._rows["power_cap"][1].setValue(250)
    tab.apply()
    _wait(lambda: tab._countdown.isActive())
    assert daemon.pending == CONFIG
    tab.keep_btn.click()
    _wait(lambda: daemon.pending is None)
    assert daemon.config == {**CONFIG, "power_cap": 250}


def test_revert_puts_the_old_settings_back(tab, daemon):
    tab._rows["voltage_offset"][1].setValue(-50)
    tab.apply()
    _wait(lambda: tab._countdown.isActive())
    tab.revert_btn.click()
    _wait(lambda: daemon.pending is None and not tab._reading and _value(tab, "voltage_offset") == -30)
    assert daemon.config == CONFIG


def test_no_answer_is_never_confirmed(tab, daemon):
    tab._rows["power_cap"][1].setValue(250)
    tab.apply()
    _wait(lambda: tab._countdown.isActive())
    tab._seconds_left = 1
    tab._tick()
    assert not tab._countdown.isActive()
    assert "previous settings" in tab.status.text()
    assert "confirm_pending_config" not in daemon.sent


def test_default_removes_the_value(tab, daemon):
    tab._rows["voltage_offset"][2].click()
    tab._rows["core_offset"][2].click()
    tab.apply()
    _wait(lambda: tab._countdown.isActive())
    assert "voltage_offset" not in daemon.config
    assert daemon.config["gpu_clock_offsets"] == {}


def test_a_refused_change_says_why(tab, daemon):
    daemon.refuse = True
    tab._rows["power_cap"][1].setValue(250)
    tab.apply()
    _wait(lambda: not tab._applying)
    assert tab.status.text() == "Not applied: Could not apply settings: out of range"
    assert not tab._countdown.isActive()


def test_a_falling_fan_curve_is_not_sent(tab, daemon):
    tab._curve[60].setValue(90)
    tab.apply()
    assert "slow down" in tab.status.text()
    assert "set_gpu_config" not in daemon.sent


def test_a_poll_does_not_overwrite_an_edit(tab):
    tab._rows["power_cap"][1].setValue(222)
    tab.refresh()
    _wait(lambda: not tab._reading)
    assert _value(tab, "power_cap") == 222


def test_locked_while_a_test_runs(tab, daemon):
    tab._is_busy = lambda: True
    tab._rows["power_cap"][1].setValue(250)
    assert not tab.apply_btn.isEnabled()
    tab.apply()
    assert "set_gpu_config" not in daemon.sent


def test_a_gpu_without_controls_shows_only_live_values(tab):
    tab.gpu_combo.setCurrentIndex(tab.gpu_combo.findData(IGPU))
    _wait(lambda: tab._gpu == IGPU and tab.settings_box.isHidden())
    assert tab.fan_box.isHidden()
    assert tab._live["Power"].text() == "0 W"


def test_the_page_survives_lact_going_away_and_coming_back(tab, daemon, tmp_path, monkeypatch):
    monkeypatch.setattr(lact.shutil, "which", lambda _n: None)
    tab._client.path = str(tmp_path / "gone")
    tab.refresh()
    _wait(lambda: not tab.message.isHidden())
    assert tab.message.text() == lact.NOT_INSTALLED
    tab._client.path = daemon.path
    tab.refresh()
    _wait(lambda: tab.message.isHidden())


def test_installed_but_stopped_says_how_to_start_it(tmp_path, monkeypatch):
    monkeypatch.setattr(lact.shutil, "which", lambda _n: "/usr/bin/lact")
    with pytest.raises(lact.LactUnavailable, match="not running") as e:
        lact.LactClient(str(tmp_path / "none")).devices()
    assert e.value.command == "sudo systemctl enable --now lactd"


def test_switching_the_fan_to_automatic_keeps_the_saved_curve():
    out = lact.merge(CONFIG, {"fan": {"mode": lact.FAN_AUTO, "speed": 0.5, "curve": {}}})
    assert out["fan_control_enabled"] is False
    assert out["fan_control_settings"] == CONFIG["fan_control_settings"]


# --- a card that disappears, such as during a graphics reset ---------------------------


def _read_again(tab):
    _wait(lambda: not tab._reading)
    tab.refresh()
    _wait(lambda: not tab._reading)


def test_changes_for_a_card_that_disappears_never_reach_the_other_one(tab, daemon):
    tab._rows["voltage_offset"][1].setValue(-60)
    daemon.gone = {CARD}
    _read_again(tab)
    tab.apply()
    _wait(lambda: not tab._applying)
    assert daemon.written_to == []
    assert tab._gpu == CARD and tab._changes == {} and not tab.apply_btn.isEnabled()
    assert "RX 9070" in tab.message.text() and not tab.message.isHidden()
    assert "dropped" in tab.status.text()
    assert tab.settings_box.isHidden() and tab.fan_box.isHidden()


def test_a_card_that_comes_back_shows_its_own_values(tab, daemon):
    tab._rows["voltage_offset"][1].setValue(-60)
    daemon.gone = {CARD}
    _read_again(tab)
    _read_again(tab)
    daemon.gone = set()
    _read_again(tab)
    assert tab.gpu_combo.currentText().startswith("RX 9070") and tab.message.isHidden()
    assert _value(tab, "voltage_offset") == -30 and not tab.settings_box.isHidden()
    assert "dropped" in tab.status.text()  # still said: the user may not have been looking


def test_another_card_can_be_chosen_while_one_is_gone(tab, daemon):
    daemon.gone = {CARD}
    _read_again(tab)
    assert tab.gpu_combo.currentIndex() == -1 and tab.gpu_combo.isEnabled()
    tab.gpu_combo.setCurrentIndex(tab.gpu_combo.findData(IGPU))
    _wait(lambda: tab.message.isHidden())
    assert tab._gpu == IGPU


def test_the_only_card_disappearing_does_not_lose_the_choice(tab, daemon):
    tab._rows["voltage_offset"][1].setValue(-60)
    daemon.gone = {CARD, IGPU}
    _read_again(tab)
    assert tab.content.isHidden() and tab._changes == {} and "dropped" in tab.message.text()
    daemon.gone = {CARD}
    _read_again(tab)
    assert tab._gpu == CARD and "RX 9070" in tab.message.text()


def test_an_unconfirmed_change_is_not_kept_when_its_card_disappears(tab, daemon):
    tab._rows["voltage_offset"][1].setValue(-60)
    tab.apply()
    _wait(lambda: tab._countdown.isActive())
    daemon.gone = {CARD}
    _read_again(tab)
    assert not tab._countdown.isActive() and tab.keep_btn.isHidden()
    assert "last change was not confirmed" in tab.status.text()
    assert "confirm_pending_config" not in daemon.sent


def test_nothing_can_be_changed_until_the_chosen_cards_own_values_are_shown(tab, daemon):
    _wait(lambda: not tab._reading)
    tab.gpu_combo.setCurrentIndex(tab.gpu_combo.findData(IGPU))
    assert not tab.settings_box.isEnabled() and not tab.fan_host.isEnabled()
    tab._rows["voltage_offset"][1].setValue(-60)
    tab.apply()
    _wait(lambda: not tab._reading and not tab._applying)
    assert daemon.written_to == [] and tab._changes == {}


@pytest.mark.parametrize("keep", [True, False])
def test_nothing_can_be_changed_until_keep_or_revert_is_answered(tab, daemon, monkeypatch, keep):
    tab._rows["power_cap"][1].setValue(250)
    tab.apply()
    _wait(lambda: tab._countdown.isActive() and not tab._reading)
    answer, confirm = threading.Event(), tab._client.confirm
    monkeypatch.setattr(tab._client, "confirm", lambda k: (answer.wait(5), confirm(k)))
    (tab.keep_btn if keep else tab.revert_btn).click()
    for w in (tab.keep_btn, tab.revert_btn, tab.apply_btn, tab.settings_box, tab.fan_host, tab.gpu_combo):
        assert not w.isEnabled()
    assert "Keeping" in tab.status.text() if keep else "previous settings" in tab.status.text()
    answer.set()
    _wait(lambda: tab.keep_btn.isHidden())
    assert tab.settings_box.isEnabled() and tab.gpu_combo.isEnabled()
    assert daemon.config.get("power_cap") == (250 if keep else None)


def test_a_failed_keep_says_so_and_frees_the_page(tab, daemon, monkeypatch):
    tab._rows["power_cap"][1].setValue(250)
    tab.apply()
    _wait(lambda: tab._countdown.isActive() and not tab._reading)

    def refused(_keep):
        raise lact.LactError("no pending config")

    monkeypatch.setattr(tab._client, "confirm", refused)
    tab.keep_btn.click()
    _wait(lambda: tab.keep_btn.isHidden())
    assert "no pending config" in tab.status.text() and tab.settings_box.isEnabled()


def test_a_card_that_cannot_be_read_leaves_the_others_to_choose(tab, daemon):
    tab._rows["voltage_offset"][1].setValue(-60)
    daemon.unreadable = {CARD}
    _read_again(tab)
    assert "RX 9070 (separate card) cannot be read: no answer from the card" in tab.message.text()
    assert not tab.message.isHidden()
    assert "dropped" in tab.status.text() and tab._changes == {} and tab.settings_box.isHidden()
    assert not tab.content.isHidden() and tab.gpu_combo.isEnabled() and tab._gpu == CARD
    tab.gpu_combo.setCurrentIndex(tab.gpu_combo.findData(IGPU))
    _wait(lambda: tab.message.isHidden())
    assert tab._gpu == IGPU and daemon.written_to == []


def test_a_change_on_its_way_is_not_called_dropped_when_lact_stops_answering(tab):
    _wait(lambda: not tab._reading)
    tab._rows["voltage_offset"][1].setValue(-60)
    tab._applying = True
    tab._on_finished("read", None, lact.LactUnavailable("stopped"))
    assert "not confirmed" in tab.message.text() and "dropped" not in tab.message.text()
    tab._on_finished("apply", 5, None)
    assert "not confirmed" in tab.status.text() and not tab._countdown.isActive()


def test_the_status_does_not_promise_a_dropped_change(tab):
    _wait(lambda: not tab._reading)
    tab._rows["voltage_offset"][2].click()
    assert "on Apply" in tab.status.text()
    tab._on_finished("read", None, lact.LactUnavailable("stopped"))
    assert "on Apply" not in tab.status.text() and "dropped" in tab.status.text()


@pytest.mark.parametrize(
    ("device", "label"),
    [
        (
            {"id": "1002:7550-1002:0000-0000:05:00.0", "name": "RX 9070", "device_type": "Dedicated"},
            "RX 9070 (separate card, 05:00.0)",
        ),
        (
            {"id": "1002:164E-1002:164E-0000:10:00.0", "name": "Radeon Graphics", "device_type": "Integrated"},
            "Radeon Graphics (built into the processor, 10:00.0)",
        ),
        ({"id": "odd", "name": None}, "odd"),
    ],
)
def test_a_card_says_which_one_it_is(device, label):
    assert lact.card_label(device) == label


def test_the_page_says_which_card_it_shows(tab):
    assert tab.gpu_combo.currentText() == "RX 9070 (separate card)"
    tab.gpu_combo.setCurrentIndex(tab.gpu_combo.findData(IGPU))
    assert tab.gpu_combo.currentText() == "Integrated (built into the processor)"


# --- what LACT says about itself ---------------------------------------------------------


def _about(daemon, version="0.10.2", overclocking=True, profile=None, switches=False):
    daemon.about = {
        "system_info": {"version": version, "amdgpu_overdrive_enabled": overclocking},
        "list_profiles": {"profiles": {}, "current_profile": profile, "auto_switch": switches},
    }


def _told(tab):
    _read_again(tab)
    return "" if tab.notices.isHidden() else tab.notices.text()


def _nothing_can_be_changed(tab, daemon):
    tab._rows["power_cap"][1].setValue(250)
    tab.apply()
    locked = not (tab.settings_box.isEnabled() or tab.fan_host.isEnabled() or tab.apply_btn.isEnabled())
    return locked and not tab._applying and "set_gpu_config" not in daemon.sent


def test_nothing_is_told_without_reason(tab, daemon):
    assert _told(tab) == "" and tab.settings_box.isEnabled()  # a version that does not know the questions
    _about(daemon)
    assert _told(tab) == "" and tab.settings_box.isEnabled() and tab.command_row.isHidden()


def test_a_too_old_lact_is_only_shown(tab, daemon):
    _about(daemon, "0.9.4")
    assert "0.9.4 is too old" in _told(tab) and lact.PAGE in tab.notices.text()
    assert _nothing_can_be_changed(tab, daemon) and tab._live["Load"].text() == "0 %"


def test_a_newer_lact_works_and_says_so(tab, daemon):
    _about(daemon, "0.11.0")
    assert "0.11.0 is newer" in _told(tab) and tab.settings_box.isEnabled()


def test_the_active_profile_of_lact_is_named(tab, daemon):
    _about(daemon, profile="Quiet")
    assert "Quiet" in _told(tab) and tab.settings_box.isEnabled()


def test_settings_are_locked_while_lact_switches_profiles(tab, daemon):
    _about(daemon, profile="Quiet", switches=True)
    assert lact.SWITCHES in _told(tab) and _nothing_can_be_changed(tab, daemon)


def test_lact_that_began_to_switch_since_the_last_look_is_not_written_to(tab, daemon):
    tab._rows["power_cap"][1].setValue(250)
    _about(daemon, switches=True)
    tab.apply()
    _wait(lambda: not tab._applying)
    _wait(lambda: not tab._reading)
    assert "switches its profiles" in tab.status.text() and "dropped" in tab.status.text()
    assert daemon.written_to == [] and _value(tab, "power_cap") == 300
    assert not (tab.settings_box.isEnabled() or tab.fan_host.isEnabled() or tab.apply_btn.isEnabled())
    tab.refresh()
    _wait(lambda: not tab._reading)
    assert "switches its profiles" in tab.status.text()  # the next reading does not replace the reason


def test_overclocking_support_that_is_off_is_told(tab, daemon):
    _about(daemon, overclocking=False)
    assert "Overclocking support is off" in _told(tab) and tab.settings_box.isEnabled()


def test_a_question_waiting_in_lacts_own_window_is_told(tab, daemon):
    daemon.waits = True
    tab._rows["power_cap"][1].setValue(250)
    tab.apply()
    _wait(lambda: not tab._applying)
    assert tab.status.text() == f"Not applied: {lact.WAITING}" and not tab._countdown.isActive()


def test_what_the_fan_curve_follows_is_named(tab, daemon):
    assert tab.follows.text() == "The curve follows: GPU temperature" and not tab.follows.isHidden()
    daemon.config["fan_control_settings"]["temperature_key"] = "junction"
    _read_again(tab)
    assert tab.follows.text() == "The curve follows: Hotspot"
    daemon.stats["fan"]["temperature_range"] = [25, 100]  # the firmware runs the curve and takes no sensor
    _read_again(tab)
    assert "The card itself chooses" in tab.follows.text()
    tab.fan_mode.setCurrentIndex(tab.fan_mode.findData(lact.FAN_AUTO))
    assert tab.follows.isHidden()


def test_a_changed_curve_keeps_the_temperature_it_follows(tab, daemon):
    daemon.config["fan_control_settings"]["temperature_key"] = "junction"
    _read_again(tab)
    tab._curve[60].setValue(25)
    tab.apply()
    _wait(lambda: not tab._applying)
    assert daemon.config["fan_control_settings"]["temperature_key"] == "junction"


def test_a_card_fan_set_in_two_places_is_told(tab, monkeypatch):
    tab.set_cooler_cards(("Radeon",))
    assert "CoolerControl also set the fan of Radeon" in tab.notices.text() and not tab.notices.isHidden()
    monkeypatch.setattr(lact.service_state, "fancontrol_runs", lambda: True)
    assert "Radeon" in _told(tab) and "fancontrol" in tab.notices.text()


def test_a_stopped_lact_offers_its_start_command(tab, tmp_path, monkeypatch):
    monkeypatch.setattr(lact.shutil, "which", lambda _n: "/usr/bin/lact")
    tab._client.path = str(tmp_path / "gone")
    _read_again(tab)
    assert tab.message.text() == lact.NOT_RUNNING and tab.command_row.command.text() == lact.START_COMMAND
    tab.command_row.copy_btn.click()
    tab.command_row.copy_btn.click()
    assert QApplication.clipboard().text() == lact.START_COMMAND and tab.message.text() == lact.NOT_RUNNING
    assert tab.command_row.copy_btn.text() == "Copied"
    monkeypatch.setattr(lact.shutil, "which", lambda _n: None)
    _read_again(tab)
    assert tab.message.text() == lact.NOT_INSTALLED and tab.command_row.command.text().endswith("install.sh card")


def test_an_outage_does_not_repeat_what_was_said_about_the_last_one(tab, daemon, tmp_path):
    tab._rows["power_cap"][1].setValue(250)
    for dropped in (True, False):
        tab._client.path = str(tmp_path / "gone")
        _read_again(tab)
        assert ("dropped" in tab.message.text()) is dropped
        tab._client.path = daemon.path
        _read_again(tab)


def test_a_lock_drops_what_was_not_applied(tab, daemon):
    tab._rows["power_cap"][1].setValue(250)
    _about(daemon, switches=True)
    _read_again(tab)
    assert _value(tab, "power_cap") == 300 and tab._changes == {} and "dropped" in tab.status.text()


def test_a_lock_leaves_the_question_to_keep_a_change(tab, daemon):
    tab._rows["power_cap"][1].setValue(250)
    tab.apply()
    _wait(lambda: tab._countdown.isActive())
    _about(daemon, switches=True)
    _read_again(tab)
    assert tab.revert_btn.isEnabled() and not tab.revert_btn.isHidden() and "Keep these" in tab.status.text()


def test_the_amd_driver_is_not_blamed_for_a_card_of_another_maker(tab, daemon):
    _about(daemon, overclocking=False)
    tab._gpu = tab._shown = "10DE:2704-1462:5110-0000:09:00.0"
    tab._service = tab._client.state()
    tab._show_service()
    assert tab.notices.isHidden()


def test_the_temperature_of_the_curve_can_be_copied_while_locked(tab, daemon):
    _about(daemon, switches=True)
    _read_again(tab)
    assert tab.follows.isEnabled() and not tab.fan_host.isEnabled()


@pytest.mark.parametrize(
    ("command", "state"),
    [("list_profiles", {"switches": True}), ("system_info", {"version": "0.9.4"})],
)
def test_one_failed_answer_does_not_unlock(tab, daemon, command, state):
    _about(daemon, **state)
    assert _told(tab)
    daemon.hiccup = {command}
    assert _told(tab) and _nothing_can_be_changed(tab, daemon)
    with pytest.raises(lact.LactError):
        tab._client.apply(CARD, {"power_cap": 250})
    assert daemon.written_to == []
    daemon.hiccup = set()
    _about(daemon)
    assert _told(tab) == "" and tab.settings_box.isEnabled()


def test_a_version_without_the_question_is_not_held_to_an_older_answer(tab, daemon):
    _about(daemon, switches=True)
    assert _told(tab)
    daemon.about = {}
    assert _told(tab) == "" and tab.settings_box.isEnabled()


def test_the_menu_entry_can_be_switched_in_every_state(tab, monkeypatch, tmp_path):
    system = tmp_path / "system/applications"
    system.mkdir(parents=True)
    (system / companion.LACT.entry).write_text("[Desktop Entry]\nName=LACT\n")
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_DIRS", str(system.parent))
    monkeypatch.setattr(lact.shutil, "which", lambda n: f"/usr/bin/{n}")
    menu, open_ = tab.app_row.menu_btn, tab.open_btn
    tab._show_app(answers=True)
    assert menu.text() == "Hide from app menu" and not open_.isHidden() and tab.app_row.install_btn.isHidden()
    menu.click()
    assert companion.entry_state(companion.LACT) == companion.HIDDEN
    tab._show_unavailable(lact.LactUnavailable(lact.NOT_RUNNING, lact.START_COMMAND))
    assert menu.text() == "Show in app menu" and open_.isHidden()  # opening it would only show an error
    menu.click()
    assert companion.entry_state(companion.LACT) == companion.SHOWN
    (system / companion.LACT.entry).unlink()
    monkeypatch.setattr(lact.shutil, "which", lambda _n: None)
    tab._show_unavailable(lact.LactUnavailable(lact.NOT_INSTALLED))
    assert menu.isHidden() and open_.isHidden()


def test_open_lact_error_clears_on_success_or_when_open_disappears(tab, monkeypatch, tmp_path):
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "empty"))
    monkeypatch.setattr(lact.shutil, "which", lambda n: f"/usr/bin/{n}" if n == "lact" else None)
    tab._show_app(answers=True)
    should_fail = [True]

    def fake_popen(*_a, **_k):
        if should_fail[0]:
            raise OSError("not executable")

    monkeypatch.setattr(lact_tab.subprocess, "Popen", fake_popen)
    tab._open_lact()
    assert "Could not open LACT" in tab.app_row.note.text()
    should_fail[0] = False
    tab._open_lact()
    assert tab.app_row.note.text() == ""

    should_fail[0] = True
    tab._open_lact()
    assert "Could not open LACT" in tab.app_row.note.text()
    monkeypatch.setattr(lact.shutil, "which", lambda _n: None)
    tab._show_app(answers=False)
    assert tab.app_row.note.text() == "" and tab.app_row.isHidden()


_real_blocker = lact_tab.install_blocker


def _not_installed(tab, tmp_path, monkeypatch):
    monkeypatch.setattr(lact.shutil, "which", lambda _n: None)
    tab._client.path = str(tmp_path / "gone")
    _read_again(tab)


def test_the_install_button_is_only_there_without_lact(tab, tmp_path, monkeypatch):
    assert tab.install_btn.isHidden()
    _not_installed(tab, tmp_path, monkeypatch)
    assert not tab.install_btn.isHidden() and tab.install_btn.isEnabled()
    assert tab.install_btn.text() == "Install LACT" and "password" in tab.install_btn.toolTip()
    monkeypatch.setattr(lact.shutil, "which", lambda _n: "/usr/bin/lact")
    _read_again(tab)
    assert tab.message.text() == lact.NOT_RUNNING and tab.install_btn.isHidden()


@pytest.mark.parametrize("terminal_works", [True, False])
def test_when_lact_cannot_be_installed_the_page_says_why(tab, tmp_path, monkeypatch, terminal_works):
    monkeypatch.setattr(lact_tab, "install_blocker", lambda: ("No package here.", terminal_works))
    _not_installed(tab, tmp_path, monkeypatch)
    assert tab.install_btn.isHidden() and "No package here." in tab.message.text()
    assert tab.command_row.isHidden() is not terminal_works


def test_no_install_while_a_test_runs(tab, tmp_path, monkeypatch):
    tab._is_busy = lambda: True
    _not_installed(tab, tmp_path, monkeypatch)
    assert not tab.install_btn.isEnabled() and "Wait" in tab.install_btn.toolTip()


@pytest.mark.parametrize("works", [True, False])
def test_installing_lact(tab, tmp_path, monkeypatch, works):
    _not_installed(tab, tmp_path, monkeypatch)
    ran, release, hidden = [], threading.Event(), []

    def run(step, timeout):
        ran.append(step)
        release.wait(5)
        if not works:
            raise RuntimeError("E: no space")
        monkeypatch.setattr(lact.shutil, "which", lambda _n: "/usr/bin/lact")
        tab._client.path = daemon_path

    daemon_path = tab._client.path.replace("gone", "lactd.sock")
    monkeypatch.setattr(lact_tab, "installer_step", run)
    monkeypatch.setattr(lact_tab.companion, "hide", lambda app: hidden.append(app))
    tab.install_btn.click()
    assert not tab.install_btn.isEnabled() and "Installing LACT" in tab.message.text()
    tab.install()  # a second time does nothing
    release.set()
    _wait(lambda: not tab._installing and not tab._reading)
    assert ran == ["card"]
    if works:
        _wait(lambda: tab.message.isHidden())
        assert hidden == [companion.LACT] and tab.install_btn.isHidden()
        assert tab.install_status.text().startswith("LACT is installed.")
    else:
        assert tab.install_status.text() == "LACT was not installed: E: no space" and not hidden
        assert tab.install_btn.isEnabled()


@pytest.mark.parametrize(
    ("missing", "said"),
    [("", ""), ("script", "no installer"), ("apt-get", "apt-get"), ("system", "no LACT package"), ("pkexec", "pkexec")],
)
def test_what_stops_an_install(monkeypatch, tmp_path, missing, said):
    monkeypatch.setattr(lact_tab, "LACT_UNIT", tmp_path / "lactd.service")
    script = None if missing == "script" else tmp_path / "install.sh"
    monkeypatch.setattr(lact_tab.service_state, "install_script", lambda: script)
    monkeypatch.setattr(lact_tab.shutil, "which", lambda n: None if n == missing else f"/usr/bin/{n}")
    monkeypatch.setattr(lact_tab, "_card_supported", lambda _s: missing != "system")
    why, terminal_works = _real_blocker()
    assert (said in why) if said else why == ""
    assert terminal_works is (missing in ("", "pkexec"))


def test_no_test_starts_during_the_install_and_none_runs_when_it_begins(tab, tmp_path, monkeypatch):
    from corecycler.gui import start_guard

    _not_installed(tab, tmp_path, monkeypatch)
    busy, ran, seen = [False], [], []
    tab._is_busy = lambda: busy[0]
    monkeypatch.setattr(lact_tab, "installer_step", lambda step, timeout: ran.append(step))
    real = tab._ask_busy

    def ask():
        seen.append(start_guard.reason())
        busy[0] = True  # a test in the background service began since the click
        return real()

    tab._ask_busy = ask
    tab.install()
    _wait(lambda: not tab._installing and not tab._reading)
    assert not ran and "a test or tuning runs now" in tab.install_status.text()
    assert seen == ["LACT is being installed. Wait until that is done."] and start_guard.reason() == ""
