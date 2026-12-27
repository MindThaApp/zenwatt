"""Boot-service changes reach the admin helper in one run (one password), and
the iGPU cap text says what the re-check really does."""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from corecycler import systemd_files
from corecycler.access import zenwatt_helper as h
from corecycler.power import boot_profile, zenwatt_profile
from corecycler.power.igpu_boot import BootStatus, IgpuBoot, enforced_note, enforced_text

if TYPE_CHECKING:
    from pathlib import Path

ADMIN = h.ADMIN_PATH


class Pkexec:
    """subprocess.run stand-in: a pkexec admin batch runs the real helper code on
    the fake root (systemctl faked); every other command just succeeds."""

    def __init__(self, root: Path, fail_systemctl: tuple[str, ...] = ()):
        self.root = root
        self.calls: list[list[str]] = []
        self.systemctl: list[list[str]] = []
        self.fail = fail_systemctl

    def _systemctl(self, argv, **_kw):
        self.systemctl.append(argv[1:])
        code = 1 if argv[1] in self.fail else 0
        return subprocess.CompletedProcess(argv, code, "", "no such unit" if code else "")

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[:3] == ["pkexec", ADMIN, "batch"]:
            with patch.object(h, "find_tool", return_value="/usr/bin/systemctl"):
                try:
                    code = h.cmd_batch(kw["input"].encode(), self.root, "alice", run=self._systemctl)
                except h.HelperError as e:
                    return subprocess.CompletedProcess(argv, 1, "", f"zenwatt-helper: {e}")
            return subprocess.CompletedProcess(argv, code, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def privileged(self) -> list[list[str]]:
        return [c for c in self.calls if c[:1] == ["pkexec"] and c[1] != h.HW_PATH]


@pytest.fixture
def as_user(monkeypatch):
    """A desktop user with this app's helper installed; files live under a fake root."""
    monkeypatch.setattr(systemd_files.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(systemd_files, "_helper_can_batch", lambda: True)
    monkeypatch.setattr(systemd_files.SystemdManaged, "helper_too_old", lambda _s: False)
    monkeypatch.setattr(systemd_files.SystemdManaged, "_via_helper", lambda self: not self._dry)
    monkeypatch.setattr(IgpuBoot, "card_refusal", lambda _s: "")  # else the helper of this PC decides


def _installed(root: Path, minutes: int = 5) -> None:
    """A startup cap installed earlier (as root would, no helper)."""
    for rel, text, mode in h.render("igpu", ["2650", str(minutes)]):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        p.chmod(mode)


def _tab(igpu_boot_obj):
    from corecycler.gui.zensmu_tab import ZenSmuTab
    from corecycler.power.zensmu import PboInfo, ZenSmu

    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.telemetry.return_value = None
    zen.pbo_get.return_value = PboInfo(fmax_mhz=4150.0)
    zen.persist_status.return_value = None
    with patch("corecycler.gui.zensmu_tab.threading.Thread"):
        return ZenSmuTab(zen, capabilities=frozenset(), igpu_clock=MagicMock(), igpu_boot=igpu_boot_obj)


# --- one helper run ---------------------------------------------------------


def test_stop_reapplying_is_one_privileged_call(tmp_path, as_user, qapp):
    _installed(tmp_path)
    run = Pkexec(tmp_path)
    tab = _tab(IgpuBoot(tmp_path, run))
    tab._igpu_clock.read.return_value = None
    tab._boot = BootStatus(True, 2650, 5)
    with (
        patch("corecycler.gui.zensmu_tab.access_dialog.ensure_access", return_value=True),
        patch("corecycler.gui.zensmu_tab.QMessageBox.question", return_value=tab_yes()),
    ):
        tab._stop_igpu_recheck()
    assert run.privileged() == [["pkexec", ADMIN, "batch"]], run.calls
    units = tmp_path / h.UNIT_DIR
    assert not (units / h.IGPU_TIMER).exists() and not (units / h.IGPU_CHECK_UNIT).exists()
    assert "CHECK_MINUTES=0" in (tmp_path / h.IGPU_CONF).read_text()
    assert ["disable", "--now", h.IGPU_TIMER] in run.systemctl and ["daemon-reload"] in run.systemctl
    assert tab._boot.check_minutes == 0 and tab._igpu_check.value() == 0


def test_stop_reapplying_through_an_old_helper_offers_the_update(tmp_path, as_user, qapp):
    from corecycler.power.igpu_boot import WRONG_CARD

    boot = MagicMock()
    boot.enable.return_value = (False, WRONG_CARD)
    tab = _tab(boot)
    tab._igpu_clock.read.return_value = None
    tab._boot = BootStatus(True, 2650, 5)
    with (
        patch("corecycler.gui.zensmu_tab.access_dialog.ensure_access", return_value=True),
        patch("corecycler.gui.zensmu_tab.access_dialog.offer_update") as offer,
        patch("corecycler.gui.zensmu_tab.QMessageBox.question", return_value=tab_yes()),
    ):
        tab._stop_igpu_recheck()
    assert offer.call_args.args[2] == WRONG_CARD and tab._boot.check_minutes == 5


def tab_yes():
    from PySide6.QtWidgets import QMessageBox

    return QMessageBox.StandardButton.Yes


@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_turning_the_startup_cap_off_is_one_run_and_clears_the_target(tmp_path, as_user):
    _installed(tmp_path)
    for rel in (h.IGPU_TARGET, h.IGPU_PAUSE):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(f"{h.APP_MARKER}\nTARGET=2750\n")
    run = Pkexec(tmp_path, fail_systemctl=("disable",))  # absent units: noted, not a failure
    ok, msg = IgpuBoot(tmp_path, run).disable()
    assert ok, msg
    assert run.privileged() == [["pkexec", ADMIN, "batch"]]
    assert not any(
        (tmp_path / rel).exists()
        for rel in (h.IGPU_CONF, h.IGPU_SCRIPT, h.IGPU_TARGET, h.IGPU_PAUSE, f"{h.UNIT_DIR}/{h.IGPU_TIMER}")
    )


def test_startup_cap_on_is_one_run(tmp_path, as_user):
    run = Pkexec(tmp_path)
    ok, msg = IgpuBoot(tmp_path, run).enable(2700, 5)
    assert ok, msg
    assert run.privileged() == [["pkexec", ADMIN, "batch"]]
    assert "MAX_MHZ=2700" in (tmp_path / h.IGPU_CONF).read_text()
    assert ["enable", "--now", h.IGPU_TIMER] in run.systemctl


def test_a_failed_batch_is_reported(tmp_path, as_user):
    run = Pkexec(tmp_path, fail_systemctl=("enable",))
    ok, msg = IgpuBoot(tmp_path, run).enable(2700, 5)
    assert not ok and "systemctl enable" in msg


def test_use_at_boot_and_stop_at_boot_send_one_batch(tmp_path, as_user, monkeypatch):
    toml = tmp_path / "Daily.toml"
    toml.write_text("schema = 1\n")
    extras = zenwatt_profile.Extras(cpu_clock_limit_mhz=4000, igpu_max_mhz=2700)
    (zenwatt_profile.sidecar_path(toml)).write_text(zenwatt_profile.sidecar_text(extras))
    run = Pkexec(tmp_path)
    ig, bp = IgpuBoot(tmp_path, run), boot_profile.BootProfile(tmp_path, run)
    monkeypatch.setattr(bp, "helper_too_old", lambda: False)
    spec = MagicMock(python="/usr/bin/python3", pythonpath="/opt/app/src", owner="alice")
    res = zenwatt_profile.set_boot(toml, lambda: (True, "saved"), ig, bp, spec, 5)
    assert res.ok, res.message()
    assert run.privileged() == [["pkexec", ADMIN, "batch"]]
    assert (tmp_path / h.BOOT_CONF).exists() and "MAX_MHZ=2700" in (tmp_path / h.IGPU_CONF).read_text()
    run.calls.clear()
    res = zenwatt_profile.run_steps_batched(
        [("ZenSMU boot service off", lambda: (True, "")), ("iGPU", ig.disable), ("CPU", bp.disable)],
        unbatched=("ZenSMU boot service off",),
    )
    assert res.ok, res.message()
    assert run.privileged() == [["pkexec", ADMIN, "batch"]]
    assert not (tmp_path / h.BOOT_CONF).exists() and not (tmp_path / h.IGPU_CONF).exists()


def test_a_failed_batch_marks_only_the_unbatched_step_done(tmp_path, as_user):
    run = Pkexec(tmp_path, fail_systemctl=("enable",))
    ig = IgpuBoot(tmp_path, run)
    res = zenwatt_profile.run_steps_batched(
        [("ZenSMU boot profile", lambda: (True, "")), ("iGPU", lambda: ig.enable(2700, 5))],
        unbatched=("ZenSMU boot profile",),
    )
    assert res.applied == ["ZenSMU boot profile"] and res.failed[0] == "Boot services"


def test_an_older_helper_gets_the_commands_one_by_one(tmp_path, monkeypatch):
    monkeypatch.setattr(systemd_files.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(systemd_files, "_helper_can_batch", lambda: False)
    monkeypatch.setattr(systemd_files.SystemdManaged, "_via_helper", lambda self: True)
    monkeypatch.setattr(IgpuBoot, "card_refusal", lambda _s: "")
    run = Pkexec(tmp_path)
    IgpuBoot(tmp_path, run).enable(2700, 5)
    assert len(run.privileged()) > 1 and ["pkexec", ADMIN, "batch"] not in run.calls


# --- the helper's batch command ------------------------------------------------


def _batch(*ops) -> bytes:
    return "".join(json.dumps(op) + "\n" for op in ops).encode()


def test_batch_checks_every_command_before_running_any(tmp_path):
    ran = []
    data = _batch(["system-install", "igpu", "2700", "5"], ["system-remove", "etc/passwd"])
    with pytest.raises(h.HelperError):
        h.cmd_batch(data, tmp_path, "alice", run=lambda *a, **k: ran.append(a))
    assert ran == [] and not (tmp_path / h.IGPU_CONF).exists()


@pytest.mark.parametrize(
    "op",
    [
        ["zensmu", "co", "set"],
        ["smu", "mp1", "0x1"],
        ["install"],
        ["batch"],
        ["igpu-target", "2700"],
        ["igpu-target-clear", "x"],
        ["systemctl", "enable", "sshd.service"],
        ["system-install", "igpu", "99999", "5"],
    ],
)
def test_batch_refuses_anything_else(tmp_path, op):
    with pytest.raises(h.HelperError):
        h.cmd_batch(_batch(op), tmp_path, "alice", run=lambda *a, **k: None)


def test_batch_refuses_bad_input(tmp_path):
    for data in (b"", b"not json\n", b'{"a": 1}\n', b"[1, 2]\n", _batch(*[["systemctl", "daemon-reload"]] * 65)):
        with pytest.raises(ValueError):
            h.cmd_batch(data, tmp_path, "alice", run=lambda *a, **k: None)


def test_batch_only_for_the_admin_program(tmp_path):
    for role in ("hw", "extreme"):
        with pytest.raises(h.HelperError):
            h.dispatch(role, "batch", [], tmp_path)


def test_batch_keeps_the_ownership_checks(tmp_path):
    conf = tmp_path / h.IGPU_CONF
    conf.parent.mkdir(parents=True)
    conf.write_text("MAX_MHZ=1\n")  # not ours
    with pytest.raises(h.HelperError):
        h.cmd_batch(_batch(["system-install", "igpu", "2700", "5"]), tmp_path, "alice", run=lambda *a, **k: None)
    assert conf.read_text() == "MAX_MHZ=1\n"
    h.cmd_batch(_batch(["system-remove", h.IGPU_CONF]), tmp_path, "alice", run=lambda *a, **k: None)
    assert conf.exists()  # a foreign file is never removed
    target = tmp_path / h.IGPU_TARGET
    target.parent.mkdir(parents=True)
    target.write_text("TARGET=2700\n")  # not ours
    h.cmd_batch(_batch(["igpu-target-clear"]), tmp_path, "alice", run=lambda *a, **k: None)
    assert target.exists()


def test_batch_user_units_run_as_the_caller_only(tmp_path):
    with pytest.raises(h.HelperError):
        h.cmd_batch(
            _batch(["system-install", "cpu-clock", "bob", "/usr/bin/python3", "/opt/src"]),
            tmp_path,
            "alice",
            run=lambda *a, **k: None,
        )


# --- what the iGPU cap text says ----------------------------------------------------


def test_note_with_the_recheck_on_is_a_warning():
    assert enforced_note(BootStatus(True, 2650, 5), 2750) == (
        "re-check holds 2650 MHz every 5 min until a profile sets another",
        True,
    )


def test_note_with_the_recheck_off_is_information():
    text, warn = enforced_note(BootStatus(True, 2650, 0), 2750)
    assert text.startswith("startup cap 2650 MHz set at boot and after sleep (re-check off)")
    assert "holds until the next sleep or reboot" in text and not warn


def test_no_note_without_a_cap_installed():
    assert enforced_note(None, 2750) is None
    assert enforced_note(BootStatus(False, None, 5), 2750) is None
    assert enforced_note(BootStatus(False, 2650, 5), 2750) is None


def test_note_when_paused():
    text, warn = enforced_note(BootStatus(True, 2650, 5, 2700, True), 2750)
    assert "paused" in text and not warn


def test_header_with_the_recheck_off_is_not_an_error():
    text, conflict = enforced_text(BootStatus(True, 2650, 0), 2750)
    assert text.startswith("Enforced at boot and after sleep: 2650 MHz")
    assert "2750 MHz holds until the next sleep or reboot" in text and not conflict


def test_text_and_colour_follow_the_spin_box_live(qapp):
    from corecycler.gui.widgets import limit_hint
    from corecycler.power.igpu_clock import IgpuClockState

    boot = MagicMock()
    boot.status.return_value = BootStatus(True, 2650, 5)
    tab = _tab(boot)
    tab._show_igpu_boot(BootStatus(True, 2650, 5))
    tab._show_igpu_clock(IgpuClockState("manual", 600, 2750, 600, 2900, 800))
    row = tab._workload_panel._igpu_mhz.parentWidget().parentWidget()
    assert isinstance(row, limit_hint.IgpuCapHintRow)
    tab._workload_panel._igpu_auto.setChecked(False)
    tab._workload_panel._igpu_mhz.setValue(2750)
    assert row.is_warning() and "every 5 min" in row.hint.text()
    assert "set back within 5 min" in tab._igpu_enforced_lbl.text()
    tab._igpu_check.setValue(0)  # Off, not saved yet
    assert not row.is_warning() and "(re-check off)" in row.hint.text() and not row.hint.isHidden()
    assert "holds until the next sleep or reboot" in tab._igpu_enforced_lbl.text()
    assert "not saved yet" in tab._igpu_enforced_lbl.text()
    assert "bold" not in tab._igpu_enforced_lbl.styleSheet()
    tab._igpu_check.setValue(5)
    assert row.is_warning()
    tab._show_igpu_boot(BootStatus(False, None, 5))  # no cap installed
    tab._show_igpu_clock(IgpuClockState("manual", 600, 2750, 600, 2900, 800))
    assert row.hint.isHidden()


def test_crash_resume_service_on_and_off_are_one_run_each(tmp_path, as_user):
    from corecycler import service_install as si

    run = Pkexec(tmp_path)
    svc = si.TunerService(tmp_path, run)
    spec = si.ServiceSpec(python="/usr/bin/python3", pythonpath="/opt/app/src", owner="alice")
    ok, msg = svc.enable(spec)
    assert ok, msg
    assert run.privileged() == [["pkexec", ADMIN, "batch"]] and (tmp_path / h.UNIT_DIR / h.TUNER_UNIT).exists()
    run.calls.clear()
    ok, msg = svc.disable()
    assert ok, msg
    assert run.privileged() == [["pkexec", ADMIN, "batch"]] and not (tmp_path / h.UNIT_DIR / h.TUNER_UNIT).exists()


def test_batch_runs_nothing_when_a_later_install_would_be_refused(tmp_path):
    ran = []
    foreign = tmp_path / h.UNIT_DIR / h.TUNER_UNIT
    foreign.parent.mkdir(parents=True)
    foreign.write_text("[Unit]\n")  # not ours
    data = _batch(
        ["system-install", "igpu", "2700", "5"],
        ["systemctl", "daemon-reload"],
        ["system-install", "tuner", "alice", "/usr/bin/python3", "/opt/src", "0", "0"],
    )
    with pytest.raises(h.HelperError, match="not written by ZenWatt"):
        h.cmd_batch(data, tmp_path, "alice", run=lambda *a, **k: ran.append(a))
    assert ran == [] and not (tmp_path / h.IGPU_CONF).exists()
    data = _batch(
        ["system-install", "igpu", "2700", "5"],
        ["system-install", "cpu-clock", "bob", "/usr/bin/python3", "/opt/src"],
    )
    with pytest.raises(h.HelperError, match="user who installs"):
        h.cmd_batch(data, tmp_path, "alice", run=lambda *a, **k: ran.append(a))
    assert ran == [] and not (tmp_path / h.IGPU_CONF).exists()


@pytest.mark.parametrize("data", [b"[" * 100000 + b"\n", b"\xff\xfe\n", b"[1\n"])
def test_batch_bad_json_is_a_one_line_error(tmp_path, data, capsys):
    with pytest.raises(h.HelperError) as e:
        h.cmd_batch(data, tmp_path, "alice", run=lambda *a, **k: None)
    assert "\n" not in str(e.value)


def test_pause_file_must_be_roots_own():
    assert '[ -f "$PAUSE" ] && [ ! -L "$PAUSE" ] && [ -O "$PAUSE" ]' in h.IGPU_APPLY_SCRIPT


# --- extreme zensmu writes in one run ------------------------------------------------


def test_zensmu_batch_only_for_the_extreme_program(tmp_path):
    for role in ("hw", "admin"):
        with pytest.raises(h.HelperError):
            h.dispatch(role, "zensmu-batch", [], tmp_path)


def _zbatch(tmp_path, ops, codes, capsys):
    ran = []

    def run(argv, **_kw):
        ran.append(argv)
        code = codes[len(ran) - 1]
        return subprocess.CompletedProcess(argv, code, "", "clamped" if code else "")

    (tmp_path / "run").mkdir(exist_ok=True)
    with patch.object(h, "find_tool", return_value="/usr/bin/zensmu"):
        rc = h.cmd_zensmu_batch(_batch(*ops), tmp_path, extreme=True, run=run)
    return rc, ran, [json.loads(x) for x in capsys.readouterr().out.splitlines()]


def test_zensmu_batch_runs_in_order_and_stops_at_the_first_failure(tmp_path, capsys):
    ops = [
        ["apu", "set", "--stapm", "60", "-y", "-q", "--allow-extreme"],
        ["pbo", "set", "--ppt", "90", "-y", "-q", "--allow-extreme"],
        ["apu", "set", "--apu-slow", "40", "-y", "-q", "--allow-extreme"],
    ]
    rc, ran, out = _zbatch(tmp_path, ops, [0, 0, 0], capsys)
    assert rc == 0 and [a[1:] for a in ran] == ops and [c for c, _ in out] == [0, 0, 0]
    rc, ran, out = _zbatch(tmp_path, ops, [0, 2, 0], capsys)
    assert rc == 1 and len(ran) == 2 and out == [[0, ""], [2, "clamped"]]


def test_zensmu_batch_checks_every_write_first(tmp_path, capsys):
    ops = [["apu", "set", "--stapm", "60", "-y"], ["persist", "save", "-y"]]
    with pytest.raises(h.HelperError):
        _zbatch(tmp_path, ops, [0, 0], capsys)
    ops = [["apu", "set", "--stapm", "60"]] * (h.ZENSMU_BATCH_MAX + 1)
    with pytest.raises(h.HelperError):
        _zbatch(tmp_path, ops, [0] * 20, capsys)
