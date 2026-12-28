import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from corecycler.power import igpu_boot
from corecycler.power.igpu_boot import APPLY_SCRIPT, MARKER, IgpuBoot
from tests.test_igpu_clock import make


class Runner:
    def __init__(self, rc=0):
        self.calls = []
        self.rc = rc

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        assert isinstance(argv, list) and kw.get("timeout")
        return SimpleNamespace(returncode=self.rc, stdout="", stderr="boom" if self.rc else "")


def p(root, rel):
    return root / rel


def test_enable_writes_files_and_calls_systemctl(tmp_path):
    run = Runner()
    ok, _ = IgpuBoot(tmp_path, run).enable(2400, 5)
    assert ok
    conf = p(tmp_path, "etc/corecycler/igpu-clock.conf")
    assert conf.read_text() == f"{MARKER}\nMAX_MHZ=2400\nCHECK_MINUTES=5\n"
    script = p(tmp_path, "usr/local/lib/corecycler/igpu-clock-apply.sh")
    assert stat.S_IMODE(script.stat().st_mode) == 0o755 and script.read_text() == APPLY_SCRIPT
    units = p(tmp_path, "etc/systemd/system")
    for name in (
        "corecycler-igpu-clock.service",
        "corecycler-igpu-clock-resume.service",
        "corecycler-igpu-clock-check.service",
        "corecycler-igpu-clock-check.timer",
    ):
        assert stat.S_IMODE((units / name).stat().st_mode) == 0o644
        assert MARKER in (units / name).read_text()
    svc = (units / "corecycler-igpu-clock.service").read_text()
    assert "Type=oneshot" in svc and "ExecStart=/usr/local/lib/corecycler/igpu-clock-apply.sh\n" in svc
    assert "After=systemd-modules-load.service" in svc and "WantedBy=multi-user.target" in svc
    res = (units / "corecycler-igpu-clock-resume.service").read_text()
    assert "After=suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target" in res
    assert "WantedBy=suspend.target hibernate.target" in res
    assert "igpu-clock-apply.sh --check" in (units / "corecycler-igpu-clock-check.service").read_text()
    timer = (units / "corecycler-igpu-clock-check.timer").read_text()
    assert "OnBootSec=2min" in timer and "OnUnitActiveSec=5min" in timer and "AccuracySec=30s" in timer
    assert run.calls == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "corecycler-igpu-clock.service", "corecycler-igpu-clock-resume.service"],
        ["systemctl", "enable", "--now", "corecycler-igpu-clock-check.timer"],
    ]
    assert not list(tmp_path.rglob(".*.tmp"))


@pytest.mark.parametrize("bad", [0, 99, 10001, "2400", 2400.0, True, None])
def test_enable_validates_mhz(tmp_path, bad):
    run = Runner()
    assert not IgpuBoot(tmp_path, run).enable(bad)[0]
    assert run.calls == [] and not list(tmp_path.rglob("*.conf"))


def test_enable_validates_interval(tmp_path):
    assert not IgpuBoot(tmp_path, Runner()).enable(2400, -1)[0]
    assert not IgpuBoot(tmp_path, Runner()).enable(2400, 5000)[0]


def test_zero_interval_no_timer(tmp_path):
    run = Runner()
    assert IgpuBoot(tmp_path, run).enable(2400, 0)[0]
    units = p(tmp_path, "etc/systemd/system")
    assert not (units / "corecycler-igpu-clock-check.timer").exists()
    assert not any(a == "--now" for c in run.calls if c[1] == "enable" for a in c)


def test_refuses_unmarked_file_and_writes_nothing(tmp_path):
    svc = p(tmp_path, "etc/systemd/system/corecycler-igpu-clock-resume.service")
    svc.parent.mkdir(parents=True)
    svc.write_text("[Unit]\nmine\n")
    run = Runner()
    ok, msg = IgpuBoot(tmp_path, run).enable(2400)
    assert not ok and "not managed" in msg
    assert svc.read_text() == "[Unit]\nmine\n" and run.calls == []
    assert not p(tmp_path, "etc/corecycler/igpu-clock.conf").exists()


def test_reenable_overwrites_own_files(tmp_path):
    b = IgpuBoot(tmp_path, Runner())
    assert b.enable(2400)[0] and b.enable(2000, 10)[0]
    assert "MAX_MHZ=2000" in p(tmp_path, "etc/corecycler/igpu-clock.conf").read_text()


def test_systemctl_failure_reported(tmp_path):
    ok, msg = IgpuBoot(tmp_path, Runner(rc=1)).enable(2400)
    assert not ok and "boom" in msg


def test_disable_removes_only_marked(tmp_path):
    b = IgpuBoot(tmp_path, Runner())
    b.enable(2400)
    mine = p(tmp_path, "etc/systemd/system/corecycler-igpu-clock-check.timer")
    mine.write_text("[Timer]\nuser edited\n")  # marker gone: must survive
    run = Runner()
    ok, _ = IgpuBoot(tmp_path, run).disable()
    assert ok and mine.exists()
    assert not p(tmp_path, "etc/corecycler/igpu-clock.conf").exists()
    assert not p(tmp_path, "usr/local/lib/corecycler/igpu-clock-apply.sh").exists()
    assert not p(tmp_path, "etc/systemd/system/corecycler-igpu-clock.service").exists()
    assert run.calls == [
        ["systemctl", "disable", "--now", "corecycler-igpu-clock-check.timer"],
        ["systemctl", "disable", "corecycler-igpu-clock.service", "corecycler-igpu-clock-resume.service"],
        ["systemctl", "daemon-reload"],
    ]


def test_status(tmp_path):
    assert IgpuBoot(tmp_path, Runner()).status()[:3] == (False, None, 5)
    IgpuBoot(tmp_path, Runner()).enable(2400, 7)
    run = Runner()
    st = IgpuBoot(tmp_path, run).status()
    assert st == (True, 2400, 7, None, False) and run.calls == [
        ["systemctl", "is-enabled", "corecycler-igpu-clock.service"]
    ]
    assert IgpuBoot(tmp_path, Runner(rc=1)).status()[:3] == (False, 2400, 7)


def test_status_ignores_unmarked_conf(tmp_path):
    c = p(tmp_path, "etc/corecycler/igpu-clock.conf")
    c.parent.mkdir(parents=True)
    c.write_text("MAX_MHZ=2400\n")
    assert IgpuBoot(tmp_path, Runner()).status().enabled is False


def test_dry_run_writes_nothing(tmp_path):
    run = Runner()
    b = IgpuBoot(tmp_path, run, dry_run=True)
    assert b.enable(2400)[0] and b.disable()[0]
    assert run.calls == [] and not list(tmp_path.rglob("*"))


def test_script_syntax():
    r = subprocess.run(["sh", "-n"], input=APPLY_SCRIPT, text=True, capture_output=True)
    assert r.returncode == 0, r.stderr


# --- run the script against a fake sysfs ---


def _env(tmp_path, mhz=2400, od=None, level="auto"):
    drm = tmp_path / "sys/class/drm"
    dev = make(drm)
    if od:
        (dev / "pp_od_clk_voltage").write_text(od)
    (dev / "power_dpm_force_performance_level").write_text(level + "\n")
    conf = tmp_path / "etc/corecycler/igpu-clock.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(f"{MARKER}\nMAX_MHZ={mhz}\n")
    script = tmp_path / "apply.sh"
    script.write_text(APPLY_SCRIPT)
    trace = tmp_path / "trace"
    env = {
        **os.environ,
        "CORECYCLER_SYSFS_ROOT": str(tmp_path),
        "CORECYCLER_ETC_ROOT": str(tmp_path),
        "CORECYCLER_WAIT": "0",
        "CORECYCLER_TRACE": str(trace),
    }
    return dev, script, env, trace


def _run(script, env, *args):
    return subprocess.run(["sh", str(script), *args], env=env, capture_output=True, text=True, timeout=20)


def _trace(trace):
    return trace.read_text().splitlines() if trace.exists() else []


def test_script_applies_sequence(tmp_path):
    _, script, env, trace = _env(tmp_path)
    r = _run(script, env)
    assert r.returncode == 0, r.stderr
    assert _trace(trace) == [
        "power_dpm_force_performance_level manual",
        "pp_od_clk_voltage s 1 2400",
        "pp_od_clk_voltage c",
    ]


def test_script_out_of_range_resets(tmp_path):
    _, script, env, trace = _env(tmp_path, mhz=9000)
    r = _run(script, env)
    assert r.returncode == 1 and "outside" in r.stderr
    assert _trace(trace) == [
        "pp_od_clk_voltage r",
        "pp_od_clk_voltage c",
        "power_dpm_force_performance_level auto",
    ]


def test_script_write_failure_resets(tmp_path):
    dev, script, env, trace = _env(tmp_path)
    (dev / "power_dpm_force_performance_level").unlink()
    (dev / "power_dpm_force_performance_level").mkdir()  # writing a directory fails
    r = _run(script, env)
    assert r.returncode == 1
    assert _trace(trace)[0] == "power_dpm_force_performance_level manual"
    assert "pp_od_clk_voltage r" in _trace(trace)


def test_script_bad_conf_and_no_card(tmp_path):
    _, script, env, trace = _env(tmp_path)
    (tmp_path / "etc/corecycler/igpu-clock.conf").write_text("MAX_MHZ=24x0\n")
    assert _run(script, env).returncode == 1 and _trace(trace) == []
    (tmp_path / "etc/corecycler/igpu-clock.conf").write_text("MAX_MHZ=2400\n")
    env["CORECYCLER_SYSFS_ROOT"] = str(tmp_path / "nothing")
    r = _run(script, env)
    assert r.returncode == 1 and "no amdgpu" in r.stderr


def test_check_no_write_when_matching(tmp_path):
    od = "OD_SCLK:\n0:        600Mhz\n1:       2400Mhz\nOD_RANGE:\nSCLK:     600Mhz       2900Mhz\n"
    _, script, env, trace = _env(tmp_path, od=od, level="manual")
    assert _run(script, env, "--check").returncode == 0
    assert _trace(trace) == []


def test_check_reapplies_on_drift(tmp_path):
    _, script, env, trace = _env(tmp_path)  # auto, 2900: drifted
    r = _run(script, env, "--check")
    assert r.returncode == 0 and "re-applied after drift (was auto, 2900 MHz)" in r.stderr
    assert _trace(trace)[1] == "pp_od_clk_voltage s 1 2400"


def test_check_drift_failure_resets(tmp_path):
    _, script, env, trace = _env(tmp_path, mhz=9000)
    r = _run(script, env, "--check")
    assert r.returncode == 1 and "pp_od_clk_voltage r" in _trace(trace)


def test_module_constants_sane():
    assert igpu_boot.MIN_MHZ < igpu_boot.MAX_MHZ


# --- the re-check follows the applied profile ---


def _target(tmp_path, value):
    t = tmp_path / "run/corecycler/igpu-target"
    t.parent.mkdir(parents=True, exist_ok=True)
    t.write_text(f"{MARKER}\nTARGET={value}\n")
    return t


def _pause(tmp_path):
    t = tmp_path / "run/corecycler/igpu-check-paused"
    t.parent.mkdir(parents=True, exist_ok=True)
    t.write_text(f"{MARKER}\n")


def _run_env(env, tmp_path):
    return {**env, "CORECYCLER_RUN_ROOT": str(tmp_path)}


def test_script_applies_the_applied_profiles_target(tmp_path):
    _, script, env, trace = _env(tmp_path, mhz=2650)
    _target(tmp_path, 2750)
    r = _run(script, _run_env(env, tmp_path))
    assert r.returncode == 0, r.stderr
    assert "pp_od_clk_voltage s 1 2750" in _trace(trace)


def test_check_holds_the_target_not_the_boot_cap(tmp_path):
    od = "OD_SCLK:\n0:        600Mhz\n1:       2750Mhz\nOD_RANGE:\nSCLK:     600Mhz       2900Mhz\n"
    _, script, env, trace = _env(tmp_path, mhz=2650, od=od, level="manual")
    _target(tmp_path, 2750)
    assert _run(script, _run_env(env, tmp_path), "--check").returncode == 0
    assert _trace(trace) == []  # 2750 is the target: no drift


def test_auto_target_resets_and_check_leaves_automatic_alone(tmp_path):
    _, script, env, trace = _env(tmp_path, mhz=2650, level="manual")
    _target(tmp_path, "auto")
    r = _run(script, _run_env(env, tmp_path), "--check")
    assert r.returncode == 0 and "automatic" in r.stderr
    assert _trace(trace) == [
        "pp_od_clk_voltage r",
        "pp_od_clk_voltage c",
        "power_dpm_force_performance_level auto",
    ]
    trace.unlink()
    _, script, env, trace = _env(tmp_path / "b", mhz=2650, level="auto")
    _target(tmp_path / "b", "auto")
    assert _run(script, _run_env(env, tmp_path / "b"), "--check").returncode == 0
    assert _trace(trace) == []


@pytest.mark.parametrize("bad", ["99", "10001", "0275", "27a0", "2750; rm -rf /", "/etc/passwd", ""])
def test_script_ignores_and_logs_a_bad_target(tmp_path, bad):
    _, script, env, trace = _env(tmp_path, mhz=2650)
    _target(tmp_path, bad)
    r = _run(script, _run_env(env, tmp_path))
    assert r.returncode == 0 and "ignored the target" in r.stderr
    assert "pp_od_clk_voltage s 1 2650" in _trace(trace)  # the boot cap


def test_pause_skips_only_the_periodic_check(tmp_path):
    _, script, env, trace = _env(tmp_path, mhz=2650)
    _pause(tmp_path)
    env = _run_env(env, tmp_path)
    assert _run(script, env, "--check").returncode == 0 and _trace(trace) == []
    assert _run(script, env).returncode == 0  # boot and after sleep still apply
    assert "pp_od_clk_voltage s 1 2650" in _trace(trace)


def test_status_reads_target_and_pause(tmp_path, caplog):
    IgpuBoot(tmp_path, Runner()).enable(2650, 5)
    assert IgpuBoot(tmp_path, Runner()).status().target == 2650
    _target(tmp_path, 2750)
    st = IgpuBoot(tmp_path, Runner()).status()
    assert (st.mhz, st.follow, st.target, st.paused) == (2650, 2750, 2750, False)
    _target(tmp_path, "auto")
    _pause(tmp_path)
    st = IgpuBoot(tmp_path, Runner()).status()
    assert st.auto and st.target is None and st.paused
    _target(tmp_path, "50")
    st = IgpuBoot(tmp_path, Runner()).status()
    assert st.follow is None and st.target == 2650 and "ignored the iGPU re-check target" in caplog.text


def _enabled(tmp_path):
    boot = IgpuBoot(tmp_path, Runner())
    boot.enable(2650, 5)
    return boot


def test_follow_apply_sets_the_target(tmp_path):
    boot = _enabled(tmp_path)
    assert igpu_boot.follow(True, 2750, boot=boot) is None
    assert boot.status().target == 2750
    igpu_boot.follow(True, None, boot=boot)  # Automatic
    assert boot.status().auto
    igpu_boot.follow(False, None, boot=boot)  # Not set leaves it
    assert boot.status().auto


def test_follow_try_now_pauses_until_the_next_apply(tmp_path):
    boot = _enabled(tmp_path)
    igpu_boot.follow(True, 2750, boot=boot)
    igpu_boot.follow(True, 2800, trying=True, boot=boot)
    st = boot.status()
    assert st.paused and st.target == 2750  # the target stays the applied profile's
    igpu_boot.follow(False, None, trying=True, boot=boot)  # a try that sets no iGPU clock
    assert boot.status().paused
    igpu_boot.follow(False, None, boot=boot)  # any Apply ends the pause, Not set keeps the target
    st = boot.status()
    assert not st.paused and st.target == 2750
    igpu_boot.follow(True, 2800, trying=True, boot=boot)
    igpu_boot.follow(True, 2600, boot=boot)
    st = boot.status()
    assert not st.paused and st.target == 2600


def test_try_now_without_an_igpu_clock_does_not_pause(tmp_path):
    boot = _enabled(tmp_path)
    igpu_boot.follow(False, None, trying=True, boot=boot)
    assert not boot.status().paused


def test_follow_does_nothing_without_a_startup_cap(tmp_path):
    boot = IgpuBoot(tmp_path, Runner())
    assert igpu_boot.follow(True, 2750, boot=boot) is None
    assert not (tmp_path / "run").exists()


def test_set_target_as_user_uses_the_password_free_helper(monkeypatch):
    from corecycler import access

    monkeypatch.setattr(igpu_boot.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(access, "use_helper", lambda root=None: Path("/usr/local/lib/zenwatt/zenwatt-hw"))
    run = Runner()
    ok, _ = IgpuBoot(Path("/"), run).set_target(2750)
    assert ok
    assert run.calls == [["pkexec", "/usr/local/lib/zenwatt/zenwatt-hw", "igpu-target", "2750"]]
    assert not any("zenwatt-admin" in a or "zenwatt-extreme" in a for c in run.calls for a in c)
    ok, msg = IgpuBoot(Path("/"), Runner(rc=1)).set_target("auto")
    assert not ok


def test_set_target_old_helper_asks_for_the_update(monkeypatch):
    from corecycler import access

    monkeypatch.setattr(igpu_boot.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(access, "use_helper", lambda root=None: Path("/x"))

    def run(argv, **kw):
        return SimpleNamespace(
            returncode=1, stdout="", stderr="zenwatt-helper: command not allowed for hw: igpu-target"
        )

    ok, msg = IgpuBoot(Path("/"), run).set_target(2750)
    assert not ok and msg == igpu_boot.HELPER_TOO_OLD


def test_set_target_without_access_runs_nothing(monkeypatch):
    from corecycler import access

    monkeypatch.setattr(igpu_boot.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(access, "use_helper", lambda root=None: None)
    run = Runner()
    ok, _ = IgpuBoot(Path("/"), run).set_target(2750)
    assert not ok and run.calls == []


@pytest.mark.parametrize("bad", [99, 10001, "2750 ", "x", "../etc", True])
def test_set_target_refuses_bad_values(tmp_path, bad):
    ok, _ = IgpuBoot(tmp_path, Runner()).set_target(bad)
    assert not ok and not (tmp_path / "run").exists()


def test_header_says_the_target_follows_the_applied_profile():
    st = igpu_boot.BootStatus(True, 2650, 5, 2750)
    text, conflict = igpu_boot.enforced_text(st, 2750)
    assert text == "Enforced at boot, after sleep and every 5 min: 2750 MHz (follows the applied profile)"
    assert not conflict
    text, conflict = igpu_boot.enforced_text(st, 2650)
    assert conflict and "2650 MHz will be set back within 5 min" in text
    text, _ = igpu_boot.enforced_text(igpu_boot.BootStatus(True, 2650, 5, "auto"))
    assert text.startswith("Enforced at boot, after sleep and every 5 min: automatic (follows")
    text, conflict = igpu_boot.enforced_text(igpu_boot.BootStatus(True, 2650, 5, 2750, True), 2800)
    assert "re-check is paused until the next Apply" in text and not conflict


# -- an older helper's boot script takes the first AMD card --------------------


def _installed(monkeypatch, version, current=False, complete=True):
    from corecycler import access

    monkeypatch.setattr(igpu_boot.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(access, "use_helper", lambda root=None: Path("/usr/local/lib/zenwatt/zenwatt-hw"))
    state = SimpleNamespace(helper_installed=complete, helper_current=current, installed_version=version)
    monkeypatch.setattr(access, "detect", lambda: state)


@pytest.mark.parametrize(
    ("version", "complete", "says"),
    [
        (2, True, "is an older version"),
        (6, True, "is an older version"),
        (None, True, "cannot tell which version"),
        (None, False, "setup is not complete"),
    ],
)
def test_no_boot_limit_through_a_helper_that_can_take_the_wrong_card(monkeypatch, version, complete, says):
    _installed(monkeypatch, version, complete=complete)
    run = Runner()
    for minutes in (5, 0):
        ok, text = IgpuBoot(Path("/"), run).enable(2400, minutes)
        assert not ok and says in text and text in igpu_boot.CARD_REFUSALS
    assert run.calls == []


def test_no_boot_limit_when_the_installed_helper_cannot_be_read(monkeypatch):
    from corecycler import access

    _installed(monkeypatch, 8)
    monkeypatch.setattr(access, "detect", lambda: 1 / 0)
    assert "cannot tell which version" in IgpuBoot(Path("/"), Runner()).card_refusal()


@pytest.mark.parametrize(("version", "current"), [(7, False), (8, False), (99, False), (None, True)])
def test_helpers_that_know_the_right_card_are_used(monkeypatch, version, current):
    _installed(monkeypatch, version, current)
    assert IgpuBoot(Path("/"), Runner()).card_refusal() == ""


def test_as_root_the_apps_own_script_is_used(tmp_path, monkeypatch):
    _installed(monkeypatch, 5)
    assert igpu_boot.WRONG_CARD == IgpuBoot(Path("/"), Runner()).card_refusal()
    monkeypatch.setattr(igpu_boot.os, "geteuid", lambda: 0)
    assert IgpuBoot(Path("/"), Runner()).card_refusal() == ""
    assert IgpuBoot(tmp_path, Runner()).card_refusal() == ""


@pytest.mark.parametrize("card_first", [True, False])
@pytest.mark.parametrize("offsets", [True, False])
def test_the_boot_script_leaves_a_separate_card_alone(tmp_path, card_first, offsets):
    """Versions 2 to 6 limited, or reset, the separate card when it came first."""
    clocks = "OD_SCLK:\n0: 600Mhz\n1: 2200Mhz\nOD_RANGE:\nSCLK: 200Mhz 3500Mhz\n"
    own = make(tmp_path / "sys/class/drm", "card1" if card_first else "card0")
    card = make(tmp_path / "sys/class/drm", "card0" if card_first else "card1")
    for dev in (own, card):
        (dev / "pp_od_clk_voltage").write_text(clocks)
    if offsets:
        (card / "pp_od_clk_voltage").write_text("OD_SCLK_OFFSET:\n0Mhz\nOD_RANGE:\nSCLK_OFFSET: -500Mhz 1000Mhz\n")
    (card / "board_info").write_text("x")
    (own / "gpu_metrics").write_bytes(b"\x08\x01\x03\x00")
    (card / "gpu_metrics").write_bytes(b"\x08\x00\x01\x03")
    before = {f: f.read_text() for f in card.iterdir() if f.is_file() and f.name != "gpu_metrics"}
    conf = tmp_path / "etc/corecycler/igpu-clock.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(f"{MARKER}\nMAX_MHZ=2400\n")
    env = {"PATH": os.environ["PATH"], "CORECYCLER_WAIT": "0"}
    env |= {f"CORECYCLER_{n}_ROOT": str(tmp_path) for n in ("SYSFS", "ETC", "RUN")}
    assert subprocess.run(["sh", "-c", APPLY_SCRIPT], env=env, capture_output=True).returncode == 0
    assert {f: f.read_text() for f in before} == before
    assert (own / "pp_od_clk_voltage").read_text() != clocks


@pytest.mark.parametrize(("extras", "refused"), [((True, 2400), True), ((True, None), False), ((False, None), False)])
def test_use_at_boot_stops_before_anything_is_written(tmp_path, extras, refused):
    from unittest.mock import MagicMock

    from corecycler.power import zenwatt_profile as zp

    toml = tmp_path / "p.toml"
    toml.write_text("")
    igpu, clocks = MagicMock(), MagicMock()
    igpu.card_refusal.return_value = igpu_boot.WRONG_CARD
    clocks.helper_too_old.return_value = False
    persist = MagicMock(return_value=(True, "ok"))
    ex = zp.Extras(igpu_set=extras[0], igpu_max_mhz=extras[1])
    zp.sidecar_path(toml).write_text(zp.sidecar_text(ex))
    res = zp.set_boot(toml, persist, igpu, clocks, MagicMock())
    assert (res.failed == ("Hardware access", igpu_boot.WRONG_CARD)) is refused
    if refused:
        for unused in (persist, igpu.enable, igpu.disable, clocks.enable):
            unused.assert_not_called()
