"""Per-core Curve Optimizer at boot goes through the app's own SMU driver, not ZenSMU."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from corecycler import access
from corecycler.access import zenwatt_helper as h
from corecycler.power import boot_profile, zenwatt_profile
from corecycler.power import zensmu as zs
from corecycler.power.boot_profile import BootProfileStatus
from corecycler.power.igpu_boot import IgpuBoot
from corecycler.profiles import workload as wl
from tests.test_one_password import ADMIN, Pkexec, as_user  # noqa: F401  (fixture)
from tests.test_zenwatt_profile import SPEC as TAB_SPEC
from tests.test_zenwatt_profile import YES, _select, tab  # noqa: F401  (fixture)

SPEC = MagicMock(python="/usr/bin/python3", pythonpath="/opt/app/src", owner="alice")
PROFILE = """schema = 1

[apu]
stapm_w = 60

[curve_optimizer]
igpu = -5

[curve_optimizer.per_core]
0 = -20
1 = -15
"""


@pytest.fixture(autouse=True)
def guard(tmp_path, monkeypatch):
    """The boot-loop guard's files under tmp_path."""
    monkeypatch.setattr(boot_profile, "GUARD", tmp_path / "guard" / "boot-co-guard.json")
    monkeypatch.setattr(boot_profile, "ZENSMU_GUARD", tmp_path / "zensmu" / "applying.lock")
    return SimpleNamespace(path=tmp_path / "guard" / "boot-co-guard.json")


class FakeSmu:
    """The app's SMU driver as Use at boot sees it: a per-core set on a Strix Halo."""

    def __init__(self, co_range=(-50, 10), has_set=True):
        self.commands = SimpleNamespace(set_co_cmd=0x4B if has_set else None, has_co=True, co_range=co_range)
        self.core_map_error = None


def _strix_halo(root: Path) -> None:
    """The fake root reads as a Strix Halo to the helper (driver codename and cpuinfo)."""
    smu = root / h.SMU
    smu.mkdir(parents=True, exist_ok=True)
    (smu / "codename").write_text("26\n")
    (root / "proc").mkdir(exist_ok=True)
    (root / "proc/cpuinfo").write_text("cpu family\t: 26\nmodel\t\t: 112\nmodel name\t: AMD Ryzen Max+ 395\n\n")


def _profile(tmp_path: Path, text: str = PROFILE) -> Path:
    toml = tmp_path / "profiles" / "Daily.toml"
    toml.parent.mkdir()
    toml.write_text(text)
    extras = zenwatt_profile.Extras(cpu_clock_limit_mhz=4000, igpu_set=False)
    zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(extras))
    return toml


class PkexecExtreme(Pkexec):
    """Also runs the extreme program's boot-record install on the fake root."""

    def __call__(self, argv, **kw):
        if argv[:3] == ["pkexec", h.EXTREME_PATH, "system-install"]:
            self.calls.append(list(argv))
            with patch.object(h, "caller", return_value=SimpleNamespace(pw_name="alice")):
                try:
                    h.dispatch("extreme", argv[2], argv[3:], self.root)
                except h.HelperError as e:
                    return subprocess.CompletedProcess(argv, 1, "", f"zenwatt-helper: {e}")
            return subprocess.CompletedProcess(argv, 0, "", "")
        return super().__call__(argv, **kw)


def _use_at_boot(tmp_path, smu=None, text: str = PROFILE, allow_extreme=False, fail=()):
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    _strix_halo(root)
    toml = _profile(tmp_path, text)
    run = PkexecExtreme(root, fail_systemctl=fail)
    ig, bp = IgpuBoot(root, run), boot_profile.BootProfile(root, run)
    bp.helper_too_old = lambda: False
    persisted: list[str] = []

    def persist(src=None):
        persisted.append(Path(src or toml).read_text())
        return True, "saved"

    smu = smu if smu is not None else FakeSmu()
    res = zenwatt_profile.set_boot(toml, persist, ig, bp, SPEC, smu=smu, allow_extreme=allow_extreme)
    return res, root, run, bp, persisted


# --- Use at boot ------------------------------------------------------------------------


def test_use_at_boot_keeps_per_core_co_out_of_zensmu_and_in_one_batch(tmp_path, as_user):  # noqa: F811
    res, root, run, bp, persisted = _use_at_boot(tmp_path)
    assert res.ok, res.message()
    # ZenSMU's boot profile: everything but the per-core CO.
    assert len(persisted) == 1
    data = tomllib.loads(persisted[0])
    assert data["curve_optimizer"] == {"igpu": -5} and data["apu"] == {"stapm_w": 60}
    # One privileged run for the boot files; the conf holds the checked offsets.
    assert run.privileged() == [["pkexec", ADMIN, "batch"]]
    assert "CORE_CO=0:-20,1:-15\n" in (root / h.BOOT_CONF).read_text()
    assert bp.status().core_co == {0: -20, 1: -15}
    assert (root / h.UNIT_DIR / h.CPU_CLOCK_UNIT).exists() and (root / h.UNIT_DIR / h.CPU_CLOCK_RESUME_UNIT).exists()
    assert ["enable", h.CPU_CLOCK_UNIT, h.CPU_CLOCK_RESUME_UNIT, h.CO_SETTLE_TIMER] in run.systemctl
    assert (root / h.UNIT_DIR / h.CO_SETTLE_TIMER).exists() and (root / h.UNIT_DIR / h.CO_SETTLE_UNIT).exists()
    assert "zensmu-apply.service" in (root / h.UNIT_DIR / h.CPU_CLOCK_UNIT).read_text()


def test_without_the_app_route_zensmu_keeps_the_per_core_co(tmp_path, as_user):  # noqa: F811
    res, root, _run, bp, persisted = _use_at_boot(tmp_path, smu=FakeSmu(has_set=False))
    assert res.ok, res.message()
    assert tomllib.loads(persisted[0])["curve_optimizer"]["per_core"] == {"0": -20, "1": -15}
    assert "CORE_CO" not in (root / h.BOOT_CONF).read_text() and bp.status().core_co is None


def test_use_at_boot_refuses_co_past_the_chip_range_before_writing(tmp_path, as_user):  # noqa: F811
    res, root, run, _bp, persisted = _use_at_boot(tmp_path, text=PROFILE.replace("0 = -20", "0 = -60"))
    assert not res.ok and "-60" in res.message() and "-50 to 10" in res.message()
    assert persisted == [] and run.calls == [] and not (root / h.BOOT_CONF).exists()


def test_stop_at_boot_removes_the_co_record_in_one_batch(tmp_path, as_user):  # noqa: F811
    res, root, run, bp, _ = _use_at_boot(tmp_path)
    assert res.ok, res.message()
    run.calls.clear()
    stop = zenwatt_profile.run_steps_batched(
        [("ZenSMU boot service off", lambda: (True, "")), ("CPU clock limit at boot off", bp.disable)],
        unbatched=("ZenSMU boot service off",),
    )
    assert stop.ok, stop.message()
    assert run.privileged() == [["pkexec", ADMIN, "batch"]]
    assert not (root / h.BOOT_CONF).exists()
    for unit in (h.CPU_CLOCK_UNIT, h.CO_SETTLE_UNIT, h.CO_SETTLE_TIMER):
        assert not (root / h.UNIT_DIR / unit).exists()
    assert bp.status() == BootProfileStatus()


def test_an_older_helper_is_asked_to_update_first(tmp_path, as_user):  # noqa: F811
    root = tmp_path / "root"
    toml = _profile(tmp_path)
    run = Pkexec(root)
    bp = boot_profile.BootProfile(root, run)
    bp.helper_too_old = lambda: True
    persist = MagicMock(return_value=(True, ""))
    res = zenwatt_profile.set_boot(toml, persist, IgpuBoot(root, run), bp, SPEC, smu=FakeSmu())
    assert res.failed == ("Hardware access", boot_profile.HELPER_TOO_OLD)
    persist.assert_not_called()
    assert run.calls == []


# --- the helper's own checks ----------------------------------------------------------------


@pytest.mark.parametrize(
    "co",
    ["0:-60", "0:11", "0:-1.5", "0:abc", "0:-5,0:-6", "300:-5", "0=-5", "0:-5,", "-1:-5", "0:-5\nCPU=1"],
)
def test_the_helper_refuses_bad_offsets(tmp_path, co):
    _strix_halo(tmp_path)
    with pytest.raises(h.HelperError):
        h.render("boot-conf", ["Daily", "/x.toml", "", "", "", co], tmp_path)
    data = json.dumps(["system-install", "boot-conf", "Daily", "/x.toml", "", "", "", co]).encode() + b"\n"
    with pytest.raises(h.HelperError):
        h.cmd_batch(data, tmp_path, "alice", run=MagicMock())
    assert not (tmp_path / h.BOOT_CONF).exists()


def test_the_helper_refuses_co_on_an_unknown_cpu(tmp_path):
    with pytest.raises(h.HelperError, match="not supported"):
        h.render("boot-conf", ["Daily", "/x.toml", "", "", "", "0:-5"], tmp_path)


def test_the_helper_writes_checked_offsets(tmp_path):
    _strix_halo(tmp_path)
    [(rel, text, mode)] = h.render("boot-conf", ["Daily", "/x.toml", "", "", "", "1:-15,0:-35"], tmp_path)
    assert rel == h.BOOT_CONF and mode == 0o644 and "CORE_CO=0:-35,1:-15\n" in text
    assert boot_profile.parse_conf(text).core_co == {0: -35, 1: -15}


def test_the_app_refuses_non_integer_offsets(tmp_path):
    bp = boot_profile.BootProfile(tmp_path, MagicMock())
    for bad in ({0: -1.5}, {0: True}, {"0": -5}):
        ok, msg = bp.enable(
            "Daily", "/x.toml", None, None, python="/p", pythonpath="/s", owner="alice", core_co=bad, co_range=(-50, 10)
        )
        assert not ok and "whole numbers" in msg
    assert not (tmp_path / h.BOOT_CONF).exists()


# --- the boot entry point -------------------------------------------------------------------


def _trust_smu(tmp_path):
    from corecycler.smu.commands import CPUGeneration, get_commands
    from corecycler.smu.driver import RyzenSMU

    cmds = get_commands(CPUGeneration.ZEN5_STRIX_HALO)
    shadow = tmp_path / "co_shadow.json"
    smu = RyzenSMU(cmds, sysfs_path=tmp_path, trust_writes=True, shadow_path=shadow)
    return smu, cmds, shadow


def test_boot_apply_sends_the_offsets_through_the_driver_and_seeds_the_shadow(tmp_path):
    from corecycler.smu.driver import SMUResponse

    _settle_timer_installed()
    smu, cmds, shadow = _trust_smu(tmp_path)
    sent = []

    def send(cmd, args=(0,) * 6):
        sent.append((cmd, args[0] & 0xFFFF))
        return SMUResponse(True, (0,) * 6, b"")

    boot = BootProfileStatus("Daily", "/x.toml", None, None, None, False, {0: -20, 1: -15})
    with (
        patch.object(smu, "_send_command", side_effect=send),
        patch.object(smu, "check_writable", return_value=(True, "")),
        patch.object(boot_profile, "_apply_clock", return_value=0),  # no clock limits in this profile
    ):
        assert boot_profile.run(["apply"], MagicMock(), boot, smu_factory=lambda: smu) == 0
        assert sorted(sent) == sorted([(cmds.set_co_cmd, -20 & 0xFFFF), (cmds.set_co_cmd, -15 & 0xFFFF)])
        saved = json.loads(shadow.read_text())
        assert saved["offsets"] == {"0": -20, "1": -15} and saved["boot_id"]
        # The app's 5-minute re-apply (another driver, same shadow) holds the same values.
        app, _, _ = _trust_smu(tmp_path)
        assert app.shadow_offsets() == {0: -20, 1: -15}
        # After sleep the shadow is sent again.
        sent.clear()
        assert boot_profile.run(["resume"], MagicMock(), boot, smu_factory=lambda: smu) == 0
    assert sorted(sent) == sorted([(cmds.set_co_cmd, -20 & 0xFFFF), (cmds.set_co_cmd, -15 & 0xFFFF)])


def test_boot_apply_records_only_what_the_chip_took():
    _settle_timer_installed()
    smu = MagicMock()
    smu.set_co_offsets.return_value = [1]
    smu.shadow_offsets.return_value = {}
    boot = BootProfileStatus("Daily", "/x.toml", None, None, None, False, {0: -20, 1: -15})
    assert boot_profile.apply_co("apply", boot, lambda: smu) == 1
    smu.set_co_offsets.assert_called_once_with({0: -20, 1: -15})
    smu.remember_co.assert_called_once_with({0: -20})


def test_boot_apply_without_the_driver_or_with_a_bad_line_fails_cleanly():
    boot = BootProfileStatus("Daily", "/x.toml", None, None, None, False, {0: -20})
    assert boot_profile.apply_co("apply", boot, lambda: None) == 1
    factory = MagicMock()
    bad = boot_profile.parse_conf("PROFILE=Daily\nSOURCE=/x.toml\nCORE_CO=0:-20,0:-5\n")
    assert bad.co_invalid and bad.core_co is None
    assert boot_profile.apply_co("apply", bad, factory) == 1
    factory.assert_not_called()
    none = boot_profile.parse_conf("PROFILE=Daily\nSOURCE=/x.toml\n")
    assert boot_profile.apply_co("apply", none, factory) == 0
    factory.assert_not_called()


# --- the CLI ---------------------------------------------------------------------------------


def test_cli_profile_apply_uses_the_driver_path(monkeypatch):
    smu = FakeSmu()
    got = {}

    def fake_apply(prof, zen, ig, results, **kw):
        got.update(kw)
        return wl.ApplyReport(False, "stop here")

    monkeypatch.setattr(wl, "get_profile", lambda name: wl.WorkloadProfile(name))
    monkeypatch.setattr(wl, "current_state", lambda zen, ig: (wl.CurrentState(None, None, None), None))
    monkeypatch.setattr(wl, "list_results", lambda: [])
    monkeypatch.setattr(wl, "cli_smu", lambda: smu)
    monkeypatch.setattr(wl, "apply", fake_apply)
    assert wl.cli_apply("Daily") == 1
    assert got["smu"] is smu


# --- ZenSMU's boot profile through the helper -------------------------------------------------


def test_persist_from_a_profile_goes_on_stdin(monkeypatch, tmp_path):
    prof = tmp_path / "p.toml"
    prof.write_text("[apu]\nstapm_w = 60\n")
    monkeypatch.setattr(access, "use_helper", lambda root=None: Path(h.HW_PATH))
    monkeypatch.setattr(zs, "_helper_current", lambda: True)
    argv, stdin = zs.helper_write_argv(["persist", "save", "--from", str(prof), "--enable", "-y", "-q"])
    assert argv == ["pkexec", ADMIN, "zensmu-persist-save", "--enable"] and stdin == prof.read_text()
    # Past the soft limits: the extreme program (password every time), not admin.
    argv, _ = zs.helper_write_argv(["persist", "save", "--from", str(prof), "--enable", "-y", "-q", "--allow-extreme"])
    assert argv == ["pkexec", h.EXTREME_PATH, "zensmu-persist-save", "--enable", "--allow-extreme"]
    monkeypatch.setattr(zs, "_helper_current", lambda: False)  # an older helper: as before
    argv, stdin = zs.helper_write_argv(["persist", "save", "--from", str(prof), "--enable", "-y", "-q"])
    assert argv == ["pkexec", ADMIN, "zensmu-persist", "save"] and stdin is None


def test_the_helper_persist_save_takes_only_its_flags(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(h, "find_tool", lambda name, root: "/usr/bin/zensmu")
    monkeypatch.setattr(h, "_exec_smu", lambda argv, root: ran.append(argv) or 0)
    for flags in (["--stock"], ["--from", "/etc/shadow"], ["--enable", "--enable"]):
        with pytest.raises(h.HelperError):
            h.cmd_zensmu_persist_save(flags, b"[apu]\n", tmp_path, extreme=True)
    with pytest.raises(h.HelperError):
        h.cmd_zensmu_persist_save(["--enable"], b"", tmp_path, extreme=False)
    assert ran == []
    assert h.cmd_zensmu_persist_save(["--enable"], b"[apu]\n", tmp_path, extreme=False) == 0
    [argv] = ran
    assert argv[:4] == ["/usr/bin/zensmu", "persist", "save", "--from"] and argv[5:] == ["--enable", "-y"]
    assert not Path(argv[4]).exists()  # the root-only copy is gone again
    # Only the admin and extreme programs have the command.
    with pytest.raises(h.HelperError):
        h.dispatch("hw", "zensmu-persist-save", [], tmp_path)


def test_admin_refuses_allow_extreme_and_extreme_takes_it(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(h, "find_tool", lambda name, root: "/usr/bin/zensmu")
    monkeypatch.setattr(h, "_exec_smu", lambda argv, root: ran.append(argv) or 0)
    monkeypatch.setattr(h, "read_stdin", lambda *a: b"[apu]\n")
    with pytest.raises(h.HelperError, match="zenwatt-extreme"):
        h.dispatch("admin", "zensmu-persist-save", ["--enable", "--allow-extreme"], tmp_path)
    assert ran == []
    assert h.dispatch("extreme", "zensmu-persist-save", ["--enable", "--allow-extreme"], tmp_path) == 0
    assert ran[0][5:] == ["--enable", "--allow-extreme", "-y"]
    assert h.dispatch("admin", "zensmu-persist-save", ["--enable"], tmp_path) == 0
    assert ran[1][5:] == ["--enable", "-y"]


# --- the Power & Clocks tab ---------------------------------------------------------------------


@pytest.fixture
def no_profile_copy(monkeypatch):
    """The one-time profile copy would leave its marker in the shared test HOME."""
    from corecycler.profiles import store

    monkeypatch.setattr(store, "migrate", lambda *a, **k: None)


def test_tab_use_at_boot_hands_zensmu_a_copy_without_per_core_co(no_profile_copy, tab, tmp_path):  # noqa: F811
    from PySide6.QtWidgets import QMessageBox

    _strix_halo(tmp_path / "root")
    tab._smu = lambda: FakeSmu()
    toml = tmp_path / "profiles" / "daily.toml"
    toml.parent.mkdir(exist_ok=True)
    toml.write_text(PROFILE)
    _select(tab, toml)
    seen = []

    def write(args, **kw):
        seen.append((args, Path(args[3]).read_text()))
        return True, "planned"

    tab._zen.run_write.side_effect = write
    with (
        patch(YES, return_value=QMessageBox.StandardButton.Yes),
        patch("corecycler.service_install.current_spec", return_value=TAB_SPEC),
    ):
        tab._use_at_boot()
    assert len(seen) == 2  # the dry run, then the real save
    for args, text in seen:
        assert args[3] != str(toml) and "per_core" not in text and "stapm_w = 60" in text
    assert tab._boot_profile.status().core_co == {0: -20, 1: -15}


# --- past the safe limit -------------------------------------------------------------------------

DEEP = PROFILE.replace("0 = -20", "0 = -45")


def test_use_at_boot_refuses_co_past_the_safe_limit_without_extreme(tmp_path, as_user):  # noqa: F811
    res, root, run, _bp, persisted = _use_at_boot(tmp_path, text=DEEP)
    assert not res.ok and "safe limit" in res.message() and "Allow extreme" in res.message()
    assert persisted == [] and run.calls == [] and not (root / h.BOOT_CONF).exists()


def test_a_cancelled_extreme_password_puts_the_earlier_boot_setup_back(tmp_path, as_user):  # noqa: F811
    root = tmp_path / "root"
    conf = root / h.BOOT_CONF
    conf.parent.mkdir(parents=True)
    old = f"{h.APP_MARKER}\nPROFILE=Old\nSOURCE=/old.toml\nCPU_CLOCK_MAX_MHZ=\nIGPU_MAX_MHZ=\n"
    old += "CORE_MAX_MHZ=\nCORE_CO=0:-20\n"
    conf.write_text(old)
    with patch.object(h, "caller", side_effect=h.HelperError("cancelled")):
        real = PkexecExtreme.__call__

        def cancel(self, argv, **kw):
            if argv[:2] == ["pkexec", h.EXTREME_PATH]:
                return subprocess.CompletedProcess(argv, 126, "", "cancelled")
            return real(self, argv, **kw)

        with patch.object(PkexecExtreme, "__call__", cancel):
            res, _root, _run, bp, persisted = _use_at_boot(tmp_path, text=DEEP, allow_extreme=True)
    assert not res.ok and "put back" in res.message() and persisted == []
    assert conf.read_text() == old and bp.status().core_co == {0: -20}


def test_extreme_co_for_boot_goes_through_the_extreme_program(tmp_path, as_user):  # noqa: F811
    res, root, run, bp, persisted = _use_at_boot(tmp_path, text=DEEP, allow_extreme=True)
    assert res.ok, res.message()
    priv = run.privileged()
    assert priv[0] == ["pkexec", ADMIN, "batch"]  # units and systemctl first: one admin batch, no boot-conf
    assert priv[1][:4] == ["pkexec", h.EXTREME_PATH, "system-install", "boot-conf"] and len(priv) == 2
    assert bp.status().core_co == {0: -45, 1: -15} and len(persisted) == 1


@pytest.mark.parametrize("before", [None, "old"])
def test_a_failed_batch_never_writes_the_extreme_record(tmp_path, as_user, before):  # noqa: F811
    old = f"{h.APP_MARKER}\nPROFILE=Old\nSOURCE=/old.toml\nCPU_CLOCK_MAX_MHZ=\nIGPU_MAX_MHZ=\n"
    if before:
        conf = tmp_path / "root" / h.BOOT_CONF
        conf.parent.mkdir(parents=True)
        conf.write_text(old)
    res, root, run, bp, persisted = _use_at_boot(tmp_path, text=DEEP, allow_extreme=True, fail=("enable",))
    assert not res.ok and persisted == []
    assert not any(c[1] == h.EXTREME_PATH for c in run.privileged())
    conf = root / h.BOOT_CONF
    assert (conf.read_text() == old) if before else not conf.exists()
    assert bp.finish_pending() == (True, "")  # nothing held back any more


def test_admin_refuses_minus_45_for_boot_and_extreme_takes_it(tmp_path, monkeypatch):
    _strix_halo(tmp_path)
    fields = ["boot-conf", "Daily", "/x.toml", "", "", "", "0:-45"]
    monkeypatch.setattr(h, "caller", lambda: SimpleNamespace(pw_name="alice"))
    with pytest.raises(h.HelperError, match="safe limit"):
        h.dispatch("admin", "system-install", fields, tmp_path)
    with pytest.raises(h.HelperError, match="safe limit"):
        h.cmd_batch(json.dumps(["system-install", *fields]).encode() + b"\n", tmp_path, "alice", run=MagicMock())
    assert not (tmp_path / h.BOOT_CONF).exists()
    with pytest.raises(h.HelperError):  # the extreme program installs nothing else
        h.dispatch("extreme", "system-install", ["cpu-clock", "alice", "/p", "/s"], tmp_path)
    with pytest.raises(h.HelperError):  # and keeps the chip's hard range
        h.dispatch("extreme", "system-install", [*fields[:-1], "0:-51"], tmp_path)
    assert h.dispatch("extreme", "system-install", fields, tmp_path) == 0
    assert "CORE_CO=0:-45\n" in (tmp_path / h.BOOT_CONF).read_text()
    assert h.CO_SOFT_MIN == wl.CO_SOFT_MIN


# --- order: boot files first, ZenSMU last ---------------------------------------------------------


def test_a_failed_batch_leaves_zensmu_as_it_was(tmp_path, as_user):  # noqa: F811
    res, _root, _run, _bp, persisted = _use_at_boot(tmp_path, fail=("enable",))
    assert not res.ok and persisted == []
    assert any("ZenSMU boot profile" in n for n in res.skipped)


# --- boot-loop guard --------------------------------------------------------------------------------

BOOT = BootProfileStatus("Daily", "/x.toml", None, None, None, False, {0: -20, 1: -15})


def _settle_timer_installed() -> None:
    timer = boot_profile.BootProfile()._unit_p(h.CO_SETTLE_TIMER)
    timer.parent.mkdir(parents=True, exist_ok=True)
    timer.write_text(h.cpu_clock_units("alice", "/usr/bin/python3", "/opt/app/src")[h.CO_SETTLE_TIMER])


def test_without_the_settle_timer_no_co_is_sent_at_boot(guard):
    smu = MagicMock(trust_writes=True)
    smu.set_co_offsets.return_value = []
    smu.shadow_offsets.return_value = {}
    assert boot_profile.apply_co("apply", BOOT, lambda: smu) == 1  # older units: no crash guard, so no undervolt
    smu.set_co_offsets.assert_not_called()
    assert not guard.path.exists()


def test_the_boot_unit_settles_on_a_clean_shutdown():
    units = h.cpu_clock_units("alice", "/usr/bin/python3", "/opt/app/src")
    boot, resume = units[h.CPU_CLOCK_UNIT], units[h.CPU_CLOCK_RESUME_UNIT]
    assert "RemainAfterExit=yes\n" in boot
    assert 'ExecStop="/usr/bin/python3" -m corecycler.power.boot_profile settle\n' in boot
    assert "RemainAfterExit" not in resume and "ExecStop" not in resume  # it must run after every sleep


def test_the_co_unit_arms_the_guard_and_ends_without_waiting(guard, monkeypatch):
    import time

    monkeypatch.setattr(time, "sleep", lambda *_: pytest.fail("the CO unit must not wait"))
    _settle_timer_installed()
    smu = MagicMock(trust_writes=True)
    smu.shadow_offsets.return_value = {}
    smu.set_co_offsets.side_effect = lambda v: [] if guard.path.exists() else pytest.fail("guard not armed")
    assert boot_profile.apply_co("apply", BOOT, lambda: smu) == 0
    assert guard.path.exists()  # still armed: the settle timer ends the window
    assert boot_profile.run(["settle"]) == 0 and not guard.path.exists()


def test_settle_removes_only_a_sentinel_this_boot_armed(guard):
    guard.path.parent.mkdir(parents=True)
    guard.path.write_text(json.dumps({"boot_id": "an-earlier-boot"}))
    assert boot_profile.settle() == 0 and guard.path.exists()
    guard.path.write_text("garbled")
    assert boot_profile.settle() == 1 and guard.path.exists()
    guard.path.unlink()
    assert boot_profile.settle() == 0  # nothing armed: nothing to do


def test_resume_does_not_arm_the_guard(guard):
    smu = MagicMock(trust_writes=True)
    smu.reapply_shadow.return_value = True
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0
    assert not guard.path.exists()


def test_the_settle_timer_starts_after_the_co_unit_and_runs_the_fixed_command():
    units = h.cpu_clock_units("alice", "/usr/bin/python3", "/opt/app/src")
    timer, svc = units[h.CO_SETTLE_TIMER], units[h.CO_SETTLE_UNIT]
    assert f"After={h.CPU_CLOCK_UNIT}" in timer and f"OnActiveSec={h.CO_SETTLE_S}" in timer
    assert "DefaultDependencies=no" in timer and f"Unit={h.CO_SETTLE_UNIT}" in timer
    assert "User=alice" in svc and svc.rstrip().endswith("-m corecycler.power.boot_profile settle")
    for name in (h.CPU_CLOCK_UNIT, h.CPU_CLOCK_RESUME_UNIT):
        execs = [line for line in units[name].splitlines() if line.startswith("ExecStart")]
        assert len(execs) == 1 and "sleep" not in execs[0] and "Type=oneshot" in units[name]


def test_a_guard_left_by_an_earlier_boot_skips_the_co_and_shows_a_note(guard):
    guard.path.parent.mkdir(parents=True)
    guard.path.write_text(json.dumps({"boot_id": "an-earlier-boot"}))
    factory = MagicMock()
    assert boot_profile.apply_co("apply", BOOT, factory) == 1
    factory.assert_not_called()
    assert guard.path.exists()  # stays tripped until the profile is used at boot again
    note = boot_profile.co_skip_note(BOOT)
    assert note == boot_profile.GUARD_NOTE
    assert "skipped after a crash at last boot" in boot_profile.summary_text(BOOT, co_note=note)
    assert boot_profile.co_skip_note(BootProfileStatus("Daily")) is None  # no CO at boot: no note


def test_a_guard_from_this_boot_is_a_run_still_settling(guard):
    from corecycler.smu.driver import _read_boot_id

    guard.path.parent.mkdir(parents=True)
    guard.path.write_text(json.dumps({"boot_id": _read_boot_id()}))
    assert not boot_profile.co_guard_tripped()


def test_a_tripped_zensmu_guard_skips_the_co(guard, tmp_path):
    lock = tmp_path / "zensmu" / "applying.lock"
    lock.parent.mkdir()
    lock.write_text("")
    factory = MagicMock()
    assert boot_profile.apply_co("apply", BOOT, factory) == 1
    factory.assert_not_called()
    assert boot_profile.co_skip_note(BOOT) == boot_profile.ZENSMU_GUARD_NOTE
    lock.unlink()
    assert boot_profile.co_skip_note(BOOT, {"boot_guard_tripped": True}) == boot_profile.ZENSMU_GUARD_NOTE


def test_use_at_boot_clears_a_tripped_guard(tmp_path, as_user, guard):  # noqa: F811
    guard.path.parent.mkdir(parents=True)
    guard.path.write_text(json.dumps({"boot_id": "an-earlier-boot"}))
    res, *_ = _use_at_boot(tmp_path)
    assert res.ok and not guard.path.exists()


def test_resume_without_trust_mode_sends_the_boot_offsets_again():
    smu = MagicMock(trust_writes=False)
    smu.recorded_co.return_value = None  # nothing recorded this boot
    smu.set_co_offsets.return_value = []
    smu.shadow_offsets.return_value = {}
    assert boot_profile.apply_co("resume", BOOT, lambda: smu) == 0
    smu.set_co_offsets.assert_called_once_with({0: -20, 1: -15})
    smu.reapply_shadow.assert_not_called()
