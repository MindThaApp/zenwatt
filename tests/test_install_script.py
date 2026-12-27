"""install.sh in a stand-in home: a copy of the script, with sudo, dkms and the like faked. Nothing is installed."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "install.sh"
FANS = ("/usr/share/keyrings", "/etc/apt/sources.list.d", "/usr/bin/coolercontrold")
REPO = "https://github.com/amkillam/ryzen_smu.git"
pytestmark = pytest.mark.skipif(
    not (SCRIPT.exists() and shutil.which("bash") and shutil.which("git") and shutil.which("make")),
    reason="needs install.sh, bash, git and make",
)


def _git(folder: Path, *args: str) -> str:
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(folder), *args]
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout.strip()


class Pc:
    def __init__(self, tmp: Path):
        self.home, self.bin, self.app = tmp / "home", tmp / "bin", tmp / "app"
        self.log, self.system = tmp / "log", tmp / "system"
        for d in (self.home, self.bin, self.app, self.system):
            d.mkdir()
        self.log.touch()
        text = SCRIPT.read_text()
        for real in ("/usr/local/lib/zenwatt", "/etc/modules-load.d", "/etc/systemd/system", "/etc/sudoers.d", *FANS):
            text = text.replace(real, str(self.system) + real)
        text = text.replace("/proc/cpuinfo", str(tmp / "cpuinfo"))
        (tmp / "cpuinfo").write_text("AuthenticAMD\n")
        etc = ("etc/modules-load.d", "etc/systemd/system", "etc/sudoers.d", "etc/apt/sources.list.d")
        for d in (*etc, "usr/share/keyrings"):
            (self.system / d).mkdir(parents=True)
        (self.app / "install.sh").write_text(text)
        note = f'echo "$(basename "$0") $*" >> {self.log}\n'
        self.tool("sudo", note + 'exec "$@"')
        for name in ("apt-get", "modprobe", "systemctl", "pkexec"):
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

    def run(self, step: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.app / "install.sh"), step],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )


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
    pc.tool("../app/.venv/bin/python", "exit 1")  # python is there, pip is not
    pc.tool("../app/.venv/bin/corecycler", "echo launcher")
    pc.tool("python3", f'[ "$1" = -c ] || {{ echo "$*" >> {pc.log}; printf "#!/bin/bash\\n" > {venv}/python; }}')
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
    bad = {"update": '"$1" = update', "install": '"$*" = "install -y coolercontrol"'}.get(fault, "a = b")
    pc.tool("apt-get", note + f"if [ {bad} ]; then exit 100; fi")
    pc.tool("systemctl", note + f'[ "$1" != "{fault}" ] || exit 1')


@pytest.mark.parametrize("fault", ["key", "update", "install", "enable", "is-active"])
def test_a_failed_fans_step_is_never_called_running(pc, fault):
    _fans_pc(pc, fault)
    alone = pc.run("fans")
    assert alone.returncode != 0 and "is running" not in alone.stdout
    every = pc.run("all")  # the other steps are done, so only a warning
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
    r = pc.run("all")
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
    r = pc.run("all")
    assert r.returncode == 0, r.stderr
    end = r.stdout[r.stdout.index("Last steps") :]
    assert ("mokutil --import" in end) is secure_boot
    assert ("Restart the PC once" in end) is not secure_boot  # one restart, never two
    if secure_boot:
        assert end.index("mokutil --import") < end.index("That one restart")
        assert "mokutil --import" in pc.run("smu").stderr  # and at once when only this step runs


def test_nothing_is_left_to_do_when_everything_works(pc):
    _fans_pc(pc, "nothing")
    assert "Last steps" not in pc.run("all").stdout
