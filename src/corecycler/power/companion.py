"""The programs that come with the services behind the Fans and Graphics card tabs: CoolerControl's and LACT's own
windows, and whether the user's app menu lists them.

A menu entry is hidden with a file of the same name in the user's own applications folder, which stands before the
system's one. Every such file starts with MARK; a file without it belongs to the user and is never changed or removed.
``install.sh`` runs this file too, with the system's Python, so it needs nothing outside the standard library.
"""

from __future__ import annotations

import contextlib
import os
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from corecycler.config import paths

MARK = "# ZenWatt hides this app menu entry. Delete this file to show it again."
HEADER = "[Desktop Entry]"

ABSENT, SHOWN, HIDDEN, OWN = "absent", "shown", "hidden", "own"


@dataclass(frozen=True)
class App:
    name: str
    entry: str  # file name of its menu entry


COOLERCONTROL = App("CoolerControl", "org.coolercontrol.CoolerControl.desktop")
LACT = App("LACT", "io.github.ilya_zlobintsev.LACT.desktop")
APPS = {"coolercontrol": COOLERCONTROL, "lact": LACT}


# -- the menu entry ---------------------------------------------------------
def data_home() -> Path:
    """The data folder of the user who started ZenWatt, also under sudo, where XDG_DATA_HOME may be root's."""
    home = Path(os.path.normpath(paths.user_home()))
    raw = os.environ.get("XDG_DATA_HOME", "")
    named = Path(os.path.normpath(raw)) if raw else Path()
    ours = os.geteuid() != 0 or home in named.parents
    return named if named.is_absolute() and ours else home / ".local/share"


def user_entry(app: App) -> Path:
    return data_home() / "applications" / app.entry


def _system_text(app: App) -> str:
    """The menu entry the system has for *app*, or an empty string without one that shows."""
    for folder in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"):
        path = Path(folder) / "applications" / app.entry
        if not path.is_absolute() or path == user_entry(app):
            continue
        with contextlib.suppress(OSError):
            text = path.read_text(encoding="utf-8", errors="surrogateescape")
            return text if HEADER in text.splitlines() else ""
    return ""


def _is_marked(path: Path) -> bool:
    """Only a plain file whose first line is MARK is ZenWatt's: never a link, whatever it leads to."""
    try:
        with paths.as_user():
            if not stat.S_ISREG(path.lstat().st_mode):
                return False
            with open(path, encoding="utf-8", errors="replace") as f:
                return f.readline().rstrip("\n") == MARK
    except OSError:
        return False


def entry_state(app: App) -> str:
    if not _system_text(app):
        return ABSENT
    path = user_entry(app)
    if _is_marked(path):
        return HIDDEN
    with paths.as_user():
        return OWN if os.path.lexists(path) else SHOWN


def _hidden_text(text: str) -> str:
    """The same entry, not listed. The rest stays, so that its window keeps its name and icon."""
    out, inside = [MARK], False
    for line in text.splitlines():
        if line.startswith("["):
            inside = line.strip() == HEADER
        elif inside and line.partition("=")[0].strip() == "NoDisplay":
            continue
        out.append(line)
        if line.strip() == HEADER:
            out.append("NoDisplay=true")
    return "\n".join(out) + "\n"


def hide(app: App) -> str:
    """Take *app* out of the user's app menu; returns the state after it. Raises OSError."""
    if entry_state(app) != SHOWN:
        return entry_state(app)
    path, text = user_entry(app), _hidden_text(_system_text(app))
    paths.mkdir_for_user(path.parent)
    with paths.rights_for(path):
        fd, new = tempfile.mkstemp(dir=path.parent, prefix=".zenwatt-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
                os.fchmod(f.fileno(), 0o644)
                f.write(text)
            with contextlib.suppress(FileExistsError):  # one that appeared meanwhile is the user's
                os.link(new, path)  # unlike a rename, this never replaces a file
        finally:
            os.unlink(new)  # only the temporary name made above
    return entry_state(app)


def show(app: App) -> bool:
    """Take back what hide() did; False when there is nothing of ZenWatt's to take back. Raises OSError."""
    path = user_entry(app)
    if not _is_marked(path):
        return False
    with paths.rights_for(path):
        path.unlink()
    return True


def show_all() -> list[str]:
    """Before ZenWatt goes, its hidden entries come back; returns the names of their programs."""
    return [app.name for app in APPS.values() if show(app)]


# -- what a page offers for it ----------------------------------------------
@dataclass(frozen=True)
class Offer:
    """The buttons for the program that work now; an empty text means no button."""

    open_tip: str = ""
    install: bool = False
    menu: str = ""
    menu_tip: str = ""
    menu_works: bool = False


def offer(app: App, *, installed: bool, page: str = "", opens: bool, installable: bool = False, entry: str) -> Offer:
    """*installed*: its own window can be started. *page*: what opens without that window, if anything does.
    *opens*: its service answers, so opening it shows something. *entry*: from entry_state()."""
    open_tip = ""
    if opens and installed:
        open_tip = f"Every other setting, in {app.name}'s own window"
    elif opens and page:
        open_tip = f"Every other setting, in {app.name}'s own page in your browser ({page})"
    menu, tip = {
        SHOWN: ("Hide from app menu", f"Take {app.name}'s icon out of your app menu. {app.name} stays installed"),
        HIDDEN: ("Show in app menu", f"Put {app.name}'s icon back in your app menu"),
        OWN: (
            "Hide from app menu",
            f"{user_entry(app)} is your own menu entry for {app.name}, so ZenWatt does not change it",
        ),
    }.get(entry, ("", ""))
    return Offer(open_tip, installable and not installed, menu, tip, entry in (SHOWN, HIDDEN))


def main(args: list[str]) -> int:
    """hide NAME | show NAME | show-all, for install.sh. hide fails when the entry is not hidden after it."""
    try:
        if args == ["show-all"]:
            for name in show_all():
                print(f"{name} is in your app menu again.")
        elif len(args) == 2 and args[0] in ("hide", "show") and args[1] in APPS:
            app = APPS[args[1]]
            if args[0] == "show":
                show(app)
            elif (state := hide(app)) != HIDDEN:
                if state == OWN:
                    print(f"{user_entry(app)} is your own, so it was left as it is.")
                return 1
        else:
            print("use: hide NAME, show NAME or show-all", file=sys.stderr)
            return 2
    except OSError as e:
        print(f"the app menu was not changed: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
