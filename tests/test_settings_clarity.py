"""Settings that appear in more than one place say which kind they are: saved
in a profile, live on the chip, per session, or the persistent iGPU cap."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QApplication

from corecycler.gui.widgets import limit_hint
from corecycler.power import fmax_floor
from corecycler.power.igpu_boot import BootStatus, enforced_hint, enforced_text
from corecycler.power.igpu_clock import IgpuClockState
from corecycler.power.zensmu import PboInfo, ZenSmu


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _clock_state(od_max: int, level: str = "manual") -> IgpuClockState:
    return IgpuClockState(
        level=level,
        od_min=600,
        od_max=od_max,
        range_min=600,
        range_max=2900,
        current_mhz=800,
    )


def zensmu_tab(boot: BootStatus | None = None, live: int = 2650):
    from corecycler.gui.zensmu_tab import ZenSmuTab

    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.telemetry.return_value = None
    zen.pbo_get.return_value = PboInfo(fmax_mhz=4150.0)
    zen.persist_status.return_value = None
    clock = MagicMock()
    clock.read.return_value = _clock_state(live)
    igpu_boot = MagicMock()
    igpu_boot.status.return_value = boot or BootStatus(False, None, 5)
    with patch("corecycler.gui.zensmu_tab.threading.Thread"):
        tab = ZenSmuTab(zen, capabilities=frozenset({"fmax_boost_limit"}), igpu_clock=clock, igpu_boot=igpu_boot)
    return tab


class TestStartupCapText:
    def test_off(self):
        text, conflict = enforced_text(BootStatus(False, None, 5))
        assert text.startswith("Off") and not conflict

    def test_enforced_with_a_timer_names_the_interval(self):
        text, conflict = enforced_text(BootStatus(True, 2600, 5), 2600)
        assert "every 5 min" in text and "2600 MHz" in text and not conflict

    def test_a_different_live_cap_is_flagged_as_set_back(self):
        text, conflict = enforced_text(BootStatus(True, 2600, 5), 2650)
        assert conflict and "2650 MHz will be set back within 5 min" in text

    def test_hint_beside_other_igpu_boxes(self):
        want = "re-check holds 2600 MHz every 5 min until a profile sets another"
        assert enforced_hint(BootStatus(True, 2600, 5), 2650) == want
        assert enforced_hint(BootStatus(True, 2600, 5, 2650), 2650) is None  # the applied profile's cap
        assert enforced_hint(BootStatus(True, 2600, 5), 2600) is None
        assert enforced_hint(BootStatus(True, 2600, 5), 0) is None  # "Leave"
        assert enforced_hint(BootStatus(False, None, 5), 2650) is None


class TestZenSmuTab:
    def test_one_profile_editor_says_what_it_does(self, qapp):
        tab = zensmu_tab()
        assert "advanced" not in tab._groups
        box = tab._workload_panel._editor_box
        assert box.title() == "Profile settings"
        assert "Try now" in box.toolTip() and "Not set" in box.toolTip()

    def test_startup_cap_follows_the_boot_profile_and_shows_the_conflict(self, qapp):
        tab = zensmu_tab(BootStatus(True, 2600, 5), live=2650)
        tab._show_igpu_boot(BootStatus(True, 2600, 5))
        tab._show_igpu_clock(_clock_state(2650))
        assert not hasattr(tab, "_igpu_boot_chk")  # no separate startup-cap setting any more
        assert "set back within 5 min" in tab._igpu_enforced_lbl.text()
        assert "corecycler-igpu-clock-check" in tab._igpu_enforced_lbl.toolTip()
        # The summary at the top says where the 2600 MHz every 5 min comes from.
        assert "iGPU max 2600 MHz (re-checked every 5 min, set before boot profiles)" in tab._boot_summary.text()
        assert tab._summary_stop_btn.isEnabled()

    def test_header_and_heal_follow_the_applied_profile(self, qapp):
        boot = BootStatus(True, 2650, 5, 2750)
        tab = zensmu_tab(boot, live=2700)
        tab._igpu_clock.set_max.return_value = (True, "ok")
        tab._show_igpu_boot(boot)
        tab._show_igpu_clock(_clock_state(2750))
        assert tab._igpu_enforced_lbl.text() == (
            "Enforced at boot, after sleep and every 5 min: 2750 MHz (follows the applied profile)"
        )
        tab._show_igpu_clock(_clock_state(2700), heal=True)
        tab._igpu_clock.set_max.assert_called_once_with(2750)  # the applied profile's cap, not 2650

    def test_heal_resets_to_automatic_and_waits_while_trying(self, qapp):
        tab = zensmu_tab(BootStatus(True, 2650, 5, "auto"))
        tab._igpu_clock.reset.return_value = (True, "ok")
        tab._show_igpu_boot(BootStatus(True, 2650, 5, "auto"))
        tab._show_igpu_clock(_clock_state(2650), heal=True)
        tab._igpu_clock.reset.assert_called_once()
        tab._igpu_clock.set_max.assert_not_called()
        tab._show_igpu_boot(BootStatus(True, 2650, 5, 2750, True))
        tab._show_igpu_clock(_clock_state(2800), heal=True)
        tab._igpu_clock.set_max.assert_not_called()  # paused by Try now

    def test_profile_fmax_below_the_floor_is_red_with_the_floor(self, qapp):
        fmax_floor.learn(4000, 4150.0)
        panel = zensmu_tab()._workload_panel
        row = panel._stock_rows["fmax"]
        panel._fmax.setValue(3550)
        assert not row.hint.isHidden()
        assert row.hint.text() == "Firmware floor 4150 MHz; Linux clock limit used for 3550"
        panel._fmax.setValue(4500)
        assert row.hint.isHidden()
        panel._fmax.set_opt(None)  # "Not set": nothing to judge
        assert row.hint.isHidden()

    def test_fmax_now_shows_the_linux_limit_in_force(self, qapp):
        tab = zensmu_tab()
        tab._on_slow({"pbo": PboInfo(fmax_mhz=4150.0), "fmax_limit": 3550})
        assert tab._workload_panel._now["fmax"].text() == "now 3550 MHz"
        assert "Linux clock limit 3550 MHz" in tab._workload_panel._sections["pbo"].toggle.toolTip()

    def test_try_fmax_below_the_floor_writes_the_floor_and_sets_the_limit(self, qapp):
        from PySide6.QtWidgets import QMessageBox

        fmax_floor.learn(4000, 4150.0)
        tab = zensmu_tab()
        tab._zen.run_write.return_value = (True, "ok")
        tab._capper = MagicMock()
        tab._capper.set_ceiling.return_value = None
        panel = tab._workload_panel
        panel._async = False
        panel._fmax.setValue(3550)
        for key in ("stapm", "slow", "fast"):
            panel._spins[key].set_opt(None)
        panel._cpu.setCurrentIndex(0)
        panel._gpu.setCurrentIndex(0)
        with patch("corecycler.gui.profiles_panel.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            panel._try_now()
        writes = [c.args[0] for c in tab._zen.run_write.call_args_list]
        assert ["pbo", "set", "--fmax", "4150"] in writes
        tab._capper.set_ceiling.assert_called_once_with(3_550_000)


class TestOtherIgpuBoxes:
    def test_profile_editor_igpu_cap_turns_red_against_the_startup_cap(self, qapp, tmp_path):
        from corecycler.gui.profiles_panel import ProfilesPanel
        from tests import sample_profiles

        sample_profiles.write(tmp_path)

        zen, ig = MagicMock(), MagicMock()
        ig.read.return_value = None
        panel = ProfilesPanel(
            zen, ig, snapshot_rows=lambda: [], is_tuning=lambda: False, async_io=False, directory=tmp_path
        )
        limit_hint.set_igpu_boot(BootStatus(True, 2600, 5))
        panel._igpu_auto.setChecked(False)
        panel._igpu_mhz.setValue(2650)
        row = panel._igpu_mhz.parentWidget().parentWidget()
        assert isinstance(row, limit_hint.IgpuCapHintRow)
        want = "re-check holds 2600 MHz every 5 min until a profile sets another"
        assert row.hint.text() == want and not row.hint.isHidden()
        panel._igpu_auto.setChecked(True)
        assert row.hint.isHidden()
