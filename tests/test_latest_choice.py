"""After a run that was killed, the core values the user chose last win over the ones from before the run."""

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

if not hasattr(sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QApplication, QMessageBox

from corecycler.gui.widgets.leftover_cores import LeftoverCores
from corecycler.history.db import HistoryDB
from corecycler.power import boot_profile, co_effect
from corecycler.power.zensmu import RESET_BASELINE, RESET_STOCK, ROLLBACK
from corecycler.smu import driver
from corecycler.smu.commands import CPUGeneration, get_commands
from corecycler.smu.reapply import CoReapplier
from corecycler.tuner.cores_before import CoresBefore
from tests.test_cores_before import Smu
from tests.test_main_window_wiring import _build, _shutdown_windows, db, no_modal  # noqa: F401  (fixtures)
from tests.test_zenwatt_profile import YES, tab  # noqa: F401  (fixture)

BEFORE = {0: -20, 1: -15, 2: 0}
STOCK = dict.fromkeys(BEFORE, 0)


class Chip(Smu):
    """A stand-in chip; with ``trust`` its values cannot be read, only what the app noted."""

    def __init__(self, trust=False):
        super().__init__(BEFORE)
        self.trust_writes = trust
        self.live.update(BEFORE)
        self._note(self.live)

    def _note(self, values):
        path = driver.default_shadow_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"boot_id": driver._read_boot_id(), "offsets": values}))

    def shadow_offsets(self):
        return self.recorded_co() or {}

    known_core_ids = ()

    def remember_co(self, offsets, written=(), unknown=False):
        self._note(offsets)

    def reapply_shadow(self, skip=()):
        self.live.update({c: v for c, v in self.shadow_offsets().items() if v and c not in skip})
        return True

    def recorded_co(self):
        return driver._recorded(driver.default_shadow_path())

    def co_unknown(self):
        return driver.co_unknown()

    def forget_values(self):
        pass

    def set_co_offset(self, core, value):
        ok = super().set_co_offset(core, value)
        if ok:
            self._note({**(self.recorded_co() or {}), core: value})
        return ok

    def set_co_offsets(self, values):
        return [c for c, v in values.items() if not self.set_co_offset(c, v)]

    def get_co_offsets(self, cores):
        return {c: self.get_co_offset(c) for c in cores}

    def get_co_offset(self, core):
        return (self.recorded_co() or {}).get(core, 0) if self.trust_writes else self.live[core]


@pytest.fixture(autouse=True)
def _pc(monkeypatch, tmp_path):
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(CoresBefore, "_boot_id", lambda _s: "boot-1")
    monkeypatch.setattr(CoresBefore, "_asleep_s", lambda _s: 0.0)
    monkeypatch.setattr(driver, "default_shadow_path", lambda: tmp_path / "co_shadow.json")


def kill_check(chip, phase="test"):
    write = co_effect.RecordedWriter(chip)
    write({0: 0, 1: 0})
    if phase == "test":
        write({0: -10, 1: 0})


def look(chip):
    box = LeftoverCores(None, chip)
    box.refresh()
    return box


def reset_with(tab, chip, args, after):  # noqa: F811
    """The button on Power & Clocks; ZenSMU then sets ``after`` on the chip."""

    def write(sent, preview=False, **_kw):
        if not preview:
            assert sent == args
            chip.live.update(after)
        return True, "ok"

    tab._zen.run_write.side_effect = write
    tab._smu = lambda: chip
    button = {"rollback": tab._rollback, "reset": tab._reset_boot, "stock": tab._reset_stock}[args[-1].lstrip("-")]
    with patch(YES, return_value=QMessageBox.StandardButton.Yes):
        button()


@pytest.mark.parametrize("phase", ["baseline", "test"])
@pytest.mark.parametrize("trust", [False, True], ids=["readable", "not readable"])
@pytest.mark.parametrize("args", [RESET_STOCK, RESET_BASELINE], ids=["stock", "boot"])
def test_a_reset_on_power_and_clocks_is_the_last_word(tab, args, trust, phase):  # noqa: F811
    chip = Chip(trust)
    kill_check(chip, phase)
    reset_with(tab, chip, args, STOCK)
    box = look(chip)
    box._put_back()
    assert chip.live == STOCK
    assert CoresBefore().load() is None
    assert not any((chip.recorded_co() or {}).values())  # the timed re-apply has nothing old to send


def test_a_reset_in_dry_run_changes_no_record(tab):  # noqa: F811
    chip = Chip()
    kill_check(chip)
    tab._zen.dry_run = True
    reset_with(tab, chip, RESET_STOCK, {})
    assert CoresBefore().pending() and chip.recorded_co() == {0: -10, 1: 0, 2: 0}


@pytest.mark.parametrize("trust", [False, True], ids=["readable", "not readable"])
def test_a_rollback_can_bring_a_tested_value_back_so_the_record_stays(tab, trust):  # noqa: F811
    chip = Chip(trust)
    kill_check(chip)
    reset_with(tab, chip, ROLLBACK, {})
    box = look(chip)
    assert not box.isHidden() and CoresBefore().pending()
    if trust:  # nobody knows what is set now: no old value is offered, a restart is
        assert "Restart the PC" in box.text.text() and box.button.isHidden()
        assert chip.recorded_co() is None and "cannot be read" in tab._status.text()


def test_a_reset_outside_zenwatt_is_the_last_word():
    chip = Chip()
    kill_check(chip)
    chip.live.update(STOCK)  # zensmu co reset, in a terminal
    box = look(chip)
    box._put_back()
    assert chip.live == STOCK and CoresBefore().load() is None


def test_one_core_set_outside_zenwatt_leaves_the_offer_for_the_others():
    chip = Chip()
    kill_check(chip)
    chip.live[0] = -5
    box = look(chip)
    assert not box.isHidden()
    box._put_back()
    assert chip.live == {0: -5, 1: -15, 2: 0}


def test_all_at_stock_can_be_kept():
    """Killed while every core was at 0: nothing tells that from a reset outside ZenWatt, so the user decides."""
    chip = Chip()
    kill_check(chip, "baseline")
    box = look(chip)
    assert not box.keep.isHidden() and not box.button.isHidden()
    box.keep.click()
    assert box.isHidden() and chip.live == STOCK and CoresBefore().load() is None


def test_a_tested_value_cannot_be_kept():
    chip = Chip()
    kill_check(chip)
    box = look(chip)
    assert box.keep.isHidden()


def test_values_that_cannot_be_read_say_so():
    chip = Chip(trust=True)
    kill_check(chip)
    box = look(chip)
    assert "cannot be read back" in box.text.text()


# -- a record that nobody can clear --------------------------------------------


def _check(chip, monkeypatch, fail):
    from tests.test_co_effect import Rig, run

    monkeypatch.setattr("corecycler.cli._build_smu", lambda *_a, **_k: chip)
    monkeypatch.setattr("corecycler.engine.topology.detect_topology", lambda: None)
    chip.fail = set(fail)
    return run(Rig(), writer=None, previous=lambda: BEFORE)


def test_a_check_that_could_write_nothing_leaves_no_record(monkeypatch):
    chip = Chip()
    with pytest.raises(co_effect.CoEffectError):
        _check(chip, monkeypatch, BEFORE)
    assert chip.live == BEFORE and CoresBefore().load() is None


def test_an_old_record_goes_when_every_core_is_as_it_was():
    chip = Chip()
    CoresBefore().begin(0, chip, [0, 1])
    CoresBefore().writing(0, 0, None)  # refused, and then nothing cleaned up
    CoresBefore().over()
    box = look(chip)
    assert box.isHidden() and CoresBefore().load() is None


def test_the_bar_looks_again_after_a_check_or_reset(monkeypatch, tmp_path, db, tab):  # noqa: F811
    win = _build(monkeypatch, tmp_path, db=db)
    chip = Chip()
    win._leftover_cores._smu = chip
    assert win._leftover_cores.isHidden()
    dialog = MagicMock(exec=lambda: kill_check(chip))
    monkeypatch.setattr("corecycler.gui.co_effect_dialog.CoEffectDialog", lambda _p: dialog)
    win._zensmu_tab._open_co_check()
    assert not win._leftover_cores.isHidden()
    win._zensmu_tab._zen = tab._zen
    monkeypatch.setattr(win._zensmu_tab, "_lift_fmax_limit", lambda **_k: None)
    monkeypatch.setattr("corecycler.gui.access_dialog.ensure_access", lambda *_a: True)
    reset_with(win._zensmu_tab, chip, RESET_STOCK, STOCK)
    assert win._leftover_cores.isHidden()


def test_a_tuning_run_reset_outside_zenwatt_is_the_users_too(topo_single_ccd, mock_backend, monkeypatch):
    from tests.test_cores_before import Pc

    db = HistoryDB(":memory:")
    pc = Pc(db, topo_single_ccd, mock_backend, monkeypatch)
    pc.crash()
    CoresBefore().over()  # that ZenWatt is gone
    pc.smu.live = dict.fromkeys(pc.smu.live, 0)
    pc.banner()
    assert not pc.shown and CoresBefore().load() is None
    db.close()


# -- what is sent after sleep, and by the next run -----------------------------


def sleep_and_resume(chip, monkeypatch, boot=None):
    monkeypatch.setattr(CoresBefore, "_asleep_s", lambda _s: 100.0)
    chip.live.update(STOCK)
    boot_profile._resume_co(boot_profile.BootProfileStatus("Daily", core_co=boot or {0: -5}), chip)


def check(chip, monkeypatch):
    return _check(chip, monkeypatch, ())


def test_a_reset_outside_zenwatt_holds_after_sleep(monkeypatch):
    chip = Chip()
    kill_check(chip)
    chip.live.update(STOCK)
    look(chip)
    sleep_and_resume(chip, monkeypatch)
    assert chip.live == STOCK


def test_a_refused_write_does_not_hide_the_value_before_it():
    chip = Chip()
    write = co_effect.RecordedWriter(chip)
    assert write({0: 0, 1: 0}) and write({0: -10, 1: 0})
    chip.fail = {0}
    assert not write({0: 0, 1: 0}) and not write({0: -20, 1: -15})
    box = look(chip)
    assert not box.isHidden() and "core 0 at -10" in box.text.text()


def test_a_second_killed_check_is_on_record_too():
    chip = Chip()
    kill_check(chip)
    write = co_effect.RecordedWriter(chip)
    write({0: 0, 1: 0})
    write({0: -15, 1: 0})
    box = look(chip)
    assert "core 0 at -15" in box.text.text() and "core 0 at -20" in box.text.text()
    box._put_back()
    assert chip.live == BEFORE


def test_a_finished_second_check_leaves_the_first_ones_offer(monkeypatch):
    chip = Chip()
    kill_check(chip)
    left = dict(chip.live)
    check(chip, monkeypatch)
    assert chip.live == left
    look(chip)._put_back()
    assert chip.live == BEFORE


def test_the_next_check_keeps_a_reset_made_outside(monkeypatch):
    chip = Chip()
    kill_check(chip)
    chip.live.update(STOCK)
    check(chip, monkeypatch)
    assert chip.live == STOCK and CoresBefore().load() is None


def test_the_next_tuning_keeps_a_reset_made_outside():
    chip = Chip()
    kill_check(chip)
    chip.live.update(STOCK)
    CoresBefore().begin(5, chip, BEFORE)
    assert CoresBefore().load()["before"] == {"0": 0, "1": 0, "2": 0}


def test_no_reset_while_a_run_holds_the_cores(tab):  # noqa: F811
    from corecycler import service

    chip = Chip()
    kill_check(chip)
    record, live = CoresBefore().load(), dict(chip.live)
    lock = service.acquire_tuner_lock()
    try:
        for args in (RESET_STOCK, RESET_BASELINE, ROLLBACK):
            reset_with(tab, chip, args, STOCK)
            assert "Nothing was changed" in tab._status.text()
    finally:
        lock.unlock()
    assert chip.live == live and CoresBefore().load() == record


@pytest.mark.parametrize("removable", [True, False])
def test_a_reset_with_a_full_disk_sends_nothing_old(tab, monkeypatch, removable):  # noqa: F811
    chip = Chip(trust=True)
    kill_check(chip)
    if not removable:
        monkeypatch.setattr("corecycler.gui.zensmu_tab.forget_shadow_file", lambda: False)
    with patch("corecycler.config.paths.atomic_write", side_effect=OSError(28, "full")):
        reset_with(tab, chip, RESET_STOCK, STOCK)
    CoReapplier(chip, 5).run_once()
    assert chip.live == STOCK
    assert removable or "is the disk full?" in tab._status.text()


@pytest.mark.parametrize("trust", [False, True], ids=["readable", "not readable"])
@pytest.mark.parametrize("args", [RESET_STOCK, RESET_BASELINE], ids=["stock", "boot"])
def test_a_rollback_of_the_reset_is_told(tab, args, trust):  # noqa: F811
    chip = Chip(trust)
    kill_check(chip)
    tested = dict(chip.live)
    reset_with(tab, chip, args, STOCK)
    reset_with(tab, chip, ROLLBACK, tested)
    box = look(chip)
    assert not box.isHidden()
    assert "Restart the PC" in box.text.text() if trust else "core 0 at -10" in box.text.text()


@pytest.mark.parametrize("trust", [False, True], ids=["readable", "not readable"])
def test_a_reset_to_boot_holds_after_sleep(tab, monkeypatch, trust):  # noqa: F811
    chip, boot = Chip(trust), {0: -5, 1: -5}
    record = CoresBefore()
    record.begin(7, chip, [0, 1])
    record.writing(0, -30, -20)
    chip.set_co_offset(0, -30)
    record.end([0, 1], keep=True)
    record.over()
    status = boot_profile.BootProfileStatus("Daily", core_co=boot)
    monkeypatch.setattr(tab._boot_profile, "status", lambda: status)
    reset_with(tab, chip, RESET_BASELINE, {**boot, 2: 0})
    sleep_and_resume(chip, monkeypatch, boot)
    # Where they cannot be read, the page says that they are not sent again.
    assert chip.live == (STOCK if trust else {**boot, 2: 0})


def test_keep_0_says_that_dry_run_is_on():
    chip = Chip()
    kill_check(chip, "baseline")
    box = look(chip)
    chip.dry_run = True
    box.keep.click()
    assert "Dry Run is on" in box.text.text() and CoresBefore().pending()


def test_values_nobody_knows_are_not_called_0():
    chip = Chip(trust=True)
    driver.forget_shadow_file()
    CoresBefore().begin(5, chip, BEFORE)
    assert set(CoresBefore().load()["before"].values()) == {None}


def test_a_core_the_user_changed_after_the_runs_write_is_theirs(topo_single_ccd, mock_backend, monkeypatch):
    from tests.test_cores_before import Pc

    db = HistoryDB(":memory:")
    pc = Pc(db, topo_single_ccd, mock_backend, monkeypatch)
    was = pc.crash()._cores_before.load()["wrote"]["1"]
    assert was == [-30]  # the write arrived: the value before it is no longer the run's
    db.close()


def test_a_tuning_starts_from_the_reset_made_outside(topo_single_ccd, mock_backend, monkeypatch):
    from tests.test_cores_before import Pc

    db = HistoryDB(":memory:")
    pc = Pc(db, topo_single_ccd, mock_backend, monkeypatch)
    pc.smu = Chip()
    pc.smu.live = dict.fromkeys(topo_single_ccd.cores, 0) | BEFORE
    kill_check(pc.smu)
    pc.smu.live.update(STOCK)
    eng = pc.engine()
    eng._config.inherit_current = True
    said = []
    eng.log_message.connect(said.append)
    eng.start()
    assert not any("untested values" in line for line in said)
    assert any("Inherited" in line and "0: 0, 1: 0" in line for line in said)
    db.close()


def boot_has(tab, monkeypatch, cores):  # noqa: F811
    status = boot_profile.BootProfileStatus("Daily", core_co=cores)
    monkeypatch.setattr(tab._boot_profile, "status", lambda: status)


@pytest.mark.parametrize("killed", [True, False], ids=["after a killed check", "nothing left over"])
@pytest.mark.parametrize("args", [RESET_STOCK, RESET_BASELINE, ROLLBACK], ids=["stock", "boot", "rollback"])
def test_what_cannot_be_read_is_not_replaced_after_sleep(tab, monkeypatch, args, killed):  # noqa: F811
    """The page says so. Neither the boot profile's values nor those from before the run come back."""
    chip = Chip(trust=True)
    boot_has(tab, monkeypatch, {0: -5, 1: -5})
    if killed:
        kill_check(chip)
    reset_with(tab, chip, args, STOCK)
    assert args == RESET_STOCK or "does not send" in tab._status.text()
    sleep_and_resume(chip, monkeypatch, {0: -5, 1: -5})
    assert chip.live == STOCK
    CoReapplier(chip, 5).run_once()
    assert chip.live == STOCK and not CoresBefore().pending()


def test_a_reset_taken_back_is_not_replaced_after_sleep(tab, monkeypatch):  # noqa: F811
    chip = Chip(trust=True)
    boot_has(tab, monkeypatch, {0: -5, 1: -5})
    kill_check(chip)
    tested = dict(chip.live)
    reset_with(tab, chip, RESET_STOCK, STOCK)
    reset_with(tab, chip, ROLLBACK, tested)
    assert not look(chip).isHidden()
    sleep_and_resume(chip, monkeypatch, {0: -5, 1: -5})
    assert chip.live == STOCK


@pytest.mark.parametrize("trust", [False, True], ids=["readable", "not readable"])
@pytest.mark.parametrize("args", [RESET_STOCK, RESET_BASELINE, ROLLBACK], ids=["stock", "boot", "rollback"])
def test_without_a_note_the_boot_profile_does_not_win_after_sleep(tab, monkeypatch, args, trust):  # noqa: F811
    chip = Chip(trust)
    driver.forget_shadow_file()  # an earlier save failed
    boot_has(tab, monkeypatch, {0: -5, 1: -5})
    reset_with(tab, chip, args, STOCK)
    sleep_and_resume(chip, monkeypatch, {0: -5, 1: -5})
    assert chip.live == STOCK


@pytest.mark.parametrize("args", [RESET_STOCK, RESET_BASELINE, ROLLBACK], ids=["stock", "boot", "rollback"])
def test_a_full_disk_is_named_where_the_boot_profile_would_win(tab, monkeypatch, args):  # noqa: F811
    chip = Chip(trust=True)
    boot_has(tab, monkeypatch, {0: -5})
    with patch("corecycler.config.paths.atomic_write", side_effect=OSError(28, "full")):
        reset_with(tab, chip, args, STOCK)
    assert "is the disk full?" in tab._status.text()


def test_a_value_set_later_is_sent_after_sleep_again(tab, monkeypatch):  # noqa: F811
    chip = Chip(trust=True)
    reset_with(tab, chip, ROLLBACK, STOCK)
    chip.set_co_offset(1, -7)
    sleep_and_resume(chip, monkeypatch, {0: -5})
    assert chip.live == {**STOCK, 1: -7}


def test_a_rollback_is_named_after_what_it_takes_back(tab):  # noqa: F811
    """Put back and the tuner write without ZenSMU: Rollback does not undo those."""
    assert "ZenSMU" in tab._rollback_btn.toolTip()


class Driver(driver.RyzenSMU):
    """The driver's own notes, with a stand-in for the chip."""

    def __init__(self, trust, live=BEFORE):
        self.chip = dict(STOCK)
        super().__init__(get_commands(CPUGeneration.ZEN3_VERMEER), trust_writes=trust)
        self._known_core_ids = sorted(BEFORE)
        self.set_co_offsets(live)

    @property
    def live(self):
        return self.chip

    def get_co_offset(self, core):
        if self.trust_writes:
            self._reload_shadow_if_changed()
            return self._shadow.get(core, 0)
        return self.chip[core]

    def get_co_offsets(self, cores):
        return {c: self.get_co_offset(c) for c in cores}

    def set_co_offset(self, core, value):
        self.chip[core] = value
        if self.trust_writes:
            self._reload_shadow_if_changed()
            self._shadow[core] = value
            self._save_shadow([core])
        else:
            self._record_verified({core: value})
        return True

    def set_co_offsets(self, values):
        return [c for c, v in values.items() if not self.set_co_offset(c, v)]

    def reapply_shadow(self, skip=()):
        self._reload_shadow_if_changed()
        self.chip.update({c: v for c, v in self._shadow.items() if v and c not in skip})
        return True


def full_disk():
    return patch("corecycler.config.paths.atomic_write", side_effect=OSError(28, "full"))


@pytest.mark.parametrize("trust", [False, True], ids=["readable", "not readable"])
@pytest.mark.parametrize("args", [RESET_STOCK, RESET_BASELINE, ROLLBACK], ids=["stock", "boot", "rollback"])
@pytest.mark.parametrize("left", ["nothing", "killed check", "finished run"])
@pytest.mark.parametrize("boot", [{}, {0: -5}], ids=["no boot values", "boot values"])
def test_with_a_full_disk_the_page_says_what_can_come_back(tab, monkeypatch, args, trust, left, boot):  # noqa: F811
    chip = Driver(trust)
    if left != "nothing":
        kill_check(chip)
    if left == "finished run":
        CoresBefore().end([0, 1], keep=True)
    boot_has(tab, monkeypatch, boot)
    with full_disk():
        reset_with(tab, chip, args, STOCK)
    said = "is the disk full?" in tab._status.text()
    sleep_and_resume(chip, monkeypatch, boot or {2: 0})
    CoReapplier(chip, 5).run_once()
    assert said or chip.live == STOCK


def test_the_timed_re_apply_does_not_undo_a_reset_with_a_full_disk(tab, monkeypatch):  # noqa: F811
    chip = Driver(True)
    boot_has(tab, monkeypatch, {})
    with full_disk():
        chip.set_co_offset(0, -25)
        reset_with(tab, chip, RESET_STOCK, STOCK)
    CoReapplier(chip, 5).run_once()
    assert chip.live == STOCK


def test_all_values_of_a_rollback_come_back_after_sleep(tab, monkeypatch):  # noqa: F811
    chip = Driver(False)
    boot_has(tab, monkeypatch, {0: -5})
    reset_with(tab, chip, RESET_STOCK, STOCK)
    reset_with(tab, chip, ROLLBACK, BEFORE)
    sleep_and_resume(chip, monkeypatch, {0: -5})
    assert chip.live == BEFORE


def test_changing_one_core_does_not_hide_the_untested_others(tab):  # noqa: F811
    chip = Driver(True)
    kill_check(chip)
    tested = dict(chip.live)
    reset_with(tab, chip, RESET_STOCK, STOCK)
    reset_with(tab, chip, ROLLBACK, tested)
    chip.set_co_offset(2, -7)
    box = look(chip)
    assert "Restart the PC" in box.text.text() and not box.isHidden()


def test_a_failed_profile_does_not_turn_unknown_values_into_stock(tab):  # noqa: F811
    from corecycler.profiles import workload

    chip = Driver(True)
    reset_with(tab, chip, ROLLBACK, {0: -10})
    zen = MagicMock()
    zen.run_write.return_value = (True, "ok")
    before = (chip.shadow_offsets(), chip.co_unknown())
    with patch.object(workload.fmax_floor, "sync", return_value=True):
        assert workload._roll_back(zen, MagicMock(), None, True, False, False, {}, shadow=(chip, before))[0]
    assert chip.co_unknown() and chip.recorded_co() is None
