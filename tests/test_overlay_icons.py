"""Automatic widget icons differ per device; the lock hint follows the lock."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from corecycler.vendor.corex.core.model import Device, DeviceKind, Group, Kind, Reading, Snapshot
from corecycler.vendor.corex.ui import overlay as ov
from corecycler.vendor.corex.ui import theme


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _icon(dev_id, driver, label, kind=Kind.TEMP, dev_kind=DeviceKind.SYSTEM, name="chip"):
    r = Reading(f"{dev_id}/x", label, kind, 40.0)
    d = Device(dev_id, name, dev_kind, driver, (Group("g", (r,)),))
    return ov.entries_from(Snapshot((d,)), [r.id], {})[0].icon


def test_auto_icon_per_device(app):
    assert _icon("hwmon/k10temp", "k10temp", "Tctl") == DeviceKind.CPU
    assert _icon("hwmon/k10temp", "k10temp", "Tctl", Kind.POWER) == DeviceKind.CPU
    assert _icon("hwmon/amdgpu", "amdgpu", "edge") == DeviceKind.GPU
    assert _icon("hwmon/nvme0", "nvme", "Composite") == DeviceKind.STORAGE
    assert _icon("hwmon/spd5118", "spd5118", "temp1") == DeviceKind.MEMORY
    assert _icon("hwmon/iwlwifi", "iwlwifi_1", "temp1") == DeviceKind.NETWORK
    assert _icon("hwmon/acpitz", "acpitz", "temp1") == DeviceKind.BOARD
    assert _icon("hwmon/mystery", "zzz", "temp1") == Kind.TEMP
    assert _icon("hwmon/mystery", "zzz", "fan1", Kind.FAN) == Kind.FAN


def test_explicit_icon_wins_and_new_icons_render(app):
    assert ov.normalize_style({"items": {"a": {"icon": "psu"}}})
    assert "psu" in {k for k, _ in ov.ICON_CHOICES}
    for key, _ in ov.ICON_CHOICES:
        if key not in ("auto", "none"):
            assert not theme.icon_pixmap(key, "#fff", 16).isNull()
    art = ov.Art(ov.normalize_style({}))
    art.entries = [ov.Entry("a", "x", "1", icon=DeviceKind.CPU)]
    assert art.entries[0].icon == DeviceKind.CPU


def test_lock_hint(app):
    o = ov.Overlay(ov.normalize_style({}))
    assert "Ctrl" in o.toolTip() and "Ctrl" in o.hint_text()
    o._set_locked(True)
    assert o.toolTip().startswith("Position locked · right-click › Unlock position")
    assert o.hint_text() == "Position locked · right-click › Unlock position"
    o._set_locked(False)
    assert "Ctrl" in o.toolTip()


@pytest.mark.parametrize("cards", [1, 2])
def test_the_widget_tells_two_graphics_cards_apart(app, cards):
    devices = tuple(
        Device(
            f"gpu/card{i}",
            "Radeon",
            DeviceKind.GPU,
            f"AMD · card{i}",
            (Group("g", (Reading(f"gpu/card{i}/load", "GPU", Kind.LOAD, 5.0),)),),
        )
        for i in range(cards)
    )
    names = [e.name for e in ov.entries_from(Snapshot(devices), [f"{d.id}/load" for d in devices], {})]
    assert names == (["GPU"] if cards == 1 else ["GPU card0", "GPU card1"])
