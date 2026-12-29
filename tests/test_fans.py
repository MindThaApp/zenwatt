"""Fans page and CoolerControl client against a stand-in service; real fans are never touched."""

from __future__ import annotations

import json
import stat
import subprocess
import sys as _sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtCore import QDeadlineTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from corecycler.config import settings
from corecycler.gui import fans_tab
from corecycler.gui.fans_tab import FansTab
from corecycler.power import companion
from corecycler.power import coolercontrol as cc
from corecycler.power import service_state

real_load_token = cc.load_token  # before conftest replaces it
GOOD = "cc_good"
BOARD, CPU, CARD = "board/1", "cpu", "card"
SPEED = {"min_duty": 0, "max_duty": 100, "fixed_enabled": True, "extension": None}


def channel(label=None, speed=SPEED):
    return {"label": label, "speed_options": speed, "lighting_modes": [], "lcd_modes": [], "lcd_info": None}


DEVICES = [
    {
        "uid": BOARD,
        "type": "Hwmon",
        "name": "board",
        "info": {
            "channels": {
                "fan1": channel(),
                "fan2": channel("Rear"),
                "fan3": channel(speed={**SPEED, "fixed_enabled": False}),
                "light": channel(speed=None),
            },
            "temps": {"temp1": {"label": "temp1", "number": 1}},
        },
    },
    {"uid": CPU, "type": "CPU", "name": "Ryzen", "info": {"temps": {"Tctl": {"label": "Tctl", "number": 1}}}},
    {"uid": CARD, "type": "GPU", "name": "Radeon", "info": {"channels": {"fan1": channel()}, "temps": {}}},
]
STATUS = [
    {
        "uid": BOARD,
        "status_history": [
            {
                "temps": [{"name": "temp1", "temp": 35.0}],
                "channels": [{"name": "fan1", "rpm": 1500, "duty": 30.0}, {"name": "fan2", "rpm": 0}],
            }
        ],
    },
    {"uid": CPU, "status_history": [{"temps": [{"name": "Tctl", "temp": 80.0}]}]},
]


class Service:
    def __init__(self):
        self.settings: dict[str, dict] = {}
        self.profiles: dict[str, dict] = {"0": {"uid": "0", "name": "Default", "p_type": "Default"}}
        self.labels: dict[str, str | None] = {}
        self.functions = [{"uid": "0"}]
        self.writes: list[tuple[str, str]] = []
        self.logins = 0
        self.fail: dict[str, tuple[int, bytes]] = {}
        # What it says about itself; without an entry it answers like a version that does not know the question.
        self.about: dict[str, object] = {"/handshake": {"shake": True, "safe_mode": False}, "/stress-test": {}}
        self.card_held: list[dict] = []
        self.forgets = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def _any(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else None
                status, reply = outer.answer(self.command, self.path, body, self.headers.get("Authorization"))
                self.send_response(status)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            do_GET = do_PUT = do_POST = _any  # noqa: N815

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def answer(self, method, path, body, auth):
        for part, reply in self.fail.items():
            if part in f"{method} {path}":
                return reply
        if path == "/handshake":
            return 200, json.dumps(self.about[path]).encode()
        self.logins += 1
        if auth != f"Bearer {GOOD}":
            return 401, b'{"error": "Invalid Credentials"}'
        if method == "GET" and path in self.about:
            return 200, json.dumps(self.about[path]).encode()
        if method == "GET" and path in ("/health", "/settings", "/power-profiles", "/devices/health", "/stress-test"):
            return 404, b""
        if method != "GET":
            self.writes.append((method, path))
        name = path.split("/settings/")[-1].split("/")[0]
        if path == "/devices":
            return 200, json.dumps({"devices": DEVICES}).encode()
        if path == "/status":
            return 200, json.dumps({"devices": STATUS}).encode()
        if path == "/functions":
            return 200, json.dumps({"functions": self.functions}).encode()
        if path == "/profiles":
            if method == "GET":
                return 200, json.dumps({"profiles": list(self.profiles.values())}).encode()
            assert (method == "PUT") == (body["uid"] in self.profiles)
            self.profiles[body["uid"]] = body
        elif path.endswith("/settings"):
            held = [{"channel_name": n, **s} for n, s in self.settings.items()]
            held = held if "board%2F1" in path else self.card_held
            return 200, json.dumps({"settings": held}).encode()
        elif path.endswith("/overrides"):
            self.labels[path.split("/channels/")[1].split("/")[0]] = body["label"]
        elif self.forgets:
            pass
        elif path.endswith("/reset"):
            self.settings.pop(name, None)
        else:
            self.settings[name] = body
        return 200, b""


@pytest.fixture
def service():
    s = Service()
    yield s
    s.server.shutdown()
    s.server.server_close()


@pytest.fixture
def client(service, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "CONFIG_DIR", tmp_path / "conf")
    c = cc.CoolerControl(port=service.port)
    c.set_token(GOOD)
    return c


@pytest.fixture
def tab(client):
    page = FansTab(client)
    yield page
    page.hide()
    page.shutdown()


def wait(done, ms=5000):
    deadline = QDeadlineTimer(ms)
    while not done():
        assert not deadline.hasExpired(), "timed out"
        QApplication.processEvents()


def opened(tab):
    tab.show()
    wait(lambda: tab._boxes)
    return {b.fan.channel: b for b in tab._boxes.values()}


def pick(box, mode):
    box.mode.setCurrentIndex(box.mode.findData(mode))


def by_name(client):
    return {f.channel: f for f in client.read()[0]}


# -- client -----------------------------------------------------------------


def test_reading_lists_board_fans_and_temperatures(client):
    fans, temps = client.read()
    assert [(f.name, f.rpm, f.duty, f.controllable) for f in fans] == [
        ("Fan 1", 1500, 30.0, True),  # a turning fan comes first
        ("Rear", 0, None, True),
        ("Fan 3", None, None, False),
    ]
    assert all(f.plan == cc.Plan() for f in fans)
    assert [(t.label, t.celsius) for t in temps] == [("Ryzen: Tctl", 80.0), ("board: temp1", 35.0)]


def test_fixed_curve_and_automatic_go_there_and_back(client, service):
    fan = by_name(client)["fan1"]
    client.apply(fan, cc.Plan(cc.FIXED, speed=60))
    assert service.settings["fan1"] == {"speed_fixed": 60}
    assert by_name(client)["fan1"].plan == cc.Plan(cc.FIXED, speed=60)

    curve = cc.Plan(cc.CURVE, curve=dict(cc.DEFAULT_CURVE), source=(CPU, "Tctl"))
    client.apply(fan, curve)
    client.apply(fan, curve)  # the second time updates the profile
    assert by_name(client)["fan1"].plan == curve
    saved = service.profiles[fan.profile_uid]
    assert saved["speed_profile"][-1] == [90.0, 100] and saved["function_uid"] == "0"

    client.apply(fan, cc.Plan())
    assert "fan1" not in service.settings
    assert by_name(client)["fan1"].plan == cc.Plan()


def test_a_curve_always_ends_at_full_speed(client, service):
    fan = by_name(client)["fan1"]
    client.apply(fan, cc.Plan(cc.CURVE, curve=dict.fromkeys(cc.CURVE_TEMPS, 30), source=(CPU, "Tctl")))
    saved = service.profiles[fan.profile_uid]
    assert saved["speed_profile"][-1] == [90.0, 100] and saved["function_uid"] == "0"


def test_another_profile_is_named_and_left_alone(client, service):
    service.profiles["mine"] = {"uid": "mine", "name": "Quiet", "p_type": "Graph", "speed_profile": [[30, 20]]}
    service.settings = {"fan1": {"profile_uid": "mine"}, "fan2": {"profile_uid": "0"}}
    fans = by_name(client)
    assert fans["fan1"].plan == cc.Plan(cc.OTHER, other="Quiet")
    assert fans["fan2"].plan == cc.Plan()


@pytest.mark.parametrize(
    ("plan", "words"),
    [
        (cc.Plan(cc.FIXED, speed=10), "at least 20%"),
        (cc.Plan(cc.CURVE, curve={40: 10, 90: 100}, source=(CPU, "Tctl")), "at least 20%"),
        (cc.Plan(cc.CURVE, curve={40: 60, 50: 40, 90: 100}, source=(CPU, "Tctl")), "must not slow down"),
        (cc.Plan(cc.CURVE), "choose which temperature"),
    ],
)
def test_unsafe_plans_are_refused_before_anything_is_sent(client, service, plan, words):
    fan = by_name(client)["fan1"]
    with pytest.raises(cc.FansError, match=words):
        client.apply(fan, plan)
    assert service.writes == []


def test_a_setting_that_did_not_stick_is_an_error(client, service):
    fan = by_name(client)["fan1"]
    service.forgets = True
    with pytest.raises(cc.FansError, match="did not keep"):
        client.apply(fan, cc.Plan(cc.FIXED, speed=60))


def test_a_refused_token_is_tried_once_only(client, service):
    client.set_token("cc_wrong")
    for _ in range(4):
        with pytest.raises(cc.FansUnavailable) as e:
            client.read()
        assert (e.value.state, str(e.value)) == (cc.NO_TOKEN, cc.REJECTED)
    assert service.logins == 1


def test_missing_stopped_and_silent_services_are_told_apart(client, monkeypatch):
    client.set_token("")
    with pytest.raises(cc.FansUnavailable, match="permission once"):
        client.read()
    client.port = 1
    monkeypatch.setattr(cc, "SERVICE", "/nonexistent")
    monkeypatch.setattr(cc.shutil, "which", lambda _n: None)
    with pytest.raises(cc.FansUnavailable) as e:
        client.read()
    assert e.value.state == cc.NOT_INSTALLED
    monkeypatch.setattr(cc.shutil, "which", lambda _n: "/usr/bin/coolercontrold")
    with pytest.raises(cc.FansUnavailable) as e:
        client.read()
    assert e.value.state == cc.NOT_RUNNING

    def hang(*_a, **_k):
        raise TimeoutError

    monkeypatch.setattr(cc.http.client.HTTPConnection, "request", hang)
    with pytest.raises(cc.FansUnavailable, match="did not answer: TimeoutError"):
        client.read()


@pytest.mark.parametrize(
    ("reply", "words"),
    [
        ((403, b""), "too few rights"),
        ((500, b'{"error": "disk full"}'), "disk full"),
        ((502, b"<html>"), "error 502 and gave no reason.*journalctl -u coolercontrold"),
        ((200, b"<html>"), "does not understand"),
        ((200, b"[]"), "does not understand.*version"),
    ],
)
def test_bad_answers_become_plain_errors(client, service, reply, words):
    service.fail["GET /devices"] = reply
    with pytest.raises(cc.FansError, match=words):
        client.read()


def test_the_token_file_is_private_and_replaces_the_old_one(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "CONFIG_DIR", tmp_path / "conf")
    assert real_load_token() == ""
    cc.save_token("one")
    cc.token_path().with_suffix(".new").write_text("left over")
    cc.save_token("two")
    assert real_load_token() == "two"
    assert stat.S_IMODE(cc.token_path().stat().st_mode) == 0o600
    assert [p.name for p in cc.token_path().parent.iterdir()] == [cc.TOKEN_FILE]


def test_the_install_command_names_the_real_script(monkeypatch, tmp_path):
    assert service_state.install_command("fans").endswith("install.sh fans")
    monkeypatch.setattr(service_state, "__file__", str(tmp_path / "a" / "b" / "c" / "x.py"))
    assert service_state.install_command("fans") == ""


# -- page -------------------------------------------------------------------


def answer(monkeypatch, button, meanwhile=lambda: None):
    """Answers every question with ``button``; returns the texts asked."""
    asked = []

    def question(_parent, _title, text, _buttons, default):
        asked.append(text)
        assert default == fans_tab.QMessageBox.StandardButton.No
        meanwhile()
        return getattr(fans_tab.QMessageBox.StandardButton, button)

    monkeypatch.setattr(fans_tab.QMessageBox, "question", question)
    return asked


def test_a_fan_that_goes_away_during_the_question_is_skipped(tab, service, monkeypatch):
    service.settings = {"fan1": {"speed_fixed": 50}, "fan2": {"speed_fixed": 60}}
    opened(tab)
    key = next(k for k in tab._boxes if "fan1" in k)
    answer(monkeypatch, "Yes", lambda: tab._boxes.pop(key).setParent(None))
    tab.auto_btn.click()
    wait(lambda: not tab._applying)
    assert service.settings == {"fan1": {"speed_fixed": 50}}


def test_a_fan_set_elsewhere_during_the_question_is_left_alone(tab, service, monkeypatch):
    """It was asked about its unapplied change only."""
    service.settings = {"fan1": {"speed_fixed": 50}}
    box = opened(tab)
    pick(box["fan2"], cc.FIXED)

    def set_elsewhere():
        service.settings["fan2"] = {"speed_fixed": 80}
        tab.refresh()
        wait(lambda: not tab._reading)

    answer(monkeypatch, "Yes", set_elsewhere)
    tab.auto_btn.click()
    wait(lambda: not tab._applying and "fan1" not in service.settings)
    assert service.settings == {"fan2": {"speed_fixed": 80}}


def test_the_page_shows_fans_and_applies_a_change(tab, service, monkeypatch):
    box = opened(tab)
    fan1 = box["fan1"]
    assert fan1.title() == "Fan 1" and fan1.now.text() == "1,500 RPM  ·  30%"
    assert "nothing connected" in box["fan2"].now.text()
    assert "cannot be controlled" in box["fan3"].now.text() and box["fan3"].mode.isHidden()
    assert not tab.apply_btn.isEnabled() and not tab.auto_btn.isEnabled()

    pick(fan1, cc.FIXED)
    fan1.speed.setValue(70)
    assert not fan1.speed.isHidden() and fan1.points_host.isHidden() and tab.apply_btn.isEnabled()
    tab.refresh()
    wait(lambda: not tab._reading)
    assert fan1.speed.value() == 70  # a refresh does not undo typing
    tab.apply_btn.click()
    wait(lambda: tab.status.text() == fans_tab.KEPT and not tab._reading)
    assert service.settings == {"fan1": {"speed_fixed": 70}}
    assert not tab.apply_btn.isEnabled() and tab.auto_btn.isEnabled()

    pick(box["fan2"], cc.FIXED)  # not applied: dropped by the next button
    asked = answer(monkeypatch, "No")
    tab.auto_btn.click()
    assert "Give Fan 1 back" in asked[0] and "dropped too: Rear." in asked[0]
    assert service.settings == {"fan1": {"speed_fixed": 70}} and not tab._applying
    assert box["fan2"].mode.currentData() == cc.FIXED and box["fan2"].edited
    answer(monkeypatch, "Yes")
    tab.auto_btn.click()
    wait(lambda: not service.settings and not tab._applying and not tab._reading)
    assert box["fan2"].mode.currentData() == cc.AUTO


def test_a_curve_follows_the_cpu_and_full_speed_is_fixed(tab, service):
    fan1 = opened(tab)["fan1"]
    pick(fan1, cc.CURVE)
    assert fan1.source.currentText() == "Ryzen: Tctl (80 °C)"
    assert not fan1.points[90].isEnabled() and fan1.points[90].value() == 100
    fan1.points[40].setValue(90)
    tab.apply_btn.click()
    assert "must not slow down" in tab.status.text() and not service.writes
    fan1.points[40].setValue(35)
    tab.apply_btn.click()
    wait(lambda: tab.status.text() == fans_tab.KEPT and not tab._reading)
    assert fan1.fan.plan.curve[40] == 35 and fan1.fan.plan.source == (CPU, "Tctl")


def test_undo_drops_changes_and_another_profile_stays(tab, service):
    service.profiles["mine"] = {"uid": "mine", "name": "Quiet"}
    service.settings = {"fan1": {"profile_uid": "mine"}}
    fan1 = opened(tab)["fan1"]
    assert fan1.mode.currentText() == "CoolerControl: Quiet" and not fan1.edited
    pick(fan1, cc.FIXED)
    tab.undo_btn.click()
    assert fan1.mode.currentText() == "CoolerControl: Quiet" and not tab.undo_btn.isEnabled()
    pick(fan1, cc.AUTO)
    tab.apply_btn.click()
    wait(lambda: not service.settings and not tab._applying and not tab._reading)
    assert fan1.mode.findData(cc.OTHER) < 0


def test_a_failed_fan_is_named_and_keeps_its_change(tab, service):
    box = opened(tab)
    for b in (box["fan1"], box["fan2"]):
        pick(b, cc.FIXED)
    service.fail["fan2/manual"] = (403, b"")
    tab.apply_btn.click()
    wait(lambda: "Not applied" in tab.status.text() and not tab._applying)
    assert "Rear: This access token may only read" in tab.status.text()
    assert not box["fan1"].edited and box["fan2"].edited


def test_connecting_with_a_wrong_then_a_right_token(tab, client, service):
    client.set_token("")
    tab.show()
    wait(lambda: not tab.connect_box.isHidden())
    assert tab.content.isHidden() and tab.command_row.isHidden() and not tab.connect_btn.isEnabled()
    tab._connect()  # nothing typed: nothing happens
    tab.token.setText("cc_wrong")
    tab.connect_btn.click()
    wait(lambda: cc.NOT_ACCEPTED in tab.status.text() and not tab._applying)
    before = tab._client._refused, len(tab.token.text())
    for _ in range(3):  # sent once only: repeated bad logins lock everyone out
        tab.connect_btn.click()
        wait(lambda: not tab._applying)
    assert before == (False, 8) and tab._client.token == ""
    assert not cc.token_path().exists() and not tab.connect_box.isHidden()
    tab.token.setText(GOOD)
    tab.connect_btn.click()
    wait(lambda: tab._boxes)
    assert service.logins == 11  # the wrong one once, then one full reading
    assert real_load_token() == GOOD and tab.token.text() == "" and tab.connect_box.isHidden()


def test_a_missing_and_a_stopped_service_offer_their_command(tab, client, monkeypatch):
    client.port = 1
    monkeypatch.setattr(client, "_installed", lambda: False)
    tab.show()
    wait(lambda: tab.message.text() == cc.TEXT[cc.NOT_INSTALLED])
    assert tab.command.text().endswith("install.sh fans") and tab.connect_box.isHidden()
    monkeypatch.setattr(client, "_installed", lambda: True)
    tab.refresh()
    wait(lambda: tab.message.text() == cc.TEXT[cc.NOT_RUNNING])
    tab.copy_btn.click()
    assert QApplication.clipboard().text() == cc.START_COMMAND and "Copied" in tab.status.text()
    client._installed = lambda: False
    tab.refresh()  # other trouble: the line about the copied command goes
    wait(lambda: tab.message.text() == cc.TEXT[cc.NOT_INSTALLED])
    assert tab.status.text() == ""


def test_a_new_token_that_cannot_be_tried_leaves_the_old_one(client):
    before, client.port = client.token, 1
    with pytest.raises(cc.FansUnavailable) as e:
        client.connect("cc_other")
    assert e.value.state != cc.NO_TOKEN and client.token == before


def test_a_new_fan_appears_and_an_empty_apply_does_nothing(tab, service, monkeypatch):
    opened(tab)
    tab.apply()
    assert service.writes == [] and tab.status.text() == ""
    more = json.loads(json.dumps(DEVICES))
    more[0]["info"]["channels"]["fan6"] = channel()
    monkeypatch.setitem(globals(), "DEVICES", more)
    tab.refresh()
    wait(lambda: len(tab._boxes) == 4)


def test_no_fans_says_so(tab, client, monkeypatch):
    monkeypatch.setattr(client, "look", lambda: ([], [], cc.State()))
    tab.show()
    wait(lambda: "found no case or CPU fans" in tab.message.text())
    assert tab.command_row.isHidden() and tab.connect_box.isHidden()


def test_renaming(tab, service, monkeypatch):
    fan1 = opened(tab)["fan1"]
    monkeypatch.setattr(QInputDialog, "getText", lambda *_a, **_k: ("CPU", True))
    fan1.rename_btn.click()
    wait(lambda: not tab._applying)
    assert service.labels == {"fan1": "CPU"}
    service.fail["/overrides"] = (403, b"")
    fan1.rename_btn.click()
    wait(lambda: "Not renamed" in tab.status.text())


def test_open_starts_coolercontrol_or_says_why_not(tab, monkeypatch):
    started = []
    monkeypatch.setattr(fans_tab.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(fans_tab.subprocess, "Popen", lambda cmd, **_k: started.append(cmd))
    tab._open()
    assert started == [["coolercontrol"]]

    def gone(*_a, **_k):
        raise OSError("no such file")

    monkeypatch.setattr(fans_tab.subprocess, "Popen", gone)
    tab._open()
    assert "Could not open CoolerControl" in tab.status.text()


def test_without_the_desktop_app_open_shows_the_page_in_the_browser(tab, monkeypatch):
    pages, answer = [], [True, "Opened"]
    monkeypatch.setattr(fans_tab.shutil, "which", lambda _n: None)
    monkeypatch.setattr(fans_tab.zenwatt_profile, "open_page", lambda url: pages.append(url) or tuple(answer))
    opened(tab)
    assert not tab.open_btn.isHidden() and "browser" in tab.open_btn.toolTip()
    tab.open_btn.click()
    assert pages == ["http://127.0.0.1:11987"] and tab.status.text() == ""
    answer[:] = False, "xdg-open is not installed; the page is http://127.0.0.1:11987"
    tab.connect_open_btn.click()
    assert "http://127.0.0.1:11987" in tab.status.text()


@pytest.fixture
def pc_with(monkeypatch, tmp_path):
    """Which programs this PC has, with a stand-in home and system menu."""
    system = tmp_path / "system/applications"
    system.mkdir(parents=True)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_DIRS", str(system.parent))
    monkeypatch.setattr(cc, "SERVICE", str(tmp_path / "coolercontrold"))
    has: set[str] = set()

    def put(*names):
        has.clear()
        has.update(names)
        entry = system / companion.COOLERCONTROL.entry
        if "coolercontrol" in has:
            entry.write_text("[Desktop Entry]\nName=CoolerControl\n")
        else:
            entry.unlink(missing_ok=True)
        (tmp_path / "coolercontrold").write_text("")

    monkeypatch.setattr(fans_tab.shutil, "which", lambda n: f"/usr/bin/{n}" if n in has else None)
    return put


def row(tab):
    r = tab.app_row
    return [b.text() for b in (r.install_btn, r.menu_btn, r.open_btn) if not b.isHidden()] if not r.isHidden() else []


def test_what_is_offered_for_coolercontrol_in_every_state(tab, client, service, monkeypatch, pc_with):
    pc_with("pkexec", "apt-get")
    opened(tab)
    assert row(tab) == ["Install desktop app", "Open CoolerControl"]
    pc_with("apt-get")  # no way to ask for the password
    tab._show_app()
    assert row(tab) == ["Open CoolerControl"]
    pc_with("pkexec", "apt-get", "coolercontrol")
    tab._show_app()
    assert row(tab) == ["Hide from app menu", "Open CoolerControl"]
    tab._show_problem(cc.SAFE_MODE)  # its own window is where that is repaired
    assert "Open CoolerControl" in row(tab)
    tab._show_problem(cc.FansUnavailable(cc.NOT_RUNNING))
    assert row(tab) == ["Hide from app menu"]
    tab._show_problem(cc.FansUnavailable(cc.NO_TOKEN))
    assert row(tab) == ["Hide from app menu"] and not tab.connect_open_btn.isHidden()  # opened from the box
    pc_with()
    tab._show_problem(cc.FansUnavailable(cc.NOT_INSTALLED))
    assert row(tab) == []


def test_the_menu_entry_goes_and_comes_back(tab, pc_with):
    pc_with("coolercontrol")
    opened(tab)
    entry = companion.user_entry(companion.COOLERCONTROL)
    tab.app_row.menu_btn.click()
    assert entry.exists() and tab.app_row.menu_btn.text() == "Show in app menu"
    assert "no longer in your app menu" in tab.app_row.note.text()
    tab.app_row.menu_btn.click()
    assert not entry.exists() and tab.app_row.menu_btn.text() == "Hide from app menu"
    assert "is in your app menu" in tab.app_row.note.text()
    entry.write_text("mine")
    tab._show_app()
    assert not tab.app_row.menu_btn.isEnabled() and "your own" in tab.app_row.menu_btn.toolTip()
    assert tab.app_row.note.text() == ""


def test_change_token_does_not_show_duplicate_open_button(tab, pc_with):
    pc_with("coolercontrol")
    opened(tab)
    tab.token_btn.click()
    assert not tab.connect_box.isHidden()
    assert not tab.open_btn.isHidden() and tab.connect_open_btn.isHidden()
    tab._show_problem(cc.FansUnavailable(cc.NO_TOKEN))
    assert tab.open_btn.isHidden() and not tab.connect_open_btn.isHidden()


@pytest.mark.parametrize("works", [True, False])
def test_installing_the_desktop_app(tab, pc_with, monkeypatch, works):
    pc_with("pkexec", "apt-get")
    opened(tab)
    ran = []

    def run(argv, **_k):
        ran.append(argv)
        assert "Wait" in tab.app_row.install_btn.toolTip() and not tab.app_row.install_btn.isEnabled()
        if works:
            pc_with("pkexec", "apt-get", "coolercontrol")
        return subprocess.CompletedProcess(argv, 0 if works else 1, "", "" if works else "E: no space\nerror: above")

    monkeypatch.setattr(fans_tab.subprocess, "run", run)
    monkeypatch.setattr(QMessageBox, "question", lambda *_a: QMessageBox.StandardButton.No)
    tab.app_row.install_btn.click()
    assert not ran
    monkeypatch.setattr(QMessageBox, "question", lambda *_a: QMessageBox.StandardButton.Yes)
    tab.app_row.install_btn.click()
    wait(lambda: not tab._applying)
    assert ran[0][:2] == ["pkexec", "/bin/bash"] and ran[0][3:] == ["fans-app", "--as-root"]
    assert ("It is in your app menu" if works else "not installed: E: no space") in tab.status.text()
    assert ("Install desktop app" in row(tab)) is not works


# -- settings made outside ZenWatt, and sensors that go away ------------------


def zenwatt_profile(service, points, channel="fan1", source=(CPU, "Tctl")):
    uid = f"{cc.PROFILE_PREFIX}{BOARD[:16]}-{channel}"
    service.profiles[uid] = {
        "uid": uid,
        "name": "ZenWatt Fan 1",
        "p_type": points.get("p_type", "Graph"),
        "speed_profile": [[float(x), y] for x, y in points.items() if x != "p_type"],
        "temp_source": {"device_uid": source[0], "temp_name": source[1]},
    }
    return uid


@pytest.mark.parametrize(
    "points",
    [
        {40: 0, 50: 10, 60: 20, 70: 30, 80: 40, 90: 40},
        {**cc.DEFAULT_CURVE, 90: 40},
        {**cc.DEFAULT_CURVE, 40: 0},
        {**cc.DEFAULT_CURVE, 50: 90},
        {**cc.DEFAULT_CURVE, "p_type": "Fixed"},
        {40.4: 30, 50: 40, 60: 55, 70: 75, 80: 100, 90: 100},
    ],
)
def test_a_curve_changed_outside_is_not_shown_as_a_safe_one(tab, client, service, points):
    service.settings = {"fan1": {"profile_uid": zenwatt_profile(service, points)}}
    assert by_name(client)["fan1"].plan.mode == cc.OTHER
    fan1 = opened(tab)["fan1"]
    assert fan1.mode.currentText() == "CoolerControl: ZenWatt Fan 1" and fan1.points_host.isHidden()
    assert "changed outside ZenWatt" in fan1.notice.text() and not fan1.notice.isHidden()


def test_a_curve_borrowed_from_another_fan_is_not_shown_as_its_own(client, service):
    service.settings = {"fan2": {"profile_uid": zenwatt_profile(service, cc.DEFAULT_CURVE)}}
    assert by_name(client)["fan2"].plan == cc.Plan(cc.OTHER, other="ZenWatt Fan 1")


def test_a_stopped_fan_shows_its_real_speed(tab, service):
    service.settings = {"fan1": {"speed_fixed": 0}}
    fan1 = opened(tab)["fan1"]
    assert fan1.speed.value() == 0 and not fan1.edited
    assert "below 20%" in fan1.notice.text()
    fan1.speed.setValue(10)
    tab.apply_btn.click()
    assert "at least 20%" in tab.status.text() and service.writes == []
    fan1.speed.setValue(60)
    tab.apply_btn.click()
    wait(lambda: tab.status.text() == fans_tab.KEPT and not tab._reading)
    assert fan1.speed.minimum() == 20
    assert "below" not in fan1.notice.text() and "however hot" in fan1.notice.text()


def test_a_fan_with_a_high_minimum_starts_at_a_speed_it_allows(tab, monkeypatch):
    more = json.loads(json.dumps(DEVICES))
    more[0]["info"]["channels"]["fan1"]["speed_options"]["min_duty"] = 60
    monkeypatch.setitem(globals(), "DEVICES", more)
    fan1 = opened(tab)["fan1"]
    pick(fan1, cc.FIXED)
    assert fan1.speed.value() == 60 and "below" not in fan1.notice.text() and fan1.problem() == ""


def test_all_automatic_right_after_apply_leaves_no_fan_out(tab, service, monkeypatch):
    service.settings = {"fan2": {"speed_fixed": 60}}
    box = opened(tab)
    pick(box["fan1"], cc.FIXED)
    monkeypatch.setattr(tab, "refresh", lambda: None)  # the next read is still on its way
    tab.apply_btn.click()
    wait(lambda: tab.status.text() == fans_tab.KEPT)
    pick(box["fan1"], cc.AUTO)
    assert box["fan1"].edited
    answer(monkeypatch, "Yes")
    tab.auto_btn.click()
    wait(lambda: not tab._applying)
    assert service.settings == {}


def test_a_half_typed_speed_survives_the_next_reading(tab, service):
    service.settings = {"fan1": {"speed_fixed": 50}}
    fan1 = opened(tab)["fan1"]
    QTest.qWait(50)  # the window has settled, so the focus stays
    fan1.speed.setFocus()
    assert fan1.speed.hasFocus()
    fan1.speed.lineEdit().setText("7 %")
    tab.refresh()
    wait(lambda: not tab._reading)
    assert fan1.speed.lineEdit().text() == "7 %"


@pytest.mark.parametrize(
    ("plan", "words"),
    [
        (cc.Plan(cc.OTHER, other="Quiet"), "how it should run"),
        (cc.Plan(cc.CURVE, curve={}, source=(CPU, "Tctl")), "no points"),
        (cc.Plan(cc.CURVE, curve={40: 30, 95: 100}, source=(CPU, "Tctl")), "above 90"),
        (cc.Plan(cc.CURVE, curve={40: 30, 60: 120}, source=(CPU, "Tctl")), "at most 100%"),
        (cc.Plan(cc.FIXED, speed=101), "at most 100%"),
    ],
)
def test_plans_that_make_no_sense_are_never_sent(client, service, plan, words):
    with pytest.raises(cc.FansError, match=words):
        client.apply(by_name(client)["fan1"], plan)
    assert service.writes == [] and list(service.profiles) == ["0"]


def test_a_fan_that_cannot_be_controlled_is_never_written(client, service):
    for plan in (cc.Plan(), cc.Plan(cc.FIXED, speed=60)):
        with pytest.raises(cc.FansError, match="cannot be controlled"):
            client.apply(by_name(client)["fan3"], plan)
    assert service.writes == []


def test_a_profile_that_is_gone_leaves_the_list(tab, service):
    service.profiles["mine"] = {"uid": "mine", "name": "Quiet"}
    service.settings = {"fan1": {"profile_uid": "mine"}}
    fan1 = opened(tab)["fan1"]
    pick(fan1, cc.FIXED)
    service.settings.clear()
    tab.refresh()
    wait(lambda: not tab._reading)
    assert fan1.mode.findData(cc.OTHER) < 0 and fan1.mode.currentData() == cc.FIXED and fan1.edited


def with_cpu(monkeypatch, *names, type_="CPU", chip="Intel"):
    """The board first, then a processor with these sensors."""
    cpu = {"uid": CPU, "type": type_, "name": chip, "info": {"temps": {n: {"label": n, "number": 1} for n in names}}}
    monkeypatch.setitem(globals(), "DEVICES", [DEVICES[0], cpu])
    now = {"uid": CPU, "status_history": [{"temps": [{"name": n, "temp": 70.0} for n in names]}]}
    monkeypatch.setitem(globals(), "STATUS", [STATUS[0], now])


@pytest.mark.parametrize(
    ("names", "type_", "first"),
    [
        (("Core 0", "Package id 0"), "CPU", "Package id 0"),
        (("Tccd1", "Tdie"), "CPU", "Tdie"),
        (("temp1",), "CPU", "temp1"),
        (("Tdie",), "Hwmon", "Tdie"),
    ],
)
def test_the_processor_temperature_comes_first(client, monkeypatch, names, type_, first):
    with_cpu(monkeypatch, *names, type_=type_)
    temps = client.read()[1]
    assert (temps[0].device, temps[0].name) == (CPU, first)


def test_without_a_processor_sensor_the_user_has_to_choose(tab, service, monkeypatch):
    monkeypatch.setitem(globals(), "DEVICES", [DEVICES[0]])
    fan1 = opened(tab)["fan1"]
    pick(fan1, cc.CURVE)
    assert fan1.source.currentIndex() == -1 and "Choose which temperature" in fan1.notice.text()
    tab.apply_btn.click()
    assert "choose which temperature" in tab.status.text() and service.writes == []


def test_a_sensor_that_goes_away_is_not_swapped_for_another(tab, client, service, monkeypatch):
    fan1 = opened(tab)["fan1"]
    pick(fan1, cc.CURVE)
    fan1.source.setCurrentIndex(fan1._find_source((BOARD, "temp1")))
    board = json.loads(json.dumps(DEVICES[0]))
    board["info"]["temps"] = {}
    monkeypatch.setitem(globals(), "DEVICES", [board, *DEVICES[1:]])
    for _ in range(2):  # a second poll must not pick one either
        tab.refresh()
        wait(lambda: not tab._reading)
        assert fan1.source.currentIndex() == -1 and "Choose which temperature" in fan1.notice.text()
    tab.apply_btn.click()
    assert "choose which temperature" in tab.status.text() and service.writes == []


def test_a_running_curve_without_its_sensor_says_so(tab, service):
    uid = zenwatt_profile(service, cc.DEFAULT_CURVE, source=("gone", "temp9"))
    service.settings = {"fan1": {"profile_uid": uid}}
    fan1 = opened(tab)["fan1"]
    assert fan1.source.currentIndex() == -1 and "is missing" in fan1.notice.text()


def test_a_sensor_without_a_reading_cannot_drive_a_curve(tab, service, monkeypatch):
    monkeypatch.setitem(globals(), "STATUS", [STATUS[0]])
    fan1 = opened(tab)["fan1"]
    pick(fan1, cc.CURVE)
    assert fan1.source.currentIndex() == -1
    fan1.source.setCurrentIndex(fan1._find_source((CPU, "Tctl")))
    assert fan1.source.currentText() == "Ryzen: Tctl (no reading)" and "no reading" in fan1.notice.text()
    tab.apply_btn.click()
    assert "no reading" in tab.status.text() and service.writes == []


# -- tokens, answers and page states ------------------------------------------


def test_a_token_that_may_only_read_can_be_replaced(tab, service):
    fan1 = opened(tab)["fan1"]
    assert tab.connect_box.isHidden()
    tab.token_btn.click()
    assert not tab.connect_box.isHidden() and not tab.content.isHidden()
    tab.token_btn.click()
    assert tab.connect_box.isHidden()
    service.fail["fan1/manual"] = (403, b"")
    pick(fan1, cc.FIXED)
    tab.apply_btn.click()
    wait(lambda: "only read" in tab.status.text() and not tab._reading)
    assert not tab.connect_box.isHidden() and not tab.content.isHidden()
    service.fail.clear()
    tab.token.setText(GOOD)
    tab.connect_btn.click()
    wait(lambda: tab.status.text() == "Connected.")
    assert tab.connect_box.isHidden() and fan1.edited  # the change is still there to apply


def test_a_wrong_new_token_leaves_the_working_one(tab, client, service):
    opened(tab)
    tab.token_btn.click()
    tab.token.setText("cc_wrong")
    tab.connect_btn.click()
    wait(lambda: cc.NOT_ACCEPTED in tab.status.text() and not tab._reading)
    assert client.token == GOOD and not tab.content.isHidden()


@pytest.mark.parametrize("token", ["\u201ccc_good\u201d", "cc\u2014good", "cc good", "cc\ngood"])
def test_a_token_with_odd_characters_can_be_corrected(tab, client, service, token):
    client.set_token("")
    tab.show()
    wait(lambda: not tab.connect_box.isHidden())
    monkey = client.connect
    with pytest.raises(cc.FansUnavailable, match="not a CoolerControl token"):
        monkey(token)
    assert service.logins == 0 and client.token == ""
    client.set_token(token)  # as a damaged file would give it
    with pytest.raises(cc.FansUnavailable) as e:
        client.read()
    assert e.value.state == cc.NO_TOKEN
    tab.token.setText(token.replace("\n", " "))
    tab.connect_btn.click()
    wait(lambda: "not a CoolerControl token" in tab.status.text() and not tab._reading)
    assert not tab.connect_box.isHidden() and service.logins == 0


def test_a_token_that_cannot_be_saved_still_works_and_says_so(tab, client, monkeypatch):
    client.set_token("")
    tab.show()
    wait(lambda: not tab.connect_box.isHidden())

    def full(_token):
        raise OSError("No space left on device")

    monkeypatch.setattr(cc, "save_token", full)
    tab.token.setText(GOOD)
    tab.connect_btn.click()
    wait(lambda: tab._boxes)
    assert "could not be saved: No space left" in tab.status.text() and not tab.content.isHidden()


@pytest.mark.parametrize("path", ["GET /functions", "GET /profiles", "GET /devices/board"])
@pytest.mark.parametrize("reply", [b"{}", b"", b"[1]", b'{"functions": [1], "profiles": [1], "settings": [1]}'])
def test_an_odd_answer_while_applying_is_a_plain_error(client, service, path, reply):
    fan = by_name(client)["fan1"]
    service.fail[path] = (200, reply)
    with pytest.raises(cc.FansError, match="does not understand"):
        client.apply(fan, cc.Plan(cc.CURVE, source=(CPU, "Tctl")))


def test_a_crash_while_applying_is_told_and_frees_the_page(tab, client, monkeypatch):
    fan1 = opened(tab)["fan1"]

    def broken(*_a):
        raise RuntimeError("boom")

    monkeypatch.setattr(client, "apply", broken)
    pick(fan1, cc.FIXED)
    tab.apply_btn.click()
    wait(lambda: "boom" in tab.status.text() and not tab._applying)
    assert fan1.edited


def test_a_crash_halfway_still_names_the_fans_that_changed(tab, client, service, monkeypatch):
    boxes = opened(tab)
    settled(tab)
    for box in (boxes["fan1"], boxes["fan2"]):
        pick(box, cc.FIXED)
    real, order = client.apply, []

    def second_breaks(fan, plan):
        order.append(fan.name)
        if len(order) == 2:
            raise RuntimeError("boom")
        real(fan, plan)

    monkeypatch.setattr(client, "apply", second_breaks)
    tab.apply_btn.click()
    settled(tab)
    text = tab.status.text()
    assert f"Applied: {order[0]}." in text and f"{order[1]} may already use its new setting, but boom." in text


def test_an_applied_setting_shows_at_once(tab):
    """"All fans automatic" changes a fan whose box still shows the old speed."""
    fan1 = opened(tab)["fan1"]
    settled(tab)
    pick(fan1, cc.FIXED)
    fan1.applied(cc.Plan(cc.AUTO))
    assert fan1.mode.currentData() == cc.AUTO and "however hot" not in fan1.notice.text()


def test_a_refused_token_stops_the_rest_of_the_work(tab, client, service):
    box = opened(tab)
    for b in (box["fan1"], box["fan2"]):
        pick(b, cc.FIXED)
    wait(lambda: not tab._reading)
    client.token, before = "cc_revoked", service.logins
    tab.apply_btn.click()
    wait(lambda: not tab.connect_box.isHidden() and not tab._applying and not tab._reading)
    assert service.logins == before + 1  # more would lock everyone out for a while
    assert "Fan 1" in tab.status.text() and "Not tried: Rear" in tab.status.text()
    fan = box["fan1"].fan
    with pytest.raises(cc.FansUnavailable):
        client.rename(fan, "x")
    assert service.logins == before + 1


def test_a_fan_that_goes_away_while_applying_is_no_error(tab):
    gone = replace(opened(tab)["fan1"].fan, channel="fan9")
    tab._on_finished("apply", ([(gone, cc.Plan())], [(gone, cc.Plan(), "It may.")], [], [], False), None)
    assert tab.status.text() == "Applied: Fan 1. Not confirmed: It may."


def test_another_fan_appearing_keeps_unsaved_changes(tab, monkeypatch):
    fan1 = opened(tab)["fan1"]
    pick(fan1, cc.FIXED)
    fan1.speed.setValue(70)
    more = json.loads(json.dumps(DEVICES))
    more[0]["info"]["channels"]["fan6"] = channel()
    del more[0]["info"]["channels"]["fan2"]
    monkeypatch.setitem(globals(), "DEVICES", more)
    tab.refresh()
    wait(lambda: any(k[1] == "fan6" for k in tab._boxes))
    boxes = {k[1]: b for k, b in tab._boxes.items()}
    assert set(boxes) == {"fan1", "fan3", "fan6"} and boxes["fan1"] is fan1 and fan1.speed.value() == 70


def test_a_token_that_may_not_read_can_be_replaced(tab, service):
    service.fail["GET /devices"] = (403, b"")
    tab.show()
    wait(lambda: "too few rights" in tab.message.text())
    assert not tab.connect_box.isHidden()


def test_a_device_without_values_yet_does_not_hide_the_rest(client, monkeypatch):
    monkeypatch.setitem(globals(), "STATUS", [STATUS[0], {"uid": CPU, "status_history": []}, {"uid": CARD}])
    fans, temps = client.read()
    assert len(fans) == 3 and temps[0].name == "Tctl" and temps[0].celsius is None


def test_an_old_notice_goes_when_the_service_is_back(tab, client, service, monkeypatch):
    port, client.port = client.port, 1
    monkeypatch.setattr(client, "_installed", lambda: True)
    tab.show()
    wait(lambda: not tab.command_row.isHidden())
    tab.copy_btn.click()
    client.port = port
    tab.refresh()
    wait(lambda: tab._boxes)
    assert tab.status.text() == ""


def test_buttons_wait_for_a_rename_and_skip_fans_only_shown(tab, service, monkeypatch):
    service.settings = {"fan3": {"speed_fixed": 60}}
    fan1 = opened(tab)["fan1"]
    assert not tab.auto_btn.isEnabled()  # it cannot change the only fan that is not automatic
    monkeypatch.setattr(QInputDialog, "getText", lambda *_a, **_k: ("CPU", True))
    pick(fan1, cc.FIXED)
    fan1.rename_btn.click()
    assert not tab.apply_btn.isEnabled() and not fan1.mode.isEnabled()
    tab._rename(fan1.fan)  # waits for the first one
    wait(lambda: not tab._applying)
    assert tab.apply_btn.isEnabled()


# -- what really happened ------------------------------------------------------


def settled(tab):
    wait(lambda: not tab._applying and not tab._reading)


def read_again(tab):
    settled(tab)
    tab.refresh()
    settled(tab)


@pytest.mark.parametrize("reply", [(500, b'{"error": "refused"}'), (401, b"")])
def test_an_apply_that_fails_halfway_names_the_fans_already_changed(tab, service, reply):
    box = opened(tab)
    for b in (box["fan1"], box["fan2"]):
        pick(b, cc.FIXED)
    settled(tab)
    service.fail["fan2/manual"] = reply
    tab.apply_btn.click()
    settled(tab)
    text = tab.status.text()
    assert service.settings == {"fan1": {"speed_fixed": 50}}
    assert text.startswith("Applied: Fan 1. Not applied: Rear: ") and not tab.status.isHidden()
    assert tab.content.isHidden() is (reply[0] == 401)  # then this line is all there is to see


def test_all_automatic_that_fails_halfway_names_the_fans_already_changed(tab, service, monkeypatch):
    service.settings = {"fan1": {"speed_fixed": 60}, "fan2": {"speed_fixed": 70}}
    monkeypatch.setattr(fans_tab.QMessageBox, "question", lambda *a: fans_tab.QMessageBox.StandardButton.Yes)
    opened(tab)
    settled(tab)
    service.fail["fan2/reset"] = (500, b'{"error": "refused"}')
    tab.auto_btn.click()
    settled(tab)
    assert tab.status.text().startswith("Applied: Fan 1. Not applied: Rear: refused")


def test_when_nothing_was_applied_no_fan_is_named_as_applied(tab, service):
    pick(opened(tab)["fan1"], cc.FIXED)
    settled(tab)
    service.fail["fan1/manual"] = (500, b'{"error": "refused"}')
    tab.apply_btn.click()
    settled(tab)
    assert tab.status.text() == "Not applied: Fan 1: refused."


CURVE = cc.Plan(cc.CURVE, curve=dict(cc.DEFAULT_CURVE), source=(CPU, "Tctl"))
UNSURE = "Not confirmed: Fan 1 may already use its new setting, but "


@pytest.mark.parametrize("running", [True, False])
def test_a_curve_already_saved_is_told_when_the_rest_fails(tab, client, service, running):
    """Saving the curve the fan runs on already changes the fan; saving another one does not."""
    if running:
        client.apply(by_name(client)["fan1"], CURVE)
    fan1 = opened(tab)["fan1"]
    settled(tab)
    pick(fan1, cc.CURVE)
    fan1.points[40].setValue(fan1.points[40].value() + 5)
    service.fail["PUT /devices"] = (401, b"")
    tab.apply_btn.click()
    settled(tab)
    assert tab.status.text().startswith(UNSURE if running else "Not applied: Fan 1: ")


def break_the_check(service, monkeypatch, reply):
    """The write goes through; the reading that checks it does not."""
    answer = service.answer

    def later(method, path, body, auth):
        result = answer(method, path, body, auth)
        if method == "PUT" and path.startswith("/devices"):
            service.fail["1/settings"] = reply
        return result

    monkeypatch.setattr(service, "answer", later)


@pytest.mark.parametrize("reply", [(500, b""), (401, b""), (200, b"[]")])
@pytest.mark.parametrize("what", ["fixed", "curve", "automatic"])
def test_a_setting_that_could_not_be_checked_is_not_called_not_applied(tab, service, monkeypatch, what, reply):
    if what == "automatic":
        service.settings = {"fan1": {"speed_fixed": 60}}
    fan1 = opened(tab)["fan1"]
    settled(tab)
    pick(fan1, {"fixed": cc.FIXED, "curve": cc.CURVE, "automatic": cc.AUTO}[what])
    break_the_check(service, monkeypatch, reply)
    tab.apply_btn.click()
    settled(tab)
    assert tab.status.text().startswith(UNSURE) and "Not applied" not in tab.status.text()
    assert ("fan1" in service.settings) is (what != "automatic")


@pytest.mark.parametrize(("path", "running"), [("/devices", True), ("/devices", False), ("/profiles", True)])
def test_a_write_whose_answer_is_lost_is_not_called_not_applied(tab, client, service, monkeypatch, path, running):
    if running:
        client.apply(by_name(client)["fan1"], CURVE)
    fan1 = opened(tab)["fan1"]
    settled(tab)
    pick(fan1, cc.CURVE)
    fan1.points[40].setValue(fan1.points[40].value() + 5)
    real = cc.http.client.HTTPConnection.getresponse

    def lost(conn, *a, **k):
        reply = real(conn, *a, **k)
        if conn.sent == ("PUT", path):
            raise TimeoutError("timed out")
        return reply

    def request(conn, method, url, *a, _real=cc.http.client.HTTPConnection.request, **k):
        conn.sent = (method, "/" + url.split("/")[1])
        return _real(conn, method, url, *a, **k)

    monkeypatch.setattr(cc.http.client.HTTPConnection, "request", request)
    monkeypatch.setattr(cc.http.client.HTTPConnection, "getresponse", lost)
    tab.apply_btn.click()
    settled(tab)
    assert tab.status.text().startswith(UNSURE) and "timed out" in tab.status.text()


def test_the_fans_not_tried_are_named_apart(tab, service, monkeypatch):
    box = opened(tab)
    settled(tab)
    for b in (box["fan1"], box["fan2"]):
        pick(b, cc.FIXED)
    break_the_check(service, monkeypatch, (401, b""))
    tab.apply_btn.click()
    settled(tab)
    text = tab.status.text()
    assert text.startswith(UNSURE) and text.endswith(". Not tried: Rear.") and "Not applied" not in text


def test_what_zenwatt_did_itself_is_not_called_a_change_from_outside(tab, service, monkeypatch):
    fan1 = opened(tab)["fan1"]
    settled(tab)
    pick(fan1, cc.FIXED)
    fan1.speed.setValue(60)
    answer = service.answer

    def other_speed(method, path, body, auth):
        return answer(method, path, {"speed_fixed": 55} if path.endswith("/manual") else body, auth)

    monkeypatch.setattr(service, "answer", other_speed)
    tab.apply_btn.click()
    settled(tab)
    assert "did not keep" in tab.status.text() and fan1.fan.plan.speed == 55
    assert fan1.edited and "meanwhile" not in fan1.notice.text()
    service.settings["fan1"] = {"speed_fixed": 80}  # and this one is
    read_again(tab)
    assert "a fixed speed of 80%" in fan1.notice.text()


@pytest.mark.parametrize("how", ["page gone", "write lost", "not kept, page gone"])
def test_a_change_from_outside_after_an_uncertain_apply_is_told(tab, service, monkeypatch, how):
    fan1 = opened(tab)["fan1"]
    settled(tab)
    pick(fan1, cc.FIXED)
    fan1.speed.setValue(60)
    if how == "write lost":
        service.settings["fan1"] = {"speed_fixed": 80}
        read_again(tab)
        monkeypatch.setattr(tab._client, "apply", lambda *_a: (_ for _ in ()).throw(lost_write()))
        tab.apply_btn.click()
    elif how == "page gone":
        with monkeypatch.context() as m:
            break_the_check(service, m, (500, b""))
            tab.apply_btn.click()
            settled(tab)
    else:
        service.forgets = True
        service.fail["GET /status"] = (500, b"")
        tab.apply_btn.click()
        settled(tab)
        assert "did not keep" in tab.status.text()
    settled(tab)
    assert tab.content.isHidden() is (how != "write lost")
    service.fail.clear()
    service.settings["fan1"] = {"speed_fixed": 80}
    read_again(tab)
    assert fan1.edited and "a fixed speed of 80%" in fan1.notice.text()


def lost_write():
    error = cc.FansUnavailable(cc.FAILED, "timed out")
    error.unsure = True
    return error


def test_a_refused_change_does_not_hide_one_from_outside(tab, service):
    fan1 = opened(tab)["fan1"]
    settled(tab)
    pick(fan1, cc.FIXED)
    service.fail["fan1/manual"] = (500, b'{"error": "refused"}')
    service.settings["fan1"] = {"speed_fixed": 80}
    tab.apply_btn.click()
    settled(tab)
    assert "Not applied" in tab.status.text() and "a fixed speed of 80%" in fan1.notice.text()


def test_a_new_edit_right_after_apply_is_no_change_from_outside(tab):
    fan1 = opened(tab)["fan1"]
    settled(tab)
    pick(fan1, cc.FIXED)
    fan1.applied(fan1.plan())
    fan1.speed.setValue(65)  # before the next reading
    assert fan1.edited and "meanwhile" not in fan1.notice.text()


@pytest.mark.parametrize(
    ("held", "words"),
    [
        ({"speed_fixed": 80}, "a fixed speed of 80%"),
        ({"profile_uid": "mine"}, "the CoolerControl profile Quiet"),
        (None, "Automatic"),
        ("curve", "another curve"),
        ("unsafe", "may be too slow when it gets hot"),
    ],
)
def test_a_change_made_elsewhere_is_told_while_the_user_edits(tab, client, service, held, words):
    service.profiles["mine"] = {"uid": "mine", "name": "Quiet"}
    service.settings = {"fan1": {"speed_fixed": 40}}
    fan1 = opened(tab)["fan1"]
    settled(tab)
    fan1.speed.setValue(60)
    read_again(tab)
    assert "meanwhile" not in fan1.notice.text()  # nothing else changed it
    if held is None:
        service.settings.pop("fan1")
    elif isinstance(held, dict):
        service.settings["fan1"] = held
    else:
        client.apply(fan1.fan, cc.Plan(cc.CURVE, curve=dict(cc.DEFAULT_CURVE), source=(CPU, "Tctl")))
        if held == "unsafe":
            service.profiles[fan1.fan.profile_uid]["speed_profile"] = [[30.0, 0]]
    read_again(tab)
    assert fan1.edited and fan1.speed.value() == 60
    text = fan1.notice.text()
    assert "Changed outside ZenWatt meanwhile" in text and words in text and not fan1.notice.isHidden()
    assert "keeps this speed" in text  # what is chosen here still counts too
    tab.undo_btn.click()
    assert "meanwhile" not in fan1.notice.text() and fan1.plan() == fan1.fan.plan


def test_a_change_undone_elsewhere_or_applied_over_is_no_longer_told(tab, service):
    service.settings = {"fan1": {"speed_fixed": 40}}
    fan1 = opened(tab)["fan1"]
    settled(tab)
    fan1.speed.setValue(60)
    for speed, told in ((80, True), (40, False), (80, True)):
        service.settings["fan1"] = {"speed_fixed": speed}
        read_again(tab)
        assert ("meanwhile" in fan1.notice.text()) is told
    tab.apply_btn.click()
    settled(tab)
    assert service.settings["fan1"] == {"speed_fixed": 60} and "meanwhile" not in fan1.notice.text()
    fan1.speed.setValue(65)  # the next change starts from what was applied
    assert "meanwhile" not in fan1.notice.text()


def test_a_change_made_while_the_service_was_gone_is_told(tab, service):
    fan1 = opened(tab)["fan1"]
    settled(tab)
    pick(fan1, cc.FIXED)
    service.fail["/devices"] = (500, b"")
    read_again(tab)
    assert tab.content.isHidden()
    service.fail.clear()
    service.settings["fan1"] = {"speed_fixed": 90}
    read_again(tab)
    assert "a fixed speed of 90%" in fan1.notice.text() and fan1.edited


# -- what the service says about itself ---------------------------------------

HEALTH = {"failsafe": [], "unreachable": [], "missing": [], "stale_source": [], "firmware_overrides": []}


def about(service, version="5.2.1", **more):
    service.about |= {"/health": {"details": {"version": version}}, "/settings": {"apply_on_boot": True}}
    service.about |= {"/power-profiles": {"available": [], "active": None, "modes": {}}, "/devices/health": HEALTH}
    service.about |= {"/" + k.replace("_", "-").replace("devices-", "devices/"): v for k, v in more.items()}


def editing(tab):
    fan1 = opened(tab)["fan1"]
    return fan1.mode.isEnabled() and fan1.rename_btn.isEnabled()


def nothing_can_be_changed(tab, service):
    fan1 = opened(tab)["fan1"]
    pick(fan1, cc.FIXED)
    tab.apply()
    tab._all_auto()
    tab._rename(fan1.fan)  # would open a window
    return not tab.apply_btn.isEnabled() and not tab.auto_btn.isEnabled() and not tab._applying and not service.writes


def test_an_older_service_without_these_answers_gives_no_warnings(tab, client):
    assert client.look()[2] == cc.State()
    assert editing(tab) and tab.notices.isHidden() and tab.command_row.isHidden()


def test_a_healthy_service_gives_no_warnings(tab, client, service):
    about(service)
    assert client.look()[2] == cc.State("5.2.1")
    assert editing(tab) and tab.notices.isHidden() and tab.command_row.isHidden()


def test_safe_mode_is_told_and_locks(tab, service):
    about(service, handshake={"shake": True, "safe_mode": True})
    service.settings = {"fan1": {"speed_fixed": 60}}
    assert not editing(tab) and nothing_can_be_changed(tab, service)
    assert "changes nothing until its settings are repaired" in tab.notices.text()


def test_safe_mode_without_any_device_is_not_called_a_missing_driver(tab, service, monkeypatch):
    about(service, handshake={"shake": True, "safe_mode": True})
    service.fail["GET /devices"] = (200, b'{"devices": []}')
    tab.show()
    wait(lambda: "repaired" in tab.message.text())
    assert "driver" not in tab.message.text()


def test_a_too_old_service_is_only_shown(tab, service, monkeypatch):
    monkeypatch.setattr(fans_tab.shutil, "which", lambda _n: "/usr/bin/it")
    about(service, "5.1.9")
    service.settings = {"fan1": {"speed_fixed": 60}}
    assert not editing(tab) and nothing_can_be_changed(tab, service)
    assert "5.1.9 is too old" in tab.notices.text() and tab.command.text() == cc.update_command(desktop_app=True)
    assert not tab.command_row.isHidden() and "1,500 RPM" in tab._boxes[BOARD, "fan1"].now.text()


def test_too_old_update_command_omits_desktop_app_when_not_installed(tab, service, monkeypatch):
    monkeypatch.setattr(fans_tab.shutil, "which", lambda n: "/usr/bin/apt" if n == "apt" else None)
    about(service, "5.1.9")
    opened(tab)
    assert tab.command.text() == cc.UPDATE_COMMAND and "coolercontrol" not in tab.command.text().split()


def test_a_newer_service_works_and_says_so(tab, service):
    about(service, "6.0.0")
    assert editing(tab) and "6.0.0 is newer" in tab.notices.text() and tab.command_row.isHidden()


def test_a_token_that_may_only_read_is_known_before_the_first_change(tab, service):
    about(service)
    service.fail["GET /stress-test"] = (403, b"")
    service.settings = {"fan1": {"speed_fixed": 60}}
    assert not editing(tab) and nothing_can_be_changed(tab, service)
    assert "may only read" in tab.notices.text() and tab.token_btn.isEnabled()
    del service.fail["GET /stress-test"]
    tab.token.setText(GOOD)
    tab._connect()
    wait(lambda: not tab._applying and tab.notices.isHidden())
    assert editing(tab)


def test_a_refused_change_locks_when_it_could_not_be_known_before(client, service):
    del service.about["/stress-test"]
    fans, _, state = client.look()
    assert not state.read_only
    service.fail["PUT"] = (403, b"")
    with pytest.raises(cc.FansReadOnly):
        client.apply(fans[0], cc.Plan(cc.FIXED, speed=60))
    assert client.look()[2].read_only


def test_a_restart_without_the_fan_settings_is_told(tab, service):
    about(service, settings={"apply_on_boot": False})
    fan1 = opened(tab)["fan1"]
    assert tab.notices.text() == fans_tab.NOT_AT_BOOT
    pick(fan1, cc.FIXED)
    tab.apply()
    wait(lambda: not tab._applying)
    assert tab.status.text() == fans_tab.KEPT_FOR_NOW


def test_a_link_with_the_power_mode_is_told(tab, service):
    about(service, power_profiles={"modes": {"balanced": "m1"}, "active": "balanced"})
    assert editing(tab) and tab.notices.text() == fans_tab.POWER_LINK


@pytest.mark.parametrize(
    ("held", "told"),
    [
        ([{"channel_name": "fan1", "speed_fixed": 40}], True),
        ([{"channel_name": "fan1", "profile_uid": "mine"}], True),
        ([{"channel_name": "fan1", "profile_uid": "0"}], False),
        ([{"channel_name": "led", "lighting": {"mode": "fixed"}}], False),
        ([], False),
        ([5], None),
    ],
)
def test_a_card_fan_that_coolercontrol_drives_is_told_on_both_pages(tab, service, held, told):
    about(service)
    service.card_held = held
    seen = []
    tab.card_fans.connect(seen.append)
    if told is None:  # an odd answer is a plain error, as for the other fans
        tab.show()
        wait(lambda: "does not understand" in tab.message.text())
        return
    boxes = opened(tab)
    assert seen[-1] == (("Radeon",) if told else ()) and len(boxes) == 3
    assert ("Radeon" in tab.notices.text()) is told


def test_a_card_whose_fan_cannot_be_read_does_not_hide_the_others(client, service):
    service.fail[f"GET /devices/{CARD}/settings"] = (500, b"")
    fans, _, state = client.look()
    assert len(fans) == 3 and state.card_fans == ()


def test_the_fancontrol_service_is_told(tab, monkeypatch, tmp_path):
    assert not service_state.fancontrol_runs(tmp_path)
    (tmp_path / "sys/fs/cgroup/system.slice/fancontrol.service").mkdir(parents=True)
    assert service_state.fancontrol_runs(tmp_path)
    monkeypatch.setattr(service_state, "fancontrol_runs", lambda: True)
    assert editing(tab) and tab.notices.text() == service_state.FANCONTROL


@pytest.mark.parametrize(
    ("health", "words"),
    [
        ({"unreachable": [{"device_uid": BOARD, "device_name": "board"}]}, "does not answer"),
        ({"failsafe": [{"device_uid": BOARD, "name": "fan1", "kind": "Channel"}]}, "not real"),
        ({"failsafe": [{"device_uid": BOARD, "name": "fan1", "kind": "Temp"}]}, ""),
        (
            {"firmware_overrides": [{"device_uid": BOARD, "channel_name": "fan1", "verdict": "firmware_override"}]},
            "BIOS took this fan back",
        ),
        ({"firmware_overrides": [{"device_uid": BOARD, "channel_name": "fan1", "verdict": "controllable"}]}, ""),
        ({"missing": [{"entity_type": "Profile", "entity_uid": "mine"}]}, "temperature of its curve is lost"),
        ({"stale_source": [{"entity_type": "Profile", "entity_uid": "mine"}]}, "temperature of its curve is lost"),
        ({"missing": [{"entity_type": "Lcd", "entity_uid": "mine"}]}, ""),
        ({"missing": [{"entity_type": "Profile", "entity_uid": "0"}]}, ""),
        ({"missing": None, "unreachable": [3], "failsafe": "x"}, ""),
    ],
)
def test_trouble_with_a_fan_is_told_in_its_own_box(tab, service, health, words):
    about(service, devices_health={**HEALTH, **health})
    service.profiles["mine"] = {"uid": "mine", "name": "Quiet", "p_type": "Graph"}
    service.settings = {"fan1": {"profile_uid": "mine"}}
    boxes = opened(tab)
    assert (words in boxes["fan1"].notice.text()) if words else boxes["fan1"].notice.isHidden()
    if "unreachable" not in health:
        assert boxes["fan2"].notice.isHidden()


def test_trouble_is_told_for_a_fan_that_is_only_shown(tab, service):
    about(service, devices_health={**HEALTH, "unreachable": [{"device_uid": BOARD}]})
    fan3 = opened(tab)["fan3"]
    assert "does not answer" in fan3.notice.text() and not fan3.notice.isHidden()


def test_a_curve_whose_function_was_changed_is_not_called_ours(client, service):
    fan = by_name(client)["fan1"]
    client.apply(fan, cc.Plan(cc.CURVE, source=(CPU, "Tctl")))
    service.profiles[fan.profile_uid]["function_uid"] = "slow"
    plan = by_name(client)["fan1"].plan
    assert plan.mode == cc.OTHER and plan.changed


def test_a_curve_is_not_saved_with_another_function(client, service):
    service.functions = [{"uid": "slow"}]
    with pytest.raises(cc.FansError, match="nothing was saved") as e:
        client.apply(by_name(client)["fan1"], cc.Plan(cc.CURVE, source=(CPU, "Tctl")))
    assert service.writes == [] and not e.value.unsure


@pytest.mark.parametrize(
    ("version", "age"),
    [
        ("5.2.1", "tested"),
        ("v5.2", "tested"),
        ("5.2.9-beta", "tested"),
        ("5.10.0", "newer"),
        ("6.0.0", "newer"),
        ("4.9.9", "older"),
        ("5.1", "older"),
        ("", "unknown"),
        ("nightly", "unknown"),
        (None, "unknown"),
        (5.2, "unknown"),
    ],
)
def test_versions_are_compared_as_numbers(version, age):
    assert service_state.compare(version, (5, 2)) == age


def test_a_card_fan_is_no_longer_told_when_the_service_is_gone(tab, client, service):
    service.card_held = [{"channel_name": "fan1", "speed_fixed": 40}]
    seen = []
    tab.card_fans.connect(seen.append)
    opened(tab)
    assert seen[-1] == ("Radeon",)
    service.fail["GET /devices"] = (500, b"")
    tab.refresh()
    wait(lambda: seen[-1] == ())


def test_no_fans_and_a_token_that_may_only_read_says_there_are_no_fans(tab, service):
    service.fail |= {"GET /stress-test": (403, b""), "GET /devices": (200, b'{"devices": []}')}
    tab.show()
    wait(lambda: "found no case or CPU fans" in tab.message.text())


def test_a_lock_that_comes_while_a_name_is_typed_counts(tab, service, monkeypatch):
    fan1 = opened(tab)["fan1"]

    def typed(*_a, **_k):
        tab._service = cc.State(safe_mode=True)
        return "CPU", True

    monkeypatch.setattr(QInputDialog, "getText", typed)
    tab._rename(fan1.fan)
    assert not tab._applying and service.writes == []


@pytest.mark.parametrize("path", ["/stress-test", "/handshake", "/health"])
def test_one_failed_answer_does_not_unlock(tab, client, service, path):
    if path == "/health":
        about(service, "5.1.9")
    else:
        about(service, handshake={"shake": True, "safe_mode": path == "/handshake"})
    if path == "/stress-test":
        service.fail[f"GET {path}"] = (403, b"")
    assert client.look()[2].locked
    service.fail[f"GET {path}"] = (500, b"")
    assert client.look()[2].locked and not editing(tab)


def test_a_failed_first_answer_about_the_token_is_asked_again(client, service):
    service.fail["GET /stress-test"] = (500, b"")
    client.look()
    service.fail["GET /stress-test"] = (403, b"")
    assert client.look()[2].read_only


def test_a_token_that_got_write_access_unlocks_by_itself(tab, service):
    service.fail["GET /stress-test"] = (403, b"")
    assert not editing(tab)
    del service.fail["GET /stress-test"]
    tab.refresh()
    wait(lambda: not tab._reading)
    assert editing(tab) and tab.notices.isHidden()


@pytest.mark.parametrize("why", ["safe mode", "too old"])
def test_a_service_that_locked_since_the_last_look_is_not_written_to(tab, service, why):
    about(service)
    boxes = opened(tab)
    for name in ("fan1", "fan2"):
        pick(boxes[name], cc.FIXED)
    if why == "safe mode":
        about(service, handshake={"shake": True, "safe_mode": True})
    else:
        about(service, "5.1.9")
    tab.apply()
    wait(lambda: not tab._applying and not tab._reading)
    text = tab.status.text()
    assert service.writes == [] and "Not applied" in text and "Not tried: Rear" in text
    assert tab._service.locked and not tab.apply_btn.isEnabled()


def test_a_name_is_not_sent_to_a_service_in_safe_mode(client, service):
    fan = client.look()[0][0]
    about(service, handshake={"shake": True, "safe_mode": True})
    with pytest.raises(cc.FansLocked):
        client.rename(fan, "CPU")
    assert service.writes == []


def test_a_locked_page_says_that_edits_are_not_in_force(tab, service):
    pick(opened(tab)["fan1"], cc.FIXED)
    about(service, handshake={"shake": True, "safe_mode": True})
    tab.refresh()
    wait(lambda: not tab._reading)
    assert fans_tab.NOT_IN_FORCE in tab.notices.text() and tab.undo_btn.isEnabled()
    tab.undo_btn.click()
    assert fans_tab.NOT_IN_FORCE not in tab.notices.text() and tab._boxes[BOARD, "fan1"].plan() == cc.Plan()


def test_no_fans_does_not_first_take_the_card_warning_back(tab, service):
    service.card_held = [{"channel_name": "fan1", "speed_fixed": 40}]
    seen = []
    tab.card_fans.connect(seen.append)
    devices = json.dumps({"devices": [d for d in DEVICES if d["uid"] != BOARD]}).encode()
    service.fail["GET /devices"] = (200, devices)
    tab._show([], [], cc.State(card_fans=("Radeon",)))
    assert seen == [("Radeon",)]
