"""Per-CPU clock caps through cpufreq ``scaling_max_freq``.

The only writer of cpufreq limits in the app. Two kinds of cap share one
record so they always compose:

* test caps (tuner clock steps, wobble, sweep): ``apply``/``retarget`` for a
  segment, undone by :meth:`FreqCapper.restore` when it ends;
* a clock ceiling (``set_ceiling``): the Linux half of an Fmax below the
  firmware floor, kept until Fmax is raised, reset, or found stale.

Every CPU's original value is recorded in a small JSON file BEFORE the first
write, so a cap can always be undone: at segment end, by the stop/abort and
exit paths, and at the next start if the app died while a cap was live.

cpufreq applies a write to ``scaling_max_freq`` through a queued policy
update, so a read straight after a write can still show the old value. Every
write therefore waits until the read-back settles, and a restore that does
not settle keeps its record: a stale read must never be taken as an original.
A value is accepted within one driver step of the target (amd-pstate rounds
to its performance steps) and what the driver actually set is recorded.

A cap that cannot be written, or that the driver does not honour, is refused:
the caller runs uncapped and nothing is left changed.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

log = logging.getLogger(__name__)

SYSFS_CPU = Path("/sys/devices/system/cpu")

# Read-back slack for drivers that round the written limit to a supported step;
# raised to one performance step where the driver reports its scale.
_HONOUR_SLACK_KHZ = 25_000

# How long a write may take to show in the read-back (queued policy update).
SETTLE_S = 1.5
POLL_S = 0.01

# One lock for every instance in this process: they share the sysfs files and
# the record. A file lock beside the record covers other processes (the GUI
# and the background service); it is taken once per thread, re-entrantly.
_LOCK = threading.RLock()
_DEPTH = 0


def default_state_path() -> Path:
    """Where live caps are recorded: beside the other per-user state."""
    from corecycler.config.paths import user_home

    return user_home() / ".local" / "share" / "corecycler" / "freq_caps.json"


def target_khz(max_khz: int, min_khz: int, pct: int) -> int:
    """``pct`` of the hardware maximum, never below the allowed minimum."""
    return max(max_khz * pct // 100, min_khz)


def _boot_id() -> str:
    from corecycler.smu.driver import _read_boot_id

    return _read_boot_id()


@dataclass
class _Record:
    originals: dict[int, int] = field(default_factory=dict)  # value before any cap
    tests: dict[int, int] = field(default_factory=dict)  # live test cap targets
    driver: dict[int, int] = field(default_factory=dict)  # what the driver set last
    ceiling: int | None = None  # clock ceiling in kHz (Fmax below the floor)
    core_caps: dict[int, int] = field(default_factory=dict)  # per-CPU limit in kHz from a profile
    core_set: dict[int, int] = field(default_factory=dict)  # that set by core number (MHz), offline cores too
    held_set: dict[int, int] = field(default_factory=dict)  # a set lifted for a tuning run, put back at its end
    boot_id: str = ""

    def effective(self, cpu: int) -> int:
        vals = [self.originals[cpu]]
        if self.ceiling:
            vals.append(self.ceiling)
        if cpu in self.tests:
            vals.append(self.tests[cpu])
        if cpu in self.core_caps:
            vals.append(self.core_caps[cpu])
        return min(vals)


def _int_map(raw: object) -> dict[int, int]:
    out: dict[int, int] = {}
    for cpu, khz in raw.items() if isinstance(raw, dict) else ():
        if str(cpu).isdigit() and isinstance(khz, int) and not isinstance(khz, bool) and khz > 0:
            out[int(cpu)] = khz
    return out


class FreqCapper:
    """Caps and restores ``scaling_max_freq`` for a set of logical CPUs."""

    def __init__(
        self,
        sysfs_base: Path = SYSFS_CPU,
        state_file: Path | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base = Path(sysfs_base)
        self._state_file = state_file
        self._sleep = sleep
        self.settle_s = SETTLE_S
        self.poll_s = POLL_S

    @property
    def base(self) -> Path:
        return self._base

    @property
    def state_file(self) -> Path:
        return self._state_file or default_state_path()

    # --- sysfs ------------------------------------------------------------

    def _file(self, cpu: int, name: str) -> Path:
        return self._base / f"cpu{cpu}" / "cpufreq" / name

    def _read(self, cpu: int, name: str) -> int:
        return int(self._file(cpu, name).read_text().strip())

    def _write(self, cpu: int, value: int) -> None:
        with open(self._file(cpu, "scaling_max_freq"), "w") as f:
            f.write(str(value))

    def tolerance(self, cpu: int) -> int:
        """Read-back slack: one amd-pstate performance step, at least 25 MHz."""
        try:
            step = -(-self._read(cpu, "cpuinfo_max_freq") // self._read(cpu, "amd_pstate_highest_perf"))
        except (OSError, ValueError, ZeroDivisionError):
            return _HONOUR_SLACK_KHZ
        return max(_HONOUR_SLACK_KHZ, step)

    def _write_settled(self, cpu: int, value: int) -> int:
        """Write, then wait until the read-back shows it (within one step).
        Returns the last value read; OSError/ValueError propagate."""
        tol = self.tolerance(cpu)
        self._write(cpu, value)
        deadline = time.monotonic() + self.settle_s
        # Bounded by count too: never spin on a clock that does not move.
        polls = int(self.settle_s / self.poll_s) + 1 if self.poll_s > 0 else 100
        for _ in range(polls):
            got = self._read(cpu, "scaling_max_freq")
            if abs(got - value) <= tol or time.monotonic() >= deadline:
                break
            self._sleep(self.poll_s)
        return got

    def all_cpus(self) -> list[int]:
        """Every CPU with a cpufreq ``scaling_max_freq`` (online CPUs)."""
        out = []
        with contextlib.suppress(OSError):
            for d in self._base.iterdir():
                num = d.name[3:]
                if d.name.startswith("cpu") and num.isdigit() and (d / "cpufreq" / "scaling_max_freq").exists():
                    out.append(int(num))
        return sorted(out)

    # --- record -----------------------------------------------------------

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        global _DEPTH
        from corecycler.config.paths import as_user, hand_back_tree, mkdir_for_user

        with _LOCK:
            fd = None
            if _DEPTH == 0:
                try:
                    lock = self.state_file.with_suffix(".lock")
                    mkdir_for_user(lock.parent)
                    hand_back_tree(lock)
                    with as_user():
                        fd = os.open(lock, os.O_RDONLY | os.O_CREAT, 0o644)
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX)
                except OSError as e:  # the thread lock still holds
                    log.debug("clock-cap file lock unavailable: %s", e)
            _DEPTH += 1
            try:
                yield
            finally:
                _DEPTH -= 1
                if fd is not None:
                    os.close(fd)

    def _load(self) -> _Record:
        try:
            raw = json.loads(self.state_file.read_text())
        except FileNotFoundError:
            return _Record()
        except (OSError, ValueError) as e:
            log.error("cannot read clock-cap record %s: %s", self.state_file, e)
            return _Record()
        if not isinstance(raw, dict):
            return _Record()
        rec = _Record(
            originals=_int_map(raw.get("scaling_max_freq")),
            tests=_int_map(raw.get("test_caps")),
            driver=_int_map(raw.get("driver_set")),
            core_caps=_int_map(raw.get("core_caps_khz")),
            core_set=_int_map(raw.get("core_set_mhz")),
            held_set=_int_map(raw.get("held_core_set_mhz")),
            boot_id=str(raw.get("boot_id") or ""),
        )
        if (rec.core_set or rec.held_set) and raw.get("core_numbers") != "own":  # an earlier version's
            from corecycler.power.core_limits import renumbered

            rec.core_set, rec.held_set = renumbered(rec.core_set, self.base), renumbered(rec.held_set, self.base)
        ceiling = raw.get("ceiling_khz")
        if isinstance(ceiling, int) and not isinstance(ceiling, bool) and ceiling > 0:
            rec.ceiling = ceiling
        # A cap without its original cannot be undone, so it is not trusted.
        rec.tests = {c: v for c, v in rec.tests.items() if c in rec.originals}
        rec.driver = {c: v for c, v in rec.driver.items() if c in rec.originals}
        rec.core_caps = {c: v for c, v in rec.core_caps.items() if c in rec.originals}
        return rec

    def _save(self, rec: _Record) -> None:
        from corecycler.config.paths import atomic_write, mkdir_for_user, rights_for

        path = self.state_file
        if not rec.originals and not rec.core_set and not rec.held_set:
            with rights_for(path):
                path.unlink(missing_ok=True)
            return
        data: dict = {"scaling_max_freq": {str(c): v for c, v in sorted(rec.originals.items())}}
        if rec.tests:
            data["test_caps"] = {str(c): v for c, v in sorted(rec.tests.items())}
        if rec.ceiling:
            data["ceiling_khz"] = rec.ceiling
        if rec.core_caps:
            data["core_caps_khz"] = {str(c): v for c, v in sorted(rec.core_caps.items())}
        if rec.core_set:
            data["core_set_mhz"] = {str(c): v for c, v in sorted(rec.core_set.items())}
        if rec.held_set:
            data["held_core_set_mhz"] = {str(c): v for c, v in sorted(rec.held_set.items())}
        if rec.core_set or rec.held_set:
            data["core_numbers"] = "own"  # the processor's, gaps included
        if rec.driver:
            data["driver_set"] = {str(c): v for c, v in sorted(rec.driver.items())}
        if rec.boot_id:
            data["boot_id"] = rec.boot_id
        mkdir_for_user(path.parent)
        atomic_write(path, json.dumps(data))

    def has_recorded(self) -> bool:
        """True while any cap or ceiling is recorded as live (not yet restored)."""
        with self._locked():
            return bool(self._load().originals)

    def applied(self) -> dict[int, int]:
        """What the driver set for each capped CPU at the last write."""
        with self._locked():
            return dict(self._load().driver)

    def ceiling_khz(self) -> int | None:
        """The recorded clock ceiling, or None."""
        with self._locked():
            rec = self._load()
            return rec.ceiling if rec.originals else None

    # --- caps -------------------------------------------------------------

    def refusal(self, cpus: tuple[int, ...] | list[int]) -> str | None:
        """Why these CPUs cannot be capped, or None when they can."""
        if not cpus:
            return "no CPUs to cap"
        for cpu in cpus:
            for name in ("cpuinfo_max_freq", "cpuinfo_min_freq", "scaling_max_freq"):
                try:
                    self._read(cpu, name)
                except (OSError, ValueError) as e:
                    return f"cpu{cpu} {name} unreadable ({e})"
            if not os.access(self._file(cpu, "scaling_max_freq"), os.W_OK):
                return f"cpu{cpu} scaling_max_freq is not writable"
        return None

    def _floor(self, cpu: int) -> int:
        floor = self._read(cpu, "cpuinfo_min_freq")
        with contextlib.suppress(OSError, ValueError):  # optional file
            floor = max(floor, self._read(cpu, "scaling_min_freq"))
        return floor

    def _enforce(self, rec: _Record, cpus) -> str | None:
        """Write each CPU's effective limit; the reason the first one failed."""
        for cpu in cpus:
            want = rec.effective(cpu)
            try:
                got = self._write_settled(cpu, want)
            except (OSError, ValueError) as e:
                return f"cpu{cpu} scaling_max_freq write failed ({e})"
            rec.driver[cpu] = got
            if got > want + self.tolerance(cpu):
                return f"cpu{cpu} driver did not honour scaling_max_freq ({got} kHz after writing {want} kHz)"
        return None

    def _cap(self, cpus, pct: int, cancel: threading.Event | None) -> str | None:
        reason = self.refusal(cpus)
        if reason:
            return reason
        with self._locked():
            # Checked under the lock: once a stop is asked for, and the
            # caller's restore follows, nothing more is written.
            if cancel is not None and cancel.is_set():
                return "stopped"
            rec = self._load()
            for cpu in cpus:
                # A CPU already recorded keeps its true original, not a value
                # an earlier cap left behind.
                if cpu not in rec.originals:
                    rec.originals[cpu] = self._read(cpu, "scaling_max_freq")
                rec.tests[cpu] = target_khz(self._read(cpu, "cpuinfo_max_freq"), self._floor(cpu), pct)
            rec.boot_id = rec.boot_id or _boot_id()
            try:
                self._save(rec)
            except OSError as e:
                return f"cannot record original clock limits ({e})"
            reason = self._enforce(rec, cpus)
            with contextlib.suppress(OSError):
                self._save(rec)
            return reason

    def apply(self, cpus: tuple[int, ...] | list[int], pct: int, cancel: threading.Event | None = None) -> str | None:
        """Cap ``cpus`` to ``pct`` % of their maximum clock.

        Returns None when the cap is live, or the reason it was refused. A
        refusal leaves every CPU at the value it had before the call.
        """
        reason = self._cap(cpus, pct, cancel)
        if reason and reason != "stopped":
            self.restore(cpus)
        return reason

    def retarget(
        self, cpus: tuple[int, ...] | list[int], pct: int, cancel: threading.Event | None = None
    ) -> str | None:
        """Move the cap of ``cpus`` to ``pct`` % of their maximum, up or down,
        never above the recorded original. Records originals first like
        :meth:`apply`. None when the cap is live, else the reason it failed
        (the caller restores). With ``cancel`` set nothing is written."""
        return self._cap(cpus, pct, cancel)

    def offline(self, cpu: int) -> bool:
        """True when ``cpu`` is switched off (its ``online`` file reads 0)."""
        try:
            return (self._base / f"cpu{cpu}" / "online").read_text().strip() == "0"
        except OSError:
            return False  # cpu0 and kernels without CPU hotplug have no online file

    def _undo(self, rec: _Record, cpus, *, skip_offline: bool = True) -> list[int]:
        """Write each CPU back to its limit without test caps and drop the
        CPUs that are back at their original. Returns the CPUs that failed;
        they stay recorded so the next restore retries them. An offline CPU
        is left recorded and is not a failure: :meth:`sync_online` writes it
        once it is back online."""
        failed = []
        for cpu in cpus:
            if skip_offline and self.offline(cpu):
                log.info("cpu%d is offline; its clock limit is put back when it is online again", cpu)
                continue
            want = rec.effective(cpu)
            try:
                got = self._write_settled(cpu, want)
            except (OSError, ValueError) as e:
                log.error("cpu%d: restoring scaling_max_freq to %d kHz failed: %s", cpu, want, e)
                failed.append(cpu)
                continue
            if abs(got - want) > self.tolerance(cpu):
                # Not settled: a later read could be taken for the original.
                log.error("cpu%d: scaling_max_freq reads %d kHz after restoring %d kHz", cpu, got, want)
                failed.append(cpu)
                continue
            if want >= rec.originals[cpu]:
                rec.originals.pop(cpu)
                rec.driver.pop(cpu, None)
            else:
                rec.driver[cpu] = got
        return failed

    def restore(self, cpus: tuple[int, ...] | list[int] | None = None) -> bool:
        """Undo the test caps of ``cpus`` (all when None). True when every one
        is back. A clock ceiling stays in force (see :meth:`clear_ceiling`).

        Safe to call at any time and from any path (segment end, stop, abort,
        exit, start-up): with no record it does nothing.
        """
        with self._locked():
            rec = self._load()
            if not rec.originals:
                return True
            todo = sorted(rec.originals if cpus is None else set(cpus) & set(rec.originals))
            for cpu in todo:
                rec.tests.pop(cpu, None)
            failed = self._undo(rec, todo)
            if not rec.originals:
                rec.ceiling = None
                rec.core_caps = {}
            try:
                self._save(rec)
            except OSError as e:
                log.error("cannot update clock-cap record %s: %s", self.state_file, e)
            if failed:
                return False
            if todo:
                log.info("restored scaling_max_freq on cpu %s", ",".join(str(c) for c in todo))
            return True

    # --- clock ceiling ----------------------------------------------------

    def set_ceiling(self, khz: int, cpus: list[int] | None = None) -> str | None:
        """Hold every CPU at or below ``khz``. None when live, else the reason
        (then nothing stays capped by the ceiling)."""
        cpus = cpus if cpus is not None else self.all_cpus()
        reason = self.refusal(cpus)
        if reason:
            return reason
        with self._locked():
            rec = self._load()
            for cpu in cpus:
                if cpu not in rec.originals:
                    rec.originals[cpu] = self._read(cpu, "scaling_max_freq")
            rec.ceiling = max(int(khz), *(self._floor(c) for c in cpus))
            rec.boot_id = _boot_id()
            try:
                self._save(rec)
            except OSError as e:
                return f"cannot record original clock limits ({e})"
            reason = self._enforce(rec, cpus)
            with contextlib.suppress(OSError):
                self._save(rec)
        if reason:
            self.clear_ceiling()
        else:
            log.info("clock ceiling %d kHz on cpu %s", rec.ceiling, ",".join(map(str, cpus)))
        return reason

    def clear_ceiling(self) -> bool:
        """Lift the clock ceiling; test caps stay. True when it is gone."""
        with self._locked():
            rec = self._load()
            if not rec.ceiling:
                return True
            rec.ceiling = None
            failed = self._undo(rec, sorted(rec.originals))
            try:
                self._save(rec)
            except OSError as e:
                log.error("cannot update clock-cap record %s: %s", self.state_file, e)
            if failed:
                return False
            log.info("clock ceiling lifted")
            return True

    # --- per-core limits --------------------------------------------------

    def set_core_limits(self, khz_by_cpu: dict[int, int], cores: dict[int, int] | None = None) -> str | None:
        """Make ``khz_by_cpu`` the per-CPU limits, on top of any ceiling (the
        lower one wins); ``cores`` is the same set by core number (MHz), kept in
        the record so it can be applied again (after sleep, or once offline
        threads are back). The set replaces the earlier one: CPUs no longer
        listed go back up; an offline one is left for when it is online again.
        An empty set lifts every per-core limit.

        None when the new set is in force. Otherwise the reason, and the
        earlier set stays in force: a refusal writes nothing, and a write that
        fails part-way puts the CPUs already written back to the earlier set."""
        cpus = sorted(khz_by_cpu)
        reason = self.refusal(cpus) if cpus else None
        if reason:
            return reason
        with self._locked():
            rec = self._load()
            prev = copy.deepcopy(rec)
            try:
                for cpu in cpus:
                    if cpu not in rec.originals:
                        rec.originals[cpu] = self._read(cpu, "scaling_max_freq")
                rec.core_caps = {cpu: max(int(khz_by_cpu[cpu]), self._floor(cpu)) for cpu in cpus}
            except (OSError, ValueError) as e:
                return f"cannot read the clock limits ({e})"
            rec.core_set = dict(cores or {})
            rec.boot_id = _boot_id()
            # CPUs no longer listed, and recorded ones left behind while offline.
            loose = {c for c in rec.originals if c not in rec.core_caps and c not in rec.tests}
            back = sorted(set(prev.core_caps) - set(cpus) | {c for c in loose if rec.effective(c) >= rec.originals[c]})
            try:
                self._save(rec)
            except OSError as e:
                return f"cannot record original clock limits ({e})"
            reason = self._enforce(rec, cpus)
            if not reason and (undone := self._undo(rec, back, skip_offline=True)):
                reason = f"cpu{undone[0]} scaling_max_freq could not be put back"
            if reason:
                self._revert(prev, rec, [*cpus, *back])
                return reason
            with contextlib.suppress(OSError):
                self._save(rec)
        if cpus:
            log.info("per-core clock limits on cpu %s", ",".join(map(str, cpus)))
        elif prev.core_caps or prev.core_set:
            log.info("per-core clock limits lifted")
        return None

    def _revert(self, prev: _Record, rec: _Record, cpus) -> None:
        """After a failed set: write ``cpus`` back to what ``prev`` held and
        keep ``prev`` as the record. A CPU first recorded by the failed set goes
        back to its original; one that cannot is kept in the record."""
        for cpu in sorted(set(cpus)):
            if cpu in prev.originals:
                want = prev.effective(cpu)
            elif cpu in rec.originals:
                want = rec.originals[cpu]
            else:
                continue
            if self.offline(cpu):
                continue
            try:
                got = self._write_settled(cpu, want)
            except (OSError, ValueError) as e:
                log.error("cpu%d: putting scaling_max_freq back to %d kHz failed: %s", cpu, want, e)
                got = None
            if cpu in prev.originals:
                if got is not None:
                    prev.driver[cpu] = got
            elif got is None or abs(got - want) > self.tolerance(cpu):
                prev.originals[cpu] = rec.originals[cpu]  # still changed: keep its original
        try:
            self._save(prev)
        except OSError as e:
            log.error("cannot update clock-cap record %s: %s", self.state_file, e)

    def clear_core_limits(self) -> bool:
        """Lift every per-core limit; the ceiling and test caps stay. Offline
        CPUs are skipped, not failed. True when none stays on an online CPU."""
        with self._locked():
            rec = self._load()
            if not rec.core_caps and not rec.core_set:
                return True
            rec.core_caps = {}
            rec.core_set = {}
            failed = self._undo(rec, sorted(rec.originals), skip_offline=True)
            try:
                self._save(rec)
            except OSError as e:
                log.error("cannot update clock-cap record %s: %s", self.state_file, e)
            return not failed

    def core_limits(self) -> dict[int, int]:
        """The per-CPU limits (kHz) in force."""
        with self._locked():
            return dict(self._load().core_caps)

    def core_set(self) -> dict[int, int]:
        """The per-core set in force, by core number (MHz)."""
        with self._locked():
            return dict(self._load().core_set)

    def held_set(self) -> dict[int, int]:
        """The per-core set lifted for a tuning run (MHz by core), to put back when it ends."""
        with self._locked():
            return dict(self._load().held_set)

    def set_held(self, cores: dict[int, int]) -> None:
        """Record (or, with {}, forget) the set lifted for a run. OSError when it cannot be saved."""
        with self._locked():
            rec = self._load()
            rec.held_set = dict(cores)
            self._save(rec)

    def sync_online(self) -> list[int]:
        """Write every recorded CPU that is online back to its recorded limit,
        or to its original when nothing holds it any more (a CPU that came back
        online after a cores change). Returns the CPUs that failed."""
        with self._locked():
            rec = self._load()
            failed = self._undo(rec, sorted(rec.originals))
            try:
                self._save(rec)
            except OSError as e:
                log.error("cannot update clock-cap record %s: %s", self.state_file, e)
            return failed

    def restore_all(self) -> bool:
        """Undo every test cap and the ceiling (panic, reset, stale record)."""
        with self._locked():
            rec = self._load()
            if rec.ceiling or rec.core_caps or rec.core_set or rec.held_set:
                rec.core_caps = {}
                rec.core_set = {}
                rec.held_set = {}
                rec.ceiling = None
                with contextlib.suppress(OSError):
                    self._save(rec)
            return self.restore()


def recorded_earlier_boot(capper: FreqCapper) -> bool:
    """True when caps are recorded from an earlier boot (none of them is live)."""
    with capper._locked():
        rec = capper._load()
    return bool(rec.originals) and rec.boot_id != _boot_id()


def _ceiling_still_valid(ceiling_khz: int) -> bool:
    from corecycler.power import fmax_floor

    return fmax_floor.ceiling_still_valid(ceiling_khz)


def restore_stale(
    capper: FreqCapper | None = None,
    keep_ceiling: Callable[[int], bool] | None = None,
    tuning_elsewhere: Callable[[], bool] | None = None,
) -> str | None:
    """Start-up guard: undo caps an earlier run left live (crash, kill).

    Test caps are always undone. A clock ceiling is kept only while it still
    stands for a live Fmax (same boot, and ``keep_ceiling`` agrees); otherwise
    it is lifted too. Per-core limits from this boot stay (they belong to the
    profile in force, not to a run); from an earlier boot they are lifted. A
    per-core set lifted for a run that died is put back, unless a tuner in
    another process still runs (``tuning_elsewhere``). Offline CPUs stay
    recorded and are not a failure. Call once the single-instance lock is
    held. Returns a line for the log, None when there was nothing to undo.
    """
    from corecycler.power import core_limits

    capper = capper or FreqCapper()
    with capper._locked():
        rec = capper._load()
    if not rec.originals and not rec.core_set and not rec.held_set:
        return None
    failed = f"CPU clock limits left capped by an earlier run could not be restored; see {capper.state_file}."
    if rec.boot_id != _boot_id():  # nothing recorded before this boot is live any more
        if rec.core_caps or rec.core_set or rec.held_set:
            if capper.restore_all():
                return "Lifted the per-core CPU clock limits left over from an earlier boot."
            return failed
        return _undo_stale_caps(capper, rec, keep_ceiling, failed)
    if (tuning_elsewhere or core_limits.tuner_elsewhere)():
        return None  # the record belongs to a live run: its test caps and lifted set stay
    rest = _undo_stale_caps(capper, rec, keep_ceiling, failed) if rec.originals else None
    if not rec.held_set:
        return rest
    # The set lifted for a run that died comes back on top of what remains.
    ok, msg = core_limits.put_back(capper)
    return " ".join(x for x in (rest, msg if ok else f"{msg}.") if x) or None


def _undo_stale_caps(capper: FreqCapper, rec: _Record, keep_ceiling, failed: str) -> str | None:
    """Test caps and a stale ceiling go; a valid ceiling and per-core limits stay."""
    lines = []
    if rec.ceiling:
        keep = False
        if rec.boot_id == _boot_id():
            try:
                keep = (keep_ceiling or _ceiling_still_valid)(rec.ceiling)
            except Exception as e:  # unknown: lift it, uncapped is the safe side
                log.warning("cannot check the clock ceiling: %s", e)
        if not keep:
            # Only the ceiling goes: this boot's per-core limits stay in force.
            if not (capper.clear_ceiling() and capper.restore()):
                return failed
            why = "its Fmax is no longer in force" if rec.boot_id == _boot_id() else "it is from an earlier boot"
            return f"Lifted the CPU clock limit {rec.ceiling // 1000} MHz: {why}."
        lines.append(f"CPU clock limit {rec.ceiling // 1000} MHz (Fmax below the firmware floor) kept in force.")
    # Offline CPUs are skipped and stay recorded: only online ones count as restored.
    online = {c for c in rec.originals if not capper.offline(c)}
    if not capper.restore():
        return failed
    tests = set(rec.tests) & online
    loose = not rec.ceiling and not rec.core_caps and online
    if tests or loose:
        lines.insert(0, "Restored CPU clock limits (scaling_max_freq) left capped by an earlier run.")
    return " ".join(lines) or None
