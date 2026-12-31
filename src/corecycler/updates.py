"""Checks for a newer ZenWatt, and installs patch updates of a source checkout.

Only ``check`` and ``update`` use the network, and only when they are called. Only ``update``, ``finish``, ``undo``
and ``update_tools`` change something. None ever drops work of the user: a checkout that is not exactly what was
published is left as it is, and git moves it only in ways that stop at a file they would overwrite.

While an update is at work, a note in git's own folder says how far it is. An update that was cut off is told from
that note, not mistaken for changes of the user.

Whose release it is, is only known from GitHub: it is a finished release there, and its commit is on the main branch.
Releases are not signed, so whoever can publish in that repository can publish an update.
"""

from __future__ import annotations

import contextlib
import enum
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    Version = tuple[int, int, int]
    RunStep = Callable[[str, int, bytes], None]  # root_step.installer_step: step, timeout, the installer

PAGE = "https://github.com/MindThaApp/zenwatt/releases"
API = "https://api.github.com/repos/MindThaApp/zenwatt/releases?per_page=100"
ORIGIN = re.compile(
    r"(https://([^@/]+@)?github\.com/|(ssh://)?git@github\.com[:/])MindThaApp/zenwatt(\.git)?/?", re.IGNORECASE
)
PACKAGE_DIR = Path("/usr/lib/zenwatt")
HERE = Path(__file__).resolve().parents[2]
FETCH_S, GIT_S, SETUP_S, START_S, TOOL_S = 15, 300, 1800, 120, 1800
MAX_ANSWER = 8 * 1024 * 1024

NOTE, LOCK = "zenwatt-update.json", "zenwatt-update.lock"  # in git's own folder, where git status never looks
STOP_S = 5  # to end by itself after a time-out, which lets git take its lock away
BUSY = "a test or tuning runs now"


class State(enum.Enum):
    IDLE = "idle"  # not checked yet
    NO_RELEASE = "no release"
    FAILED = "failed"  # the check itself
    CURRENT = "current"
    PATCH = "patch"  # can be installed
    BLOCKED = "blocked"  # a patch update that cannot be installed here now
    ANNOUNCE = "announce"  # newer, but not for ZenWatt to install
    TOOLS = "tools"  # ZenWatt is current, a tool it set up is not
    UPDATED = "updated"  # the program that runs is the previous one
    UNFINISHED = "unfinished"  # an update was cut off, and can be finished
    HALF = "half"  # an update was cut off, and can only be taken back
    BACK = "back"  # it was taken back; the program that runs is another one
    KEPT = "kept"  # the update failed, the previous version is in place
    BROKEN = "broken"  # the update failed, and so did going back


class Kind(enum.Enum):
    CHECKOUT = "checkout"
    PACKAGE = "package"
    NIX = "nix"
    OTHER = "other"


@dataclass(frozen=True)
class Status:
    state: State
    text: str
    version: str = ""  # the newer one this is about
    command: str = ""  # what the user can run to fix it


@dataclass(frozen=True)
class Copy:
    kind: Kind
    root: Path
    version: Version | None = None


@dataclass(frozen=True)
class Tool:
    name: str
    package: str
    pin: str  # its version in install.sh
    step: str


TOOLS = (
    Tool("LACT", "lact", "CARD_VERSION", "card-update"),
    Tool("ZenSMU", "zensmu", "ZENSMU_VERSION", "zensmu-update"),
)
# What install.sh cannot replace in place: its pin, its name, where it is once ZenWatt set it up, and why.
FIXED = (
    ("MPRIME_SHA", "Prime95 (mprime)", Path("/opt/zenwatt-mprime"), "the installer leaves an installed copy alone"),
    ("SMU_REF", "The ryzen_smu driver", Path("/var/lib/dkms/ryzen_smu"), "a driver in use cannot be replaced safely"),
    ("IT87_REF", "The it87 driver", Path("/var/lib/dkms/it87"), "a driver in use cannot be replaced safely"),
)


@dataclass(frozen=True)
class Note:
    """How far an update is, written before each stage."""

    stage: str  # move, setup, check, back (going back) or broken
    before: str = ""  # the versions
    version: str = ""
    old: str = ""  # their commits
    new: str = ""
    branch: str = ""  # empty: a detached HEAD
    problem: str = ""  # what was told, for a stage that waits for the user


class UpdateError(Exception):
    """The text says why, for the user."""


class StillRunningError(UpdateError):
    """Another ZenWatt, or a set-up it left behind, is still at the update."""


# -- versions ---------------------------------------------------------------
def parse(tag: str) -> Version | None:
    """v1.2.3 only: other tags are pre-releases or belong to the Windows app."""
    found = re.fullmatch(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", tag)
    return (int(found[1]), int(found[2]), int(found[3])) if found else None


def show(version: Version) -> str:
    return ".".join(map(str, version))


def release_page(version: str = "") -> str:
    return f"{PAGE}/tag/v{version}" if version else PAGE


def published(opener: Callable[..., object] = urllib.request.urlopen) -> list[Version]:
    """The finished releases on GitHub. Raises UpdateError with the reason."""
    request = urllib.request.Request(  # noqa: S310
        API, headers={"Accept": "application/vnd.github+json", "User-Agent": "ZenWatt"}
    )
    try:
        with opener(request, timeout=FETCH_S) as answer:
            found = json.loads(answer.read(MAX_ANSWER))
        return [
            version
            for release in found
            if not release["draft"] and not release["prerelease"] and (version := parse(release["tag_name"]))
        ]
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise UpdateError("GitHub refused, most likely after too many checks. Try again in an hour.") from e
        raise UpdateError(f"GitHub answered with error {e.code}.") from e
    except (ValueError, KeyError, TypeError) as e:
        raise UpdateError("GitHub's answer could not be understood.") from e
    except OSError as e:
        raise UpdateError(f"GitHub could not be reached: {getattr(e, 'reason', None) or e}") from e


# -- this copy --------------------------------------------------------------
_held: tuple[int, ...] = ()  # the lock of the update at work; its programs keep it too, for as long as they live


def _stop(process: subprocess.Popen) -> None:
    """End the program and all it started: it leads a process group of its own. git takes its lock away on the first
    signal; the second is for what did not listen."""
    for how in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, how)
        with contextlib.suppress(subprocess.TimeoutExpired, ValueError):
            process.communicate(timeout=STOP_S)


def _run_raw(argv: list[str], timeout: int, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    try:
        process = subprocess.Popen(  # noqa: S603
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
            pass_fds=_held,
        )
    except OSError as e:
        raise UpdateError(f"{Path(argv[0]).name} could not be run: {e.strerror or e}") from e
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        _stop(process)
        raise UpdateError(f"{Path(argv[0]).name} took longer than {timeout} seconds and was stopped") from e
    except BaseException:
        _stop(process)
        raise
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def _run(argv: list[str], timeout: int, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    done = _run_raw(argv, timeout, env)
    done.stdout, done.stderr = (x.decode(errors="replace") for x in (done.stdout, done.stderr))
    return done


def _last_line(done: subprocess.CompletedProcess) -> str:
    lines = (done.stderr or done.stdout or "").strip().splitlines()
    return lines[-1].rstrip(".") if lines else f"exit code {done.returncode}"


def _git_raw(root: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env |= {"LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    env.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")
    done = _run_raw(["git", "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-C", str(root), *args], GIT_S, env)
    done.stderr = done.stderr.decode(errors="replace")
    if done.returncode not in ok:
        lines = [x for x in done.stderr.splitlines() if x.startswith(("fatal: ", "error: ", " ! "))]
        said = done.stderr.strip().splitlines() or [f"exit code {done.returncode}"]
        raise UpdateError(f"git: {(lines[0] if lines else said[-1].rstrip('.')).strip()}")
    return done


def _git(root: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    done = _git_raw(root, *args, ok=ok)
    done.stdout = done.stdout.decode(errors="replace")
    return done


def _out(root: Path, *args: str) -> str:
    return _git(root, *args).stdout.strip()


def _newest_tag(root: Path, *which: str) -> Version | None:
    return max(filter(None, map(parse, _out(root, "tag", *which).splitlines())), default=None)


def this_copy(here: Path | None = None) -> Copy:
    """How this ZenWatt was installed, and its version where that is known."""
    here = here or Path(__file__).resolve()
    root = here.parents[2]
    if here.is_relative_to(PACKAGE_DIR):
        return Copy(Kind.PACKAGE, root, parse(f"v{_package_version('zenwatt')}"))
    if here.is_relative_to("/nix/store"):
        return Copy(Kind.NIX, root)
    if not ((root / ".git").exists() and (root / "install.sh").is_file()):
        return Copy(Kind.OTHER, root)
    try:
        return Copy(Kind.CHECKOUT, root, _newest_tag(root, "--merged", "HEAD"))
    except UpdateError:
        return Copy(Kind.CHECKOUT, root)  # why comes with blocker()


def _package_version(package: str) -> str:
    """Of an installed system package, or an empty string."""
    if shutil.which("dpkg-query") is None:
        return ""
    try:
        done = _run(["dpkg-query", "-W", "-f=${Status}|${Version}", package], 10)
    except UpdateError:
        return ""
    state, _, version = done.stdout.strip().partition("|")
    return version if done.returncode == 0 and state == "install ok installed" else ""


def _default_branch(root: Path) -> str:
    done = _git(root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", ok=(0, 1))
    return done.stdout.strip().removeprefix("origin/") or "main"


def _branch(root: Path) -> str:
    """Empty on a detached HEAD."""
    return _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", ok=(0, 1)).stdout.strip()


def _has(root: Path, ref: str) -> bool:
    return _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", ok=(0, 1)).returncode == 0


def _contains(root: Path, commit: str, older: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", older, commit, ok=(0, 1)).returncode == 0


def _commits(n: int) -> str:
    return "1 commit" if n == 1 else f"{n} commits"


def _source_blocker(root: Path) -> str:
    """Why the files of this checkout are not ZenWatt's to move, or an empty string. Only looks."""
    if os.geteuid() == 0:
        return "ZenWatt runs as administrator now. Start it as your normal user to update it."
    if shutil.which("git") is None:
        return "git is not installed, and this copy of ZenWatt is updated with it."
    if Path(_out(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
        return f"{root} is part of another git folder."
    origin = _git(root, "remote", "get-url", "origin", ok=(0, 2, 128)).stdout.strip()
    if not ORIGIN.fullmatch(origin):
        return "This checkout does not come from ZenWatt's own repository on GitHub."
    changed = _git(root, "status", "--porcelain", "--untracked-files=normal").stdout.splitlines()
    if changed:
        more = f" and {len(changed) - 1} more" if len(changed) > 1 else ""
        return f"There are local changes in {root}: {changed[0][3:]}{more}. They were left as they are."
    main, branch = _default_branch(root), _branch(root)
    if branch and branch != main:
        return f"The checkout is on the branch {branch}, not on {main} or a released version."
    if not branch and _newest_tag(root, "--points-at", "HEAD") is None:
        return "The checkout is on a commit that is not a released version."
    upstream = f"refs/remotes/origin/{main}"
    if branch and _has(root, upstream) and (own := int(_out(root, "rev-list", "--count", f"{upstream}..HEAD"))):
        return f"The checkout has {_commits(own)} of its own that ZenWatt's repository does not have."
    return ""


def _python_version(python: str) -> str:
    done = _run([python, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], 30)
    return done.stdout.strip() if done.returncode == 0 else ""


def _setup_blocker(root: Path) -> str:
    """Why install.sh could not simply refresh this copy: it would make its Python folder again, or take over the
    command of another copy."""
    python = root / ".venv/bin/python"
    if not python.exists():
        return f"This copy was not set up with install.sh: {root / '.venv'} is missing."
    if (root / ".venv").is_symlink() or not (root / ".venv/pyvenv.cfg").is_file():
        return f"{root / '.venv'} was not made by install.sh."
    if not (now := _python_version("python3")) or _python_version(str(python)) != now:
        return "Python was upgraded on this system, so ZenWatt has to be set up again first."
    if _run([str(python), "-m", "pip", "--version"], 60).returncode != 0:
        return "ZenWatt's Python folder has no working pip, so ZenWatt has to be set up again first."
    launcher = Path.home() / ".local/bin/zenwatt"
    if launcher.exists() and str(root) not in launcher.read_text(errors="replace"):
        return f"{launcher} starts another copy of ZenWatt, which an update of this one would replace."
    return ""


def setup_command(root: Path) -> str:
    return f"{shlex.quote(str(root / 'install.sh'))} app"


def blocker(root: Path) -> tuple[str, str]:
    """Why this checkout cannot be updated now (empty: it can), and the command that helps, if there is one."""
    try:
        if why := _source_blocker(root):
            return why, ""
        why = _setup_blocker(root)
    except (UpdateError, OSError) as e:
        return f"The checkout could not be looked at: {e}", ""
    return why, setup_command(root) if why.endswith("set up again first.") else ""


# -- the tools ZenWatt sets up ------------------------------------------------
def pins(script: str) -> dict[str, str]:
    """The versions in the text of an install.sh: NAME="value" or NAME="${OVERRIDE:-value}"."""
    return {m[1]: m[2] for m in re.finditer(r'^([A-Z0-9_]+)="(?:\$\{\w+:-)?([\w.]+)\}?"$', script, re.MULTILINE)}


def tools_behind(root: Path) -> list[tuple[Tool, str, str, str]]:
    """Installed tools older than install.sh wants: the tool, its version, the wanted one, and why it cannot be
    updated from here (empty: it can)."""
    script = root / "install.sh"
    wanted, out = pins(script.read_text()), []
    for tool in TOOLS:
        want, have = wanted.get(tool.pin, ""), _package_version(tool.package)
        if not want or not have or _run(["dpkg", "--compare-versions", have, "lt", want], 10).returncode != 0:
            continue
        why = ""
        if missing := [p for p in ("pkexec", "apt-get") if shutil.which(p) is None]:
            why = f"{missing[0]} is missing"
        elif tool.package == "lact" and _run(["/bin/bash", str(script), "card-check"], 10).returncode != 0:
            why = "it has no package for this system"
        out.append((tool, have, want, why))
    return out


def _blob(root: Path, commit: str, path: str) -> bytes | None:
    done = _git_raw(root, "cat-file", "blob", f"{commit}:{path}", ok=(0, 128))
    return done.stdout if done.returncode == 0 else None


def _released_installer(root: Path, version: Version | None) -> bytes | None:
    """install.sh of that release, for root: only when the checkout has the same one, and main has the release."""
    tag, main = f"refs/tags/v{show(version)}" if version else "", f"refs/remotes/origin/{_default_branch(root)}"
    if not tag or not _has(root, tag) or not _has(root, main) or not _contains(root, main, tag):
        return None
    script = _blob(root, tag, "install.sh")
    return script if script == (root / "install.sh").read_bytes() else None


def release_script(root: Path) -> bytes | None:
    """install.sh as released, when *root* is a git checkout of exactly a release. Raises UpdateError."""
    if not (root / ".git").exists() or (version := _newest_tag(root, "--points-at", "HEAD")) is None:
        return None
    return _blob(root, f"refs/tags/v{show(version)}", "install.sh")


def _tool_status(copy: Copy, first: str) -> Status | None:
    """The tools that can be updated while ZenWatt itself is current."""
    try:
        if _source_blocker(copy.root) or _released_installer(copy.root, copy.version) is None:
            return None
        behind = [(t, have, want) for t, have, want, why in tools_behind(copy.root) if not why]
    except (UpdateError, OSError):
        return None
    if not behind:
        return None
    lines = [f"{t.name} {have} can be updated to {want}, the version it was tested with." for t, have, want in behind]
    return Status(State.TOOLS, "\n".join([first, *lines]))


def _update_each(
    root: Path, script: bytes, run_step: RunStep, say: Callable[[str], None], busy: Callable[[], bool]
) -> tuple[list[str], bool]:
    """What happened to each tool that was behind, and whether all of them were updated."""
    lines, fine = [], True
    for tool, have, want, why in tools_behind(root):
        if not why and busy():
            why = BUSY
        if not why:
            say(f"Updating {tool.name} to {want}...")
            try:
                run_step(tool.step, TOOL_S, script)
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                why = str(e)
        now = _package_version(tool.package)
        if why:
            fine = False
            lines.append(f"{tool.name} was not updated: {why}. Its version is {now or 'not known'}.")
        elif now == have:
            fine = False
            lines.append(f"{tool.name} was not updated: the installer finished, but it is still {have}.")
        else:
            lines.append(f"{tool.name} is now {now}.")
    return lines, fine


# -- checking ---------------------------------------------------------------
def describe(copy: Copy) -> str:
    return f"This is ZenWatt {show(copy.version)}." if copy.version else "This copy does not say its version."


HOW = {
    Kind.PACKAGE: "ZenWatt was installed as a system package, so it does not replace itself. "
    "The release page has the new .deb.",
    Kind.NIX: "ZenWatt was installed with Nix, so update it there, by updating its flake input.",
    Kind.OTHER: "This copy was not installed with git, so it cannot update itself.",
}


def check(copy: Copy, releases: Callable[[], list[Version]] = published) -> Status:
    """Asks GitHub, unless an update was cut off: that comes first. Changes nothing."""
    if copy.kind is Kind.CHECKOUT and (left := unfinished(copy.root)):
        return left
    try:
        found = releases()
    except UpdateError as e:
        return Status(State.FAILED, f"The check failed. {e}")
    if not found:
        return Status(State.NO_RELEASE, f"{describe(copy)} There is no finished release on GitHub yet.")
    newest, mine = max(found), copy.version
    if mine is None:
        how = HOW.get(copy.kind) or blocker(copy.root)[0] or "The checkout has no release in its history."
        text = f"{describe(copy)} The newest release is {show(newest)}. {how}"
        return Status(State.ANNOUNCE, text, show(newest))
    if newest <= mine:
        text = f"{describe(copy)} The newest release is {show(newest)}, so there is nothing to update."
        tools = _tool_status(copy, text) if copy.kind is Kind.CHECKOUT else None
        return tools or Status(State.CURRENT, text)
    if copy.kind is not Kind.CHECKOUT:
        return Status(State.ANNOUNCE, f"{describe(copy)} {show(newest)} is out. {HOW[copy.kind]}", show(newest))
    patch = max((v for v in found if v[:2] == mine[:2] and v > mine), default=None)
    larger = f"ZenWatt {show(newest)} is a larger update that can change how things work, so it is not installed here."
    if patch is None:
        return Status(State.ANNOUNCE, f"{describe(copy)} {larger}", show(newest))
    also = f"\n{larger}" if newest != patch else ""
    why, command = blocker(copy.root)
    if why:
        text = f"{describe(copy)} {show(patch)} is out, but cannot be installed here now. {why}{also}"
        return Status(State.BLOCKED, text, show(patch), command)
    return Status(State.PATCH, f"{describe(copy)} {show(patch)} is out, a small update.{also}", show(patch))


# -- set-up and start-up check ----------------------------------------------
def _set_up(root: Path) -> None:
    done = _run(["/bin/bash", str(root / "install.sh"), "app"], SETUP_S)
    if done.returncode != 0:
        raise UpdateError(f"its set-up failed: {_last_line(done)}")


def _start_check(root: Path) -> None:
    """The window of that version is built, off-screen and away from the hardware and the user's own files."""
    env = os.environ | {"PYTHONPATH": str(root / "src"), "PYTHONDONTWRITEBYTECODE": "1"}  # as the zenwatt command
    with tempfile.TemporaryDirectory(prefix="zenwatt-start-", ignore_cleanup_errors=True) as home:
        argv = [str(root / ".venv/bin/python"), "-P", "-m", "corecycler.start_check", str(root.resolve()), home]
        done = _run(argv, START_S, env)
    if done.returncode != 0:
        raise UpdateError(f"its start-up check failed: {_last_line(done)}")


def _fetch(root: Path, tag: str) -> str:
    """The commit of that release, from ZenWatt's repository. An own tag of that name is never replaced."""
    main = _default_branch(root)
    _git(
        root, "fetch", "--no-tags", "--no-recurse-submodules", "origin",
        f"+refs/heads/{main}:refs/remotes/origin/{main}", f"refs/tags/{tag}:refs/tags/{tag}",
    )  # fmt: skip
    return _out(root, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")


# -- the note of an update at work --------------------------------------------
def _git_dir(root: Path) -> Path:
    place = root / ".git"
    if place.is_file():  # a worktree
        return root / place.read_text().strip().removeprefix("gitdir: ")
    return place


def interrupted(root: Path) -> bool:
    """An update of this checkout did not get to its end. Only looks for the note."""
    try:
        return (_git_dir(root) / NOTE).exists()
    except OSError:
        return False


def _read_note(root: Path) -> Note | None:
    try:
        text = (_git_dir(root) / NOTE).read_text()
    except FileNotFoundError:
        return None
    try:
        note = Note(**json.loads(text))
        whole = all(re.fullmatch(r"[0-9a-f]{40,64}", x) for x in (note.old, note.new))
        whole = whole and all(isinstance(x, str) for x in asdict(note).values()) and not note.branch.startswith("-")
    except (ValueError, TypeError):
        whole = False
    if whole:
        return note
    problem = (
        "An update of ZenWatt was cut off, the note about how far it was is damaged, and what is there now does not "
        "start. The command below sets it up again."
    )
    return Note("broken", problem=problem)


def _write_note(root: Path, note: Note) -> None:
    """On the disk before the stage begins, also when the power fails."""
    path = _git_dir(root) / NOTE
    new = path.with_suffix(".new")
    with open(new, "w") as f:
        json.dump(asdict(note), f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(new, path)
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def _drop_note(root: Path) -> None:
    (_git_dir(root) / NOTE).unlink(missing_ok=True)


@contextlib.contextmanager
def _alone(root: Path) -> Iterator[None]:
    """One update at a time, also when the ZenWatt that began it was killed and its set-up lives on."""
    global _held
    lock = os.open(_git_dir(root) / LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _held = (lock,)
        yield
    except BlockingIOError as e:
        raise StillRunningError("an update of this copy is still being set up. Wait a few minutes") from e
    finally:
        _held = ()
        os.close(lock)


# -- an update that was cut off -------------------------------------------------
def _listed(out: bytes) -> dict[str, str]:
    """git ls-tree -r -z or ls-files -s -z: path and blob."""
    found = {}
    for entry in filter(None, out.split(b"\0")):
        about, path = entry.split(b"\t", 1)
        found[os.fsdecode(path)] = next(x for x in about.decode().split() if len(x) >= 40)
    return found


def _content(path: Path) -> bytes | None:
    """Of a file or a link; None when nothing is there. Raises OSError for a folder or anything else."""
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISLNK(mode):
        return os.fsencode(os.readlink(path))
    if not stat.S_ISREG(mode):
        raise OSError(f"{path} is not a file")
    return path.read_bytes()


def _is_released(root: Path, commits: tuple[str, ...], path: str, data: bytes) -> bool:
    """git has every byte of it in one of these versions: the file as released, or its beginning, half written."""
    return any((blob := _blob(root, c, path)) is not None and blob.startswith(data) for c in commits)


def _written(root: Path, note: Note) -> tuple[str, ...]:
    """The versions that git can have been writing when it was cut off. Once a move is over, whatever differs is not
    its work."""
    if note.stage == "back":
        return note.old, note.new
    return (note.new,) if note.stage == "move" and _out(root, "rev-parse", "HEAD") == note.old else ()


def _differing(root: Path, note: Note) -> tuple[list[str], list[str]]:
    """The files that are not as git's HEAD has them: those with nothing in them but the two versions, and the
    others, which may be the user's."""
    old, new = (_listed(_git_raw(root, "ls-tree", "-r", "-z", c).stdout) for c in (note.old, note.new))
    index = _listed(_git_raw(root, "ls-files", "-s", "-z").stdout)
    status = _git_raw(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all").stdout
    released, others, written = [], [], _written(root, note)
    for entry in filter(None, status.split(b"\0")):
        path = os.fsdecode(entry[3:])
        try:
            data = _content(root / path)
            ours = bool(written) and index.get(path) in (None, old.get(path), new.get(path)) and (
                path in old or path in new if data is None else _is_released(root, written, path, data)
            )
        except OSError:
            ours = False
        (released if ours else others).append(path)
    # git does not name a new file that it is told to ignore.
    if written and _out(root, "rev-parse", "HEAD") == note.old:
        for path in new.keys() - old.keys() - {*released, *others}:
            with contextlib.suppress(OSError):
                if (data := _content(root / path)) and _is_released(root, written, path, data):
                    released.append(path)
    return released, others


def _put_back(root: Path, note: Note, paths: list[str]) -> None:
    """The previous version in place of the files in *paths*, which are half of a release. Nothing is overwritten:
    they are moved aside, and thrown away once the previous version is there and they are looked at again."""
    aside, moved = Path(tempfile.mkdtemp(prefix="zenwatt-aside-", dir=_git_dir(root))), []
    for n, path in enumerate(paths):
        if os.path.lexists(root / path):
            os.rename(root / path, aside / str(n))
            moved.append((path, aside / str(n)))
    _git(root, "reset", "--quiet", "--mixed", note.old)  # git's own books only, not the files
    _git(root, "checkout-index", "--all", "--index", "--quiet")  # only files that are not there
    if _out(root, "status", "--porcelain"):
        raise UpdateError(f"some files are not as they were. What was moved is in {aside}")
    for path, place in moved:
        data = _content(place)
        if data is None or not _is_released(root, (note.old, note.new), path, data):
            raise UpdateError(f"{path} was changed meanwhile. It was kept as {place}")
        place.unlink()
    aside.rmdir()


def _names(paths: list[str]) -> str:
    shown = ascii(paths[0])[1:-1] if not paths[0].isprintable() else paths[0]
    return f"{shown} and {len(paths) - 1} more" if len(paths) > 1 else shown


def _locks(root: Path, note: Note) -> list[Path]:
    """What git leaves behind when it is killed. It refuses to work while one is there."""
    folder = _git_dir(root)
    names = ["index.lock", "HEAD.lock"] + ([f"refs/heads/{note.branch}.lock"] if note.branch else [])
    return [folder / name for name in names if (folder / name).exists()]


def _free(path: Path) -> Path:
    n = 1
    while os.path.lexists(place := path.with_name(f"{path.name}.old{n}")):
        n += 1
    return place


def _situation(root: Path, note: Note) -> Status | None:
    """What to do about an update that was cut off, or None when nothing is left to do. Changes no file but the
    note."""
    which = f"The update from ZenWatt {note.before} to {note.version}" if note.version else "An update of ZenWatt"
    was = f"{which} was cut off"
    if locks := _locks(root, note):
        text = (
            f"{was}, and git left a lock behind: {locks[0]}. Make sure that no other git works in {root}, run the "
            "command below, which moves the lock aside, and check again."
        )
        command = " && ".join(f"mv -n {shlex.quote(str(x))} {shlex.quote(str(_free(x)))}" for x in locks)
        return Status(State.BROKEN, text, note.version, command)
    head, broken = _out(root, "rev-parse", "HEAD"), note.stage == "broken"
    if head not in (note.old, note.new) or _branch(root) != note.branch:  # the user went on from there
        return _if_it_does_not_start(root, note, f"{was}, and the checkout was changed by something else since.")
    released, others = _differing(root, note)
    if others and not broken:
        text = (
            f"{was} while git was moving files, so it stopped halfway. {_names(others)} is not as either version has "
            "it and may be yours, so nothing was changed. The command below shows what differs. Save and undo that, "
            "then check again."
        )
        return Status(State.BROKEN, text, note.version, f"git -C {shlex.quote(str(root))} status")
    if released and not others:
        text = (
            f"{was} while git was moving files, so some are of {note.version} and some of {note.before}: "
            f"{_names(released)}. None of them is yours. Go back puts {note.before} in place."
        )
        return Status(State.HALF, text, note.version)
    if broken:
        return _if_it_does_not_start(root, note, "")
    if note.stage == "move" and head == note.old:  # git had not begun
        _drop_note(root)
        return None
    if note.stage == "check" and head == note.new:
        try:
            _start_check(root)
        except UpdateError as e:
            note = replace(note, stage="back", problem=f"ZenWatt {note.version} was installed, but {e}.")
            _write_note(root, note)
        else:
            _drop_note(root)
            return None
    if note.stage in ("move", "setup") and head == note.new:
        text = f"{was}: the files of {note.version} are there, but they were not set up and checked."
        return Status(State.UNFINISHED, text, note.version)
    text = note.problem or f"{was} while going back to {note.before}."
    return Status(State.HALF, f"{text} Go back puts {note.before} in place and checks that it starts.", note.version)


def _if_it_does_not_start(root: Path, note: Note, text: str) -> Status | None:
    """The files are not ZenWatt's to move any more. All is well when they start."""
    try:
        _start_check(root)
    except UpdateError as e:
        text = note.problem or f"{text} What is there now does not start: {e}. The command below sets it up."
        return Status(State.BROKEN, text, note.version, setup_command(root))
    _drop_note(root)
    return None


def _guarded(root: Path, work: Callable[[], Status | None]) -> Status | None:
    try:
        with _alone(root):
            return work()
    except StillRunningError as e:
        return Status(State.FAILED, f"Nothing was changed: {e}, then check again.")
    except (UpdateError, OSError) as e:
        text = f"An update of ZenWatt was cut off, and what it left could not be looked at: {e}."
        return Status(State.BROKEN, text, "", f"git -C {shlex.quote(str(root))} status")


def unfinished(root: Path) -> Status | None:
    """An update that was cut off, by a crash, a closed session or a power cut. None: there is none, or it turned
    out to be complete."""
    if not interrupted(root):
        return None
    if os.geteuid() == 0:
        text = "An update of ZenWatt was cut off. Start ZenWatt as your normal user to finish it."
        return Status(State.BLOCKED, text)

    def look() -> Status | None:
        note = _read_note(root)
        return _situation(root, note) if note else None

    return _guarded(root, look)


def _resume(root: Path, busy: Callable[[], bool], states: tuple[State, ...], work: Callable[[Note], Status]) -> Status:
    def go() -> Status:
        note = _read_note(root)
        now = _situation(root, note) if note else None
        if now is None:
            return Status(State.BACK, "The update is complete after all. Quit ZenWatt and open it again.")
        if now.state not in states:
            return now
        if busy():
            return replace(now, text=f"{now.text}\nNothing was changed yet: {BUSY}.")
        return work(note)

    return _guarded(root, go)


def finish(
    copy: Copy, run_step: RunStep, say: Callable[[str], None] = lambda _t: None,
    busy: Callable[[], bool] = lambda: False,
) -> Status:  # fmt: skip
    """The rest of an update that was cut off after its files were in place."""

    def go_on(note: Note) -> Status:
        say(f"Installing ZenWatt {note.version}...")
        return _went_back(_set_up_new(copy.root, note, run_step, say, busy))

    return _resume(copy.root, busy, (State.UNFINISHED,), go_on)


def _went_back(done: Status) -> Status:
    """After a cut-off update ZenWatt was started on other files than are there now."""
    if done.state is not State.KEPT:
        return done
    return replace(done, state=State.BACK, text=f"{done.text} Quit ZenWatt and open it again to use it.")


def undo(
    copy: Copy, say: Callable[[str], None] = lambda _t: None, busy: Callable[[], bool] = lambda: False
) -> Status:
    """The previous version in place of an update that was cut off."""

    def back(note: Note) -> Status:
        say(f"Going back to ZenWatt {note.before}...")
        return _went_back(_undo(copy.root, note, "its update was cut off"))

    return _resume(copy.root, busy, (State.UNFINISHED, State.HALF), back)


# -- updating ---------------------------------------------------------------
def _go_back(root: Path, note: Note) -> None:
    """Undo our own step only, and only while nothing else happened. git stops at a file it would overwrite."""
    head = _out(root, "rev-parse", "HEAD")
    if head not in (note.old, note.new) or _branch(root) != note.branch:
        raise UpdateError("the checkout was changed by something else meanwhile")
    released, others = _differing(root, note)
    if others:
        raise UpdateError(f"{_names(others)} was changed by something else meanwhile")
    if released:
        _put_back(root, note, released)
    elif head == note.new:
        where = ["-B", note.branch] if note.branch else ["--detach"]
        _git(root, "checkout", "--quiet", "--no-overwrite-ignore", *where, note.old)


def _still_ours(root: Path, note: Note) -> Status | None:
    """Going back can be tried again: nothing is in the way but what git left."""
    try:
        ours = _out(root, "rev-parse", "HEAD") in (note.old, note.new) and _branch(root) == note.branch
        return _situation(root, note) if ours and (_locks(root, note) or not _differing(root, note)[1]) else None
    except (UpdateError, OSError):
        return None


def _broken(root: Path, note: Note, text: str) -> Status:
    with contextlib.suppress(OSError):  # the earlier note says less, but says it
        _write_note(root, replace(note, stage="broken", problem=text))
    return Status(State.BROKEN, text, note.version, setup_command(root))


def _undo(root: Path, note: Note, error: object) -> Status:
    before, failed = note.before, f"ZenWatt {note.version} was not kept: {error}."
    with contextlib.suppress(OSError):
        _write_note(root, replace(note, stage="back"))
    try:
        _go_back(root, note)
    except (UpdateError, OSError) as e:
        text = f"{failed} Going back to {before} failed too: {e}. Nothing of yours was removed."
        left = _still_ours(root, replace(note, stage="back"))
        if left is not None:
            return replace(left, text=f"{text} {left.text}")
        return _broken(root, note, f"{text} The command below sets up the files that are there now.")
    also = ""
    try:
        _set_up(root)
    except UpdateError as e:
        also = f" Repeating the set-up of {before} did not work: {e}."
    try:
        _start_check(root)
    except (UpdateError, OSError) as e:
        text = f"{failed} The files of {before} are back, but {e}.{also} The command below sets it up again."
        return _broken(root, note, text)
    _drop_note(root)
    text = f"{failed} The previous version is back and passed its start-up check.{also}"
    return Status(State.KEPT, text, note.version)


def _set_up_new(
    root: Path, note: Note, run_step: RunStep, say: Callable[[str], None], busy: Callable[[], bool]
) -> Status:
    """The files are there: set them up, check that they start, else go back."""
    version = note.version
    try:
        _write_note(root, replace(note, stage="setup"))
        _set_up(root)
        say(f"Checking that ZenWatt {version} starts...")
        _write_note(root, replace(note, stage="check"))
        _start_check(root)
        _drop_note(root)
    except (UpdateError, OSError) as e:
        say(f"Going back to ZenWatt {note.before}...")
        return _undo(root, note, e)
    lines = [f"ZenWatt {version} is installed and passed its start-up check. Quit ZenWatt and open it again to use it."]
    try:
        old, new = (_blob(root, c, "install.sh") or b"" for c in (note.old, note.new))
        lines += _update_each(root, new, run_step, say, busy)[0]
        lines += _fixed_notes(pins(old.decode(errors="replace")), pins(new.decode(errors="replace")))
    except (UpdateError, OSError) as e:
        lines.append(f"The other tools were not looked at: {e}.")
    return Status(State.UPDATED, "\n".join(lines), version)


def update(
    copy: Copy, version: str, run_step: RunStep, say: Callable[[str], None] = lambda _t: None,
    busy: Callable[[], bool] = lambda: False,
) -> Status:  # fmt: skip
    """Move a checkout to that patch release, set it up, and check that it starts; else go back."""
    root, target = copy.root, parse(f"v{version}")
    if copy.kind is not Kind.CHECKOUT or copy.version is None or target is None:
        return Status(State.BLOCKED, "This copy of ZenWatt cannot update itself.", version)
    if left := unfinished(root):
        return left
    if target[:2] != copy.version[:2] or target <= copy.version:
        return Status(State.BLOCKED, f"{version} is not a patch update of {show(copy.version)}.", version)
    why, command = blocker(root)  # again: time went by since the check
    if why:
        return Status(State.BLOCKED, f"Nothing was changed. {why}", version, command)
    kept = f"ZenWatt {version} was not installed, and nothing was changed: "
    try:
        with _alone(root):
            return _update(copy, version, run_step, say, busy)
    except (UpdateError, OSError) as e:  # before the files were touched
        return Status(State.KEPT, f"{kept}{str(e).rstrip('.')}.", version)


def _update(
    copy: Copy, version: str, run_step: RunStep, say: Callable[[str], None], busy: Callable[[], bool]
) -> Status:
    root = copy.root
    say(f"Downloading ZenWatt {version}...")
    if parse(f"v{version}") not in published():
        why = f"{version} is not a finished release on GitHub now."
        return Status(State.BLOCKED, f"Nothing was changed. {why}", version)
    new = _fetch(root, f"v{version}")
    if why := _source_blocker(root):  # now with what the repository has today
        return Status(State.BLOCKED, f"Nothing was changed. {why}", version)
    old, branch, main = _out(root, "rev-parse", "HEAD"), _branch(root), _default_branch(root)
    if not _contains(root, new, old):
        why = f"This checkout has {_commits(int(_out(root, 'rev-list', '--count', f'{new}..{old}')))}"
        return Status(State.BLOCKED, f"Nothing was changed. {why} that {version} does not have.", version)
    if not _contains(root, f"refs/remotes/origin/{main}", new):  # later updates could not go on from there
        why = f"{version} is not part of the branch {main} of ZenWatt's repository, so no later update could follow it."
        return Status(State.BLOCKED, f"Nothing was changed. {why}", version)
    if busy():
        text = f"ZenWatt {version} was not installed, and nothing was changed: {BUSY}."
        return Status(State.PATCH, text, version)
    say(f"Installing ZenWatt {version}...")
    note = Note("move", show(copy.version), version, old, new, branch)
    _write_note(root, note)
    move = ["merge", "--quiet", "--ff-only"] if branch else ["checkout", "--quiet", "--detach"]
    try:
        _git(root, *move, "--no-overwrite-ignore", new)
    except UpdateError as e:
        # git looks before it writes, so mostly nothing happened. A full disk can still stop it halfway.
        left = _guarded_situation(root, note)
        if left is None:
            raise
        return replace(left, text=f"ZenWatt {version} was not installed: {e}. {left.text}")
    return _set_up_new(root, note, run_step, say, busy)


def _guarded_situation(root: Path, note: Note) -> Status | None:
    try:
        return _situation(root, note)
    except (UpdateError, OSError) as e:
        text = f"What git left could not be looked at: {e}."
        return Status(State.BROKEN, text, note.version, f"git -C {shlex.quote(str(root))} status")


def _fixed_notes(old: dict[str, str], new: dict[str, str]) -> list[str]:
    return [
        f"{name} stays as it is: this release uses another version, but {why}."
        for pin, name, place, why in FIXED
        if place.exists() and pin in old and old[pin] != new.get(pin, old[pin])
    ]


def update_tools(
    copy: Copy, run_step: RunStep, say: Callable[[str], None] = lambda _t: None,
    busy: Callable[[], bool] = lambda: False,
) -> Status:  # fmt: skip
    """Only the tools, for a ZenWatt that is current."""
    try:
        why, script = _source_blocker(copy.root), None
        if not why and (script := _released_installer(copy.root, copy.version)) is None:
            why = "The installer in this checkout is not the one of a release."
        if why:
            return Status(State.FAILED, f"Nothing was changed. {why}")
        lines, fine = _update_each(copy.root, script, run_step, say, busy)
    except (UpdateError, OSError) as e:
        return Status(State.FAILED, f"The tools could not be looked at: {e}")
    return Status(State.CURRENT if fine else State.TOOLS, "\n".join(lines) or "The tools are up to date.")
