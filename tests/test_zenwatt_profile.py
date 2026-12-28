"""One ZenWatt profile: TOML plus sidecar, apply, boot, and file actions."""

from __future__ import annotations

import contextlib
import io
import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from corecycler.engine import freq_cap
from corecycler.power import boot_profile, fmax_floor, zenwatt_profile
from corecycler.power.boot_profile import BootProfile, BootProfileStatus, summary_text
from corecycler.power.igpu_boot import BootStatus
from corecycler.power.zensmu import PboInfo, ZenSmu
from corecycler.power.zenwatt_profile import Extras
from corecycler.systemd_files import MARKER

FIX = Path(__file__).parent / "fixtures"
RUN = "corecycler.power.zensmu.subprocess.run"
EXE = "/usr/bin/zensmu"
SPEC = SimpleNamespace(python="/opt/venv/bin/python", pythonpath="/opt/src", owner="alice")


class Runner:
    def __init__(self, rc=0):
        self.calls = []
        self.rc = rc

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return SimpleNamespace(returncode=self.rc, stdout="", stderr="boom" if self.rc else "")


ME = os.getuid()


def _profile(d: Path, name: str = "p", extras: Extras | None = None) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    toml = d / f"{name}.toml"
    toml.write_text((FIX / "zensmu_profile.toml").read_text())
    if extras is not None:
        zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(extras))
    return toml


# --- sidecar ---------------------------------------------------------------------


def test_sidecar_round_trip(tmp_path):
    toml = _profile(tmp_path, "p", Extras(3550, 2600))
    assert zenwatt_profile.sidecar_path(toml).name == "p.zenwatt.json"
    assert zenwatt_profile.load_sidecar(toml) == (Extras(3550, 2600), None)
    assert zenwatt_profile.parse_sidecar(zenwatt_profile.sidecar_text(Extras())) == Extras()


def test_no_sidecar_and_bad_sidecar(tmp_path):
    toml = _profile(tmp_path)
    assert zenwatt_profile.load_sidecar(toml) == (None, None)
    zenwatt_profile.sidecar_path(toml).write_text(json.dumps({"schema": 1, "cpu_clock_limit_mhz": 5}))
    extras, err = zenwatt_profile.load_sidecar(toml)
    assert extras is None and "cpu_clock_limit_mhz" in err


def _zen(fmax=4150.0):
    zen = MagicMock()
    zen.dry_run = False
    zen.pbo_get.return_value = PboInfo(fmax_mhz=fmax)
    return zen


def _capper():
    c = MagicMock()
    c.set_ceiling.return_value = None
    c.clear_ceiling.return_value = True
    c.ceiling_khz.return_value = None
    return c


def test_boot_apply_writes_expected_config(tmp_path):
    toml = _profile(tmp_path / "profiles", "daily", Extras(3550, 2600))
    run = Runner()
    bp = BootProfile(tmp_path / "root", run)
    igpu_boot = MagicMock()
    igpu_boot.enable.return_value = (True, "ok")
    persist = MagicMock(return_value=(True, "Done"))
    res = zenwatt_profile.set_boot(toml, persist, igpu_boot, bp, SPEC, keep_minutes=0)
    assert res.ok, res.message()
    persist.assert_called_once()
    igpu_boot.enable.assert_called_once_with(2600, 0)
    conf = (tmp_path / "root/etc/corecycler/boot-profile.conf").read_text()
    assert conf == f"{MARKER}\nPROFILE=daily\nSOURCE={toml}\nCPU_CLOCK_MAX_MHZ=3550\nIGPU_MAX_MHZ=2600\n"
    unit = (tmp_path / "root/etc/systemd/system/corecycler-cpu-clock.service").read_text()
    assert unit.startswith(MARKER)
    assert 'ExecStart="/opt/venv/bin/python" -m corecycler.power.boot_profile apply' in unit
    assert "User=alice\nSupplementaryGroups=zenwatt" in unit and "Before=corecycler-tuner.service" in unit
    resume = (tmp_path / "root/etc/systemd/system/corecycler-cpu-clock-resume.service").read_text()
    assert "boot_profile resume" in resume and "WantedBy=suspend.target" in resume
    enable = [
        "enable",
        "corecycler-cpu-clock.service",
        "corecycler-cpu-clock-resume.service",
        "corecycler-co-settle.timer",
    ]
    assert ["systemctl", *enable] in run.calls
    assert bp.status() == BootProfileStatus("daily", str(toml), 3550, 2600)


@pytest.mark.parametrize("side", [None, {"schema": 1, "cpu_clock_limit_mhz": None, "os_power_mode": None}])
def test_a_boot_profile_that_does_not_set_the_igpu_leaves_its_startup_cap(tmp_path, side):
    toml = _profile(tmp_path / "profiles", "plain")
    if side is not None:
        zenwatt_profile.sidecar_path(toml).write_text(json.dumps(side))
    bp = BootProfile(tmp_path / "root", Runner())
    igpu_boot = MagicMock()
    igpu_boot.status.return_value = BootStatus(True, 2600, 5)
    res = zenwatt_profile.set_boot(toml, lambda: (True, ""), igpu_boot, bp, SPEC)
    assert res.ok
    igpu_boot.disable.assert_not_called()
    igpu_boot.enable.assert_not_called()
    assert "iGPU startup cap unchanged" in res.applied
    assert not (tmp_path / "root/etc/systemd/system/corecycler-cpu-clock.service").exists()
    assert bp.status().name == "plain" and bp.status().cpu_mhz is None and bp.status().igpu_mhz == 2600


def test_a_boot_profile_with_automatic_igpu_turns_the_startup_cap_off(tmp_path):
    toml = _profile(tmp_path / "profiles", "auto", Extras(None, None))
    from corecycler.gui import zensmu_tab

    assert "iGPU clock automatic" in zensmu_tab._extras_text(Extras(None, None))
    assert "unchanged" in zensmu_tab._extras_text(Extras(igpu_set=False))
    bp = BootProfile(tmp_path / "root", Runner())
    igpu_boot = MagicMock()
    igpu_boot.status.return_value = BootStatus(True, 2600, 5)
    igpu_boot.disable.return_value = (True, "off")
    assert zenwatt_profile.set_boot(toml, lambda: (True, ""), igpu_boot, bp, SPEC).ok
    igpu_boot.disable.assert_called_once()


class _Igpu:
    """A startup cap whose removal fails when there is none, like systemctl's."""

    def __init__(self, state=None):
        self.state = state or BootStatus(False, None)

    def status(self):
        return self.state

    def enable(self, mhz, minutes=5):
        self.state = BootStatus(True, mhz, minutes)
        return True, "ok"

    def disable(self):
        if not self.state.enabled:
            return False, "no such unit"
        self.state = BootStatus(False, None)
        return True, "off"


def _boot(tmp_path, name, extras, igpu, bp, persist=lambda: (True, "")):
    return zenwatt_profile.set_boot(_profile(tmp_path / "profiles", name, extras), persist, igpu, bp, SPEC)


def test_put_back_works_when_no_igpu_cap_was_set_before(tmp_path):
    bp, igpu = BootProfile(tmp_path / "root", Runner()), _Igpu()
    assert _boot(tmp_path, "old", Extras(4000, None), igpu, bp).ok
    res = _boot(tmp_path, "new", Extras(5000, None), igpu, bp, lambda: (False, "cancelled"))
    assert "were put back" in res.message()
    assert (bp.status().name, bp.status().cpu_mhz) == ("old", 4000)


def test_a_failing_first_part_is_put_back_too(tmp_path):
    bp, igpu = BootProfile(tmp_path / "root", Runner()), _Igpu()
    assert _boot(tmp_path, "old", Extras(4000, 1000), igpu, bp).ok
    systemctl, failed = bp._systemctl, []

    def once(*args):
        if args[0] == "enable" and not failed:
            failed.append(args)
            return False, "refused"
        return systemctl(*args)

    bp._systemctl = once
    res = _boot(tmp_path, "new", Extras(5000, 2000), igpu, bp)
    assert not res.ok and "were put back" in res.message()
    assert (bp.status().name, bp.status().cpu_mhz, igpu.state.mhz) == ("old", 4000, 1000)


def test_a_cancel_that_changed_nothing_puts_nothing_back(tmp_path):
    bp, igpu = BootProfile(tmp_path / "root", Runner()), _Igpu()
    assert _boot(tmp_path, "old", Extras(4000, None), igpu, bp).ok
    asked = []
    bp.enable = lambda *a, **k: asked.append(a) or (False, "cancelled")
    res = _boot(tmp_path, "new", Extras(5000, None), igpu, bp)
    assert not res.ok and len(asked) == 1 and "put back" not in res.message()


def test_put_back_keeps_the_units_when_the_old_profile_file_is_gone(tmp_path):
    bp, igpu = BootProfile(tmp_path / "root", Runner()), _Igpu()
    toml = _profile(tmp_path / "profiles", "old")
    toml.write_text(toml.read_text().replace("igpu = 0", "all = -10"))
    assert zenwatt_profile.set_boot(toml, lambda: (True, ""), igpu, bp, SPEC).ok and bp.has_units()
    toml.unlink()
    assert "were put back" in _boot(tmp_path, "new", Extras(5000, None), igpu, bp, lambda: (False, "no")).message()
    assert bp.status().name == "old" and bp.has_units()


def test_boot_writes_zensmu_last_and_reports_its_failure(tmp_path):
    toml = _profile(tmp_path / "profiles", "daily", Extras(3550, 2600))
    bp = BootProfile(tmp_path / "root", Runner())
    igpu_boot = MagicMock()
    igpu_boot.enable.return_value = (True, "ok")
    res = zenwatt_profile.set_boot(toml, lambda: (False, "root required"), igpu_boot, bp, SPEC)
    assert res.failed == ("ZenSMU boot profile", "root required. The earlier boot settings were put back")
    # The boot files went first (one batch); nothing was set before, so nothing is now.
    igpu_boot.enable.assert_called()
    assert not (tmp_path / "root/etc/corecycler/boot-profile.conf").exists()


@pytest.mark.parametrize("restorable", [True, False])
def test_a_failed_use_at_boot_puts_the_earlier_profile_back(tmp_path, restorable):
    bp = BootProfile(tmp_path / "root", Runner())
    igpu_boot = MagicMock()
    igpu_boot.enable.side_effect = lambda mhz, minutes: (
        setattr(igpu_boot.status, "return_value", BootStatus(True, mhz, minutes)) or (True, "ok")
    )
    igpu_boot.status.return_value = BootStatus(False, None, 5)
    old = _profile(tmp_path / "profiles", "old", Extras(5200, 2900))
    assert zenwatt_profile.set_boot(old, lambda: (True, ""), igpu_boot, bp, SPEC).ok
    conf = tmp_path / "root/etc/corecycler/boot-profile.conf"
    if not restorable:
        conf.write_text(conf.read_text() + "CORE_CO=garbled\n")
    before = conf.read_text()
    igpu_boot.status.return_value = BootStatus(True, 2900, 7)
    new = _profile(tmp_path / "profiles", "new", Extras(4400, 2100))
    res = zenwatt_profile.set_boot(new, lambda: (False, "cancelled"), igpu_boot, bp, SPEC)
    assert not res.ok and "cancelled" in res.message()
    assert igpu_boot.enable.call_args.args == (2900, 7)
    if restorable:
        assert conf.read_text() == before and res.applied == [] and "put back" in res.message()
    else:
        assert "could not be put back" in res.message() and "use a profile at boot again" in res.message()


def _undo_refused(tmp_path, tab=None):
    """A profile that turns the startup cap off, then a later step fails; the old helper may not set it again."""
    from corecycler.power.igpu_boot import WRONG_CARD

    igpu_boot = tab._igpu_boot if tab else MagicMock()
    igpu_boot.card_refusal.return_value = WRONG_CARD
    igpu_boot.status.return_value = BootStatus(True, 2900, 5)
    igpu_boot.disable.side_effect = lambda: (
        setattr(igpu_boot.status, "return_value", BootStatus(False, None, 5)) or (True, "ok")
    )
    igpu_boot.enable.side_effect = lambda *_a: (False, WRONG_CARD)
    return igpu_boot, _profile(tmp_path / "profiles", "new", Extras(4400, None))


def test_an_undo_the_old_helper_refuses_says_what_to_do_first(tmp_path):
    igpu_boot, new = _undo_refused(tmp_path)
    bp = BootProfile(tmp_path / "root", Runner())
    text = zenwatt_profile.set_boot(new, lambda: (False, "cancelled"), igpu_boot, bp, SPEC).message()
    assert "cancelled" in text and "could not be put back" in text
    assert "open Hardware access to solve this, then use a profile at boot again" in text


def test_an_undo_that_works_for_one_part_only_says_which_is_left(tmp_path):
    bp = BootProfile(tmp_path / "root", Runner())
    igpu_boot, new = _undo_refused(tmp_path)
    old = _profile(tmp_path / "profiles", "old", Extras(5200, None))
    bp.enable("old", old, 5200, 2900, **vars(SPEC))
    res = zenwatt_profile.set_boot(new, lambda: (False, "cancelled"), igpu_boot, bp, SPEC)
    assert bp.status().name == "old" and not igpu_boot.status().enabled
    assert res.applied == ["iGPU startup cap off"] and "4400" not in res.message()
    assert "iGPU startup cap: Not set" in res.message() and "CPU clock limit" not in res.message()


def test_what_came_back_is_not_listed_as_done(tmp_path):
    """The cap comes back without the target an applied profile had given its re-check."""
    igpu_boot, new = _undo_refused(tmp_path)
    igpu_boot.status.return_value = BootStatus(True, 2900, 5, follow=2600)
    igpu_boot.enable.side_effect = lambda mhz, minutes: (
        setattr(igpu_boot.status, "return_value", BootStatus(True, mhz, minutes)) or (True, "ok")
    )
    bp = MagicMock()
    after = BootProfileStatus("new", "/n", 4400, None)
    bp.status.side_effect = [BootProfileStatus("old", "/p", 5200, 2900)] + [after] * 9
    bp.enable.side_effect = [(True, "ok"), (False, "disk full")]
    res = zenwatt_profile.set_boot(new, lambda: (False, "cancelled"), igpu_boot, bp, SPEC)
    assert res.applied == ["CPU clock limit 4400 MHz at boot"] and "disk full" in res.message()


def test_an_undo_that_fails_for_another_reason_does_not_blame_the_access(tmp_path):
    from corecycler.power.boot_profile import HELPER_TOO_OLD

    igpu_boot, new = _undo_refused(tmp_path)
    for why, access in (("disk full", False), (HELPER_TOO_OLD, True)):
        igpu_boot.status.return_value = BootStatus(True, 2900, 5)
        igpu_boot.enable.side_effect = lambda *_a, _why=why: (False, _why)
        bp = BootProfile(tmp_path / "root", Runner())
        res = zenwatt_profile.set_boot(new, lambda: (False, "cancelled"), igpu_boot, bp, SPEC)
        assert res.needs_access is access and ("Hardware access" in res.message()) is access
        assert "Nothing was changed" not in res.message()


def test_tab_an_undo_the_old_helper_refuses_offers_the_update(tab, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    _, new = _undo_refused(tmp_path, tab)
    _select(tab, new)
    tab._zen.run_write.side_effect = lambda *a, preview=False, **k: (preview, "plan" if preview else "cancelled")
    with (
        patch(YES, return_value=QMessageBox.StandardButton.Yes),
        patch("corecycler.service_install.current_spec", return_value=SPEC),
        patch("corecycler.gui.zensmu_tab.access_dialog.offer_update") as offer,
        patch.object(tab, "_say") as say,
    ):
        tab._use_at_boot()
    assert "could not be put back" in say.call_args_list[-1].args[0]  # the whole story stays in the status line
    offer.assert_called_once()
    assert "could not be put back" in offer.call_args.args[2] and not tab._boot.enabled


def test_boot_profile_refuses_a_foreign_file(tmp_path):
    conf = tmp_path / "etc/corecycler/boot-profile.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("PROFILE=someone else's\n")
    ok, msg = BootProfile(tmp_path, Runner()).enable("x", "/p.toml", 3550, None, **vars(SPEC))
    assert not ok and "not overwriting" in msg
    assert conf.read_text() == "PROFILE=someone else's\n"


def test_boot_run_holds_the_limit_through_freq_capper():
    capper = _capper()
    boot = BootProfileStatus("daily", "/p.toml", 3550, None)
    with patch.object(freq_cap, "recorded_earlier_boot", return_value=False):
        assert boot_profile.run(["apply"], capper, boot) == 0
    capper.set_ceiling.assert_called_once_with(3550_000)
    capper.set_ceiling.return_value = "not writable"
    assert boot_profile.run(["resume"], capper, boot) == 1
    assert boot_profile.run(["apply"], capper, BootProfileStatus()) == 0
    assert boot_profile.run(["bogus"], capper, boot) == 2


def test_the_boot_limit_counts_as_valid_for_the_restore_guard(tmp_path):
    BootProfile(None, Runner()).enable("daily", "/p.toml", 3550, None, **vars(SPEC))
    assert boot_profile.holds(3550_000)
    assert fmax_floor.ceiling_still_valid(3550_000)
    assert not boot_profile.holds(3600_000)


def test_summary_shows_where_the_startup_cap_comes_from():
    legacy = summary_text(BootProfileStatus(), BootStatus(True, 2600, 5), True)
    assert "no ZenWatt profile" in legacy and "iGPU max 2600 MHz (re-checked every 5 min, set before boot" in legacy
    line = summary_text(BootProfileStatus("daily", "/p", 3550, 2600), BootStatus(True, 2600, 0), False)
    assert line == (
        "At boot: profile daily · ZenSMU limits off · iGPU max 2600 MHz (no re-check) · CPU clock limit 3550 MHz"
    )


# --- file actions ----------------------------------------------------------------------


def test_rename_moves_both_files_and_never_overwrites(tmp_path):
    toml = _profile(tmp_path, "a", Extras(3550, None))
    other = _profile(tmp_path, "b")
    ok, msg, _ = zenwatt_profile.rename(toml, "b")
    assert not ok and "already exists" in msg
    assert other.read_text() == toml.read_text() and zenwatt_profile.sidecar_path(toml).exists()
    (tmp_path / "c.zenwatt.json").write_text("stray")
    assert not zenwatt_profile.rename(toml, "c")[0]
    assert (tmp_path / "c.zenwatt.json").read_text() == "stray"
    ok, _, new = zenwatt_profile.rename(toml, "d")
    assert ok and new == tmp_path / "d.toml"
    assert not toml.exists() and not zenwatt_profile.sidecar_path(toml).exists()
    assert zenwatt_profile.load_sidecar(new) == (Extras(3550, None), None)


def test_rename_and_delete_refuse_the_boot_profile(tmp_path):
    toml = _profile(tmp_path, "a")
    assert "used at boot" in zenwatt_profile.rename(toml, "z", boot_source=str(toml))[1]
    run = MagicMock()
    ok, msg = zenwatt_profile.trash(toml, boot_source=toml, run=run)
    assert not ok and "used at boot" in msg
    run.assert_not_called()
    assert toml.exists()


def test_duplicate_gets_a_unique_name_for_both_files(tmp_path):
    toml = _profile(tmp_path, "a", Extras(None, 2600))
    ok, _, dup = zenwatt_profile.duplicate(toml)
    assert ok and dup.name == "a (2).toml"
    assert zenwatt_profile.load_sidecar(dup) == (Extras(None, 2600), None)
    assert zenwatt_profile.duplicate(toml)[2].name == "a (3).toml"


def test_delete_moves_both_files_to_the_trash(tmp_path, monkeypatch):
    toml = _profile(tmp_path, "a", Extras(3550, None))
    monkeypatch.setattr(zenwatt_profile.shutil, "which", lambda n: "/usr/bin/gio" if n == "gio" else None)
    run = MagicMock(return_value=SimpleNamespace(returncode=0, stderr=""))
    ok, _ = zenwatt_profile.trash(toml, run=run)
    assert ok
    assert run.call_args.args[0] == ["/usr/bin/gio", "trash", "--", str(toml), str(tmp_path / "a.zenwatt.json")]


def test_delete_without_gio_deletes_nothing(tmp_path, monkeypatch):
    toml = _profile(tmp_path, "a")
    monkeypatch.setattr(zenwatt_profile.shutil, "which", lambda n: None)
    assert not zenwatt_profile.trash(toml, run=MagicMock())[0]
    assert toml.exists()


# --- export and import --------------------------------------------------------------------


def _checker(ok=True, msg="Profile is valid"):
    zen = MagicMock()
    zen.profile_check.return_value = (ok, msg)
    return zen


def test_export_import_round_trip(tmp_path):
    toml = _profile(tmp_path / "src", "daily", Extras(3550, 2600))
    bundle = tmp_path / "out" / zenwatt_profile.bundle_name(toml)
    bundle.parent.mkdir()
    assert zenwatt_profile.export_bundle(toml, bundle)[0]
    dest_dir = tmp_path / "dest"
    ok, msg, new = zenwatt_profile.import_profile(bundle, dest_dir, _checker())
    assert ok, msg
    assert new == dest_dir / "daily.toml" and "not applied" in msg
    assert new.read_text() == toml.read_text()
    assert zenwatt_profile.load_sidecar(new) == (Extras(3550, 2600), None)


def test_export_overwrite_only_when_asked(tmp_path):
    toml = _profile(tmp_path, "daily")
    dest = tmp_path / "x.zenwatt-profile.zip"
    dest.write_text("old")
    ok, msg = zenwatt_profile.export_bundle(toml, dest)
    assert not ok and "not overwriting" in msg and dest.read_text() == "old"
    assert zenwatt_profile.export_bundle(toml, dest, overwrite=True)[0]
    assert zipfile.is_zipfile(dest)
    stray = tmp_path / ".y.zenwatt-profile.zip.tmp"
    stray.write_text("not ours")
    assert not zenwatt_profile.export_bundle(toml, tmp_path / "y.zenwatt-profile.zip")[0]
    assert stray.read_text() == "not ours"


def test_plain_toml_import_and_never_overwrites(tmp_path):
    src = _profile(tmp_path / "src", "daily")
    dest_dir = tmp_path / "dest"
    _profile(dest_dir, "daily")
    ok, _, new = zenwatt_profile.import_profile(src, dest_dir, _checker())
    assert ok and new.name == "daily (2).toml"
    assert not zenwatt_profile.sidecar_path(new).exists()


def test_invalid_or_wrong_codename_is_rejected(tmp_path):
    src = _profile(tmp_path / "src", "daily")
    zen = _checker(False, "profile target mismatch: profile targets Phoenix")
    ok, msg, _ = zenwatt_profile.import_profile(src, tmp_path / "dest", zen)
    assert not ok and "target mismatch" in msg and not (tmp_path / "dest").exists()
    bad = tmp_path / "src" / "notarget.toml"
    bad.write_text("schema = 1\n[pbo]\nppt_w = 10\n")
    assert "target" in zenwatt_profile.import_profile(bad, tmp_path / "dest", _checker())[1]
    garbage = tmp_path / "src" / "garbage.toml"
    garbage.write_text("this is = = not toml")
    assert not zenwatt_profile.import_profile(garbage, tmp_path / "dest", _checker())[0]


def _zip(path: Path, members: dict[str, bytes]) -> Path:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    path.write_bytes(buf.getvalue())
    return path


def test_zip_traversal_is_rejected(tmp_path):
    good = (FIX / "zensmu_profile.toml").read_bytes()
    for evil in ("../evil.toml", "/etc/evil.toml", "a/../../evil"):
        bundle = _zip(tmp_path / "evil.zenwatt-profile.zip", {"profile.toml": good, evil: b"x"})
        ok, msg, _ = zenwatt_profile.import_profile(bundle, tmp_path / "dest", _checker())
        assert not ok and "unsafe path" in msg
    assert not (tmp_path / "evil.toml").exists() and not (tmp_path / "dest").exists()


def test_unexpected_members_are_ignored(tmp_path):
    good = (FIX / "zensmu_profile.toml").read_bytes()
    bundle = _zip(tmp_path / "b.zenwatt-profile.zip", {"profile.toml": good, "notes/readme.txt": b"hi"})
    ok, _, new = zenwatt_profile.import_profile(bundle, tmp_path / "dest", _checker())
    assert ok and sorted(p.name for p in new.parent.iterdir()) == ["b.toml"]


def test_oversize_input_is_rejected(tmp_path):
    big = tmp_path / "big.toml"
    big.write_bytes(b"#" * (zenwatt_profile.MAX_IMPORT_BYTES + 1))
    assert "larger than" in zenwatt_profile.import_profile(big, tmp_path / "dest", _checker())[1]
    member = _zip(tmp_path / "m.zip", {"profile.toml": b"#" * (zenwatt_profile.MAX_MEMBER_BYTES + 1)})
    assert "too large" in zenwatt_profile.import_profile(member, tmp_path / "dest", _checker())[1]
    plain = tmp_path / "mid.toml"
    plain.write_bytes(b"#" * (zenwatt_profile.MAX_MEMBER_BYTES + 1))
    assert "larger than" in zenwatt_profile.import_profile(plain, tmp_path / "dest", _checker())[1]


# --- freq cap -----------------------------------------------------------------------------


def test_recorded_earlier_boot(tmp_path, monkeypatch):
    capper = freq_cap.FreqCapper(tmp_path / "sys", tmp_path / "caps.json")
    assert not freq_cap.recorded_earlier_boot(capper)
    (tmp_path / "caps.json").write_text(json.dumps({"scaling_max_freq": {"0": 5000000}, "boot_id": "old"}))
    monkeypatch.setattr(freq_cap, "_boot_id", lambda: "new")
    assert freq_cap.recorded_earlier_boot(capper)


@pytest.mark.parametrize("name", ["", "a/b", ".hidden", "x\ny"])
def test_bad_names_are_refused(tmp_path, name):
    toml = _profile(tmp_path, "a")
    assert not zenwatt_profile.rename(toml, name)[0]
    assert toml.exists()


# --- ZenSMU tab ----------------------------------------------------------------------------


@pytest.fixture
def tab(tmp_path, monkeypatch):
    qt = pytest.importorskip("PySide6.QtWidgets")
    qt.QApplication.instance() or qt.QApplication([])
    from corecycler.gui import zensmu_tab
    from corecycler.power.igpu_clock import IgpuClockState
    from corecycler.profiles import store

    monkeypatch.setattr(zensmu_tab, "user_home", lambda: tmp_path / "home")
    monkeypatch.setattr(store, "default_dir", lambda: tmp_path / "profiles")
    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.telemetry.return_value = None
    zen.pbo_get.return_value = PboInfo(fmax_mhz=4150.0)
    zen.persist_status.return_value = None
    zen.profile_check.return_value = (True, "Profile is valid")
    zen.run_write.return_value = (True, "planned")
    clock = MagicMock()
    clock.read.return_value = IgpuClockState("manual", 600, 2600, 600, 2900, 800)
    clock.set_max.return_value = (True, "ok")
    igpu_boot = MagicMock()
    igpu_boot.status.return_value = BootStatus(True, 2600, 5)
    igpu_boot.enable.return_value = (True, "ok")
    bp = BootProfile(tmp_path / "root", Runner())
    with patch("corecycler.gui.zensmu_tab.threading.Thread"):
        t = zensmu_tab.ZenSmuTab(
            zen, capabilities=frozenset({"fmax_boost_limit"}), igpu_clock=clock, igpu_boot=igpu_boot, boot_profile=bp
        )
    t._capper = _capper()
    t._show_igpu_boot(BootStatus(True, 2600, 5))
    return t


def _select(t, toml: Path) -> None:
    panel = t._workload_panel
    panel._async = False
    panel.reload()
    panel.select_path(toml)
    assert panel.selected_path() == toml


YES = "corecycler.gui.zensmu_tab.QMessageBox.question"
PANEL_YES = "corecycler.gui.profiles_panel.QMessageBox.question"


def test_tab_stop_reapplying_turns_the_check_off(tab):
    from PySide6.QtWidgets import QMessageBox

    assert "re-checked every 5 min" in tab._boot_summary.text()
    with patch(YES, return_value=QMessageBox.StandardButton.Yes):
        tab._stop_igpu_recheck()
    tab._igpu_boot.enable.assert_called_once_with(2600, 0)
    assert "no re-check" in tab._boot_summary.text()
    assert not tab._summary_stop_btn.isEnabled()


def test_tab_use_at_boot_sets_every_part(tab, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    toml = _profile(tmp_path / "profiles", "daily", Extras(3550, 2600))
    _select(tab, toml)
    tab._igpu_check.setValue(10)
    with (
        patch(YES, return_value=QMessageBox.StandardButton.Yes),
        patch("corecycler.service_install.current_spec", return_value=SPEC),
    ):
        tab._use_at_boot()
    writes = [c.args[0] for c in tab._zen.run_write.call_args_list]
    assert ["persist", "save", "--from", str(toml), "--enable"] in writes
    tab._igpu_boot.enable.assert_called_once_with(2600, 10)
    assert tab._boot_profile.status() == BootProfileStatus("daily", str(toml), 3550, 2600)


@pytest.mark.parametrize("extras", [None, Extras(None, None, None, igpu_set=False)])
def test_tab_use_at_boot_says_the_igpu_startup_cap_stays(tab, tmp_path, extras):
    from PySide6.QtWidgets import QMessageBox

    toml = _profile(tmp_path / "profiles", "plain")
    if extras is not None:
        zenwatt_profile.sidecar_path(toml).write_text('{"schema": 1, "cpu_clock_limit_mhz": null}')
    _select(tab, toml)
    with patch(YES, return_value=QMessageBox.StandardButton.No) as ask:
        tab._use_at_boot()
    text = ask.call_args.args[2]
    assert "iGPU startup cap" in text and "off" not in text.split("Writes")[0]
    assert "igpu-clock.conf" not in text


def test_tab_apply_sets_the_clock_limit_and_igpu(tab, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: 4150)
    toml = _profile(tmp_path / "profiles", "daily", Extras(3550, 2500))
    _select(tab, toml)
    panel = tab._workload_panel
    with patch(PANEL_YES, return_value=QMessageBox.StandardButton.Yes):
        panel._apply()
    writes = [c.args[0] for c in tab._zen.run_write.call_args_list]
    assert ["pbo", "set", "--fmax", "4150"] in writes  # the firmware floor; the limit holds 3550
    assert ["apu", "set", "--stapm", "132", "--slow", "146"] in writes
    tab._capper.set_ceiling.assert_called_once_with(3550_000)
    tab._igpu_clock.set_max.assert_called_once_with(2500)
    assert panel._status.text().startswith("Applied")


def test_tab_delete_refuses_the_boot_profile(tab, tmp_path):
    toml = _profile(tmp_path / "profiles", "daily")
    _select(tab, toml)
    tab._boot_prof = BootProfileStatus("daily", str(toml), None, None)
    with patch.object(zenwatt_profile, "trash") as trash, patch(PANEL_YES) as ask:
        tab._workload_panel._delete()
    trash.assert_not_called()
    ask.assert_not_called()
    assert "used at boot" in tab._workload_panel._status.text() and toml.exists()


def test_tab_buttons_have_tooltips_and_no_text_under_them(tab):
    panel = tab._workload_panel
    for btn in (
        panel._apply_btn,
        tab._prof_boot_btn,
        tab._prof_noboot_btn,
        panel._rename_btn,
        panel._dup_btn,
        panel._delete_btn,
        panel._export_btn,
        panel._import_btn,
        panel._save_btn,
        panel._try_btn,
        tab._summary_change_btn,
        tab._summary_stop_btn,
    ):
        assert btn.toolTip() and len(btn.text()) <= 16
        assert btn.accessibleDescription() == btn.toolTip()


# --- running as root under sudo ----------------------------------------------------------


@pytest.fixture
def as_sudo_root(monkeypatch):
    import io
    import os

    from corecycler.config import paths

    chowned: list = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(paths, "ROOT_UID", os.getuid())  # files made here stand in for root's
    monkeypatch.setattr(os, "chown", lambda p, uid, gid, **_: chowned.append((Path(p).name, uid, gid)))
    ids = {"now": (0, 0)}

    def set_fs_ids(uid, gid):
        before, ids["now"] = ids["now"], (uid, gid)
        return before

    monkeypatch.setattr(paths, "_set_fs_ids", set_fs_ids)
    monkeypatch.setattr(paths, "_set_groups", lambda _groups: None)
    real_open = io.open

    def opened(path, mode="r", *a, **kw):
        if "x" in mode:  # a new file belongs to whoever root works as at that moment
            chowned.append((Path(path).name, *ids["now"]))
        return real_open(path, mode, *a, **kw)

    monkeypatch.setattr("builtins.open", opened)
    monkeypatch.setenv("SUDO_USER", "alice")
    monkeypatch.setenv("SUDO_UID", str(os.getuid()))
    monkeypatch.setenv("SUDO_GID", "1001")
    return chowned


def test_trash_runs_as_the_desktop_user_under_sudo(tmp_path, monkeypatch, as_sudo_root):
    toml = _profile(tmp_path, "a", Extras(3550, None))
    monkeypatch.setattr(zenwatt_profile.shutil, "which", lambda n: f"/usr/bin/{n}")
    run = MagicMock(return_value=SimpleNamespace(returncode=0, stderr=""))
    assert zenwatt_profile.trash(toml, run=run)[0]
    assert run.call_args.args[0] == [
        "/usr/bin/runuser",
        "-u",
        "alice",
        "--",
        "/usr/bin/gio",
        "trash",
        "--",
        str(toml),
        str(tmp_path / "a.zenwatt.json"),
    ]


def test_trash_as_plain_root_deletes_nothing(tmp_path, monkeypatch, as_sudo_root):
    toml = _profile(tmp_path, "a")
    monkeypatch.setattr(zenwatt_profile.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.delenv("SUDO_USER")
    run = MagicMock()
    ok, msg = zenwatt_profile.trash(toml, run=run)
    assert not ok and "nothing deleted" in msg
    run.assert_not_called()
    assert toml.exists()


def test_new_files_are_handed_to_the_user_and_existing_ones_are_not(tmp_path, as_sudo_root):
    toml = _profile(tmp_path / "profiles", "a", Extras(3550, None))
    zenwatt_profile.duplicate(toml)
    assert sorted(as_sudo_root) == [("a (2).toml", ME, 1001), ("a (2).zenwatt.json", ME, 1001)]
    as_sudo_root.clear()
    from corecycler.profiles import store
    from corecycler.profiles.workload import WorkloadProfile

    store.create(tmp_path / "profiles", WorkloadProfile("a"))
    # (the folder too: it stands in for one an older run left to root)
    assert sorted({n for n, *_ in as_sudo_root}) == ["a (3).toml", "a (3).zenwatt.json", "profiles"]
    as_sudo_root.clear()
    ok, _, new = zenwatt_profile.import_profile(toml, tmp_path / "new" / "dir", _checker())
    assert ok
    assert [n for n, *_ in as_sudo_root] == ["a.toml"]  # its folders were made with the user's own rights
    as_sudo_root.clear()
    zenwatt_profile.rename(new, "b")  # a hard link keeps the owner: nothing to change
    assert as_sudo_root == []


def test_export_under_the_home_folder_is_handed_to_the_user(tmp_path, monkeypatch, as_sudo_root):
    toml = _profile(tmp_path / "profiles", "a")
    rights = []

    @contextlib.contextmanager
    def as_user():
        rights.append("user")
        yield
        rights.append("back")

    monkeypatch.setattr(zenwatt_profile, "as_user", as_user)
    assert zenwatt_profile.export_bundle(toml, tmp_path / "a.zenwatt-profile.zip")[0]
    assert rights == ["user", "back"]  # made with the user's rights, so it is theirs from the start
    monkeypatch.setattr(zenwatt_profile, "in_users_hands", lambda _p: False)
    assert zenwatt_profile.export_bundle(toml, tmp_path / "b.zenwatt-profile.zip")[0]
    assert len(rights) == 2


def test_tab_use_at_boot_with_built_in_stock(tab, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    from corecycler.profiles import builtin

    panel = tab._workload_panel
    panel._async = False
    panel.reload()
    panel._list.setCurrentIndex(0)
    assert panel._current_name() == builtin.STOCK_KEY
    with (
        patch(YES, return_value=QMessageBox.StandardButton.Yes),
        patch("corecycler.service_install.current_spec", return_value=SPEC),
    ):
        tab._use_at_boot()
    path = builtin.builtin_path(tmp_path / "profiles")
    assert path.exists() and not (tmp_path / "profiles" / "Stock.toml").exists()
    writes = [c.args[0] for c in tab._zen.run_write.call_args_list]
    assert ["persist", "save", "--from", str(path), "--enable"] in writes
    assert tab._boot_profile.status().name == "Stock"
    from corecycler.profiles import board_defaults

    assert not board_defaults.profile_sets_power(path)  # Stock at boot writes no power values
    tab._boot_prof = tab._boot_profile.status()
    panel.reload()
    assert "(at boot)" in panel._list.itemText(0)


def test_tab_use_at_boot_with_stock_writes_files_only_after_confirm(tab, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    from corecycler.profiles import builtin

    panel = tab._workload_panel
    panel._async = False
    panel.reload()
    panel._list.setCurrentIndex(0)
    path = builtin.builtin_path(tmp_path / "profiles")
    with patch(YES, return_value=QMessageBox.StandardButton.No) as ask:
        tab._use_at_boot()
    text = ask.call_args.args[2]
    assert "makes no power writes" in text and "firmware default" in text
    assert not path.exists()
    assert not [c for c in tab._zen.run_write.call_args_list if "--enable" in c.args[0] and not c.kwargs.get("preview")]
