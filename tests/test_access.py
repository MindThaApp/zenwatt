"""Hardware access without sudo: helper content, validation, detection, setup flow, gating."""

from __future__ import annotations

import ast
import hashlib
import io
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import corecycler.access as access
from corecycler.access import setup
from corecycler.access import zenwatt_helper as h
from corecycler.power import zensmu as zs

REAL_USE_HELPER = access.use_helper
HW, EXTREME, ADMIN = h.HW_PATH, h.EXTREME_PATH, h.ADMIN_PATH
ME = os.getuid()


class Runner:
    """subprocess.run stand-in that records argv (and stdin) and answers per first args."""

    def __init__(self, answers=None, default=(0, "", "")):
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []
        self.envs: list[dict | None] = []
        self.answers = answers or {}
        self.default = default

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        self.inputs.append(kw.get("input"))
        self.envs.append(kw.get("env"))
        for key, ans in self.answers.items():
            if tuple(argv[: len(key)]) == key:
                code, out, err = ans(argv) if callable(ans) else ans
                return subprocess.CompletedProcess(argv, code, out, err)
        code, out, err = self.default
        return subprocess.CompletedProcess(argv, code, out, err)


@pytest.fixture
def fake_group(monkeypatch):
    """Group zenwatt exists with our own gid (so chgrp works without root)."""
    entry = SimpleNamespace(gr_name="zenwatt", gr_gid=os.getgid(), gr_mem=["alice"])
    monkeypatch.setattr(h.grp, "getgrnam", lambda name: entry)
    return entry


def _sysfs(root: Path) -> None:
    smu = root / h.SMU
    smu.mkdir(parents=True)
    for f in ("smu_args", "rsmu_cmd", "mp1_smu_cmd", "hsmp_smu_cmd", "smn", "pm_table"):
        (smu / f).write_bytes(b"\0" * 24)
        (smu / f).chmod(0o644)
    rapl = root / "sys/class/powercap/intel-rapl:0"
    rapl.mkdir(parents=True)
    (rapl / "energy_uj").write_text("1")
    (rapl / "energy_uj").chmod(0o400)
    for c in (0, 1):
        cpu = root / f"sys/devices/system/cpu/cpu{c}"
        (cpu / "cpufreq").mkdir(parents=True)
        (cpu / "cpufreq/scaling_max_freq").write_text("5000000")
        (cpu / "cpufreq/scaling_max_freq").chmod(0o644)
        (cpu / "online").write_text("1")
        (cpu / "online").chmod(0o644)
    smt = root / "sys/devices/system/cpu/smt"
    smt.mkdir()
    (smt / "control").write_text("on")
    (smt / "control").chmod(0o644)
    for card, drv in (("card0", "i915"), ("card1", "amdgpu")):
        drvdir = root / "sys/bus/pci/drivers" / drv
        drvdir.mkdir(parents=True, exist_ok=True)
        dev = root / "sys/class/drm" / card / "device"
        dev.mkdir(parents=True)
        (dev / "driver").symlink_to(drvdir)
        for f in ("pp_od_clk_voltage", "power_dpm_force_performance_level"):
            (dev / f).write_text("x")
            (dev / f).chmod(0o644)


def _mode(p: Path) -> int:
    return p.stat().st_mode & 0o777


VERMEER_CPUINFO = "processor\t: 0\ncpu family\t: 25\nmodel\t\t: 33\nmodel name\t: AMD Ryzen 9 5950X\n\n"


# --- generated content --------------------------------------------------------


class TestContent:
    def test_rules_reference_only_the_installed_helper(self):
        for text in (h.UDEV_RULE_TEXT, h.PERMS_UNIT_TEXT, h.POLKIT_POLICY_TEXT, h.polkit_rules_text()):
            assert h.MARKER in text
            assert ".venv" not in text and "corecycler/main.py" not in text and "/home" not in text
        assert f"{HW} perms" in h.UDEV_RULE_TEXT and f"ExecStart={HW} perms" in h.PERMS_UNIT_TEXT

    def test_three_polkit_actions_only_the_admin_one_keeps_the_password(self):
        policy = h.POLKIT_POLICY_TEXT
        blocks = {}
        for action, path in ((h.ACTION_HW, HW), (h.ACTION_EXTREME, EXTREME), (h.ACTION_ADMIN, ADMIN)):
            assert f'"{action}"' in policy and f">{path}<" in policy
            blocks[action] = policy.split(f'<action id="{action}">', 1)[1].split("</action>", 1)[0]
        for action in (h.ACTION_HW, h.ACTION_EXTREME):  # beyond-safe writes ask every time
            assert "auth_admin_keep" not in blocks[action] and "<allow_active>auth_admin<" in blocks[action]
        assert blocks[h.ACTION_ADMIN].count("auth_admin_keep") == 3

    def test_rules_free_only_the_hardware_action(self):
        rules = h.polkit_rules_text()
        assert 'subject.isInGroup("zenwatt")' in rules
        assert "subject.local" not in rules and "subject.session" not in rules  # not a boundary
        assert h.ACTION_HW in rules and h.ACTION_ADMIN not in rules and h.ACTION_EXTREME not in rules
        assert "org.freedesktop.UPower.PowerProfiles.switch-profile" in rules

    def test_mailbox_smn_rapl_and_smt_are_not_granted(self):
        granted = " ".join(p for p, _, _ in h.PERM_FILES)
        for name in ("smu_args", "rsmu_cmd", "mp1_smu_cmd", "hsmp_smu_cmd", "smn", "energy_uj", "smt/control"):
            assert name not in granted
        assert "scaling_max_freq" in granted and "online" in granted

    def test_helper_is_stdlib_only_and_isolated(self):
        src = Path(h.__file__).read_text()
        assert src.startswith("#!/usr/bin/python3 -IS\n")
        mods = set()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Import):
                mods |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods.add((node.module or "").split(".")[0])
        assert mods <= set(sys.stdlib_module_names) | {"__future__"}

    def test_validation_regexes_use_fullmatch(self):
        src = Path(h.__file__).read_text()
        assert ".match(" not in src and ".search(" not in src

    def test_uninstalled_copy_has_no_role(self):
        r = subprocess.run(
            [sys.executable, "-I", "-S", h.__file__, "perms"], capture_output=True, text=True, timeout=30
        )
        assert r.returncode != 0 and "no role" in r.stderr

    def test_launcher_has_no_sudo_and_uses_sg_once(self):
        text = setup.launcher_script("$HOME/app", "$HOME/app/.venv/bin/python", {"CORECYCLER_TRUST_CO_WRITES": "1"})
        code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
        assert not any("sudo" in ln or "pkexec" in ln for ln in code)
        assert "exec sg zenwatt -c" in text and "ZENWATT_SG" in text
        assert subprocess.run(["bash", "-n"], input=text, text=True, timeout=10).returncode == 0


# --- program roles -----------------------------------------------------------


class TestRoles:
    def test_role_is_baked_in_and_undone_for_the_checksum(self):
        data = Path(h.__file__).read_bytes()
        baked = h.bake_role(data, "hw")
        assert h.role_line("hw") in baked and h.role_line(None) not in baked
        assert h.unbake_role(baked) == data
        with pytest.raises(h.HelperError):
            h.bake_role(baked, "admin")

    def test_bootstrap_bakes_the_same_role_line(self):
        import re

        none = re.search(r'none = (b".*")', setup.BOOTSTRAP).group(1)
        assert ast.literal_eval(none) == h.role_line(None)
        assert "sys.argv[0]" not in Path(h.__file__).read_text().split("def main(")[0]

    def test_symlink_named_admin_to_the_hw_copy_gets_hw_only(self, tmp_path, monkeypatch, capsys):
        real = tmp_path / "zenwatt-hw"
        real.write_bytes(h.bake_role(Path(h.__file__).read_bytes(), "hw"))
        link = tmp_path / "x" / "zenwatt-admin"
        link.parent.mkdir()
        link.symlink_to(real)
        monkeypatch.setattr(h.os, "geteuid", lambda: 0)
        paths = {"hw": str(real), "extreme": "/nope/e", "admin": "/nope/a"}
        assert h.main(["install"], str(link), role="hw", paths=paths, file=str(link)) == 1
        assert "not allowed for hw" in capsys.readouterr().err
        # a copy claiming another role is refused unless it runs from that role's own path
        assert h.main(["install"], str(link), role="admin", paths=paths, file=str(link)) == 1
        assert "runs only as /nope/a" in capsys.readouterr().err

    def test_symlinked_copy_refuses_end_to_end(self, tmp_path):
        real = tmp_path / "zenwatt-hw"
        real.write_bytes(h.bake_role(Path(h.__file__).read_bytes(), "hw"))
        link = tmp_path / "zenwatt-admin"
        link.symlink_to(real)
        argv = [sys.executable, "-I", "-S", str(link), "install"]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        assert r.returncode == 1 and f"runs only as {HW}" in r.stderr

    @pytest.mark.parametrize(
        ("role", "cmd"),
        [
            ("hw", "install"),
            ("hw", "system-install"),
            ("hw", "systemctl"),
            ("hw", "zensmu-persist"),
            ("extreme", "smu"),
            ("extreme", "install"),
            ("admin", "smu"),
            ("admin", "zensmu"),
            ("admin", "igpu-target"),
            ("extreme", "igpu-target"),
        ],
    )
    def test_each_program_runs_only_its_own_commands(self, role, cmd, tmp_path):
        with pytest.raises(h.HelperError):
            h.dispatch(role, cmd, ["x"], tmp_path)

    def test_allow_extreme_only_through_the_extreme_program(self):
        argv = [*zs.co_set_args(all_core=-10), "-y", "--allow-extreme"]
        with pytest.raises(h.HelperError):
            h.validate_zensmu_args(argv)
        assert h.validate_zensmu_args(argv, extreme=True) == argv


# --- argument validation --------------------------------------------------------


class TestValidation:
    @pytest.mark.parametrize(
        "args",
        [
            zs.co_set_args(all_core=-10),
            zs.co_set_args(per_core={0: -5, 7: -20}, igpu=-3),
            zs.pbo_set_args({"ppt": 120, "fmax": 5100, "scalar": 2.5}),
            zs.apu_set_args({"stapm": 85, "fast": 120.5, "mode": "power-saving"}),
            zs.shaper_set_args(freq="max", temps={"low": -3, "high": -1}),
            zs.CO_RESET,
            zs.PBO_RESET,
            zs.ROLLBACK,
            zs.RESET_STOCK,
        ],
    )
    def test_app_writes_pass(self, args):
        argv = [*args, "-y", "-q"]
        assert h.validate_zensmu_args(argv) == argv

    @pytest.mark.parametrize(
        "args",
        [
            [],
            ["persist", "enable"],
            ["profile", "save", "/etc/shadow"],
            ["co", "set", "--sysfs-path", "/tmp/x"],
            ["co", "set", "--all", "1; rm -rf /"],
            ["co", "set", "--all", "-5\n"],
            ["co", "set", "--core", "0=-5,../x"],
            ["apu", "set", "--mode", "turbo"],
            ["pbo", "set", "--ppt", "1e9"],
        ],
    )
    def test_everything_else_is_refused(self, args):
        with pytest.raises(h.HelperError):
            h.validate_zensmu_args(args)

    def test_systemctl_only_app_units(self):
        assert h.validate_systemctl_args(["enable", "--now", "corecycler-igpu-clock-check.timer"])
        for bad in (["enable", "sshd.service"], ["mask", "corecycler-x.service"], ["enable", "corecycler-x.service\n"]):
            with pytest.raises(h.HelperError):
                h.validate_systemctl_args(bad)

    def test_system_paths_cover_the_installers_only(self):
        from corecycler.power import boot_profile, igpu_boot

        for p in (igpu_boot._SCRIPT, boot_profile._CONF, f"etc/systemd/system/{igpu_boot._TIMER}"):
            assert h.SYSTEM_FILE.fullmatch(p)
        for bad in ("etc/passwd", "etc/sudoers.d/corecycler", "etc/corecycler/a/b.conf", "etc/corecycler/x.conf\n"):
            assert not h.SYSTEM_FILE.fullmatch(bad)


# --- SMU allowlist -------------------------------------------------------------------


class TestSmu:
    def test_table_matches_the_app_command_sets(self):
        from corecycler.smu import commands as c

        assert tuple((f, lo, hi, g.name) for f, lo, hi, g in c._MODEL_TABLE) == h.SMU_MODELS
        for gen, cs in c.COMMAND_SETS.items():
            co_range, ops, fuse = h.SMU_TABLE[gen.name]
            assert tuple(co_range) == tuple(cs.co_range)
            kinds = {(mb, cmd): k for mb, cmd, k in ops}
            if cs.set_co_cmd is not None:
                assert kinds[(cs.mailbox, cs.set_co_cmd)] == "co_set"
            if cs.set_ppt_cmd is not None:
                assert kinds[("rsmu", cs.set_ppt_cmd)] == "limit"
            want = None if cs.core_fuse_addr is None else (cs.core_fuse_addr, cs.core_fuse_die_wide)
            assert (None if fuse is None else tuple(fuse)) == want

    def _cpu(self, root, codename, cpuinfo=VERMEER_CPUINFO):
        (root / "proc").mkdir(exist_ok=True)
        (root / "proc/cpuinfo").write_text(cpuinfo)
        (root / h.SMU).mkdir(parents=True, exist_ok=True)
        (root / h.SMU / "codename").write_text(f"{codename}\n")

    def test_generation_needs_a_known_driver_codename(self, tmp_path):
        self._cpu(tmp_path, 12, VERMEER_CPUINFO.replace("5950X", "5800X3D"))
        assert h.cpu_generation(tmp_path) == "ZEN3D_WARHOL"
        self._cpu(tmp_path, 12)
        assert h.cpu_generation(tmp_path) == "ZEN3_VERMEER"
        self._cpu(tmp_path, 2)  # Renoir: cpuinfo IDs would say Matisse
        assert h.cpu_generation(tmp_path) is None
        self._cpu(tmp_path, 26)  # codename and cpuinfo disagree
        assert h.cpu_generation(tmp_path) is None
        (tmp_path / h.SMU / "codename").write_text("12; x")
        assert h.cpu_generation(tmp_path) is None
        renoir = "cpu family\t: 23\nmodel\t\t: 96\nmodel name\t: AMD Ryzen 7 4800U\n\n"
        self._cpu(tmp_path, 2, renoir)
        assert h.cpuinfo_generation(tmp_path) == "ZEN2_MATISSE" and h.cpu_generation(tmp_path) is None

    def test_codenames_map_to_known_generations(self):
        from corecycler.smu.commands import COMMAND_SETS

        names = {g.name for g in COMMAND_SETS}
        assert all(set(gens) <= names for gens in h.CODENAME_GENERATIONS.values())
        assert h.CODENAME_GENERATIONS[26] == ("ZEN5_STRIX_HALO",)

    @pytest.mark.skipif(not Path("/sys/kernel/ryzen_smu_drv/codename").exists(), reason="no ryzen_smu here")
    def test_this_machine_matches_what_the_app_uses(self):
        from corecycler.smu.commands import detect_generation

        info = h.cpuinfo_generation(Path("/"))
        assert info is not None and h.cpu_generation(Path("/")) == info
        fields = dict(
            line.split(":", 1)
            for line in Path("/proc/cpuinfo").read_text().split("\n\n")[0].splitlines()
            if ":" in line
        )
        fields = {k.strip(): v.strip() for k, v in fields.items()}
        app = detect_generation(int(fields["cpu family"]), int(fields["model"]), fields["model name"])
        assert app.name == info

    def test_co_and_limit_commands_are_range_checked(self):
        from corecycler.smu.commands import CPUGeneration, encode_co_arg, get_commands

        gen = CPUGeneration.ZEN3_VERMEER
        cs = get_commands(gen)
        lo, _hi = cs.co_range
        assert h.validate_smu(gen.name, cs.mailbox, cs.set_co_cmd, [encode_co_arg(3, lo, gen), 0, 0, 0, 0, 0])
        with pytest.raises(h.HelperError, match="out of range"):
            h.validate_smu(gen.name, cs.mailbox, cs.set_co_cmd, [encode_co_arg(3, lo - 1, gen), 0, 0, 0, 0, 0])
        assert h.validate_smu(gen.name, "rsmu", cs.set_ppt_cmd, [142000, 0, 0, 0, 0, 0]) == "limit"
        for bad in ([142001, 0, 0, 0, 0, 0], [0, 0, 0, 0, 0, 0], [142000, 1, 0, 0, 0, 0]):
            with pytest.raises(h.HelperError):
                h.validate_smu(gen.name, "rsmu", cs.set_ppt_cmd, bad)

    def test_unknown_commands_and_cpus_are_refused(self):
        with pytest.raises(h.HelperError, match="not allowed"):
            h.validate_smu("ZEN3_VERMEER", "rsmu", 0x01, [0] * 6)
        with pytest.raises(h.HelperError, match="no SMU commands"):
            h.validate_smu(None, "rsmu", 0x53, [0] * 6)

    def test_smn_only_the_fuse_addresses(self):
        addr, die_wide = h.SMU_TABLE["ZEN3_VERMEER"][2]
        allowed = h.smn_allowed("ZEN3_VERMEER")
        assert addr in allowed and addr + 4 not in allowed
        assert (addr + (1 << 25) in allowed) is not die_wide
        assert h.smn_allowed(None) == set()

    def test_smu_command_round_trip_on_fake_sysfs(self, tmp_path, capsys):
        from corecycler.smu.commands import CPUGeneration, get_commands

        ppt = get_commands(CPUGeneration.ZEN3_VERMEER).set_ppt_cmd
        _sysfs(tmp_path)
        (tmp_path / "run").mkdir()
        self._cpu(tmp_path, 12)
        assert h.cmd_smu(["rsmu", hex(ppt), "100000", "0", "0", "0", "0", "0"], tmp_path) == 0
        assert capsys.readouterr().out.split()[1:] == ["100000", "0", "0", "0", "0", "0"]  # fake file echoes
        with pytest.raises(h.HelperError):
            h.cmd_smu(["hsmp", hex(ppt), "0", "0", "0", "0", "0", "0"], tmp_path)
        with pytest.raises(h.HelperError):
            h.cmd_smn_read(["0x5D000"], tmp_path)

    def test_zensmu_runs_hold_the_smu_lock(self, tmp_path, monkeypatch):
        (tmp_path / "run").mkdir()
        held = []

        def fake_exec(argv):
            fd = os.open(tmp_path / h.SMU_LOCK, os.O_WRONLY)
            try:
                h.fcntl.flock(fd, h.fcntl.LOCK_EX | h.fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                os.close(fd)
            return 0

        monkeypatch.setattr(h, "_exec", fake_exec)
        monkeypatch.setattr(h, "find_tool", lambda name, root: "/usr/bin/zensmu")
        assert h.dispatch("hw", "zensmu", [*zs.CO_RESET, "-y"], tmp_path) == 0
        assert h.cmd_zensmu_profile_apply(["-y"], b"[target]\n", tmp_path, extreme=False) == 0
        assert held == [True, True]

    def test_driver_routes_through_helper(self, monkeypatch):
        from corecycler.smu import driver as drv
        from corecycler.smu.commands import CPUGeneration, get_commands

        monkeypatch.setattr(access, "use_helper", lambda root=None: Path(HW))
        monkeypatch.setattr(drv.os, "geteuid", lambda: 1000)
        cs = get_commands(CPUGeneration.ZEN3_VERMEER)
        smu = drv.RyzenSMU(cs)
        run = Runner({("pkexec", HW, "smn-read"): (0, "1234\n", "")}, default=(0, "1 7 0 0 0 0 0\n", ""))
        with (
            patch.object(drv.os, "access", return_value=False),
            patch("corecycler.access.setup.subprocess.run", side_effect=run),
        ):
            resp = smu._send_command(cs.set_co_cmd, (5,))
            assert resp.success and resp.args[0] == 7
            assert smu.read_smn(0x5D218) == 1234
            assert smu.check_writable()[0]
            assert smu.check_smn_readable()[0] is (drv.SYSFS_BASE / "smn").exists()
        assert run.calls[0] == ["pkexec", HW, "smu", cs.mailbox, hex(cs.set_co_cmd), "5", "0", "0", "0", "0", "0"]
        assert run.calls[1] == ["pkexec", HW, "smn-read", "0x5d218"]

    def test_smu_batch_checks_all_then_sends_under_one_lock(self, tmp_path, capsys):
        from corecycler.smu.commands import CPUGeneration, get_commands

        ppt = get_commands(CPUGeneration.ZEN3_VERMEER).set_ppt_cmd
        _sysfs(tmp_path)
        (tmp_path / "run").mkdir()
        self._cpu(tmp_path, 12)
        good = [f"rsmu {ppt:#x} {w * 1000} 0 0 0 0 0" for w in (90, 100, 110)]
        assert h.cmd_smu_batch("\n".join(good).encode(), tmp_path) == 0
        rows = capsys.readouterr().out.splitlines()
        assert [r.split()[1] for r in rows] == ["90000", "100000", "110000"]
        before = (tmp_path / h.SMU / "smu_args").read_bytes()
        bad = [*good[:2], f"rsmu {ppt:#x} 5000000 0 0 0 0 0"]
        with pytest.raises(h.HelperError):
            h.cmd_smu_batch("\n".join(bad).encode(), tmp_path)
        assert (tmp_path / h.SMU / "smu_args").read_bytes() == before  # nothing sent
        with pytest.raises(h.HelperError, match="1-64"):
            h.cmd_smu_batch("\n".join([good[0]] * 65).encode(), tmp_path)

    def test_driver_reads_and_writes_all_cores_in_batches(self, monkeypatch):
        from corecycler.smu import driver as drv
        from corecycler.smu.commands import CPUGeneration, encode_co_arg, get_commands

        monkeypatch.setattr(access, "use_helper", lambda root=None: Path(HW))
        monkeypatch.setattr(drv.os, "geteuid", lambda: 1000)
        gen = CPUGeneration.ZEN3_VERMEER
        smu = drv.RyzenSMU(get_commands(gen))

        def answer(argv):
            n = len(run.inputs[-1].splitlines())
            return 0, "".join(f"1 {encode_co_arg(c, -5, gen) & 0xFFFF} 0 0 0 0 0\n" for c in range(n)), ""

        run = Runner({("pkexec", HW, "smu-batch"): answer})
        with (
            patch.object(drv.os, "access", return_value=False),
            patch("corecycler.access.setup.subprocess.run", side_effect=run),
        ):
            assert smu.get_all_co_offsets(16) == dict.fromkeys(range(16), -5)
            assert smu.set_co_offsets(dict.fromkeys(range(16), -5)) == []
        assert [c[2] for c in run.calls] == ["smu-batch"] * 3  # read; write + read-back
        assert all(len(i.splitlines()) == 16 for i in run.inputs)

    def test_driver_failed_helper_call_fails_closed(self, monkeypatch):
        from corecycler.smu import driver as drv
        from corecycler.smu.commands import CPUGeneration, get_commands

        monkeypatch.setattr(access, "use_helper", lambda root=None: Path(HW))
        monkeypatch.setattr(drv.os, "geteuid", lambda: 1000)
        smu = drv.RyzenSMU(get_commands(CPUGeneration.ZEN3_VERMEER))
        with (
            patch.object(drv.os, "access", return_value=False),
            patch("corecycler.access.setup.subprocess.run", side_effect=Runner(default=(1, "", "not allowed"))),
        ):
            assert not smu._send_rsmu_command(0x53, (1,)).success
            assert smu.read_smn(0x5D218) is None


# --- install / uninstall / perms under a fake root -------------------------------------


class TestIgpuTarget:
    def test_hw_writes_the_target_and_pause_under_run(self, tmp_path, capsys):
        assert h.dispatch("hw", "igpu-target", ["2750"], tmp_path) == 0
        target = tmp_path / h.IGPU_TARGET
        assert target.read_text() == f"{h.APP_MARKER}\nTARGET=2750\n" and _mode(target) == 0o644
        h.dispatch("hw", "igpu-target", ["pause"], tmp_path)
        assert (tmp_path / h.IGPU_PAUSE).exists()
        h.dispatch("hw", "igpu-target", ["auto"], tmp_path)  # an Apply ends the pause
        assert not (tmp_path / h.IGPU_PAUSE).exists() and "TARGET=auto" in target.read_text()
        h.dispatch("hw", "igpu-target", ["pause"], tmp_path)
        h.dispatch("hw", "igpu-target", ["resume"], tmp_path)
        assert not (tmp_path / h.IGPU_PAUSE).exists() and "TARGET=auto" in target.read_text()

    @pytest.mark.parametrize(
        "bad", ["99", "10001", "-5", "2750.0", "0x100", "/etc/passwd", "auto\n", "AUTO", "2750 x", ""]
    )
    def test_only_a_number_in_range_or_a_fixed_word(self, tmp_path, bad):
        with pytest.raises(h.HelperError):
            h.dispatch("hw", "igpu-target", [bad], tmp_path)
        assert not (tmp_path / "run").exists()

    def test_one_value_only(self, tmp_path):
        with pytest.raises(h.HelperError):
            h.dispatch("hw", "igpu-target", ["2750", "2800"], tmp_path)

    def test_never_writes_through_a_link_or_over_a_foreign_file(self, tmp_path):
        run = tmp_path / h.RUN_DIR
        run.mkdir(parents=True)
        victim = tmp_path / "victim"
        victim.write_text("keep\n")
        (run / "igpu-target").symlink_to(victim)
        with pytest.raises(h.HelperError):
            h.set_igpu_target("2750", tmp_path)
        assert victim.read_text() == "keep\n"
        (run / "igpu-target").unlink()
        (run / "igpu-target").write_text("foreign\n")
        with pytest.raises(h.HelperError):
            h.set_igpu_target("2750", tmp_path)
        assert (run / "igpu-target").read_text() == "foreign\n"

    def test_never_follows_a_linked_run_folder(self, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (tmp_path / "run").mkdir()
        (tmp_path / h.RUN_DIR).symlink_to(elsewhere)
        with pytest.raises(h.HelperError):
            h.set_igpu_target("2750", tmp_path)
        assert list(elsewhere.iterdir()) == []

    def test_install_refreshes_only_our_igpu_script(self, tmp_path, fake_group):
        _sysfs(tmp_path)
        script = tmp_path / h.IGPU_SCRIPT
        script.parent.mkdir(parents=True)
        script.write_text(f"#!/bin/sh\n{h.APP_MARKER}\nold\n")
        with patch.object(h.grp, "getgrnam", return_value=fake_group):
            done = h.install("alice", tmp_path, Runner())
        assert script.read_text() == h.IGPU_APPLY_SCRIPT and _mode(script) == 0o755
        assert f"updated /{h.IGPU_SCRIPT}" in done
        script.write_text("#!/bin/sh\nsomeone else's\n")
        with patch.object(h.grp, "getgrnam", return_value=fake_group):
            h.install("alice", tmp_path, Runner())
        assert script.read_text() == "#!/bin/sh\nsomeone else's\n"

    def test_install_without_a_startup_cap_adds_no_script(self, tmp_path, fake_group):
        _sysfs(tmp_path)
        with patch.object(h.grp, "getgrnam", return_value=fake_group):
            h.install("alice", tmp_path, Runner())
        assert not (tmp_path / h.IGPU_SCRIPT).exists()


class TestInstall:
    def test_install_writes_everything_and_grants_only_the_listed_files(self, tmp_path, fake_group):
        _sysfs(tmp_path)
        run = Runner()
        with patch.object(h.grp, "getgrnam", side_effect=[KeyError("zenwatt")] + [fake_group] * 10):
            h.install("alice", tmp_path, run)
        assert ["groupadd", "--system", "zenwatt"] in run.calls
        assert ["usermod", "-a", "-G", "zenwatt", "alice"] in run.calls
        for rel in (h.UDEV_RULE, h.PERMS_UNIT, h.POLKIT_POLICY, h.POLKIT_RULES):
            assert h.MARKER in (tmp_path / rel).read_text() and _mode(tmp_path / rel) == 0o644
        assert h.polkit_rules_text() == (tmp_path / h.POLKIT_RULES).read_text()
        cpu0 = tmp_path / "sys/devices/system/cpu/cpu0"
        assert _mode(cpu0 / "cpufreq/scaling_max_freq") == 0o664
        assert _mode(tmp_path / h.SMU / "smu_args") == 0o644 and _mode(tmp_path / h.SMU / "smn") == 0o644
        assert _mode(tmp_path / "sys/class/powercap/intel-rapl:0/energy_uj") == 0o400
        assert _mode(tmp_path / "sys/devices/system/cpu/smt/control") == 0o644
        gpu = tmp_path / "sys/class/drm"
        assert _mode(gpu / "card1/device/pp_od_clk_voltage") == 0o664
        assert _mode(gpu / "card0/device/pp_od_clk_voltage") == 0o644  # not amdgpu

    def test_install_takes_back_version_one_grants(self, tmp_path, fake_group):
        _sysfs(tmp_path)
        (tmp_path / h.SMU / "smu_args").chmod(0o660)  # our gid already, as version 1 left it
        (tmp_path / "sys/devices/system/cpu/smt/control").chmod(0o664)
        with patch.object(h.os, "chown"):
            h.install("alice", tmp_path, Runner())
        assert _mode(tmp_path / h.SMU / "smu_args") == 0o644
        assert _mode(tmp_path / "sys/devices/system/cpu/smt/control") == 0o644

    def test_install_never_replaces_a_foreign_file(self, tmp_path, fake_group):
        rule = tmp_path / h.UDEV_RULE
        rule.parent.mkdir(parents=True)
        rule.write_text("# someone else's rule\n")
        with pytest.raises(h.HelperError):
            h.install("alice", tmp_path, Runner())
        assert rule.read_text() == "# someone else's rule\n"

    def test_a_refused_install_changes_nothing(self, tmp_path, fake_group):
        rules = tmp_path / h.POLKIT_RULES  # the last file written
        rules.parent.mkdir(parents=True)
        rules.write_text("// local\n")
        run = Runner()
        with pytest.raises(h.HelperError, match="nothing was set up"):
            h.install("alice", tmp_path, run)
        assert run.calls == [] and not (tmp_path / h.UDEV_RULE).exists()

    @pytest.mark.parametrize("earlier", [False, True])
    def test_a_refused_first_install_takes_its_programs_along(self, tmp_path, fake_group, earlier):
        for name in h.PROGRAMS:  # put there just before by the setup
            h.write_owned(tmp_path / h.LIB_DIR / name, f"# {h.MARKER}\n")
        if earlier:  # an update of a setup that works: its programs stay
            h.write_owned(tmp_path / h.UDEV_RULE, h.UDEV_RULE_TEXT)
        rules = tmp_path / h.POLKIT_RULES
        rules.parent.mkdir(parents=True)
        rules.write_text("// local\n")
        with pytest.raises(h.HelperError, match="nothing was set up"):
            h.install("alice", tmp_path, Runner())
        assert (tmp_path / h.LIB_DIR).exists() is earlier and rules.read_text() == "// local\n"

    def _boot_services(self, root):
        for rel in (*(f"{h.UNIT_DIR}/{u}" for u in h.APP_UNITS), *h.APP_FILES, h.PANIC_SUDOERS, h.IGPU_TARGET):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(f"{h.APP_MARKER}\n")

    def test_uninstall_leaves_no_boot_service_behind(self, tmp_path, fake_group):
        self._boot_services(tmp_path)
        foreign = tmp_path / h.UNIT_DIR / h.IGPU_UNIT
        foreign.write_text("[Unit]\nDescription=mine\n")
        for name in h.PROGRAMS:
            h.write_owned(tmp_path / h.LIB_DIR / name, f"# {h.MARKER}\n")
        run = Runner({("gpasswd",): (1, "", "database locked")})
        with patch.object(h.os, "chown"):
            done = h.uninstall("alice", tmp_path, run)
        assert [p.name for p in (tmp_path / h.UNIT_DIR).iterdir()] == [h.IGPU_UNIT]  # not ours: left alone
        assert ["systemctl", "disable", "--now", h.IGPU_UNIT] not in run.calls
        assert ["systemctl", "disable", "--now", h.TUNER_UNIT] in run.calls
        assert not (tmp_path / "etc/corecycler").exists() and not (tmp_path / h.IGPU_SCRIPT).parent.exists()
        assert not (tmp_path / h.PANIC_SUDOERS).exists() and not (tmp_path / h.IGPU_TARGET).exists()
        assert not (tmp_path / h.LIB_DIR).exists()  # also when the group could not be changed
        assert any("database locked" in line for line in done)

    def test_the_unit_list_covers_everything_the_app_installs(self):
        made = {
            *h.cpu_clock_units("alice", "/usr/bin/python3", "/opt/app/src"),
            *(Path(rel).name for rel, _, _ in h.render("igpu", ["2600", "5"])),
            h.TUNER_UNIT,
        }
        assert made <= {*h.APP_UNITS, *(Path(f).name for f in h.APP_FILES)}

    def test_uninstall_restores_and_removes_only_ours(self, tmp_path, fake_group):
        _sysfs(tmp_path)
        h.install("alice", tmp_path, Runner())
        h.write_owned(tmp_path / h.GROUP_CREATED, f"# {h.MARKER}\n")
        for name in h.PROGRAMS:
            (tmp_path / h.LIB_DIR / name).write_bytes(Path(h.__file__).read_bytes())
        foreign = tmp_path / h.LIB_DIR / "notes.txt"
        foreign.write_text("keep me")
        run = Runner()
        with patch.object(h.os, "chown"):  # restoring to root:root needs root
            h.uninstall("alice", tmp_path, run)
        for rel in (h.UDEV_RULE, h.PERMS_UNIT, h.POLKIT_POLICY, h.POLKIT_RULES, h.GROUP_CREATED):
            assert not (tmp_path / rel).exists()
        assert not any((tmp_path / h.LIB_DIR / n).exists() for n in h.PROGRAMS)
        assert foreign.read_text() == "keep me"
        assert _mode(tmp_path / "sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq") == 0o644
        assert ["gpasswd", "-d", "alice", "zenwatt"] in run.calls and ["groupdel", "zenwatt"] in run.calls

    def test_uninstall_keeps_a_group_it_did_not_create(self, tmp_path, fake_group):
        run = Runner()
        with patch.object(h.os, "chown"):
            h.uninstall("alice", tmp_path, run)
        assert ["groupdel", "zenwatt"] not in run.calls

    def test_caller_comes_from_pkexec_uid_never_root(self, monkeypatch):
        monkeypatch.delenv("PKEXEC_UID", raising=False)
        with pytest.raises(h.HelperError):
            h.caller()
        monkeypatch.setenv("PKEXEC_UID", "0")
        with pytest.raises(h.HelperError):
            h.caller()
        monkeypatch.setenv("PKEXEC_UID", str(ME))
        assert h.caller().pw_uid == ME


class TestTrustedPaths:
    def _tree(self, tmp_path):
        tool = tmp_path / "usr/bin/zensmu"
        tool.parent.mkdir(parents=True)
        tool.write_text("#!/bin/sh\n")
        for p in (tmp_path, tmp_path / "usr", tmp_path / "usr/bin"):
            p.chmod(0o755)
        tool.chmod(0o755)
        return tool

    def test_find_tool_checks_every_component(self, tmp_path):
        tool = self._tree(tmp_path)
        assert h.find_tool("zensmu", tmp_path, owner=ME) == str(tool)
        (tmp_path / "usr").chmod(0o777)
        with pytest.raises(h.HelperError):
            h.find_tool("zensmu", tmp_path, owner=ME)
        (tmp_path / "usr").chmod(0o755)
        with pytest.raises(h.HelperError):
            h.find_tool("zensmu", tmp_path, owner=ME + 1)  # not owned by the trusted owner

    def test_find_tool_refuses_a_symlink(self, tmp_path):
        tool = self._tree(tmp_path)
        real = tmp_path / "usr/bin/real"
        tool.rename(real)
        tool.symlink_to(real)
        with pytest.raises(h.HelperError):
            h.find_tool("zensmu", tmp_path, owner=ME)


class TestTemplates:
    TUNER = ["alice", "/home/a/.venv/bin/python", "/home/a/src", "1", "10", "CORECYCLER_MPRIME_BIN=/home/a/mprime"]

    def test_app_code_units_always_run_as_the_user(self):
        [(rel, text, mode)] = h.render("tuner", self.TUNER)
        assert rel == "etc/systemd/system/corecycler-tuner.service" and mode == 0o644
        assert "User=alice\nSupplementaryGroups=zenwatt\n" in text and text.count("User=") == 1
        for rel, text, _mode in h.render("cpu-clock", self.TUNER[:3]):
            if rel.endswith(".service"):  # the settle timer only starts the settle service
                assert "User=alice\nSupplementaryGroups=zenwatt\n" in text
            else:
                assert "ExecStart" not in text and f"Unit={h.CO_SETTLE_UNIT}" in text

    def test_root_units_run_only_the_fixed_igpu_script(self):
        files = {rel: text for rel, text, _ in h.render("igpu", ["2400", "5"])}
        assert files[h.IGPU_SCRIPT] == h.IGPU_APPLY_SCRIPT
        for rel, text in files.items():
            if rel.endswith(".service"):
                assert "User=" not in text and f"ExecStart=/{h.IGPU_SCRIPT}" in text
        assert len(h.render("igpu", ["2400", "0"])) == 4  # no check timer

    @pytest.mark.parametrize(
        ("kind", "fields"),
        [
            ("tuner", ["root", *TUNER[1:]]),
            ("tuner", ["alice", "/p\n[Service]\nUser=root", *TUNER[2:]]),
            ("tuner", ["alice", "python", *TUNER[2:]]),
            ("tuner", [*TUNER[:5], "LD_PRELOAD=/x/evil.so"]),
            ("tuner", [*TUNER[:5], "CORECYCLER_X_BIN=relative"]),
            ("tuner", [*TUNER[:3], "yes", "10"]),
            ("cpu-clock", ["alice", '/p/"q"', "/home/a/src"]),
            ("cpu-clock", ["alice", "/p/python", "/home/a/src", "extra"]),
            ("boot-conf", ["name\nSOURCE=/etc/shadow", "/x", "", ""]),
            ("boot-conf", ["", "/x", "", ""]),
            ("igpu", ["99999", "5"]),
            ("igpu", ["2400\n", "5"]),
            ("script", ["#!/bin/sh"]),
        ],
    )
    def test_unsafe_fields_and_unknown_kinds_are_refused(self, kind, fields):
        with pytest.raises(h.HelperError):
            h.render(kind, fields)

    def test_install_builds_files_for_the_caller_only(self, tmp_path):
        done = h.system_install("cpu-clock", self.TUNER[:3], tmp_path, caller_name="alice")
        assert len(done) == 4 and "User=alice" in (tmp_path / h.UNIT_DIR / h.CPU_CLOCK_UNIT).read_text()
        with pytest.raises(h.HelperError, match="runs as the user who installs it"):
            h.system_install("tuner", self.TUNER, tmp_path, caller_name="bob")
        foreign = tmp_path / h.IGPU_CONF
        foreign.parent.mkdir(parents=True)
        foreign.write_text("not ours")
        with pytest.raises(h.HelperError, match="not written"):
            h.system_install("igpu", ["2400", "5"], tmp_path, caller_name="alice")
        assert foreign.read_text() == "not ours" and not (tmp_path / h.IGPU_SCRIPT).exists()

    def test_app_and_helper_build_the_same_files(self):
        from corecycler.power import boot_profile, igpu_boot
        from corecycler.service_install import ServiceSpec, install_fields, unit_text

        spec = ServiceSpec(
            python="/home/a/.venv/bin/python",
            pythonpath="/home/a/src",
            owner="alice",
            trust_co_writes=True,
            co_reapply_minutes=10,
            tool_pins={"CORECYCLER_MPRIME_BIN": "/home/a/mprime", "LD_PRELOAD": "/x.so"},
        )
        assert h.render("tuner", install_fields(spec))[0][1] == unit_text(spec)
        units = boot_profile.units("/home/a/.venv/bin/python", "/home/a/src", "alice")
        assert {rel.rsplit("/", 1)[1]: t for rel, t, _ in h.render("cpu-clock", self.TUNER[:3])} == units
        assert igpu_boot.APPLY_SCRIPT == h.IGPU_APPLY_SCRIPT

    def test_tuner_service_never_runs_as_root(self):
        from corecycler.service_install import ServiceSpec, unit_text

        with pytest.raises(ValueError):
            unit_text(ServiceSpec(python="/usr/bin/python3", pythonpath="/opt/src", owner="root"))

    def test_app_sends_fields_never_text(self):
        from corecycler.systemd_files import SystemdManaged

        assert not hasattr(SystemdManaged, "_write_via_helper")
        assert "system-write" not in Path(h.__file__).read_text()


class TestSystemFiles:
    def test_remove_only_marked_files(self, tmp_path):
        h.system_install("igpu", ["2400", "0"], tmp_path, caller_name="alice")
        assert h.system_remove(h.IGPU_CONF, tmp_path) and not (tmp_path / h.IGPU_CONF).exists()
        with pytest.raises(h.HelperError):
            h.system_remove("etc/passwd", tmp_path)
        foreign = tmp_path / "etc/corecycler/y.conf"
        foreign.write_text("not ours")
        assert not h.system_remove("etc/corecycler/y.conf", tmp_path) and foreign.exists()

    def test_profile_apply_reads_stdin_only(self, tmp_path):
        with pytest.raises(h.HelperError, match="stdin"):
            h.cmd_zensmu_profile_apply(["-y"], b"", tmp_path, extreme=False)
        with pytest.raises(h.HelperError, match="extreme"):
            h.cmd_zensmu_profile_apply(["--allow-extreme"], b"x", tmp_path, extreme=False)
        with pytest.raises(h.HelperError):
            h.cmd_zensmu_profile_apply(["/home/a/p.toml"], b"x", tmp_path, extreme=False)
        big = SimpleNamespace(buffer=io.BytesIO(b"a" * (h.STDIN_MAX_BYTES + 1)))
        with patch.object(h.sys, "stdin", big), pytest.raises(h.HelperError):
            h.read_stdin()


# --- detection ---------------------------------------------------------------------


def _install_fake_helper(root: Path, data: bytes) -> None:
    lib = root / h.LIB_DIR
    lib.mkdir(parents=True)
    lib.chmod(0o755)
    for name, role in h.PROGRAMS.items():
        (lib / name).write_bytes(data + h.role_line(role))
        (lib / name).chmod(0o755)
    for rel in h.SETUP_FILES:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("")


class TestDetect:
    def _detect(self, root, monkeypatch, *, euid=1000, in_process=False, sha="x"):
        g = SimpleNamespace(gr_gid=4242, gr_mem=["alice"])
        monkeypatch.setattr(access.grp, "getgrnam", lambda n: g)
        groups = [1000, 4242] if in_process else [1000]
        return access.detect(root, euid=euid, groups=groups, user="alice", owner=ME, expected_sha=sha)

    def test_nothing_set_up_is_read_only(self, tmp_path, monkeypatch):
        monkeypatch.setattr(access.grp, "getgrnam", MagicMock(side_effect=KeyError))
        st = access.detect(tmp_path, euid=1000, groups=[1000], user="alice", owner=ME)
        assert not st.ready and not st.setup_done and st.summary.startswith("Read-only")

    def test_root_is_always_ready(self, tmp_path, monkeypatch):
        st = self._detect(tmp_path, monkeypatch, euid=0)
        assert st.ready and st.is_root

    def test_setup_done_needs_restart_until_the_group_is_active(self, tmp_path, monkeypatch):
        _install_fake_helper(tmp_path, b"helper")
        sha = hashlib.sha256(b"helper" + h.role_line(None)).hexdigest()
        assert self._detect(tmp_path, monkeypatch, sha=sha).needs_restart
        assert self._detect(tmp_path, monkeypatch, sha=sha, in_process=True).ready

    def test_other_helper_version_still_works_and_is_only_offered(self, tmp_path, monkeypatch):
        _install_fake_helper(tmp_path, b"old helper")
        st = self._detect(tmp_path, monkeypatch, sha=hashlib.sha256(b"new").hexdigest(), in_process=True)
        assert st.ready and st.update_available and "(another helper version is installed)" in st.summary
        monkeypatch.setattr(access, "source_protected", lambda: True)
        assert "(helper update available)" in st.summary

    def test_the_installed_version_is_read_from_the_helper_itself(self, tmp_path, monkeypatch):
        for n, (text, version, newer) in enumerate([(b"5", 5, False), (b"99", 99, True), (b"new", None, False)]):
            _install_fake_helper(tmp_path / str(n), b"# helper\nHELPER_VERSION = " + text + b"\n")
            st = self._detect(tmp_path / str(n), monkeypatch, in_process=True)
            assert (st.installed_version, st.installed_newer) == (version, newer)

    def test_a_setup_that_stopped_halfway_is_not_ready(self, tmp_path, monkeypatch):
        _install_fake_helper(tmp_path, b"helper")
        assert self._detect(tmp_path, monkeypatch, in_process=True).ready
        folder = (tmp_path / h.POLKIT_RULES).parent
        folder.chmod(0o000)  # a folder only polkit can look into: not a missing file
        assert self._detect(tmp_path, monkeypatch, in_process=True).ready
        folder.chmod(0o755)
        (tmp_path / h.POLKIT_RULES).unlink()
        st = self._detect(tmp_path, monkeypatch, in_process=True)
        assert not st.ready and not st.setup_done and "not set up" in st.summary

    def test_writable_or_incomplete_helper_is_not_trusted(self, tmp_path):
        _install_fake_helper(tmp_path, b"h")
        (tmp_path / h.LIB_DIR / "zenwatt-hw").chmod(0o777)
        assert access.installed_helper(tmp_path, owner=ME) is None
        (tmp_path / h.LIB_DIR / "zenwatt-hw").chmod(0o755)
        assert access.installed_helper(tmp_path, owner=ME) is not None
        (tmp_path / h.LIB_DIR / "zenwatt-admin").write_bytes(b"h" + h.role_line("hw"))  # wrong role baked
        assert access.installed_helper(tmp_path, owner=ME) is None
        (tmp_path / h.LIB_DIR / "zenwatt-admin").unlink()
        assert access.installed_helper(tmp_path, owner=ME) is None

    def test_use_helper_is_none_for_root(self, monkeypatch):
        monkeypatch.setattr(access.os, "geteuid", lambda: 0)
        assert REAL_USE_HELPER() is None

    def test_group_lookup_failure_is_not_ready(self, monkeypatch):
        monkeypatch.setattr(access.grp, "getgrnam", MagicMock(side_effect=KeyError))
        assert not access.detect(Path("/nonexistent"), euid=1000, groups=[], user="a").ready


# --- setup flow (pkexec mocked) -------------------------------------------------------------


class TestSetupFlow:
    def test_setup_runs_bootstrap_with_checksum_of_staged_file(self, monkeypatch):
        monkeypatch.setattr(setup.os, "geteuid", lambda: 1000)
        seen = {}

        def answer(argv):
            src = Path(argv[-1])
            seen["sha_ok"] = hashlib.sha256(src.read_bytes()).hexdigest() == argv[-2]
            seen["mode"] = src.parent.stat().st_mode & 0o777
            seen["src"] = src
            return 0, "added alice to zenwatt\n", ""

        run = Runner({("pkexec",): answer})
        ok, msg = setup.run_setup(run, which=lambda n: "/usr/bin/" + n)
        assert ok and "alice" in msg
        argv = run.calls[0]
        assert argv[:6] == ["pkexec", "/usr/bin/python3", "-I", "-S", "-c", setup.BOOTSTRAP]
        assert argv[-2] == access.helper_sha256() and len(argv) == 8
        assert seen["sha_ok"] and seen["mode"] == 0o700
        assert not seen["src"].exists() and not seen["src"].parent.exists()

    def test_as_root_runs_bootstrap_without_pkexec_for_the_invoking_user(self, monkeypatch):
        monkeypatch.setattr(setup.os, "geteuid", lambda: 0)
        run = Runner()
        with patch("corecycler.config.paths.invoking_uid", return_value=1000):
            ok, _ = setup.run_setup(run, which=lambda n: None)
        assert ok and run.calls[0][0] == "/usr/bin/python3" and run.envs[0]["PKEXEC_UID"] == "1000"

    def test_cancelled_password_prompt(self, monkeypatch):
        monkeypatch.setattr(setup.os, "geteuid", lambda: 1000)
        ok, msg = setup.run_setup(Runner(default=(126, "", "")), which=lambda n: "/usr/bin/" + n)
        assert not ok and "Not authorized" in msg

    def test_missing_pkexec_runs_nothing(self, monkeypatch):
        monkeypatch.setattr(setup.os, "geteuid", lambda: 1000)
        run = Runner()
        ok, msg = setup.run_setup(run, which=lambda n: None)
        assert not ok and "pkexec" in msg and not run.calls

    def test_bootstrap_refuses_a_wrong_checksum_before_touching_anything(self, tmp_path):
        src = tmp_path / "helper"
        src.write_bytes(b"evil")
        r = subprocess.run(
            [sys.executable, "-I", "-S", "-c", setup.BOOTSTRAP, "0" * 64, str(src)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode != 0 and "checksum mismatch" in r.stderr

    def test_uninstall_uses_the_admin_program(self, monkeypatch):
        monkeypatch.setattr(access, "installed_helper", lambda *a, **k: Path(HW))
        run = Runner(default=(0, "removed\n", ""))
        assert setup.run_uninstall(run) == (True, "removed")
        assert run.calls == [["pkexec", ADMIN, "uninstall"]]

    def test_an_older_helper_removes_the_boot_services_first(self, tmp_path, monkeypatch):
        TestInstall()._boot_services(tmp_path)
        monkeypatch.setattr(access, "installed_helper", lambda *a: Path(HW))
        monkeypatch.setattr(access, "installed_sha256", lambda *a: "older")
        run = Runner(default=(0, "removed", ""))
        assert setup.run_uninstall(run, tmp_path)[0]
        assert run.calls == [["pkexec", ADMIN, "batch"], ["pkexec", ADMIN, "uninstall"]]
        ran = []
        with patch.object(h, "find_tool", return_value="systemctl"):
            h.cmd_batch(run.inputs[0].encode(), tmp_path, "alice", run=lambda a, **k: ran.append(a) or Runner()(a))
        assert ["systemctl", "disable", "--now", h.TUNER_UNIT] in ran
        assert not list((tmp_path / h.UNIT_DIR).iterdir()) and not (tmp_path / h.BOOT_CONF).exists()
        TestInstall()._boot_services(tmp_path)
        run = Runner(default=(126, "", "cancelled"))
        ok, msg = setup.run_uninstall(run, tmp_path)
        assert not ok and "cancelled" in msg and len(run.calls) == 1

    def test_the_first_helpers_get_one_command_at_a_time(self, tmp_path, monkeypatch):
        TestInstall()._boot_services(tmp_path)
        own = tmp_path / h.UNIT_DIR / h.TUNER_UNIT
        own.write_text("[Unit]\nDescription=somebody else's\n")
        monkeypatch.setattr(access, "installed_helper", lambda *a: Path(HW))
        monkeypatch.setattr(access, "installed_sha256", lambda *a: "older")
        refused = (1, "", "zenwatt-helper: command not allowed for admin: batch")
        run = Runner({("pkexec", ADMIN, "batch"): refused}, default=(0, "removed", ""))
        assert setup.run_uninstall(run, tmp_path) == (True, "removed")
        assert run.calls[-1] == ["pkexec", ADMIN, "uninstall"]
        sent = [c[2:] for c in run.calls[1:-1]]
        assert {c[0] for c in sent} == {"systemctl", "system-remove"}
        assert not any(h.TUNER_UNIT in arg for c in sent for arg in c)  # not ours: left alone
        run = Runner({("pkexec", ADMIN, "batch"): refused}, default=(1, "", "no"))
        ok, msg = setup.run_uninstall(run, tmp_path)
        assert not ok and "nothing else was: no" in msg and len(run.calls) == 2

    def test_a_helper_between_the_two_leaves_out_what_it_does_not_know(self, tmp_path, monkeypatch):
        TestInstall()._boot_services(tmp_path)
        monkeypatch.setattr(access, "installed_helper", lambda *a: Path(HW))
        monkeypatch.setattr(access, "installed_sha256", lambda *a: "older")
        sent = []

        def run(argv, **kw):
            text = kw.get("input") or ""
            sent.append((argv[2], text))
            refused = "igpu-target-clear" in text
            err = "zenwatt-helper: command not allowed in a batch: igpu-target-clear" if refused else ""
            return subprocess.CompletedProcess(argv, int(refused), "" if refused else "removed", err)

        assert setup.run_uninstall(run, tmp_path) == (True, "removed")
        assert [c for c, _ in sent] == ["batch", "batch", "uninstall"]
        assert sent[1][1] and sent[0][1].startswith(sent[1][1])

    def test_a_helper_changed_after_it_was_shown_is_refused(self, monkeypatch):
        monkeypatch.setattr(setup.os, "geteuid", lambda: 1000)
        run = Runner()
        ok, msg = setup.run_setup(run, which=lambda n: "/usr/bin/" + n, expected_sha="0" * 64)
        assert not ok and "changed after" in msg and run.calls == []

    def test_the_command_line_shows_what_it_installs(self, monkeypatch, capsys):
        from corecycler import cli

        seen = {}
        monkeypatch.setattr(setup, "run_setup", lambda **kw: seen.update(kw) or (True, "ok"))
        monkeypatch.setattr(setup, "run_uninstall", lambda: (False, "no helper"))
        monkeypatch.setattr(access, "source_protected", lambda: False)
        assert cli.cmd_access(["setup"]) == 0 and cli.cmd_access(["remove"]) == cli.EXIT_REFUSED
        out = capsys.readouterr().out
        assert seen == {"expected_sha": access.helper_sha256()} and access.helper_sha256() in out
        assert setup.UNPROTECTED_NOTE in out
        monkeypatch.setattr(access, "source_protected", lambda: True)
        cli.cmd_access(["setup"])
        assert setup.UNPROTECTED_NOTE not in capsys.readouterr().out

    def test_restart_uses_sg(self, monkeypatch):
        monkeypatch.delenv("APPIMAGE", raising=False)
        monkeypatch.setattr(setup.shutil, "which", lambda name: "/usr/bin/sg")
        assert setup.restart_argv()[:3] == ["sg", "zenwatt", "-c"]

    def test_restart_without_sg_relaunches_plainly(self, monkeypatch):
        monkeypatch.delenv("APPIMAGE", raising=False)
        monkeypatch.setattr(setup.shutil, "which", lambda name: None)
        assert setup.restart_argv() == list(setup.sys.orig_argv)

    def test_launcher_skips_sg_when_missing(self):
        assert "command -v sg >/dev/null" in setup.LAUNCHER_TEMPLATE


# --- routing of privileged commands ------------------------------------------------------------


@pytest.fixture
def with_helper(monkeypatch):
    monkeypatch.setattr(access, "use_helper", lambda root=None: Path(HW))


class TestRouting:
    def _zen(self):
        z = zs.ZenSmu(binary="/usr/bin/zensmu")
        z.binary = lambda: "/usr/bin/zensmu"  # type: ignore[method-assign]
        return z

    def test_write_goes_through_the_hw_program(self, with_helper):
        with patch("corecycler.power.zensmu.subprocess.run", side_effect=Runner()) as run:
            assert self._zen().run_write(zs.co_set_args(igpu=-5))[0]
        argv = run.call_args[0][0]
        assert argv[:4] == ["pkexec", HW, "zensmu", "co"] and argv[-2:] == ["-y", "-q"]

    def test_allow_extreme_goes_to_the_extreme_program(self, with_helper):
        argv, stdin = zs.helper_write_argv([*zs.co_set_args(igpu=-5), "-y", "--allow-extreme"])
        assert argv[:3] == ["pkexec", EXTREME, "zensmu"] and stdin is None

    def test_preview_stays_unprivileged(self, with_helper):
        with patch("corecycler.power.zensmu.subprocess.run", side_effect=Runner()) as run:
            self._zen().run_write(zs.co_set_args(igpu=-5), preview=True)
        assert run.call_args[0][0][0] == "/usr/bin/zensmu"

    def test_profile_goes_on_stdin_and_persist_to_admin(self, with_helper, tmp_path):
        prof = tmp_path / "p.toml"
        prof.write_text("[target]\n")
        argv, stdin = zs.helper_write_argv(["profile", "apply", str(prof), "-y", "-q"])
        assert argv == ["pkexec", HW, "zensmu-profile-apply", "-y", "-q"] and stdin == "[target]\n"
        assert zs.helper_write_argv(["persist", "enable", "-y"]) == (
            ["pkexec", ADMIN, "zensmu-persist", "enable"],
            None,
        )

    def test_root_path_runs_zensmu_directly(self):
        # conftest: use_helper() is None, as for root or without the setup
        with patch("corecycler.power.zensmu.subprocess.run", side_effect=Runner()) as run:
            self._zen().run_write(zs.CO_RESET)
        assert run.call_args[0][0] == ["/usr/bin/zensmu", "co", "reset", "-y", "-q"]

    def test_boot_service_install_goes_through_the_admin_program(self, with_helper, monkeypatch):
        from corecycler.power.igpu_boot import IgpuBoot

        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        monkeypatch.setattr(IgpuBoot, "card_refusal", lambda _s: "")  # else the helper of this PC decides
        run = Runner({("pkexec",): (0, "", "")}, default=(1, "", ""))
        ok, msg = IgpuBoot(Path("/"), run=run).enable(2400, 5)
        assert ok, msg
        priv = [c for c in run.calls if c[0] == "pkexec"]
        assert {c[2] for c in priv} >= {"system-install", "systemctl"} and all(c[1] == ADMIN for c in priv)
        assert ["pkexec", ADMIN, "system-install", "igpu", "2400", "5"] in priv
        assert all(i is None for i in run.inputs)  # fields only, never file text
        assert not any(c[:3] == ["pkexec", ADMIN, "systemctl"] and c[3] == "is-enabled" for c in run.calls)

    def test_os_power_mode_falls_back_on_access_denied(self, with_helper):
        from corecycler.power import os_power_mode

        run = Runner(
            {("pkexec",): (0, "", "")},
            default=(1, "", "GDBus.Error:org.freedesktop.DBus.Error.AccessDenied: denied"),
        )
        with patch.object(os_power_mode, "_exe", return_value="/usr/bin/powerprofilesctl"):
            ok, _ = os_power_mode.set_mode("performance", run)
        assert ok and run.calls[-1] == ["pkexec", HW, "power-mode", "performance"]

    def test_os_power_mode_without_setup_says_so(self):
        from corecycler.power import os_power_mode

        run = Runner(default=(1, "", "AccessDenied"))
        with patch.object(os_power_mode, "_exe", return_value="/usr/bin/powerprofilesctl"):
            ok, msg = os_power_mode.set_mode("performance", run)
        assert not ok and "set up hardware access" in msg and len(run.calls) == 1

    def test_legacy_panic_sudoers_refused_without_root(self, monkeypatch):
        from corecycler import panic_shortcut

        monkeypatch.setattr(panic_shortcut.os, "geteuid", lambda: 1000)
        ok, msg = panic_shortcut.PanicSudoers(Path("/")).install("alice", "/usr/bin/python3")
        assert not ok and "Not needed" in msg


class TestKernelLog:
    def test_journal_fallback_when_dmesg_is_restricted(self):
        from corecycler.engine import detector

        journal = (
            "[  100.000000] kernel: boot line\n"
            "[  200.500000] kernel: [Hardware Error]: CPU:9 (1a:44:0) "
            "MC0_STATUS[Over|CE|MiscV|AddrV|-|-|SyndV|CECC|-|-|-]: 0xdc204000000d0175\n"
        )
        run = Runner({("journalctl",): (0, journal, "")}, default=(1, "", "Operation not permitted"))
        with (
            patch("corecycler.engine.detector.subprocess.run", side_effect=run),
            patch.object(detector.tools, "command_name", side_effect=lambda n: n),
        ):
            assert detector._get_dmesg_raw_timestamp() == 200.5
            lines = detector.read_kernel_log()
        assert lines[1].startswith("[  200.500000] [Hardware Error]: CPU:9")
        assert detector.classify_mce_line(lines[1].split("] ", 1)[1]) is not None


# --- GUI: dialog and read-only gating -------------------------------------------------------------

qt = pytest.importorskip("PySide6.QtWidgets")
import corecycler.gui.access_dialog as ad  # noqa: E402

REAL_ENSURE = ad.ensure_access


@pytest.fixture(scope="module")
def app():
    return qt.QApplication.instance() or qt.QApplication([])


def _state(**kw):
    base = dict(
        is_root=False,
        helper_installed=False,
        helper_current=False,
        group_exists=False,
        user_listed=False,
        process_in_group=False,
        smu_present=True,
        cpufreq_writable=True,
        msr_readable=False,
    )
    base.update(kw)
    return access.AccessState(**base)


READY = dict(helper_installed=True, helper_current=True, group_exists=True, user_listed=True, process_in_group=True)


class TestDialog:
    def test_explains_shows_source_and_offers_three_choices(self, app):
        dlg = ad.AccessSetupDialog(_state(), "apply a profile", background=False)
        assert "zenwatt" in dlg._intro.text() and "password" in dlg._intro.text()
        assert dlg._note.text() == ad.SECURITY_NOTE and "power/voltage" in dlg._note.text()
        assert access.helper_sha256() in dlg._source.text() and str(access.HELPER_SOURCE) in dlg._source.text()
        assert dlg.setup_btn.text() == "Set up" and dlg.later_btn.text() == "Not now"
        dlg.details_btn.click()
        details = dlg._details.toPlainText()
        assert HW in details and ADMIN in details and "CAP_SYS_RAWIO" in details

    def test_set_up_runs_pkexec_flow_then_offers_restart(self, app, monkeypatch):
        calls = []
        dlg = ad.AccessSetupDialog(_state(), background=False, run_setup=lambda: calls.append(1) or (True, "ok"))
        done = _state(helper_installed=True, helper_current=True, user_listed=True, group_exists=True)
        monkeypatch.setattr(access, "detect", lambda: done)
        dlg.setup_btn.click()
        assert calls == [1] and dlg.result_ok
        assert dlg.setup_btn.text() == "Restart ZenWatt" and "next login" in dlg._intro.text()

    def test_set_up_installs_only_the_copy_that_was_shown(self, app, monkeypatch, tmp_path):
        source = tmp_path / "helper.py"
        source.write_text("first")
        monkeypatch.setattr(access, "HELPER_SOURCE", source)
        monkeypatch.setattr(setup, "missing_tools", lambda *a: [])
        started = MagicMock()
        monkeypatch.setattr(setup.subprocess, "run", started)
        dlg = ad.AccessSetupDialog(_state(), background=False)
        assert setup.UNPROTECTED_NOTE in dlg._source.text()
        monkeypatch.setattr(access, "source_protected", lambda: True)
        assert setup.UNPROTECTED_NOTE not in ad.source_text()
        source.write_text("swapped while the window was open")
        dlg.setup_btn.click()
        started.assert_not_called()
        assert not dlg.result_ok and "changed after" in dlg._status.text()

    def test_failed_setup_stays_read_only(self, app):
        dlg = ad.AccessSetupDialog(_state(), background=False, run_setup=lambda: (False, "Not authorized"))
        dlg.setup_btn.click()
        assert not dlg.result_ok and "Not authorized" in dlg._status.text()

    def test_update_is_only_an_explicit_offer(self, app, monkeypatch):
        st = _state(**{**READY, "helper_current": False})
        monkeypatch.setattr(access, "detect", lambda: st)
        with patch.object(ad.AccessSetupDialog, "exec") as ex:
            assert REAL_ENSURE(None, "x")  # the installed helper keeps working: no prompt
        ex.assert_not_called()
        dlg = ad.AccessSetupDialog(st, background=False)
        assert dlg.setup_btn.text() == "Install update" and dlg.setup_btn.isVisibleTo(dlg)
        assert dlg._source.isVisibleTo(dlg) and "Continue automatically after a crash" in dlg._intro.text()
        current = ad.AccessSetupDialog(_state(**READY), background=False)
        assert not current.setup_btn.isVisibleTo(current)

    @pytest.mark.parametrize(
        ("installed", "says", "cards"),
        [
            (5, "version 5 is installed", True),
            (h.HELPER_VERSION, f"a different copy of version {h.HELPER_VERSION}", False),
            (None, "another version is installed", True),
        ],
    )
    def test_the_update_says_what_is_installed_and_what_can_fail(self, app, installed, says, cards):
        text = ad.update_intro(_state(**{**READY, "helper_current": False, "installed_version": installed}))
        assert says in text and "can be refused" in text
        assert ("separate graphics cards" in text) is cards
        assert ("used at boot" in text) is cards
        assert ("An older one" in text) is (installed is None)  # which it is, is not known
        text = ad.update_intro(_state(**{**READY, "helper_current": False, "installed_version": 7}))
        assert "separate graphics cards" in text and "used at boot" not in text

    def test_an_older_helper_is_not_offered_over_a_newer_one(self, app):
        newer = h.HELPER_VERSION + 1
        st = _state(**{**READY, "helper_current": False, "installed_version": newer})
        assert st.installed_newer and "newer than this ZenWatt" in st.summary
        dlg = ad.AccessSetupDialog(st, background=False)
        assert not dlg.setup_btn.isVisibleTo(dlg) and not dlg._source.isVisibleTo(dlg)
        assert dlg.remove_btn.isVisibleTo(dlg)
        assert f"version {newer}, newer than version {h.HELPER_VERSION}" in dlg._intro.text()
        assert "Remove setup" in dlg._intro.text()

    def test_a_newer_helper_is_explained_to_someone_outside_the_group_too(self, app):
        st = _state(helper_installed=True, group_exists=True, installed_version=h.HELPER_VERSION + 1)
        dlg = ad.AccessSetupDialog(st, background=False)
        assert "newer than version" in dlg._intro.text() and dlg.remove_btn.isVisibleTo(dlg)
        assert "read-only mode" in dlg._intro.text() and "keep working" not in dlg._intro.text()

    def test_the_command_does_not_put_an_older_helper_back_either(self, monkeypatch, capsys):
        from corecycler import cli

        st = _state(**{**READY, "helper_current": False, "installed_version": h.HELPER_VERSION + 1})
        monkeypatch.setattr(access, "detect", lambda: st)
        monkeypatch.setattr(setup, "run_setup", MagicMock(side_effect=AssertionError("installed")))
        assert cli.cmd_access(["setup"]) == cli.EXIT_REFUSED
        assert "access remove" in capsys.readouterr().err

    def test_the_offer_opens_the_window_and_the_main_note_follows(self, app, monkeypatch):
        shown = []
        monkeypatch.setattr(ad.AccessSetupDialog, "exec", lambda self: shown.append(self))
        monkeypatch.setattr(access, "detect", lambda: _state(**{**READY, "helper_current": False}))
        win = qt.QWidget()
        win.refresh_access_status = lambda: shown.append("note")
        page = qt.QWidget(win)
        for answer in (qt.QMessageBox.StandardButton.No, qt.QMessageBox.StandardButton.Yes):
            monkeypatch.setattr(ad.QMessageBox, "question", lambda *a, _r=answer: _r)
            ad.offer_update(page, "Title", "Why", "do this")
        assert len(shown) == 2 and shown[1] == "note"

    @pytest.mark.parametrize("restart", [True, False])
    def test_the_offer_says_when_a_new_login_has_to_come_first(self, app, monkeypatch, restart):
        asked = []
        state = _state(**{**READY, "helper_current": False, "installed_version": 6, "process_in_group": not restart})
        assert state.needs_restart is restart
        monkeypatch.setattr(access, "detect", lambda: state)
        monkeypatch.setattr(ad.access_setup, "can_switch_group", lambda: True)
        no = qt.QMessageBox.StandardButton.No
        monkeypatch.setattr(ad.QMessageBox, "question", lambda _p, _t, text: asked.append(text) or no)
        ad.offer_update(qt.QWidget(), "Title", "Why.", "do this")
        assert ("Restart ZenWatt or log in again first" in asked[0]) is restart
        monkeypatch.setattr(ad.access_setup, "can_switch_group", lambda: False)
        ad.offer_update(qt.QWidget(), "Title", "Why.", "do this")
        assert "Restart ZenWatt" not in asked[1] and ("Log out and in again first" in asked[1]) is restart
        monkeypatch.setattr(access, "detect", lambda: 1 / 0)
        ad.offer_update(qt.QWidget(), "Title", "Why.", "do this")
        assert asked[2].startswith("Why.")

    def test_restart_variant(self, app, monkeypatch):
        monkeypatch.setattr(ad.access_setup, "can_switch_group", lambda: True)
        restarted = []
        st = _state(helper_installed=True, helper_current=True, user_listed=True, group_exists=True)
        rs = ad.AccessSetupDialog(st, background=False, restart=lambda: restarted.append(1))
        rs.setup_btn.click()
        assert restarted == [1]

    def test_relogin_variant_without_sg(self, app, monkeypatch):
        monkeypatch.setattr(ad.access_setup, "can_switch_group", lambda: False)
        restarted = []
        st = _state(helper_installed=True, helper_current=True, user_listed=True, group_exists=True)
        rs = ad.AccessSetupDialog(st, background=False, restart=lambda: restarted.append(1))
        assert rs._intro.text() == ad.RELOGIN_INTRO and rs.setup_btn.text() == "OK"
        rs.setup_btn.click()
        assert restarted == []

    def test_remove_setup(self, app, monkeypatch):
        dlg = ad.AccessSetupDialog(_state(**READY), background=False, run_uninstall=lambda: (True, "removed"))
        assert dlg.remove_btn.isVisibleTo(dlg)
        monkeypatch.setattr(access, "detect", lambda: _state())
        dlg.remove_btn.click()
        assert "removed" in dlg._status.text()


class TestGate:
    def test_ready_passes_without_a_dialog(self, app, monkeypatch):
        monkeypatch.setattr(access, "detect", lambda: _state(is_root=True))
        with patch.object(ad.AccessSetupDialog, "exec") as ex:
            assert REAL_ENSURE(None, "x")
        ex.assert_not_called()

    def test_not_ready_shows_dialog_and_refuses(self, app, monkeypatch):
        monkeypatch.setattr(access, "detect", lambda: _state())
        with patch.object(ad.AccessSetupDialog, "exec", return_value=0) as ex:
            assert not REAL_ENSURE(None, "x")
        ex.assert_called_once()

    def test_lost_permissions_are_repaired(self, app, monkeypatch):
        monkeypatch.setattr(access, "detect", lambda: _state(**READY, cpufreq_writable=False))
        with patch.object(ad.access_setup, "repair_perms") as rep:
            assert REAL_ENSURE(None, "x")
        rep.assert_called_once()

    def test_read_only_blocks_a_zensmu_write(self, app, monkeypatch):
        from corecycler.gui.zensmu_tab import ZenSmuTab
        from corecycler.power.zensmu import ZenSmu

        monkeypatch.setattr(ad, "ensure_access", lambda parent, reason: False)
        zen = MagicMock(spec=ZenSmu)
        zen.available.return_value = True
        zen.telemetry.return_value = None
        zen.pbo_get.return_value = None
        zen.persist_status.return_value = None
        with patch("corecycler.gui.zensmu_tab.threading.Thread"):
            tab = ZenSmuTab(zen, capabilities=frozenset())
        assert tab._run_confirmed("APU limits", zs.CO_RESET) is False
        zen.run_write.assert_not_called()
