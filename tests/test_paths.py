"""config.paths sudo identity + ownership repair.

Under sudo, persistent state must resolve to the INVOKING user (never /root),
and root must never leave the files it created owned by root -- but the repair
must never raise, since a root-owned file beats losing the write.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from corecycler.config import paths


class TestUserHome:
    def test_non_root_uses_invoker_home(self):
        with patch("os.geteuid", return_value=1000), patch("pathlib.Path.home", return_value=Path("/home/inv")):
            assert paths.user_home() == Path("/home/inv")

    def test_root_with_sudo_user_resolves_invoker(self, monkeypatch):
        monkeypatch.setenv("SUDO_USER", "alice")
        fake = type("E", (), {"pw_dir": "/home/alice"})()
        with patch("os.geteuid", return_value=0), patch("pwd.getpwnam", return_value=fake):
            assert paths.user_home() == Path("/home/alice")

    def test_root_sudo_user_root_falls_back(self, monkeypatch):
        monkeypatch.setenv("SUDO_USER", "root")
        with patch("os.geteuid", return_value=0), patch("pathlib.Path.home", return_value=Path("/home/inv")):
            assert paths.user_home() == Path("/home/inv")

    def test_root_no_sudo_user_falls_back(self, monkeypatch):
        monkeypatch.delenv("SUDO_USER", raising=False)
        with patch("os.geteuid", return_value=0), patch("pathlib.Path.home", return_value=Path("/home/inv")):
            assert paths.user_home() == Path("/home/inv")

    def test_root_stale_sudo_user_falls_back(self, monkeypatch):
        monkeypatch.setenv("SUDO_USER", "ghost")
        with (
            patch("os.geteuid", return_value=0),
            patch("pwd.getpwnam", side_effect=KeyError),
            patch("pathlib.Path.home", return_value=Path("/home/inv")),
        ):
            assert paths.user_home() == Path("/home/inv")


class TestFixSudoOwnership:
    def test_non_root_is_noop(self):
        with patch("os.geteuid", return_value=1000), patch("os.chown") as chown:
            paths.fix_sudo_ownership(Path("/tmp/x"))
        chown.assert_not_called()

    def test_root_hands_over_only_its_own_plain_files_in_the_users_folder(self, tmp_path, monkeypatch):
        me = os.getuid()
        monkeypatch.setenv("SUDO_UID", str(me))
        monkeypatch.setenv("SUDO_GID", "1000")
        monkeypatch.setattr(paths, "ROOT_UID", me)  # the files made here stand in for root's
        f, folder, link, twin = (tmp_path / n for n in ("db", "dir", "link", "twin"))
        f.write_text("x")
        folder.mkdir()
        link.symlink_to("/etc/hostname")
        twin.write_text("x")
        os.link(twin, tmp_path / "twin2")
        with patch("os.geteuid", return_value=0), patch("os.chown") as chown:
            paths.fix_sudo_ownership(f, folder, link, twin, Path("/etc/hostname"), tmp_path / "gone" / "x")
        assert [c.args for c in chown.call_args_list] == [("db", me, 1000), ("dir", me, 1000)]
        assert all(c.kwargs["follow_symlinks"] is False for c in chown.call_args_list)

    def test_non_digit_uid_is_noop(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SUDO_UID", "notnum")
        monkeypatch.setenv("SUDO_GID", "1000")
        f = tmp_path / "db"
        f.write_text("x")
        with patch("os.geteuid", return_value=0), patch("os.chown") as chown:
            paths.fix_sudo_ownership(f)
        chown.assert_not_called()

    def test_missing_path_not_chowned(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SUDO_UID", "1000")
        monkeypatch.setenv("SUDO_GID", "1000")
        with patch("os.geteuid", return_value=0), patch("os.chown") as chown:
            paths.fix_sudo_ownership(tmp_path / "nope")
        chown.assert_not_called()

    def test_chown_oserror_is_swallowed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SUDO_UID", "1000")
        monkeypatch.setenv("SUDO_GID", "1000")
        f = tmp_path / "db"
        f.write_text("x")
        with patch("os.geteuid", return_value=0), patch("os.chown", side_effect=OSError):
            paths.fix_sudo_ownership(f)


class TestOwnerFromEnvironment:
    def test_root_service_uses_the_named_users_home(self, monkeypatch):
        from unittest.mock import patch

        from corecycler.config import paths

        monkeypatch.delenv("SUDO_USER", raising=False)
        monkeypatch.setenv(paths.OWNER_ENV, "alice")
        entry = type("E", (), {"pw_dir": "/home/alice", "pw_uid": 1001, "pw_gid": 1002})()
        with patch("os.geteuid", return_value=0), patch("pwd.getpwnam", return_value=entry):
            assert paths.user_home().as_posix() == "/home/alice"
            assert paths.invoking_uid() == 1001

    def test_sudo_user_wins_over_the_service_owner(self, monkeypatch):
        from unittest.mock import patch

        from corecycler.config import paths

        monkeypatch.setenv("SUDO_USER", "bob")
        monkeypatch.setenv(paths.OWNER_ENV, "alice")
        entry = type("E", (), {"pw_dir": "/home/bob"})()
        with patch("os.geteuid", return_value=0), patch("pwd.getpwnam", return_value=entry) as getpw:
            assert paths.user_home().as_posix() == "/home/bob"
        getpw.assert_called_with("bob")

    def test_ownership_repair_uses_the_service_owner(self, tmp_path, monkeypatch):
        from unittest.mock import patch

        from corecycler.config import paths

        for var in ("SUDO_USER", "SUDO_UID", "SUDO_GID"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv(paths.OWNER_ENV, "alice")
        f = tmp_path / "x"
        f.write_text("")
        monkeypatch.setattr(paths, "ROOT_UID", os.getuid())
        entry = type("E", (), {"pw_dir": "/home/alice", "pw_uid": os.getuid(), "pw_gid": 1002})()
        with (
            patch("os.geteuid", return_value=0),
            patch("pwd.getpwnam", return_value=entry),
            patch("os.chown") as chown,
        ):
            paths.fix_sudo_ownership(f)
        assert chown.call_args.args == ("x", os.getuid(), 1002)


class TestAsUser:
    def test_a_normal_run_changes_nothing(self):
        with patch.object(paths, "_set_fs_ids") as ids, paths.as_user():
            pass
        ids.assert_not_called()

    def test_root_takes_the_users_rights_and_gives_them_back(self, monkeypatch):
        monkeypatch.setenv("SUDO_UID", "1000")
        monkeypatch.setenv("SUDO_GID", "1001")
        with (
            patch("os.geteuid", return_value=0),
            patch.object(paths, "_set_fs_ids", return_value=(0, 0)) as ids,
            patch.object(paths, "_set_groups") as groups,
            pytest.raises(OSError, match="inside"),
            paths.as_user(),
        ):
            raise OSError("inside")
        assert [c.args for c in ids.call_args_list] == [(1000, 1001), (0, 0)]
        assert [c.args for c in groups.call_args_list] == [([1001],), (os.getgroups(),)]

    def test_rights_that_cannot_be_taken_stop_the_write(self):
        before = os.getuid(), os.getgid()
        with pytest.raises(PermissionError):  # a normal user cannot become another one
            paths._set_fs_ids(before[0] + 1, before[1])
        assert paths._set_fs_ids(*before) == before
        with pytest.raises(PermissionError):
            paths._set_groups([before[1]])

    def test_a_failed_write_leaves_no_temp_file(self, tmp_path):
        (tmp_path / "x").mkdir()
        with pytest.raises(OSError):
            paths.atomic_write(tmp_path / "x", "text")
        assert [p.name for p in tmp_path.iterdir()] == ["x"]


# Runs as root of its own user namespace: real kernel permission checks, no admin rights.
AS_ROOT = """
import logging, os, shutil, sys, tempfile
from pathlib import Path
from corecycler.config import paths
import corecycler.main as main
from corecycler.engine.backends.base import StressConfig
from corecycler.engine.backends.mprime import MprimeBackend
from corecycler.history import export
from corecycler.history.db import HistoryDB

base = Path(tempfile.mkdtemp(prefix="zenwatt-test-", dir="/tmp"))
base.chmod(0o755)
try:
    system, home = base / "etc", base / "home"
    system.mkdir()
    system.chmod(0o775)  # root's group may write here too: it must not help the user
    (system / "secret").write_text("root's")
    data = home / ".local" / "share" / "corecycler"
    (data / "logs").mkdir(parents=True)
    for p in (home, home / ".local", home / ".local/share", data, data / "logs"):
        os.chown(p, 1000, 1000)
    os.environ.update(SUDO_UID="1000", SUDO_GID="1000")
    paths.user_home = lambda: home

    def plant(link, target):
        link.symlink_to(target)
        os.lchown(link, 1000, 1000)

    plant(data / "logs" / "corecycler.log", system / "from-log")
    plant(data / "linked", system)
    plant(data / "state.json", system / "secret")
    plant(data / "h.db", system / "from-db")
    core = data / "work" / "core_0"
    core.mkdir(parents=True)
    for p in (core.parent, core):
        os.chown(p, 1000, 1000)
    plant(core / "prime.txt", system / "secret")
    plant(core / "local.txt", system / "from-tool")
    plant(data / "run.csv", system / "secret")
    main.setup_logging()
    for attempt in (
        lambda: paths.atomic_write(data / "linked" / "from-write", "x"),
        lambda: HistoryDB(data / "h.db").close(),
        lambda: paths.fix_sudo_ownership(data / "state.json", data / "linked" / "secret"),
    ):
        try:
            attempt()
        except Exception:
            pass
    assert sorted(p.name for p in system.iterdir()) == ["secret"], list(system.iterdir())
    assert (system / "secret").stat().st_uid == 0
    try:
        export._write(data / "run.csv", "x")
    except OSError:
        pass
    with paths.as_user():
        MprimeBackend().prepare(core, StressConfig())
    assert (core / "prime.txt").stat().st_uid == 1000 and not (core / "prime.txt").is_symlink()
    assert sorted(p.name for p in system.iterdir()) == ["secret"], list(system.iterdir())
    assert (system / "secret").read_text() == "root's"

    # What a database writes later: its log and journal files are made at the first change.
    from corecycler.power import boot_profile, zenwatt_profile
    from corecycler.service import acquire_app_lock
    from corecycler.vendor.corex.app.recorder import Recorder

    for name in ("wal", "journal"):
        first, second = data / f"h-{name}.db", data / f"r-{name}.db"
        HistoryDB(first).close()
        plant(data / f"{first.name}-{name}", system / f"from-{name}")
        Recorder(second).close()
        plant(data / f"{second.name}-{name}", system / f"from-recorder-{name}")
        for attempt in (
            lambda: HistoryDB(first)._HistoryDB__conn.execute("CREATE TABLE IF NOT EXISTS x (a)"),
            lambda: Recorder(second).db.execute("CREATE TABLE y (a)"),
        ):
            try:
                attempt()
            except Exception:
                pass
        assert sorted(p.name for p in system.iterdir()) == ["secret"], list(system.iterdir())

    # Folders, the instance lock, the boot guard and an exported profile.
    profile = data / "p.toml"
    profile.write_text("x")
    os.chown(profile, 1000, 1000)
    boot_profile.GUARD = data / "linked" / "guard.json"
    plant(data / "guard2.json", system / "secret")
    plant(data / ".guard2.json.tmp", system / "from-guard")
    for attempt in (
        lambda: paths.mkdir_for_user(data / "linked" / "folder" / "deeper"),
        lambda: paths.ensure_work_dir(str(data / "linked" / "work")),
        lambda: boot_profile._arm(),
        lambda: zenwatt_profile.export_bundle(profile, data / "linked" / "out.zip", overwrite=True),
    ):
        try:
            attempt()
        except OSError:
            pass
        assert sorted(p.name for p in system.iterdir()) == ["secret"], list(system.iterdir())
    boot_profile.GUARD = data / "guard2.json"
    boot_profile._arm()
    assert sorted(p.name for p in system.iterdir()) == ["secret"], list(system.iterdir())
    assert (system / "secret").read_text() == "root's" and (data / "guard2.json").stat().st_uid == 1000
    lock = acquire_app_lock()
    assert lock is not None and (data / "corecycler.lock").stat().st_uid == 1000
    lock.unlock()
    paths.mkdir_for_user(home / "a" / "b")
    assert (home / "a").stat().st_uid == (home / "a" / "b").stat().st_uid == 1000
    paths.mkdir_for_user(base / "outside" / "b")  # a folder root chose elsewhere is still made
    assert (base / "outside" / "b").is_dir()

    # Normal use still works, also over files an older run left to root.
    (data / "old").mkdir()
    (data / "old" / "caps.json").write_text("{}")
    paths.atomic_write(data / "old" / "caps.json", "new")
    assert (data / "old" / "caps.json").read_text() == "new"
    db = HistoryDB(data / "history" / "real.db")
    assert (data / "history" / "real.db-wal").stat().st_uid == 1000
    db.close()
    for p in (data / "old", data / "old/caps.json", data / "history", data / "history/real.db"):
        assert p.stat().st_uid == 1000, p
    (system / "root-only").write_text("x")  # root has its own rights back
    print("HELD")
finally:
    shutil.rmtree(base)
"""


def test_root_never_writes_where_the_user_could_not():
    ns = ["unshare", "--map-root-user", "--map-auto"]
    if not shutil.which("unshare") or subprocess.run([*ns, "true"], capture_output=True).returncode != 0:
        pytest.skip("no user namespaces here")
    env = {**os.environ, "PYTHONPATH": str(Path(paths.__file__).parents[2]), "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run([*ns, sys.executable, "-c", AS_ROOT], capture_output=True, text=True, timeout=60, env=env)
    assert "HELD" in r.stdout, r.stderr
