"""Fans page and CoolerControl client against a stand-in service; real fans are never touched."""

from __future__ import annotations

import json
import stat
import sys as _sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtCore import QDeadlineTimer
from PySide6.QtWidgets import QApplication, QInputDialog

from corecycler.config import settings
from corecycler.gui import fans_tab
from corecycler.gui.fans_tab import FansTab
from corecycler.power import coolercontrol as cc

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
        "name": "it8696",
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
                "temps": [{"name": "temp1", "temp": 34.0}],
                "channels": [{"name": "fan1", "rpm": 1566, "duty": 26.0}, {"name": "fan2", "rpm": 0}],
            }
        ],
    },
    {"uid": CPU, "status_history": [{"temps": [{"name": "Tctl", "temp": 81.6}]}]},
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
            return 200, b'{"shake": true}'
        self.logins += 1
        if auth != f"Bearer {GOOD}":
            return 401, b'{"error": "Invalid Credentials"}'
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
            held = [{"channel_name": n, **s} for n, s in self.settings.items()] if "board%2F1" in path else []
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
        ("Fan 1", 1566, 26.0, True),  # a turning fan comes first
        ("Rear", 0, None, True),
        ("Fan 3", None, None, False),
    ]
    assert all(f.plan == cc.Plan() for f in fans)
    assert [(t.label, t.celsius) for t in temps] == [("Ryzen: Tctl", 81.6), ("it8696: temp1", 34.0)]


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
    service.functions = [{"uid": "other"}]
    fan = by_name(client)["fan1"]
    client.apply(fan, cc.Plan(cc.CURVE, curve=dict.fromkeys(cc.CURVE_TEMPS, 30), source=(CPU, "Tctl")))
    saved = service.profiles[fan.profile_uid]
    assert saved["speed_profile"][-1] == [90.0, 100] and saved["function_uid"] == "other"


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
        ((403, b""), "only read"),
        ((500, b'{"error": "disk full"}'), "disk full"),
        ((502, b"<html>"), "error 502"),
        ((200, b"<html>"), "does not understand"),
        ((200, b"[]"), "does not understand"),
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
    assert cc.install_command().endswith("install.sh fans")
    monkeypatch.setattr(cc, "__file__", str(tmp_path / "a" / "b" / "c" / "x.py"))
    assert cc.install_command() == ""


# -- page -------------------------------------------------------------------


def test_the_page_shows_fans_and_applies_a_change(tab, service):
    box = opened(tab)
    fan1 = box["fan1"]
    assert fan1.title() == "Fan 1" and fan1.now.text() == "1,566 RPM  ·  26%"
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
    wait(lambda: tab.status.text() == "Applied." and not tab._reading)
    assert service.settings == {"fan1": {"speed_fixed": 70}}
    assert not tab.apply_btn.isEnabled() and tab.auto_btn.isEnabled()

    pick(box["fan2"], cc.FIXED)  # not applied: dropped by the next button
    tab.auto_btn.click()
    wait(lambda: not service.settings and not tab._applying and not tab._reading)
    assert box["fan2"].mode.currentData() == cc.AUTO


def test_a_curve_follows_the_cpu_and_full_speed_is_fixed(tab, service):
    fan1 = opened(tab)["fan1"]
    pick(fan1, cc.CURVE)
    assert fan1.source.currentText() == "Ryzen: Tctl (82 °C)"
    assert not fan1.points[90].isEnabled() and fan1.points[90].value() == 100
    fan1.points[40].setValue(90)
    tab.apply_btn.click()
    assert "must not slow down" in tab.status.text() and not service.writes
    fan1.points[40].setValue(35)
    tab.apply_btn.click()
    wait(lambda: tab.status.text() == "Applied." and not tab._reading)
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


def test_connecting_with_a_wrong_then_a_right_token(tab, client):
    client.set_token("")
    tab.show()
    wait(lambda: not tab.connect_box.isHidden())
    assert tab.content.isHidden() and tab.command_row.isHidden() and not tab.connect_btn.isEnabled()
    tab._connect()  # nothing typed: nothing happens
    tab.token.setText("cc_wrong")
    tab.connect_btn.click()
    wait(lambda: tab.message.text() == cc.REJECTED)
    assert not cc.token_path().exists()
    tab.token.setText(GOOD)
    tab.connect_btn.click()
    wait(lambda: tab._boxes)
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
    monkeypatch.setattr(client, "read", lambda: ([], []))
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
    monkeypatch.setattr(fans_tab.subprocess, "Popen", lambda cmd, **_k: started.append(cmd))
    tab._open()
    assert started == [["coolercontrol"]]

    def gone(*_a, **_k):
        raise OSError("no such file")

    monkeypatch.setattr(fans_tab.subprocess, "Popen", gone)
    tab._open()
    assert "Could not open CoolerControl" in tab.status.text()
