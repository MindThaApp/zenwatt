"""Panic: put every undervolt and clock cap back to stock, now.

Steps, each independent (a failure is reported and the next step still runs):

1. save a pre-panic record (live CO values, iGPU CO when known, Fmax, power
   limits, iGPU clock cap, CPU clock caps, the active session and each core's
   proven value) as a new timestamped JSON file in the app state folder;
2. stop tuning: the engine in this process, else the background service
   (``systemctl stop``), else another CoreCycler process holding the tuner
   lock (SIGTERM; its abort path reverts its offsets first);
3. Curve Optimizer to 0 on every core and the iGPU;
4. CPU clock caps restored and the iGPU clock back to automatic;
5. the trust-mode shadow cleared, so the re-applier puts nothing back.

Fmax and power limits are not dangerous and are only recorded. Stopping a
session that set its own may put the earlier ones back; the report says so.

``restore-good`` later applies only proven values (from that record or the
newest session/snapshot) plus the recorded iGPU clock cap, and re-applies
Fmax/power limits only where they differ.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.config.paths import atomic_write, mkdir_for_user

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

log = logging.getLogger(__name__)

RECORD_DIR = "panic"
RECORD_VERSION = 1
STOP_TIMEOUT_S = 60
KILL_WAIT_S = 20


# --- report -------------------------------------------------------------------


@dataclass
class Step:
    name: str
    ok: bool
    detail: str


@dataclass
class Report:
    steps: list[Step] = field(default_factory=list)
    record_path: Path | None = None

    def add(self, name: str, ok: bool, detail: str) -> None:
        (log.info if ok else log.error)("%s: %s", name, detail)
        self.steps.append(Step(name, ok, detail))

    @property
    def ok(self) -> bool:
        return all(s.ok for s in self.steps)

    def lines(self) -> list[str]:
        return [f"[{'ok' if s.ok else 'FAILED'}] {s.name}: {s.detail}" for s in self.steps]


# --- where things live -----------------------------------------------------------


def state_dir() -> Path:
    from corecycler.service import state_dir as _state_dir

    return _state_dir()


def records_dir(state: Path | None = None) -> Path:
    return (state or state_dir()) / RECORD_DIR


def _new_record_path(folder: Path, now: datetime) -> Path:
    stem = "panic-" + now.strftime("%Y%m%d-%H%M%S")
    path = folder / f"{stem}.json"
    n = 2
    while path.exists():
        path = folder / f"{stem}-{n}.json"
        n += 1
    return path


def latest_record(state: Path | None = None) -> tuple[Path, dict] | None:
    """Newest readable pre-panic record, or None."""
    folder = records_dir(state)
    try:
        paths = sorted(folder.glob("panic-*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except OSError:
        return None
    for path in paths:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("version") == RECORD_VERSION:
            return path, data
    return None


# --- tuner process probe -----------------------------------------------------------


def lock_holder(state: Path | None = None, proc_root: Path = Path("/proc")) -> tuple[int, list[str]] | None:
    """(pid, command line) of a live CoreCycler process holding the tuner lock."""
    from corecycler.service import LOCK_NAME

    try:
        first = ((state or state_dir()) / LOCK_NAME).read_text().split("\n", 1)[0].strip()
    except OSError:
        return None
    if not first.isdigit():
        return None
    try:
        raw = (proc_root / first / "cmdline").read_bytes()
    except OSError:
        return None
    args = [a.decode(errors="replace") for a in raw.split(b"\0") if a]
    if not any("corecycler" in a for a in args):
        return None
    return int(first), args


def _is_service(args: list[str]) -> bool:
    from corecycler.service import SERVICE_ARG

    return SERVICE_ARG in args


def _systemctl(*args: str) -> tuple[bool, str]:
    try:
        r = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=STOP_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    if r.returncode != 0:
        return False, (r.stderr or "").strip() or f"exit {r.returncode}"
    return True, ""


# --- proven values -----------------------------------------------------------------


def session_values(db, session_id: int) -> dict[int, dict]:
    """Per core: phase, current value, proven (search-level) and confirmed value."""
    from corecycler.tuner import manual
    from corecycler.tuner import persistence as tp

    out = {}
    for core, cs in sorted(tp.load_core_states(db, session_id).items()):
        out[core] = {
            "phase": str(cs.phase),
            "current": cs.current_offset,
            "in_test": cs.in_test,
            "proven": manual.proven_value(cs),
            "confirmed": manual.confirmed_value(cs),
        }
    return out


def _snapshot_offsets(db) -> tuple[dict[int, int], dict | None, dict | None]:
    """(proven offsets, snapshot, row) of the newest tested-setup snapshot."""
    from corecycler.tuner import persistence as tp
    from corecycler.tuner import retest as rt

    row = tp.get_latest_snapshot(db)
    snap = rt.load_snapshot(row["snapshot_json"]) if row else None
    return (rt.proven_offsets(snap) if snap else {}), snap, row


# --- record --------------------------------------------------------------------


def capture_record(
    *,
    smu=None,
    db=None,
    igpu=None,
    capper=None,
    igpu_co: int | None = None,
    read_limits: Callable[[], tuple[float | None, dict]] | None = None,
    shadow_file: Path | None = None,
    now: datetime | None = None,
) -> dict:
    """Everything a later restore needs; every part is best effort."""
    from corecycler.smu.driver import _read_boot_id, read_shadow_file

    now = now or datetime.now(UTC)
    rec: dict = {"version": RECORD_VERSION, "created": now.isoformat(timespec="seconds"), "boot_id": _read_boot_id()}
    notes: list[str] = []

    co: dict[int, int] = {}
    source = "none"
    try:
        if smu is not None and getattr(smu, "trust_writes", False):
            co, source = smu.shadow_offsets(), "trust shadow"
        elif smu is not None:
            co = {c: v for c, v in smu.get_all_co_offsets(0).items() if v is not None}
            source = "SMU read-back"
        else:
            co, source = read_shadow_file(shadow_file), "trust shadow file"
    except Exception as e:
        notes.append(f"CO values unreadable: {e}")
    rec["co"] = {str(c): v for c, v in sorted(co.items())}
    rec["co_source"] = source
    rec["igpu_co"] = igpu_co

    try:
        from corecycler.tuner import retest as rt

        fmax, power = (read_limits or rt.read_limits)()
    except Exception as e:
        fmax, power = None, {}
        notes.append(f"Fmax/power limits unreadable: {e}")
    rec["fmax_mhz"] = fmax
    rec["power"] = dict(power)

    rec["igpu_clock"] = None
    try:
        st = igpu.read() if igpu is not None else None
        if st is not None:
            rec["igpu_clock"] = {
                "level": st.level,
                "cap_mhz": st.od_max if st.level == "manual" else None,
                "od_max_mhz": st.od_max,
                "range_max_mhz": st.range_max,
            }
    except Exception as e:
        notes.append(f"iGPU clock unreadable: {e}")

    rec["cpu_clock_caps"] = {}
    if capper is not None:
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(capper.state_file.read_text())
            rec["cpu_clock_caps"] = raw.get("scaling_max_freq", {}) if isinstance(raw, dict) else {}

    rec["session"] = None
    rec["snapshot_id"] = None
    if db is not None:
        try:
            from corecycler.tuner import persistence as tp

            session = tp.get_active_session(db) or tp.get_latest_session(db)
            if session is not None:
                rec["session"] = {
                    "id": session.id,
                    "status": session.status,
                    "cores": {str(c): v for c, v in session_values(db, session.id).items()},
                }
            _, _, row = _snapshot_offsets(db)
            rec["snapshot_id"] = row["id"] if row else None
        except Exception as e:
            notes.append(f"Session unreadable: {e}")
    rec["notes"] = notes
    return rec


def write_record(rec: dict, state: Path | None = None, now: datetime | None = None) -> Path:
    """A new file every time: an earlier record is never overwritten."""
    folder = records_dir(state)
    mkdir_for_user(folder)
    path = _new_record_path(folder, now or datetime.now(UTC))
    atomic_write(path, json.dumps(rec, indent=2, sort_keys=True))
    return path


# --- panic ---------------------------------------------------------------------


def panic(
    *,
    smu=None,
    db=None,
    zen=None,
    igpu=None,
    capper=None,
    igpu_co: int | None = None,
    abort_engine: Callable[[], None] | None = None,
    state: Path | None = None,
    proc_root: Path = Path("/proc"),
    systemctl: Callable[..., tuple[bool, str]] = _systemctl,
    kill: Callable[[int, int], None] = os.kill,
    read_limits: Callable[[], tuple[float | None, dict]] | None = None,
    shadow_file: Path | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
) -> Report:
    """Stop tuning and set all undervolts and clock caps to stock."""
    from corecycler.engine.freq_cap import FreqCapper
    from corecycler.power import zensmu as zs
    from corecycler.power.igpu_clock import IgpuClock
    from corecycler.service import SERVICE_NAME

    report = Report()
    zen = zen or zs.ZenSmu()
    igpu = igpu or IgpuClock()
    capper = capper or FreqCapper()

    # 1. record
    rec: dict = {}
    try:
        rec = capture_record(
            smu=smu,
            db=db,
            igpu=igpu,
            capper=capper,
            igpu_co=igpu_co,
            read_limits=read_limits,
            shadow_file=shadow_file,
            now=now,
        )
        report.record_path = write_record(rec, state, now)
        report.add("Record", True, f"saved {report.record_path}")
    except Exception as e:
        report.add("Record", False, f"could not save the pre-panic record: {e}")

    # 2. stop tuning
    try:
        report.add("Stop tuning", *_stop_tuning(abort_engine, state, proc_root, systemctl, kill, sleep, SERVICE_NAME))
    except Exception as e:
        report.add("Stop tuning", False, str(e))

    # 2b. an iGPU test a panic cut short counts as failed (Resume backs off from it)
    try:
        from corecycler.tuner import igpu_tuner as igt

        line = igt.note_panic()
        if line:
            report.add("iGPU tuning", True, line)
    except Exception as e:
        report.add("iGPU tuning", False, str(e))

    # 3. Curve Optimizer to 0 (cores and iGPU)
    try:
        report.add("Curve Optimizer", *_reset_co(zen, smu))
    except Exception as e:
        report.add("Curve Optimizer", False, str(e))

    # 4. clock caps
    try:
        ok = capper.restore_all()
        report.add(
            "CPU clock caps",
            ok,
            "restored to the original limits" if ok else f"could not restore; originals kept in {capper.state_file}",
        )
    except Exception as e:
        report.add("CPU clock caps", False, str(e))
    try:
        if igpu.find() is None:
            report.add("iGPU clock", True, "no supported iGPU; nothing to reset")
        else:
            _hold_recheck(report)  # first: it would set its clock again
            ok, msg = igpu.reset()
            report.add("iGPU clock", ok, msg)
            if ok:
                from corecycler.tuner.igpu_tuner import clock_dealt_with

                clock_dealt_with()
    except Exception as e:
        report.add("iGPU clock", False, str(e))

    # 5. trust shadow
    try:
        if smu is not None and hasattr(smu, "clear_shadow"):
            smu.clear_shadow()
            ok = True
        else:
            from corecycler.smu.driver import clear_shadow_file

            ok = clear_shadow_file(shadow_file)
        report.add("CO re-apply", ok, "cleared; nothing will be put back" if ok else "the shadow could not be cleared")
    except Exception as e:
        report.add("CO re-apply", False, str(e))

    report.add("Fmax and power limits", True, _limits_after(rec, read_limits))

    if db is not None:
        with contextlib.suppress(Exception):
            from corecycler.tuner import persistence as tp

            session = tp.get_latest_session(db)
            if session is not None:
                tp.log_event(db, session.id, "PANIC: all offsets and clock caps set to stock", severity="error")
    return report


def _hold_recheck(report: Report) -> None:
    """Pause the timed re-check of the iGPU clock until the next Apply."""
    from corecycler.power import igpu_boot

    boot = igpu_boot.IgpuBoot().status()
    if not boot.enabled or not boot.check_minutes:
        return
    why = igpu_boot.follow(True, None, trying=True)
    clock = "automatic" if boot.target is None else f"{boot.target} MHz"
    report.add(
        "iGPU clock re-check",
        why is None,
        f"{why}. It sets {clock} again within {boot.check_minutes} min; use Stop at boot to end that"
        if why
        else "paused until you apply a profile",
    )


def _limits_after(rec: dict, read_limits) -> str:
    """What became of the limits: stopping a session may have put the earlier ones back."""
    from corecycler.tuner import retest as rt
    from corecycler.tuner.session_limits import POWER, limits_text

    before = {"fmax_mhz": rec.get("fmax_mhz"), **(rec.get("power") or {})}
    try:
        fmax, power = (read_limits or rt.read_limits)()
    except Exception as e:
        log.warning("panic: limits not read: %s", e)
        fmax, power = None, {}
    now = {"fmax_mhz": fmax, **{k: power.get(k) for k in POWER}}
    if any(before.get(k) is None or v is None for k, v in now.items()):
        return "not changed by Panic itself; whether stopping the tuning changed them could not be read"
    if all(abs(before[k] - v) <= (15 if k == "fmax_mhz" else 1) for k, v in now.items()):
        return "left as they are (recorded only)"
    return f"changed when the tuning stopped; now {limits_text(now)}"


def _stop_tuning(abort_engine, state, proc_root, systemctl, kill, sleep, service_name) -> tuple[bool, str]:
    if abort_engine is not None:
        abort_engine()
        return True, "aborted the session running in this window"
    holder = lock_holder(state, proc_root)
    if holder is None:
        return True, "no tuning was running"
    pid, args = holder
    if _is_service(args):
        ok, err = systemctl("stop", service_name)
        return ok, ("stopped the background service" if ok else f"systemctl stop failed: {err}")
    if pid == os.getpid():
        return True, "no tuning was running"
    try:
        kill(pid, signal.SIGTERM)
    except OSError as e:
        return False, f"could not stop ZenWatt process {pid}: {e}"
    waited = 0.0
    while (proc_root / str(pid)).exists() and waited < KILL_WAIT_S:
        sleep(0.5)
        waited += 0.5
    if (proc_root / str(pid)).exists():
        return False, f"ZenWatt process {pid} did not exit within {KILL_WAIT_S} s"
    return True, f"stopped ZenWatt process {pid}"


def _reset_co(zen, smu) -> tuple[bool, str]:
    """zensmu ``co reset`` (cores and iGPU); else per-core 0 through the driver."""
    from corecycler.power import zensmu as zs
    from corecycler.tuner.cores_before import CoresBefore, is_dry
    from corecycler.tuner.igpu_tuner import left_dealt_with

    problems = []
    if zen.available():
        ok, msg = zen.run_write(list(zs.CO_RESET))
        if ok:
            CoresBefore().zeroed()
            left_dealt_with(0)
            return True, "every core and the iGPU set to 0 (zensmu co reset)"
        problems.append(f"zensmu co reset failed: {msg}")
    if smu is None:
        problems.append("no SMU driver to fall back on")
        return False, "; ".join(problems)
    cores = sorted(smu.get_all_co_offsets(0))
    failed = []
    for core in cores:
        try:
            if not smu.set_co_offset(core, 0):
                failed.append(core)
        except Exception:
            log.exception("panic: CO reset failed on core %d", core)
            failed.append(core)
    if not is_dry(smu):
        CoresBefore().zeroed(set(cores) - set(failed))
    if failed:
        problems.append(f"cores {failed} could not be set to 0")
    else:
        problems.append(f"{len(cores)} cores set to 0 through the SMU driver")
    if zen.available():
        ok, msg = zen.run_write(zs.co_set_args(igpu=0))
        problems.append("iGPU CO set to 0" if ok else f"iGPU CO not reset: {msg}")
        failed += [] if ok else ["igpu"]
        if ok:
            left_dealt_with(0)
    else:
        problems.append("iGPU CO unchanged (needs zensmu)")
    return not failed, "; ".join(problems)


# --- restore last known good ---------------------------------------------------------


@dataclass
class RestorePlan:
    offsets: dict[int, int] = field(default_factory=dict)
    sources: dict[int, str] = field(default_factory=dict)
    igpu_clock_mhz: int | None = None
    limits: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    record_path: Path | None = None
    igpu_co: int | None = None  # proven iGPU Curve Optimizer value; None leaves the iGPU alone
    igpu_source: str = ""
    bound: set[int] = field(default_factory=set)  # cores proven under a session's own limits, which sleep resets

    def lines(self) -> list[str]:
        out = []
        if self.record_path is not None:
            out.append(f"From the pre-panic record {self.record_path.name}")
        if self.offsets:
            out.append("Curve Optimizer (proven values only):")
            out += [f"  core {c}: {v} ({self.sources[c]})" for c, v in sorted(self.offsets.items())]
        else:
            out.append("No proven Curve Optimizer values: every core stays at stock.")
        if self.igpu_co is not None:
            out.append(f"iGPU Curve Optimizer: {self.igpu_co} ({self.igpu_source})")
        if self.igpu_clock_mhz is not None:
            out.append(f"iGPU max clock: {self.igpu_clock_mhz} MHz")
        lim = {k: v for k, v in self.limits.items() if v is not None}
        if lim:
            out.append(
                "Fmax/power limits (re-applied only where they differ now): "
                + ", ".join(f"{k} {v:g}" for k, v in sorted(lim.items()))
            )
        out += [f"Note: {n}" for n in self.notes]
        return out


def _own_limits(db, session_id) -> bool:
    """The session set limits itself. True when that is unknown: its values then last until the PC sleeps."""
    from corecycler.tuner import persistence as tp
    from corecycler.tuner.config import TunerConfig
    from corecycler.tuner.session_limits import chosen_limits

    try:
        return bool(chosen_limits(TunerConfig.from_json(tp.get_session(db, session_id).config_json)))
    except Exception as e:
        log.warning("the limits of session %s are unknown: %s", session_id, e)
        return True


def plan_restore(
    db=None, state: Path | None = None, igpu_state: Path | None = None, results_base: Path | None = None
) -> RestorePlan:
    """Proven values only: confirmed values from the newest pre-panic record
    (else from the newest session), then the tested-setup snapshot for cores
    that have none; the iGPU's proven value from its tuning session or the
    newest stored GPU result. Never an in-test or untested value."""
    plan = RestorePlan()
    try:
        from corecycler.tuner import igpu_tuner as igt

        found_igpu = igt.restore_value(igpu_state, results_base)
    except Exception as e:
        found_igpu = None
        plan.notes.append(f"the proven iGPU value could not be read: {e}")
    if found_igpu is not None:
        plan.igpu_co, plan.igpu_source = found_igpu
    snap_offsets, snap, row = _snapshot_offsets(db) if db is not None else ({}, None, None)
    found = latest_record(state)
    cores: dict[int, dict] = {}
    source = None
    label = "the newest session"
    if found is not None:
        path, rec = found
        plan.record_path = path
        sess = rec.get("session") if isinstance(rec.get("session"), dict) else None
        if sess is not None:
            for k, v in (sess.get("cores") or {}).items():
                if str(k).isdigit() and isinstance(v, dict):
                    cores[int(k)] = v
            source = sess.get("id")
            label = f"session {source} (pre-panic record)"
        cap = (rec.get("igpu_clock") or {}).get("cap_mhz") if isinstance(rec.get("igpu_clock"), dict) else None
        plan.igpu_clock_mhz = cap if isinstance(cap, int) and not isinstance(cap, bool) else None
        plan.limits = {"fmax_mhz": rec.get("fmax_mhz"), **(rec.get("power") or {})}
    elif db is not None:
        from corecycler.tuner import persistence as tp

        session = tp.get_latest_session(db)
        if session is not None:
            cores = session_values(db, session.id)
            source = session.id
            label = f"session {source}"
            with contextlib.suppress(ValueError, TypeError):
                lim = json.loads(session.limits_json) if session.limits_json else {}
                if isinstance(lim, dict):
                    cap = lim.get("igpu_clock_mhz")
                    plan.igpu_clock_mhz = cap if isinstance(cap, int) and not isinstance(cap, bool) else None
        if snap is not None:
            plan.limits = {"fmax_mhz": snap.get("fmax_mhz"), **(snap.get("power") or {})}
    for core, v in sorted(cores.items()):
        val = v.get("confirmed")
        if isinstance(val, int) and not isinstance(val, bool):
            plan.offsets[core] = val
            plan.sources[core] = f"confirmed in {label}"
    for core, val in sorted(snap_offsets.items()):
        if core not in plan.offsets:
            plan.offsets[core] = val
            plan.sources[core] = f"tested setup of session {row['session_id']}"
    if row is not None:
        with contextlib.suppress(Exception):
            from corecycler.profiles import results as res

            note = res.load_store()["unproven"].get(f"cpu-snap-{row['id']}")
            if note:
                plan.notes.append(f"the tested setup is flagged unproven: {note}")
    plan.offsets = {c: v for c, v in plan.offsets.items() if v != 0}
    from_snapshot = {c for c in plan.offsets if plan.sources[c].startswith("tested setup")}
    if plan.offsets.keys() - from_snapshot and _own_limits(db, source):
        plan.bound |= plan.offsets.keys() - from_snapshot
    if from_snapshot and _own_limits(db, row["session_id"]):
        plan.bound |= from_snapshot
    return plan


def restore_good(
    plan: RestorePlan,
    *,
    smu=None,
    zen=None,
    igpu=None,
    state: Path | None = None,
    proc_root: Path = Path("/proc"),
    read_limits: Callable[[], tuple[float | None, dict]] | None = None,
) -> Report:
    """Apply a RestorePlan. Refused while any process is tuning."""
    from corecycler import service as svc

    report = Report()
    lock, why = None, "a tuning session is running; stop it first"
    if lock_holder(state, proc_root) is None:
        lock, why = svc.lock_for_a_write()
    elif svc.cleaning_up():
        why = svc.CLEANING_UP
    if why:
        report.add("Restore", False, why)
        return report
    try:  # locked: the helper of a killed iGPU run must not set 0 in between
        return _restore(report, plan, smu, zen, igpu, read_limits)
    finally:
        if lock is not None:
            lock.unlock()


def _restore(report: Report, plan: RestorePlan, smu, zen, igpu, read_limits) -> Report:
    from corecycler.power import zensmu as zs
    from corecycler.power.igpu_clock import IgpuClock
    from corecycler.service import parse_limits, reapply_limits
    from corecycler.tuner.igpu_tuner import left_dealt_with

    zen = zen or zs.ZenSmu()
    igpu = igpu or IgpuClock()

    limits = parse_limits(json.dumps({k: v for k, v in plan.limits.items() if v is not None}))
    if limits:
        try:
            ok, lines = reapply_limits(limits, zen, read_limits)
            report.add("Fmax and power limits", ok, "; ".join(lines))
        except Exception as e:
            report.add("Fmax and power limits", False, str(e))

    if plan.offsets:
        try:
            report.add("Curve Optimizer", *_apply_offsets(plan.offsets, smu, zen, plan.bound))
        except Exception as e:
            report.add("Curve Optimizer", False, str(e))
    else:
        report.add("Curve Optimizer", True, "no proven values; cores stay at stock")

    if plan.igpu_clock_mhz is not None:
        try:
            report.add("iGPU clock", *igpu.set_max(plan.igpu_clock_mhz))
        except Exception as e:
            report.add("iGPU clock", False, str(e))

    if plan.igpu_co is not None:
        try:
            ok, msg = zen.run_write(zs.co_set_args(igpu=plan.igpu_co))
            report.add("iGPU Curve Optimizer", ok, f"set to {plan.igpu_co} ({plan.igpu_source})" if ok else msg)
            log.warning("restore good: iGPU CO %s (%s): %s", plan.igpu_co, plan.igpu_source, "ok" if ok else msg)
            if ok:
                left_dealt_with(plan.igpu_co)
        except Exception as e:
            report.add("iGPU Curve Optimizer", False, str(e))
    return report


def _apply_offsets(offsets: dict[int, int], smu, zen, own_limits: Iterable[int] = ()) -> tuple[bool, str]:
    """``own_limits``: cores whose values were proven under limits that their session set."""
    from corecycler.power import zensmu as zs
    from corecycler.tuner.cores_before import CoresBefore, is_dry, users_choice

    record = CoresBefore()
    bound = record.still_finished(offsets) | set(own_limits)  # until the PC sleeps
    if smu is not None:
        failed = []
        for core, value in sorted(offsets.items()):
            try:
                if not smu.set_co_offset(core, value):
                    failed.append(core)
            except Exception:
                log.exception("restore: CO write failed on core %d", core)
                failed.append(core)
        done = offsets.keys() - set(failed)
        users_choice(smu, done - bound)
        if not is_dry(smu):
            record.limited({c: offsets[c] for c in done & bound})
        if failed:
            return False, f"cores {failed} were refused; the others are applied"
        return True, f"{len(offsets)} cores set through the SMU driver"
    ok, msg = zen.run_write(zs.co_set_args(per_core=offsets))
    if ok:
        users_choice(None, offsets.keys() - bound)
        record.limited({c: offsets[c] for c in offsets.keys() & bound})
    return ok, (f"{len(offsets)} cores set with zensmu" if ok else msg)
