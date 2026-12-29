"""A power box above the board's known ceiling turns red and shows the maximum."""

from PySide6.QtWidgets import QApplication, QSpinBox

from corecycler.gui.widgets import limit_hint
from corecycler.power import board_limits as bl

QApplication.instance() or QApplication([])


def _box(tmp_path, monkeypatch, field="stapm"):
    f = tmp_path / "board-limits.json"
    monkeypatch.setattr(bl, "default_path", lambda: f)
    bl.record("firmware clamped apu.stapm_w (req 140W cap 132)", f)
    spin = QSpinBox()
    spin.setRange(0, 300)
    row = limit_hint.with_hint(spin, field)
    return spin, row


def test_above_the_ceiling_is_red_with_the_max(tmp_path, monkeypatch):
    spin, row = _box(tmp_path, monkeypatch)
    spin.setValue(140)
    assert "max 132 W" in row.hint.text()
    assert not row.hint.isHidden()
    assert "border" in row.frame.styleSheet()
    assert spin.styleSheet() == ""  # the box keeps its native arrows


def test_at_or_below_the_ceiling_is_plain(tmp_path, monkeypatch):
    spin, row = _box(tmp_path, monkeypatch)
    spin.setValue(140)
    spin.setValue(132)
    assert row.hint.isHidden()
    assert row.frame.styleSheet() == ""


def test_no_known_ceiling_is_plain(tmp_path, monkeypatch):
    spin, row = _box(tmp_path, monkeypatch, field="slow")
    spin.setValue(250)
    assert row.hint.isHidden()


def test_a_newly_learned_ceiling_shows_after_refresh(tmp_path, monkeypatch):
    spin, row = _box(tmp_path, monkeypatch, field="fast")
    spin.setValue(160)
    assert row.hint.isHidden()
    bl.record("firmware clamped apu.fast_w (req 160W cap 154)")
    limit_hint.refresh_all()
    assert "max 154 W" in row.hint.text()


def test_the_arrows_still_step_when_over_the_ceiling(tmp_path, monkeypatch):
    spin, row = _box(tmp_path, monkeypatch)
    spin.setValue(140)
    spin.stepBy(1)
    assert spin.value() == 141
    spin.stepBy(-10)
    assert spin.value() == 131


def test_refresh_all_skips_deleted_rows(tmp_path, monkeypatch):
    import shiboken6

    _spin, row = _box(tmp_path, monkeypatch)
    shiboken6.delete(row)
    limit_hint.refresh_all()
    assert row not in limit_hint._ROWS
