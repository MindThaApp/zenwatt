"""Offscreen panel: badges, editor, file actions, apply flow with mocked confirmations."""

from __future__ import annotations

import contextlib
import json
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QMessageBox

from corecycler.gui.profiles_panel import _FIELDS, ProfilesPanel
from corecycler.profiles import store
from tests import sample_profiles

Q = "corecycler.gui.profiles_panel.QMessageBox.question"
YES = QMessageBox.StandardButton.Yes
NO = QMessageBox.StandardButton.No

ROW = {
    "id": 1,
    "session_id": 1,
    "created_at": "2026-03-01T10:00:00",
    "snapshot_json": json.dumps({"offsets": {"0": -20}, "fmax_mhz": 4000.0, "recipe": {}}),
}


def _igpu():
    ig = MagicMock()
    ig.read.return_value = MagicMock(range_max=2900, od_max=2900)
    ig.set_max.return_value = (True, "ok")
    ig.reset.return_value = (True, "ok")
    return ig


def _zen():
    z = MagicMock()
    z.pbo_get.return_value = MagicMock(fmax_mhz=4800.0)

    def run_write(args, **_kw):  # the read-back follows an Fmax write
        if "--fmax" in args:
            z.pbo_get.return_value = MagicMock(fmax_mhz=float(args[args.index("--fmax") + 1]))
        return True, "ok"

    z.run_write.side_effect = run_write
    z.telemetry.return_value = None
    return z


@pytest.fixture
def panel(tmp_path):
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    zen, ig = _zen(), _igpu()
    sample_profiles.write(tmp_path / "profiles")
    p = ProfilesPanel(
        zen,
        ig,
        base=tmp_path,
        snapshot_rows=lambda: [ROW],
        is_tuning=lambda: False,
        async_io=False,
        directory=tmp_path / "profiles",
    )
    p._zen_mock, p._igpu_mock = zen, ig
    return p


def _get(tmp_path, name):
    e = store.find(name, tmp_path / "profiles")
    return e.profile if e else None


def _set_cpu_result(tmp_path, name, rid):
    e = store.find(name, tmp_path / "profiles")
    e.profile.cpu_result = rid
    store.save(e.path, e.profile)


def _select(p, name):
    for i in range(p._list.count()):
        if p._list.itemData(i) == name:
            p._list.setCurrentIndex(i)
            return
    raise AssertionError(name)


def test_builds_with_badges(panel):
    texts = [panel._list.itemText(i) for i in range(panel._list.count())]
    assert len(texts) == 7  # Stock plus the six sample profiles
    assert all(t.startswith("[Proven]") for t in texts)  # Stock results seeded
    assert panel._res_combo.count() == 3  # Stock CPU, tuned CPU, Stock GPU


def test_unproven_badge_and_tooltip(panel, tmp_path):
    rid = next(r.id for r in panel._results if not r.stock)
    _set_cpu_result(tmp_path, "Max", rid)
    panel.reload()
    _select(panel, "Max")
    i = panel._list.currentIndex()
    assert panel._list.itemText(i).startswith("[Unproven]") and "4000" in panel._list.itemData(i, 3)


def test_apply_calls_through_after_yes(panel):
    _select(panel, "Quiet")
    with patch(Q, return_value=YES) as q:
        panel._apply()
    assert q.called and "Planned steps" in q.call_args.args[2]
    assert panel._zen_mock.run_write.called
    panel._igpu_mock.set_max.assert_called_with(1800)
    assert panel._status.text().startswith("Applied")


def test_apply_declined_writes_nothing(panel):
    _select(panel, "Quiet")
    with patch(Q, return_value=NO):
        panel._apply()
    panel._zen_mock.run_write.assert_not_called()
    assert not panel._busy


def test_unproven_apply_needs_warning_confirm(panel, tmp_path):
    rid = next(r.id for r in panel._results if not r.stock)
    _set_cpu_result(tmp_path, "Max", rid)
    panel.reload()
    _select(panel, "Max")
    with patch(Q, return_value=NO) as q:
        panel._apply()
    assert "UNPROVEN" in q.call_args.args[2]
    panel._zen_mock.run_write.assert_not_called()


def test_apply_refused_while_tuning(panel):
    panel._is_tuning = lambda: True
    _select(panel, "Quiet")
    with patch(Q) as q:
        panel._apply()
    q.assert_not_called()
    assert "tuning" in panel._status.text()


def test_delete_asks_first_and_uses_the_trash(panel, tmp_path):
    _select(panel, "Quiet")
    trashed = []

    def trash(path, boot=None):
        trashed.append(path)
        path.unlink()  # stands in for the Trash in this throwaway folder
        return True, "Moved Quiet to the Trash"

    with patch(Q, return_value=NO), patch("corecycler.gui.profiles_panel.zenwatt_profile.trash", trash):
        panel._delete()
    assert _get(tmp_path, "Quiet") and not trashed
    with patch(Q, return_value=YES), patch("corecycler.gui.profiles_panel.zenwatt_profile.trash", trash):
        panel._delete()
    assert _get(tmp_path, "Quiet") is None and trashed == [tmp_path / "profiles" / "Quiet.toml"]


def test_new_duplicate_save_and_unique(panel, tmp_path):
    _select(panel, "Quiet")
    panel._duplicate()
    assert _get(tmp_path, "Quiet (2)")
    panel._name.setText("Max")
    panel._save()
    assert "already exists" in panel._status.text()
    panel._name.setText("Renamed")
    panel._fmax.setValue(3000)
    panel._save()
    assert _get(tmp_path, "Renamed").fmax_mhz == 3000
    assert _get(tmp_path, "Quiet (2)") is None  # renamed, not copied
    panel._new()
    assert _get(tmp_path, "New profile 1")
    with patch("corecycler.gui.profiles_panel.QInputDialog.getText", return_value=("Calm", True)):
        panel._rename()
    assert _get(tmp_path, "Calm") and _get(tmp_path, "New profile 1") is None


def test_rename_and_hide_result(panel, tmp_path):
    panel._res_combo.setCurrentIndex(1)
    with patch("corecycler.gui.profiles_panel.QInputDialog.getText", return_value=("Best", True)):
        panel._rename_result()
    assert any(r.name == "Best" for r in panel._results)
    panel._toggle_hidden()
    assert panel._res_combo.count() == 2
    panel._show_hidden.setChecked(True)
    assert panel._res_combo.count() == 3


def test_autoswitch_enable_confirm_and_save(panel, tmp_path):
    with patch(Q, return_value=NO):
        panel._auto.setChecked(True)
        panel._toggle_auto(True)
    assert not panel._auto.isChecked()
    with patch(Q, return_value=YES):
        panel._auto.setChecked(True)
        panel._toggle_auto(True)
    assert store.load_autoswitch(tmp_path / "profiles")["enabled"] is True
    assert panel._timer.isActive()
    panel._add_rule_row("steam", "AI GPU")
    panel._save_rules()
    assert {"pattern": "steam", "profile": "AI GPU"} in store.load_autoswitch(tmp_path / "profiles")["rules"]
    panel._timer.stop()


def test_main_window_tuning_state_feeds_panel(monkeypatch):
    from types import SimpleNamespace

    from corecycler.gui.main_window import MainWindow
    from corecycler.power import co_effect, core_limits

    fake = SimpleNamespace(
        _tuner_tab=SimpleNamespace(has_open_run=False),
        _igpu_tab=SimpleNamespace(is_running=False),
        _worker=None,
        _mem_stress_running=False,
    )
    monkeypatch.setattr(core_limits, "tuner_elsewhere", lambda: False)
    assert MainWindow._tuning_active(fake) is False
    fake._igpu_tab.is_running = True
    assert MainWindow._tuning_active(fake) is True
    fake._igpu_tab.is_running = False
    fake._tuner_tab.has_open_run = True  # running or paused here
    assert MainWindow._tuning_active(fake) is True
    fake._tuner_tab.has_open_run = False
    fake._worker = SimpleNamespace(isRunning=lambda: True)  # a manual stress test
    assert MainWindow._tuning_active(fake) is True
    fake._worker = None
    fake._mem_stress_running = True
    assert MainWindow._tuning_active(fake) is True
    fake._mem_stress_running = False
    monkeypatch.setattr(co_effect, "_RUNNING", 1)
    assert MainWindow._tuning_active(fake) is True
    monkeypatch.setattr(co_effect, "_RUNNING", 0)
    monkeypatch.setattr(core_limits, "tuner_elsewhere", lambda: True)  # the service or a CLI run
    assert MainWindow._tuning_active(fake) is True


def test_showing_the_panel_reloads_it(panel):
    from corecycler.profiles import results as res

    res.add_user_cpu_result("Saved later", {0: -40}, 4450, "t", base=panel._base)
    panel.show()
    assert any(r.name == "Saved later" for r in panel._results)
    panel.hide()


# --- Try now / now labels ----------------------------------------------------------


def _profile_files(tmp_path):
    return {p: p.read_bytes() for p in (tmp_path / "profiles").rglob("*") if p.is_file()}


def test_try_now_applies_unsaved_values_without_saving(panel, tmp_path):
    _select(panel, "Quiet")
    panel._igpu_auto.setChecked(False)
    panel._igpu_mhz.setValue(1500)  # not saved
    before = _profile_files(tmp_path)
    with patch(Q, return_value=YES) as q:
        panel._try_now()
    assert q.called
    panel._igpu_mock.set_max.assert_called_with(1500)
    assert _get(tmp_path, "Quiet").igpu_max_mhz != 1500
    assert _profile_files(tmp_path) == before  # no profile file written
    assert "Try now" in panel._try_btn.text() and "without saving" in panel._try_btn.toolTip()


def test_try_now_blocked_while_tuning(panel):
    panel._is_tuning = lambda: True
    _select(panel, "Quiet")
    with patch(Q) as q:
        panel._try_now()
    q.assert_not_called()
    panel._zen_mock.run_write.assert_not_called()
    assert "tuning" in panel._status.text()


def test_try_now_declined_writes_nothing(panel):
    _select(panel, "Quiet")
    with patch(Q, return_value=NO):
        panel._try_now()
    panel._zen_mock.run_write.assert_not_called()


def test_try_now_goes_through_the_clock_guard(panel):
    seen = []
    panel._clock_guard = lambda apply, **kw: seen.append(kw) or False
    _select(panel, "Quiet")
    panel._fmax.setValue(5000)
    with patch(Q) as q:
        panel._try_now()
    assert seen and seen[0]["new_fmax"] == 5000
    q.assert_not_called()
    panel._zen_mock.run_write.assert_not_called()


def test_now_labels_show_values_and_question_mark(panel):
    assert panel._now["stapm"].text() == "now ?"
    panel.set_now(stapm="55 W", fmax=None)
    assert panel._now["stapm"].text() == "now 55 W"
    assert panel._now["fmax"].text() == "now ?"


# --- one profile system ---------------------------------------------------------------

BOOT_TOML = """schema = 1

[target]
codename = "strix-halo"

[curve_optimizer]
all = -17
igpu = -20

[pbo]
fmax_mhz = 5150
tdc_a = 160

[apu]
stapm_w = 132
stapm_time_s = 300
"""


def test_a_boot_profile_file_is_in_the_list_with_its_values(panel, tmp_path):
    (tmp_path / "profiles" / "daily.toml").write_text(BOOT_TOML)
    panel.reload()
    _select(panel, "daily")
    assert panel._fmax.value() == 5150 and panel._spins["tdc"].value() == 160
    assert panel._spins["stapm_time"].value() == 300
    assert panel._slow.text() == "Not set" and panel._igpu_mhz.text() == "Not set"
    assert panel._cpu.currentText() == "From the profile file" and panel._cpu.currentData() is None
    prof = panel._from_editor()
    assert (prof.co_all, prof.co_igpu, prof.igpu_set, prof.cores) == (-17, -20, False, None)


def test_not_set_fields_stay_out_of_the_saved_profile(panel, tmp_path):
    _select(panel, "Quiet")
    panel._slow.set_opt(None)
    panel._spins["tdc_soc"].setValue(60)
    panel._igpu_auto.setChecked(False)
    panel._igpu_mhz.set_opt(None)
    panel._save()
    q = _get(tmp_path, "Quiet")
    assert q.slow_w is None and q.tdc_soc_a == 60 and not q.igpu_set
    assert "slow_w" not in (tmp_path / "profiles" / "Quiet.toml").read_text()
    _select(panel, "Max")
    _select(panel, "Quiet")
    assert panel._slow.text() == "Not set" and panel._spins["tdc_soc"].value() == 60


def test_saving_the_boot_profile_says_to_use_it_at_boot_again(panel, tmp_path):
    path = tmp_path / "profiles" / "Quiet.toml"
    panel._boot_source = lambda: str(path)
    panel.reload()
    _select(panel, "Quiet")
    assert panel._list.currentText().endswith("Quiet (at boot)")
    panel._save()
    assert "Use at boot again" in panel._status.text()
    panel._name.setText("Other")
    panel._save()
    assert "used at boot" in panel._status.text() and path.exists()


def test_profile_buttons_are_short_with_tooltips(panel):
    from PySide6.QtWidgets import QPushButton

    for btn in panel.findChildren(QPushButton):
        if btn.text() in ("Stock", "Max"):
            continue
        assert btn.toolTip(), btn.text()
        assert len(btn.text()) <= 12, btn.text()


def test_saving_a_file_with_comments_asks_first(panel, tmp_path):
    path = tmp_path / "profiles" / "daily.toml"
    path.write_text("# my notes\n" + BOOT_TOML)
    panel.reload()
    _select(panel, "daily")
    panel._spins["stapm"].setValue(100)
    with patch(Q, return_value=NO):
        panel._save()
    assert path.read_text().startswith("# my notes")
    with patch(Q, return_value=YES):
        panel._save()
    assert _get(tmp_path, "daily").stapm_w == 100


def test_an_unreadable_autoswitch_file_is_left_alone(panel, tmp_path):
    path = tmp_path / "profiles" / store.AUTOSWITCH_NAME
    path.write_text("{broken")
    panel.reload()
    assert "could not be read" in panel._status.text()
    with patch(Q, return_value=YES):
        panel._auto.setChecked(True)
        panel._toggle_auto(True)
    assert not panel._auto.isChecked() and not panel._timer.isActive()
    panel._add_rule_row("steam", "AI GPU")
    panel._save_rules()
    assert "could not be read" in panel._status.text()
    _select(panel, "Quiet")
    with patch("corecycler.gui.profiles_panel.QInputDialog.getText", return_value=("Calm", True)):
        panel._rename()
    assert _get(tmp_path, "Calm") is not None
    assert path.read_text() == "{broken"


def test_renaming_by_save_says_when_rules_could_not_follow(panel, tmp_path):
    path = tmp_path / "profiles" / store.AUTOSWITCH_NAME
    path.write_text("{broken")
    _select(panel, "Quiet")
    panel._name.setText("Calm")
    panel._save()
    assert "Saved Calm" in panel._status.text() and "not updated" in panel._status.text()
    assert path.read_text() == "{broken"


ODD = """schema = 1

[apu]
stapm_w = 132.5
slow_w = 146
fast_w = 154
stapm_time_s = 9999
power_mode = "turbo"

[pbo]
ppt_w = 154
tdc_a = 999
scalar = 2.5
fmax_mhz = 4150
"""


def test_untouched_boxes_save_the_file_values_exactly(panel, tmp_path):
    import json
    import tomllib

    path = tmp_path / "profiles" / "odd.toml"
    path.write_text(ODD)
    side = tmp_path / "profiles" / "odd.zenwatt.json"
    side.write_text(json.dumps({"schema": 1, "cpu_clock_limit_mhz": 3550, "cores": "weird"}))
    panel.reload()
    _select(panel, "odd")
    assert panel._stapm.value() == 132.5 and panel._spins["scalar"].value() == 2.5  # decimals shown
    panel._slow.setValue(140)
    panel._save()
    data = tomllib.loads(path.read_text())
    want = tomllib.loads(ODD)
    want["apu"]["slow_w"] = 140
    assert data == want
    assert json.loads(side.read_text()) == {
        "schema": 1,
        "cpu_clock_limit_mhz": 3550,
        "cores": "weird",
        "os_power_mode": None,
    }
    _select(panel, "odd")
    panel._stapm.setValue(120.5)
    panel._save()
    assert tomllib.loads(path.read_text())["apu"]["stapm_w"] == 120.5


def test_rules_naming_a_missing_profile_show_it_and_keep_it(panel, tmp_path):
    pdir = tmp_path / "profiles"
    (pdir / "Broken.toml").write_text("not [valid")
    store.save_autoswitch(
        {
            "enabled": False,
            "rules": [{"pattern": "a", "profile": "Gone"}, {"pattern": "b", "profile": "Broken"}],
            "default": "Gone",
        },
        pdir,
    )
    panel.reload()
    texts = [panel._rules.cellWidget(i, 1).currentText() for i in range(panel._rules.rowCount())]
    assert texts == ["Gone (missing)", "Broken (missing)"]
    assert panel._default.currentText() == "Gone (missing)"
    panel._save_rules()
    auto = store.load_autoswitch(pdir)
    assert [r["profile"] for r in auto["rules"]] == ["Gone", "Broken"] and auto["default"] == "Gone"
    sw = panel._make_switcher()
    applied = []
    sw._apply = lambda name: applied.append(name) or True
    assert not sw._proven("Gone") and not sw._proven("Broken")


def test_a_clamped_box_says_so_and_any_edit_counts(panel, tmp_path):
    import tomllib

    path = tmp_path / "profiles" / "big.toml"
    path.write_text("schema = 1\n\n[pbo]\nedc_a = 9000\nfmax_mhz = 4800\n")
    panel.reload()
    _select(panel, "big")
    edc = panel._spins["edc"]
    shown = edc.value()
    assert shown < 9000 and "9000" in edc.toolTip()
    panel._save()  # untouched: the file value stays
    assert tomllib.loads(path.read_text())["pbo"]["edc_a"] == 9000
    edc.setValue(shown - 1)
    edc.setValue(shown)  # set back on purpose to the shown value
    panel._save()
    assert tomllib.loads(path.read_text())["pbo"]["edc_a"] == shown
    _select(panel, "big")
    assert "9000" not in panel._spins["edc"].toolTip()


def test_an_edited_fmax_brings_its_clock_limit_along(panel, tmp_path, monkeypatch):
    from corecycler.power import fmax_floor

    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: None)
    _select(panel, "Quiet")
    panel._fmax.setValue(3300)
    assert panel._from_editor().clock_limit_mhz == 3300


def test_a_not_copied_notice_from_an_earlier_copy_is_shown_when_the_panel_opens(tmp_path):
    import json

    from corecycler.profiles import workload as wl

    (tmp_path / wl.WORKLOADS_NAME).write_text(
        json.dumps({"seeded": True, "profiles": [{"name": "Good"}, {"name": "Bad", "fmax_mhz": "fast"}]})
    )
    assert "Bad" in store.migrate(tmp_path / "profiles", tmp_path, [])  # e.g. run from another tab; message lost
    assert store.migrate(tmp_path / "profiles", tmp_path, []) is None
    assert "Bad" in store.migration_notice(tmp_path)
    p = ProfilesPanel(
        _zen(),
        _igpu(),
        base=tmp_path,
        snapshot_rows=lambda: [ROW],
        is_tuning=lambda: False,
        async_io=False,
        directory=tmp_path / "profiles",
    )
    assert "Bad" in p._status.text() and "not copied" in p._status.text().lower()
    p._status.setText("")
    p.reload()
    assert "Bad" not in p._status.text()  # shown once per opening


# --- one action row, Apply uses what is on screen, apply log ------------------------------

SAVE_APPLY = "corecycler.gui.profiles_panel._confirm_save_and_apply"


def _row_texts(layout):
    from PySide6.QtWidgets import QFrame, QPushButton

    out = []
    for i in range(layout.count()):
        w = layout.itemAt(i).widget()
        if isinstance(w, QPushButton):
            out.append(w.text())
        elif isinstance(w, QFrame):
            out.append("|")
    return out


def test_button_rows_and_no_bottom_save(panel):
    assert _row_texts(panel.boot_row) == []  # the tab adds the boot buttons
    apply_row = panel._apply_btn.parentWidget().layout()
    assert _row_texts(apply_row) == ["Apply", "Try now", "Save"]
    box = panel._editor_box
    assert not box.isAncestorOf(panel._save_btn) and not box.isAncestorOf(panel._try_btn)
    texts = [b.text() for b in box.findChildren(__import__("PySide6.QtWidgets").QtWidgets.QPushButton)]
    assert "Save" not in texts and "Try now" not in texts


def test_manage_row_order(panel):
    from PySide6.QtWidgets import QPushButton

    btns = [b.text() for b in panel.findChildren(QPushButton)]
    i = btns.index("New")
    assert btns[i : i + 7] == ["New", "Duplicate", "Rename", "Delete", "Import", "Export", "Open folder"]


def test_save_and_apply_saves_then_applies(panel, tmp_path):
    _select(panel, "Quiet")
    panel._igpu_mhz.setValue(1500)
    with patch(SAVE_APPLY, return_value=True) as ask, patch(Q, return_value=YES):
        panel._apply()
    assert "Quiet" in ask.call_args.args[1]
    assert _get(tmp_path, "Quiet").igpu_max_mhz == 1500
    panel._igpu_mock.set_max.assert_called_with(1500)


def test_save_failure_does_not_apply(panel, tmp_path):
    _select(panel, "Quiet")
    panel._igpu_mhz.setValue(1500)
    with (
        patch(SAVE_APPLY, return_value=True),
        patch("corecycler.gui.profiles_panel.store.save", side_effect=OSError("disk full")),
        patch(Q, return_value=YES) as q,
    ):
        panel._apply()
    assert not q.called
    panel._zen_mock.run_write.assert_not_called()
    assert "disk full" in panel._status.text()


def test_cancel_does_nothing(panel, tmp_path, caplog):
    _select(panel, "Quiet")
    panel._igpu_mhz.setValue(1500)
    before = _get(tmp_path, "Quiet").igpu_max_mhz
    with caplog.at_level("INFO"), patch(SAVE_APPLY, return_value=False), patch(Q) as q:
        panel._apply()
    assert not q.called
    panel._zen_mock.run_write.assert_not_called()
    assert _get(tmp_path, "Quiet").igpu_max_mhz == before
    assert "cancelled by user" in caplog.text


def test_no_dialog_without_edits(panel):
    _select(panel, "Quiet")
    with patch(SAVE_APPLY) as ask, patch(Q, return_value=YES):
        panel._apply()
    assert not ask.called
    assert panel._status.text().startswith("Applied")


def test_stock_apply_skips_save_dialog(panel):
    from corecycler.profiles import builtin

    panel._list.setCurrentIndex(0)
    for i in range(panel._list.count()):
        if panel._list.itemData(i) == builtin.STOCK_KEY:
            panel._list.setCurrentIndex(i)
    assert not panel._has_unsaved()


def test_log_applied_and_declined(panel, caplog):
    _select(panel, "Quiet")
    with caplog.at_level("INFO"), patch(Q, return_value=YES):
        panel._apply()
    assert "apply: Quiet applied" in caplog.text
    caplog.clear()
    panel._igpu_mock.set_max.return_value = (True, "ok")
    _select(panel, "Quiet")
    panel._igpu_mhz.setValue(1500)
    with caplog.at_level("INFO"), patch(Q, return_value=NO):
        panel._try_now()
    assert "try now: Quiet cancelled by user" in caplog.text


def test_log_refused_and_failed(panel, caplog):
    _select(panel, "Quiet")
    panel._is_tuning = lambda: True
    with caplog.at_level("INFO"), patch(Q):
        panel._apply()
    panel._is_tuning = lambda: False
    caplog.clear()
    panel._igpu_mock.set_max.return_value = (False, "card said no")
    with caplog.at_level("INFO"), patch(Q, return_value=YES):
        panel._apply()
    assert "failed" in caplog.text and "card said no" in caplog.text
    assert "card said no" in panel._status.text()


def test_every_button_and_checkbox_has_a_tooltip(panel):
    from PySide6.QtWidgets import QCheckBox, QPushButton, QToolButton

    kinds = (QPushButton, QCheckBox, QToolButton)
    missing = [w.text() for k in kinds for w in panel.findChildren(k) if not w.toolTip().strip()]
    assert missing == []


# --- unsaved changes ---------------------------------------------------------------

DIALOG = "corecycler.gui.profiles_panel._confirm_unsaved"


def _edited(panel, name="Quiet"):
    _select(panel, name)
    panel._fmax.setValue(3111)
    assert panel._has_unsaved()


def test_switching_with_edits_save(panel, tmp_path):
    _edited(panel)
    with patch(DIALOG, return_value="save") as ask:
        _select(panel, "Max")
    assert ask.call_args.args[1] == "Quiet"
    assert _get(tmp_path, "Quiet").fmax_mhz == 3111
    assert panel._current_name() == "Max"
    assert not panel._has_unsaved()


def test_switching_with_edits_discard_writes_nothing(panel, tmp_path):
    before = _get(tmp_path, "Quiet").fmax_mhz
    files = _profile_files(tmp_path)
    _edited(panel)
    with patch(DIALOG, return_value="discard"):
        _select(panel, "Max")
    assert panel._current_name() == "Max"
    assert _get(tmp_path, "Quiet").fmax_mhz == before
    assert _profile_files(tmp_path) == files
    _select(panel, "Quiet")  # back: the file's value, not the edit
    assert panel._fmax.value() != 3111


def test_switching_with_edits_cancel_stays_and_keeps_edits(panel):
    _edited(panel)
    with patch(DIALOG, return_value="cancel"):
        _select(panel, "Max")
    assert panel._current_name() == "Quiet"
    assert panel._fmax.value() == 3111
    assert panel._has_unsaved()


def test_failed_save_stays_on_the_profile(panel):
    _edited(panel)
    panel._name.setText("Max")  # taken: the save is refused
    with patch(DIALOG, return_value="save"):
        _select(panel, "Max")
    assert panel._current_name() == "Quiet"
    assert "already exists" in panel._status.text()


def test_no_prompt_without_edits_or_for_stock(panel):
    with patch(DIALOG) as ask:
        _select(panel, "Quiet")
        _select(panel, "Max")
        _select(panel, "/builtin/stock")
        _select(panel, "Quiet")
    ask.assert_not_called()
    _edited(panel)
    with patch(DIALOG, return_value="discard"):
        _select(panel, "/builtin/stock")
    with patch(DIALOG) as ask:  # Stock has nothing to save
        assert panel.confirm_close()
        _select(panel, "Quiet")
    ask.assert_not_called()


def test_confirm_close_save_discard_cancel(panel, tmp_path):
    _edited(panel)
    with patch(DIALOG, return_value="cancel"):
        assert not panel.confirm_close()
    assert panel._fmax.value() == 3111
    with patch(DIALOG, return_value="save"):
        assert panel.confirm_close()
    assert _get(tmp_path, "Quiet").fmax_mhz == 3111
    panel._fmax.setValue(3222)
    with patch(DIALOG, return_value="discard"):
        assert panel.confirm_close()
    assert _get(tmp_path, "Quiet").fmax_mhz == 3111


def test_window_close_asks_the_panel():
    from types import SimpleNamespace

    from PySide6.QtGui import QCloseEvent

    from corecycler.gui.main_window import MainWindow

    for allowed in (False, True):
        panel = SimpleNamespace(confirm_close=lambda allowed=allowed: allowed)
        fake = SimpleNamespace(
            _zensmu_tab=SimpleNamespace(_workload_panel=panel), _closing=False, _worker=None, _quitting=True, _tray=None
        )
        ev = QCloseEvent()
        ev.accept()
        with contextlib.suppress(AttributeError):  # the rest of the close path needs a real window
            MainWindow.closeEvent(fake, ev)
        assert (not allowed) == (not ev.isAccepted())


def test_unsaved_edits_survive_a_tab_switch(panel):
    _edited(panel)
    panel.hide()
    panel.show()
    assert panel._fmax.value() == 3111


# --- frozen action bar and field order ---------------------------------------------


def test_action_bar_list_and_editor_share_one_page_without_inner_scroll(panel):
    from PySide6.QtWidgets import QAbstractScrollArea, QPushButton, QScrollArea

    assert not panel.findChildren(QScrollArea)  # the tab scrolls as a whole
    for btn in panel.findChildren(QPushButton):
        if btn.text() in ("Apply", "Save", "Try now", "New", "Duplicate", "Rename", "Delete", "Import", "Export"):
            assert panel.isAncestorOf(btn), btn.text()
    assert panel.isAncestorOf(panel._list)
    assert panel.isAncestorOf(panel._fields)
    assert panel.isAncestorOf(panel._rules)  # auto-switch stays reachable
    assert isinstance(panel._rules, QAbstractScrollArea)


def test_power_limits_sit_together_in_order(panel):
    main = panel._fields.layout().itemAt(0).layout()  # the unfolded part of the editor
    keys = [k for k, _a, _s, _c in _FIELDS]
    order = ["stapm", "slow", "apu_slow", "fast", "ppt"]
    assert keys[:5] == order
    rows = [main.itemAt(i, main.ItemRole.FieldRole).widget() for i in range(main.rowCount())]
    pos = [rows.index(panel._rows_w[k]) for k in order]
    assert pos == sorted(pos) and pos[-1] - pos[0] <= 5  # only the Flat power box in between
    labels = {k: main.labelForField(panel._rows_w[k]).text() for k in order}
    assert labels["apu_slow"] == "APU slow PPT" and labels["ppt"] == "PBO PPT"
    for k in order:
        assert not any(sec.body.isAncestorOf(panel._rows_w[k]) for sec in panel._sections.values())


# --- values past zensmu's soft limits: one question, same path for apply and Try now ----

_SOFT = (
    "error: value -50 for co_margin exceeds conservative safety threshold (>= -35); pass --allow-extreme to override"
)


def _soft_zen(panel):
    seen = []

    def run_write(args, allow_extreme=False, preview=False, **_kw):
        seen.append((tuple(args), preview, allow_extreme))
        if args[:2] == ["co", "set"] and not allow_extreme:
            return False, _SOFT
        return True, "ok"

    panel._zen_mock.run_write.side_effect = run_write
    return seen


def _co50(panel, tmp_path):
    """Quiet, with a CPU result and no Fmax step (the firmware floor is not under test)."""
    rid = next(r.id for r in panel._results if not r.stock)
    e = store.find("Quiet", tmp_path / "profiles")
    e.profile.cpu_result, e.profile.fmax_mhz = rid, None
    store.save(e.path, e.profile)
    panel.reload("Quiet")
    _select(panel, "Quiet")


def _ask(clicked_apply):
    """Stand-in for the soft-limit dialog: records the text, answers apply anyway or cancel."""
    texts = []

    def ask(self, prof, rep, origin):
        texts.append([w for _l, w in rep.needs_extreme])
        return clicked_apply

    return texts, ask


@pytest.mark.parametrize("entry", ["_apply", "_try_now"])
def test_soft_limit_dialog_cancel_writes_nothing(panel, tmp_path, entry):
    seen = _soft_zen(panel)
    _co50(panel, tmp_path)
    texts, ask = _ask(False)
    with patch(Q, return_value=YES), patch.object(type(panel), "_ask_extreme", ask):
        getattr(panel, entry)()
    assert texts and "Curve optimizer" in texts[0][0]
    assert all(pv for _a, pv, _e in seen)  # dry runs only
    assert "cancelled" in panel._status.text()


@pytest.mark.parametrize("entry", ["_apply", "_try_now"])
def test_soft_limit_dialog_yes_applies_with_the_flag(panel, tmp_path, entry):
    seen = _soft_zen(panel)
    _co50(panel, tmp_path)
    texts, ask = _ask(True)
    with patch(Q, return_value=YES), patch.object(type(panel), "_ask_extreme", ask):
        getattr(panel, entry)()
    assert texts
    assert (("co", "set"), False, True) in [(a[:2], pv, e) for a, pv, e in seen]


@pytest.mark.parametrize("entry", ["_apply", "_try_now"])
def test_per_core_co_goes_through_the_app_driver(panel, tmp_path, entry):
    from tests.test_profiles_workload import FakeSmu

    seen = []

    def run_write(args, allow_extreme=False, preview=False, **_kw):
        seen.append((tuple(args), preview, allow_extreme))
        return (False, _SOFT) if "--core" in args and not allow_extreme else (True, "ok")

    panel._zen_mock.run_write.side_effect = run_write
    _co50(panel, tmp_path)
    smu = FakeSmu()
    panel._smu = lambda: smu
    asked = []

    def ask(self, prof, rep, origin):
        asked.append(rep.extreme_password)
        return True

    with patch(Q, return_value=YES), patch.object(type(panel), "_ask_extreme", ask):
        getattr(panel, entry)()
    # -20 is inside the safe limit: no question; zensmu would have refused it (see run_write).
    assert asked == [] and smu.sets == [{0: -20}]
    assert seen and not [a for a, _pv, _e in seen if "--core" in a]


def test_editor_fields_stop_at_zensmu_hard_bounds(panel):
    assert panel._spins["tdc_soc"].maximum() == 100
    assert panel._spins["edc_soc"].maximum() == 150
    assert panel._spins["tdc"].minimum() == 9  # one step below 10 is "Not set"


# --- the iGPU re-check follows the applied profile ---

FOLLOW = "corecycler.gui.profiles_panel.igpu_boot.follow"


def test_apply_points_the_igpu_recheck_at_the_profile(panel):
    _select(panel, "Quiet")
    emitted = []
    panel.applied.connect(lambda: emitted.append(1))
    with patch(Q, return_value=YES), patch(FOLLOW, return_value=None) as follow:
        panel._apply()
    follow.assert_called_once_with(True, 1800, trying=False)
    assert emitted == [1] and panel._status.text().startswith("Applied")


def test_try_now_pauses_the_igpu_recheck(panel):
    _select(panel, "Quiet")
    with patch(Q, return_value=YES), patch(FOLLOW, return_value=None) as follow:
        panel._try_now()
    follow.assert_called_once_with(True, 1800, trying=True)


def test_a_follow_failure_is_added_to_the_status(panel):
    _select(panel, "Quiet")
    with patch(Q, return_value=YES), patch(FOLLOW, return_value="iGPU re-check not updated: boom"):
        panel._apply()
    assert panel._status.text().startswith("Applied") and panel._status.text().endswith("not updated: boom")


def test_auto_switch_points_the_igpu_recheck_at_the_profile(panel):
    with patch(FOLLOW, return_value=None) as follow:
        assert panel._make_switcher()._apply("Quiet")
    follow.assert_called_once_with(True, 1800)


def test_a_failed_apply_leaves_the_igpu_recheck(panel):
    from types import SimpleNamespace

    prof = store.find("Quiet", panel._dir).profile
    rep = SimpleNamespace(ok=False, refused=False, rolled_back=True, message="Failed")
    with patch(FOLLOW) as follow:
        panel._after_apply(prof, rep, "apply")
    follow.assert_not_called()


# --- profile dropdown ----------------------------------------------------------------


def test_dropdown_has_stock_and_picking_loads_the_editor(panel):
    from corecycler.profiles import builtin

    assert panel._list.itemData(0) == builtin.STOCK_KEY
    _select(panel, "Max")
    assert panel._current_name() == "Max"
    assert panel._name.text() == "Max"
    panel._list.setCurrentIndex(0)
    assert panel._is_stock()


def test_cancel_in_unsaved_prompt_restores_the_dropdown(panel):
    _select(panel, "Quiet")
    _edited(panel)
    other = panel._list.findData("Max")
    with patch(DIALOG, return_value="cancel") as ask:
        panel._list.setCurrentIndex(other)
    assert ask.call_count == 1  # restoring the old item did not ask again
    assert panel._current_name() == "Quiet"
    assert panel._fmax.value() == 3111  # edits kept


def test_dropdown_follows_new_duplicate_rename_delete(panel, tmp_path):
    _select(panel, "Quiet")
    panel._duplicate()
    assert panel._current_name() == "Quiet (2)"
    panel._new()
    assert panel._current_name() == "New profile 1"
    with patch("corecycler.gui.profiles_panel.QInputDialog.getText", return_value=("Calm", True)):
        panel._rename()
    assert panel._current_name() == "Calm"

    def trash(path, boot=None):
        path.unlink()  # stands in for the Trash in this throwaway folder
        return True, "Moved to the Trash"

    with patch(Q, return_value=YES), patch("corecycler.gui.profiles_panel.zenwatt_profile.trash", trash):
        panel._delete()
    assert panel._list.findData("Calm") < 0 and panel._current_name() is not None


@pytest.mark.parametrize("width", [1000, 1280])
def test_settings_fit_without_horizontal_scroll(panel, width):
    from PySide6.QtWidgets import QApplication

    panel.resize(width, 900)
    panel.show()
    QApplication.processEvents()
    assert panel.minimumSizeHint().width() <= panel.width()
    panel.hide()


def test_action_buttons_share_one_size(panel):
    from PySide6.QtWidgets import QApplication

    panel.show()
    QApplication.processEvents()
    btns = [panel._apply_btn, panel._save_btn, panel._try_btn, panel._delete_btn, panel._import_btn]
    assert len({b.minimumWidth() for b in btns}) == 1
    panel.hide()
