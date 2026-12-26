"""Two graphics cards: rights, history, alerts and widget values stay with the card they are about."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

if not hasattr(sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QApplication

from corecycler.access import zenwatt_helper as h
from corecycler.gui.hw_monitor_tab import MonitorController
from corecycler.monitor import card_ids
from corecycler.vendor.corex.app.recorder import Recorder
from corecycler.vendor.corex.app.settings import Settings
from corecycler.vendor.corex.core.gpu import GpuSource
from corecycler.vendor.corex.core.hwmon import HwmonPool
from corecycler.vendor.corex.core.model import Snapshot
from corecycler.vendor.corex.core.sysfs import Roots

OWN, CARD = "0000:10:00.0", "0000:05:00.0"
IDS = "1002  AMD\n\t164e  Raphael [Radeon Graphics]\n\t7550  Navi 48 [Radeon RX 9070 XT]\n"
HEAD_OWN, HEAD_CARD = b"\x08\x01\x03\x00", b"\x08\x00\x01\x03"


def pc(root, order, same_name=False, kernel_says=True):
    """/sys with the cards in ``order``: card0 is the first."""
    for n, slot in enumerate(order):
        dev = root / "sys/devices/pci0000:00" / slot
        if not dev.exists():
            driver = root / "sys/bus/pci/drivers/amdgpu"
            driver.mkdir(parents=True, exist_ok=True)
            dev.mkdir(parents=True)
            (dev / "driver").symlink_to(driver)
            (dev / "vendor").write_text("0x1002")
            (dev / "device").write_text("0x7550" if slot == CARD or same_name else "0x164e")
            (dev / "gpu_busy_percent").write_text("90" if slot == CARD else "3")
            for name in ("pp_od_clk_voltage", "power_dpm_force_performance_level"):
                (dev / name).write_text("x")
                (dev / name).chmod(0o644)
            if kernel_says:
                (dev / "gpu_metrics").write_bytes(HEAD_CARD if slot == CARD else HEAD_OWN)
                if slot == CARD:
                    (dev / "board_info").write_text("x")
        card = root / "sys/class/drm" / f"card{n}"
        card.mkdir(parents=True, exist_ok=True)
        (card / "device").unlink(missing_ok=True)
        (card / "device").symlink_to(dev)
    (root / "pci.ids").write_text(IDS)
    return Roots(proc=str(root / "proc"), sys=str(root / "sys"))


def modes(root, slot):
    dev = root / "sys/devices/pci0000:00" / slot
    return [(dev / n).stat().st_mode & 0o777 for n in ("pp_od_clk_voltage", "power_dpm_force_performance_level")]


@pytest.fixture
def group(monkeypatch):
    gid = os.getgid()  # the test may only give files to its own group
    monkeypatch.setattr(h.grp, "getgrnam", lambda _n: SimpleNamespace(gr_gid=gid))
    return gid


# -- hardware access -----------------------------------------------------------


@pytest.mark.parametrize("order", [(OWN, CARD), (CARD, OWN)])
def test_only_the_processors_graphics_are_opened(tmp_path, group, order):
    pc(tmp_path, order)
    h.apply_perms(tmp_path)
    assert modes(tmp_path, OWN) == [0o664] * 2 and modes(tmp_path, CARD) == [0o644] * 2


def test_what_an_older_version_opened_is_closed(tmp_path, group):
    pc(tmp_path, (OWN, CARD))
    dev = tmp_path / "sys/devices/pci0000:00" / CARD
    for name in ("pp_od_clk_voltage", "power_dpm_force_performance_level"):
        (dev / name).chmod(0o664)
    with patch.object(h.os, "chown"):
        h.apply_perms(tmp_path)
    assert modes(tmp_path, CARD) == [0o644] * 2 and modes(tmp_path, OWN) == [0o664] * 2


def test_two_that_the_kernel_does_not_tell_apart_stay_closed(tmp_path, group):
    pc(tmp_path, (OWN, CARD), kernel_says=False)
    h.apply_perms(tmp_path)
    assert modes(tmp_path, OWN) == modes(tmp_path, CARD) == [0o644] * 2


def test_one_alone_is_opened_when_the_kernel_does_not_say(tmp_path, group):
    pc(tmp_path, (OWN,), kernel_says=False)
    h.apply_perms(tmp_path)
    assert modes(tmp_path, OWN) == [0o664] * 2


# -- history, alerts and widget ------------------------------------------------


def snap(roots, tmp_path, at):
    source = GpuSource(roots, pci_ids=(str(tmp_path / "pci.ids"),))
    return Snapshot(tuple(source.sample(0.0, HwmonPool([]))), at, {})


def load_of(snapshot, slot):
    value = 90.0 if slot == CARD else 3.0
    readings = [r for d in snapshot.devices for g in d.groups for r in g.readings]
    return next(r.id for r in readings if r.id.endswith("/load") and r.value == value)


def test_the_history_follows_the_card_when_the_numbers_change(tmp_path):
    now = time.time() // 60 * 60 - 600
    rec = Recorder(tmp_path / "h.db")
    first = snap(pc(tmp_path, (OWN, CARD)), tmp_path, now)
    rec.add(first)
    second = snap(pc(tmp_path, (CARD, OWN)), tmp_path, now + 120)
    rec.add(second)
    rec.flush()
    for slot, value in ((OWN, 3.0), (CARD, 90.0)):
        assert load_of(first, slot) == load_of(second, slot)
        assert rec.series(load_of(second, slot), 0)[1] == [value, value]
    rec.close()


def test_two_cards_of_the_same_name_can_be_told_apart(tmp_path):
    devices = snap(pc(tmp_path, (OWN, CARD), same_name=True), tmp_path, 0.0).devices
    assert [d.name for d in devices] == ["Radeon RX 9070 XT (10:00.0)", "Radeon RX 9070 XT (05:00.0)"]
    assert "card1" in devices[1].detail and "05:00.0" in devices[1].detail


NAMES = {"card0": "Radeon Graphics", "card1": "Radeon RX 9070 XT"}


def old_files(tmp_path, names=NAMES):
    """What an earlier version left: everything under the cards' numbers."""
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "alerts": {"gpu/card1/load": {"above": 95}},
                "widget_readings": ["cpu/load", "gpu/card1/load", "gpu/card0/load"],
                "overview": [["gpu/card1/load"]],
                "labels": {"gpu/card0/load": "Small one"},
                "last_page": "gpu/card1",
                "history_days": 365,
            }
        )
    )
    rec = Recorder(tmp_path / "h.db", keep_days=365)
    minute = int(time.time() // 60) - 10
    for card, name in names.items():
        rec._acc[rec._num(f"gpu/{card}/load", "GPU", "load", name)] = [90.0 if "9070" in name else 3.0, 1, 5.0]
    rec._minute = minute
    rec.close()


@pytest.fixture
def controller(tmp_path, monkeypatch):
    QApplication.instance() or QApplication([])
    made = []
    init = GpuSource.__init__
    monkeypatch.setattr(GpuSource, "__init__", lambda s, r, pci_ids=None: init(s, r, (str(tmp_path / "pci.ids"),)))

    def make(roots):
        made.append(
            MonitorController(
                settings_path=tmp_path / "settings.json",
                db_path=tmp_path / "h.db",
                engine=MagicMock(),
                telemetry=MagicMock(),
                roots=roots,
            )
        )
        return made[-1]

    yield make
    for c in made:
        c.shutdown()


@pytest.mark.parametrize("order", [(OWN, CARD), (CARD, OWN)], ids=["same numbers", "changed numbers"])
def test_old_history_and_settings_go_to_the_card_they_were_about(tmp_path, controller, order):
    old_files(tmp_path)
    controller(pc(tmp_path, order))
    saved = SimpleNamespace(**json.loads((tmp_path / "settings.json").read_text()))
    for s in (controller(pc(tmp_path, order)).settings, saved):
        assert s.alerts == {f"gpu/{CARD}/load": {"above": 95}}
        assert s.widget_readings == ["cpu/load", f"gpu/{CARD}/load", f"gpu/{OWN}/load"]
        assert s.overview == [[f"gpu/{CARD}/load"]] and s.last_page == f"gpu/{CARD}"
        assert s.labels == {f"gpu/{OWN}/load": "Small one"}
    rec = Recorder(tmp_path / "h.db", keep_days=365)
    assert rec.series(f"gpu/{CARD}/load", 0)[1] == [90.0] and rec.series(f"gpu/{OWN}/load", 0)[1] == [3.0]
    rec.close()


def test_a_card_that_is_gone_keeps_its_old_history(tmp_path, controller):
    old_files(tmp_path)
    controller(pc(tmp_path, (OWN,)))
    rec = Recorder(tmp_path / "h.db", keep_days=365)
    assert rec.series("gpu/card1/load", 0)[1] == [90.0] and rec.series(f"gpu/{OWN}/load", 0)[1] == [3.0]
    rec.close()


def test_without_a_history_the_numbers_decide(tmp_path, controller):
    old_files(tmp_path)
    (tmp_path / "h.db").unlink()
    assert list(controller(pc(tmp_path, (OWN, CARD))).settings.alerts) == [f"gpu/{CARD}/load"]


def test_a_history_that_already_has_the_new_name_loses_nothing(tmp_path, controller):
    old_files(tmp_path)
    db = sqlite3.connect(tmp_path / "h.db")
    db.execute("INSERT INTO sensors (id, label, kind, device) VALUES (?, 'GPU', 'load', 'x')", (f"gpu/{CARD}/load",))
    db.commit()
    db.close()
    controller(pc(tmp_path, (OWN, CARD)))
    assert loads(tmp_path, CARD) == [90.0]
    assert "90.0" in exported(tmp_path, CARD)


def loads(tmp_path, slot):
    rec = Recorder(tmp_path / "h.db", keep_days=365)
    try:
        assert not any("#" in rid for rid in rec.sensors)  # the History window lists each reading once
        return rec.series(f"gpu/{slot}/load", 0)[1]
    finally:
        rec.close()


def exported(tmp_path, slot):
    rec = Recorder(tmp_path / "h.db", keep_days=365)
    try:
        rec.export_csv(str(tmp_path / "out.csv"), 0, [f"gpu/{slot}/load"])
        return (tmp_path / "out.csv").read_text()
    finally:
        rec.close()


def record(tmp_path, rows, ago):
    """Minutes as an earlier version wrote them: (reading id, name of its card, value)."""
    rec = Recorder(tmp_path / "h.db", keep_days=365)
    for rid, name, value in rows:
        rec._acc[rec._num(rid, "x", "load", name)] = [value, 1, value]
    rec._minute = int(time.time() // 60) - ago
    rec.close()


def test_numbers_that_changed_under_the_old_version_do_not_mix_the_cards(tmp_path, controller):
    """Only the big card has a fan: its row still names it after the numbers changed."""
    old_files(tmp_path)
    (tmp_path / "h.db").unlink()
    small, big = NAMES["card0"], NAMES["card1"]
    record(tmp_path, [("gpu/card1/fan", big, 7.0), ("gpu/card0/load", small, 3.0), ("gpu/card1/load", big, 90.0)], 20)
    record(tmp_path, [("gpu/card0/load", big, 91.0), ("gpu/card1/load", small, 4.0)], 5)
    s = controller(pc(tmp_path, (CARD, OWN))).settings
    assert s.alerts == {f"gpu/{OWN}/load": {"above": 95}}  # what the alert was about since the change
    assert s.last_page == f"gpu/{OWN}"
    assert loads(tmp_path, OWN)[-1] == 4.0 and loads(tmp_path, CARD)[-1] == 91.0
    rec = Recorder(tmp_path / "h.db", keep_days=365)
    assert rec.series(f"gpu/{CARD}/fan", 0)[1] == [7.0]
    rec.close()


def test_a_history_in_use_is_moved_at_the_next_start(tmp_path, controller):
    old_files(tmp_path)
    roots = pc(tmp_path, (OWN, CARD))
    db = sqlite3.connect(tmp_path / "h.db")
    db.execute("BEGIN EXCLUSIVE")
    began = time.monotonic()
    controller(roots)
    assert time.monotonic() - began < 2
    db.rollback()
    db.close()
    record(tmp_path, [(f"gpu/{CARD}/load", NAMES["card1"], 80.0)], 5)  # recorded in the meantime
    controller(roots)
    assert loads(tmp_path, CARD) == [90.0, 80.0]


def test_a_choice_made_while_the_history_was_in_use_stays(tmp_path, controller, monkeypatch):
    monkeypatch.setattr(card_ids, "WAIT_S", 0.0)
    old_files(tmp_path)
    roots = pc(tmp_path, (OWN, CARD))
    other = sqlite3.connect(tmp_path / "h.db", isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    settings = Settings.load(tmp_path / "settings.json")
    card_ids.move(settings, tmp_path / "settings.json", tmp_path / "h.db", roots)
    other.execute("COMMIT")
    other.close()
    assert "gpu/card1/load" in settings.alerts  # not moved: which card it was is not known
    settings.alerts[f"gpu/{CARD}/load"] = {"above": 70}  # chosen under the new name meanwhile
    settings.save(tmp_path / "settings.json")
    s = controller(roots).settings
    assert s.alerts == {f"gpu/{CARD}/load": {"above": 70}}
    assert s.labels == {f"gpu/{OWN}/load": "Small one"} and s.cards_not_moved is None
    assert not json.loads((tmp_path / "settings.json").read_text())["cards_not_moved"]


def test_the_older_versions_later_choice_still_wins_after_such_a_start(tmp_path, controller, monkeypatch):
    monkeypatch.setattr(card_ids, "WAIT_S", 0.0)
    old_files(tmp_path)
    path = tmp_path / "settings.json"
    s = json.loads(path.read_text())
    s["alerts"] = {f"gpu/{CARD}/load": {"above": 50}, "gpu/card1/load": {"above": 90}}  # the second is the later one
    path.write_text(json.dumps(s))
    roots = pc(tmp_path, (OWN, CARD))
    with sqlite3.connect(tmp_path / "h.db", isolation_level=None) as other:
        other.execute("BEGIN EXCLUSIVE")
        for _ in range(2):  # two such starts in a row
            card_ids.move(Settings.load(path), path, tmp_path / "h.db", roots)
        other.execute("COMMIT")
    other.close()
    assert controller(roots).settings.alerts == {f"gpu/{CARD}/load": {"above": 90}}


def test_back_to_the_older_version_and_forward_again(tmp_path, controller):
    old_files(tmp_path)
    roots = pc(tmp_path, (OWN, CARD))
    controller(roots)
    record(tmp_path, [("gpu/card1/load", NAMES["card1"], 70.0)], 5)
    path = tmp_path / "settings.json"
    s = json.loads(path.read_text())
    s["alerts"]["gpu/card1/load"] = {"above": 60}
    s["widget_readings"].append("gpu/card1/load")
    s["columns"] = {"gpu/card1": [90, 90, 90]}
    path.write_text(json.dumps(s))
    s = controller(roots).settings
    assert loads(tmp_path, CARD) == [90.0, 70.0]
    assert s.alerts == {f"gpu/{CARD}/load": {"above": 60}}  # the later choice
    assert s.widget_readings == ["cpu/load", f"gpu/{CARD}/load", f"gpu/{OWN}/load"]
    assert s.columns == {f"gpu/{CARD}": [90, 90, 90]}


def test_one_card_whose_name_is_written_differently_now(tmp_path, controller):
    old_files(tmp_path, {"card0": "Some older name 9070"})
    controller(pc(tmp_path, (CARD,)))
    assert loads(tmp_path, CARD) == [90.0]
