"""One range per knob, one CPU stop temperature, and the tuner's Use profile."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QApplication

from corecycler.config import settings as cfg
from corecycler.power import limits_ranges as lr
from corecycler.power.zensmu import ZenSmu


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _zensmu_tab():
    from corecycler.gui.zensmu_tab import ZenSmuTab

    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.telemetry.return_value = None
    zen.pbo_get.return_value = None
    zen.persist_status.return_value = None
    clock = MagicMock()
    clock.read.return_value = None
    with patch("corecycler.gui.zensmu_tab.threading.Thread"):
        return ZenSmuTab(zen, capabilities=frozenset(), igpu_clock=clock, igpu_boot=MagicMock())


def _tuner_tab():
    from corecycler.gui.tuner_tab import TunerTab

    return TunerTab(None, None, None)


def _config_tab():
    from corecycler.gui.config_tab import ConfigTab

    return ConfigTab(None)


# --- one range per knob ---------------------------------------------------------


def test_profile_editor_uses_shared_ranges(qapp, tmp_path):
    from corecycler.gui.profiles_panel import ProfilesPanel

    panel = ProfilesPanel(MagicMock(spec=ZenSmu), MagicMock(), async_io=False, directory=tmp_path, base=tmp_path)
    # The lowest step of each box is "Not set"; values run over the shared range.
    assert (panel._fmax.minimum() + 1, panel._fmax.maximum()) == (lr.FMAX_MIN_MHZ, lr.FMAX_MAX_MHZ)
    assert (panel._igpu_mhz.minimum() + 1, panel._igpu_mhz.maximum()) == (lr.IGPU_MIN_MHZ, lr.IGPU_MAX_MHZ)
    for spin in (panel._stapm, panel._slow, panel._fast):
        assert (spin.minimum() + 1, spin.maximum()) == (lr.WATTS_MIN, lr.WATTS_MAX)
        spin.setValue(spin.minimum())
        assert spin.text() == "Not set" and spin.opt() is None


def test_tuner_session_spins_use_shared_ranges(qapp):
    tab = _tuner_tab()
    assert tab._session_fmax_spin.maximum() == lr.FMAX_MAX_MHZ
    assert not hasattr(tab, "_session_igpu_spin")  # the iGPU clock lives in the iGPU Tuning tab
    for spin in tab._session_power_spins:
        assert spin.maximum() == lr.WATTS_MAX
    # 0 stays "Leave"; anything else is held inside the shared range.
    tab._session_fmax_spin.setValue(100)
    assert tab._session_fmax_spin.value() == lr.FMAX_MIN_MHZ
    tab._session_fmax_spin.setValue(0)
    tab._session_fmax_spin.stepBy(1)
    assert tab._session_fmax_spin.value() == lr.FMAX_MIN_MHZ
    tab._session_fmax_spin.stepBy(-1)
    assert tab._session_fmax_spin.value() == 0


# --- one profile system ---------------------------------------------------------


def test_one_profile_editor_and_no_live_or_boot_profile_sections(qapp):
    from PySide6.QtWidgets import QGroupBox

    tab = _zensmu_tab()
    titles = {b.title() for b in tab.findChildren(QGroupBox)}
    assert not {t for t in titles if "Live on the chip" in t or "Boot profiles" in t}
    assert {"advanced", "apu", "pbo", "igpu_clock"}.isdisjoint(tab._groups)
    assert tab._groups["profiles"] is tab._workload_panel
    panel = tab._workload_panel
    # Common settings in view, the rest in folded sections.
    for key in ("stapm", "slow", "apu_slow", "fast", "ppt", "fmax"):
        assert not any(sec.body.isAncestorOf(panel._rows_w[key]) for sec in panel._sections.values()), key
    for w in (panel._igpu_mhz, panel._os_mode):
        assert not any(sec.body.isAncestorOf(w) for sec in panel._sections.values())
    for key, sec in panel._sections.items():
        assert sec.body.isHidden(), key
    assert panel._sections["pbo"].body.isAncestorOf(panel._spins["tdc"])
    assert panel._sections["time"].body.isAncestorOf(panel._spins["stapm_time"])
    # Use at boot and its re-check sit with the profile actions.
    assert panel.isAncestorOf(tab._prof_boot_btn) and not panel.isAncestorOf(tab._igpu_check)
    assert not tab._groups["live"].isHidden()


# --- one CPU stop temperature -------------------------------------------------------


def test_stop_temp_synced_between_tabs(qapp):
    conf, tuner = _config_tab(), _tuner_tab()
    conf._max_temp_spin.setValue(90)
    assert tuner._stop_temp_spin.value() == 90
    assert cfg.load_settings().tuner_stop_temp_c == 90
    assert conf.get_profile().max_temperature == 90.0  # the stress test uses it
    tuner._stop_temp_spin.setValue(100)
    assert conf._max_temp_spin.value() == 100
    assert cfg.load_settings().tuner_stop_temp_c == 100
    assert not conf._stop_warn_label.isVisibleTo(conf)
    conf._tctl_c = 100.0
    conf._show_stop_warning()
    assert conf._stop_warn_label.isVisibleTo(conf)


def test_loading_old_test_settings_keeps_shared_stop_temp(qapp, tmp_path):
    conf = _config_tab()
    conf._max_temp_spin.setValue(92)
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"name": "Old", "max_temperature": 70.0, "seconds_per_core": 30}))
    conf.set_profile(cfg.load_profile(old))
    assert conf._max_temp_spin.value() == 92
    assert conf.get_profile().seconds_per_core == 30


def _write_settings(data: dict) -> None:
    cfg.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (cfg.CONFIG_DIR / "settings.json").write_text(json.dumps(data))


def test_migration_takes_active_profile_value_and_keeps_old_key():
    _write_settings({"profiles": [{"max_temperature": 99.0}, {"max_temperature": 88.0}], "active_profile_idx": 1})
    s = cfg.load_settings()
    assert s.tuner_stop_temp_c == 88
    cfg.save_settings(s)
    saved = json.loads((cfg.CONFIG_DIR / "settings.json").read_text())
    assert saved["tuner_stop_temp_c"] == 88
    assert saved["profiles"][1]["max_temperature"] == 88.0


def test_migration_never_overrides_saved_value():
    _write_settings({"profiles": [{"max_temperature": 85.0}], "tuner_stop_temp_c": 100})
    assert cfg.load_settings().tuner_stop_temp_c == 100


def test_migration_clamps_out_of_range_and_tolerates_bad_values():
    _write_settings({"profiles": [{"max_temperature": 110.0}]})
    assert cfg.load_settings().tuner_stop_temp_c == lr.STOP_TEMP_MAX_C
    _write_settings({"profiles": [{"max_temperature": "hot"}], "active_profile_idx": 7})
    assert cfg.load_settings().tuner_stop_temp_c == lr.STOP_TEMP_DEFAULT_C
    _write_settings({"theme": "dark"})
    assert cfg.load_settings().tuner_stop_temp_c == lr.STOP_TEMP_DEFAULT_C


# --- tuner Use profile ----------------------------------------------------------------


def test_use_profile_fills_spins_and_edit_reverts_to_manual(qapp):
    from corecycler.profiles import workload as wl
    from tests import sample_profiles

    if wl.get_profile("Quiet") is None:
        sample_profiles.write()
    tab = _tuner_tab()
    combo = tab._session_profile_combo
    assert combo.count() == 1 and combo.itemText(0) == "(manual)"
    tab._reload_session_profiles()  # what opening the list does
    idx = combo.findText("Quiet")
    assert idx > 0
    quiet = wl.get_profile("Quiet")
    combo.setCurrentIndex(idx)
    combo.activated.emit(idx)
    assert tab._session_fmax_spin.value() == quiet.fmax_mhz
    assert [s.value() for s in tab._session_power_spins] == list(quiet.limits())
    assert combo.currentIndex() == idx
    tab._session_power_spins[0].setValue(50)
    assert combo.currentIndex() == 0
    assert combo.currentText() == "(manual)"


# --- Leave shows the value in force ------------------------------------------------


def test_session_boxes_fill_in_the_current_values():
    from corecycler.gui import tuner_tab as tt
    from corecycler.profiles.workload import CurrentState

    tab = _tuner_tab()
    state = CurrentState(fmax_mhz=5100.0, igpu_max_mhz=2800, limits=(132, 152, 154))
    with patch.object(tt, "_read_current_limits", return_value=(state, 2900)):
        tab._refresh_session_current()
    assert tab._session_fmax_spin.value() == 5100
    assert [s.value() for s in tab._session_power_spins] == [132, 152, 154]
    cfg = tab._get_config()  # only shown: the limits may be others by the time the session starts
    assert (cfg.session_fmax_mhz, cfg.session_power_w) == (0, [])
    tab._session_power_spins[0].setValue(120)
    assert tab._get_config().session_power_w == [120, 152, 154]


def test_a_changed_box_is_not_overwritten_by_a_refresh():
    from corecycler.gui import tuner_tab as tt
    from corecycler.profiles.workload import CurrentState

    tab = _tuner_tab()
    state = CurrentState(fmax_mhz=5100.0, igpu_max_mhz=2800, limits=(132, 152, 154))
    with patch.object(tt, "_read_current_limits", return_value=(state, 2900)):
        tab._refresh_session_current()
        tab._session_fmax_spin.setValue(4500)  # the user's choice
        tab._refresh_session_current()
    assert tab._session_fmax_spin.value() == 4500
    assert tab._session_power_spins[0].value() == 132


def test_session_boxes_unreadable_say_leave():
    from corecycler.gui import tuner_tab as tt

    tab = _tuner_tab()
    with patch.object(tt, "_read_current_limits", return_value=None):
        tab._refresh_session_current()
    assert tab._session_fmax_spin.value() == 0
    assert tab._session_fmax_spin.specialValueText() == "Leave"


def test_untouched_session_box_steps_from_the_current_value():
    from corecycler.gui.tuner_tab import _LeaveSpin

    spin = _LeaveSpin(400, 7000, " MHz", 25)
    spin.show_current(4800)
    assert spin.value() == 4800
    spin.stepBy(1)
    assert spin.value() == 4825


def test_resumed_leave_boxes_show_the_values_in_force():
    # A session saved with "keep what is in force" loads zeros; the boxes must
    # still show the real values, not the placeholder.
    from corecycler.gui import tuner_tab as tt
    from corecycler.profiles.workload import CurrentState
    from corecycler.tuner.config import TunerConfig

    tab = _tuner_tab()
    state = CurrentState(fmax_mhz=4800.0, igpu_max_mhz=2800, limits=(132, 152, 154))
    with patch.object(tt, "_read_current_limits", return_value=(state, 2900)):
        tab.show()
        QApplication.processEvents()
        tab._apply_config_to_ui(TunerConfig())
        assert tab._session_fmax_spin.value() == 0  # the saved session said "keep"
        QApplication.processEvents()
        tab.hide()
    assert tab._session_fmax_spin.value() == 4800
    assert [s.value() for s in tab._session_power_spins] == [132, 152, 154]
