"""install.sh in a stand-in home: a copy of the script, with sudo, dkms and the like faked. Nothing is installed."""

from __future__ import annotations

import contextlib
import hashlib
import os
import pty
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "install.sh"
FANS = ("/usr/share/keyrings", "/etc/apt/sources.list.d", "/usr/bin/coolercontrol")  # and coolercontrold
CARD = ("/usr/bin/lact", "/usr/local/bin/lact", "/etc/os-release", "/etc/lact/config.yaml", "/run/lactd.sock")
LACT_ENTRY = "io.github.ilya_zlobintsev.LACT.desktop"
REPO = "https://github.com/amkillam/ryzen_smu.git"
pytestmark = pytest.mark.skipif(
    not (SCRIPT.exists() and shutil.which("bash") and shutil.which("git") and shutil.which("make")),
    reason="needs install.sh, bash, git and make",
)


def _git(folder: Path, *args: str) -> str:
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(folder), *args]
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout.strip()


def _run(argv: list[str], env: dict[str, str], stdin=subprocess.DEVNULL, seconds: float = 60, cpu: int = 60):
    """Like subprocess.run, whose timeout stops only the first program: a stand-in that hangs would run on for
    ever. This stops all of them, and should the tests be killed first, no program gets more than *cpu*
    seconds of processor time."""
    limits = ["/bin/bash", "-c", f'ulimit -t {cpu}; exec "$@"', "limits"]
    out = subprocess.PIPE
    with subprocess.Popen(
        [*limits, *argv], env=env, stdin=stdin, stdout=out, stderr=out, text=True, start_new_session=True
    ) as p:
        try:
            said, errors = p.communicate(timeout=seconds)
        except BaseException:
            os.killpg(p.pid, signal.SIGKILL)  # its own group, and still there: it was not waited for
            raise
    return subprocess.CompletedProcess(argv, p.returncode, said, errors)


class Pc:
    limit: float = 60  # seconds for one run

    def __init__(self, tmp: Path):
        self.home, self.bin, self.app = tmp / "home", tmp / "bin", tmp / "app"
        self.log, self.system = tmp / "log", tmp / "system"
        for d in (self.home, self.bin, self.app, self.system):
            d.mkdir()
        self.log.touch()
        text = SCRIPT.read_text()
        own = ("/usr/local/lib/zenwatt", "/etc/modules-load.d", "/etc/systemd/system", "/etc/sudoers.d", "/opt/zenwatt-mprime", "/usr/local/bin/mprime")
        for real in (*own, *FANS, *CARD):
            text = text.replace(real, str(self.system) + real)
        text = text.replace("/proc/cpuinfo", str(tmp / "cpuinfo"))
        (tmp / "cpuinfo").write_text("AuthenticAMD\n")
        etc = ("etc/modules-load.d", "etc/systemd/system", "etc/sudoers.d", "etc/apt/sources.list.d")
        for d in (*etc, "usr/share/keyrings"):
            (self.system / d).mkdir(parents=True)
        self.system_is("ubuntu", "26.04")
        (self.app / "install.sh").write_text(text)
        note = f'echo "$(basename "$0") $*" >> {self.log}\n'
        self.tool("sudo", note + 'exec "$@"')
        for name in ("mprime", "apt-get", "modprobe", "systemctl", "pkexec"):
            self.tool(name, note)
        self.tool("dkms", note + f"[ ! -e {tmp}/built ] || echo \"ryzen_smu/0.1.7, $(uname -r), x86_64: installed\"")
        self.built = tmp / "built"
        source = tmp / "driver"
        source.mkdir()
        _git(source, "init", "--quiet")
        (source / "Makefile").write_text(f"dkms-install:\n\ttouch {self.built}\n\techo $(CURDIR) >> {self.log}\n")
        _git(source, "add", ".")
        _git(source, "commit", "--quiet", "-m", "driver")
        _git(source, "config", "uploadpack.allowAnySHA1InWant", "true")
        self.ref = _git(source, "rev-parse", "HEAD")
        (tmp / "gitconfig").write_text(f'[url "file://{source}"]\n\tinsteadOf = {REPO}\n')
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.home),
            "GIT_CONFIG_GLOBAL": str(tmp / "gitconfig"),
            "RYZEN_SMU_REF": self.ref,
        }

    def tool(self, name: str, body: str) -> None:
        (self.bin / name).write_text(f"#!/bin/bash\n{body}\n")
        (self.bin / name).chmod(0o755)

    def system_is(self, name: str, version: str) -> None:
        (self.system / "etc/os-release").write_text(f'ID={name}\nVERSION_ID="{version}"\n')

    def run(self, step: str, keys: str | None = None, **env: str) -> subprocess.CompletedProcess:
        """*keys* is typed on a keyboard; None: there is no keyboard."""
        keyboard, theirs = pty.openpty() if keys is not None else (None, subprocess.DEVNULL)
        try:
            if keys is not None:
                os.write(keyboard, keys.encode())
            argv = ["bash", str(self.app / "install.sh"), *step.split()]
            return _run(argv, {**self.env, **env}, theirs, self.limit)
        finally:
            if keys is not None:
                os.close(keyboard)
                os.close(theirs)


@pytest.fixture
def pc(tmp_path):
    return Pc(tmp_path)


def test_the_driver_is_never_built_from_a_folder_the_user_can_change(pc, tmp_path):
    planted = pc.home / ".local/share/zenwatt/ryzen_smu"
    shutil.copytree(tmp_path / "driver", planted)
    (planted / "GNUmakefile").write_text(f"dkms-install:\n\ttouch {tmp_path}/planted {pc.built}\n")
    r = pc.run("smu")
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "planted").exists() and pc.built.exists()
    folder = next(line for line in pc.log.read_text().splitlines() if line.startswith("/"))
    assert folder.startswith("/tmp/zenwatt-smu.") and not Path(folder).exists()  # root's own, and cleaned up
    conf = (pc.system / "etc/modules-load.d/ryzen_smu.conf").read_text()
    assert conf.splitlines() == [f"# ZenWatt installed ryzen_smu {pc.ref}", "ryzen_smu"]
    again = pc.run("smu")
    assert again.returncode == 0 and "Already installed" in again.stdout and "not used" not in again.stderr
    other = pc.run("smu", RYZEN_SMU_REF="0" * 40)
    assert "RYZEN_SMU_REF was not used" in other.stderr and "dkms remove ryzen_smu/0.1.7 --all" in other.stderr


def test_a_chosen_driver_version_is_not_silently_ignored_on_a_new_kernel(pc, tmp_path):
    """DKMS knows an older version from an earlier kernel and builds that one for this kernel."""
    other = '[ -e {0}/built ] && k="$(uname -r)" || k=1.0; [ "$1" != autoinstall ] || {{ touch {0}/built; exit; }}; '
    pc.tool("dkms", other.format(tmp_path) + 'echo "ryzen_smu/0.1.7, $k, x86_64: installed"')
    r = pc.run("smu", RYZEN_SMU_REF="0" * 40)
    assert r.returncode == 0, r.stderr
    assert "RYZEN_SMU_REF was not used" in r.stderr and "dkms remove ryzen_smu/0.1.7 --all" in r.stderr


@pytest.mark.parametrize("ref", ["main", "0" * 40])
def test_a_driver_version_that_cannot_be_checked_is_refused(pc, ref):
    r = pc.run("smu", RYZEN_SMU_REF=ref)
    assert r.returncode != 0 and not pc.built.exists()


def _installed(pc) -> list[Path]:
    files = [
        pc.home / ".local/bin/zenwatt",
        pc.home / ".local/share/applications/corecycler.desktop",
        pc.home / ".local/share/icons/hicolor/scalable/apps/corecycler.svg",
    ]
    helper = pc.system / "usr/local/lib/zenwatt/zenwatt-admin"
    for f in (*files, helper, helper.with_name("zenwatt-hw"), helper.with_name("zenwatt-extreme")):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")
    return files


@pytest.mark.parametrize("program", [True, False])
@pytest.mark.parametrize("works", [True, False])
def test_uninstall_removes_the_root_parts_first_or_nothing(pc, program, works):
    files = _installed(pc)
    (pc.system / "etc/systemd/system/corecycler-tuner.service").write_text("")
    body = f'echo "removal $*" >> {pc.log}; exit {0 if works else 1}'
    if program:
        (pc.app / ".venv/bin").mkdir(parents=True)
        pc.tool("../app/.venv/bin/corecycler", body)
        pc.tool("../app/.venv/bin/python", "exit 0")
    else:
        pc.tool("pkexec", body)
    r = pc.run("uninstall")
    assert (r.returncode == 0) is works
    assert pc.log.read_text().splitlines()[0].endswith("access remove" if program else "zenwatt-admin uninstall")
    assert [f.exists() for f in files] == [not works] * 3
    if works:
        assert "boot services" in r.stdout
    else:
        assert "nothing else was" in r.stderr


@pytest.mark.parametrize("fault", ["python", "helper"])
def test_uninstall_works_with_a_broken_program_or_half_a_setup(pc, fault):
    files = _installed(pc)
    (pc.app / ".venv/bin").mkdir(parents=True)
    pc.tool("../app/.venv/bin/corecycler", "exit 1")
    pc.tool("../app/.venv/bin/python", f"exit {1 if fault == 'python' else 0}")
    if fault == "helper":
        (pc.system / "usr/local/lib/zenwatt/zenwatt-extreme").unlink()
    r = pc.run("uninstall")
    assert r.returncode == 0, r.stderr
    assert pc.log.read_text().splitlines()[0].endswith("zenwatt-admin uninstall")
    assert not any(f.exists() for f in files)


def test_uninstall_without_hardware_access_asks_for_nothing(pc):
    files = _installed(pc)
    (pc.system / "usr/local/lib/zenwatt/zenwatt-admin").unlink()
    pc.built.touch()
    r = pc.run("uninstall")
    assert r.returncode == 0 and not any(f.exists() for f in files)
    assert "dkms remove ryzen_smu/0.1.7 --all" in r.stdout
    assert "sudo" not in pc.log.read_text() and "pkexec" not in pc.log.read_text()


def test_a_cut_short_app_install_is_repaired(pc):
    assets = pc.app / "assets"
    assets.mkdir()
    shutil.copy(SCRIPT.parent / "assets/corecycler.desktop", assets)
    (assets / "icon.svg").write_text("<svg/>")
    venv = pc.app / ".venv/bin"
    venv.mkdir(parents=True)
    (venv.parent / "pyvenv.cfg").write_text("home = /usr/bin\n")  # the first file that is made
    pc.tool("../app/.venv/bin/python", "exit 1")  # python is there, pip is not
    pc.tool("../app/.venv/bin/corecycler", "echo launcher")
    made = f'mkdir -p {venv}; printf "#!/bin/bash\\necho launcher\\n" | tee {venv}/python > {venv}/corecycler'
    made += f"; chmod 755 {venv}/*"
    pc.tool("python3", f'[ "$1" = -c ] || {{ echo "$*" >> {pc.log}; {made}; }}')
    r = pc.run("app")
    assert r.returncode == 0, r.stderr
    assert f"-m venv {pc.app}/.venv" in pc.log.read_text()
    menu = pc.home / ".local/share/applications"
    assert f'Exec="{pc.home}/.local/bin/zenwatt"' in (menu / "corecycler.desktop").read_text()
    assert not list(menu.glob("*.new"))
    assert os.access(pc.home / ".local/bin/zenwatt", os.X_OK)


def _fans_pc(pc, fault: str) -> None:
    """Everything the fans step runs, with one part that fails; the other steps do nothing."""
    script = pc.app / "install.sh"
    steps = "".join(f"install_{s}() {{ :; }}\n" for s in ("deps", "smu", "app", "cores"))
    text = script.read_text()
    assert text.count('case "${1:-all}" in') == 1
    script.write_text(text.replace('case "${1:-all}" in', steps + 'case "${1:-all}" in'))
    note = f'echo "$(basename "$0") $*" >> {pc.log}\n'
    pc.tool("curl", note + ("exit 22" if fault == "key" else "echo key"))
    pc.tool("dpkg", "echo amd64")
    bad = {"update": '"$1" = update', "install": '"$*" = "install -y coolercontrold"'}.get(fault, "a = b")
    pc.tool("apt-get", note + f"if [ {bad} ]; then exit 100; fi")
    pc.tool("systemctl", note + f'[ "$1" != "{fault}" ] || exit 1')


@pytest.mark.parametrize("fault", ["key", "update", "install", "enable", "is-active"])
def test_a_failed_fans_step_is_never_called_running(pc, fault):
    _fans_pc(pc, fault)
    alone = pc.run("fans")
    assert alone.returncode != 0 and "is running" not in alone.stdout
    every = pc.run("all", "y\nn\n")  # the other steps are done, so only a warning
    assert every.returncode == 0 and "is running" not in every.stdout
    assert "CoolerControl was not set up" in every.stderr
    keys, sources = pc.system / "usr/share/keyrings", pc.system / "etc/apt/sources.list.d"
    left = [f.name for d in (keys, sources) for f in d.iterdir()]
    assert left == [] or fault in ("enable", "is-active") and not any(n.endswith(".new") for n in left)


def test_a_failed_fans_step_keeps_a_package_source_that_was_there(pc):
    _fans_pc(pc, "update")
    source = pc.system / "etc/apt/sources.list.d/coolercontrol.sources"
    source.write_text("mine")
    assert pc.run("fans").returncode != 0 and source.exists()


def test_the_fans_step_says_running_when_it_is(pc):
    _fans_pc(pc, "nothing")
    r = pc.run("all", "y\nn\n")
    assert r.returncode == 0 and "CoolerControl is running" in r.stdout and "warning" not in r.stderr
    assert (pc.system / "usr/share/keyrings/coolercontrol-archive-keyring.gpg").read_text() == "key\n"


@pytest.mark.parametrize("enabled", [True, False])
def test_uninstall_says_that_zensmu_still_sets_its_profile_at_every_start(pc, enabled):
    _installed(pc)
    folder = pc.app / "src/corecycler/access"
    folder.mkdir(parents=True)
    shutil.copy(SCRIPT.parent / "src/corecycler/access/leftovers.py", folder)
    word = "enabled" if enabled else "disabled"
    pc.tool("systemctl", f'echo "systemctl $*" >> {pc.log}; [ "$2" != zensmu-apply.service ] || echo {word}')
    r = pc.run("uninstall")
    assert r.returncode == 0, r.stderr
    assert "stay until the PC restarts" in r.stdout
    assert ("sudo systemctl disable zensmu-apply.service" in r.stdout) is enabled
    assert "zensmu-enforce" not in r.stdout and "LACT" not in r.stdout
    assert "disable" not in pc.log.read_text()  # it only says so


def test_the_packages_include_the_password_window_for_hardware_access(pc):
    assert pc.run("deps").returncode == 0
    assert " pkexec " in next(line for line in pc.log.read_text().splitlines() if line.startswith("apt-get install"))


@pytest.mark.parametrize("step", ["smu", "fans"])
def test_a_step_on_its_own_knows_the_packages_of_a_new_system(pc, step):
    if step == "fans":
        _fans_pc(pc, "nothing")
    assert pc.run(step).returncode == 0
    calls = [line for line in pc.log.read_text().splitlines() if line.startswith("apt-get")]
    assert calls[0] == "apt-get update" and calls[1].startswith("apt-get install")


@pytest.mark.parametrize("secure_boot", [True, False])
@pytest.mark.parametrize("fans", ["nothing", "install"])
def test_the_full_install_ends_with_what_to_do_before_the_restart(pc, secure_boot, fans):
    """Said in the middle too, but there it scrolls away before the restart it belongs to."""
    script = pc.app / "install.sh"
    text = script.read_text().replace("/sys/fs/cgroup", str(pc.system))  # core locking is not set up yet
    _fans_pc(pc, fans)
    skip = "install_deps() { :; }\ninstall_app() { :; }\n"
    script.write_text(text.replace('case "${1:-all}" in', skip + 'case "${1:-all}" in'))
    pc.tool("modprobe", f"exit {int(secure_boot)}")
    pc.tool("mokutil", f"echo SecureBoot {'enabled' if secure_boot else 'disabled'}")
    r = pc.run("all", "y\nn\n")
    assert r.returncode == 0, r.stderr
    end = r.stdout[r.stdout.index("Last steps") :]
    assert ("mokutil --import" in end) is secure_boot
    assert ("Restart the PC once" in end) is not secure_boot  # one restart, never two
    if secure_boot:
        assert end.index("mokutil --import") < end.index("That one restart")
        assert "mokutil --import" in pc.run("smu").stderr  # and at once when only this step runs


def test_nothing_is_left_to_do_when_everything_works(pc):
    _fans_pc(pc, "nothing")
    assert "Last steps" not in pc.run("all", "y\nn\n").stdout


# --- the two services: always asked ----------------------------------------------


def _asked_for_nothing(pc) -> bool:
    return not any(w in pc.log.read_text() for w in ("sudo", "curl", "apt-get", " enable "))


@pytest.mark.parametrize("keys", [None, "n\nn\n", "\n\n", "maybe\nyesterday\n", "\x04\x04", "y\x04\x04y\x04\x04"])
def test_without_a_yes_the_full_install_sets_up_neither_service(pc, keys):
    _fans_pc(pc, "nothing")
    r = pc.run("all", keys)
    assert r.returncode == 0 and "warning" not in r.stderr and _asked_for_nothing(pc)
    assert "install.sh fans" in r.stdout and "install.sh card" in r.stdout  # how to do it later


def test_the_questions_come_before_the_long_work(pc):
    _fans_pc(pc, "nothing")
    script = pc.app / "install.sh"
    script.write_text(script.read_text().replace("install_deps() { :; }", "install_deps() { echo WORK >&2; }"))
    r = pc.run("all", "n\nn\n")
    assert r.stderr.index("the fans?") < r.stderr.index("the graphics card?") < r.stderr.index("WORK")


def test_a_service_that_is_there_is_not_asked_about(pc):
    _fans_pc(pc, "nothing")
    for name in ("coolercontrold", "lact"):
        (pc.system / "usr/bin").mkdir(exist_ok=True)
        (pc.system / "usr/bin" / name).write_text("theirs")
        (pc.system / "usr/bin" / name).chmod(0o755)
    r = pc.run("all", "")
    assert r.returncode == 0 and "[y/N]" not in r.stderr and _asked_for_nothing(pc)
    assert "CoolerControl is already installed" in r.stdout and "LACT is already installed" in r.stdout
    assert (pc.system / "usr/bin/lact").read_text() == "theirs"


# --- LACT, for the graphics card ---------------------------------------------------


def _card_pc(pc, fault: str = "nothing") -> None:
    """The download is a few letters, and the script expects their checksum."""
    _fans_pc(pc, "nothing")
    script = pc.app / "install.sh"
    good = hashlib.sha256(b"package\n").hexdigest()
    text, found = re.subn(r"\b[0-9a-f]{64}\b", good, script.read_text())
    assert found == 5  # mprime, three of LACT, one of ZenSMU
    script.write_text(text)
    note = f'echo "$(basename "$0") $*" >> {pc.log}\n'
    says = "changed" if fault == "checksum" else "package"
    save = f'while [ $# -gt 0 ] && [ "$1" != -o ]; do shift; done; echo {says} > "${{2:-/dev/stdout}}"'
    pc.tool("curl", note + ("exit 22" if fault == "curl" else save))
    lact = pc.system / "usr/bin/lact"
    put = f"mkdir -p {lact.parent}; echo > {lact}; chmod 755 {lact}"
    failed = f"{put}; exit 100"
    result = {"install": "exit 100", "other package": failed, "half": failed}.get(fault, put)
    state = {"half": "echo install ok half-configured", "install": "exit 1"}.get(fault, "echo install ok installed")
    pc.tool("dpkg-query", state)
    look = f'stat -c "%a %n" "$(dirname "$3")" "$3" >> {pc.log}'
    pc.tool("apt-get", note + f'case "$*" in *.deb) {look}; {result} ;; esac')
    pc.tool("systemctl", note + f'[ "$1" != "{fault}" ] || exit 1')


def _package_folder(pc) -> str:
    return re.search(r" -o (/tmp/zenwatt-lact\.\w+)/", pc.log.read_text())[1]


@pytest.mark.parametrize(
    ("name", "version", "file"),
    [
        ("ubuntu", "24.04", "lact-0.10.2-0.amd64.ubuntu-2404.deb"),
        ("ubuntu", "26.04", "lact-0.10.2-0.amd64.ubuntu-2604.deb"),
        ("debian", "13", "lact-0.10.2-0.amd64.debian-13.deb"),
    ],
)
def test_the_card_step_installs_the_package_of_this_system(pc, name, version, file):
    _card_pc(pc)
    pc.system_is(name, version)
    r = pc.run("card", "y\n")
    log = pc.log.read_text()
    assert r.returncode == 0, r.stderr
    assert f"LACT/releases/download/v0.10.2/{file}\n" in log and f"/{file}\n" in log
    assert "LACT is running" in r.stdout and "systemctl enable --now lactd" in log
    folder = _package_folder(pc)
    assert "sudo mktemp -d /tmp/zenwatt-lact." in log and "sudo sha256sum --check" in log  # only root can swap it
    assert log.startswith("sudo apt-get update\n") and "changes nothing on the card" in r.stdout
    assert "sudo curl" in log and f"755 {folder}\n644 {folder}/{file}\n" in log  # apt reads it as its own user
    assert not Path(folder).exists()


@pytest.mark.parametrize("fault", ["curl", "checksum", "install", "half", "enable", "is-active"])
def test_a_failed_card_step_is_never_called_running(pc, fault):
    _card_pc(pc, fault)
    r = pc.run("card yes")
    log = pc.log.read_text()
    assert r.returncode != 0 and "is running" not in r.stdout
    assert "error: " in r.stderr or fault == "enable"  # there systemctl itself says why
    assert not Path(_package_folder(pc)).exists()
    if fault in ("curl", "checksum"):
        assert "deb" not in "".join(line for line in log.splitlines() if line.startswith("apt-get"))
        assert "systemctl" not in log
    _card_pc(pc, fault)
    (pc.system / "usr/bin/lact").unlink(missing_ok=True)
    every = pc.run("all", "n\ny\n")
    assert every.returncode == 0 and "LACT was not set up" in every.stderr


def test_an_apt_error_about_another_package_does_not_stop_the_card_step(pc):
    _card_pc(pc, "other package")
    r = pc.run("card yes")
    assert r.returncode == 0 and "LACT is running" in r.stdout


@pytest.mark.parametrize("keys", [None, "n\n", "\n"])
def test_the_card_step_installs_nothing_without_a_yes(pc, keys):
    _card_pc(pc)
    r = pc.run("card", keys)
    assert r.returncode == 0 and "skipped" in r.stdout and _asked_for_nothing(pc)


@pytest.mark.parametrize("where", ["usr/bin/lact", "usr/local/bin/lact"])
@pytest.mark.parametrize("runs", [True, False])
def test_a_lact_that_is_there_is_never_replaced(pc, where, runs):
    _card_pc(pc, "nothing" if runs else "is-active")
    lact = pc.system / where
    lact.parent.mkdir(parents=True, exist_ok=True)
    lact.write_text("theirs")
    lact.chmod(0o755)
    r = pc.run("card yes")
    assert r.returncode == 0 and "already installed" in r.stdout and lact.read_text() == "theirs"
    assert _asked_for_nothing(pc) and ("systemctl enable --now lactd" in r.stdout) is not runs


@pytest.mark.parametrize(
    ("name", "version", "machine"),
    [
        ("ubuntu", "22.04", "amd64"),
        ("ubuntu", "26.10", "amd64"),
        ("debian", "12", "amd64"),
        ("fedora", "44", "amd64"),
        ("linuxmint", "24.04", "amd64"),
        ("ubuntu", "26.04", "arm64"),
    ],
)
def test_other_systems_get_the_page_of_lact_and_nothing_else(pc, name, version, machine):
    _card_pc(pc)
    pc.system_is(name, version)
    pc.tool("dpkg", f"echo {machine}")
    for step, keys in (("card yes", None), ("card", "y\n"), ("all", "n\n")):
        r = pc.run(step, keys)
        assert r.returncode == 0 and "https://github.com/ilya-zlobintsev/LACT" in r.stdout
        assert "graphics card?" not in r.stderr and _asked_for_nothing(pc)


def test_uninstall_says_how_to_remove_lact_and_leaves_it(pc):
    (pc.system / "usr/bin").mkdir()
    (pc.system / "usr/bin/lact").write_text("")
    (pc.system / "usr/bin/lact").chmod(0o755)
    r = pc.run("uninstall")
    assert "sudo apt remove lact" in r.stdout and "defaults" in r.stdout and _asked_for_nothing(pc)


# --- the app menu, and CoolerControl's own window ---------------------------------


def _menu_pc(pc) -> Path:
    """LACT is in the system's app menu; returns where the user's own entry for it goes."""
    src = pc.app / "src/corecycler"
    for part in ("power/companion.py", "config/paths.py"):
        for f in (src / part, src / "__init__.py", (src / part).with_name("__init__.py")):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("")
        shutil.copy(SCRIPT.parent / "src/corecycler" / part, src / part)
    system = pc.system / "usr/share/applications"
    system.mkdir(parents=True)
    (system / LACT_ENTRY).write_text("[Desktop Entry]\nName=LACT\n")
    pc.env["XDG_DATA_DIRS"] = str(system.parent)
    return pc.home / ".local/share/applications" / LACT_ENTRY


@pytest.mark.parametrize("deb", [True, False])
def test_a_lact_that_zenwatt_installs_gets_no_menu_entry_until_uninstall(pc, deb):
    _card_pc(pc)
    entry = _menu_pc(pc)
    if deb:  # the package has no src folder
        (pc.app / "src/corecycler").rename(pc.app / "corecycler")
    r = pc.run("card yes")
    assert r.returncode == 0 and "no icon in your app menu" in r.stdout and "app menu was not" not in r.stderr
    assert "NoDisplay=true" in entry.read_text()
    r = pc.run("uninstall")
    assert r.returncode == 0 and "LACT is in your app menu again" in r.stdout and not entry.exists()


def test_the_data_folder_named_by_the_user_is_used(pc, tmp_path):
    _card_pc(pc)
    entry = _menu_pc(pc)
    data = tmp_path / "data"
    assert pc.run("card yes", XDG_DATA_HOME=str(data)).returncode == 0
    assert (data / "applications" / LACT_ENTRY).exists() and not entry.exists()


def test_a_lact_that_was_there_keeps_its_menu_entry(pc):
    _card_pc(pc)
    entry = _menu_pc(pc)
    (pc.system / "usr/bin").mkdir(parents=True, exist_ok=True)
    (pc.system / "usr/bin/lact").write_text("theirs")
    (pc.system / "usr/bin/lact").chmod(0o755)
    assert "already installed" in pc.run("card yes").stdout and not entry.exists()


def test_a_menu_entry_of_the_user_survives_install_and_uninstall(pc):
    _card_pc(pc)
    entry = _menu_pc(pc)
    entry.parent.mkdir(parents=True)
    entry.write_text("mine")
    r = pc.run("card yes")
    assert r.returncode == 0 and "is your own" in r.stdout and "no icon" not in r.stdout
    assert pc.run("uninstall").returncode == 0 and entry.read_text() == "mine"


def test_the_fans_step_installs_the_service_alone(pc):
    _fans_pc(pc, "nothing")
    assert pc.run("fans").returncode == 0
    asked = [line.split()[2:] for line in pc.log.read_text().splitlines() if line.startswith("apt-get install")]
    assert ["-y", "coolercontrold"] in asked and not any("coolercontrol" in a for a in asked)


def _fans_app_pc(pc, fault: str = "", offered: bool = True) -> Path:
    """CoolerControl's service is there; returns its desktop app, which apt can add."""
    _fans_pc(pc, "nothing")
    app = pc.system / "usr/bin/coolercontrol"
    app.parent.mkdir(parents=True)
    app.with_name("coolercontrold").write_text("")
    app.with_name("coolercontrold").chmod(0o755)
    put = f"echo > {app}; chmod 755 {app}"
    result = {"apt": "exit 100", "other package": f"{put}; exit 100"}.get(fault, put)
    pc.tool("apt-get", f'echo "apt-get $*" >> {pc.log}; [ "$*" != "install -y coolercontrol" ] || {{ {result}; }}')
    pc.tool("apt-cache", f"echo '  Candidate: {'5.2.1' if offered else '(none)'}'")
    return app


@pytest.mark.parametrize("offered", [True, False])
@pytest.mark.parametrize("fault", ["", "apt", "other package"])
def test_the_desktop_app_is_added_and_a_failure_keeps_the_service(pc, fault, offered):
    app = _fans_app_pc(pc, fault, offered)
    r = pc.run("fans-app")
    assert (r.returncode == 0) is (fault != "apt") is app.exists(), r.stderr
    assert ("could not be installed" in r.stderr) is (fault == "apt")
    assert (pc.system / SOURCE).exists() is (pc.system / KEY).exists() is (not offered and fault != "apt")
    assert app.with_name("coolercontrold").exists()


def test_a_failed_desktop_app_keeps_the_package_source_of_the_service(pc):
    text = _fans_source(pc)
    (pc.system / SOURCE).write_text(text)
    shutil.rmtree(pc.system / "usr/bin", ignore_errors=True)
    _fans_app_pc(pc, "apt", offered=False)
    assert pc.run("fans-app").returncode != 0
    assert (pc.system / SOURCE).read_text() == text and (pc.system / KEY).exists()


def test_the_desktop_app_needs_the_service_and_is_installed_once(pc):
    app = _fans_app_pc(pc)
    app.write_text("theirs")
    app.chmod(0o755)
    r = pc.run("fans-app")
    assert r.returncode == 0 and "already installed" in r.stdout and _asked_for_nothing(pc)
    shutil.rmtree(app.parent)
    r = pc.run("fans-app")
    assert r.returncode != 0 and "install.sh fans" in r.stderr and _asked_for_nothing(pc)


@pytest.mark.parametrize("desktop", [True, False])
def test_uninstall_names_only_the_packages_that_are_there(pc, desktop):
    app = _fans_app_pc(pc)
    if desktop:
        app.write_text("")
        app.chmod(0o755)
    said = pc.run("uninstall").stdout
    assert ("sudo apt remove coolercontrol coolercontrold\n" in said) is desktop
    assert ("sudo apt remove coolercontrold\n" in said) is not desktop


def test_an_unknown_step_names_the_ones_there_are(pc):
    r = pc.run("crad")
    assert r.returncode != 0 and " fans-app, fan-driver, card," in r.stderr


# --- run again, stopped halfway, after an upgrade of the system ------------------


def _app_pc(pc, tmp_path) -> Path:
    """The app step with a stand-in python3 of version 3.14; returns the .venv folder."""
    (pc.app / "assets").mkdir()
    shutil.copy(SCRIPT.parent / "assets/corecycler.desktop", pc.app / "assets")
    (pc.app / "assets/icon.svg").write_text("<svg/>")
    made = tmp_path / "made"  # what "python3 -m venv" puts there
    made.mkdir()
    (made / "python").write_text('#!/bin/bash\n[ "$1" != -c ] || echo 3.14\n')
    (made / "corecycler").write_text("#!/bin/bash\necho launcher\n")
    for f in made.iterdir():
        f.chmod(0o755)
    venv = pc.app / ".venv"
    pc.tool(
        "python3",
        f'if [ "$1" = -c ]; then echo 3.14; exit; fi\necho "python3 $*" >> {pc.log}\n'
        f"mkdir -p {venv}/bin {venv}/lib/python3.14; cp {made}/* {venv}/bin\n"
        f"echo 'home = /usr/bin' > {venv}/pyvenv.cfg",
    )
    return venv


def _venv(venv: Path, version: str, works: bool = True) -> None:
    (venv / "bin").mkdir(parents=True)
    (venv / f"lib/python{version}").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    for name, body in (("python", f'[ "$1" != -c ] || echo {version}'), ("corecycler", "echo launcher")):
        (venv / "bin" / name).write_text(f"#!/bin/bash\n{body if works else 'exit 1'}\n")
        (venv / "bin" / name).chmod(0o755)


@pytest.mark.parametrize("state", ["fits", "older", "gone", "broken", "mixed", "no pip", "no cfg"])
def test_the_app_folder_is_rebuilt_only_when_its_python_does_not_fit(pc, tmp_path, state):
    venv = _app_pc(pc, tmp_path)
    _venv(venv, "3.12" if state in ("older", "gone") else "3.14", works=state != "broken")
    if state == "gone":  # the upgrade removed the Python it points to
        (venv / "bin/python").unlink()
        (venv / "bin/python").symlink_to(tmp_path / "python3.12")
    if state == "mixed":
        (venv / "lib/python3.12").mkdir()
    if state == "no pip":
        (venv / "bin/python").write_text('#!/bin/bash\n[ "$1" != -m ] || exit 1; echo 3.14\n')
    r = pc.run("app") if state != "no cfg" else None
    if r is None:  # then its python is the system's, and pip would work on the system
        (venv / "pyvenv.cfg").unlink()
        assert pc.run("app").returncode != 0
        return
    assert r.returncode == 0, r.stderr
    assert ("-m venv" in pc.log.read_text()) is (state != "fits")
    assert [d.name for d in (venv / "lib").iterdir()] == ["python3.14"]


@pytest.mark.parametrize("kind", ["link", "other files", "linked cfg"])
def test_a_folder_that_is_not_zenwatts_own_is_never_cleared(pc, tmp_path, kind):
    venv = _app_pc(pc, tmp_path)
    folder = tmp_path / "other" if kind == "link" else venv
    if kind == "link":
        _venv(folder, "3.12")
        venv.symlink_to(folder)
    else:
        folder.mkdir()
    (folder / "photo.jpg").write_text("mine")
    if kind == "linked cfg":
        (tmp_path / "their.cfg").write_text("home = /usr/bin\n")
        (venv / "pyvenv.cfg").symlink_to(tmp_path / "their.cfg")
    r = pc.run("app")
    assert r.returncode != 0 and "photo" not in r.stdout and str(venv) in r.stderr
    assert (folder / "photo.jpg").read_text() == "mine" and "venv" not in pc.log.read_text()


def test_clearing_that_is_stopped_halfway_can_go_on(pc, tmp_path):
    """The file that says whose folder it is goes last."""
    venv = _app_pc(pc, tmp_path)
    _venv(venv, "3.12")
    (venv / "lib/python3.12/locked").mkdir()
    (venv / "lib/python3.12/locked/file").write_text("")
    (venv / "lib/python3.12/locked").chmod(0o555)
    assert pc.run("app").returncode != 0 and (venv / "pyvenv.cfg").exists()
    (venv / "lib/python3.12/locked").chmod(0o755)
    assert pc.run("app").returncode == 0
    assert [d.name for d in (venv / "lib").iterdir()] == ["python3.14"]


def test_an_app_folder_on_another_disk_that_works_is_used(pc, tmp_path):
    venv = _app_pc(pc, tmp_path)
    _venv(tmp_path / "other", "3.14")
    venv.symlink_to(tmp_path / "other")
    assert pc.run("app").returncode == 0 and "-m venv" not in pc.log.read_text()


def test_an_app_folder_stopped_before_its_first_file_is_finished(pc, tmp_path):
    venv = _app_pc(pc, tmp_path)
    (venv / "bin").mkdir(parents=True)
    assert pc.run("app").returncode == 0 and (venv / "pyvenv.cfg").exists()


SOURCE = "etc/apt/sources.list.d/coolercontrol.sources"
KEY = "usr/share/keyrings/coolercontrol-archive-keyring.gpg"


def _fans_source(pc) -> str:
    """What the fans step writes."""
    _fans_pc(pc, "nothing")
    assert pc.run("fans").returncode == 0
    text = (pc.system / SOURCE).read_text()
    (pc.system / SOURCE).unlink()
    return text


@pytest.mark.parametrize("part", [0, 25, None])
def test_a_package_source_left_by_a_stopped_run_is_taken_back(pc, part):
    left = _fans_source(pc)[:part]
    pc.tool("apt-get", 'if [ "$1" = update ]; then exit 100; fi')
    (pc.system / SOURCE).write_text(left)
    assert pc.run("fans").returncode != 0
    assert not (pc.system / SOURCE).exists() and not (pc.system / KEY).exists()


@pytest.mark.parametrize("signal", ["INT", "HUP", "TERM"])
@pytest.mark.parametrize("at", ["curl", "apt-get install -y coolercontrold", "mv", "installed"])
def test_stopping_the_fans_step_leaves_nothing_behind(pc, at, signal):
    _fans_pc(pc, "nothing")
    group = '-- -"$(ps -o pgid= $$ | tr -d " ")"'
    # The password cannot be asked again after the terminal closed, and Ctrl+C is often pressed twice.
    stop = f"touch {pc.home}/gone; kill -{signal} {group}; sleep 5"
    pc.tool("sudo", f'[ ! -e {pc.home}/gone ] || exit 1; exec "$@"')
    pc.tool("rm", f'[ ! -e {pc.home}/gone ] || kill -{signal} {group}; exec /usr/bin/rm "$@"')
    program = pc.system / "usr/bin/coolercontrold"
    if at == "installed":
        program.parent.mkdir(parents=True)
        stop = f"echo > {program}; chmod 755 {program}; {stop}"
        at = "apt-get install -y coolercontrold"
    name, _, args = at.partition(" ")
    pc.tool(name, f'if [ -z "{args}" ] || [ "$*" = "{args}" ]; then {stop}; fi')
    # A test run in the background ignores Ctrl+C, and would hand that on.
    r = _run(["env", "--default-signal", "bash", str(pc.app / "install.sh"), "fans"], pc.env)
    assert r.returncode != 0
    left = [f.name for d in ("usr/share/keyrings", "etc/apt/sources.list.d") for f in (pc.system / d).iterdir()]
    assert left == ([Path(KEY).name, Path(SOURCE).name] if program.exists() else [])


def test_a_half_package_source_does_not_stop_the_first_step(pc):
    """apt refuses to do anything while one of its source files is broken."""
    (pc.system / SOURCE).write_text("Types: deb\nURIs: ht")
    pc.tool("apt-get", f"[ ! -e {pc.system / SOURCE} ] || exit 100")
    assert pc.run("deps").returncode == 0 and not (pc.system / SOURCE).exists()


def test_a_key_this_step_does_not_need_is_not_fetched(pc):
    (pc.system / SOURCE).write_text("Types: deb\nSigned-By: /my/key.gpg\n")
    _fans_pc(pc, "install")
    assert pc.run("fans").returncode != 0
    assert not (pc.system / KEY).exists() and (pc.system / SOURCE).exists()


@pytest.mark.parametrize("fault", ["key", "update", "install"])
def test_a_key_that_was_there_without_a_source_is_never_removed(pc, fault):
    """Nothing says that a stopped run left it, so it may be the user's."""
    _fans_pc(pc, fault)
    (pc.system / KEY).write_text("mine")
    assert pc.run("fans").returncode != 0
    assert (pc.system / KEY).read_text() == ("mine" if fault == "key" else "key\n")
    assert not (pc.system / SOURCE).exists()


def test_a_package_source_of_the_user_is_used_as_it_is(pc):
    text = _fans_source(pc) + "# mine\n"
    (pc.system / SOURCE).write_text(text)
    (pc.system / KEY).write_text("my key")
    assert pc.run("fans").returncode == 0
    assert (pc.system / SOURCE).read_text() == text and (pc.system / KEY).read_text() == "my key"


@pytest.mark.parametrize("where", ["sources.list.d/mine.list", "sources.list", "link"])
@pytest.mark.parametrize("fault", ["update", "nothing"])
def test_a_key_another_source_uses_stays(pc, tmp_path, where, fault):
    _fans_pc(pc, fault)
    (pc.system / KEY).write_text("theirs")
    source = tmp_path / "mine.list" if where == "link" else pc.system / "etc/apt" / where
    source.write_text(f"deb [signed-by={pc.system / KEY}] x y z\n")
    if where == "link":
        (pc.system / "etc/apt/sources.list.d/mine.list").symlink_to(source)
    assert (pc.run("fans").returncode == 0) is (fault == "nothing")
    assert (pc.system / KEY).read_text() == "theirs" and (pc.system / SOURCE).exists() is (fault == "nothing")


@pytest.mark.parametrize("change", ["Enabled: no", "comments", "second", None])
@pytest.mark.parametrize("state", ["running", "stopped", "not installed"])
def test_a_package_source_an_upgrade_switched_off_is_told_and_left(pc, change, state):
    text = _fans_source(pc)
    if change == "comments":
        text = "".join(f"# {line}\n" for line in text.splitlines())
    elif change == "second":  # another entry is off, not the one that counts
        text += "\nTypes: deb-src\nEnabled: no\n"
    elif change:
        text += change + "\n"
    (pc.system / SOURCE).write_text(text)
    if state != "not installed":
        (pc.system / "usr/bin").mkdir(parents=True)
        (pc.system / "usr/bin/coolercontrold").write_text("")
        (pc.system / "usr/bin/coolercontrold").chmod(0o755)
    if state == "stopped":
        on = pc.home / "on"
        pc.tool("systemctl", f'case "$1" in is-active) [ -e {on} ];; enable) touch {on};; esac')
    r = pc.run("fans")
    assert ("switched off" in r.stderr) is (change in ("Enabled: no", "comments"))
    assert (pc.system / SOURCE).read_text() == text


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_file_that_cannot_be_read_is_not_called_changed(pc):
    conf = _cores_pc(pc)
    modules = pc.system / "etc/modules-load.d/ryzen_smu.conf"
    modules.write_text("ryzen_smu\n")
    pc.built.touch()
    for f, step in ((conf, "cores"), (modules, "smu")):
        f.chmod(0)
        r = pc.run(step)
        assert r.returncode == 0 and "cannot be read" in r.stderr and "was changed" not in r.stderr
        f.chmod(0o644)


CORES = "etc/systemd/system/user@.service.d/50-zenwatt-cpuset.conf"


def _cores_pc(pc) -> Path:
    script = pc.app / "install.sh"
    script.write_text(script.read_text().replace("/sys/fs/cgroup", str(pc.system)))  # not set up yet
    assert pc.run("cores").returncode == 0
    pc.log.write_text("")
    return pc.system / CORES


@pytest.mark.parametrize("part", [0, 40, 75, None])
def test_a_half_written_core_locking_file_is_written_again(pc, part):
    conf = _cores_pc(pc)
    whole = conf.read_text()
    conf.write_text(whole[:part] if part is not None else "\0" * 90)  # a power cut can leave zeros
    r = pc.run("cores")
    assert r.returncode == 0 and conf.read_text() == whole and "Restart the PC once" in r.stdout
    assert "daemon-reload" in pc.log.read_text() and [f.name for f in conf.parent.iterdir()] == [conf.name]


def test_a_system_file_is_whole_and_readable_or_not_there(pc):
    conf = _cores_pc(pc)
    conf.unlink()
    script = pc.app / "install.sh"
    script.write_text("umask 077\n" + script.read_text())
    pc.tool("tee", 'printf "# Lets" > "$1"; exit 1')
    assert pc.run("cores").returncode != 0 and not conf.exists()
    (pc.bin / "tee").unlink()
    assert pc.run("cores").returncode == 0 and conf.stat().st_mode & 0o777 == 0o644


def test_core_locking_that_is_written_already_is_left_alone(pc):
    _cores_pc(pc)
    assert "Restart the PC once" in pc.run("cores").stdout and "sudo" not in pc.log.read_text()


LINES = ("Delegate=yes", "Delegate = Yes", "delegate=yes", "Delegate=pids Yes", "Delegate=pids")


@pytest.mark.parametrize("text", [*(f"[Service]\n{line}\n" for line in LINES), "# off\n", "link"])
def test_a_core_locking_file_the_user_changed_is_never_overwritten(pc, text):
    conf = _cores_pc(pc)
    conf.unlink()
    good = text.lower().replace(" ", "").endswith("delegate=yes\n") and "Delegate" in text
    if text == "link":
        conf.symlink_to("/dev/null")
    else:
        conf.write_text(text)
    r = pc.run("cores")
    assert r.returncode == 0 and "tee" not in pc.log.read_text() and " mv " not in pc.log.read_text()
    assert conf.is_symlink() if text == "link" else conf.read_text() == text
    assert ("Restart the PC once" in r.stdout) is good
    assert ("was changed" in r.stderr) is not good


@pytest.mark.parametrize("text", ["# ryzen_smu\nmine\n", "mine\nryzen_smu\r\n", "link"])
@pytest.mark.parametrize("built", [True, False])
def test_the_modules_file_of_the_user_is_never_overwritten(pc, tmp_path, built, text):
    conf = pc.system / "etc/modules-load.d/ryzen_smu.conf"
    if text == "link":
        conf.symlink_to("/dev/null")
    else:
        conf.write_bytes(text.encode())
    if built:
        pc.built.touch()
    r = pc.run("smu")
    assert r.returncode == 0
    assert conf.is_symlink() if text == "link" else conf.read_bytes() == text.encode()
    assert ("not load at start" in r.stderr) is ("\r" not in text)


NOTE = "# ZenWatt installed ryzen_smu "


@pytest.mark.parametrize("left", ["", NOTE[:14], NOTE + "11", NOTE + "1" * 40, NOTE + "1" * 40 + "\nryzen"])
def test_a_half_written_modules_file_is_finished(pc, left):
    pc.built.touch()
    conf = pc.system / "etc/modules-load.d/ryzen_smu.conf"
    conf.write_text(left)
    assert pc.run("smu").returncode == 0
    note = NOTE + "1" * 40 + "\n" if "1" * 40 in left else ""  # which version it was, when that is known
    assert conf.read_text() == note + "ryzen_smu\n"


@pytest.mark.parametrize("dkms", [True, False])
def test_packages_that_end_with_an_error_stop_only_without_dkms(pc, dkms):
    """Installing the kernel headers builds every driver, so another program's can make apt report an error."""
    pc.tool("apt-get", '[ "$1" = update ] || exit 100')
    if not dkms:
        (pc.bin / "dkms").unlink()
        for tool in "bash env dirname readlink id grep uname head sed tr cat basename".split():
            (pc.bin / tool).exists() or (pc.bin / tool).symlink_to(shutil.which(tool))
        pc.env["PATH"] = str(pc.bin)
    r = pc.run("smu")
    assert (r.returncode == 0) is dkms, r.stderr
    assert dkms or "could not be installed" in r.stderr


@pytest.mark.parametrize("works", [True, False])
def test_an_apt_error_of_another_package_stops_only_when_something_is_missing(pc, works):
    """apt reports an error at every install while a driver of another program is only half installed."""
    _fans_pc(pc, "nothing")
    program = pc.system / "usr/bin/coolercontrold"
    program.parent.mkdir(parents=True)
    got = f"echo > {program}; chmod 755 {program}" if works else ":"
    body = f'[ "$1" != update ] || exit 0; [ "$*" != "install -y coolercontrold" ] || {{ {got}; }}; exit 100'
    pc.tool("apt-get", body)
    r = pc.run("fans")
    assert (r.returncode == 0) is works and ("is running" in r.stdout) is works
    assert (pc.system / SOURCE).exists() is works and ("could not be installed" in r.stderr) is not works


@pytest.mark.parametrize("missing", [True, False])
def test_the_first_step_goes_on_when_everything_it_needs_is_there(pc, missing):
    pc.tool("apt-get", '[ "$1" = update ] || exit 100')
    pc.tool("python3", f"exit {int(missing)}")
    r = pc.run("deps")
    assert (r.returncode != 0) is missing and "apt" in r.stderr


def test_another_driver_that_does_not_build_does_not_stop_this_one(pc, tmp_path):
    line = 'echo "ryzen_smu/0.1.7: added"'
    pc.tool(
        "dkms",
        f'if [ "$1" = autoinstall ]; then touch {pc.built}; exit 11; fi\n'
        f'[ -e {pc.built} ] && echo "ryzen_smu/0.1.7, $(uname -r), x86_64: installed" || {line}',
    )
    r = pc.run("smu", RYZEN_SMU_REF="0" * 40)
    assert r.returncode == 0, r.stderr
    assert "dkms remove ryzen_smu/0.1.7 --all" in r.stderr


def test_the_checksums_are_those_lact_published():
    rows = re.findall(r'"(\w+ [\d.]+)"\) echo "(\S+) ([0-9a-f]{64})"', SCRIPT.read_text())
    assert 'CARD_VERSION="0.10.2"' in SCRIPT.read_text()
    assert rows == [
        ("ubuntu 24.04", "ubuntu-2404", "ee198a2582b851a746ce872200616dd9467f1b21d15986b86ec9a62f22d02b9d"),
        ("ubuntu 26.04", "ubuntu-2604", "7a71355c90f19050cb994996e9d771c7d82b2a0345eef1bac3c0524871a7f7e3"),
        ("debian 13", "debian-13", "899efdf0d0259119cc1f39e99c8427facd8888f8a99af57a1fd600b0d1e2c5a0"),
    ]


def test_settings_an_earlier_lact_left_are_told_before_and_after(pc):
    _card_pc(pc)
    saved = pc.system / "etc/lact/config.yaml"
    saved.parent.mkdir()
    saved.write_text("mine")
    assert f"saved in {saved} are used again" in pc.run("card", "n\n").stderr and _asked_for_nothing(pc)
    r = pc.run("all", "n\ny\n")
    assert f"{saved} are used again" in r.stderr and "LACT is running with any settings saved in" in r.stdout
    assert "changes nothing on the card" not in r.stdout and saved.read_text() == "mine"


@pytest.mark.parametrize("trace", ["etc/systemd/system/lactd.service", "run/lactd.sock"])
def test_a_lact_in_another_folder_is_found_by_its_service(pc, trace):
    _card_pc(pc)
    (pc.system / trace).parent.mkdir(parents=True, exist_ok=True)
    (pc.system / trace).write_text("theirs")
    for step in ("card yes", "all"):
        assert "LACT is already installed" in pc.run(step).stdout and _asked_for_nothing(pc)


def test_ctrl_c_during_apt_stops_the_card_step(pc):
    _card_pc(pc)
    pc.tool("apt-get", f'echo "apt-get $*" >> {pc.log}; exit 130')  # what a program stopped by Ctrl+C returns
    r = pc.run("card yes")
    assert r.returncode == 130 and pc.log.read_text().count("sudo") == 1


def _stopped_coolercontrol(pc) -> None:
    """Installed, and not running until it is enabled."""
    _fans_pc(pc, "nothing")
    daemon = pc.system / "usr/bin/coolercontrold"
    daemon.parent.mkdir()
    daemon.write_text("")
    daemon.chmod(0o755)
    on = pc.system / "on"
    look = f'[ "$1" != enable ] || touch {on}; [ "$1" != is-active ] || [ -e {on} ]'
    pc.tool("systemctl", f'echo "systemctl $*" >> {pc.log}; {look}')


@pytest.mark.parametrize("keys", [None, "n\nn\n"])
def test_the_full_install_does_not_start_a_stopped_coolercontrol_unasked(pc, keys):
    _stopped_coolercontrol(pc)
    (pc.system / "etc/apt/sources.list.d/coolercontrol.sources").write_text("Enabled: no\n")
    r = pc.run("all", keys)
    assert r.returncode == 0 and _asked_for_nothing(pc)
    assert "sudo systemctl enable --now coolercontrold" in r.stdout and "is running" not in r.stdout
    assert "coolercontrol.sources" in r.stderr  # its package source is off, so it gets no updates


def test_a_coolercontrol_install_that_was_cut_off_is_finished_on_a_yes(pc):
    _stopped_coolercontrol(pc)
    r = pc.run("all", "y\nn\n")
    assert r.returncode == 0 and "sudo systemctl enable --now coolercontrold" in pc.log.read_text()
    assert "CoolerControl is running" in r.stdout and "Fans tab" in r.stdout


@pytest.mark.parametrize("trace", ["masked", "socket"])
def test_what_a_removed_lact_leaves_is_not_taken_for_lact(pc, trace):
    _stopped_coolercontrol(pc)  # so no service is active
    if trace == "masked":
        (pc.system / "etc/systemd/system/lactd.service").symlink_to("/dev/null")
    else:
        (pc.system / "run").mkdir()
        (pc.system / "run/lactd.sock").write_text("")
    assert "already installed" not in pc.run("card").stdout and "LACT" not in pc.run("uninstall").stdout


def test_uninstall_does_not_send_apt_after_a_lact_that_apt_did_not_install(pc):
    lact = pc.system / "usr/local/bin/lact"
    lact.parent.mkdir(parents=True)
    lact.write_text("")
    lact.chmod(0o755)
    r = pc.run("uninstall")
    assert "- LACT, with" in r.stdout and "apt remove lact" not in r.stdout


def test_uninstall_says_first_that_it_is_done_and_that_the_rest_is_a_choice(pc):
    _installed(pc)
    _fans_app_pc(pc)
    lact = pc.system / "usr/bin/lact"
    lact.write_text("")
    lact.chmod(0o755)
    pc.tool("pkexec", "echo removed a file")
    r = pc.run("uninstall")
    said = r.stdout
    assert said.startswith("ZenWatt is uninstalled. You do not need to do anything else.\n"), r.stderr
    done, stays, optional = said.partition("What stays on this PC:")[0], *said.split("What stays on this PC:")[1].split(
        "Optional, only if you want to remove these too:"
    )
    assert "Removed: hardware access" in done and "- CoolerControl" in stays and "- LACT" in stays
    assert "sudo apt" not in done + stays and "before removing CoolerControl, set your fans to automatic" in optional
    assert "before removing LACT, set the graphics card to its defaults" in optional
    assert "removed a file" not in said and "\n    sudo apt remove lact\n" in optional


@pytest.mark.parametrize(
    ("step", "keys", "stops"),
    [
        ("card yes", None, "apt-get update"),
        ("card yes", None, "curl"),
        ("card yes", None, "apt-get install -y /tmp/"),  # the package itself is complete by then
        ("all", "n\ny\n", "curl"),
        ("all", "y\ny\n", "apt-get install -y coolercontrold"),
    ],
)
def test_ctrl_c_stops_everything_that_comes_after_it(pc, step, keys, stops):
    _card_pc(pc)
    script = pc.app / "install.sh"
    script.write_text(script.read_text().replace("install_cores() { :; }", "install_cores() { RESTART=yes; }"))
    for name in ("curl", "apt-get"):
        tool = pc.bin / name
        body = tool.read_text().split("\n", 1)[1]
        # The fans part runs in a shell of its own, which gets the signal too.
        both = "kill -TERM $PPID; " if "coolercontrol" in stops else ""
        stop = f'case "{name} $*" in "{stops}"*) echo STOPPED >> {pc.log}; {both}exit 130 ;; esac'
        tool.write_text(f"#!/bin/bash\n{stop}\n{body}")
    r = pc.run(step, keys)
    after = pc.log.read_text().split("STOPPED")[1]
    assert r.returncode == 130 and "is running" not in r.stdout
    assert not any(w in after for w in ("curl", "apt-get", " enable "))
    assert ("Last steps" in r.stdout) is (step == "all")  # what the finished steps still ask for


def test_ctrl_c_during_the_system_packages_stops_the_install(pc):
    pc.tool("apt-get", f'echo "apt-get $*" >> {pc.log}; [ "$1" != install ] || exit 130')
    assert pc.run("deps").returncode == 130
    pc.tool("apt-get", f'echo "apt-get $*" >> {pc.log}; exit 130')
    pc.log.write_text("")
    assert pc.run("smu").returncode == 130 and pc.log.read_text().count("sudo") == 1


@pytest.mark.parametrize("name", ["lact", "coolercontrold"])
def test_a_masked_service_gets_advice_that_works_and_no_question(pc, name):
    _stopped_coolercontrol(pc)
    unit = "lactd" if name == "lact" else name
    if name == "lact":
        (pc.system / "usr/bin/coolercontrold").rename(pc.system / "usr/bin/lact")
    pc.tool("systemctl", f'[ "$1" != is-enabled ] || [ "$2" != {unit} ] || echo masked; exit 1')
    r = pc.run("all", "n\nn\n")
    assert r.returncode == 0 and f"sudo systemctl unmask {unit} && sudo systemctl enable --now {unit}" in r.stdout
    assert "Start it" not in r.stderr and _asked_for_nothing(pc)


def test_the_question_to_start_coolercontrol_says_for_how_long(pc):
    _stopped_coolercontrol(pc)
    assert "Start it now and at every boot" in pc.run("all", "n\nn\n").stderr


def test_card_yes_tells_about_saved_settings_before_it_installs(pc):
    _card_pc(pc, "curl")
    folder = pc.system / "etc/lact"
    folder.mkdir()
    folder.chmod(0)  # they cannot be looked for, so they may be there
    r = pc.run("card yes")
    folder.chmod(0o755)
    assert r.returncode != 0 and "are used again" in r.stderr


def test_an_unknown_word_after_card_is_not_ignored(pc):
    _card_pc(pc)
    r = pc.run("card yse")
    assert r.returncode != 0 and "yse" in r.stderr and _asked_for_nothing(pc)


def _running(folder: Path) -> list[str]:
    """Programs with *folder* in their command line."""
    found = []
    for line in Path("/proc").glob("[0-9]*/cmdline"):
        with contextlib.suppress(OSError):  # it ended meanwhile
            if str(folder).encode() in (text := line.read_bytes()):
                found.append(text.replace(b"\0", b" ").decode(errors="replace"))
    return found


@pytest.mark.parametrize("keys", [None, "y\nn\n"])
def test_a_stand_in_that_hangs_does_not_outlive_its_run(pc, tmp_path, keys):
    _fans_pc(pc, "nothing")
    pc.tool("curl", f"echo > {tmp_path}/spinning; while :; do :; done")
    pc.limit = 1
    with pytest.raises(subprocess.TimeoutExpired):
        pc.run("all" if keys else "fans", keys)
    assert (tmp_path / "spinning").exists()
    deadline = time.monotonic() + 5
    while _running(tmp_path) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _running(tmp_path) == []


def test_a_stand_in_that_hangs_ends_by_itself_when_nothing_stops_it(pc):
    """As when the tests are killed: only the limit on processor time is left."""
    r = _run(["/bin/bash", "-c", "/bin/bash -c 'while :; do :; done'; echo ended $?"], pc.env, cpu=1)
    assert r.stdout in ("ended 137\n", "ended 152\n")  # stopped by that limit


def test_the_graphics_card_tab_installs_lact_as_root(pc):
    _card_pc(pc)
    entry = _menu_pc(pc)
    pc.tool("id", "echo 0")
    r = pc.run("card --as-root")
    log = pc.log.read_text()
    assert r.returncode == 0 and "LACT is running" in r.stdout, r.stderr
    assert not any(line.startswith("sudo ") for line in log.splitlines())
    assert "systemctl enable --now lactd" in log and not entry.exists()  # the menu is the user's: the app does it
    assert not Path(_package_folder(pc)).exists()


@pytest.mark.parametrize(("version", "works"), [("26.04", True), ("22.04", False)])
def test_the_card_check_says_whether_there_is_a_package(pc, version, works):
    _card_pc(pc)
    pc.system_is("ubuntu", version)
    r = pc.run("card-check")
    assert (r.returncode == 0) is works and _asked_for_nothing(pc)


# --- the update steps, run by the Updates window ---------------------------------------


def _update_pc(pc, package: str, have: str, apt: str = "works") -> None:
    """*package* is there as version *have*; apt then puts the version of the script in its place, or does not."""
    _card_pc(pc)
    pc.tool("id", "echo 0")
    now = pc.home / "version"
    now.write_text(have)
    pc.tool(
        "dpkg-query",
        f'[ "${{!#}}" = {package} ] && [ -s {now} ] || exit 1\n'
        f'case "$2" in *Version*) echo "install ok installed|$(cat {now})" ;; *) echo "install ok installed" ;; esac',
    )
    older = '[ "$2" != "$4" ] && [ "$(printf "%s\\n" "$2" "$4" | sort -V | head -n 1)" = "$2" ]'
    pc.tool("dpkg", f'[ "$1" = --compare-versions ] || {{ echo amd64; exit; }}\n{older}')
    put = {"works": f"echo 99 > {now}", "fails": "exit 100", "keeps": ":"}[apt]
    pc.tool("apt-get", f'echo "apt-get $*" >> {pc.log}; case "$*" in *.deb) {put} ;; esac')


@pytest.mark.parametrize(("step", "package"), [("card-update", "lact"), ("zensmu-update", "zensmu")])
def test_an_update_step_replaces_an_older_package(pc, step, package):
    _update_pc(pc, package, "0.1.0")
    r = pc.run(f"{step} --as-root")
    log = pc.log.read_text()
    assert r.returncode == 0 and "is installed" in r.stdout, r.stderr
    assert "sudo " not in log and re.search(rf"apt-get install -y /tmp/\S+/{package}[-_]\S+\.deb", log)
    assert ("systemctl restart lactd" in log) is (package == "lact")
    assert not Path(re.search(r" -o (/tmp/zenwatt-\w+\.\w+)/", log)[1]).exists()


@pytest.mark.parametrize(("step", "package"), [("card-update", "lact"), ("zensmu-update", "zensmu")])
@pytest.mark.parametrize("have", ["", "99.0"])
def test_an_update_step_adds_nothing_new_and_never_goes_back(pc, step, package, have):
    _update_pc(pc, package, have)
    r = pc.run(f"{step} --as-root")
    assert r.returncode == 0 and "left as it is" in r.stdout and "apt-get" not in pc.log.read_text()


@pytest.mark.parametrize(("step", "package"), [("card-update", "lact"), ("zensmu-update", "zensmu")])
@pytest.mark.parametrize("apt", ["fails", "keeps"])
def test_an_update_step_that_left_the_old_package_says_so(pc, step, package, apt):
    _update_pc(pc, package, "0.1.0", apt)
    r = pc.run(f"{step} --as-root")
    assert r.returncode != 0 and "did not replace the older" in r.stderr
    assert "systemctl restart" not in pc.log.read_text()
