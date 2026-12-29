#!/usr/bin/python3 -IS
"""zenwatt-helper: the only code ZenWatt runs as root, through pkexec.

The one-time setup copies this file to /usr/local/lib/zenwatt as three
root-owned 0755 programs, one per polkit action. Each copy differs only in the
ROLE line, baked in at install; a copy runs only from its own fixed path and
only its role's commands (the name it is started as decides nothing):

  zenwatt-hw       hardware writes; group zenwatt runs it without a password
                     perms | smu MAILBOX CMD A0..A5 | smu-batch (lines on stdin)
                     smn-read ADDR
                     zensmu ARGS... | zensmu-profile-apply [FLAGS] (TOML on stdin)
                     zensmu-capture | power-mode MODE
                     igpu-target MHZ|auto|pause|resume
  zenwatt-extreme  the same zensmu writes with --allow-extreme (admin password)
                     zensmu-status (reads every CPU figure; takes no arguments)
                     zensmu-batch (one JSON argv per line on stdin: one password)
                     zensmu-persist-save [--enable] --allow-extreme
                       (the boot profile TOML on stdin)
                     system-install boot-conf FIELDS... (per-core CO past
                       the safe limit; the admin program refuses it)
  zenwatt-admin    system changes (admin password, kept for a few minutes)
                     install | uninstall | perms
                     system-install KIND FIELDS... | system-remove REL
                     systemctl VERB ARGS | zensmu-persist ACTION
                     zensmu-persist-save [--enable]
                       (the boot profile TOML on stdin)
                     batch (the commands above and igpu-target-clear,
                       one JSON list per line on stdin: one password)

It runs on the system Python in isolated mode (-I -S) with the standard library
only, so nothing the desktop user can write is loaded into the root process.
Root never opens a path the caller names: file content arrives on stdin. The
caller is taken from PKEXEC_UID, never from an argument.
"""

from __future__ import annotations

import contextlib
import fcntl
import grp
import hashlib
import json
import os
import pwd
import re
import stat
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

HELPER_VERSION = 9
MARKER = "Managed by zenwatt-helper"
GROUP = "zenwatt"

LIB_DIR = "usr/local/lib/zenwatt"
HW_PATH = "/usr/local/lib/zenwatt/zenwatt-hw"
EXTREME_PATH = "/usr/local/lib/zenwatt/zenwatt-extreme"
ADMIN_PATH = "/usr/local/lib/zenwatt/zenwatt-admin"
PROGRAMS = {"zenwatt-hw": "hw", "zenwatt-extreme": "extreme", "zenwatt-admin": "admin"}
ROLE_PATHS = {"hw": HW_PATH, "extreme": EXTREME_PATH, "admin": ADMIN_PATH}
# The setup bakes each installed copy's role into this one line; the name a
# copy is started as (argv[0], a symlink) never decides what it may do.
ROLE: str | None = None  # zenwatt-role
_ROLE_MARK = "  # zenwatt-role\n"


def role_line(role: str | None) -> bytes:
    """The exact source line holding ``role`` (None: an uninstalled copy)."""
    value = "None" if role is None else f'"{role}"'
    return f"ROLE: str | None = {value}{_ROLE_MARK}".encode()


def bake_role(data: bytes, role: str) -> bytes:
    """The helper's bytes with ``role`` baked in (what the setup installs)."""
    if role not in ROLE_PATHS or data.count(role_line(None)) != 1:
        raise HelperError("cannot bake the role into this helper")
    return data.replace(role_line(None), role_line(role), 1)


def unbake_role(data: bytes) -> bytes:
    """Undo bake_role, to compare an installed copy with the app's."""
    for role in ROLE_PATHS:
        if data.count(role_line(role)) == 1:
            return data.replace(role_line(role), role_line(None), 1)
    return data


LEGACY_HELPER = LIB_DIR + "/zenwatt-helper"  # version 1, one program for everything
GROUP_CREATED = LIB_DIR + "/group-created"
UDEV_RULE = "etc/udev/rules.d/70-zenwatt.rules"
PERMS_UNIT = "etc/systemd/system/zenwatt-perms.service"
POLKIT_POLICY = "usr/share/polkit-1/actions/io.github.mindthaapp.zenwatt.policy"
POLKIT_RULES = "etc/polkit-1/rules.d/70-zenwatt.rules"
ACTION_HW = "io.github.mindthaapp.zenwatt.hw"
ACTION_EXTREME = "io.github.mindthaapp.zenwatt.extreme"
ACTION_ADMIN = "io.github.mindthaapp.zenwatt.admin"
UNIT_NAME = "zenwatt-perms.service"
SMU_LOCK = "run/zenwatt-smu.lock"

SAFE_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
RUN_TIMEOUT_S = 120
STDIN_MAX_BYTES = 256 * 1024

# (path glob under root, group mode, stock mode). Only these files are touched.
# The SMU mailbox and smn files stay root-only: the app reaches them through
# the allowlisted "smu" and "smn-read" commands below.
SMU = "sys/kernel/ryzen_smu_drv"
PERM_FILES: tuple[tuple[str, int, int], ...] = (
    ("sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_max_freq", 0o664, 0o644),
    ("sys/devices/system/cpu/cpu[0-9]*/online", 0o664, 0o644),
)
# Only on the graphics inside the processor (processor_gpus), never on a separate card.
GPU_FILES: tuple[tuple[str, int, int], ...] = (
    ("pp_od_clk_voltage", 0o664, 0o644),
    ("power_dpm_force_performance_level", 0o664, 0o644),
)

UDEV_RULE_TEXT = f"""\
# ZenWatt hardware access for group {GROUP}. {MARKER}; do not edit.
# Re-applies the file permissions when the GPU (re)appears.
ACTION=="add", SUBSYSTEM=="drm", KERNEL=="card[0-9]*", RUN+="{HW_PATH} perms"
"""

PERMS_UNIT_TEXT = f"""\
# {MARKER}; do not edit.
[Unit]
Description=ZenWatt hardware access for group {GROUP}
After=systemd-modules-load.service systemd-udevd.service

[Service]
Type=oneshot
ExecStart={HW_PATH} perms

[Install]
WantedBy=multi-user.target
"""


def _action(action_id: str, path: str, description: str, message: str, auth: str = "auth_admin") -> str:
    return f"""\
  <action id="{action_id}">
    <description>{description}</description>
    <message>{message}</message>
    <defaults>
      <allow_any>{auth}</allow_any>
      <allow_inactive>{auth}</allow_inactive>
      <allow_active>{auth}</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">{path}</annotate>
  </action>
"""


POLKIT_POLICY_TEXT = (
    f"""\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">
<!-- {MARKER}; do not edit. -->
<policyconfig>
  <vendor>ZenWatt</vendor>
"""
    + _action(
        ACTION_HW,
        HW_PATH,
        "Change CPU and GPU power settings with ZenWatt",
        "ZenWatt needs your password to change CPU power settings",
    )
    + _action(
        ACTION_EXTREME,
        EXTREME_PATH,
        "Read all CPU figures or apply settings beyond the safe limits with ZenWatt",
        "ZenWatt needs the administrator password to read all CPU figures or to apply settings beyond the safe limits",
    )
    + _action(
        ACTION_ADMIN,
        ADMIN_PATH,
        "Change ZenWatt system services and hardware access",
        "ZenWatt needs the administrator password to change system services",
        "auth_admin_keep",  # one password covers the next few minutes (boot services only)
    )
    + "</policyconfig>\n"
)


def polkit_rules_text() -> str:
    """Group members run zenwatt-hw (and switch power-profiles-daemon modes)
    without a password, from any session: a group member can start processes
    outside a seat anyway (systemd-run, a service), so session checks would
    not be a boundary. Everything else keeps the policy's auth_admin."""
    return f"""\
// ZenWatt hardware access for group {GROUP}. {MARKER}; do not edit.
polkit.addRule(function(action, subject) {{
    if (!subject.isInGroup("{GROUP}")) {{
        return polkit.Result.NOT_HANDLED;
    }}
    if (action.id == "{ACTION_HW}" ||
        action.id == "org.freedesktop.UPower.PowerProfiles.switch-profile" ||
        action.id == "net.hadess.PowerProfiles.switch-profile") {{
        return polkit.Result.YES;
    }}
    return polkit.Result.NOT_HANDLED;
}});
"""


# --- zensmu argument allowlist ------------------------------------------

ZENSMU_COMMANDS = {
    ("co", "set"),
    ("co", "reset"),
    ("pbo", "set"),
    ("pbo", "reset"),
    ("apu", "set"),
    ("shaper", "set"),
    ("shaper", "reset"),
    ("reset",),
    ("rollback",),
}
BARE_FLAGS = {"-y", "-q", "--dry-run", "--stock"}
EXTREME_FLAG = "--allow-extreme"
_NUM = re.compile(r"-?[0-9]{1,6}(\.[0-9]{1,3})?")
_INT = re.compile(r"-?[0-9]{1,4}")
_CORES = re.compile(r"[0-9]{1,3}=-?[0-9]{1,3}(,[0-9]{1,3}=-?[0-9]{1,3}){0,255}")
_BANDS = re.compile(r"(low|med|high)=-?[0-9]{1,3}(,(low|med|high)=-?[0-9]{1,3}){0,2}")
VALUE_FLAGS: dict[str, object] = {
    "--all": _INT,
    "--core": _CORES,
    "--igpu": _INT,
    "--freq": ("min", "low", "med", "high", "max"),
    "--temp": _BANDS,
    "--mode": ("max-performance", "power-saving"),
}
for _f in (
    "--ppt",
    "--tdc",
    "--edc",
    "--tctl",
    "--scalar",
    "--fmax",
    "--stapm",
    "--stapm-time",
    "--slow",
    "--slow-time",
    "--fast",
    "--apu-slow",
    "--tdc-soc",
    "--edc-soc",
    "--apu-skin",
    "--dgpu-skin",
):
    VALUE_FLAGS[_f] = _NUM
PERSIST_ACTIONS = ("save", "enable", "disable", "enforce-enable", "enforce-disable")
POWER_MODES = ("power-saver", "balanced", "performance")
TOOL_DIRS = ("/usr/bin", "/usr/local/bin")

# Boot services (admin password, kept for a few minutes).
APP_MARKER = "# Managed by CoreCycler"
SYSTEM_FILE = re.compile(
    r"(etc/systemd/system/corecycler-[a-z0-9-]{1,60}\.(service|timer)"
    r"|etc/corecycler/[a-z0-9-]{1,60}\.conf"
    r"|usr/local/lib/corecycler/[a-z0-9-]{1,60}\.sh)"
)

# --- boot-service templates ----------------------------------------------
# Every file the app installs as root is built here from validated fields:
# the app never sends file text. Units that run the app's own Python always
# get User=<the installing user>; root units run only the fixed iGPU script
# below, which this file also writes.

UNIT_DIR = "etc/systemd/system"
IGPU_SCRIPT = "usr/local/lib/corecycler/igpu-clock-apply.sh"
IGPU_CONF = "etc/corecycler/igpu-clock.conf"
# The iGPU cap of the profile applied last (a validated MHz or "auto"), and the
# re-check pause while values are tried. Both live in /run, so every boot
# starts from the boot profile's cap in IGPU_CONF.
RUN_DIR = "run/corecycler"
IGPU_TARGET = RUN_DIR + "/igpu-target"
IGPU_PAUSE = RUN_DIR + "/igpu-check-paused"
BOOT_CONF = "etc/corecycler/boot-profile.conf"
TUNER_UNIT = "corecycler-tuner.service"
CPU_CLOCK_UNIT = "corecycler-cpu-clock.service"
CPU_CLOCK_RESUME_UNIT = "corecycler-cpu-clock-resume.service"
CO_SETTLE_UNIT = "corecycler-co-settle.service"
CO_SETTLE_TIMER = "corecycler-co-settle.timer"
CO_SETTLE_S = 90  # the boot CO's crash-guard sentinel stays armed this long after the CO unit
IGPU_UNIT = "corecycler-igpu-clock.service"
IGPU_RESUME_UNIT = "corecycler-igpu-clock-resume.service"
IGPU_CHECK_UNIT = "corecycler-igpu-clock-check.service"
IGPU_TIMER = "corecycler-igpu-clock-check.timer"
# Every boot service the app can install, timers before the services they start.
APP_UNITS = (
    TUNER_UNIT,
    CO_SETTLE_TIMER,
    CO_SETTLE_UNIT,
    CPU_CLOCK_UNIT,
    CPU_CLOCK_RESUME_UNIT,
    IGPU_TIMER,
    IGPU_CHECK_UNIT,
    IGPU_UNIT,
    IGPU_RESUME_UNIT,
)
APP_FILES = (BOOT_CONF, IGPU_CONF, IGPU_SCRIPT)
PANIC_SUDOERS = "etc/sudoers.d/corecycler-panic"
SLEEP_TARGETS = "suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target"
TUNER_NO_RESTART = "3 4 5 6 7 130"  # answers, not failures: never restart on them
CPU_MHZ_MIN, CPU_MHZ_MAX = 400, 10000
CORES_MAX = 256
CORE_MHZ_MIN, CORE_MHZ_MAX = 400, 7000  # per-core clock limits; the same bounds as the app's parser
IGPU_MHZ_MIN, IGPU_MHZ_MAX = 100, 10000
MINUTES_MAX = 1440
USER_UNIT_KINDS = ("tuner", "cpu-clock")
_CO_INT = re.compile(r"-?[0-9]{1,3}")
CO_SOFT_MIN = -35  # per-core CO below this needs the extreme program (the app's CO_SOFT_MIN)
OWNER_NAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
PIN_KEY = re.compile(r"CORECYCLER_[A-Z0-9_]{1,40}_BIN")
_FIELD_INT = re.compile(r"[0-9]{1,6}")

IGPU_APPLY_SCRIPT = (
    (
        """#!/bin/sh
"""
        + APP_MARKER
        + r"""
# Usage: igpu-clock-apply.sh [--check]
# Caps the amdgpu iGPU clock at the target: the iGPU cap of the profile applied
# last (TARGET in the run file, a whole number of MHz or "auto"), else MAX_MHZ
# from the config. With --check it only writes when the live setting has
# drifted, and does nothing while the re-check is paused.
SYS="${CORECYCLER_SYSFS_ROOT:-}/sys/class/drm"
CONF="${CORECYCLER_ETC_ROOT:-}/etc/corecycler/igpu-clock.conf"
RUNT="${CORECYCLER_RUN_ROOT:-}/run/corecycler/igpu-target"
PAUSE="${CORECYCLER_RUN_ROOT:-}/run/corecycler/igpu-check-paused"
WAIT="${CORECYCLER_WAIT:-30}"
log() { echo "corecycler-igpu-clock: $*" >&2; }
wr() {
    [ -n "$CORECYCLER_TRACE" ] && echo "$(basename "$1") $2" >> "$CORECYCLER_TRACE"
    echo "$2" > "$1"
}
fail() {
    log "$*; resetting to automatic"
    if [ -n "$DEV" ]; then
        wr "$DEV/pp_od_clk_voltage" r 2>/dev/null
        wr "$DEV/pp_od_clk_voltage" c 2>/dev/null
        wr "$DEV/power_dpm_force_performance_level" auto 2>/dev/null
    fi
    exit 1
}
DEV=
if [ "$1" = "--check" ] && [ -f "$PAUSE" ] && [ ! -L "$PAUSE" ] && [ -O "$PAUSE" ]; then
    exit 0
fi
[ -r "$CONF" ] || { log "missing $CONF"; exit 1; }
MAX=$(sed -n 's/^MAX_MHZ=\([0-9][0-9]*\)$/\1/p' "$CONF" | head -n 1)
[ -n "$MAX" ] || { log "MAX_MHZ in $CONF is not a whole number"; exit 1; }
if [ -f "$RUNT" ] && [ ! -L "$RUNT" ] && [ -O "$RUNT" ]; then
    T=$(sed -n 's/^TARGET=\([0-9a-z]\{1,5\}\)$/\1/p' "$RUNT" | head -n 1)
    case "$T" in
    auto) MAX=auto ;;
    "" | 0* | *[!0-9]*) T= ;;
    *) { [ "$T" -ge IGPU_LO ] && [ "$T" -le IGPU_HI ]; } || T= ;;
    esac
    if [ "$MAX" != auto ]; then
        if [ -n "$T" ]; then
            MAX=$T
        else
            log "ignored the target in $RUNT: not a whole number in IGPU_LO-IGPU_HI MHz or auto"
        fi
    fi
fi
find_dev() {
    UNKNOWN= OWN=
    for d in "$SYS"/card[0-9]*/device; do
        [ "$(basename "$(readlink -f "$d/driver")")" = amdgpu ] || continue
        # Never a separate graphics card: only those have board_info, and format 1 of gpu_metrics.
        [ -e "$d/board_info" ] && continue
        case "$(od -An -tu1 -j2 -N1 "$d/gpu_metrics" 2>/dev/null | tr -d ' ')" in
        1) continue ;;
        "") UNKNOWN="$UNKNOWN $d"; continue ;;
        esac
        OWN=1
        [ -f "$d/pp_od_clk_voltage" ] || continue
        echo "$d"
        return 0
    done
    [ -z "$OWN" ] || return 1 # the processor's graphics are known, but their clock cannot be set
    # The kernel does not say which it is: only a device that is alone counts.
    case "$UNKNOWN" in
    "" | " "*" "*) return 1 ;;
    esac
    [ -f "${UNKNOWN# }/pp_od_clk_voltage" ] || return 1
    echo "${UNKNOWN# }"
}
i=0
while ! D=$(find_dev); do
    [ "$i" -ge "$WAIT" ] && { log "no amdgpu card with overdrive found"; exit 1; }
    sleep 1
    i=$((i + 1))
done
OD=$(cat "$D/pp_od_clk_voltage")
if [ "$MAX" = auto ]; then
    if [ "$1" = "--check" ]; then
        [ "$(cat "$D/power_dpm_force_performance_level")" = auto ] && exit 0
        log "re-applied after drift (was not automatic)"
    fi
    wr "$D/pp_od_clk_voltage" r || { log "could not reset the overdrive table"; exit 1; }
    wr "$D/pp_od_clk_voltage" c || { log "could not commit"; exit 1; }
    wr "$D/power_dpm_force_performance_level" auto || { log "could not set automatic mode"; exit 1; }
    log "iGPU max clock set to automatic"
    exit 0
fi
if [ "$1" = "--check" ]; then
    LEVEL=$(cat "$D/power_dpm_force_performance_level")
    CUR=$(echo "$OD" | sed -n '/OD_SCLK/,/OD_RANGE/s/^1:[ \t]*\([0-9]*\)[Mm][Hh][Zz].*/\1/p')
    if [ "$LEVEL" = manual ] && [ "$CUR" = "$MAX" ]; then
        exit 0
    fi
    log "re-applied after drift (was $LEVEL, ${CUR:-unknown} MHz)"
fi
DEV=$D
RANGE=$(echo "$OD" | sed -n '/OD_RANGE/,$s/^SCLK:[ \t]*\([0-9]*\)[Mm][Hh][Zz][ \t]*\([0-9]*\)[Mm][Hh][Zz].*/\1 \2/p')
LO=${RANGE% *}
HI=${RANGE#* }
[ -n "$LO" ] && [ -n "$HI" ] || fail "could not read the overdrive range"
{ [ "$MAX" -ge "$LO" ] && [ "$MAX" -le "$HI" ]; } || fail "$MAX MHz is outside $LO-$HI MHz"
wr "$D/power_dpm_force_performance_level" manual || fail "could not set manual mode"
wr "$D/pp_od_clk_voltage" "s 1 $MAX" || fail "could not set $MAX MHz"
wr "$D/pp_od_clk_voltage" c || fail "could not commit"
log "iGPU max clock set to $MAX MHz"
"""
    )
    .replace("IGPU_LO", str(IGPU_MHZ_MIN))
    .replace("IGPU_HI", str(IGPU_MHZ_MAX))
)


def unit_word(text: str) -> str:
    """One value inside a quoted systemd word: refuse what cannot be quoted
    safely, escape specifiers."""
    if len(text) > 4096 or any(c in text for c in '"\\$') or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise HelperError(f"unsupported character in {text[:80]!r}")
    return text.replace("%", "%%")


def owner_field(text: str) -> str:
    if not OWNER_NAME.fullmatch(text) or text == "root":
        raise HelperError(f"invalid user name {text[:40]!r}")
    return text


def path_field(text: str) -> str:
    if not text.startswith("/"):
        raise HelperError(f"not an absolute path: {text[:80]!r}")
    return unit_word(text)


def pythonpath_field(text: str) -> str:
    if not text or any(not part.startswith("/") for part in text.split(":")):
        raise HelperError(f"not absolute paths: {text[:80]!r}")
    return unit_word(text)


def int_field(text: str, lo: int, hi: int) -> int:
    if not _FIELD_INT.fullmatch(text) or not lo <= int(text) <= hi:
        raise HelperError(f"not a number in {lo}-{hi}: {text[:20]!r}")
    return int(text)


def conf_field(text: str) -> str:
    if len(text) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise HelperError(f"unsupported character in {text[:80]!r}")
    return text


def tuner_unit_text(owner: str, python: str, pythonpath: str, trust: bool, reapply: int, pins: dict[str, str]) -> str:
    owner = owner_field(owner)
    if not 0 <= reapply <= MINUTES_MAX:
        raise HelperError(f"re-apply minutes must be 0-{MINUTES_MAX}")
    env = {"PYTHONPATH": pythonpath_field(pythonpath), "PYTHONUNBUFFERED": "1", "QT_QPA_PLATFORM": "offscreen"}
    for key, value in sorted(pins.items()):
        if not PIN_KEY.fullmatch(key):
            raise HelperError(f"not a tool pin: {key[:60]!r}")
        env[key] = path_field(value)
    args = ["service", "--co-reapply-minutes", str(reapply)] + (["--trust-co-writes"] if trust else [])
    env_lines = "".join(f'Environment="{k}={v}"\n' for k, v in env.items())
    return (
        f"{APP_MARKER}\n"
        "[Unit]\n"
        "Description=ZenWatt Auto-Tuner (continue tuning after a crash)\n"
        "After=systemd-modules-load.service zenwatt-perms.service\n"
        "Wants=zenwatt-perms.service\n"
        "StartLimitIntervalSec=900\n"
        "StartLimitBurst=4\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={owner}\n"
        "SupplementaryGroups=zenwatt\n"
        # Its own cgroup, to lock a test to one core: a user's scopes need a login, which ends at logout.
        "Delegate=cpu cpuset memory pids\n"
        f"{env_lines}"
        f'ExecStart="{path_field(python)}" -m corecycler.main {" ".join(args)}\n'
        # Killed during an iGPU test: back to 0 at once, not only at the restart (or never, after a stop).
        f'ExecStopPost=-"{path_field(python)}" -m corecycler.tuner.igpu_guard --now\n'
        "Restart=on-failure\n"
        "RestartSec=30\n"
        f"RestartPreventExitStatus={TUNER_NO_RESTART}\n"
        "SuccessExitStatus=3 4\n"
        "KillMode=mixed\n"
        "TimeoutStopSec=90\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _cpu_clock_unit(
    desc: str, after: str, arg: str, wanted: str, owner: str, python: str, pythonpath: str, settle_on_stop: bool = False
) -> str:
    """``settle_on_stop``: the boot unit stays active (RemainAfterExit) and a
    clean shutdown runs the settle command, so a reboot inside the settle
    window does not count as a crash; a crash never runs it."""
    env_lines = f'Environment="PYTHONPATH={pythonpath_field(pythonpath)}"\nEnvironment="PYTHONUNBUFFERED=1"\n'
    exe = f'"{path_field(python)}" -m corecycler.power.boot_profile'
    stop = f"RemainAfterExit=yes\nExecStop={exe} settle\n" if settle_on_stop else ""
    return (
        f"{APP_MARKER}\n[Unit]\nDescription={desc}\nAfter={after} zenwatt-perms.service\n"
        "Wants=zenwatt-perms.service\nBefore=corecycler-tuner.service\n\n"
        f"[Service]\nType=oneshot\nUser={owner_field(owner)}\nSupplementaryGroups=zenwatt\n{env_lines}"
        f"ExecStart={exe} {arg}\n{stop}\n"
        f"[Install]\nWantedBy={wanted}\n"
    )


def cpu_clock_units(owner: str, python: str, pythonpath: str) -> dict[str, str]:
    return {
        CPU_CLOCK_UNIT: _cpu_clock_unit(
            "Apply the ZenWatt boot profile CPU clock limit",
            "systemd-modules-load.service zensmu-apply.service",
            "apply",
            "multi-user.target",
            owner,
            python,
            pythonpath,
            settle_on_stop=True,
        ),
        CPU_CLOCK_RESUME_UNIT: _cpu_clock_unit(
            "Re-apply the ZenWatt boot profile CPU clock limit after sleep",
            SLEEP_TARGETS,
            "resume",
            SLEEP_TARGETS,
            owner,
            python,
            pythonpath,
        ),
        # The boot CO's settle window ends here, outside the boot: the timer
        # starts once the CO unit is done (no wait in it) and the service
        # removes the crash-guard sentinel only when this boot armed it.
        CO_SETTLE_UNIT: (
            f"{APP_MARKER}\n[Unit]\nDescription=End the settle window of the ZenWatt boot Curve Optimizer\n\n"
            f"[Service]\nType=oneshot\nUser={owner_field(owner)}\nSupplementaryGroups=zenwatt\n"
            f'Environment="PYTHONPATH={pythonpath_field(pythonpath)}"\nEnvironment="PYTHONUNBUFFERED=1"\n'
            f'ExecStart="{path_field(python)}" -m corecycler.power.boot_profile settle\n'
        ),
        CO_SETTLE_TIMER: (
            f"{APP_MARKER}\n[Unit]\nDescription=Settle window of the ZenWatt boot Curve Optimizer\n"
            f"DefaultDependencies=no\nAfter={CPU_CLOCK_UNIT}\nConflicts=shutdown.target\nBefore=shutdown.target\n\n"
            f"[Timer]\nOnActiveSec={CO_SETTLE_S}\nAccuracySec=5s\nUnit={CO_SETTLE_UNIT}\n\n"
            "[Install]\nWantedBy=multi-user.target\n"
        ),
    }


def core_mhz_field(text: str) -> str:
    """Per-core clock limits as ``CORE:MHZ`` pairs joined by commas, e.g.
    ``1:3800,5:3600``; each core once, at most CORES_MAX."""
    if text == "":
        return text
    seen = set()
    for pair in text.split(","):
        core, _, mhz = pair.partition(":")
        if not (_FIELD_INT.fullmatch(core) and int(core) < CORES_MAX) or int(core) in seen:
            raise HelperError(f"invalid per-core clock limits {text[:80]!r}")
        int_field(mhz, CORE_MHZ_MIN, CORE_MHZ_MAX)
        seen.add(int(core))
    return text


def core_co_field(text: str, co_range: tuple[int, int] | None, extreme: bool = False) -> str:
    """Per-core Curve Optimizer offsets as ``CORE:OFFSET`` pairs joined by
    commas, e.g. ``0:-10,3:-5``: each core once, at most CORES_MAX, every
    offset a whole number inside ``co_range`` (the chip's) and, unless
    ``extreme``, not below CO_SOFT_MIN. Returned in the canonical form written
    to the boot conf."""
    if text == "":
        return text
    if co_range is None:
        raise HelperError("per-core Curve Optimizer is not supported on this CPU")
    lo, hi = co_range
    pairs: dict[int, int] = {}
    for pair in text.split(","):
        core, sep, value = pair.partition(":")
        ok = sep and _FIELD_INT.fullmatch(core) and int(core) < CORES_MAX and int(core) not in pairs
        if not ok or not _CO_INT.fullmatch(value) or not lo <= int(value) <= hi:
            raise HelperError(f"invalid per-core Curve Optimizer {text[:80]!r} (allowed {lo} to {hi})")
        if not extreme and int(value) < CO_SOFT_MIN:
            raise HelperError(f"Curve Optimizer {value} is past the safe limit {CO_SOFT_MIN} (needs zenwatt-extreme)")
        pairs[int(core)] = int(value)
    return ",".join(f"{c}:{v}" for c, v in sorted(pairs.items()))


def chip_co_range(root: Path) -> tuple[int, int] | None:
    """The CO range of this CPU when its allowlist has a per-core set, else None."""
    entry = SMU_TABLE.get(cpu_generation(root) or "")
    if entry is None or not any(kind == "co_set" for _mb, _cmd, kind in entry[1]):
        return None
    return entry[0]


def boot_conf_text(
    name: str,
    source: str,
    cpu_mhz: int | None,
    igpu_mhz: int | None,
    core_mhz: str | None = None,
    core_co: str | None = None,
    co_range: tuple[int, int] | None = None,
    extreme: bool = False,
) -> str:
    def n(v: int | None) -> str:
        return "" if v is None else str(v)

    text = (
        f"{APP_MARKER}\nPROFILE={conf_field(name)}\nSOURCE={conf_field(source)}\n"
        f"CPU_CLOCK_MAX_MHZ={n(cpu_mhz)}\nIGPU_MAX_MHZ={n(igpu_mhz)}\n"
    )
    if core_mhz is not None:  # the per-core set kept for boot (empty: none)
        text += f"CORE_MAX_MHZ={core_mhz_field(core_mhz)}\n"
    if core_co:  # per-core CO the app's own driver applies at boot (cpu-clock units)
        text += f"CORE_CO={core_co_field(core_co, co_range, extreme)}\n"
    return text


def _igpu_unit(desc: str, body: str) -> str:
    return f"{APP_MARKER}\n[Unit]\nDescription={desc}\n{body}"


IGPU_SERVICE = _igpu_unit(
    "Apply the ZenWatt iGPU clock cap",
    f"After=systemd-modules-load.service\n\n[Service]\nType=oneshot\nExecStart=/{IGPU_SCRIPT}\n\n"
    "[Install]\nWantedBy=multi-user.target\n",
)
IGPU_RESUME_SERVICE = _igpu_unit(
    "Re-apply the ZenWatt iGPU clock cap after sleep",
    f"After={SLEEP_TARGETS}\n\n[Service]\nType=oneshot\nExecStart=/{IGPU_SCRIPT}\n\n"
    f"[Install]\nWantedBy={SLEEP_TARGETS}\n",
)
IGPU_CHECK_SERVICE = _igpu_unit(
    "Re-apply the ZenWatt iGPU clock cap if it drifted",
    f"\n[Service]\nType=oneshot\nExecStart=/{IGPU_SCRIPT} --check\n",
)


def igpu_timer_text(minutes: int) -> str:
    return _igpu_unit(
        "Periodic ZenWatt iGPU clock check",
        f"\n[Timer]\nOnBootSec=2min\nOnUnitActiveSec={minutes}min\nAccuracySec=30s\n"
        f"Unit={IGPU_CHECK_UNIT}\n\n[Install]\nWantedBy=timers.target\n",
    )


def igpu_conf_text(mhz: int, check_minutes: int) -> str:
    return f"{APP_MARKER}\nMAX_MHZ={mhz}\nCHECK_MINUTES={check_minutes}\n"


IGPU_TARGET_VALUES = ("auto", "pause", "resume")


def igpu_target_value(text: str) -> str:
    """A whole number of MHz in range, auto, pause or resume; nothing else."""
    if text in IGPU_TARGET_VALUES:
        return text
    return str(int_field(text, IGPU_MHZ_MIN, IGPU_MHZ_MAX))


def igpu_target_text(value: str) -> str:
    return f"{APP_MARKER}\nTARGET={value}\n"


def render(kind: str, fields: list[str], root: Path = Path("/"), extreme: bool = False) -> list[tuple[str, str, int]]:
    """The files (relative path, text, mode) for one installable kind:

    tuner OWNER PYTHON PYTHONPATH TRUST(0|1) REAPPLY_MIN [KEY=PATH ...]
    cpu-clock OWNER PYTHON PYTHONPATH
    boot-conf NAME SOURCE CPU_MHZ|"" IGPU_MHZ|"" [CORE:MHZ,...|"" [CORE:CO,...|""]]
    igpu MHZ CHECK_MIN

    Per-core CO offsets are checked against this CPU's own CO range (``root``)
    and, unless ``extreme`` (the extreme program), against CO_SOFT_MIN.
    """

    def mhz(text: str, lo: int, hi: int) -> int | None:
        return None if text == "" else int_field(text, lo, hi)

    if kind == "tuner" and len(fields) >= 5 and fields[3] in ("0", "1"):
        pins = dict(f.partition("=")[::2] for f in fields[5:])
        if len(pins) != len(fields) - 5:
            raise HelperError("repeated tool pin")
        text = tuner_unit_text(
            fields[0], fields[1], fields[2], fields[3] == "1", int_field(fields[4], 0, MINUTES_MAX), pins
        )
        return [(f"{UNIT_DIR}/{TUNER_UNIT}", text, 0o644)]
    if kind == "cpu-clock" and len(fields) == 3:
        return [(f"{UNIT_DIR}/{n}", t, 0o644) for n, t in cpu_clock_units(*fields).items()]
    if kind == "boot-conf" and len(fields) in (4, 5, 6) and fields[0]:
        cpu, igpu = mhz(fields[2], CPU_MHZ_MIN, CPU_MHZ_MAX), mhz(fields[3], IGPU_MHZ_MIN, IGPU_MHZ_MAX)
        cores = fields[4] if len(fields) >= 5 else None
        co = fields[5] if len(fields) == 6 else None
        co_range = chip_co_range(root) if co else None
        text = boot_conf_text(fields[0], fields[1], cpu, igpu, cores, co, co_range, extreme)
        return [(BOOT_CONF, text, 0o644)]
    if kind == "igpu" and len(fields) == 2:
        clock, check = int_field(fields[0], IGPU_MHZ_MIN, IGPU_MHZ_MAX), int_field(fields[1], 0, MINUTES_MAX)
        files = [
            (IGPU_CONF, igpu_conf_text(clock, check), 0o644),
            (IGPU_SCRIPT, IGPU_APPLY_SCRIPT, 0o755),
            (f"{UNIT_DIR}/{IGPU_UNIT}", IGPU_SERVICE, 0o644),
            (f"{UNIT_DIR}/{IGPU_RESUME_UNIT}", IGPU_RESUME_SERVICE, 0o644),
        ]
        if check > 0:
            files += [
                (f"{UNIT_DIR}/{IGPU_CHECK_UNIT}", IGPU_CHECK_SERVICE, 0o644),
                (f"{UNIT_DIR}/{IGPU_TIMER}", igpu_timer_text(check), 0o644),
            ]
        return files
    raise HelperError(f"unknown install kind or fields: {kind}")


SYSTEMCTL_VERBS = {"daemon-reload", "enable", "disable", "start", "stop", "restart", "reset-failed"}
SYSTEMCTL_FLAGS = {"--now", "--no-block"}
APP_UNIT = re.compile(r"corecycler-[a-z0-9-]{1,60}\.(service|timer)")
_NUMBER = re.compile(r"(0x[0-9a-fA-F]{1,8}|[0-9]{1,10})")

# Generated from corecycler/smu/commands.py; tests/test_access.py keeps them equal.
# (family, model_lo, model_hi, generation), first match wins.
SMU_MODELS: tuple[tuple[int, int, int, str], ...] = (
    (23, 49, 49, "ZEN2_CASTLE_PEAK"),
    (23, 0, 255, "ZEN2_MATISSE"),
    (25, 0, 15, "ZEN3_CHAGALL"),
    (25, 16, 31, "ZEN4_STORM_PEAK"),
    (25, 32, 47, "ZEN3_VERMEER"),
    (25, 64, 79, "ZEN3_REMBRANDT"),
    (25, 80, 95, "ZEN3_CEZANNE"),
    (25, 96, 111, "ZEN4_RAPHAEL"),
    (25, 116, 117, "ZEN4_PHOENIX"),
    (25, 112, 127, "ZEN4_PHOENIX2"),
    (26, 0, 15, "ZEN5_SHIMADA_PEAK"),
    (26, 32, 47, "ZEN5_STRIX_POINT"),
    (26, 64, 79, "ZEN5_GRANITE_RIDGE"),
    (26, 96, 111, "ZEN5_STRIX_POINT"),
    (26, 112, 127, "ZEN5_STRIX_HALO"),
)
# generation: ((co_min, co_max), ((mailbox, cmd, kind), ...), (fuse_addr, die_wide) or None)
SMU_TABLE: dict[str, tuple] = {
    "ZEN2_CASTLE_PEAK": (
        (0, 0),
        (
            ("rsmu", 0x53, "limit"),
            ("rsmu", 0x54, "limit"),
            ("rsmu", 0x55, "limit"),
            ("rsmu", 0x58, "scalar"),
            ("rsmu", 0x59, "get"),
            ("rsmu", 0x6C, "get"),
            ("rsmu", 0x6E, "get"),
        ),
        None,
    ),
    "ZEN2_MATISSE": (
        (0, 0),
        (
            ("rsmu", 0x53, "limit"),
            ("rsmu", 0x54, "limit"),
            ("rsmu", 0x55, "limit"),
            ("rsmu", 0x58, "scalar"),
            ("rsmu", 0x59, "get"),
            ("rsmu", 0x6C, "get"),
            ("rsmu", 0x6E, "get"),
        ),
        None,
    ),
    "ZEN3D_WARHOL": (
        (-30, 30),
        (
            ("mp1", 0x35, "co_set"),
            ("mp1", 0x36, "co_all"),
            ("mp1", 0x48, "co_get"),
            ("rsmu", 0x53, "limit"),
            ("rsmu", 0x54, "limit"),
            ("rsmu", 0x55, "limit"),
            ("rsmu", 0x58, "scalar"),
            ("rsmu", 0x6C, "get"),
            ("rsmu", 0x6E, "get"),
        ),
        (0x30081D98, False),
    ),
    "ZEN3_CEZANNE": (
        (-30, 30),
        (
            ("mp1", 0x54, "co_set"),
            ("mp1", 0x55, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3F, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0xC3, "co_get_slot"),
        ),
        (0x5D448, True),
    ),
    "ZEN3_CHAGALL": (
        (-30, 30),
        (
            ("mp1", 0x35, "co_set"),
            ("mp1", 0x36, "co_all"),
            ("mp1", 0x48, "co_get"),
            ("rsmu", 0x53, "limit"),
            ("rsmu", 0x54, "limit"),
            ("rsmu", 0x55, "limit"),
            ("rsmu", 0x58, "scalar"),
            ("rsmu", 0x59, "get"),
            ("rsmu", 0x6C, "get"),
            ("rsmu", 0x6E, "get"),
        ),
        (0x30081D98, False),
    ),
    "ZEN3_REMBRANDT": (
        (-30, 30),
        (
            ("mp1", 0x4B, "co_set"),
            ("mp1", 0x4C, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x2F, "co_get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3E, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0x47, "boost"),
        ),
        None,
    ),
    "ZEN3_VERMEER": (
        (-30, 30),
        (
            ("mp1", 0x35, "co_set"),
            ("mp1", 0x36, "co_all"),
            ("mp1", 0x48, "co_get"),
            ("rsmu", 0x53, "limit"),
            ("rsmu", 0x54, "limit"),
            ("rsmu", 0x55, "limit"),
            ("rsmu", 0x58, "scalar"),
            ("rsmu", 0x59, "get"),
            ("rsmu", 0x6C, "get"),
            ("rsmu", 0x6E, "get"),
        ),
        (0x30081D98, False),
    ),
    "ZEN4_DRAGON_RANGE": (
        (-50, 30),
        (
            ("rsmu", 0x6, "co_set"),
            ("rsmu", 0x7, "co_all"),
            ("rsmu", 0x56, "limit"),
            ("rsmu", 0x57, "limit"),
            ("rsmu", 0x58, "limit"),
            ("rsmu", 0x5B, "scalar"),
            ("rsmu", 0x6D, "get"),
            ("rsmu", 0x6E, "get"),
            ("rsmu", 0x70, "boost"),
            ("rsmu", 0xD5, "co_get"),
        ),
        (0x30081CD0, False),
    ),
    "ZEN4_PHOENIX": (
        (-50, 30),
        (
            ("mp1", 0x4B, "co_set"),
            ("mp1", 0x4C, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3E, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0x47, "boost"),
            ("rsmu", 0xE1, "co_get"),
        ),
        None,
    ),
    "ZEN4_PHOENIX2": (
        (-50, 30),
        (
            ("mp1", 0x4B, "co_set"),
            ("mp1", 0x4C, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3E, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0x47, "boost"),
            ("rsmu", 0xE1, "co_get"),
        ),
        None,
    ),
    "ZEN4_RAPHAEL": (
        (-50, 30),
        (
            ("rsmu", 0x6, "co_set"),
            ("rsmu", 0x7, "co_all"),
            ("rsmu", 0x56, "limit"),
            ("rsmu", 0x57, "limit"),
            ("rsmu", 0x58, "limit"),
            ("rsmu", 0x5B, "scalar"),
            ("rsmu", 0x6D, "get"),
            ("rsmu", 0x6E, "get"),
            ("rsmu", 0x70, "boost"),
            ("rsmu", 0xD5, "co_get"),
        ),
        (0x30081CD0, False),
    ),
    "ZEN4_STORM_PEAK": (
        (-50, 30),
        (
            ("rsmu", 0x6, "co_set"),
            ("rsmu", 0x7, "co_all"),
            ("rsmu", 0x56, "limit"),
            ("rsmu", 0x57, "limit"),
            ("rsmu", 0x58, "limit"),
            ("rsmu", 0x5B, "scalar"),
            ("rsmu", 0x6D, "get"),
            ("rsmu", 0x6E, "get"),
            ("rsmu", 0x70, "boost"),
            ("rsmu", 0xD5, "co_get"),
        ),
        (0x30081D98, False),
    ),
    "ZEN5_GRANITE_RIDGE": (
        (-50, 10),
        (
            ("rsmu", 0x6, "co_set"),
            ("rsmu", 0x7, "co_all"),
            ("rsmu", 0x56, "limit"),
            ("rsmu", 0x57, "limit"),
            ("rsmu", 0x58, "limit"),
            ("rsmu", 0x5B, "scalar"),
            ("rsmu", 0x6D, "get"),
            ("rsmu", 0x6E, "get"),
            ("rsmu", 0x70, "boost"),
            ("rsmu", 0xD5, "co_get"),
        ),
        (0x304A03DC, False),
    ),
    "ZEN5_SHIMADA_PEAK": (
        (-50, 10),
        (
            ("rsmu", 0x6, "co_set"),
            ("rsmu", 0x7, "co_all"),
            ("rsmu", 0x56, "limit"),
            ("rsmu", 0x57, "limit"),
            ("rsmu", 0x58, "limit"),
            ("rsmu", 0x5B, "scalar"),
            ("rsmu", 0x6D, "get"),
            ("rsmu", 0x6E, "get"),
            ("rsmu", 0x70, "boost"),
            ("rsmu", 0xA3, "co_get"),
        ),
        None,
    ),
    "ZEN5_STRIX_HALO": (
        (-50, 10),
        (
            ("mp1", 0x4B, "co_set"),
            ("mp1", 0x4C, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3E, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0x47, "boost"),
            ("rsmu", 0xAF, "co_get"),
        ),
        None,
    ),
    "ZEN5_STRIX_POINT": (
        (-50, 10),
        (
            ("mp1", 0x4B, "co_set"),
            ("mp1", 0x4C, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3E, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0x47, "boost"),
            ("rsmu", 0xAF, "co_get"),
        ),
        None,
    ),
}

SMU_MAILBOX_FILES = {"rsmu": "rsmu_cmd", "mp1": "mp1_smu_cmd"}
PBO_LIMIT_MIN, PBO_LIMIT_MAX = 1, 2000  # W or A, as the app's own driver checks
BOOST_MHZ_MIN, BOOST_MHZ_MAX = 400, 8000
SMU_BATCH_MAX = 64
SCALAR_MAX = 1000  # 10.0x, encoded as scalar * 100
FUSE_CCD_SHIFT = 25
FUSE_CCDS = 16


class HelperError(ValueError):
    """A refused or failed command; the message goes to stderr."""


def validate_zensmu_args(args: list[str], extreme: bool = False) -> list[str]:
    """The argv after ``zensmu`` if every token is allowed, else HelperError.
    ``--allow-extreme`` only for the extreme program."""
    for n in (2, 1):
        if tuple(args[:n]) in ZENSMU_COMMANDS:
            head, rest = args[:n], args[n:]
            break
    else:
        raise HelperError(f"zensmu command not allowed: {' '.join(args[:2]) or '(none)'}")
    out = list(head)
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in BARE_FLAGS or (extreme and tok == EXTREME_FLAG):
            out.append(tok)
            i += 1
            continue
        rule = VALUE_FLAGS.get(tok)
        if rule is None or i + 1 >= len(rest):
            raise HelperError(f"zensmu argument not allowed: {tok!r}")
        val = rest[i + 1]
        ok = val in rule if isinstance(rule, tuple) else bool(rule.fullmatch(val))  # type: ignore[attr-defined]
        if not ok:
            raise HelperError(f"bad value for {tok}: {val!r}")
        out += [tok, val]
        i += 2
    return out


def validate_systemctl_args(args: list[str]) -> list[str]:
    if not args or args[0] not in SYSTEMCTL_VERBS:
        raise HelperError(f"systemctl verb not allowed: {args[:1]}")
    rest = args[1:]
    if args[0] == "daemon-reload" and rest:
        raise HelperError("daemon-reload takes no arguments")
    for tok in rest:
        if tok not in SYSTEMCTL_FLAGS and not APP_UNIT.fullmatch(tok):
            raise HelperError(f"systemctl argument not allowed: {tok!r}")
    if args[0] != "daemon-reload" and not any(APP_UNIT.fullmatch(t) for t in rest):
        raise HelperError("systemctl needs a CoreCycler unit")
    return list(args)


# --- trusted paths -------------------------------------------------------


def path_trusted(path: str | Path, root: Path = Path("/"), owner: int = 0) -> bool:
    """Every component from / down is a real (not symlinked) directory or
    file owned by root and not writable by group or others."""
    p = Path(path)
    if not p.is_absolute():
        return False
    cur = root
    for part in p.parts[1:]:
        cur = cur / part
        try:
            st = cur.lstat()
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022:
            return False
    try:
        st = root.lstat()
    except OSError:
        return False
    return not stat.S_ISLNK(st.st_mode) and st.st_uid == owner and not st.st_mode & 0o022


def find_tool(name: str, root: Path, owner: int = 0) -> str:
    """The first of /usr/bin/NAME, /usr/local/bin/NAME that is a trusted file."""
    for d in TOOL_DIRS:
        p = Path(d) / name
        full = root / p.relative_to("/")
        if path_trusted(p, root, owner) and full.is_file():
            return str(full)
    raise HelperError(f"{name} not found as a root-owned program in {', '.join(TOOL_DIRS)}")


# --- file helpers --------------------------------------------------------


def _ours(path: Path) -> bool:
    """True when the path is a regular file that carries our marker."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        return MARKER in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".zenwatt-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_owned(path: Path, text: str, mode: int = 0o644) -> None:
    """Create or refresh one of our files; never replace a file we did not write."""
    if path.is_symlink() or (path.exists() and not _ours(path)):
        raise HelperError(f"{path} exists and was not written by ZenWatt; left alone")
    _atomic_write(path, text.encode("utf-8"), mode)


def remove_owned(path: Path) -> bool:
    """Delete one of our files (marker checked); anything else is left alone."""
    if not _ours(path):
        return False
    path.unlink()
    return True


def read_stdin(limit: int = STDIN_MAX_BYTES) -> bytes:
    data = sys.stdin.buffer.read(limit + 1)
    if len(data) > limit:
        raise HelperError("input larger than 256 KiB")
    return data


def _has_app_marker(text: str) -> bool:
    return any(line.strip() == APP_MARKER for line in text.splitlines())


def _app_file_ours(path: Path) -> bool:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        return _has_app_marker(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return False


def _install_files(
    kind: str, fields: list[str], root: Path, caller_name: str, extreme: bool = False
) -> list[tuple[str, str, int]]:
    """The files of one install, after every check that could refuse it:
    valid fields, a user unit runs as the caller, no foreign file or link in
    the way. Writes nothing."""
    files = render(kind, fields, root, extreme)
    owner = fields[0] if kind in USER_UNIT_KINDS else None
    if owner is not None and owner != caller_name:
        raise HelperError("a service runs as the user who installs it")
    for rel, _text, _mode in files:
        dest = root / rel
        if dest.is_symlink() or (dest.exists() and not _app_file_ours(dest)):
            raise HelperError(f"/{rel} exists and was not written by ZenWatt; left alone")
    return files


def system_install(kind: str, fields: list[str], root: Path, caller_name: str, extreme: bool = False) -> list[str]:
    """Install one boot-service kind, built here from validated fields. Units
    that run the app's own (user-writable) code always run as the caller."""
    files = _install_files(kind, fields, root, caller_name, extreme)
    for rel, text, mode in files:
        _atomic_write(root / rel, text.encode(), mode)
    return ["/" + rel for rel, _, _ in files]


def set_igpu_target(text: str, root: Path) -> str:
    """Point the iGPU clock re-check at the applied profile's cap (MHZ or auto),
    or pause it while values are tried (resume ends the pause). Only the two
    fixed files under /run/corecycler are written, and only ours."""
    value = igpu_target_value(text)
    run_dir = root / RUN_DIR
    if run_dir.is_symlink() or (run_dir.exists() and not run_dir.is_dir()):
        raise HelperError(f"/{RUN_DIR} is not a plain folder; left alone")
    target, pause = root / IGPU_TARGET, root / IGPU_PAUSE
    for p in (target, pause):
        if p.is_symlink() or (p.exists() and not _app_file_ours(p)):
            raise HelperError(f"{p} exists and was not written by ZenWatt; left alone")
    if value == "pause":
        _atomic_write(pause, f"{APP_MARKER}\n".encode(), 0o644)
        return "iGPU re-check paused"
    if _app_file_ours(pause):
        pause.unlink()
    if value == "resume":
        return "iGPU re-check resumed"
    _atomic_write(target, igpu_target_text(value).encode(), 0o644)
    return f"iGPU re-check target {value}"


def clear_igpu_target(root: Path) -> None:
    """Remove the re-check target and pause (ours only), with the startup cap."""
    for rel in (IGPU_TARGET, IGPU_PAUSE):
        p = root / rel
        if not p.is_symlink() and _app_file_ours(p):
            p.unlink()


BATCH_MAX = 64
BATCH_TOLERATED = ("disable", "stop")  # an absent unit is not a failure here


def _batch_ops(data: bytes, limit: int = BATCH_MAX) -> list[list[str]]:
    """One JSON list of strings per line, 1 to ``limit`` lines."""
    ops = []
    try:
        lines = data.decode("utf-8").splitlines()
    except ValueError as e:
        raise HelperError("a batch must be UTF-8 text") from e
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            op = json.loads(line)
        except (RecursionError, ValueError):
            raise HelperError(f"batch line {n} is not a JSON list") from None
        if not isinstance(op, list) or not op or not all(isinstance(t, str) for t in op):
            raise HelperError(f"batch line {n} must be a list of strings")
        ops.append(op)
    if not ops or len(ops) > limit:
        raise HelperError(f"a batch holds 1-{limit} commands")
    return ops


def cmd_batch(data: bytes, root: Path, caller_name: str, run=subprocess.run) -> int:
    """Several boot-service changes in one root run (one password). Every
    command is checked before the first one runs; each then does exactly what
    its own admin command does, ownership checks included. A failed systemctl
    disable or stop is noted and the batch goes on; any other failure stops it."""
    ops = _batch_ops(data)
    for op in ops:  # check everything first: nothing runs on a bad batch
        cmd, rest = op[0], op[1:]
        if cmd == "system-install" and rest:
            _install_files(rest[0], rest[1:], root, caller_name)
        elif cmd == "system-remove" and len(rest) == 1:
            if not SYSTEM_FILE.fullmatch(rest[0]):
                raise HelperError(f"path not allowed: {rest[0]}")
        elif cmd == "systemctl":
            validate_systemctl_args(rest)
        elif not (cmd == "igpu-target-clear" and not rest):
            raise HelperError(f"command not allowed in a batch: {' '.join(op)[:200]}")
    systemctl = find_tool("systemctl", root) if any(op[0] == "systemctl" for op in ops) else ""
    for op in ops:
        cmd, rest = op[0], op[1:]
        if cmd == "system-install":
            print("\n".join(system_install(rest[0], rest[1:], root, caller_name)))
        elif cmd == "system-remove":
            system_remove(rest[0], root)
        elif cmd == "igpu-target-clear":
            clear_igpu_target(root)
        else:
            r = run([systemctl, *rest], capture_output=True, text=True, timeout=RUN_TIMEOUT_S, check=False)
            if r.returncode != 0:
                msg = f"systemctl {' '.join(rest)}: {(r.stderr or '').strip() or r.returncode}"
                if rest[0] not in BATCH_TOLERATED:
                    raise HelperError(msg)
                sys.stderr.write(f"zenwatt-helper: {msg} (ignored)\n")
    return 0


def system_remove(rel: str, root: Path) -> bool:
    if not SYSTEM_FILE.fullmatch(rel):
        raise HelperError(f"path not allowed: {rel}")
    dest = root / rel
    if not _app_file_ours(dest):
        return False
    dest.unlink()
    return True


# --- permissions ---------------------------------------------------------


def _set(path: Path, gid: int, mode: int) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        os.chown(path, -1, gid, follow_symlinks=False)
        os.chmod(path, mode)
    except OSError:
        return False
    return True


def perm_targets(root: Path) -> list[tuple[Path, int, int]]:
    """Every existing file the group gets, with (group mode, stock mode)."""
    out: list[tuple[Path, int, int]] = []
    for pattern, grant, stock in PERM_FILES:
        out += [(p, grant, stock) for p in sorted(root.glob(pattern))]
    for dev in processor_gpus(root):
        out += [(dev / name, grant, stock) for name, grant, stock in GPU_FILES if (dev / name).exists()]
    return out


def _amdgpu_devices(root: Path) -> list[Path]:
    return [
        dev
        for dev in sorted(root.glob("sys/class/drm/card[0-9]*/device"))
        if os.path.basename(os.path.realpath(dev / "driver")) == "amdgpu"
    ]


def processor_gpus(root: Path) -> list[Path]:
    """The graphics inside the processor. Only separate cards have board_info, and format 1 of
    gpu_metrics. Where the kernel does not say, only a device that is alone counts (as in IgpuClock)."""
    own, unknown = [], []
    for dev in _amdgpu_devices(root):
        if (dev / "board_info").exists():
            continue
        try:
            with open(dev / "gpu_metrics", "rb") as f:
                head = f.read(4)
        except OSError:
            head = b""
        if len(head) < 4:
            unknown.append(dev)
        elif head[2] != 1:
            own.append(dev)
    return own or (unknown if len(unknown) == 1 else [])


def restore_cards(root: Path, group_gid: int) -> int:
    """Take back what versions before 8 gave the group on separate cards."""
    n, granted = 0, processor_gpus(root)
    for dev in _amdgpu_devices(root):
        if dev in granted:
            continue
        for name, _grant, stock in GPU_FILES:
            try:
                if (dev / name).lstat().st_gid == group_gid:
                    n += _set(dev / name, 0, stock)
            except OSError:
                continue
    return n


# Files version 1 gave the group; uninstall and install put them back to stock.
LEGACY_FILES: tuple[tuple[str, int], ...] = (
    (SMU + "/smu_args", 0o644),
    (SMU + "/rsmu_cmd", 0o644),
    (SMU + "/mp1_smu_cmd", 0o644),
    (SMU + "/hsmp_smu_cmd", 0o644),
    (SMU + "/smn", 0o644),
    ("sys/class/powercap/intel-rapl:*/energy_uj", 0o400),
    ("sys/devices/system/cpu/smt/control", 0o644),
)


def restore_legacy(root: Path, group_gid: int | None) -> int:
    """Put back files version 1 granted, only while they still carry our group."""
    if group_gid is None:
        return 0
    n = 0
    for pattern, stock in LEGACY_FILES:
        for p in sorted(root.glob(pattern)):
            try:
                if p.lstat().st_gid == group_gid:
                    n += _set(p, 0, stock)
            except OSError:
                continue
    return n


def apply_perms(root: Path, gid: int | None = None, restore: bool = False) -> int:
    """chgrp + chmod the fixed hardware files. Returns how many were set."""
    if gid is None:
        gid = 0 if restore else grp.getgrnam(GROUP).gr_gid
    n = 0
    if not restore:
        restore_cards(root, gid)
    for path, grant, stock in perm_targets(root):
        n += _set(path, gid, stock if restore else grant)
    return n


# --- SMU mailbox ---------------------------------------------------------


# ryzen_smu's enum smu_processor_codename (smu.h), as the root-owned
# /sys/kernel/ryzen_smu_drv/codename reports it, to the generations whose SMU
# commands may be sent. Every other codename (Renoir, Picasso, Lucienne,
# Van Gogh, ...) is refused: family/model IDs alone overlap across products.
CODENAME_GENERATIONS: dict[int, tuple[str, ...]] = {
    4: ("ZEN2_MATISSE",),
    6: ("ZEN2_CASTLE_PEAK",),
    11: ("ZEN3_REMBRANDT",),
    12: ("ZEN3_VERMEER", "ZEN3D_WARHOL"),
    14: ("ZEN3_CEZANNE",),
    15: ("ZEN3_CHAGALL",),  # Milan
    19: ("ZEN3_CHAGALL",),
    20: ("ZEN4_RAPHAEL", "ZEN4_DRAGON_RANGE"),
    21: ("ZEN4_PHOENIX", "ZEN4_PHOENIX2"),
    22: ("ZEN5_STRIX_POINT",),
    23: ("ZEN5_GRANITE_RIDGE",),
    24: ("ZEN4_PHOENIX", "ZEN4_PHOENIX2"),  # Hawk Point
    25: ("ZEN4_STORM_PEAK",),
    26: ("ZEN5_STRIX_HALO",),
    27: ("ZEN5_SHIMADA_PEAK",),
}
_CODENAME = re.compile(r"[0-9]{1,3}\n?")


def smu_codename(root: Path) -> int | None:
    try:
        text = (root / SMU / "codename").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    return int(text) if _CODENAME.fullmatch(text) else None


def cpuinfo_generation(root: Path) -> str | None:
    """The generation from /proc/cpuinfo, the same routing as the app."""
    fields: dict[str, str] = {}
    try:
        text = (root / "proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if not line.strip():
            break
        k, _, v = line.partition(":")
        fields.setdefault(k.strip(), v.strip())
    try:
        family, model = int(fields["cpu family"]), int(fields["model"])
    except (KeyError, ValueError):
        return None
    name = fields.get("model name", "").lower()
    if family == 26 and ("threadripper" in name or "shimada" in name):
        return "ZEN5_SHIMADA_PEAK"
    gen = next((g for fam, lo, hi, g in SMU_MODELS if family == fam and lo <= model <= hi), None)
    if gen == "ZEN3_VERMEER" and "x3d" in name:
        return "ZEN3D_WARHOL"
    return gen


def cpu_generation(root: Path) -> str | None:
    """The generation whose allowlist applies: the driver's codename decides
    the family of commands, /proc/cpuinfo only picks among its variants (the
    app routes by cpuinfo). Unknown codename or a mismatch: None (refused)."""
    candidates = CODENAME_GENERATIONS.get(smu_codename(root) or -1)
    if not candidates:
        return None
    gen = cpuinfo_generation(root)
    return gen if gen in candidates else None


def _int16(v: int) -> int:
    return v - 0x10000 if v & 0x8000 else v


def validate_smu(gen: str | None, mailbox: str, cmd: int, args: list[int]) -> str:
    """The kind of an allowed SMU command with valid arguments, else HelperError."""
    entry = SMU_TABLE.get(gen or "")
    if entry is None:
        raise HelperError("no SMU commands are allowed on this CPU")
    (co_min, co_max), ops, _fuse = entry
    kind = next((k for mb, c, k in ops if mb == mailbox and c == cmd), None)
    if kind is None:
        raise HelperError(f"SMU command {mailbox} {cmd:#x} not allowed on {gen}")
    if len(args) != 6 or any(not 0 <= a <= 0xFFFFFFFF for a in args):
        raise HelperError("six 32-bit arguments expected")
    a0, rest = args[0], args[1:]
    if any(rest):
        raise HelperError("only the first argument may be set")
    ok = {
        "co_set": not (a0 >> 16) & 0xF and co_min <= _int16(a0 & 0xFFFF) <= co_max,
        "co_all": not a0 >> 16 and co_min <= _int16(a0) <= co_max,
        "co_get": not a0 & 0xFFFF,
        "co_get_slot": a0 < 256,
        "limit": not a0 % 1000 and PBO_LIMIT_MIN <= a0 // 1000 <= PBO_LIMIT_MAX,
        "scalar": a0 <= SCALAR_MAX,
        "boost": BOOST_MHZ_MIN <= a0 <= BOOST_MHZ_MAX,
        "get": a0 == 0,
    }[kind]
    if not ok:
        raise HelperError(f"argument {a0:#x} out of range for {kind}")
    return kind


def smn_allowed(gen: str | None) -> set[int]:
    entry = SMU_TABLE.get(gen or "")
    if entry is None or entry[2] is None:
        return set()
    addr, die_wide = entry[2]
    return {addr} if die_wide else {addr + (ccd << FUSE_CCD_SHIFT) for ccd in range(FUSE_CCDS)}


def parse_number(text: str) -> int:
    if not _NUMBER.fullmatch(text):
        raise HelperError(f"not a number: {text!r}")
    return int(text, 0)


@contextlib.contextmanager
def _smu_locked(root: Path):
    """One SMU mailbox user at a time across helper calls (smu, smn-read and
    every zensmu run)."""
    fd = os.open(root / SMU_LOCK, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _smu_send_unlocked(root: Path, mailbox: str, cmd: int, args: list[int]) -> tuple[int, tuple[int, ...]]:
    sysfs = root / SMU
    (sysfs / "smu_args").write_bytes(struct.pack("<6I", *args))
    cmd_path = sysfs / SMU_MAILBOX_FILES[mailbox]
    cmd_path.write_bytes(struct.pack("<I", cmd))
    status = struct.unpack("<I", cmd_path.read_bytes()[:4])[0]
    return status, struct.unpack("<6I", (sysfs / "smu_args").read_bytes()[:24])


def smu_send(root: Path, mailbox: str, cmd: int, args: list[int]) -> tuple[int, tuple[int, ...]]:
    with _smu_locked(root):
        return _smu_send_unlocked(root, mailbox, cmd, args)


def smn_read(root: Path, address: int) -> int:
    path = root / SMU / "smn"
    with _smu_locked(root):
        path.write_bytes(struct.pack("<I", address))
        return struct.unpack("<I", path.read_bytes()[:4])[0]


def cmd_smu(rest: list[str], root: Path) -> int:
    mailbox, cmd, args = parse_smu_command(rest)
    validate_smu(cpu_generation(root), mailbox, cmd, args)
    status, out = smu_send(root, mailbox, cmd, args)
    print(status, *out)
    return 0


def parse_smu_command(tokens: list[str]) -> tuple[str, int, list[int]]:
    if len(tokens) != 8 or tokens[0] not in SMU_MAILBOX_FILES:
        raise HelperError("usage: smu rsmu|mp1 CMD A0 A1 A2 A3 A4 A5")
    return tokens[0], parse_number(tokens[1]), [parse_number(a) for a in tokens[2:]]


def cmd_smu_batch(data: bytes, root: Path) -> int:
    """Up to SMU_BATCH_MAX commands, one per stdin line, each checked exactly
    like ``smu``. All are checked before any is sent; then all are sent in
    order under one lock. Prints ``status a0..a5`` per command."""
    lines = data.decode("ascii").splitlines()
    if not lines or len(lines) > SMU_BATCH_MAX:
        raise HelperError(f"smu-batch takes 1-{SMU_BATCH_MAX} commands")
    gen = cpu_generation(root)
    cmds = [parse_smu_command(line.split(" ")) for line in lines]
    for mailbox, cmd, args in cmds:
        validate_smu(gen, mailbox, cmd, args)
    out = []
    with _smu_locked(root):
        for mailbox, cmd, args in cmds:
            status, resp = _smu_send_unlocked(root, mailbox, cmd, args)
            out.append(" ".join(str(x) for x in (status, *resp)))
    print("\n".join(out))
    return 0


def cmd_smn_read(rest: list[str], root: Path) -> int:
    if len(rest) != 1:
        raise HelperError("usage: smn-read ADDR")
    addr = parse_number(rest[0])
    if addr not in smn_allowed(cpu_generation(root)):
        raise HelperError(f"SMN address {addr:#x} not allowed")
    print(smn_read(root, addr))
    return 0


# --- install / uninstall -------------------------------------------------


def caller() -> pwd.struct_passwd:
    """The desktop user who ran pkexec. Root itself is refused."""
    raw = os.environ.get("PKEXEC_UID", "")
    if not raw.isdigit() or int(raw) == 0:
        raise HelperError("run through pkexec as the desktop user")
    return pwd.getpwuid(int(raw))


def _gid() -> int | None:
    try:
        return grp.getgrnam(GROUP).gr_gid
    except KeyError:
        return None


SETUP_FILES = (UDEV_RULE, PERMS_UNIT, POLKIT_POLICY, POLKIT_RULES)


def install(user: str, root: Path, run=subprocess.run) -> list[str]:
    done: list[str] = []
    for rel in (GROUP_CREATED, *SETUP_FILES):  # before anything changes: a refusal leaves no half setup
        path = root / rel
        if path.is_symlink() or (path.exists() and not _ours(path)):
            if not any(_ours(root / f) for f in (GROUP_CREATED, *SETUP_FILES)):
                remove_programs(root)  # a first setup put them here just before
            raise HelperError(f"{path} exists and was not written by ZenWatt; nothing was set up")
    if _gid() is None:
        _run(run, ["groupadd", "--system", GROUP])
        write_owned(root / GROUP_CREATED, f"# {MARKER}\n{GROUP}\n")
        done.append(f"created group {GROUP}")
    _run(run, ["usermod", "-a", "-G", GROUP, user])
    done.append(f"added {user} to {GROUP}")
    write_owned(root / UDEV_RULE, UDEV_RULE_TEXT)
    write_owned(root / PERMS_UNIT, PERMS_UNIT_TEXT)
    write_owned(root / POLKIT_POLICY, POLKIT_POLICY_TEXT)
    write_owned(root / POLKIT_RULES, polkit_rules_text())
    remove_owned(root / LEGACY_HELPER)
    done.append("installed udev rule, boot unit and polkit rules")
    _run(run, ["udevadm", "control", "--reload"], check=False)
    _run(run, ["systemctl", "daemon-reload"], check=False)
    _run(run, ["systemctl", "enable", UNIT_NAME], check=False)
    restore_legacy(root, _gid())
    done.append(f"set {apply_perms(root)} hardware files to group {GROUP}")
    if _app_file_ours(root / IGPU_SCRIPT) and not (root / IGPU_SCRIPT).is_symlink():
        # An iGPU startup cap is set: bring its script up to this helper's.
        _atomic_write(root / IGPU_SCRIPT, IGPU_APPLY_SCRIPT.encode(), 0o755)
        done.append(f"updated /{IGPU_SCRIPT}")
    return done


def remove_boot_services(root: Path, run=subprocess.run) -> list[str]:
    """Stop and remove every boot service the app installed (ours only). They
    need group zenwatt or this helper, so they must not outlive them."""
    done: list[str] = []
    for unit in APP_UNITS:
        path = root / UNIT_DIR / unit
        if _app_file_ours(path):
            _run(run, ["systemctl", "disable", "--now", unit], check=False)
            path.unlink()
            done.append(f"removed {unit}")
    for rel in (*APP_FILES, PANIC_SUDOERS):
        path = root / rel
        if _app_file_ours(path):
            path.unlink()
            done.append(f"removed /{rel}")
    clear_igpu_target(root)
    for rel in (BOOT_CONF, IGPU_SCRIPT):
        with contextlib.suppress(OSError):
            (root / rel).parent.rmdir()  # only when empty
    return done


def uninstall(user: str, root: Path, run=subprocess.run) -> list[str]:
    done = remove_boot_services(root, run)
    _run(run, ["systemctl", "disable", UNIT_NAME], check=False)
    for rel in SETUP_FILES:
        if remove_owned(root / rel):
            done.append(f"removed /{rel}")
    _run(run, ["udevadm", "control", "--reload"], check=False)
    _run(run, ["systemctl", "daemon-reload"], check=False)
    restore_legacy(root, _gid())
    cards = 0 if (gid := _gid()) is None else restore_cards(root, gid)
    done.append(f"restored {apply_perms(root, restore=True) + cards} hardware files to root")
    try:
        members = grp.getgrnam(GROUP).gr_mem
    except KeyError:
        members = []
    if user in members:
        try:
            _run(run, ["gpasswd", "-d", user, GROUP])
            done.append(f"removed {user} from {GROUP}")
        except HelperError as e:  # the root programs below must go all the same
            done.append(f"could not remove {user} from {GROUP}: {e}")
    created = _ours(root / GROUP_CREATED)
    if created and not [m for m in members if m != user]:
        _run(run, ["groupdel", GROUP], check=False)
        done.append(f"deleted group {GROUP}")
    remove_owned(root / GROUP_CREATED)
    remove_owned(root / LEGACY_HELPER)
    with contextlib.suppress(OSError):
        (root / SMU_LOCK).unlink()
    remove_programs(root)
    return done


def remove_programs(root: Path) -> None:
    for name in PROGRAMS:
        remove_owned(root / LIB_DIR / name)
    with contextlib.suppress(OSError):
        (root / LIB_DIR).rmdir()  # only when empty


def _run(run, argv: list[str], check: bool = True) -> None:
    try:
        r = run(argv, capture_output=True, text=True, timeout=RUN_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        if check:
            raise HelperError(f"{argv[0]} failed: {e}") from e
        return
    if check and r.returncode != 0:
        raise HelperError(f"{' '.join(argv)} failed: {(r.stderr or '').strip() or r.returncode}")


# --- zensmu / power mode -------------------------------------------------


def _exec(argv: list[str]) -> int:
    r = subprocess.run(argv, check=False, timeout=RUN_TIMEOUT_S)
    return r.returncode


def _exec_smu(argv: list[str], root: Path) -> int:
    """Run zensmu holding the SMU lock, so its mailbox use never interleaves
    with another helper call."""
    with _smu_locked(root):
        return _exec(argv)


ZENSMU_BATCH_MAX = 16


def cmd_zensmu_batch(data: bytes, root: Path, extreme: bool, run=subprocess.run) -> int:
    """Several zensmu writes in one root run (one password for the extreme
    program). Every argv is checked like ``zensmu`` before the first runs; then
    they run in order under the SMU lock and stop at the first failure. Prints
    one JSON line [exit code, message] per command that ran."""
    cmds = [validate_zensmu_args(op, extreme=extreme) for op in _batch_ops(data, ZENSMU_BATCH_MAX)]
    exe = find_tool("zensmu", root)
    code = 0
    with _smu_locked(root):
        for argv in cmds:
            r = run([exe, *argv], capture_output=True, text=True, timeout=RUN_TIMEOUT_S, check=False)
            print(json.dumps([r.returncode, ((r.stderr or r.stdout or "").strip())[:4000]]))
            if r.returncode != 0:
                code = 1
                break
    return code


def cmd_zensmu_profile_apply(flags: list[str], data: bytes, root: Path, extreme: bool) -> int:
    allowed = BARE_FLAGS | ({EXTREME_FLAG} if extreme else set())
    if any(f not in allowed for f in flags):
        raise HelperError("only -y, -q and --dry-run may be given (--allow-extreme needs zenwatt-extreme)")
    if not data:
        raise HelperError("the profile comes on stdin")
    exe = find_tool("zensmu", root)
    with tempfile.TemporaryDirectory(prefix="zenwatt-") as tmp:  # root-only 0700
        prof = Path(tmp) / "profile.toml"
        prof.write_bytes(data)
        return _exec_smu([exe, "profile", "apply", str(prof), *flags], root)


def cmd_zensmu_persist_save(flags: list[str], data: bytes, root: Path, extreme: bool) -> int:
    """``zensmu persist save --from`` a profile handed over on stdin (root never
    opens a path the caller names); ``--enable`` also enables its boot service.
    ``--allow-extreme`` only through zenwatt-extreme (the password every time),
    never through zenwatt-admin (its password is kept for a few minutes)."""
    allowed = ("--enable", EXTREME_FLAG) if extreme else ("--enable",)
    if len(set(flags)) != len(flags) or any(f not in allowed for f in flags):
        raise HelperError(
            "only --enable and --allow-extreme may be given"
            if extreme
            else "only --enable may be given (--allow-extreme needs zenwatt-extreme)"
        )
    if not data:
        raise HelperError("the profile comes on stdin")
    exe = find_tool("zensmu", root)
    with tempfile.TemporaryDirectory(prefix="zenwatt-") as tmp:  # root-only 0700
        prof = Path(tmp) / "profile.toml"
        prof.write_bytes(data)
        return _exec_smu([exe, "persist", "save", "--from", str(prof), *flags, "-y"], root)


def cmd_zensmu_capture(root: Path) -> int:
    exe = find_tool("zensmu", root)
    with tempfile.TemporaryDirectory(prefix="zenwatt-") as tmp:
        out = Path(tmp) / "capture.toml"
        with _smu_locked(root):  # reads the SMU through the mailbox
            r = subprocess.run(
                [exe, "profile", "save", str(out), "-y", "-q"], capture_output=True, text=True, timeout=RUN_TIMEOUT_S
            )
        if r.returncode != 0:
            sys.stderr.write(r.stderr or r.stdout or "")
            return r.returncode
        sys.stdout.write(out.read_text(encoding="utf-8"))
    return 0


def cmd_zensmu_status(root: Path) -> int:
    """``zensmu status --json``: every figure ZenSMU can read, and no write. The
    command line is fixed; nothing of the caller's, stdin included, reaches zensmu."""
    exe = find_tool("zensmu", root)
    with _smu_locked(root):  # reads the SMU through the mailbox
        r = subprocess.run([exe, "status", "--json"], stdin=subprocess.DEVNULL, check=False, timeout=RUN_TIMEOUT_S)
    return r.returncode


def dispatch(role: str, cmd: str, rest: list[str], root: Path) -> int:
    hw = role in ("hw", "extreme")
    if cmd == "perms" and not rest and role in ("hw", "admin"):
        print(f"set {apply_perms(root)} files")
        return 0
    if cmd == "zensmu" and hw:
        return _exec_smu([find_tool("zensmu", root), *validate_zensmu_args(rest, extreme=role == "extreme")], root)
    if cmd == "zensmu-batch" and role == "extreme" and not rest:
        return cmd_zensmu_batch(read_stdin(), root, extreme=True)
    if cmd == "zensmu-status" and role == "extreme" and not rest:
        return cmd_zensmu_status(root)
    if cmd == "system-install" and role == "extreme" and rest[:1] == ["boot-conf"]:
        print("\n".join(system_install(rest[0], rest[1:], root, caller().pw_name, extreme=True)))
        return 0
    if cmd == "zensmu-persist-save" and role == "extreme":
        return cmd_zensmu_persist_save(rest, read_stdin(), root, extreme=True)
    if cmd == "zensmu-profile-apply" and hw:
        return cmd_zensmu_profile_apply(rest, read_stdin(), root, role == "extreme")
    if role == "hw":
        if cmd == "smu":
            return cmd_smu(rest, root)
        if cmd == "smu-batch" and not rest:
            return cmd_smu_batch(read_stdin(SMU_BATCH_MAX * 128), root)
        if cmd == "smn-read":
            return cmd_smn_read(rest, root)
        if cmd == "zensmu-capture" and not rest:
            return cmd_zensmu_capture(root)
        if cmd == "power-mode" and len(rest) == 1 and rest[0] in POWER_MODES:
            return _exec([find_tool("powerprofilesctl", root), "set", rest[0]])
        if cmd == "igpu-target" and len(rest) == 1:
            print(set_igpu_target(rest[0], root))
            return 0
    if role == "admin":
        if cmd == "install" and not rest:
            print("\n".join(install(caller().pw_name, root)))
            return 0
        if cmd == "uninstall" and not rest:
            print("\n".join(uninstall(caller().pw_name, root)))
            return 0
        if cmd == "zensmu-persist" and len(rest) == 1 and rest[0] in PERSIST_ACTIONS:
            return _exec_smu([find_tool("zensmu", root), "persist", rest[0], "-y"], root)
        if cmd == "zensmu-persist-save":
            return cmd_zensmu_persist_save(rest, read_stdin(), root, extreme=False)
        if cmd == "system-install" and rest:
            print("\n".join(system_install(rest[0], rest[1:], root, caller().pw_name)))
            return 0
        if cmd == "system-remove" and len(rest) == 1:
            system_remove(rest[0], root)
            return 0
        if cmd == "systemctl":
            return _exec([find_tool("systemctl", root), *validate_systemctl_args(rest)])
        if cmd == "batch" and not rest:
            return cmd_batch(read_stdin(), root, caller().pw_name)
    raise HelperError(f"command not allowed for {role}: {' '.join([cmd, *rest])[:200]}")


def check_role(role: str | None, argv0: str, file: str, paths: dict[str, str] = ROLE_PATHS) -> str:
    """The baked-in role, only when this copy runs from that role's own fixed
    path (a symlink or copy elsewhere gets nothing)."""
    if role not in paths:
        raise HelperError("this copy has no role; only the copies the setup installs run commands")
    want = paths[role]
    if os.path.realpath(argv0) != want or os.path.realpath(file) != want:
        raise HelperError(f"the {role} helper runs only as {want}")
    return role


def main(
    argv: list[str],
    argv0: str = "",
    role: str | None = ROLE,
    paths: dict[str, str] = ROLE_PATHS,
    file: str = "",
) -> int:
    os.environ["PATH"] = SAFE_PATH
    os.umask(0o022)
    os.chdir("/")
    root = Path("/")
    if not argv:
        sys.stderr.write(__doc__ or "")
        return 2
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "version" and not rest:
            print(HELPER_VERSION)
            return 0
        role = check_role(role, argv0, file or __file__, paths)
        if os.geteuid() != 0:
            raise HelperError("must run as root (through pkexec)")
        return dispatch(role, cmd, rest, root)
    except HelperError as e:
        sys.stderr.write(f"zenwatt-helper: {e}\n")
        return 1
    except (OSError, KeyError, ValueError, subprocess.SubprocessError) as e:
        sys.stderr.write(f"zenwatt-helper: {e}\n")
        return 1


def content_sha256() -> str:
    """Checksum of this file, the exact bytes the setup installs."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.argv[0]))
