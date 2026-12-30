"""The update checker on temporary git repositories: no network, no password, nothing installed."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
from pathlib import Path

import pytest

from corecycler import updates
from corecycler.updates import Copy, Kind, State

INSTALL = """#!/bin/bash
CARD_VERSION="{card}"
ZENSMU_VERSION="0.13.18"
MPRIME_SHA="{prime}"
SMU_REF="${{RYZEN_SMU_REF:-aaaa}}"
here="$(dirname "$0")"
echo "$1 $(cat "$here/app.txt")" >> "$here/../ran"
[ "$1" != card-check ] || exit 0
! grep -q "no set-up" "$here/app.txt" || {{ echo "error: pip failed." >&2; exit 1; }}
"""
PYTHON = """#!/bin/bash
app="$(dirname "$0")/../../app.txt"
case "$*" in
"-m pip"*) exit 0 ;;
*corecycler.start_check*) ! grep -q "no start" "$app" || { echo "ImportError: gone" >&2; exit 1; } ;;
*) exec python3 "$@" ;;
esac
"""


def git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, text=True).stdout.strip()


class World:
    """ZenWatt's repository as *upstream*, and a clone of it at 0.2.0 that install.sh has set up."""

    def __init__(self, tmp: Path, monkeypatch):
        self.tmp, self.upstream, self.root = tmp, tmp / "upstream", tmp / "copy"
        self.home, self.bin, self.steps, self.versions = tmp / "home", tmp / "bin", [], {}
        for d in (self.upstream, self.home, self.bin):
            d.mkdir()
        (tmp / "gitconfig").write_text("[user]\nname = t\nemail = t@example.invalid\n[init]\ndefaultBranch = main\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp / "gitconfig"))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("PATH", f"{self.bin}:{os.environ['PATH']}")
        monkeypatch.setattr(updates, "ORIGIN", re.compile(re.escape(str(self.upstream))))
        monkeypatch.setattr(updates, "FIXED", ())
        monkeypatch.setattr(updates, "published", self.finished)
        monkeypatch.setattr(updates.os, "geteuid", lambda: 1000)
        self.packages()
        for name in ("pkexec", "apt-get"):
            self.tool(name, "exit 9")
        git(self.upstream, "init", "--quiet")
        (self.upstream / ".gitignore").write_text(".venv/\nmine.txt\n")
        self.release("0.2.0")
        git(tmp, "clone", "--quiet", str(self.upstream), str(self.root))
        venv = self.root / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").touch()
        (venv / "bin/python").write_text(PYTHON)
        (venv / "bin/python").chmod(0o755)
        self.old = self.head()

    def tool(self, name: str, body: str) -> None:
        (self.bin / name).write_text(f"#!/bin/bash\n{body}\n")
        (self.bin / name).chmod(0o755)

    def packages(self, **versions: str) -> None:
        """The system packages that are installed."""
        self.versions |= versions
        cases = "".join(f'{n}) echo "install ok installed|{v}" ;;\n' for n, v in self.versions.items())
        self.tool("dpkg-query", f'case "${{!#}}" in\n{cases}*) exit 1 ;;\nesac')
        self.tool("dpkg", '[ "$2" != "$4" ] && [ "$(printf "%s\\n" "$2" "$4" | sort -V | head -n 1)" = "$2" ]')

    def release(self, version: str, app: str = "fine", card: str = "0.10.2", prime: str = "a1", **files: str) -> None:
        for name, text in {"app.txt": f"{version} {app}\n", **files}.items():
            (self.upstream / name).write_text(text)
        (self.upstream / "install.sh").write_text(INSTALL.format(card=card, prime=prime))
        git(self.upstream, "add", "--force", ".")
        git(self.upstream, "commit", "--quiet", "-m", version)
        git(self.upstream, "tag", f"v{version}")

    def finished(self) -> list:
        """What GitHub lists as finished releases."""
        return list(filter(None, map(updates.parse, git(self.upstream, "tag").split())))

    def head(self) -> str:
        return git(self.root, "rev-parse", "HEAD")

    def copy(self) -> Copy:
        return updates.this_copy(self.root / "src/corecycler/updates.py")

    def run_step(self, step: str, _timeout: int, script: bytes) -> None:
        self.steps.append(step)
        self.packages(lact=updates.pins(script.decode())["CARD_VERSION"])

    def check(self, *found: str) -> updates.Status:
        return updates.check(self.copy(), lambda: [updates.parse(f"v{v}") for v in found])

    def update(self, version: str = "0.2.1", run_step=None, **how) -> updates.Status:
        return updates.update(self.copy(), version, run_step or self.run_step, **how)

    def untouched(self) -> bool:
        return self.head() == self.old and not self.steps and not (self.tmp / "ran").exists()


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


# --- what GitHub says ----------------------------------------------------------------


def _answer(*releases) -> object:
    said = [{"tag_name": t, "draft": d, "prerelease": p} for t, d, p in releases]
    return lambda _request, timeout: io.BytesIO(json.dumps(said).encode())


def test_only_finished_releases_of_the_linux_app_count():
    found = updates.published(
        _answer(
            ("v0.2.0", False, False),
            ("v0.2.1", False, True),
            ("v0.2.2", True, False),
            ("v0.2.3-rc1", False, False),
            ("windows-v0.3.0", False, False),
            ("fork-v1", False, False),
        )
    )
    assert found == [(0, 2, 0)]


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (urllib.error.HTTPError("u", 403, "no", None, None), "too many checks"),
        (urllib.error.HTTPError("u", 500, "no", None, None), "error 500"),
        (urllib.error.URLError("no route"), "could not be reached: no route"),
        (TimeoutError("timed out"), "could not be reached: timed out"),
        (None, "could not be understood"),
    ],
)
def test_a_check_that_fails_says_why(error, said):
    def opener(_request, timeout):
        if error is not None:
            raise error
        return io.BytesIO(b'{"message": "hello"}')

    status = updates.check(Copy(Kind.PACKAGE, Path("/"), (0, 2, 0)), lambda: updates.published(opener))
    assert status.state is State.FAILED and said in status.text


# --- the states after a check --------------------------------------------------------


def test_no_release_and_current(world):
    assert world.check().state is State.NO_RELEASE
    status = world.check("0.1.0", "0.2.0")
    assert status.state is State.CURRENT and "0.2.0" in status.text and world.untouched()


def test_a_patch_can_be_installed_and_a_larger_one_is_only_announced(world):
    status = world.check("0.2.0", "0.2.1", "0.2.3", "0.3.0")
    assert (status.state, status.version) == (State.PATCH, "0.2.3") and "0.3.0" in status.text
    for larger in ("0.3.0", "1.0.0"):
        status = world.check("0.2.0", larger)
        assert (status.state, status.version) == (State.ANNOUNCE, larger) and "larger" in status.text
    assert world.untouched()


@pytest.mark.parametrize(
    ("kind", "said"), [(Kind.PACKAGE, ".deb"), (Kind.NIX, "flake"), (Kind.OTHER, "not installed with git")]
)
def test_other_kinds_of_install_only_get_a_link(kind, said):
    for version in ((0, 2, 0), None):
        copy = Copy(kind, Path("/nowhere"), version)
        status = updates.check(copy, lambda: [(0, 2, 1)])
        assert (status.state, status.version) == (State.ANNOUNCE, "0.2.1") and said in status.text
        assert updates.update(copy, "0.2.1", None).state is State.BLOCKED


def test_how_this_copy_was_installed(world, tmp_path):
    assert (world.copy().kind, world.copy().version) == (Kind.CHECKOUT, (0, 2, 0))
    world.packages(zenwatt="0.2.0")
    package = updates.this_copy(updates.PACKAGE_DIR / "corecycler/updates.py")
    assert (package.kind, package.version) == (Kind.PACKAGE, (0, 2, 0))
    assert updates.this_copy(Path("/nix/store/x/lib/corecycler/updates.py")).kind is Kind.NIX
    assert updates.this_copy(tmp_path / "zip/src/corecycler/updates.py").kind is Kind.OTHER


# --- what is refused -----------------------------------------------------------------


def _edit(w):
    (w.root / "app.txt").write_text("mine")


def _new_file(w):
    (w.root / "notes.md").write_text("mine")


def _commit(w):
    _edit(w)
    git(w.root, "commit", "--quiet", "-am", "mine")


def _branch(w):
    git(w.root, "checkout", "--quiet", "-b", "work")


def _between(w):
    _commit(w)
    git(w.root, "checkout", "--quiet", "--detach")


def _other_origin(w):
    git(w.root, "remote", "set-url", "origin", "https://example.invalid/fork.git")


def _no_venv(w):
    (w.root / ".venv").rename(w.tmp / "venv")


def _other_launcher(w):
    (w.home / ".local/bin").mkdir(parents=True)
    (w.home / ".local/bin/zenwatt").write_text("cd /somewhere/else")


def _other_python(w):
    (w.root / ".venv/bin/python").write_text("#!/bin/bash\necho 3.1\n")


REFUSED = [
    (_edit, "local changes"),
    (_new_file, "notes.md"),
    (_commit, "1 commit of its own"),
    (_branch, "on the branch work"),
    (_between, "not a released version"),
    (_other_origin, "own repository"),
    (_no_venv, "not set up with install.sh"),
    (_other_launcher, "starts another copy"),
    (_other_python, "Python was upgraded"),
]


@pytest.mark.parametrize(("change", "said"), REFUSED)
def test_a_checkout_that_is_not_as_published_is_left_alone(world, change, said):
    world.release("0.2.1")
    copy = world.copy()
    change(world)
    before = world.head(), git(world.root, "status", "--porcelain"), (world.root / "app.txt").read_text()
    status = world.check("0.2.0", "0.2.1")
    assert status.state is State.BLOCKED and said in status.text
    status = updates.update(copy, "0.2.1", world.run_step)
    assert status.state is State.BLOCKED and said in status.text and "Nothing was changed" in status.text
    assert before == (world.head(), git(world.root, "status", "--porcelain"), (world.root / "app.txt").read_text())
    assert not (world.tmp / "ran").exists() and git(world.root, "stash", "list") == ""
    assert bool(status.command) is (change is _other_python)


def test_refused_as_administrator_and_without_git(world, monkeypatch):
    monkeypatch.setattr(updates.os, "geteuid", lambda: 0)
    assert "administrator" in updates.blocker(world.root)[0]
    monkeypatch.setattr(updates.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(updates.shutil, "which", lambda _name: None)
    assert "git is not installed" in updates.blocker(world.root)[0]


def test_only_a_patch_is_ever_installed(world):
    world.release("0.3.0")
    for version in ("0.3.0", "0.2.0", "0.1.9", "main", "0.2.1-rc1"):
        assert world.update(version).state is State.BLOCKED and world.untouched()


def test_a_checkout_with_newer_work_than_the_release_stays(world):
    """main went on after 0.2.0, and 0.2.1 was made from 0.2.0: moving there would lose what main has."""
    (world.upstream / "more").write_text("x")
    git(world.upstream, "add", ".")
    git(world.upstream, "commit", "--quiet", "-m", "more")
    git(world.root, "pull", "--quiet")
    world.old = world.head()
    git(world.upstream, "checkout", "--quiet", "-b", "fixes", "v0.2.0")
    world.release("0.2.1")
    status = world.update()
    assert status.state is State.BLOCKED and "1 commit that 0.2.1 does not have" in status.text and world.untouched()


def test_an_own_tag_or_ignored_file_is_never_replaced(world):
    git(world.root, "tag", "v0.2.1")
    world.release("0.2.1", **{"mine.txt": "theirs"})
    copy = Copy(Kind.CHECKOUT, world.root, (0, 2, 0))
    status = updates.update(copy, "0.2.1", world.run_step)
    assert status.state is State.KEPT and git(world.root, "rev-parse", "v0.2.1") == world.old and world.untouched()
    git(world.root, "tag", "-d", "v0.2.1")
    for detached in (False, True):
        if detached:
            git(world.root, "checkout", "--quiet", "v0.2.0")
        (world.root / "mine.txt").write_text("my own")  # git ignores it, and the release has a file of that name
        status = world.update()
        assert status.state is State.KEPT and "nothing was changed" in status.text and world.untouched(), status
        assert (world.root / "mine.txt").read_text() == "my own"


def test_a_release_that_cannot_be_fetched_changes_nothing(world, monkeypatch):
    monkeypatch.setattr(updates, "published", lambda: [(0, 2, 7)])
    status = world.update("0.2.7")
    assert status.state is State.KEPT and "nothing was changed: git: " in status.text and world.untouched()


# --- updating and going back ---------------------------------------------------------


@pytest.mark.parametrize("detached", [False, True])
def test_an_update_moves_the_checkout_and_sets_it_up(world, detached):
    if detached:
        git(world.root, "checkout", "--quiet", "v0.2.0")
    world.release("0.2.1")
    world.release("0.2.2")
    said = []
    status = updates.update(world.copy(), "0.2.1", world.run_step, said.append)
    assert status.state is State.UPDATED and "0.2.1 is installed" in status.text and "open it again" in status.text
    assert world.head() == git(world.upstream, "rev-parse", "v0.2.1") and not world.steps
    assert (git(world.root, "branch", "--show-current") == "") is detached
    assert (world.tmp / "ran").read_text() == "app 0.2.1 fine\n" and len(said) == 3
    assert world.copy().version == (0, 2, 1)


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize(("fault", "said"), [("no set-up", "pip failed"), ("no start", "ImportError: gone")])
def test_an_update_that_does_not_work_is_taken_back(world, detached, fault, said):
    if detached:
        git(world.root, "checkout", "--quiet", "v0.2.0")
    world.release("0.2.1", fault, card="0.10.3")
    world.packages(lact="0.10.2")
    status = world.update()
    assert status.state is State.KEPT and said in status.text and "previous version is back" in status.text
    assert world.head() == world.old and "0.2.0" in (world.root / "app.txt").read_text()
    assert git(world.root, "branch", "--show-current") == ("" if detached else "main")
    assert git(world.root, "status", "--porcelain") == "" and not world.steps
    assert (world.tmp / "ran").read_text().splitlines()[-1] == "app 0.2.0 fine"


def test_going_back_never_drops_what_the_user_did_meanwhile(world, monkeypatch):
    world.release("0.2.1", "no start")
    check, theirs = updates._start_check, []

    def meanwhile(root):
        if not theirs:
            theirs.append((root / "own.txt").write_text("mine"))
            git(root, "add", "own.txt")
            git(root, "commit", "--quiet", "-m", "mine")
        check(root)

    monkeypatch.setattr(updates, "_start_check", meanwhile)
    status = world.update()
    assert status.state is State.BROKEN and "changed by something else" in status.text and status.command
    assert (world.root / "own.txt").read_text() == "mine" and git(world.root, "log", "-1", "--format=%s") == "mine"


def test_going_back_stops_at_a_file_that_was_edited_meanwhile(world, monkeypatch):
    world.release("0.2.1")

    def meanwhile(root):
        (root / "app.txt").write_text("mine")
        raise updates.UpdateError("its start-up check failed: x")

    monkeypatch.setattr(updates, "_start_check", meanwhile)
    status = world.update()
    assert status.state is State.BROKEN and "Going back to 0.2.0 failed" in status.text
    assert (world.root / "app.txt").read_text() == "mine"


def test_a_previous_version_that_does_not_start_either_is_told(world, monkeypatch):
    world.release("0.2.1", "no start")

    def fails(_root):
        raise updates.UpdateError("its start-up check failed: x")

    monkeypatch.setattr(updates, "_start_check", fails)
    status = world.update()
    assert status.state is State.BROKEN and "files of 0.2.0 are back" in status.text
    assert "install.sh app" in status.command
    assert world.head() == world.old


def test_a_move_that_git_did_not_finish_is_told(world, monkeypatch):
    world.release("0.2.1")
    real = updates._git

    def full_disk(root, *args, **kw):
        if args[0] == "merge":
            (root / "app.txt").write_text("half")
            raise updates.UpdateError("git: error: no space left")
        return real(root, *args, **kw)

    monkeypatch.setattr(updates, "_git", full_disk)
    status = world.update()
    assert status.state is State.BROKEN and "halfway" in status.text and status.command.endswith(" status")


# --- the tools -----------------------------------------------------------------------


def test_an_update_brings_only_the_tools_that_are_there_and_older(world):
    world.packages(lact="0.10.2", zensmu="0.14.0")
    world.release("0.2.1", card="0.10.3")
    status = world.update()
    assert status.state is State.UPDATED and "LACT is now 0.10.3" in status.text and "ZenSMU" not in status.text
    assert world.steps == ["card-update"]


def test_a_tool_that_fails_does_not_take_zenwatt_back(world):
    world.packages(lact="0.10.2")
    world.release("0.2.1", card="0.10.3")

    def refused(*_args):
        raise RuntimeError("Request dismissed")

    status = world.update(run_step=refused)
    assert status.state is State.UPDATED
    assert "LACT was not updated: Request dismissed. Its version is 0.10.2" in status.text
    status = world.update("0.2.1", refused)
    assert status.state is State.BLOCKED  # it is already there
    status = world.check("0.2.1")
    assert status.state is State.TOOLS and "LACT 0.10.2 can be updated to 0.10.3" in status.text
    assert updates.update_tools(world.copy(), refused).state is State.TOOLS
    assert updates.update_tools(world.copy(), lambda *_a: None).state is State.TOOLS  # it did nothing
    done = updates.update_tools(world.copy(), world.run_step)
    assert done.state is State.CURRENT and "LACT is now 0.10.3" in done.text


def test_an_installer_that_is_not_the_one_of_a_release_is_not_run_as_root(world):
    world.packages(lact="0.10.1")
    assert world.check("0.2.0").state is State.TOOLS
    (world.root / "install.sh").write_text(INSTALL.format(card="0.10.9", prime="x"))
    assert world.check("0.2.0").state is State.CURRENT
    assert updates.update_tools(world.copy(), world.run_step).state is State.FAILED and not world.steps


def test_without_pkexec_a_tool_is_only_reported(world, monkeypatch):
    world.packages(lact="0.10.1")
    which = updates.shutil.which
    monkeypatch.setattr(updates.shutil, "which", lambda n: None if n == "pkexec" else which(n))
    assert world.check("0.2.0").state is State.CURRENT
    assert updates.tools_behind(world.root)[0][3] == "pkexec is missing"


def test_what_cannot_be_replaced_in_place_is_only_reported(world, monkeypatch):
    fixed = (("MPRIME_SHA", "Prime95", world.home, "it stays"), ("SMU_REF", "ryzen_smu", world.home, "in use"))
    monkeypatch.setattr(updates, "FIXED", fixed)
    world.release("0.2.1", prime="b2")
    status = world.update()
    assert "Prime95 stays as it is" in status.text and "ryzen_smu" not in status.text and not world.steps


def test_the_versions_in_the_real_installer_are_found():
    found = updates.pins((Path(__file__).parents[1] / "install.sh").read_text())
    names = [t.pin for t in updates.TOOLS] + [f[0] for f in updates.FIXED]
    assert all(found.get(name) for name in names), found


# --- an update that was cut off --------------------------------------------------------


class Killed(BaseException):
    """ZenWatt ends here, without a chance to tidy up."""


def _cut_off(world, monkeypatch, at: str) -> None:
    """An update to 0.2.1 that is killed when it reaches *at*."""
    world.release("0.2.1", **{"new.txt": "of 0.2.1\n" * 50})

    def killed(*_args):
        raise Killed

    real = getattr(updates, at)
    monkeypatch.setattr(updates, at, killed)
    with pytest.raises(Killed):
        world.update()
    monkeypatch.setattr(updates, at, real)
    assert updates.interrupted(world.root)


def _half_moved(world, monkeypatch) -> None:
    """Killed while git was writing files: HEAD is still the old one, one file is new and one is half written."""
    _cut_off(world, monkeypatch, "_set_up")
    git(world.root, "reset", "--quiet", "--hard", world.old)
    note = updates._read_note(world.root)
    updates._write_note(world.root, updates.replace(note, stage="move"))
    (world.root / "app.txt").write_text("0.2.1 fine\n")
    (world.root / "new.txt").write_text("of 0.2.1\nof 0.")


@pytest.mark.parametrize("then", ["finish", "undo"])
def test_an_update_cut_off_before_its_set_up_is_not_called_current(world, monkeypatch, then):
    _cut_off(world, monkeypatch, "_set_up")
    status = world.check("0.2.1")  # as the next start sees it
    assert status.state is State.UNFINISHED and "cut off" in status.text and "0.2.1" in status.text
    assert world.update("0.2.2").state is State.UNFINISHED  # no other update on top of it
    if then == "finish":
        status = updates.finish(world.copy(), world.run_step)
        assert status.state is State.UPDATED and world.head() != world.old
    else:
        status = updates.undo(world.copy())
        assert status.state is State.BACK and world.head() == world.old and "Quit" in status.text
    assert (world.tmp / "ran").read_text().startswith("app 0.2." + ("1" if then == "finish" else "0"))
    assert not updates.interrupted(world.root) and git(world.root, "status", "--porcelain") == ""
    assert world.check("0.2.0").state is State.CURRENT


@pytest.mark.parametrize("starts", [True, False])
def test_an_update_cut_off_in_its_start_check_is_checked_again(world, monkeypatch, starts):
    _cut_off(world, monkeypatch, "_start_check")
    if not starts:
        (world.root / ".venv/bin/python").write_text("#!/bin/bash\necho 'ImportError: gone' >&2\nexit 1\n")
    status = world.check("0.2.1")
    if starts:
        assert status.state is State.CURRENT and not updates.interrupted(world.root)
    else:
        assert status.state is State.HALF and "ImportError: gone" in status.text


def test_an_update_cut_off_before_git_began_leaves_nothing(world, monkeypatch):
    world.release("0.2.1")
    updates._write_note(world.root, updates.Note("move", "0.2.0", "0.2.1", world.old, world.old, "main"))
    assert world.check("0.2.0").state is State.CURRENT and not updates.interrupted(world.root) and world.untouched()


def test_files_half_moved_by_git_are_named_and_put_back(world, monkeypatch):
    _half_moved(world, monkeypatch)
    status = world.check("0.2.0", "0.2.1")
    assert status.state is State.HALF and "None of them is yours" in status.text
    assert "local changes" not in status.text and (world.root / "new.txt").exists()  # looking changes nothing
    status = updates.undo(world.copy())
    assert status.state is State.BACK and world.head() == world.old, status
    assert git(world.root, "status", "--porcelain") == "" and not (world.root / "new.txt").exists()
    assert (world.root / "app.txt").read_text() == "0.2.0 fine\n"
    assert not list((world.root / ".git").glob("zenwatt-aside-*")) and not updates.interrupted(world.root)


@pytest.mark.parametrize("change", ["edited", "new file", "staged"])
def test_what_may_be_the_users_is_never_put_back(world, monkeypatch, change):
    _half_moved(world, monkeypatch)
    name = "new.txt" if change == "edited" else "app.txt" if change == "staged" else "notes.md"
    (world.root / name).write_text("mine")
    if change == "staged":
        git(world.root, "add", name)
        (world.root / name).unlink()
    before = git(world.root, "status", "--porcelain")
    for status in (world.check("0.2.1"), updates.undo(world.copy()), updates.finish(world.copy(), world.run_step)):
        assert status.state is State.BROKEN and name in status.text and "may be yours" in status.text
        assert status.command.endswith(" status")
    assert git(world.root, "status", "--porcelain") == before
    assert change == "staged" or (world.root / name).read_text() == "mine"


def test_a_change_after_the_move_is_not_taken_for_gits_work(world, monkeypatch):
    """The user shortened a file once git was done: git has every byte that is left, yet it is the user's work."""
    _cut_off(world, monkeypatch, "_set_up")
    (world.root / "new.txt").write_text("of 0.2.1\n")
    status = updates.undo(world.copy())
    assert status.state is State.BROKEN and (world.root / "new.txt").read_text() == "of 0.2.1\n"


def test_a_lock_that_git_left_is_named_with_a_command_that_only_moves_it(world, monkeypatch):
    _half_moved(world, monkeypatch)
    lock = world.root / ".git/index.lock"
    lock.write_text("half an index")
    status = world.check("0.2.1")
    assert status.state is State.BROKEN and str(lock) in status.text and "no other git" in status.text
    assert updates.undo(world.copy()).state is State.BROKEN and lock.exists()
    subprocess.run(["bash", "-c", status.command], check=True)
    assert not lock.exists() and (world.root / ".git/index.lock.old1").read_text() == "half an index"
    assert world.check("0.2.1").state is State.HALF


def test_a_set_up_that_outlived_zenwatt_is_waited_for(world, monkeypatch):
    _cut_off(world, monkeypatch, "_set_up")
    with updates._alone(world.root):
        left = subprocess.Popen(["sleep", "30"], pass_fds=updates._held)
    try:
        for status in (world.check("0.2.1"), updates.undo(world.copy())):
            assert status.state is State.FAILED and "still being set up" in status.text
    finally:
        left.kill()
        left.wait()
    assert world.check("0.2.1").state is State.UNFINISHED


def test_a_broken_update_stays_broken_until_it_starts(world, monkeypatch):
    world.release("0.2.1", "no start")
    python = world.root / ".venv/bin/python"
    python.write_text(PYTHON.replace('! grep -q "no start" "$app" ||', "false ||"))
    status = world.update()
    assert status.state is State.BROKEN and status.command
    for _ in range(2):  # the daily check, and the next start
        assert world.check("0.2.0", "0.2.1") == status
    python.write_text(PYTHON)  # what the command repaired
    assert world.check("0.2.0").state is State.CURRENT and not updates.interrupted(world.root)


def test_a_damaged_note_is_told_only_when_zenwatt_does_not_start(world):
    (world.root / ".git" / updates.NOTE).write_text('{"stage": "setup", "old": "--upload-pack=x"')
    python = world.root / ".venv/bin/python"
    python.write_text("#!/bin/bash\nexit 1\n")
    status = world.check("0.2.0")
    assert status.state is State.BROKEN and "damaged" in status.text and status.command
    python.write_text(PYTHON)
    assert world.check("0.2.0").state is State.CURRENT


# --- which release, and when -------------------------------------------------------------


@pytest.mark.parametrize("detached", [False, True])
def test_a_release_that_is_not_on_main_is_refused(world, detached):
    if detached:
        git(world.root, "checkout", "--quiet", "v0.2.0")
    git(world.upstream, "checkout", "--quiet", "-b", "side")
    world.release("0.2.1")
    git(world.upstream, "checkout", "--quiet", "main")
    status = world.update()
    assert status.state is State.BLOCKED and "not part of the branch main" in status.text and world.untouched()


def test_a_release_that_was_withdrawn_since_the_check_is_refused(world, monkeypatch):
    world.release("0.2.1")
    monkeypatch.setattr(updates, "published", lambda: [(0, 2, 0)])
    status = world.update()
    assert status.state is State.BLOCKED and "not a finished release" in status.text and world.untouched()


def test_a_test_that_began_meanwhile_stops_the_update_before_files_move(world):
    world.release("0.2.1")
    status = updates.update(world.copy(), "0.2.1", world.run_step, busy=lambda: True)
    assert status.state is State.PATCH and "test or tuning runs" in status.text and world.untouched()
    assert not updates.interrupted(world.root)


def test_a_test_that_began_meanwhile_stops_each_step_as_root(world):
    world.packages(lact="0.10.1")
    status = updates.update_tools(world.copy(), world.run_step, busy=lambda: True)
    assert status.state is State.TOOLS and "test or tuning runs" in status.text and not world.steps


def test_root_gets_the_installer_out_of_the_release(world):
    world.packages(lact="0.10.2")
    world.release("0.2.1", card="0.10.3")
    got = []

    def run_step(_step, _timeout, script):
        got.append(script)

    world.update(run_step=run_step)
    assert got == [(world.upstream / "install.sh").read_bytes()]
    assert updates.release_script(world.root) == got[0]
    (world.root / "install.sh").write_text("changed")
    assert updates.release_script(world.root) == got[0]


# --- programs that take too long -----------------------------------------------------------


def test_a_program_that_takes_too_long_ends_with_all_it_started(tmp_path):
    late = tmp_path / "late"
    script = f'(trap "" TERM; sleep 2; touch "{late}") >/dev/null 2>&1 & sleep 60'
    began = time.monotonic()
    with pytest.raises(updates.UpdateError, match="took longer"):
        updates._run(["/bin/bash", "-c", script], 1)
    assert time.monotonic() - began < 12
    time.sleep(2.5)
    assert not late.exists()


# --- the start-up check itself --------------------------------------------------------------


def _check_start(root: Path, home: Path, code: str = "") -> subprocess.CompletedProcess:
    home.mkdir()
    run = ["-c", code] if code else ["-m", "corecycler.start_check"]
    env = os.environ | {"PYTHONPATH": str(root / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, "-P", *run, str(root), str(home)], env=env, capture_output=True, text=True, timeout=120
    )


def test_the_window_of_this_version_is_really_built(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    monkeypatch.setenv("HOME", str(real))
    done = _check_start(Path(__file__).parents[1], tmp_path / "home")
    assert done.returncode == 0, done.stderr
    assert not list(real.iterdir()) and (tmp_path / "home/.config/corecycler/settings.json").exists()
    code = (
        "import sys, corecycler.start_check as c, corecycler.gui.main_window as m\n"
        "m.MainWindow.__init__ = lambda self: 1 / 0\n"
        "c.main(*sys.argv[1:])"
    )
    done = _check_start(Path(__file__).parents[1], tmp_path / "home2", code)
    assert done.returncode != 0 and "ZeroDivisionError" in done.stderr


def test_the_start_check_keeps_away_from_hardware_and_files(tmp_path):
    code = """
import os, socket, subprocess, sys
from corecycler.start_check import refusal
home = sys.argv[2]
sys.addaudithook(refusal(home))
def no(what):
    try:
        what()
    except OSError:
        return
    sys.exit("allowed: " + what.__code__.co_names[-1])
no(lambda: open("/dev/cpu/0/msr", "rb"))
no(lambda: open("/sys/class/dmi/id/board_name"))
no(lambda: open(sys.argv[1] + "/README.md", "a"))
no(lambda: os.rename(home, home + "2"))
no(lambda: os.remove(sys.argv[1] + "/none"))
no(lambda: subprocess.run(["true"]))
no(lambda: socket.socket(socket.AF_UNIX).connect("/run/none"))
open(home + "/mine", "w").close()
os.remove(home + "/mine")
"""
    done = _check_start(Path(__file__).parents[1], tmp_path / "home", code)
    assert done.returncode == 0, done.stderr
