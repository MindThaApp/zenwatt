"""The ZenWatt profile used at boot and after sleep.

"Use at boot" sets three things from one profile
(corecycler.power.zenwatt_profile.set_boot):

* the TOML becomes ZenSMU's active profile (``zensmu persist save --from``);
* its iGPU clock becomes the iGPU startup cap (corecycler.power.igpu_boot);
* its CPU clock limit comes back at boot and after sleep through the files
  here, which also record which profile is set:

  - ``/etc/corecycler/boot-profile.conf``: the profile's name and source, and a
    copy of its ZenWatt settings taken at "Use at boot" (so the boot never reads
    a home-folder file): the all-core clock limit, the iGPU clock and the
    per-core clock limits (CORE_MAX_MHZ, core:MHz pairs);
  - ``corecycler-cpu-clock.service`` and ``corecycler-cpu-clock-resume.service``:
    run ``python -m corecycler.power.boot_profile apply`` as the app's user
    (``User=``, group zenwatt from the hardware access setup; never as root),
    which holds the record, which holds CPU_CLOCK_MAX_MHZ through FreqCapper: the same record,
    lock and guards as the app (unreadable or unwritable cpufreq is refused,
    the limit is never below a CPU's minimum, and a limit the driver does not
    honour is lifted again, leaving the CPUs uncapped).

* the profile's per-core Curve Optimizer, when the app's own SMU driver can set
  it on this chip, is left out of ZenSMU's boot profile and kept in the conf
  instead (CORE_CO, core:offset pairs the root helper checks against the chip's
  CO range). The same units send it through the app's driver (each SMU command
  checked again by the helper) and record it in the CO shadow, so the app's
  periodic re-apply holds the same values; after sleep the shadow, which
  follows every profile applied since, is sent again. Offsets past the
  safe limit (CO_SOFT_MIN) are kept only through the extreme program.

  A boot-loop guard, as ZenSMU's: a sentinel in the user's data folder is
  armed before the CO is sent at boot. The CO unit ends right after the send;
  ``corecycler-co-settle.timer`` starts once it is done and, CO_SETTLE_S
  seconds later, ``python -m corecycler.power.boot_profile settle`` removes
  the sentinel only when this boot armed it. One left from an earlier boot
  (the machine went down while it was armed), or ZenSMU's own tripped guard,
  skips the CO; the app shows a note. Using a profile at boot again, or Stop
  at boot, clears it.

Every file carries the CoreCycler marker; foreign files are never touched.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path
from typing import NamedTuple

from corecycler.access import zenwatt_helper as templates
from corecycler.systemd_files import MARKER as MARKER  # re-exported
from corecycler.systemd_files import SystemdManaged

log = logging.getLogger(__name__)

# Tests point this at a temp dir (conftest).
ROOT = Path("/")
_CONF = templates.BOOT_CONF
_UNIT_DIR = templates.UNIT_DIR
_SVC = templates.CPU_CLOCK_UNIT
_RESUME = templates.CPU_CLOCK_RESUME_UNIT
_SETTLE = templates.CO_SETTLE_UNIT
_SETTLE_TIMER = templates.CO_SETTLE_TIMER
_UNITS = (_SVC, _RESUME, _SETTLE, _SETTLE_TIMER)
_ENABLED = (_SVC, _RESUME, _SETTLE_TIMER)  # the settle service runs from its timer
MIN_MHZ, MAX_MHZ = templates.CPU_MHZ_MIN, templates.CPU_MHZ_MAX


class BootProfileStatus(NamedTuple):
    name: str | None = None  # None: no ZenWatt profile is set for boot
    source: str | None = None
    cpu_mhz: int | None = None
    igpu_mhz: int | None = None
    core_mhz: dict[int, int] | None = None  # per-core limits kept for boot; None: no CORE_MAX_MHZ line
    core_invalid: bool = False  # the CORE_MAX_MHZ line cannot be read: per-core limits are left alone
    core_co: dict[int, int] | None = None  # per-core CO the app's driver applies at boot; None: no CORE_CO line
    co_invalid: bool = False  # the CORE_CO line cannot be read: the CO is left alone


def units(python: str, pythonpath: str, owner: str) -> dict[str, str]:
    """The two CPU clock-limit units (the root helper's templates)."""
    return templates.cpu_clock_units(owner, python, pythonpath)


def conf_text(
    name: str,
    source: Path | str,
    cpu_mhz: int | None,
    igpu_mhz: int | None,
    core_mhz: str | None = None,
    core_co: str | None = None,
    co_range: tuple[int, int] | None = None,
    extreme: bool = False,
) -> str:
    return templates.boot_conf_text(name, str(source), cpu_mhz, igpu_mhz, core_mhz, core_co, co_range, extreme)


def co_field(core_co: dict[int, int] | None) -> str:
    """``0:-10,3:-5`` for the boot conf ("" for none)."""
    return ",".join(f"{c}:{v}" for c, v in sorted((core_co or {}).items()))


_CO_LINE = re.compile(r"[0-9]{1,3}:-?[0-9]{1,3}(,[0-9]{1,3}:-?[0-9]{1,3}){0,255}")


def _parse_co(text: str | None) -> tuple[dict[int, int] | None, bool]:
    """(offsets, invalid) from a CORE_CO value; (None, False) without the line."""
    if text is None:
        return None, False
    if not _CO_LINE.fullmatch(text):
        return None, True
    pairs = [p.partition(":") for p in text.split(",")]
    co = {int(c): int(v) for c, _, v in pairs}
    return (co, False) if len(co) == len(pairs) else (None, True)


def core_field(core_mhz: dict[int, int] | None) -> str:
    """``1:3800,5:3600`` for the boot conf ("" for none)."""
    return ",".join(f"{c}:{m}" for c, m in sorted((core_mhz or {}).items()))


def _parse_cores(text: str | None) -> tuple[dict[int, int] | None, bool]:
    """(set, invalid) from a CORE_MAX_MHZ value; (None, False) without the line."""
    if text is None:
        return None, False
    from corecycler.power import core_limits

    try:
        templates.core_mhz_field(text)
        pairs = [p.partition(":") for p in text.split(",")] if text else []
        return core_limits.parse({c: int(m) for c, _, m in pairs}), False
    except ValueError:
        return None, True


def _num(v: int | None) -> str:
    return "" if v is None else str(v)


def parse_conf(text: str) -> BootProfileStatus:
    def val(key: str) -> str | None:
        m = re.search(rf"^{key}=(.*)$", text, re.M)
        return m.group(1).strip() if m else None

    def num(key: str) -> int | None:
        v = val(key)
        n = int(v) if v and v.isdigit() else None
        return n if n is not None and MIN_MHZ <= n <= MAX_MHZ else None

    cores, bad = _parse_cores(val("CORE_MAX_MHZ"))
    co, co_bad = _parse_co(val("CORE_CO"))
    return BootProfileStatus(
        val("PROFILE") or None,
        val("SOURCE") or None,
        num("CPU_CLOCK_MAX_MHZ"),
        num("IGPU_MAX_MHZ"),
        cores,
        bad,
        co,
        co_bad,
    )


# --- boot-loop guard for the per-core CO ------------------------------------------

CO_SETTLE_S = templates.CO_SETTLE_S  # the settle timer removes the sentinel this long after the CO unit
GUARD: Path | None = None  # tests point this elsewhere; None: the user's data folder
ZENSMU_GUARD = Path("/var/lib/zensmu/applying.lock")  # ZenSMU's own crash-guard sentinel
GUARD_NOTE = "per-core CO at boot skipped after a crash at last boot (use the profile at boot again to retry)"
ZENSMU_GUARD_NOTE = "per-core CO at boot skipped: ZenSMU's boot guard is tripped"


def guard_path() -> Path:
    from corecycler.config.paths import user_home

    return GUARD if GUARD is not None else user_home() / ".local" / "share" / "corecycler" / "boot-co-guard.json"


def _boot_id() -> str:
    from corecycler.smu.driver import _read_boot_id

    return _read_boot_id()


def co_guard_tripped() -> bool:
    """True when the sentinel was left armed by an earlier boot (that boot went
    down while the CO settled). One from this boot is a run still settling."""
    try:
        text = guard_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError as e:  # unreadable: fail safe
        log.warning("CO boot guard unreadable: %s", e)
        return True
    try:
        armed = json.loads(text).get("boot_id")
    except (ValueError, AttributeError):
        return True  # garbled: fail safe
    return not armed or armed != _boot_id()


def zensmu_guard_tripped(status: dict | None = None) -> bool:
    """ZenSMU's crash guard is tripped (its sentinel exists, or its status says so)."""
    if isinstance(status, dict) and status.get("boot_guard_tripped") is True:
        return True
    try:
        ZENSMU_GUARD.stat()
        return True
    except FileNotFoundError:
        return False
    except OSError:  # a folder the user cannot read: ask ZenSMU itself
        if status is not None:
            return False
        from corecycler.power.zensmu import ZenSmu

        st = ZenSmu().persist_status()
        return isinstance(st, dict) and st.get("boot_guard_tripped") is True


def co_skip_note(boot: BootProfileStatus, zensmu_status: dict | None = None) -> str | None:
    """The note the app shows when the boot profile's per-core CO is skipped
    at boot, else None. ``zensmu_status``: ``zensmu persist status`` as read."""
    if not boot.core_co:
        return None
    if co_guard_tripped():
        return GUARD_NOTE
    if zensmu_guard_tripped(zensmu_status if zensmu_status is not None else {}):
        return ZENSMU_GUARD_NOTE
    return None


def _arm() -> None:
    """Write the sentinel and flush it to disk before any CO is sent (a hard
    reset right after must still find it)."""
    import os

    from corecycler.config.paths import atomic_write, mkdir_for_user

    path = guard_path()
    mkdir_for_user(path.parent)
    atomic_write(path, json.dumps({"boot_id": _boot_id()}))
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def clear_co_guard() -> None:
    """Remove the app's own sentinel (only that one file, by its fixed name)."""
    try:
        guard_path().unlink(missing_ok=True)
    except OSError as e:
        log.warning("CO boot guard not cleared: %s", e)


HELPER_TOO_OLD = (
    "Update hardware access to use per-core limits at boot: the installed helper is older than this app. "
    "Nothing was changed."
)


class BootProfile(SystemdManaged):
    def __init__(self, root: Path | None = None, *args, **kwargs) -> None:
        super().__init__(root if root is not None else ROOT, *args, **kwargs)

    def _p(self, rel: str) -> Path:
        return self._root / rel

    def _unit_p(self, name: str) -> Path:
        return self._p(f"{_UNIT_DIR}/{name}")

    def _all_paths(self) -> list[Path]:
        return [self._p(_CONF), *(self._unit_p(u) for u in _UNITS)]

    def has_units(self) -> bool:
        """The boot units are there, also for a profile that only needs them after sleep."""
        return self._unit_p(_SVC).exists()

    def helper_too_old(self) -> bool:
        """True when boot files go through an installed helper older than this
        app's (it cannot write the per-core line of the boot conf)."""
        if not self._via_helper():
            return False
        from corecycler import access

        try:
            return access.detect().update_available
        except Exception as e:  # unknown: the install itself reports a failure
            log.info("hardware access state unreadable: %s", e)
            return False

    def status(self) -> BootProfileStatus:
        conf = self._p(_CONF)
        if not self._ours(conf):
            return BootProfileStatus()
        try:
            return parse_conf(conf.read_text())
        except OSError:
            return BootProfileStatus()

    def enable(
        self,
        name: str,
        source: Path | str,
        cpu_mhz: int | None,
        igpu_mhz: int | None,
        *,
        python: str,
        pythonpath: str,
        owner: str,
        core_mhz: dict[int, int] | None = None,
        has_co: bool = False,
        core_co: dict[int, int] | None = None,
        co_range: tuple[int, int] | None = None,
        extreme: bool = False,
    ) -> tuple[bool, str]:
        """Record the boot profile and install its clock units: one helper run
        (one password). A record with CO past the safe limit goes through the
        extreme program only once that run went through (finish_pending; inside
        an outer batch the caller does it after that batch)."""
        from corecycler.systemd_files import in_batch

        ok, msg = self._batched(
            lambda: self._enable(
                name,
                source,
                cpu_mhz,
                igpu_mhz,
                python=python,
                pythonpath=pythonpath,
                owner=owner,
                core_mhz=core_mhz,
                has_co=has_co,
                core_co=core_co,
                co_range=co_range,
                extreme=extreme,
            )
        )
        if not ok:
            self.discard_pending()
        elif not in_batch():
            done, err = self.finish_pending()
            if not done:
                return False, err
        return ok, msg

    def finish_pending(self) -> tuple[bool, str]:
        """Write the boot record held back by _enable (CO past the safe limit)
        through the extreme program, now that the boot units are in place."""
        conf, self._pending = getattr(self, "_pending", None), None
        if conf is None:
            return True, ""
        try:
            self._install("boot-conf", *conf, extreme=True)
        except OSError as e:
            return False, f"Could not write the boot record: {e}"
        return True, "Boot record written"

    def discard_pending(self) -> None:
        """Drop a held-back record (the batch before it did not go through)."""
        self._pending = None

    def _enable(
        self,
        name: str,
        source: Path | str,
        cpu_mhz: int | None,
        igpu_mhz: int | None,
        *,
        python: str,
        pythonpath: str,
        owner: str,
        core_mhz: dict[int, int] | None = None,
        has_co: bool = False,
        core_co: dict[int, int] | None = None,
        co_range: tuple[int, int] | None = None,
        extreme: bool = False,
    ) -> tuple[bool, str]:
        """``core_mhz``: the profile's per-core limits, copied into the conf
        (the units apply that copy at boot). ``has_co``: the profile sets a CPU
        Curve Optimizer; the units then also run, so the per-core set in force
        comes back after sleep. ``core_co``: per-core CO offsets the units send
        through the app's own SMU driver at boot (``co_range``: the chip's
        range; the root helper checks them against its own). Offsets below
        CO_SOFT_MIN need ``extreme``: the record then goes through the extreme
        program (its password every time), outside the batch."""
        self._pending: tuple[str, ...] | None = None
        if not name or "\n" in name or "\n" in str(source):
            return False, "Invalid profile name"
        if cpu_mhz is not None and (
            isinstance(cpu_mhz, bool) or not isinstance(cpu_mhz, int) or not MIN_MHZ <= cpu_mhz <= MAX_MHZ
        ):
            return False, f"CPU clock limit must be {MIN_MHZ}-{MAX_MHZ} MHz"
        for p in self._all_paths():
            if (p.exists() or p.is_symlink()) and not self._ours(p):
                return False, f"{p} exists and is not managed by ZenWatt; not overwriting"
        if any(isinstance(v, bool) or not isinstance(v, int) for kv in (core_co or {}).items() for v in kv):
            return False, "Per-core Curve Optimizer offsets must be whole numbers"
        cores, co = core_field(core_mhz), co_field(core_co)
        if (cores or co) and self.helper_too_old():
            return False, HELPER_TOO_OLD
        clock_units = cpu_mhz is not None or has_co or bool(cores) or bool(co)
        tail = (cores, co) if co else (cores,) if cores else ()
        conf = (name, str(source), _num(cpu_mhz), _num(igpu_mhz), *tail)
        try:
            conf_text(*conf[:2], cpu_mhz, igpu_mhz, cores or None, co or None, co_range, extreme)
            if clock_units:
                units(python, pythonpath, owner)
        except ValueError as e:
            return False, str(e)
        try:
            if extreme and co:
                self._pending = conf  # written after the batch (finish_pending): a failed batch leaves the old record
            else:
                self._install("boot-conf", *conf)
            if clock_units:
                self._install("cpu-clock", owner, python, pythonpath)
        except OSError as e:
            return False, f"Could not write startup files: {e}"
        if not clock_units:
            self._systemctl("disable", *_ENABLED)  # absent when no limit was set before
            for unit in _UNITS:
                self._remove_ours(self._unit_p(unit))
            ok, err = self._systemctl("daemon-reload")
            return (True, "No CPU clock limit at boot") if ok else (False, f"systemctl daemon-reload failed: {err}")
        for args in (("daemon-reload",), ("enable", *_ENABLED)):
            ok, err = self._systemctl(*args)
            if not ok:
                return False, f"systemctl {args[0]} failed: {err}"
        what = [f"CPU clock limit {cpu_mhz} MHz"] if cpu_mhz is not None else []
        what += [f"{len(core_mhz or {})} per-core clock limit(s)"] if cores else []
        what += [f"Curve Optimizer on {len(core_co or {})} core(s)"] if co else []
        return True, (" and ".join(what) or "Per-core clock limits in force") + " at boot and after sleep"

    def disable(self) -> tuple[bool, str]:
        """Remove the boot profile record and units: one helper run (one password)."""
        return self._batched(self._disable)

    def units_on(self) -> list[str]:
        return self._still_on(_ENABLED, _UNIT_DIR)

    def files_left(self) -> list[Path]:
        return [p for p in self._all_paths() if self._ours(p)]

    def sets(self) -> str:
        """What the units set at boot, in words."""
        st = self.status()
        bits = [f"the CPU clock limit ({st.cpu_mhz} MHz)"] if st.cpu_mhz else []
        if st.core_mhz or st.core_invalid:
            bits.append("the clock limits per core")
        if st.core_co or st.co_invalid:
            bits.append("the Curve Optimizer values")
        return ", ".join(bits) or "the CPU clock limits and Curve Optimizer values"

    def _disable(self) -> tuple[bool, str]:
        self._systemctl("disable", *_ENABLED)  # absent when no limit was set
        try:
            for p in reversed(self._all_paths()):  # the units first: without them the record sets nothing
                self._remove_ours(p)
        except OSError as e:
            return False, f"Could not remove startup files: {e}"
        ok, err = self._systemctl("daemon-reload")
        if ok and not self._dry:
            clear_co_guard()  # nothing to guard any more
        return (True, "No ZenWatt boot profile") if ok else (False, f"systemctl daemon-reload failed: {err}")


def holds(ceiling_khz: int) -> bool:
    """True when ``ceiling_khz`` is the boot profile's CPU clock limit: that
    limit stands for the boot profile, not for a live Fmax."""
    try:
        mhz = BootProfile().status().cpu_mhz
    except Exception as e:
        log.info("boot profile unreadable: %s", e)
        return False
    return mhz is not None and ceiling_khz // 1000 == mhz


def summary_text(boot: BootProfileStatus, igpu=None, zensmu_on: bool | None = None, co_note: str | None = None) -> str:
    """One line: what is applied at boot and after sleep, and where it comes from.

    ``igpu`` is the iGPU startup cap status (igpu_boot.BootStatus) and
    ``zensmu_on`` whether zensmu-apply.service is enabled (None: unknown).
    ``co_note``: why the per-core CO at boot was skipped (co_skip_note).
    """
    bits = [f"profile {boot.name}" if boot.name else "no ZenWatt profile"]
    if zensmu_on is not None:
        bits.append("ZenSMU limits on" if zensmu_on else "ZenSMU limits off")
    if igpu is not None and igpu.enabled and igpu.mhz is not None:
        every = f"re-checked every {igpu.check_minutes} min" if igpu.check_minutes else "no re-check"
        legacy = "" if boot.name else ", set before boot profiles"
        bits.append(f"iGPU max {igpu.mhz} MHz ({every}{legacy})")
    else:
        bits.append("iGPU automatic")
    bits.append(f"CPU clock limit {boot.cpu_mhz} MHz" if boot.cpu_mhz else "no CPU clock limit")
    if boot.core_co:
        bits.append(f"Curve Optimizer on {len(boot.core_co)} core(s)")
    return "At boot: " + " \u00b7 ".join(bits) + (f"\n{co_note[:1].upper()}{co_note[1:]}" if co_note else "")


RESUME_LOCK_WAIT_MS = 10_000


def _boot_smu():
    """The app's own SMU driver as the app builds it (trust mode from the
    user's settings), or None when per-core CO cannot go through it here."""
    from corecycler.profiles.workload import app_co, cli_smu

    smu = cli_smu()
    return smu if app_co(smu) else None


def apply_co(mode: str, boot: BootProfileStatus, smu_factory=_boot_smu) -> int:
    """Per-core CO of the boot profile through the app's own SMU driver.

    At boot the offsets kept in the conf are sent (every SMU command goes
    through the helper's own checks) and the trust-mode shadow records them,
    so the app's periodic re-apply holds the same values. After sleep the
    shadow (what was in force before sleep) is sent again, without what a
    crashed tuning run left in it. Guarded like ZenSMU's boot apply: skipped when a
    sentinel from an earlier boot or ZenSMU's tripped guard shows a crash. At
    boot the sentinel is armed before the send and left armed: the settle
    timer removes it (settle), so this unit never waits. 0, else 1."""
    if boot.co_invalid:
        log.error("The per-core Curve Optimizer line of the boot profile cannot be read; CO left as it is.")
        return 1
    if not boot.core_co:
        return 0
    if co_guard_tripped():
        log.error("Per-core Curve Optimizer skipped: the machine went down while it settled at an earlier boot")
        return 1
    if zensmu_guard_tripped():
        log.error("Per-core Curve Optimizer skipped: ZenSMU's boot guard is tripped")
        return 1
    smu = smu_factory()
    if smu is None:
        log.error("Per-core Curve Optimizer not applied: the app's SMU driver cannot set it on this machine")
        return 1
    if mode == "apply" and not _settle_installed():
        log.error("Per-core Curve Optimizer not applied: no crash guard is installed (use the profile at boot again)")
        return 1
    if mode == "apply":
        try:
            _arm()
        except OSError as e:  # no guard, no undervolt at boot
            log.error("Per-core Curve Optimizer not applied: the boot guard cannot be armed (%s)", e)
            return 1
    if mode == "apply":
        return _send_co(mode, boot, smu)
    return _resume_co(boot, smu)


def _resume_co(boot: BootProfileStatus, smu) -> int:
    """After sleep, with the tuner lock held so no run writes in between. A
    CPU run that keeps it sets every core again itself; an iGPU run pauses."""
    from corecycler import service
    from corecycler.tuner.cores_before import CoresBefore

    lock = service.acquire_tuner_lock(RESUME_LOCK_WAIT_MS)
    if lock is None:
        log.info("Curve Optimizer not sent after sleep: a tuning run holds the cores")
        return 0
    try:
        record = CoresBefore()
        todo = record.settle(smu)
        rc = _send_co("resume", boot, smu, todo)
        if rc == 0 and todo:
            record.drop()
        return rc
    finally:
        lock.unlock()


def _settle_installed() -> bool:
    """The settle timer is ours and in place: only then can an armed sentinel
    be disarmed this boot (older units would leave it tripped for good)."""
    bp = BootProfile()
    return bp._ours(bp._unit_p(_SETTLE_TIMER))


def settle() -> int:
    """End of the settle window (corecycler-co-settle.timer): remove the
    sentinel only when this boot armed it. One from an earlier boot stays (a
    crash then), and so does one that cannot be read. 0, else 1."""
    path = guard_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as e:
        log.error("CO boot guard unreadable, left armed: %s", e)
        return 1
    armed = data.get("boot_id") if isinstance(data, dict) else None
    if not armed or armed != _boot_id():
        log.info("CO boot guard is from an earlier boot: it stays tripped")
        return 0
    path.unlink(missing_ok=True)
    log.info("Per-core Curve Optimizer settled: boot guard disarmed")
    return 0


def _send_co(mode: str, boot: BootProfileStatus, smu, also: dict[int, int] | None = None) -> int:
    """``also``: values that must be written whatever the record says, 0 included."""
    values, source = dict(boot.core_co or {}), f"boot profile {boot.name}"
    if mode == "resume" and (recorded := smu.recorded_co()) is not None:
        values, source = {c: v for c, v in recorded.items() if v}, "before sleep"  # sleep left the others at 0
    values.update(also or {})
    if mode == "resume" and not values:
        log.info("No Curve Optimizer was in force before sleep")
        return 0
    try:
        failed = set(smu.set_co_offsets(values))
    except ValueError as e:
        log.error("Per-core Curve Optimizer not applied: %s", e)
        return 1
    written = {c: v for c, v in values.items() if c not in failed}
    if written or also:  # what the chip took, and what it must still get: the next re-apply sends that again
        smu.remember_co({**smu.shadow_offsets(), **(also or {}), **written})
    if failed:
        log.error("The SMU did not take the CO offset of core(s) %s", ", ".join(map(str, sorted(failed))))
        return 1
    log.info("Curve Optimizer on %d core(s) (%s)", len(written), source)
    return 0


def run(argv: list[str], capper=None, boot: BootProfileStatus | None = None, smu_factory=_boot_smu) -> int:
    """``apply`` (boot) or ``resume``: hold the boot profile's CPU clock limits
    and its per-core Curve Optimizer (apply_co). ``settle``: end the boot
    CO's settle window (settle).

    At boot the values are the copy kept in the conf at "Use at boot"; after
    sleep they are the ones in force before it, whichever profile set them.
    A conf whose per-core line cannot be read leaves per-core limits alone."""
    if argv == ["settle"]:
        return settle()
    if len(argv) != 1 or argv[0] not in ("apply", "resume"):
        print("usage: python -m corecycler.power.boot_profile apply|resume|settle", file=sys.stderr)
        return 2
    boot = boot or BootProfile().status()
    if boot.name is None:
        log.info("no CPU clock limit in the boot profile")
        return 0
    rc = _apply_clock(argv[0], boot, capper)
    return max(rc, apply_co(argv[0], boot, smu_factory))


def _apply_clock(mode: str, boot: BootProfileStatus, capper=None) -> int:
    from corecycler.engine import freq_cap
    from corecycler.power import core_limits

    capper = capper or freq_cap.FreqCapper()
    if mode == "apply" and freq_cap.recorded_earlier_boot(capper):
        # Caps recorded before this boot are not live any more: put the
        # originals back first, so the limit records true originals.
        note = freq_cap.restore_stale(capper)
        if note:
            log.info("%s", note)
    rc = 0
    khz = boot.cpu_mhz * 1000 if boot.cpu_mhz is not None else None
    if mode == "resume":  # a profile applied since the boot may have changed or removed it
        khz = capper.ceiling_khz()
    if khz is not None:
        came = "before sleep" if mode == "resume" else f"boot profile {boot.name}"
        reason = capper.set_ceiling(khz)
        if reason:
            log.error("CPU clock limit %d MHz not applied: %s", khz // 1000, reason)
            rc = 1
        else:
            log.info("CPU clock limit %d MHz (%s)", khz // 1000, came)
    if mode == "resume":
        cores, source = core_limits.current(capper), "before sleep"
    elif boot.core_invalid:
        log.error("%s Per-core limits left as they are.", core_limits.INVALID)
        return 1
    else:
        cores, source = boot.core_mhz or {}, f"boot profile {boot.name}"
    if cores:
        ok, msg = core_limits.apply(cores, capper)
        if not ok:
            log.error("%s", msg)
            return 1
        log.info("%s (%s)", msg, source)
    return rc


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="corecycler-cpu-clock: %(message)s")
    sys.exit(run(sys.argv[1:]))
