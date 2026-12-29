"""Unit tests for motherboard fan sensor driver detection."""

from __future__ import annotations

from pathlib import Path

from corecycler.power import fan_driver


def _make_board(root: Path, vendor: str, name: str, modules: str = "", hwmon: dict[str, list[str]] | None = None):
    dmi = root / "sys/class/dmi/id"
    dmi.mkdir(parents=True, exist_ok=True)
    (dmi / "board_vendor").write_text(vendor + "\n", encoding="utf-8")
    (dmi / "board_name").write_text(name + "\n", encoding="utf-8")
    proc = root / "proc"
    proc.mkdir(parents=True, exist_ok=True)
    (proc / "modules").write_text(modules, encoding="utf-8")
    if hwmon:
        for idx, (chip, files) in enumerate(hwmon.items()):
            hdir = root / f"sys/class/hwmon/hwmon{idx}"
            hdir.mkdir(parents=True, exist_ok=True)
            (hdir / "name").write_text(chip + "\n", encoding="utf-8")
            for f in files:
                (hdir / f).write_text("0\n", encoding="utf-8")


def test_gigabyte_x870_without_it87_needs_dkms_driver(tmp_path):
    _make_board(
        tmp_path,
        "Gigabyte Technology Co., Ltd.",
        "X870 EAGLE WIFI7",
        modules="gigabyte_wmi 12288 0\namdgpu 21639168 1\n",
        hwmon={"gigabyte_wmi": ["temp1_input"], "amdgpu": ["fan1_input", "pwm1"]},
    )
    diag = fan_driver.diagnose(root=tmp_path, install_script=tmp_path / "install.sh")
    assert diag.board_label == "Gigabyte X870 EAGLE WIFI7"
    assert diag.driver == "it87"
    assert diag.kind == fan_driver.DKMS
    assert not diag.loaded
    assert not diag.has_board_fans
    assert diag.needs_driver
    assert "it87" in diag.summary
    assert "Gigabyte X870 EAGLE WIFI7" in diag.summary


def test_gigabyte_with_it87_loaded_and_fans_present_does_not_need_driver(tmp_path):
    _make_board(
        tmp_path,
        "Gigabyte Technology Co., Ltd.",
        "X870 EAGLE WIFI7",
        modules="it87 65536 0\n",
        hwmon={"it8689": ["fan1_input", "pwm1"]},
    )
    diag = fan_driver.diagnose(root=tmp_path)
    assert diag.loaded
    assert diag.has_board_fans
    assert not diag.needs_driver
    assert diag.summary == ""


def test_msi_am5_recommends_nct6683(tmp_path):
    _make_board(tmp_path, "Micro-Star International Co., Ltd.", "MAG B650 TOMAHAWK WIFI")
    diag = fan_driver.diagnose(root=tmp_path)
    assert diag.driver == "nct6683"
    assert diag.kind == fan_driver.INTREE
    assert diag.needs_driver


def test_asus_recommends_nct6775(tmp_path):
    _make_board(tmp_path, "ASUSTeK COMPUTER INC.", "ROG STRIX X870E-E GAMING WIFI")
    diag = fan_driver.diagnose(root=tmp_path)
    assert diag.board_label == "ASUS ROG STRIX X870E-E GAMING WIFI"
    assert diag.driver == "nct6775"
    assert diag.kind == fan_driver.INTREE
    assert diag.needs_driver


def test_unknown_board_does_not_claim_missing_driver(tmp_path):
    _make_board(tmp_path, "Custom Vendor", "Unknown Board")
    diag = fan_driver.diagnose(root=tmp_path)
    assert diag.driver == ""
    assert not diag.needs_driver
