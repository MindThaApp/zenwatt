"""The built-in, read-only Stock profile: list, plan, never on disk, copies, auto-switch id."""

from __future__ import annotations

import copy
import json
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from corecycler.gui.profiles_panel import ProfilesPanel
from corecycler.power import core_limits, fmax_floor, stock_values, zenwatt_profile
from corecycler.profiles import builtin, store
from corecycler.profiles import workload as wl
from corecycler.profiles.results import STOCK_CPU, STOCK_GPU, list_results
from tests import sample_profiles

Q = "corecycler.gui.profiles_panel.QMessageBox.question"
YES = QMessageBox.StandardButton.Yes
NO = QMessageBox.StandardButton.No
DEF = {
    "stapm": 120,
    "slow": 140,
    "fast": 160,
    "apu_slow": 80,
    "ppt": 160,
    "tdc": 200,
    "edc": 300,
    "tctl": 100,
    "scalar": 1,
}
REC = {"values": DEF, "recorded_at": "2026-12-16T10:00:00+00:00", "boot_id": "b1"}
# What the chip's fused data reports; Stock no longer uses it for power values.
FUSED = {"tdp_w": 55, "slow_w": 70, "fast_w": 80, "ppt_w": 80, "edc_a": None}


def _record(p, values, boot="b1"):
    """Store a board-defaults record where the panel reads it, then let the panel pick it up."""
    base = p._defaults_base
    base.mkdir(parents=True, exist_ok=True)
    rec = {"schema": 1, "boot_id": boot, "recorded_at": "2026-12-16T10:00:00+00:00", "values": values}
    (base / "board-defaults.json").write_text(json.dumps(rec))
    p.reload_defaults()


def _mk(tmp_path):
    QApplication.instance() or QApplication([])
    zen = MagicMock()
    zen.pbo_get.return_value = MagicMock(fmax_mhz=4800.0)
    zen.run_write.return_value = (True, "ok")
    zen.telemetry.return_value = None
    ig = MagicMock()
    ig.read.return_value = MagicMock(range_max=2900, od_max=2900)
    ig.set_max.return_value = (True, "ok")
    sample_profiles.write(tmp_path / "profiles")
    return ProfilesPanel(
        zen, ig, base=tmp_path, snapshot_rows=lambda: [], is_tuning=lambda: False, async_io=False,
        directory=tmp_path / "profiles", defaults_base=tmp_path / "data",
    )  # fmt: skip


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setattr(fmax_floor, "hardware_max_mhz", lambda base=None: 5100)
    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: 4150)
    p = _mk(tmp_path)
    _record(p, DEF)
    return p


@pytest.fixture
def unfed(tmp_path, monkeypatch):
    monkeypatch.setattr(fmax_floor, "hardware_max_mhz", lambda base=None: 5100)
    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: 4150)
    return _mk(tmp_path)


def _names(p):
    return [p._list.itemData(i) for i in range(p._list.count())]


def _texts(p):
    return [p._list.itemText(i) for i in range(p._list.count())]


def _select(p, name):
    p._list.setCurrentIndex(_names(p).index(name))


def _plan(prof, results):
    cur = wl.CurrentState(fmax_mhz=4800.0, igpu_max_mhz=2000, limits=(100, 100, 100))
    return wl.plan_apply(prof, results, cur, False, 2900, capper=None, cpu_base=None)


def test_stock_is_first_proven_and_not_on_disk(panel, tmp_path):
    assert _names(panel)[0] == builtin.STOCK_KEY
    assert _texts(panel)[0] == "[Proven] Stock"
    assert not any(p.stem.startswith("Stock") for p in (tmp_path / "profiles").glob("*"))
    assert panel._current_name() != builtin.STOCK_KEY  # a user profile is still the default selection


def test_user_profile_named_stock_coexists(tmp_path, monkeypatch):
    monkeypatch.setattr(fmax_floor, "hardware_max_mhz", lambda base=None: None)
    p = _mk(tmp_path)
    store.create(tmp_path / "profiles", wl.WorkloadProfile(name="Stock", fmax_mhz=3000))
    p.reload()
    assert _texts(p)[0] == "[Proven] Stock (built-in)"
    assert "Stock" in _names(p) and builtin.STOCK_KEY in _names(p)
    assert store.find("Stock", tmp_path / "profiles").profile.fmax_mhz == 3000  # untouched


def test_stock_plan_lifts_everything(panel, monkeypatch, tmp_path):
    prof = builtin.stock_profile(REC)
    assert (prof.stapm_w, prof.slow_w, prof.fast_w) == (120, 140, 160)
    assert (prof.cpu_result, prof.gpu_result) == (STOCK_CPU, STOCK_GPU)
    assert prof.fmax_mhz == 5100 and prof.igpu_max_mhz == stock_values.stock("igpu_clk") == 2900
    assert prof.os_power_mode == "balanced"
    monkeypatch.setattr(core_limits, "current", lambda capper=None: {0: 3000})
    results = list_results(base=tmp_path, rows=[])
    assert wl.check(prof, results, 2900).proven
    plan = _plan(prof, results)
    assert not plan.refused
    labels = [s.label for s in plan.steps]
    assert any("Reset core offsets" in t for t in labels)
    assert any(s.core_mhz == () for s in plan.steps)  # per-core limits lifted
    fmax = next(s for s in plan.steps if s.fmax is not None)
    assert fmax.fmax == 5100 and fmax.fmax_limit is None  # no Linux clock limit
    assert any("OS power mode to Balanced" in t for t in labels)
    assert any("iGPU offset to 0" in t for t in labels) and any("2900" in t for t in labels)
    assert any("120/140/160" in t for t in labels)


def test_stock_resets_every_field_with_a_known_stock_value():
    prof = builtin.stock_profile(REC)
    assert (prof.ppt_w, prof.tdc_a, prof.edc_a, prof.tctl_c) == (160, 200, 300, 100)
    assert (prof.apu_slow_w, prof.scalar) == (80, 1)
    assert prof.tdc_soc_a is None  # zensmu cannot read it back, so it is not recorded
    assert builtin.refusal(prof, REC) is None
    # No stock value exists for these: they stay Not set, and the note names them.
    for attr in ("stapm_time_s", "slow_time_s", "edc_soc_a", "apu_skin_c", "dgpu_skin_c", "mode"):
        assert getattr(prof, attr) is None
    note = builtin.unknown_note(prof, REC)
    assert "SoC EDC" in note and "SoC TDC" in note and "recorded 2026-12-16" in note
    labels = [s.label for s in _plan(prof, list_results(rows=[])).steps]
    assert any("Set PBO" in t and "ppt 160" in t and "scalar 1" in t for t in labels)
    assert any("Set APU" in t and "apu_slow 80" in t for t in labels)


def test_unknown_fused_refuses_apply_try_and_says_why(unfed):
    assert builtin.stock_profile(None).stapm_w is None
    _select(unfed, builtin.STOCK_KEY)
    assert "default power limits aren't recorded yet" in unfed._status.text()
    with patch(Q) as q:
        for action in (unfed._apply, unfed._try_now):
            action()
            assert "default power limits aren't recorded yet" in unfed._status.text()
    q.assert_not_called()
    unfed._zen.run_write.assert_not_called()


def test_a_missing_core_field_after_the_read_refuses(unfed):
    _record(unfed, {k: v for k, v in DEF.items() if k != "stapm"})
    _select(unfed, builtin.STOCK_KEY)
    with patch(Q) as q:
        unfed._apply()
    q.assert_not_called()
    assert "STAPM" in unfed._status.text() and "can't apply Stock" in unfed._status.text()


def test_unreadable_hardware_max_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(fmax_floor, "hardware_max_mhz", lambda base=None: None)
    p = _mk(tmp_path)
    _record(p, DEF)
    _select(p, builtin.STOCK_KEY)
    with patch(Q) as q:
        p._apply()
    q.assert_not_called()
    assert "hardware maximum clock" in p._status.text()


def test_fmax_uses_the_same_hardware_max_as_the_clock_limit(panel):
    prof = builtin.stock_profile(REC)
    assert prof.fmax_mhz == fmax_floor.hardware_max_mhz() and prof.clock_limit_mhz is None


def test_auto_switch_skips_stock_until_ready_then_applies(unfed):
    unfed._rules.setRowCount(0)
    unfed._add_rule_row("game", builtin.STOCK_ID)
    unfed._save_rules()
    sw = unfed._make_switcher()
    sw._lister = lambda: ["game"]
    sw._need = 1
    assert sw.poll() is None and sw.current is None
    unfed._zen.run_write.assert_not_called()
    assert sw.poll() is None  # still waiting, and retried each poll
    _record(unfed, DEF)
    applied = []
    ok = wl.ApplyReport(True, "ok") if hasattr(wl, "ApplyReport") else None
    with patch("corecycler.gui.profiles_panel.wl.apply", lambda prof, *a, **k: applied.append(prof.name) or ok):
        assert sw.poll() == builtin.STOCK_ID
    assert applied == ["Stock"]


def test_user_file_named_at_stock_is_not_hijacked(panel, tmp_path):
    d = tmp_path / "profiles"
    toml = d / "@stock.toml"
    d.mkdir(exist_ok=True)
    toml.write_text(store.to_files(wl.WorkloadProfile(name="@stock", fmax_mhz=3000), None, None, [], None)[0])
    zenwatt_profile.sidecar_path(toml).write_text(
        store.to_files(wl.WorkloadProfile(name="@stock", fmax_mhz=3000), None, None, [], None)[1]
    )
    panel.reload()
    assert builtin.STOCK_KEY in _names(panel) and "@stock" in _names(panel)
    _select(panel, "@stock")
    assert not panel._is_stock() and panel._fields.isEnabled() and panel._rename_btn.isEnabled()
    assert panel._entry().path == toml and panel._entry().profile.fmax_mhz == 3000
    _select(panel, builtin.STOCK_KEY)
    assert panel._is_stock() and panel._entry().path != toml
    assert "named @stock" in panel._status.text() or panel._at_note_shown
    # A rule value "@stock" still means the built-in; the file is not offered in rule choices.
    assert [v for v, _t in panel._choices()].count("@stock") == 1
    assert panel._make_switcher()  # builds
    # Renaming the file never rewrites rules that mean the built-in.
    panel._add_rule_row("game", builtin.STOCK_ID)
    panel._save_rules()
    assert store.rename_references(d, "@stock", "other") is None
    assert [r["profile"] for r in store.load_autoswitch(d)["rules"]][-1] == "@stock"


def test_stock_files_are_written_only_on_confirm_and_once(panel, tmp_path):
    path = builtin.builtin_path(tmp_path / "profiles")
    _select(panel, builtin.STOCK_KEY)
    assert panel.selected_path() == path and not path.exists()
    with patch("corecycler.gui.profiles_panel.QFileDialog.getSaveFileName", return_value=("", "")):
        panel._export()
    assert not path.exists()  # export cancelled: nothing written
    calls = []
    real = builtin.materialize
    with patch("corecycler.gui.profiles_panel.builtin.materialize", lambda *a, **k: calls.append(1) or real(*a, **k)):
        dest = tmp_path / "out.zenwatt-profile.zip"
        with patch("corecycler.gui.profiles_panel.QFileDialog.getSaveFileName", return_value=(str(dest), "")):
            panel._export()
    assert calls == [1] and dest.exists() and not path.exists()  # exported from a scratch copy


def test_stock_at_boot_is_current_while_defaults_change_and_stale_when_the_file_differs(panel):
    path = panel.stock_files(None, panel.stock_boot_snapshot())
    panel._boot_source = lambda: str(path)
    panel._fill_profiles()
    assert panel._list.itemText(0) == "[Proven] Stock (at boot)"
    _record(panel, {**DEF, "stapm": 110})  # boot Stock makes no power writes, so this changes nothing
    assert panel._list.itemText(0) == "[Proven] Stock (at boot)"
    path.write_text(path.read_text().replace("balanced", "performance"))
    sidecar = zenwatt_profile.sidecar_path(path)
    sidecar.write_text(sidecar.read_text().replace("balanced", "performance"))
    panel._fill_profiles()
    assert "at boot, out of date: press Use at boot again" in panel._list.itemText(0)


def test_rename_references_leaves_the_stock_rule_alone(tmp_path):
    d = tmp_path / "p"
    store.save_autoswitch({"enabled": False, "rules": [{"pattern": "x", "profile": "@stock"}], "default": None}, d)
    assert store.rename_references(d, "@stock", "y") is None
    assert store.load_autoswitch(d)["rules"][0]["profile"] == "@stock"


def test_fused_values_reach_the_editor(panel):
    _select(panel, builtin.STOCK_KEY)
    _record(panel, DEF)
    assert panel._stapm.opt() == 120 and panel._fast.opt() == 160 and panel._fmax.opt() == 5100


def test_read_only_editor_and_disabled_buttons(panel):
    _select(panel, builtin.STOCK_KEY)
    assert not panel._fields.isEnabled()
    for b in (panel._save_btn, panel._rename_btn, panel._delete_btn):
        assert not b.isEnabled() and "read-only" in b.toolTip()
    assert panel._dup_btn.isEnabled() and panel._try_btn.isEnabled() and panel._apply_btn.isEnabled()
    _select(panel, "Quiet")
    assert panel._fields.isEnabled() and panel._save_btn.isEnabled() and panel._delete_btn.isEnabled()
    assert "read-only" not in panel._save_btn.toolTip()


def test_rename_delete_save_do_nothing_for_stock(panel, tmp_path):
    _select(panel, builtin.STOCK_KEY)
    before = sorted(p.name for p in (tmp_path / "profiles").glob("*"))
    with patch("corecycler.gui.profiles_panel.QInputDialog.getText") as ask, patch(Q) as q:
        panel._rename()
        panel._delete()
        panel._save()
    ask.assert_not_called()
    q.assert_not_called()
    assert sorted(p.name for p in (tmp_path / "profiles").glob("*")) == before


def test_duplicate_makes_unique_editable_copies(panel, tmp_path):
    _select(panel, builtin.STOCK_KEY)
    panel._duplicate()
    _select(panel, builtin.STOCK_KEY)
    panel._duplicate()
    names = {e.name for e in store.list_entries(tmp_path / "profiles")}
    assert {"Stock copy", "Stock copy (2)"} <= names
    copy = store.find("Stock copy", tmp_path / "profiles").profile
    assert copy.cpu_result == STOCK_CPU and copy.os_power_mode == "balanced" and copy.fmax_mhz == 5100
    _select(panel, "Stock copy")
    assert panel._fields.isEnabled() and panel._save_btn.isEnabled()


def test_apply_and_try_now_use_stock_values(panel):
    _select(panel, builtin.STOCK_KEY)
    for action in (panel._apply, panel._try_now):
        with patch(Q, return_value=YES) as q:
            action()
        assert "Apply Stock?" in q.call_args.args[2] and "UNPROVEN" not in q.call_args.args[2]
    panel._igpu.set_max.assert_called_with(2900)


def test_try_now_writes_no_profile_file(panel, tmp_path):
    _select(panel, builtin.STOCK_KEY)
    before = sorted(p.name for p in (tmp_path / "profiles").glob("*"))
    with patch(Q, return_value=YES):
        panel._try_now()
    assert sorted(p.name for p in (tmp_path / "profiles").glob("*")) == before


def test_autoswitch_id_round_trip(panel, tmp_path):
    store.create(tmp_path / "profiles", wl.WorkloadProfile(name="Stock", fmax_mhz=3000))
    panel.reload()
    panel._rules.setRowCount(0)
    panel._add_rule_row("game", builtin.STOCK_ID)
    panel._add_rule_row("other", "Stock")
    panel._save_rules()
    saved = json.loads((tmp_path / "profiles" / "autoswitch.json").read_text())
    assert [r["profile"] for r in saved["rules"]] == [builtin.STOCK_ID, "Stock"]
    panel.reload()
    assert panel._rules.rowCount() == 2
    combos = [panel._rules.cellWidget(i, 1) for i in range(2)]
    assert [c.currentData() for c in combos] == [builtin.STOCK_ID, "Stock"]
    assert combos[0].currentText() == "Stock (built-in)" and combos[1].currentText() == "Stock"
    sw = panel._make_switcher()
    assert sw.desired(["game"]) == builtin.STOCK_ID


def test_old_autoswitch_file_still_reads(panel, tmp_path):
    (tmp_path / "profiles" / "autoswitch.json").write_text(
        json.dumps({"enabled": False, "rules": [{"pattern": "x", "profile": "Quiet"}], "default": "Quiet"})
    )
    panel.reload()
    assert panel._rules.cellWidget(0, 1).currentData() == "Quiet" and panel._default.currentData() == "Quiet"


def test_selected_path_for_boot_is_beside_the_folder(panel, tmp_path):
    _select(panel, builtin.STOCK_KEY)
    assert panel.selected_path() == builtin.builtin_path(tmp_path / "profiles")
    path = panel.stock_files()
    assert path == builtin.builtin_path(tmp_path / "profiles")
    assert path.parent != tmp_path / "profiles" and path.exists()
    assert store.load(path).os_power_mode == "balanced"
    assert not list((tmp_path / "profiles").glob("Stock*"))


NULL_EDC = {k: v for k, v in DEF.items() if k != "edc"}


def test_a_null_edc_does_not_block_stock(unfed):
    _record(unfed, NULL_EDC)
    prof = unfed.stock_snapshot()
    assert prof.edc_a is None and builtin.refusal(prof, REC) is None
    _select(unfed, builtin.STOCK_KEY)
    with patch(Q, return_value=NO) as q:
        unfed._apply()
    text = q.call_args.args[2]
    assert "left as they were:" in text and "EDC" in text and "STAPM time" in text and "APU mode" in text
    with patch(Q, return_value=NO) as q:
        unfed._try_now()
    assert "left as they were:" in q.call_args.args[2]


def test_status_after_apply_names_the_leftovers(unfed):
    _record(unfed, NULL_EDC)
    prof = unfed.stock_snapshot()
    unfed._after_apply(prof, wl.ApplyReport(True, "Applied Stock"))
    assert unfed._status.text().startswith("Applied Stock; left as they were: EDC")
    other = wl.WorkloadProfile(name="Mine")
    unfed._after_apply(other, wl.ApplyReport(True, "Applied Mine"))
    assert unfed._status.text() == "Applied Mine"


def test_not_ready_is_said_once_per_wanted_profile(unfed, caplog):
    unfed._rules.setRowCount(0)
    unfed._add_rule_row("game", builtin.STOCK_ID)
    unfed._save_rules()
    sw = unfed._make_switcher()
    sw._lister = lambda: ["game"]
    sw._need = 1
    says = []
    unfed._say = says.append
    with caplog.at_level("WARNING"):
        for _ in range(4):
            sw.poll()
    assert len([r for r in caplog.records if "not ready" in r.message]) == 1
    assert len(says) == 1 and "default power limits aren't recorded yet" in says[0]
    _record(unfed, DEF)
    with patch("corecycler.gui.profiles_panel.wl.apply", lambda *a, **k: wl.ApplyReport(True, "ok")):
        assert sw.poll() == builtin.STOCK_ID
    assert unfed._ready_said is None


def test_only_stock_plans_carry_the_extreme_flag(tmp_path):
    results = list_results(base=tmp_path, rows=[])
    stock = builtin.stock_profile(REC)
    user = copy.deepcopy(stock)
    user.factory = False
    limit_steps = lambda plan: [s for s in plan.steps if s.argv and s.fmax is None and s.argv[0] in ("apu", "pbo")]  # noqa: E731
    sp, up = _plan(stock, results), _plan(user, results)
    assert limit_steps(sp) and all(s.extreme for s in limit_steps(sp))
    assert limit_steps(up) and not any(s.extreme for s in limit_steps(up))
    assert not any(s.extreme for s in sp.steps if s not in limit_steps(sp))


def _run_apply(prof, results, refuse_text=None):
    """apply() against a fake zensmu; returns (report, [(args, allow_extreme, preview)])."""
    calls = []
    zen = MagicMock()

    def run_write(args, allow_extreme=False, preview=False, **_kw):
        calls.append((list(args), allow_extreme, preview))
        if refuse_text and not allow_extreme and "--ppt" in args:
            return False, refuse_text
        return True, "ok"

    zen.run_write.side_effect = run_write
    ig = MagicMock()
    ig.set_max.return_value = (True, "ok")
    cur = wl.CurrentState(fmax_mhz=4800.0, igpu_max_mhz=2000, limits=(100, 100, 100))
    with (
        patch.object(wl.fmax_floor, "apply_fmax", return_value=MagicMock(ok=True, message="ok")),
        patch.object(wl.os_power_mode, "set_mode", return_value=(True, "ok")),
    ):
        rep = wl.apply(prof, zen, ig, results, is_tuning=lambda: False, current=cur, card_max_mhz=2900)
    return rep, calls


def _ppt_ext(calls):
    """allow_extreme of every call of the PBO step that sets the factory PPT."""
    return [ext for a, ext, _p in calls if "--ppt" in a]


def test_stock_applies_without_extreme_when_the_guard_does_not_refuse(tmp_path):
    results = list_results(base=tmp_path, rows=[])
    rep, calls = _run_apply(builtin.stock_profile(REC), results)
    assert rep.ok and _ppt_ext(calls) == [False, False]  # preview and write; no zenwatt-extreme, no password


def test_only_the_refused_step_escalates(tmp_path):
    results = list_results(base=tmp_path, rows=[])
    rep, calls = _run_apply(builtin.stock_profile(REC), results, "value exceeds the soft limit; use --allow-extreme")
    assert rep.ok
    assert _ppt_ext(calls) == [False, True, True]  # preview refused, retried with the flag, then written
    # the other steps (e.g. the Fmax step and the APU limits) keep their own rule
    assert not any(ext for a, ext, _p in calls if "--ppt" not in a and a[0] == "co")


def test_another_preview_failure_stays_a_failure(tmp_path):
    results = list_results(base=tmp_path, rows=[])
    rep, calls = _run_apply(builtin.stock_profile(REC), results, "zensmu: device busy")
    assert not rep.ok and "device busy" in rep.message
    assert _ppt_ext(calls) == [False]  # one preview, no retry with the flag


def test_a_user_profile_never_escalates_by_itself(tmp_path):
    results = list_results(base=tmp_path, rows=[])
    user = copy.deepcopy(builtin.stock_profile(REC))
    user.factory = False
    rep, calls = _run_apply(user, results, "exceeds the soft limit; use --allow-extreme")
    # not by itself: it asks first, and nothing is written
    assert not rep.ok and rep.needs_extreme and all(pv for _a, _e, pv in calls)


def test_stock_copy_is_an_ordinary_profile(panel, tmp_path):
    _select(panel, builtin.STOCK_KEY)
    panel._duplicate()
    assert store.find("Stock copy", tmp_path / "profiles").profile.factory is False


def test_boot_writes_the_same_stock_that_was_checked(panel, tmp_path):
    snap = panel.stock_snapshot()
    _record(panel, {**DEF, "stapm": 99})  # values change after the dialog was built
    path = panel.stock_files(None, snap)
    assert store.load(path).stapm_w == 120
    assert panel.stock_snapshot().stapm_w == 99


# --- recording this PC's defaults -------------------------------------------------------------


from corecycler.power import power_writes  # noqa: E402
from corecycler.profiles import board_defaults  # noqa: E402

PERSIST_OFF = {"service_enabled": False, "active_profile_path": "/etc/zensmu/active.toml"}
READING = MagicMock(stapm_limit_w=120.0, slow_limit_w=140.0, fast_limit_w=160.0, apu_slow_limit_w=80.0)
PBO = MagicMock(ppt_w=160.0, tdc_a=200.0, edc_a=None, tctl_c=100.0, scalar=1.0)


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(power_writes, "boot_id", lambda: "boot-2")
    monkeypatch.setattr(power_writes, "uptime_s", lambda: 120.0)  # opened soon after the restart
    return tmp_path / "data"


def _rec(board, **kw):
    return board_defaults.record_if_clean(READING, PBO, kw.get("persist", PERSIST_OFF), kw.get("src"), base=board)


def test_clean_first_read_is_recorded(board):
    assert _rec(board) is None
    data = board_defaults.load(board)
    assert data["boot_id"] == "boot-2" and data["recorded_at"]
    assert data["values"] == {
        "stapm": 120.0,
        "slow": 140.0,
        "fast": 160.0,
        "apu_slow": 80.0,
        "ppt": 160.0,
        "tdc": 200.0,
        "tctl": 100.0,
        "scalar": 1.0,
    }  # the null EDC is left out


def test_an_app_write_this_boot_makes_the_reading_unclean(board):
    power_writes.mark(board)
    assert "power write" in _rec(board)
    assert board_defaults.load(board) is None


def test_the_marker_is_per_boot(board, monkeypatch):
    monkeypatch.setattr(power_writes, "boot_id", lambda: "boot-1")
    power_writes.mark(board)
    assert power_writes.written_this_boot(board)
    monkeypatch.setattr(power_writes, "boot_id", lambda: "boot-2")
    assert not power_writes.written_this_boot(board)
    assert _rec(board) is None


def test_remembered_values_make_it_unclean(board):
    assert board_defaults.record_if_clean(READING, PBO, PERSIST_OFF, None, remembered=True, base=board)
    assert board_defaults.load(board) is None


def _boot_toml(tmp_path, body):
    f = tmp_path / "boot.toml"
    f.write_text(body)
    return f


def test_a_boot_profile_that_sets_power_makes_it_unclean(board, tmp_path):
    src = _boot_toml(tmp_path, "[apu]\nstapm_w = 100\n")
    assert "boot profile" in _rec(board, src=str(src))
    active = _boot_toml(tmp_path, "[pbo]\nppt_w = 150\n")
    on = {"service_enabled": True, "active_profile_path": str(active)}
    assert "boot profile" in _rec(board, persist=on)
    assert board_defaults.load(board) is None


def test_a_boot_profile_without_power_values_is_clean(board, tmp_path):
    src = _boot_toml(tmp_path, "[pbo]\nfmax_mhz = 5000\n")
    on = {"service_enabled": True, "active_profile_path": str(src)}
    assert _rec(board, src=str(src), persist=on) is None


def test_unknown_boot_state_is_not_clean(board):
    assert _rec(board, persist=None)
    assert board_defaults.load(board) is None


def test_the_file_is_replaced_only_on_a_clean_boot(board, monkeypatch):
    assert _rec(board) is None
    first = board_defaults.load(board)
    monkeypatch.setattr(power_writes, "boot_id", lambda: "boot-3")
    power_writes.mark(board)  # an unclean boot keeps the old file
    assert _rec(board)
    assert board_defaults.load(board) == first
    monkeypatch.setattr(power_writes, "boot_id", lambda: "boot-4")  # a clean boot: newer values win
    newer = MagicMock(stapm_limit_w=100.0, slow_limit_w=100.0, fast_limit_w=100.0, apu_slow_limit_w=None)
    assert board_defaults.record_if_clean(newer, PBO, PERSIST_OFF, None, base=board) is None
    assert board_defaults.load(board)["values"]["stapm"] == 100.0
    assert board_defaults.load(board)["boot_id"] == "boot-4"
    assert board_defaults.record_if_clean(READING, PBO, PERSIST_OFF, None, base=board) == "already recorded this boot"


def test_zensmu_writes_set_the_marker_before_writing(tmp_path, monkeypatch):
    from corecycler.power.zensmu import ZenSmu

    seen = []
    monkeypatch.setattr(power_writes, "mark", lambda base=None: seen.append("mark"))
    zen = ZenSmu()
    monkeypatch.setattr(zen, "binary", lambda: "/nonexistent/zensmu")
    with patch(
        "corecycler.power.zensmu.subprocess.run",
        side_effect=lambda *a, **k: seen.append("run") or MagicMock(returncode=0, stderr="", stdout=""),
    ):
        zen.run_write(["apu", "set", "--stapm", "50"])
        zen.run_write(["apu", "set", "--stapm", "50"], preview=True)
        zen.run_write(["co", "set", "--all", "-5"])
    assert seen[:2] == ["mark", "run"] and seen.count("mark") == 1  # not for a preview or a CO write


def test_stock_refuses_without_a_recording_and_says_how_it_is_recorded(unfed):
    _select(unfed, builtin.STOCK_KEY)
    with patch(Q) as q:
        unfed._apply()
        unfed._try_now()
    q.assert_not_called()
    assert "recorded the first time ZenWatt starts after a boot" in unfed._status.text()


def test_stock_plan_uses_the_recorded_values_not_the_fused_ones(panel):
    prof = panel.stock_snapshot()
    assert (prof.stapm_w, prof.slow_w, prof.fast_w, prof.ppt_w) == (120, 140, 160, 160)
    assert builtin.stock_profile({"values": {}, "recorded_at": None}).ppt_w is None
    # the fused values are not a source for Stock any more
    panel.refresh_stock(fused={"tdp_w": 55, "slow_w": 70, "fast_w": 80, "ppt_w": 80})
    assert panel.stock_snapshot().stapm_w == 120
    labels = [s.label for s in _plan(prof, list_results(rows=[])).steps]
    assert any("120/140/160" in t for t in labels)


def test_editor_note_says_where_the_values_come_from(panel):
    _select(panel, builtin.STOCK_KEY)
    assert "This PC's defaults, recorded 2026-12-16" in panel._status.text()


def test_stock_at_boot_snapshot_has_no_power_values(panel):
    boot = panel.stock_boot_snapshot()
    assert all(getattr(boot, a) is None for a in builtin.POWER_ATTRS)
    assert boot.cpu_result == STOCK_CPU and boot.os_power_mode == "balanced" and boot.igpu_max_mhz == 2900
    assert panel.stock_snapshot().stapm_w == 120  # Apply still uses the recorded values


def _earlier_tracking(board, boot="boot-0", up=50.0):
    board.mkdir(parents=True, exist_ok=True)
    (board / power_writes.TRACKING_NAME).write_text(json.dumps({"boot_id": boot, "uptime_s": up}))


def test_tracking_started_in_an_earlier_boot_is_clean_at_any_uptime(board, monkeypatch):
    _earlier_tracking(board)
    monkeypatch.setattr(power_writes, "uptime_s", lambda: 86400.0)
    assert _rec(board) is None


def test_first_start_this_boot_soon_after_restart_is_clean(board):
    assert _rec(board) is None
    tracking = json.loads((board / power_writes.TRACKING_NAME).read_text())
    assert tracking == {"boot_id": "boot-2", "uptime_s": 120.0}


def test_first_start_this_boot_late_records_nothing(board, monkeypatch):
    monkeypatch.setattr(power_writes, "uptime_s", lambda: 3600.0)  # older builds may have written before
    assert "10 minutes" in _rec(board)
    assert board_defaults.load(board) is None


def test_tracking_is_never_replaced_once_started(board, monkeypatch):
    _earlier_tracking(board, boot="boot-2", up=50.0)
    monkeypatch.setattr(power_writes, "uptime_s", lambda: 9999.0)
    power_writes.start_tracking(board)
    assert json.loads((board / power_writes.TRACKING_NAME).read_text())["uptime_s"] == 50.0
    assert _rec(board) is None  # started within 10 minutes of this boot


def test_a_marker_that_could_not_be_written_makes_every_reading_unclean(board, monkeypatch):
    monkeypatch.setattr(power_writes, "_UNMARKED", False)
    monkeypatch.setattr(power_writes, "atomic_write", MagicMock(side_effect=OSError("disk full")))
    power_writes.mark(board)
    assert power_writes.written_this_boot(board)
    assert "power write" in _rec(board)


def test_marker_temp_names_are_unique(board):
    from corecycler.config import paths

    seen = []
    real = paths.tempfile.mkstemp

    def spy(*a, **k):
        r = real(*a, **k)
        seen.append(r[1])
        return r

    with patch.object(paths.tempfile, "mkstemp", spy):
        power_writes.mark(board)
        power_writes.mark(board)
    assert len(set(seen)) == 2 and all(".tmp" in n for n in seen)
    assert power_writes.written_this_boot(board)


def test_the_refusal_names_the_ten_minute_window():
    assert "within 10 minutes of a restart" in builtin.NOT_READ
