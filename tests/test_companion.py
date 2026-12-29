"""The app menu entries of CoolerControl and LACT, and what the pages offer for them, in a stand-in home."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from corecycler.config import paths
from corecycler.power import companion
from corecycler.power.companion import ABSENT, COOLERCONTROL, HIDDEN, LACT, OWN, SHOWN

ENTRY = """[Desktop Entry]
Name=LACT
Exec=lact gui
NoDisplay=false
Icon=lact

[Desktop Action Other]
Name=Other
NoDisplay=false
"""


@pytest.fixture
def menu(monkeypatch, tmp_path):
    """The system has LACT; returns where the user's own entry for it goes."""
    system = tmp_path / "system/applications"
    system.mkdir(parents=True)
    (system / LACT.entry).write_text(ENTRY)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_DIRS", str(system.parent))
    return tmp_path / "home/.local/share/applications" / LACT.entry


def test_hiding_goes_there_and_back(menu):
    assert companion.entry_state(LACT) == SHOWN
    assert companion.hide(LACT) == HIDDEN == companion.hide(LACT)
    lines = menu.read_text().splitlines()
    assert lines[0] == companion.MARK and lines[1:3] == ["[Desktop Entry]", "NoDisplay=true"]
    assert "Icon=lact" in lines and lines.count("NoDisplay=false") == 1  # the one of the other group
    assert menu.stat().st_mode & 0o777 == 0o644
    assert [f.name for f in menu.parent.iterdir()] == [LACT.entry]  # no temporary file left
    assert companion.show(LACT) and not menu.exists() and companion.entry_state(LACT) == SHOWN
    assert not companion.show(LACT)


@pytest.mark.parametrize("kind", ["file", "marker further down", "link", "link to a marked file", "folder"])
def test_what_the_user_made_is_never_changed(menu, tmp_path, kind):
    menu.parent.mkdir(parents=True)
    other = tmp_path / "other"
    other.write_text(companion.MARK + "\n" if "marked" in kind else "mine")
    if kind.startswith("link"):
        menu.symlink_to(other)
    elif kind == "folder":
        menu.mkdir()
    else:
        menu.write_text("mine" if kind == "file" else f"[Desktop Entry]\n{companion.MARK}\n")
    before = other.read_text(), menu.lstat().st_ino, menu.lstat().st_mtime_ns
    assert companion.entry_state(LACT) == OWN == companion.hide(LACT)
    assert not companion.show(LACT) and companion.show_all() == []
    assert (other.read_text(), menu.lstat().st_ino, menu.lstat().st_mtime_ns) == before


def test_a_file_that_appears_meanwhile_is_not_replaced(menu, monkeypatch):
    real = os.link

    def late(src, dst):
        Path(dst).write_text("mine")
        real(src, dst)

    monkeypatch.setattr(companion.os, "link", late)
    assert companion.hide(LACT) == OWN and menu.read_text() == "mine"
    assert [f.name for f in menu.parent.iterdir()] == [LACT.entry]


def test_a_program_that_is_not_in_the_menu_is_not_hidden(menu):
    assert companion.entry_state(COOLERCONTROL) == ABSENT == companion.hide(COOLERCONTROL)
    assert not menu.parent.exists()


def test_the_data_folder_of_the_user_is_used(menu, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert companion.hide(LACT) == HIDDEN
    assert (tmp_path / "data/applications" / LACT.entry).exists() and not menu.exists()
    monkeypatch.setenv("XDG_DATA_HOME", "not/absolute")
    assert companion.user_entry(LACT) == menu


def test_under_sudo_it_is_the_menu_of_the_user_and_not_of_root(menu, monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "user_home", lambda: tmp_path / "home")
    monkeypatch.setattr(companion.os, "geteuid", lambda: 0)
    monkeypatch.setenv("XDG_DATA_HOME", "/root/.local/share")
    assert companion.user_entry(LACT) == menu
    monkeypatch.setenv("XDG_DATA_HOME", f"{tmp_path / 'home'}/../other/.local/share")
    assert companion.user_entry(LACT) == menu
    monkeypatch.setenv("XDG_DATA_HOME", f"{tmp_path / 'home'}/sub/../data")
    assert companion.user_entry(LACT) == tmp_path / "home/data/applications" / LACT.entry
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "home/data"))  # sudo -E
    assert companion.user_entry(LACT) == tmp_path / "home/data/applications" / LACT.entry


def test_entry_state_checks_lexists_as_user(menu, monkeypatch):
    import contextlib

    active, checked = [False], []

    @contextlib.contextmanager
    def track_user():
        active[0] = True
        try:
            yield
        finally:
            active[0] = False

    real_lexists = os.path.lexists

    def tracked_lexists(path):
        checked.append((path, active[0]))
        return real_lexists(path)

    monkeypatch.setattr(paths, "as_user", track_user)
    monkeypatch.setattr(companion.os.path, "lexists", tracked_lexists)
    assert companion.entry_state(LACT) == SHOWN
    menu.parent.mkdir(parents=True)
    menu.write_text("mine")
    assert companion.entry_state(LACT) == OWN
    assert checked == [(menu, True), (menu, True)]


@pytest.mark.parametrize("args", [["hide", "lact"], ["show", "lact"], ["show-all"], ["hide", "coolercontrol"], ["x"]])
def test_the_installer_can_run_it_with_the_systems_python(menu, args):
    src = Path(companion.__file__).parents[2]
    argv = [sys.executable, "-B", "-P", "-S", "-m", "corecycler.power.companion", *args]
    r = subprocess.run(argv, env={**os.environ, "PYTHONPATH": str(src)}, capture_output=True, text=True, check=False)
    assert r.returncode == {"coolercontrol": 1, "x": 2}.get(args[-1], 0), r.stderr
    assert menu.exists() is (args == ["hide", "lact"])


def _offer(**state):
    known = {"installed": False, "opens": False, "entry": ABSENT, "page": "http://page"}
    return companion.offer(COOLERCONTROL, **{**known, **state})


def test_every_state_offers_only_what_works():
    assert _offer() == companion.Offer()  # no service, no app
    assert _offer(installable=True).install and not _offer(installable=True).open_tip  # the service is stopped
    web = _offer(opens=True, installable=True)
    assert web.install and "browser" in web.open_tip and "http://page" in web.open_tip and not web.menu
    assert not _offer(opens=True).install and _offer(opens=True).open_tip  # no apt: only the page
    assert not _offer(opens=True, page="").open_tip  # LACT has no page of its own
    app = _offer(opens=True, installed=True, installable=True, entry=SHOWN)
    assert not app.install and "own window" in app.open_tip and app.menu == "Hide from app menu" and app.menu_works
    hidden = _offer(installed=True, entry=HIDDEN)  # also while the service is stopped
    assert hidden.menu == "Show in app menu" and hidden.menu_works and not hidden.open_tip
    own = _offer(installed=True, entry=OWN)
    assert own.menu and not own.menu_works and "your own" in own.menu_tip
