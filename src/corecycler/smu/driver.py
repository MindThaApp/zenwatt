"""Interface to the ryzen_smu kernel module via sysfs.

IMPORTANT: CO (Curve Optimizer) values written via ryzen_smu are VOLATILE.
They are stored in SMU firmware SRAM and reset to zero on every reboot,
S3 sleep, or driver reload. Your BIOS PBO Curve Optimizer settings are
never modified by this tool — BIOS values are applied by firmware during
POST, and SMU writes here overlay (replace) them until the next power cycle.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import struct
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .commands import (
    CPUGeneration,
    SMUCommandSet,
    decode_co_arg,
    encode_boost_limit_arg,
    encode_co_arg,
    encode_pbo_limit_arg,
    encode_pbo_scalar_arg,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

log = logging.getLogger(__name__)

SMU_BATCH_MAX = 64  # commands per helper call (zenwatt-hw smu-batch)
SYSFS_BASE = Path("/sys/kernel/ryzen_smu_drv")

BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")


# How long offsets last, for the texts that say so.
CO_RESETS = (
    "reset when the PC restarts. Sleep resets them too, unless a profile used at boot that has "
    "per-core Curve Optimizer values, or the timed re-apply, sets them again"
)


def default_shadow_path() -> Path:
    """Where the trust-mode CO shadow lives: beside the other per-user state."""
    from corecycler.config.paths import user_home

    return user_home() / ".local" / "share" / "corecycler" / "co_shadow.json"


def _mtime(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def clear_shadow_file(path: Path | None = None) -> bool:
    """Empty the trust-mode shadow on disk without a driver instance (all
    cores count as stock). Also where there is none: without it the boot
    profile's values would be sent after sleep."""
    return _write_shadow(path or default_shadow_path(), {"offsets": {}})


def mark_co_unknown(path: Path | None = None) -> bool:
    """Something else set the cores and they cannot be read: nothing is sent after sleep."""
    return _write_shadow(path or default_shadow_path(), {"unknown": True})


def co_unknown(path: Path | None = None) -> bool:
    """:func:`mark_co_unknown` was called this boot, and not every core was written since: those
    that the file does not name are unknown, not 0."""
    try:
        data = json.loads((path or default_shadow_path()).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("unknown") is True and data.get("boot_id") == _read_boot_id() != ""


def _write_shadow(path: Path, what: dict) -> bool:
    from corecycler.config.paths import atomic_write, mkdir_for_user

    try:
        mkdir_for_user(path.parent)
        atomic_write(path, json.dumps({"boot_id": _read_boot_id(), **what}, indent=2))
    except OSError as exc:
        log.warning("Could not write CO shadow %s: %s", path, exc)
        return False
    return True


def forget_shadow_file(path: Path | None = None) -> bool:
    """Remove the recorded values. After sleep the boot profile's are sent then: see :func:`mark_co_unknown`."""
    path = path or default_shadow_path()
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Could not remove CO shadow %s: %s", path, exc)
        return False
    return True


def read_shadow_file(path: Path | None = None) -> dict[int, int]:
    """The shadow's values for this boot ({} when absent, stale or unreadable)."""
    return _recorded(path or default_shadow_path()) or {}


def _recorded(path: Path) -> dict[int, int] | None:
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or not data.get("boot_id") or data.get("boot_id") != _read_boot_id():
            return None
        offsets = {int(k): int(v) for k, v in data.get("offsets", {}).items()}
        return None if data.get("unknown") is True and not offsets else offsets
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _read_boot_id(path: Path = BOOT_ID_PATH) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


# Sane bounds for PBO power/current limits (PPT watts, TDC/EDC amps). The firmware
# enforces the true per-chip cap; this only rejects the unambiguously malformed:
# non-positive (a negative wraps to a huge unsigned limit once encoded as value*1000,
# effectively removing the cap) or absurdly large (a caller/UI bug). No real or
# near-future AMD CPU approaches 2000 W / 2000 A.
_PBO_LIMIT_MIN: int = 1
_PBO_LIMIT_MAX: int = 2000

# Physical core slots per CCD on every CO-capable generation this tool models
# (Zen 3/4/5 classic layouts: one 8-core CCX per CCD). Dense-CCX APU dies
# (Zen 4c/5c, >8 cores per L3 group) fall outside this model and keep the
# legacy core_id-derived addressing.
_SLOTS_PER_CCD: int = 8

# CCD stride inside the core-disable fuse address space: CCD n's fuse sits at
# ``core_fuse_addr + (n << 25)`` (ZenStates-Core Cpu.cs, ryzen_monitor).
_CCD_FUSE_SHIFT: int = 25


def _check_pbo_limit(name: str, value: int) -> None:
    """Fail closed on a malformed PBO limit before it is encoded and written."""
    if not _PBO_LIMIT_MIN <= value <= _PBO_LIMIT_MAX:
        raise ValueError(f"{name} limit {value} out of sane range [{_PBO_LIMIT_MIN}, {_PBO_LIMIT_MAX}]")


class CoreMapError(Exception):
    """The OS-core to SMU-slot mapping could not be discovered.

    Raised internally during ``RyzenSMU.set_topology`` and stored as
    ``core_map_error``; per-core CO operations then refuse instead of
    addressing slots that may belong to different or fused-off cores.
    """


def core_map_blocked(smu) -> str | None:
    """The SMU's core-map failure reason, or None when per-core CO is usable.

    Accepts None and duck-typed test doubles: only a real, non-empty ``str``
    (the type of ``RyzenSMU.core_map_error``) blocks.
    """
    err = getattr(smu, "core_map_error", None)
    if isinstance(err, str) and err:
        return err
    return None


@dataclass(frozen=True, slots=True)
class SMUResponse:
    success: bool
    args: tuple[int, ...]
    raw: bytes


@dataclass(slots=True)
class SystemPBOState:
    """Snapshot of the current PBO/CO state from SMU and sysfs.

    Populated by ``RyzenSMU.detect_system_state()``. All values are
    runtime state — they reflect BIOS settings plus any SMU overrides.
    """

    # Per-core CO offsets (physical core id -> offset)
    co_offsets: dict[int, int | None] = field(default_factory=dict)

    # PBO power limits (from PM table or SMU query)
    ppt_limit_w: float | None = None
    tdc_limit_a: float | None = None
    edc_limit_a: float | None = None

    # PBO scalar (1.0 to 10.0)
    pbo_scalar: float | None = None

    # Boost frequency limit (MHz)
    boost_limit_mhz: int | None = None

    # Max observed frequency from cpufreq (accounts for boost override + BCLK)
    max_freq_mhz: float | None = None

    # Whether OC mode is enabled
    oc_mode: bool | None = None

    # Fastest core index (from SMU)
    fastest_core: int | None = None

    # CPU generation detected
    generation: CPUGeneration | None = None

    # Whether ryzen_smu driver is available
    smu_available: bool = False


class RyzenSMU:
    """Interface to the ryzen_smu kernel module for reading/writing CO offsets.

    CO offsets set through this driver are VOLATILE — they live in SMU firmware
    SRAM and are lost on reboot, sleep, or driver reload. BIOS PBO settings
    are never touched.

    Safety features:
      - ``dry_run`` mode: logs intended writes without touching hardware
      - Read-back verification after every CO write
      - ``backup_co_offsets()`` / ``restore_co_offsets()`` for save/restore
      - Permission pre-check before attempting writes

    ``trust_writes`` mode is for CPUs whose CO read command returns garbage
    while the write command works (e.g. Strix Halo): an SMU-accepted write is
    assumed applied, recorded in a per-boot shadow store, and reads return the
    shadow instead of querying the SMU. Values are then assumed, not verified.
    """

    def __init__(
        self,
        commands: SMUCommandSet,
        sysfs_path: Path = SYSFS_BASE,
        dry_run: bool = False,
        trust_writes: bool = False,
        shadow_path: Path | None = None,
    ) -> None:
        self.commands = commands
        self.sysfs = sysfs_path
        self.last_error = ""  # why the last single-core CO write failed
        self.dry_run = dry_run
        # Re-entrant: trust-mode writes and reapply_shadow hold it across a
        # send plus the shadow update, and _send_command takes it again inside.
        self._smu_lock = threading.RLock()
        self._shadow_path = shadow_path
        self._shadow: dict[int, int] = {}
        self._shadow_loaded = False
        # mtime of the shadow file as this process last loaded or wrote it: a
        # newer file was written by another process (e.g. a panic run).
        self._shadow_mtime: int | None = None
        self._trust_writes = False
        self._backup: dict[int, int] | None = None
        # Legacy CCD map {core_id: ccd_index} from L3 topology, used only when
        # no discovered core map exists (set_topology never called, or a dense
        # layout outside the 8-slot-per-CCD model). The full addressing truth
        # lives in _core_map.
        self._topology_ccd: dict[int, int] | None = None
        # Discovered addressing map {core_id: (ccd_index, physical_slot)} and
        # its fail-closed error state. See set_topology.
        self._core_map: dict[int, tuple[int, int]] | None = None
        self._core_map_error: str | None = None
        self._known_core_ids: list[int] | None = None
        self._offline_hint = ""
        self.trust_writes = trust_writes

    def set_topology(self, topology) -> None:
        """Discover how OS core ids map onto SMU (CCD, physical slot) addresses.

        The SMU addresses cores by physical slot within a CCD, counting
        fused-off cores. The kernel's /proc/cpuinfo "core id" (the APIC-ID
        decode from CPUID Fn8000_001E) is that physical numbering on most
        machines -- a fused-off core leaves a hole -- but some BIOS/AGESA
        builds renumber core ids contiguously on harvested parts instead
        (field-reported on a 5600X, issue #11), and the ids alone then hide
        which slots are fused off.

        Mapping rules, per L3 group (falling back to ``core_id // 8`` grouping
        when L3 info is absent):
          - A full 8-core group maps to identity slots under any numbering
            scheme -- no SMU traffic.
          - A group with a hole INTERNAL to its own 8-slot window proves the
            physical numbering: slot = ``core_id % 8``, CCD from L3. Only
            internal holes count -- a hole BETWEEN windows proves nothing,
            because a per-CCD-compacting firmware keeps the window stride --
            and only while every present CPU is online, because a
            fully-offlined core fakes a hole.
          - Every other harvested group is ambiguous (its slots form the
            0..n-1 prefix, it spans windows, or its holes are untrusted): the
            CCD's core-disable fuse is read over SMN and the group's cores map
            onto the live slots in ascending order (the same order-preserving
            mapping the Windows tools build from that fuse). The CO read
            cannot stand in for it -- it answers on every in-range slot,
            fused-off ones included (issue #11).
          - A fuse that cannot be read or disagrees with the OS core count stores
            ``core_map_error`` and every per-core CO operation refuses --
            failing closed beats tuning a different core than the one under
            test. While discovery runs, ``core_map_error`` holds a sentinel so
            a concurrent reader refuses rather than falling open to legacy
            addressing.

        The whole discovery is gated on the generation's declared
        ``uniform_8core_ccds`` (classic 8-slot CCD/CCX layout, verified): a
        generation without it, and any L3 group larger than 8 cores (dense
        Zen 4c/5c CCX dies), keeps the legacy core_id-derived addressing
        bit-for-bit.
        """
        self._topology_ccd = {}
        for core_id, core_info in topology.cores.items():
            if core_info.ccd is not None:
                self._topology_ccd[core_id] = core_info.ccd
        self._core_map = None
        self._core_map_error = "core map discovery in progress"
        ids = sorted(topology.cores)
        self._known_core_ids = ids or None
        if not ids or not self.commands.has_co or not self.commands.uniform_8core_ccds:
            self._core_map_error = None
            return
        groups = self._group_cores(topology, ids)
        if groups is None:
            self._core_map_error = None
            return
        fully_online = getattr(topology, "cpus_all_online", True) is not False
        self._offline_hint = "" if fully_online else " (some present CPUs are offline — online all cores for CO tuning)"
        core_map: dict[int, tuple[int, int]] = {}
        try:
            for encode_ccd in sorted(groups):
                group_ids = groups[encode_ccd]
                slots = self._derive_group_slots(group_ids, fully_online)
                if slots is None:
                    slots = self._fuse_group_slots(encode_ccd, len(group_ids))
                core_map.update((cid, (encode_ccd, slot)) for cid, slot in zip(group_ids, slots, strict=True))
        except CoreMapError as exc:
            self._core_map_error = str(exc)
            log.error("SMU core mapping unavailable: %s", exc)
            return
        self._core_map = core_map
        self._core_map_error = None

    @staticmethod
    def _derive_group_slots(group_ids: list[int], holes_trusted: bool) -> list[int] | None:
        """Slots this group's numbering proves by itself; None means read the fuse.

        A full 8-core group is identity under any numbering scheme. Only a
        hole INTERNAL to the group's own 8-slot window proves physical
        numbering, and only while every present CPU is online (an offlined
        core fakes a hole). A 0..n-1 prefix is ambiguous, and a group spanning
        windows is renumbered -- a per-CCD-compacting firmware keeps the
        window stride, so a hole BETWEEN windows proves nothing.
        """
        windows = {cid // _SLOTS_PER_CCD for cid in group_ids}
        if len(windows) != 1:
            return None
        rel = [cid % _SLOTS_PER_CCD for cid in group_ids]
        if rel == list(range(len(group_ids))):
            return rel if len(group_ids) == _SLOTS_PER_CCD else None
        return rel if holes_trusted else None

    @staticmethod
    def _group_cores(topology, ids: list[int]) -> dict[int, list[int]] | None:
        """Group core ids by encode-CCD index; None for unmodeled dense layouts.

        L3-detected CCDs are used when every core has one (the CCD index the CO
        argument encodes); otherwise the ``core_id // 8`` window. Ids stay
        ascending within each group.
        """
        by_l3 = all(topology.cores[cid].ccd is not None for cid in ids)
        groups: dict[int, list[int]] = {}
        for cid in ids:
            key = topology.cores[cid].ccd if by_l3 else cid // _SLOTS_PER_CCD
            groups.setdefault(key, []).append(cid)
        if any(len(members) > _SLOTS_PER_CCD for members in groups.values()):
            return None
        return groups

    # ------------------------------------------------------------------
    # Normal user: the mailbox and smn stay root-only, so every SMU command
    # this driver sends goes through the root helper's allowlist instead.
    # ------------------------------------------------------------------

    def _via_helper(self) -> bool:
        if self.sysfs != SYSFS_BASE or os.geteuid() == 0:
            return False
        if os.access(self.sysfs / "smu_args", os.W_OK):
            return False  # an older grant still in place: write directly
        from corecycler import access

        # outside the group every read would ask for the admin password
        return access.use_helper() is not None and access.in_group()

    def _helper_smu(self, mailbox: str, cmd: int, args: tuple[int, ...]) -> SMUResponse:
        """One SMU command through ``zenwatt-hw smu``; fails closed like a direct send."""
        from corecycler.access.setup import run_helper

        fail = SMUResponse(success=False, args=(0,) * 6, raw=b"")
        if any(not 0 <= a <= 0xFFFFFFFF for a in args):
            return fail
        code, out, err = run_helper(["smu", mailbox, f"{cmd:#x}", *(str(a) for a in args)])
        if code != 0:
            log.debug("helper SMU command %s %#x failed: %s", mailbox, cmd, err.strip())
            return fail
        try:
            nums = [int(x) for x in out.split()]
            status, resp = nums[0], tuple(nums[1:7])
            raw = struct.pack("<6I", *resp)
        except (ValueError, IndexError, struct.error):
            return fail
        return SMUResponse(success=(status == 1), args=resp, raw=raw)

    def _send_many(self, reqs: list[tuple[str, int, tuple[int, ...]]]) -> list[SMUResponse]:
        """Send several SMU commands in order: one ``zenwatt-hw smu-batch`` call
        per 64 through the helper (one password-free spawn, one lock), else one
        by one. ``reqs`` holds (mailbox, cmd, args)."""
        if not self._via_helper():
            return [
                self._send_command(c, a) if mb == self.commands.mailbox else self._send_rsmu_command(c, a)
                for mb, c, a in reqs
            ]
        from corecycler.access.setup import run_helper

        fail = SMUResponse(success=False, args=(0,) * 6, raw=b"")
        out_all: list[SMUResponse] = []
        for i in range(0, len(reqs), SMU_BATCH_MAX):
            chunk = reqs[i : i + SMU_BATCH_MAX]
            lines = []
            for mb, c, a in chunk:
                full = (tuple(a) + (0,) * 6)[:6]
                lines.append(" ".join([mb, f"{c:#x}", *(str(x) for x in full)]))
            code, out, err = run_helper(["smu-batch"], stdin="\n".join(lines) + "\n")
            rows = out.splitlines() if code == 0 else []
            if code != 0 or len(rows) != len(chunk):
                log.debug("helper SMU batch failed: %s", err.strip())
                out_all += [fail] * len(chunk)
                continue
            for row in rows:
                try:
                    nums = [int(x) for x in row.split()]
                    resp = tuple(nums[1:7])
                    out_all.append(SMUResponse(success=(nums[0] == 1), args=resp, raw=struct.pack("<6I", *resp)))
                except (ValueError, IndexError, struct.error):
                    out_all.append(fail)
        return out_all

    def check_smn_readable(self) -> tuple[bool, str]:
        """Whether the SMN node can be driven at all. Returns (ok, message).

        Reading an SMN register means WRITING its address to ``smn`` and
        reading the result back, so an SMN read needs write permission on a
        file ryzen_smu ships root-only.
        """
        path = self.sysfs / "smn"
        if not path.exists():
            return False, f"sysfs file not found: {path}"
        if self._via_helper():
            return True, "OK (through the hardware access helper)"
        if not os.access(path, os.W_OK):
            return False, (
                f"no write permission on {path} — an SMN read is a write of the "
                f"address, and ryzen_smu ships this file root-only; grant it to "
                f"the corecycler group like the other SMU files, or run as root"
            )
        return True, "OK"

    def read_smn(self, address: int) -> int | None:
        """Read one 32-bit SMN register, or None if the read did not happen.

        The ryzen_smu ``smn`` node takes the address as a 4-byte write and
        hands the value back on the next read. A failed read leaves the
        driver's result register untouched, so a failure here must never
        decay into the previous read's value: it returns None.
        """
        path = self.sysfs / "smn"
        if self._via_helper():
            from corecycler.access.setup import run_helper

            code, out, err = run_helper(["smn-read", f"{address:#x}"])
            if code != 0:
                log.debug("SMN read of %#010x through the helper failed: %s", address, err.strip())
                return None
            try:
                return int(out.strip()) & 0xFFFFFFFF
            except ValueError:
                return None
        with self._smu_lock:
            try:
                path.write_bytes(struct.pack("<I", address))
                return struct.unpack("<I", path.read_bytes()[:4])[0]
            except (OSError, struct.error) as exc:
                log.debug("SMN read of %#010x failed: %s", address, exc)
                return None

    def _fuse_group_slots(self, encode_ccd: int, want: int) -> list[int]:
        """This CCD's live physical slots, from its SMN core-disable fuse.

        The fuse is the SMU's own record of which of the 8 slots exist (a set
        bit is a fused-off slot), and the only thing that resolves a renumbered
        core-id space -- the CO read answers on every in-range slot and so
        proves nothing (issue #11). Returns the live slots ascending when their
        count matches the ``want`` cores the OS reports for this CCD; raises
        CoreMapError, naming what to do about it, otherwise.
        """
        addr = self.commands.core_fuse_addr
        if addr is None:
            raise CoreMapError(
                f"core ids on this CPU are renumbered and no core-disable fuse "
                f"address is verified for {self.commands.generation.name}, so "
                f"the fused-off slots cannot be located -- per-core CO stays "
                f"disabled instead of writing to the wrong cores; please report "
                f"this output{self._offline_hint}"
            )
        if encode_ccd and self.commands.core_fuse_die_wide:
            raise CoreMapError(
                f"the {self.commands.generation.name} core-disable fuse covers the "
                f"whole die, but the topology shows CCD {encode_ccd} -- per-core CO "
                f"stays disabled instead of writing to the wrong cores; please "
                f"report this output"
            )
        ok, msg = self.check_smn_readable()
        if not ok:
            raise CoreMapError(
                f"core ids on this CPU are renumbered, so the SMU core-disable "
                f"fuse has to be read to find the fused-off slots: {msg} -- "
                f"per-core CO stays disabled until then"
            )
        fuse = self.read_smn(addr + (encode_ccd << _CCD_FUSE_SHIFT))
        if fuse is None:
            raise CoreMapError(
                f"core ids on this CPU are renumbered and the CCD-{encode_ccd} "
                f"core-disable fuse read failed on an otherwise writable smn "
                f"file -- per-core CO stays disabled instead of writing to the "
                f"wrong cores; please report this output"
            )
        disabled = (fuse >> self.commands.core_fuse_shift) & 0xFF
        live = [slot for slot in range(_SLOTS_PER_CCD) if not (disabled >> slot) & 1]
        if len(live) == want:
            return live
        raise CoreMapError(
            f"core ids on this CPU are renumbered and the CCD-{encode_ccd} "
            f"core-disable fuse disagrees with the OS: fuse {disabled:#04x} "
            f"leaves {len(live)} live slots {live} but the OS reports {want} "
            f"cores -- per-core CO stays disabled instead of writing to the "
            f"wrong cores; please report this output{self._offline_hint}"
        )

    @property
    def core_map(self) -> dict[int, tuple[int, int]] | None:
        """Discovered {core_id: (ccd, slot)} addressing map, if any."""
        return dict(self._core_map) if self._core_map is not None else None

    @property
    def core_map_error(self) -> str | None:
        """Why per-core CO is refused, or None when addressing is usable."""
        return self._core_map_error

    def _co_address(self, core_id: int) -> tuple[int | None, int | None] | None:
        """(ccd, slot) for encode_co_arg, or None when the write must refuse.

        None means either the map discovery failed (core_map_error holds why)
        or the caller named a core the discovered map does not contain.
        """
        if self._core_map_error is not None:
            return None
        if self._core_map is not None:
            return self._core_map.get(core_id)
        ccd = self._topology_ccd.get(core_id) if self._topology_ccd else None
        return (ccd, None)

    @staticmethod
    def is_available(sysfs_path: Path = SYSFS_BASE) -> bool:
        """Check if ryzen_smu driver is loaded and accessible."""
        return sysfs_path.exists() and (sysfs_path / "smu_args").exists()

    def check_writable(self) -> tuple[bool, str]:
        """Check if the sysfs files are writable before attempting any write.

        Returns (ok, message).  Call this early to give the user a clear
        error instead of a cryptic ``PermissionError`` mid-write.
        """
        if not self.is_available(self.sysfs):
            return False, f"the ryzen_smu driver is not loaded (sysfs file not found: {self.sysfs / 'smu_args'})"
        for name in ("smu_args", self._get_cmd_filename()):
            p = self.sysfs / name
            if not p.exists():
                return False, f"sysfs file not found: {p}"
            if self._via_helper():
                continue
            if not os.access(p, os.W_OK):
                return False, f"No write permission on {p} — run as root or fix udev rules"
        return True, "OK"

    # ------------------------------------------------------------------
    # Trust-writes mode: shadow store of accepted CO writes
    # ------------------------------------------------------------------

    @property
    def trust_writes(self) -> bool:
        return self._trust_writes

    @trust_writes.setter
    def trust_writes(self, enabled: bool) -> None:
        self._trust_writes = bool(enabled)
        if self._trust_writes and not self._shadow_loaded:
            self._load_shadow()

    def _shadow_file(self) -> Path:
        return self._shadow_path if self._shadow_path is not None else default_shadow_path()

    def _load_shadow(self) -> None:
        """Load the persisted shadow; a file from another boot is discarded
        because CO resets to 0 on every reboot."""
        self._shadow_loaded = True
        path = self._shadow_file()
        self._shadow_mtime = _mtime(path)
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("CO shadow %s unreadable (%s) — starting empty", path, exc)
            return
        if not isinstance(data, dict) or data.get("boot_id") != _read_boot_id() or not data.get("boot_id"):
            log.info("CO shadow %s is from another boot — discarded (CO resets on reboot)", path)
            return
        try:
            offsets = {int(k): int(v) for k, v in data.get("offsets", {}).items()}
        except (AttributeError, TypeError, ValueError) as exc:
            log.warning("CO shadow %s malformed (%s) — starting empty", path, exc)
            return
        with self._smu_lock:
            self._shadow = offsets
        log.info("Loaded CO shadow for this boot: %s", offsets)

    def _save_shadow(self, written: Iterable[int] = (), unknown: bool | None = None) -> None:
        """Persist the shadow atomically. ``written``: the cores just set. A
        failed save is logged, never raised: the hardware write it records has
        already succeeded."""
        from corecycler.config.paths import atomic_write, mkdir_for_user
        from corecycler.engine.execution import _suspended_seconds

        path = self._shadow_file()
        others = {c for c, v in (self.recorded_co() or {}).items() if v and self._shadow.get(c)} - set(written)
        at = self._recorded_asleep() if others else None
        data = {
            "boot_id": _read_boot_id(),
            "asleep": _suspended_seconds() if at is None else at,
            "offsets": {str(k): v for k, v in sorted(self._shadow.items())},
        }
        if unknown is None:  # until every core was written
            every = set(self._known_core_ids or [])
            unknown = co_unknown(path) and not (every and self._shadow.keys() >= every)
        if unknown:
            data["unknown"] = True
        try:
            mkdir_for_user(path.parent)
            atomic_write(path, json.dumps(data, indent=2))
        except OSError as exc:
            log.warning("Could not persist CO shadow to %s: %s", path, exc)
            self._forget_shadow_file(path)
        self._shadow_mtime = _mtime(path)

    @staticmethod
    def _forget_shadow_file(path: Path) -> None:
        """The file holds older values than the chip: after sleep they must not be sent."""
        from corecycler.config.paths import rights_for

        try:
            with rights_for(path):
                path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("Could not remove the outdated CO shadow %s: %s", path, exc)

    def _record_verified(self, values: dict[int, int]) -> None:
        """Outside trust mode: keep what the chip took, only to send it again after sleep."""
        if values:
            with self._smu_lock:
                self._reload_shadow_if_changed()
                recorded = self.recorded_co()  # None: a save failed, or nothing was written yet
                self._shadow = {**(self._shadow if recorded is None else recorded), **values}
                self._shadow_loaded = True
                self._save_shadow(values)

    def recorded_co(self) -> dict[int, int] | None:
        """What this app last wrote per core this boot; None when it wrote nothing, or that is unknown."""
        return _recorded(self._shadow_file())

    def co_unknown(self) -> bool:
        """The user had the cores set by something else, and nothing can tell to what."""
        return co_unknown(self._shadow_file())

    def forget_values(self) -> None:
        """Drop the values held in memory only, after a save that failed: they are not in force any more."""
        with self._smu_lock:
            self._shadow = {}

    def co_from_before_sleep(self) -> bool:
        """The recorded values were set before the PC slept, which resets them, and not all sent since."""
        from corecycler.engine.execution import _suspended_seconds

        if not any((self.recorded_co() or {}).values()):
            return False
        at = self._recorded_asleep()
        return at is not None and _suspended_seconds() - at > 1

    def _recorded_asleep(self) -> float | None:
        """How long the PC had slept in all when every recorded value was last on the chip."""
        try:
            at = json.loads(self._shadow_file().read_text())["asleep"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return at if isinstance(at, int | float) else None

    def clear_shadow(self) -> None:
        """Forget every recorded value (all cores count as stock), so the
        re-applier has nothing to put back. Writes nothing to the SMU."""
        with self._smu_lock:
            self._shadow = {}
            self._shadow_loaded = True
            self._save_shadow()

    def _reload_shadow_if_changed(self) -> None:
        """Pick up a shadow file another process wrote since this one last
        loaded or wrote it (a panic run clears it from outside)."""
        mtime = _mtime(self._shadow_file())
        if mtime is None and self._shadow_mtime is not None:
            log.info("CO shadow was removed by another process: its values are unknown")
            with self._smu_lock:
                self._shadow = {}
                self._shadow_mtime = None
        elif mtime is not None and mtime != self._shadow_mtime:
            log.info("CO shadow changed on disk — reloading it")
            with self._smu_lock:
                self._shadow = {}
            self._load_shadow()

    def shadow_offsets(self) -> dict[int, int]:
        """Copy of the CO values this app last wrote per core this boot."""
        if not self._trust_writes:
            return self.recorded_co() or {}
        with self._smu_lock:
            self._reload_shadow_if_changed()
            return dict(self._shadow)

    @property
    def known_core_ids(self) -> list[int]:
        """The core ids of the loaded topology ([] before set_topology)."""
        return list(self._known_core_ids or [])

    def remember_co(self, offsets: dict[int, int], written: Iterable[int] = (), unknown: bool = False) -> None:
        """Make the shadow hold exactly ``offsets`` (core -> value): CO that
        ZenSMU wrote, or what a rollback put back, so what is sent again later
        is what the chip holds, never older values. ``written``: the cores just
        set. ``unknown``: the other cores are not at 0, nobody can tell
        (:func:`co_unknown`). Writes nothing to the SMU."""
        with self._smu_lock:
            self._shadow = {int(c): int(v) for c, v in offsets.items()}
            self._shadow_loaded = True
            self._save_shadow(written, unknown)

    def reapply_shadow(self, skip: Iterable[int] = ()) -> bool:
        """Re-send every non-zero shadow value with the per-core command, except on the cores in ``skip``.

        Holds the SMU lock for the whole pass so it cannot interleave with a
        tuner write. Returns False if any write is rejected; no-op in dry-run.
        The shadow is empty after a reboot, so nothing is ever re-applied
        across one.
        """
        if self.dry_run or not self.commands.has_co:
            return True
        ok = True
        with self._smu_lock:
            self._reload_shadow_if_changed()
            todo: list[tuple[int, int, int]] = []
            for core_id, value in sorted(self._shadow.items()):
                if value == 0 or core_id in skip:
                    continue
                addr = self._co_address(core_id)
                if addr is None:
                    log.warning("CO re-apply skipped for core %d: not addressable", core_id)
                    ok = False
                    continue
                ccd, slot = addr
                todo.append(
                    (core_id, value, encode_co_arg(core_id, value, self.commands.generation, ccd=ccd, slot=slot))
                )
            reqs = [(self.commands.mailbox, self.commands.set_co_cmd, (arg,)) for _, _, arg in todo]
            for (core_id, value, _), resp in zip(todo, self._send_many(reqs), strict=True):
                if resp.success:
                    log.debug("Re-applied core %d CO %d", core_id, value)
                else:
                    log.warning("SMU rejected CO re-apply for core %d value %d", core_id, value)
                    ok = False
            if ok and not skip and self.co_from_before_sleep():
                self._save_shadow(self._shadow)
        return ok

    # ------------------------------------------------------------------
    # Backup / restore
    # ------------------------------------------------------------------

    def backup_co_offsets(self, num_cores: int) -> dict[int, int]:
        """Save current CO offsets for all cores before modification.

        The backup is stored internally and can be restored with
        ``restore_co_offsets()``.  The dict is also returned for the caller
        to persist (e.g. write to a JSON file) if desired.

        Note: CO values are VOLATILE — they reset on reboot regardless.
        This backup guards against accidental *within-session* mistakes only.
        """
        offsets = self.get_all_co_offsets(num_cores)
        # Only store successfully-read values
        backup = {k: v for k, v in offsets.items() if v is not None}
        if not backup:
            log.error("No CO offset could be read, so an earlier backup is kept")
            return {}
        self._backup = backup
        log.info("Backed up CO offsets for %d cores: %s", len(backup), backup)
        return dict(backup)

    def restore_co_offsets(self) -> tuple[bool, list[int]]:
        """Restore previously backed-up CO offsets.

        Returns (all_ok, list_of_failed_core_ids).
        """
        if self._backup is None:
            log.warning("restore_co_offsets called with no backup available")
            return False, []
        failed = self.set_co_offsets(self._backup)
        ok = len(failed) == 0
        if ok:
            log.info("Restored CO offsets from backup successfully")
        else:
            log.error("Failed to restore CO offsets for cores: %s", failed)
        return ok, failed

    @property
    def backup_cores(self) -> list[int]:
        return sorted(self._backup or {})

    def has_backup(self) -> bool:
        """Return True if a backup has been taken this session."""
        return self._backup is not None

    # ------------------------------------------------------------------
    # Low-level SMU communication
    # ------------------------------------------------------------------

    def _get_cmd_filename(self) -> str:
        if self.commands.mailbox == "mp1":
            return "mp1_smu_cmd"
        return "rsmu_cmd"

    def _send_get_co(self, arg: int) -> SMUResponse:
        """Send the CO read on its own mailbox.

        APU generations set CO via MP1 but read it back via RSMU
        (get_co_mailbox="rsmu"); everything else reads on the default mailbox.
        """
        mailbox = self.commands.get_co_mailbox or self.commands.mailbox
        if mailbox == "rsmu" and self.commands.mailbox != "rsmu":
            return self._send_rsmu_command(self.commands.get_co_cmd, (arg,))
        return self._send_command(self.commands.get_co_cmd, (arg,))

    def _get_cmd_path(self) -> Path:
        """Get the command file path based on mailbox type."""
        return self.sysfs / self._get_cmd_filename()

    def _send_command(self, cmd: int, args: tuple[int, ...] = (0, 0, 0, 0, 0, 0)) -> SMUResponse:
        """Send an SMU command and read the response."""
        if self._via_helper():
            full = tuple(args) + (0,) * (6 - len(args))
            return self._helper_smu(self.commands.mailbox, cmd, full[:6])
        with self._smu_lock:
            args_path = self.sysfs / "smu_args"
            cmd_path = self._get_cmd_path()

            # pack 6 x uint32 arguments
            if len(args) < 6:
                args = args + (0,) * (6 - len(args))
            # Fail closed: an out-of-range arg, a permission error, or a truncated
            # sysfs response must return a failed SMUResponse, never raise or write a
            # coerced wrong value. A failed pack means we never write at all.
            try:
                packed_args = struct.pack("<6I", *args[:6])
                args_path.write_bytes(packed_args)
                cmd_path.write_bytes(struct.pack("<I", cmd))
                resp_cmd = cmd_path.read_bytes()
                resp_args_raw = args_path.read_bytes()
                status = struct.unpack("<I", resp_cmd[:4])[0]
                resp_args = struct.unpack("<6I", resp_args_raw[:24])
            except (OSError, struct.error) as exc:
                log.debug("SMU command %#x failed: %s", cmd, exc)
                return SMUResponse(success=False, args=(0,) * 6, raw=b"")

            return SMUResponse(
                success=(status == 1),
                args=resp_args,
                raw=resp_args_raw,
            )

    def _send_rsmu_command(self, cmd: int, args: tuple[int, ...] = (0, 0, 0, 0, 0, 0)) -> SMUResponse:
        """Send an RSMU command regardless of the default mailbox.

        PBO limit commands use RSMU even on Zen 3 (which defaults to MP1 for CO).
        """
        if self._via_helper():
            full = tuple(args) + (0,) * (6 - len(args))
            return self._helper_smu("rsmu", cmd, full[:6])
        with self._smu_lock:
            args_path = self.sysfs / "smu_args"
            cmd_path = self.sysfs / "rsmu_cmd"

            if len(args) < 6:
                args = args + (0,) * (6 - len(args))
            # Fail closed on a bad arg / permission error / truncated response.
            try:
                packed_args = struct.pack("<6I", *args[:6])
                args_path.write_bytes(packed_args)
                cmd_path.write_bytes(struct.pack("<I", cmd))
                resp_cmd = cmd_path.read_bytes()
                resp_args_raw = args_path.read_bytes()
                status = struct.unpack("<I", resp_cmd[:4])[0]
                resp_args = struct.unpack("<6I", resp_args_raw[:24])
            except (OSError, struct.error) as exc:
                log.debug("RSMU command %#x failed: %s", cmd, exc)
                return SMUResponse(success=False, args=(0,) * 6, raw=b"")

            return SMUResponse(success=(status == 1), args=resp_args, raw=resp_args_raw)

    # ------------------------------------------------------------------
    # CO offset read/write
    # ------------------------------------------------------------------

    def get_co_offset(self, core_id: int) -> int | None:
        """Read the current CO offset for a physical core.

        CO values are VOLATILE and reset to zero on reboot.
        """
        if not self.commands.has_co:
            return None
        addr = self._co_address(core_id)
        if addr is None:
            log.error(
                "CO read refused for core %d: %s",
                core_id,
                self._core_map_error or "core is not in the discovered core map",
            )
            return None
        if self._trust_writes:
            if not self.is_available(self.sysfs):
                return None
            # Read-back is unsupported: report what this app last wrote.
            with self._smu_lock:
                self._reload_shadow_if_changed()
                return self._shadow.get(core_id, 0)
        arg = self._co_read_arg(core_id, addr)
        if arg is None:
            return None
        resp = self._send_get_co(arg)
        if not resp.success:
            return None
        return decode_co_arg(core_id, resp.args[0], self.commands.generation)

    def _co_read_arg(self, core_id: int, addr: tuple[int | None, int | None]) -> int | None:
        ccd, slot = addr
        arg = encode_co_arg(core_id, 0, self.commands.generation, ccd=ccd, slot=slot)
        if self.commands.get_co_by_slot:
            if arg >> 24:
                log.error(
                    "CO read refused for core %d: %s reads CO by bare slot, which cannot carry the CCD/CCX bits of %#x",
                    core_id,
                    self.commands.generation.name,
                    arg,
                )
                return None
            arg >>= 20
        return arg

    def get_co_offsets(self, core_ids) -> dict[int, int | None]:
        """Read several cores' CO offsets; one helper call (smu-batch) as a
        normal user, else one read per core."""
        core_ids = list(core_ids)
        if not self.commands.has_co or self._trust_writes or not self._via_helper():
            return {core_id: self.get_co_offset(core_id) for core_id in core_ids}
        result: dict[int, int | None] = dict.fromkeys(core_ids)
        mailbox = self.commands.get_co_mailbox or self.commands.mailbox
        todo: list[tuple[int, int]] = []
        for core_id in core_ids:
            addr = self._co_address(core_id)
            arg = None if addr is None else self._co_read_arg(core_id, addr)
            if arg is None:
                if addr is None:
                    log.error("CO read refused for core %d: %s", core_id, self._core_map_error or "not addressable")
                continue
            todo.append((core_id, arg))
        resps = self._send_many([(mailbox, self.commands.get_co_cmd, (arg,)) for _, arg in todo])
        for (core_id, _), resp in zip(todo, resps, strict=True):
            if resp.success:
                result[core_id] = decode_co_arg(core_id, resp.args[0], self.commands.generation)
        return result

    def set_co_offsets(self, values: dict[int, int]) -> list[int]:
        """Set several cores' CO offsets; returns the core ids that failed.

        As a normal user the writes go in one helper call and the read-back
        in a second (smu-batch); otherwise each core goes through
        ``set_co_offset`` with its own guards and verification."""
        if not values or self.dry_run or not self.commands.has_co or not self._via_helper():
            return [c for c, v in values.items() if not self.set_co_offset(c, v)]
        co_min, co_max = self.commands.co_range
        for core_id, value in values.items():
            if not co_min <= value <= co_max:
                raise ValueError(f"CO value {value} out of range [{co_min}, {co_max}] for core {core_id}")
        failed: list[int] = []
        todo: list[tuple[int, int, int]] = []
        for core_id, value in values.items():
            addr = self._co_address(core_id)
            if addr is None:
                log.error("CO write refused for core %d: %s", core_id, self._core_map_error or "not addressable")
                failed.append(core_id)
                continue
            ccd, slot = addr
            todo.append((core_id, value, encode_co_arg(core_id, value, self.commands.generation, ccd=ccd, slot=slot)))
        with self._smu_lock:
            resps = self._send_many([(self.commands.mailbox, self.commands.set_co_cmd, (arg,)) for _, _, arg in todo])
            written = []
            if self._trust_writes:
                self._reload_shadow_if_changed()
            for (core_id, value, _), resp in zip(todo, resps, strict=True):
                if not resp.success:
                    log.error("SMU rejected CO write for core %d value %d", core_id, value)
                    failed.append(core_id)
                elif self._trust_writes:
                    self._shadow[core_id] = value
                else:
                    written.append((core_id, value))
            if self._trust_writes:
                self._save_shadow([c for c in values if c not in failed])
        if written:
            readback = self.get_co_offsets([c for c, _ in written])
            for core_id, value in written:
                if readback.get(core_id) != value:
                    log.error(
                        "CO read-back mismatch for core %d: wrote %d, read back %s",
                        core_id,
                        value,
                        readback.get(core_id),
                    )
                    failed.append(core_id)
            self._record_verified({c: v for c, v in written if c not in failed})
        return failed

    def set_co_offset(self, core_id: int, value: int) -> bool:
        """Set the CO offset for a physical core. Returns True on success.

        CO values are VOLATILE — they live in SMU SRAM and reset on reboot.
        Your BIOS PBO settings are never modified.

        Safety:
          - Range-checked against the generation's CO limits
          - In ``dry_run`` mode, logs the intended write without touching HW
          - Verifies via read-back that the value was applied correctly
            (in ``trust_writes`` mode an accepted write is assumed applied
            and recorded in the shadow store instead)
          - Pre-checks file permissions before writing
        """
        self.last_error = ""
        if not self.commands.has_co:
            self.last_error = "this CPU has no Curve Optimizer support"
            log.error(
                "Generation %s does not support Curve Optimizer",
                self.commands.generation.name,
            )
            return False

        co_min, co_max = self.commands.co_range
        if not co_min <= value <= co_max:
            raise ValueError(f"CO value {value} out of range [{co_min}, {co_max}] for {self.commands.generation.name}")

        # --- core-address guard (before dry-run: never simulate an
        # unaddressable write) ---
        addr = self._co_address(core_id)
        if addr is None:
            self.last_error = self._core_map_error or "core is not in the discovered core map"
            log.error(
                "CO write refused for core %d: %s",
                core_id,
                self.last_error,
            )
            return False

        # --- dry-run guard ---
        if self.dry_run:
            log.info("[DRY RUN] Would set core %d CO to %d (not written)", core_id, value)
            return True

        # --- permission pre-check ---
        ok, msg = self.check_writable()
        if not ok:
            self.last_error = msg
            log.error("Permission check failed before CO write: %s", msg)
            return False

        ccd, slot = addr
        arg = encode_co_arg(core_id, value, self.commands.generation, ccd=ccd, slot=slot)
        if self._trust_writes:
            with self._smu_lock:
                resp = self._send_command(self.commands.set_co_cmd, (arg,))
                if not resp.success:
                    self.last_error = "the SMU refused the write"
                    log.error("SMU rejected CO write for core %d value %d", core_id, value)
                    return False
                self._reload_shadow_if_changed()
                self._shadow[core_id] = value
                self._save_shadow([core_id])
            log.info("Set core %d CO to %d (assumed applied; read-back unsupported)", core_id, value)
            return True

        resp = self._send_command(self.commands.set_co_cmd, (arg,))
        if not resp.success:
            self.last_error = "the SMU refused the write"
            log.error("SMU rejected CO write for core %d value %d", core_id, value)
            return False

        # --- read-back verification ---
        readback = self.get_co_offset(core_id)
        if readback != value:
            self.last_error = f"read-back mismatch: wrote {value}, read back {readback}"
            log.error(
                "CO read-back mismatch for core %d: wrote %d, read back %s",
                core_id,
                value,
                readback,
            )
            return False

        self._record_verified({core_id: value})
        log.info("Set core %d CO to %d (verified)", core_id, value)
        return True

    def set_all_co(self, value: int) -> bool:
        """Set CO offset for ALL cores at once. Returns True on success.

        Uses the SetAllDldoPsmMargin command if available.
        Returns False if the set-all command is not available for this generation.
        """
        if not self.commands.has_co:
            return False

        co_min, co_max = self.commands.co_range
        if not co_min <= value <= co_max:
            raise ValueError(f"CO value {value} out of range [{co_min}, {co_max}] for {self.commands.generation.name}")

        # The all-cores command takes no core address, but its read-back
        # verification does — with no usable core map the write would be
        # unverifiable, so it refuses like the per-core path.
        if self._core_map_error is not None:
            log.error("set_all_co refused: %s", self._core_map_error)
            return False

        if self.dry_run:
            log.info("[DRY RUN] Would set all cores CO to %d (not written)", value)
            return True

        if self.commands.set_all_co_cmd is not None and self._trust_writes:
            margin = value & 0xFFFF
            with self._smu_lock:
                resp = self._send_command(self.commands.set_all_co_cmd, (margin,))
                if not resp.success:
                    log.error("SMU rejected set_all_co with value %d", value)
                    return False
                if not self._known_core_ids:
                    log.warning("set_all_co: no topology loaded — the CO shadow cannot record per-core values")
                for core_id in self._known_core_ids or []:
                    self._shadow[core_id] = value
                self._save_shadow(self._known_core_ids or [])
            log.info("Set all cores CO to %d (assumed applied; read-back unsupported)", value)
            return True

        if self.commands.set_all_co_cmd is not None:
            margin = value & 0xFFFF
            resp = self._send_command(self.commands.set_all_co_cmd, (margin,))
            if not resp.success:
                log.error("SMU rejected set_all_co with value %d", value)
                return False

            # Read-back verification on the first known core (core id 0 can be
            # a fused-off slot on harvested parts) to confirm the write took.
            readback_core = self._known_core_ids[0] if self._known_core_ids else 0
            readback = self.get_co_offset(readback_core)
            if readback != value:
                log.error(
                    "set_all_co read-back mismatch: wrote %d, read back %s from core %d",
                    value,
                    readback,
                    readback_core,
                )
                return False
            self._record_verified(dict.fromkeys(self._known_core_ids or [], value))
            return True
        return False

    def reset_all_co(self) -> bool:
        """Reset all CO offsets to 0 by delegating to ``set_all_co``.

        The delegate owns the whole refusal contract (range check, core-map
        guard, dry-run), so a dry-run reset can never report success for an
        operation the real path refuses.

        CO values are VOLATILE — this resets them to 0 for the current
        session only.  On reboot they return to whatever the BIOS sets.
        """
        return self.set_all_co(0)

    def get_all_co_offsets(self, num_cores: int) -> dict[int, int | None]:
        """Read CO offsets for all cores.

        With a loaded topology this iterates the machine's real core-id set
        (ids are not contiguous on gap-preserving harvested parts: a 5900X
        runs 0-5 and 8-13), and ``num_cores`` is only the fallback domain
        ``range(num_cores)`` for callers that never loaded one.

        CO values are VOLATILE — they reset to zero on reboot.
        """
        core_ids = self._known_core_ids if self._known_core_ids is not None else range(num_cores)
        return self.get_co_offsets(core_ids)

    # ------------------------------------------------------------------
    # Boost frequency
    # ------------------------------------------------------------------

    def get_boost_limit(self) -> int | None:
        """Read the boost frequency limit (MHz). Zen 4/5 only."""
        cmd = self.commands.get_boost_limit_cmd
        if cmd is None:
            return None
        resp = self._send_rsmu_command(cmd)
        if not resp.success:
            return None
        return resp.args[0]

    def set_boost_limit(self, mhz: int) -> bool:
        """Set the boost frequency limit for all cores (MHz). Zen 4/5 only.

        Like CO offsets, this is VOLATILE and resets on reboot.
        No artificial cap is imposed — the hardware/firmware enforce
        actual limits. Users with PBO boost override +200 and BCLK 105+
        may see effective clocks above 6 GHz; this is expected.
        """
        cmd = self.commands.set_boost_limit_cmd
        if cmd is None:
            return False
        if self.dry_run:
            log.info("[DRY RUN] Would set boost limit to %d MHz (not written)", mhz)
            return True
        resp = self._send_rsmu_command(cmd, (encode_boost_limit_arg(mhz),))
        return resp.success

    # ------------------------------------------------------------------
    # PBO limits (PPT, TDC, EDC)
    # ------------------------------------------------------------------

    def set_ppt_limit(self, watts: int) -> bool:
        """Set PPT (Package Power Tracking) limit in watts. VOLATILE.

        Range-checked and raises ValueError on a malformed value before any write.
        """
        cmd = self.commands.set_ppt_cmd
        if cmd is None:
            return False
        _check_pbo_limit("PPT", watts)
        if self.dry_run:
            log.info("[DRY RUN] Would set PPT limit to %d W", watts)
            return True
        resp = self._send_rsmu_command(cmd, (encode_pbo_limit_arg(watts),))
        return resp.success

    def set_tdc_limit(self, amps: int) -> bool:
        """Set TDC (Thermal Design Current) limit in amps. VOLATILE.

        Range-checked and raises ValueError on a malformed value before any write.
        """
        cmd = self.commands.set_tdc_cmd
        if cmd is None:
            return False
        _check_pbo_limit("TDC", amps)
        if self.dry_run:
            log.info("[DRY RUN] Would set TDC limit to %d A", amps)
            return True
        resp = self._send_rsmu_command(cmd, (encode_pbo_limit_arg(amps),))
        return resp.success

    def set_edc_limit(self, amps: int) -> bool:
        """Set EDC (Electrical Design Current) limit in amps. VOLATILE.

        Range-checked and raises ValueError on a malformed value before any write.
        """
        cmd = self.commands.set_edc_cmd
        if cmd is None:
            return False
        _check_pbo_limit("EDC", amps)
        if self.dry_run:
            log.info("[DRY RUN] Would set EDC limit to %d A", amps)
            return True
        resp = self._send_rsmu_command(cmd, (encode_pbo_limit_arg(amps),))
        return resp.success

    # ------------------------------------------------------------------
    # PBO scalar
    # ------------------------------------------------------------------

    def get_pbo_scalar(self) -> float | None:
        """Read current PBO scalar (1.0 to 10.0)."""
        cmd = self.commands.get_pbo_scalar_cmd
        if cmd is None:
            return None
        resp = self._send_rsmu_command(cmd)
        if not resp.success:
            return None
        # Response is an IEEE 754 float in the first arg word
        raw_bytes = struct.pack("<I", resp.args[0])
        return struct.unpack("<f", raw_bytes)[0]

    def set_pbo_scalar(self, scalar: float) -> bool:
        """Set PBO scalar (1.0 to 10.0). VOLATILE."""
        cmd = self.commands.set_pbo_scalar_cmd
        if cmd is None:
            return False
        if not 0.0 <= scalar <= 10.0:
            raise ValueError(f"PBO scalar {scalar} out of range [0.0, 10.0]")
        if self.dry_run:
            log.info("[DRY RUN] Would set PBO scalar to %.1f", scalar)
            return True
        resp = self._send_rsmu_command(cmd, (encode_pbo_scalar_arg(scalar),))
        return resp.success

    # ------------------------------------------------------------------
    # System state detection
    # ------------------------------------------------------------------

    def detect_system_state(self, num_cores: int) -> SystemPBOState:
        """Read the current PBO/CO state from SMU and sysfs.

        This provides a snapshot of the system's current configuration,
        including CO offsets, PBO limits, boost override, and max frequency.
        Call this before starting a test to understand the baseline.
        """
        state = SystemPBOState(
            generation=self.commands.generation,
            smu_available=True,
        )

        # Read CO offsets
        if self.commands.has_co:
            state.co_offsets = self.get_all_co_offsets(num_cores)

        # Read boost limit
        state.boost_limit_mhz = self.get_boost_limit()

        # Read PBO scalar
        state.pbo_scalar = self.get_pbo_scalar()

        # Read fastest core
        if self.commands.get_fastest_core_cmd is not None:
            resp = self._send_rsmu_command(self.commands.get_fastest_core_cmd)
            if resp.success:
                state.fastest_core = resp.args[0]

        # Read max frequency from cpufreq sysfs (accounts for boost override + BCLK)
        state.max_freq_mhz = _read_max_freq_sysfs()

        return state

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def get_fastest_core(self) -> int | None:
        """Query the SMU for the fastest core index."""
        cmd = self.commands.get_fastest_core_cmd
        if cmd is None:
            return None
        resp = self._send_rsmu_command(cmd)
        if not resp.success:
            return None
        return resp.args[0]


# ===========================================================================
# Sysfs helpers for system state detection
# ===========================================================================


def _read_max_freq_sysfs() -> float | None:
    """Read max boost frequency from cpufreq sysfs (MHz).

    This reflects the actual boost limit including PBO boost override
    and BCLK scaling.
    """
    path = Path("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
    with contextlib.suppress(ValueError, OSError):
        if path.exists():
            return int(path.read_text().strip()) / 1000.0
    return None
