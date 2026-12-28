"""Stop at boot: one part that fails, or ZenSMU being gone, never keeps the others on."""

from __future__ import annotations

import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

if not hasattr(sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.access import zenwatt_helper as h
from corecycler.power import boot_profile, zenwatt_profile
from corecycler.power.igpu_boot import IgpuBoot
from tests.test_one_password import ADMIN, Pkexec, _installed, _tab, as_user, qapp, tab_yes  # noqa: F401

ZEN = ("zensmu-apply.service", "zensmu-enforce.service")


class Pc(Pkexec):
    """The fake root with a systemd that knows its units. ``stuck``: files that cannot be removed."""

    def __init__(self, root, zensmu_on=(), stuck=(), dismissed=False, no_systemd=False):
        super().__init__(root)
        self.zensmu_on, self.stuck, self.dismissed, self.no_systemd = set(zensmu_on), stuck, dismissed, no_systemd

    def __call__(self, argv, **kw):
        if argv[:2] == ["systemctl", "is-enabled"]:
            if self.no_systemd:
                raise OSError("no systemctl")
            on = argv[2] in self.zensmu_on or (self.root / h.UNIT_DIR / argv[2]).exists()
            return subprocess.CompletedProcess(argv, 0 if on else 4, "enabled\n" if on else "not-found\n", "")
        if argv[:1] == ["pkexec"] and self.dismissed:
            self.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 126, "", "Request dismissed")
        real = h.system_remove

        def remove(rel, root):
            if any(rel.endswith(s) for s in self.stuck):
                raise h.HelperError(f"{rel}: Operation not permitted")
            return real(rel, root)

        with patch.object(h, "system_remove", remove):
            return super().__call__(argv, **kw)


def _set_up(tmp_path, **kw):
    run = Pc(tmp_path, **kw)
    _installed(tmp_path)
    for rel, text, mode in h.render("cpu-clock", ["alice", "/usr/bin/python3", "/opt/app/src"]):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        p.chmod(mode)
    conf = tmp_path / h.BOOT_CONF
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(boot_profile.conf_text("Daily", "/x/Daily.toml", 4000, 2650, "0:3500", "0:-20,1:-15", (-50, 10)))
    return run, IgpuBoot(tmp_path, run), boot_profile.BootProfile(tmp_path, run)


def _zen(installed=True, answer=(True, "")):
    zen = MagicMock()
    zen.available.return_value = installed
    zen.run_write.return_value = answer if installed else (False, "zensmu is not installed")
    return zen


def _stop(zen, run, ig, bp):
    return zenwatt_profile.stop_boot(zen, ig, bp, run)


def test_everything_goes_off_with_one_password(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path)
    assert "4000 MHz" in bp.sets() and "Curve Optimizer" in bp.sets() and "2650 MHz" in ig.sets()
    assert len(bp.units_on()) == len(ig.units_on()) == 3
    ok, text = _stop(_zen(), run, ig, bp)
    assert ok, text
    assert ig.units_on() == bp.units_on() == []
    assert run.privileged() == [["pkexec", ADMIN, "batch"]]
    assert not (tmp_path / h.BOOT_CONF).exists() and not (tmp_path / h.IGPU_CONF).exists()


@pytest.mark.parametrize("installed", [False, True])
def test_the_other_parts_go_off_without_zensmu(tmp_path, as_user, installed):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, zensmu_on=ZEN[:1])
    ok, text = _stop(_zen(installed, (False, "smu busy")), run, ig, bp)
    assert not ok and ig.units_on() == bp.units_on() == []
    assert ("smu busy" if installed else "ZenSMU is not installed") in text
    assert "sudo systemctl disable zensmu-apply.service" in text and "enforce" not in text
    assert "iGPU" not in text and "Curve Optimizer" not in text


def test_zensmu_that_is_gone_with_its_service_is_no_failure(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path)
    assert _stop(_zen(installed=False), run, ig, bp)[0]


@pytest.mark.parametrize(
    ("stuck", "still", "off"),
    [(h.IGPU_UNIT, "iGPU", "Curve Optimizer"), (h.CPU_CLOCK_UNIT, "Curve Optimizer", "iGPU")],
)
def test_one_part_that_fails_does_not_keep_the_other_on(tmp_path, as_user, stuck, still, off):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, stuck=(stuck,))
    zen = _zen()
    ok, text = _stop(zen, run, ig, bp)
    assert not ok and still in text and off not in text and "Operation not permitted" in text
    assert zen.run_write.called


def test_a_cancelled_password_is_asked_once_and_all_is_named(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, dismissed=True, zensmu_on=ZEN)
    zen = _zen()
    ok, text = _stop(zen, run, ig, bp)
    assert not ok and len(run.privileged()) == 1 and not zen.run_write.called
    for part in ("password was not given", "4000 MHz", "Curve Optimizer", "2650 MHz", *ZEN):
        assert part in text


def test_what_cannot_be_checked_is_not_called_off(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, no_systemd=True)
    ok, text = _stop(_zen(installed=False), run, ig, bp)
    assert not ok and "could not be checked: what ZenSMU saved" in text and "iGPU" not in text


def test_the_page_says_what_is_left(tmp_path, as_user, qapp):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, zensmu_on=ZEN[:1])
    tab = _tab(ig)
    tab._boot_profile, tab._zen = bp, _zen(installed=False)
    told = []
    with (
        patch("corecycler.gui.zensmu_tab.access_dialog.ensure_access", return_value=True),
        patch("corecycler.gui.zensmu_tab.QMessageBox.question", return_value=tab_yes()),
        patch("corecycler.gui.zensmu_tab.QMessageBox.warning", lambda _p, _t, text: told.append(text)),
        patch("corecycler.access.leftovers.subprocess.run", run),
    ):
        tab._stop_at_boot()
    assert not (tmp_path / h.BOOT_CONF).exists() and not (tmp_path / h.IGPU_CONF).exists()
    assert len(told) == 1 and "zensmu-apply.service" in told[0]
    summary = tab._boot_summary.text()
    assert "no ZenWatt profile" in summary and "iGPU automatic" in summary and "Curve Optimizer" not in summary


def test_units_without_the_apps_mark_are_not_called_off(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, dismissed=True)
    for unit in (*bp.units_on(), *ig.units_on()):
        (tmp_path / h.UNIT_DIR / unit).write_text("[Unit]\n")
    ok, text = _stop(_zen(), run, ig, bp)
    assert not ok and h.CPU_CLOCK_UNIT in text and h.IGPU_UNIT in text


def test_an_older_helper_asks_once_when_the_password_is_refused(tmp_path, as_user, monkeypatch):  # noqa: F811
    monkeypatch.setattr("corecycler.systemd_files._helper_can_batch", lambda: False)
    run, ig, bp = _set_up(tmp_path, dismissed=True)
    ok, text = _stop(_zen(), run, ig, bp)
    assert not ok and len(run.privileged()) == 1 and "2650 MHz" in text and "4000 MHz" in text


def test_a_file_that_stays_is_named_but_sets_nothing(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, stuck=(h.BOOT_CONF,))
    ok, text = _stop(_zen(), run, ig, bp)
    assert ok and h.BOOT_CONF in text and "Nothing starts it" in text and bp.units_on() == []


def test_zensmu_that_cannot_be_checked_is_not_called_off(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, no_systemd=True)
    ok, text = _stop(_zen(), run, ig, bp)
    assert not ok and "could not be checked: what ZenSMU saved" in text


def test_enforce_is_switched_off_too(tmp_path, as_user):  # noqa: F811
    from corecycler.power.zensmu import PERSIST_ACTIONS

    run, ig, bp = _set_up(tmp_path, zensmu_on=ZEN)
    zen = _zen()

    def write(args):
        run.zensmu_on.discard(ZEN[1] if args == list(PERSIST_ACTIONS["enforce-disable"]) else ZEN[0])
        return True, ""

    zen.run_write.side_effect = write
    ok, text = _stop(zen, run, ig, bp)
    assert ok, text


def test_a_tuning_that_goes_on_after_a_restart_is_mentioned(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, zensmu_on=["corecycler-tuner.service"])
    ok, text = _stop(_zen(), run, ig, bp)
    assert ok and "Continue automatically after a crash" in text


def test_the_page_shows_the_boot_state_without_zensmu(tmp_path, as_user, qapp):  # noqa: F811
    _run, ig, bp = _set_up(tmp_path)
    tab = _tab(ig)
    tab._boot_profile, tab._zen = bp, _zen(installed=False)
    tab._zen.capabilities.return_value = frozenset()
    from corecycler.power.zensmu import ZenInfo

    tab._apply_caps(frozenset(), ZenInfo())
    assert "Daily" in tab._boot_summary.text() and "2650" in tab._boot_summary.text()


def test_a_password_prompt_left_open_is_not_repeated(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path)
    asked = []

    def slow(argv, **kw):
        if argv[:1] == ["pkexec"]:
            asked.append(argv)
            raise subprocess.TimeoutExpired(argv, 600)
        return run(argv, **kw)

    ig._run = bp._run = slow
    ok, _text = _stop(_zen(), run, ig, bp)
    assert not ok and len(asked) == 1


# -- the guard that keeps crashing values from being set at the next boot -------


@pytest.fixture
def tripped(tmp_path, monkeypatch):
    guard = tmp_path / "boot-co-guard.json"
    guard.write_text('{"boot_id": "an earlier boot"}')
    monkeypatch.setattr(boot_profile, "GUARD", guard)
    assert boot_profile.co_guard_tripped()
    return guard


@pytest.mark.parametrize("how", ["dismissed", "a unit that stays", "older helper"])
def test_the_crash_guard_stays_while_the_units_are_on(tmp_path, as_user, tripped, monkeypatch, how):  # noqa: F811
    if how == "older helper":
        monkeypatch.setattr("corecycler.systemd_files._helper_can_batch", lambda: False)
    stays = how == "a unit that stays"
    run, ig, bp = _set_up(tmp_path, dismissed=not stays, stuck=(h.CPU_CLOCK_UNIT,) if stays else ())
    ok, _text = _stop(_zen(), run, ig, bp)
    assert not ok and bp.units_on() and boot_profile.co_guard_tripped()


def test_the_crash_guard_goes_with_the_units(tmp_path, as_user, tripped):  # noqa: F811
    run, ig, bp = _set_up(tmp_path)
    assert _stop(_zen(), run, ig, bp)[0] and not tripped.exists()


# -- true words -----------------------------------------------------------------


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("action", ["disable", "enforce-disable"])
def test_a_password_cancelled_at_zensmu_is_not_a_zensmu_fault(
    tmp_path, as_user, monkeypatch, action, late  # noqa: F811
):
    from corecycler.power import zensmu as zs

    run, ig, bp = _set_up(tmp_path, zensmu_on=ZEN)
    asked = []

    def pkexec(argv, **_kw):
        asked.append(argv)
        if action in argv:
            if late:
                raise subprocess.TimeoutExpired(argv, 330)
            return subprocess.CompletedProcess(argv, 126, "", "")
        run.zensmu_on.discard(ZEN[0])
        return subprocess.CompletedProcess(argv, 0, "", "")

    zen = zs.ZenSmu()
    monkeypatch.setattr(zen, "binary", lambda: "/usr/bin/zensmu")
    monkeypatch.setattr(zen, "available", lambda: True)
    monkeypatch.setattr(zs, "helper_write_argv", lambda args: (["pkexec", ADMIN, "zensmu-persist", *args], None))
    monkeypatch.setattr(zs.subprocess, "run", pkexec)
    ok, text = _stop(zen, run, ig, bp)
    assert not ok and "password was not given or not accepted" in text and "code 126" not in text
    assert "Nothing was changed" not in text and "not tried" not in text  # the other parts did go off
    assert len(asked) == (1 if action == "disable" else 2)  # a cancelled prompt does not come back


def test_enforce_goes_off_also_when_the_other_part_fails(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, zensmu_on=ZEN)
    zen = _zen()

    def write(args):
        if "enforce-disable" in args:
            run.zensmu_on.discard(ZEN[1])
            return True, ""
        return False, "smu busy"

    zen.run_write.side_effect = write
    ok, text = _stop(zen, run, ig, bp)
    assert not ok and "smu busy" in text and ZEN[0] in text and ZEN[1] not in text


def test_the_rest_is_not_called_off_when_systemd_cannot_be_asked(tmp_path, as_user):  # noqa: F811
    run, ig, bp = _set_up(tmp_path, no_systemd=True)
    ok, text = _stop(_zen(), run, ig, bp)
    assert not ok and "The rest is off" not in text and "Still set" not in text
    assert "could not be checked" in text and "Auto-Tuner" in text
