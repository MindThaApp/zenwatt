"""One ZenWatt profile: a ZenSMU TOML plus a small settings file beside it.

The TOML holds everything ZenSMU's profile format can express (PBO, APU
limits including Fast, Curve Optimizer all-core, per-core and iGPU). The
sidecar ``<name>.zenwatt.json`` holds only what ZenSMU cannot:

* ``cpu_clock_limit_mhz``: the Linux clock limit (scaling_max_freq) that holds
  an Fmax below the firmware floor, or null for none;
* ``igpu_max_mhz``: the amdgpu iGPU maximum clock, or null for automatic;
* ``os_power_mode``: Linux's power-profiles-daemon mode (power-saver, balanced
  or performance), or null / absent for "not set by this profile".

A profile without a sidecar is a plain ZenSMU profile and applies exactly as
before. Every file action here (save, rename, duplicate, delete, export,
import) treats the TOML and its sidecar as one profile and never overwrites
an existing file.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import shutil
import subprocess
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.config.paths import as_user, in_users_hands, mkdir_for_user
from corecycler.power import core_limits, os_power_mode
from corecycler.power.zensmu import SIDECAR_SUFFIX, unique_path

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

SCHEMA = 1
MIN_MHZ, MAX_MHZ = 100, 10000
BUNDLE_SUFFIX = ".zenwatt-profile.zip"
BUNDLE_TOML = "profile.toml"
BUNDLE_SIDECAR = "zenwatt.json"
MAX_IMPORT_BYTES = 1 << 20  # the whole file picked for import
MAX_MEMBER_BYTES = 64 << 10  # one TOML or sidecar
MAX_MEMBERS = 16


# --- sidecar ------------------------------------------------------------------


@dataclass(frozen=True)
class Extras:
    """The settings ZenSMU's TOML cannot hold. None means none / automatic."""

    cpu_clock_limit_mhz: int | None = None
    igpu_max_mhz: int | None = None
    os_power_mode: str | None = None
    igpu_set: bool = True  # False: the file does not set the iGPU clock (no igpu_max_mhz key)
    core_max_mhz: dict[int, int] = field(default_factory=dict)  # per-core clock limits


def sidecar_path(toml: Path) -> Path:
    return toml.with_name(toml.stem + SIDECAR_SUFFIX)


def _mhz(data: dict, key: str) -> int | None:
    v = data.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not MIN_MHZ <= v <= MAX_MHZ:
        raise ValueError(f"{key} must be a whole number of MHz between {MIN_MHZ} and {MAX_MHZ}, or null")
    return v


def parse_sidecar(text: str, *, check_core_limits: bool = True) -> Extras:
    """Parse sidecar text; raises ValueError with a readable reason
    (core_limits.InvalidLimits for bad per-core limits). With
    ``check_core_limits`` False a bad ``core_max_mhz`` is left for the caller
    (the profile editor keeps it as stored and refuses to apply it)."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ValueError(f"not valid JSON ({e})") from None
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    if data.get("schema") != SCHEMA:
        raise ValueError(f"unsupported schema {data.get('schema')!r}")
    mode = data.get("os_power_mode")
    if mode is not None and mode not in os_power_mode.MODES:
        raise ValueError(f"os_power_mode must be one of {', '.join(os_power_mode.MODES)}, or null")
    return Extras(
        _mhz(data, "cpu_clock_limit_mhz"),
        _mhz(data, "igpu_max_mhz"),
        mode,
        "igpu_max_mhz" in data,
        _core_limits(data.get("core_max_mhz"), check_core_limits),
    )


def _core_limits(raw: object, check: bool) -> dict[int, int]:
    try:
        return core_limits.parse(raw)
    except core_limits.InvalidLimits:
        if check:
            raise
        return {}


def sidecar_text(extras: Extras) -> str:
    data: dict = {
        "schema": SCHEMA,
        "cpu_clock_limit_mhz": extras.cpu_clock_limit_mhz,
        "igpu_max_mhz": extras.igpu_max_mhz,
        "os_power_mode": extras.os_power_mode,
    }
    if extras.core_max_mhz:
        data["core_max_mhz"] = {str(c): v for c, v in sorted(extras.core_max_mhz.items())}
    return json.dumps(data, indent=2) + "\n"


def load_sidecar(toml: Path) -> tuple[Extras | None, str | None]:
    """(extras, None); (None, None) without a sidecar; (None, reason) for a bad one."""
    path = sidecar_path(toml)
    if not path.exists():
        return None, None
    try:
        if path.stat().st_size > MAX_MEMBER_BYTES:
            return None, f"{path.name} is too large"
        return parse_sidecar(path.read_text(encoding="utf-8")), None
    except core_limits.InvalidLimits as e:  # the same words as Apply gives
        return None, str(e)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        return None, f"{path.name}: {e}"


def files(toml: Path) -> list[Path]:
    """The profile's files that exist: the TOML and, when present, its sidecar."""
    return [p for p in (toml, sidecar_path(toml)) if p.exists()]


# --- multi-part results ------------------------------------------------------


@dataclass
class Steps:
    """Which parts of a multi-part action went through. The first failure stops the rest."""

    applied: list[str] = field(default_factory=list)
    failed: tuple[str, str] | None = None
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    needs_access: bool = False  # what failed is solved in the Hardware access window

    @property
    def ok(self) -> bool:
        return self.failed is None

    def message(self) -> str:
        parts = []
        if self.applied:
            parts.append("Done: " + ", ".join(self.applied) + ".")
        if self.failed:
            parts.append(f"Failed: {self.failed[0]} ({self.failed[1]}).")
        if self.skipped:
            parts.append("Not done: " + ", ".join(self.skipped) + ".")
        parts += self.notes
        return " ".join(parts) or "Nothing to do"


def run_steps(steps: list[tuple[str, Callable[[], tuple[bool, str]]]], res: Steps | None = None) -> Steps:
    res = res or Steps()
    for i, (name, fn) in enumerate(steps):
        try:
            ok, msg = fn()
        except Exception as e:  # report, never leave the rest half-known
            log.exception("%s failed", name)
            ok, msg = False, str(e)
        if not ok:
            res.failed = (name, msg or "failed")
            res.skipped = [n for n, _ in steps[i + 1 :]]
            return res
        res.applied.append(name)
    return res


def run_steps_batched(
    steps: list[tuple[str, Callable[[], tuple[bool, str]]]], unbatched: tuple[str, ...] = ()
) -> Steps:
    """run_steps with every boot-service change sent in one helper run (one
    administrator password). ``unbatched``: the steps that run on their own
    (e.g. the zensmu boot service); the rest only count once the batch ran."""
    from corecycler.systemd_files import batched

    res, err = batched(lambda: run_steps(steps))
    if err:
        res.applied = [n for n in res.applied if n in unbatched]
        res.failed, res.skipped = ("Boot services", err), []
    return res


# --- stop at boot ---------------------------------------------------------------

def _try(fn: Callable[[], tuple[bool, str]]) -> str:
    """'' when ``fn`` went through, else why not."""
    try:
        ok, msg = fn()
    except Exception as e:
        log.exception("a boot setting could not be switched off")
        ok, msg = False, str(e)
    return "" if ok else (msg.strip() or "failed")


def stop_boot(zen, igpu_boot, boot_profile, run: Callable | None = None) -> tuple[bool, str]:
    """Switch off everything a profile sets at boot; (all off, what to tell the user).

    One part that fails, or ZenSMU being gone, never keeps the others on. What
    is still set is asked from systemd afterwards, not taken from the results.
    Only a password prompt that was not answered ends it early."""
    from corecycler.access.leftovers import ZENSMU_UNITS, unit_on
    from corecycler.access.setup import NO_ANSWER, NOT_AUTHORIZED
    from corecycler.power.zensmu import PERSIST_ACTIONS
    from corecycler.service import SERVICE_NAME
    from corecycler.systemd_files import batched, one_refusal

    run = run or subprocess.run
    parts = (boot_profile, igpu_boot)
    with one_refusal() as refusal:
        why, err = batched(lambda: [_try(p.disable) for p in parts])
        if err:  # the first failure ended the one run for all: now each on its own
            why = [_try(p.disable) for p in parts]
        refused = refusal()

    def zensmu_units() -> dict[str, bool | None]:
        return {u: unit_on(u, run) for u in ZENSMU_UNITS}

    no_password = "the password was not given"

    def persist(action: str) -> str:
        why = _try(lambda: zen.run_write(list(PERSIST_ACTIONS[action])))
        return no_password if why in (NOT_AUTHORIZED, NO_ANSWER) else why

    apply_unit, enforce_unit = ZENSMU_UNITS
    if not zen.available():
        zen_why = dict.fromkeys(ZENSMU_UNITS, "ZenSMU is not installed")
    elif refused:
        zen_why = dict.fromkeys(ZENSMU_UNITS, no_password)
    else:
        zen_why = {apply_unit: persist("disable"), enforce_unit: ""}
        refused = zen_why[apply_unit] == no_password
        if refused:
            zen_why[enforce_unit] = no_password
        elif zensmu_units()[enforce_unit]:
            zen_why[enforce_unit] = persist("enforce-disable")
            refused = zen_why[enforce_unit] == no_password

    left, unsure, notes = [], [], []
    for part, reason in zip(parts, why, strict=True):
        if on := part.units_on():
            left.append(f"{part.sets()}: {reason or 'systemd still starts it'}. {_by_hand(on)}")
        elif files := part.files_left():
            names = ", ".join(str(f) for f in files)
            notes.append(f"Not removed: {names} ({reason or 'unknown reason'}). Nothing starts it.")
    state = zensmu_units()
    if on := [u for u, is_on in state.items() if is_on]:
        reasons = "; ".join(dict.fromkeys(filter(None, (zen_why[u].rstrip(".") for u in on))))
        left.append(f"what ZenSMU saved: {reasons or 'systemd still starts it'}. {_by_hand(on)}")
    if None in state.values():
        unsure.append("what ZenSMU saved")
    tuning = unit_on(SERVICE_NAME, run)
    if tuning is None:
        unsure.append("Continue automatically after a crash in the Auto-Tuner")
    if tuning:
        notes.append(
            "An unfinished tuning still goes on by itself after a restart. To stop that, untick "
            "Continue automatically after a crash in the Auto-Tuner."
        )
    if left or unsure:
        head = ["The password was not given or not accepted."] if refused else []
        if left:
            head += ["Still set at boot:", *(f"- {line}" for line in left)]
        if unsure:
            head.append(f"systemd did not answer, so this could not be checked: {', '.join(unsure)}.")
        else:
            head.append("The rest is off.")
    else:
        head = ["Off at boot and after sleep. What is in force now stays until the PC sleeps or restarts."]
    return not left and not unsure, "\n".join(head + notes)


def _by_hand(units: list[str]) -> str:
    return f"To stop that: sudo systemctl disable {' '.join(units)}"


# --- use at boot ----------------------------------------------------------------


def sets_cpu_co(toml: Path) -> bool:
    """True when the profile TOML sets a CPU Curve Optimizer (all-core or per-core)."""
    try:
        data = tomllib.loads(toml.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    co = data.get("curve_optimizer")
    return isinstance(co, dict) and (co.get("all") is not None or bool(co.get("per_core")))


def _load_toml(toml: Path) -> dict | None:
    try:
        data = tomllib.loads(toml.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data


def boot_co(toml: Path, smu, allow_extreme: bool = False) -> tuple[dict[int, int], str | None]:
    """(per-core CO the app's own SMU driver applies at boot, refusal).

    Empty when the profile sets no per-core CO or the driver cannot set it on
    this chip (workload.app_co): ZenSMU's boot profile then keeps it as before.
    Every offset must be a whole number inside the chip's CO range, and not
    below CO_SOFT_MIN unless ``allow_extreme`` (the user said yes)."""
    from corecycler.profiles.workload import app_co

    data = _load_toml(toml) or {}
    co = data.get("curve_optimizer")
    raw = co.get("per_core") if isinstance(co, dict) else None
    if not isinstance(raw, dict) or not raw or not app_co(smu):
        return {}, None
    lo, hi = smu.commands.co_range
    out: dict[int, int] = {}
    for k, v in raw.items():
        if not str(k).isdigit() or isinstance(v, bool) or not isinstance(v, int):
            return {}, f"per-core Curve Optimizer {k} = {v!r} is not a whole number for a core"
        if not lo <= v <= hi:
            return {}, f"Curve optimizer {v} is not allowed (allowed range {lo} to {hi})"
        out[int(k)] = v
    if not allow_extreme and (words := co_past_safe(out)):
        return {}, f"{words}: needs Allow extreme values"
    return out, None


def co_past_safe(co: dict[int, int]) -> str | None:
    """The words for per-core CO below the safe limit (CO_SOFT_MIN), else None."""
    from corecycler.profiles.workload import CO_SOFT_MIN

    low = min(co.values(), default=0)
    return f"Curve optimizer {low} (safe limit {CO_SOFT_MIN})".replace("-", "\u2212") if low < CO_SOFT_MIN else None


def zensmu_boot_copy(toml: Path, folder: Path) -> Path:
    """A copy of ``toml`` without the per-core CO, for ZenSMU's boot profile
    (the app's own driver applies that part at boot). Written in ``folder``."""
    from corecycler.power.zensmu import dump_toml

    data = _load_toml(toml)
    if data is None:
        raise ValueError(f"{toml.name} cannot be read")
    co = data.get("curve_optimizer")
    if isinstance(co, dict):
        co.pop("per_core", None)
        if not co:
            data.pop("curve_optimizer")
    out = folder / toml.name
    out.write_text(dump_toml(data), encoding="utf-8")
    return out


def set_boot(
    toml: Path,
    persist: Callable[..., tuple[bool, str]],
    igpu_boot,
    boot_profile,
    spec,
    keep_minutes: int = 5,
    smu=None,
    allow_extreme: bool = False,
) -> Steps:
    """Make ``toml`` the profile used at boot and after sleep, in order:
    ZenSMU's active profile (``persist``: zensmu persist save --from --enable),
    the iGPU startup cap, then the CPU clock limit and the record of which
    profile is set. Stops at the first failure and says what went through.

    Per-core CO the app's own SMU driver (``smu``) can set on this chip is
    left out of ZenSMU's profile: ``persist`` is then called with a copy
    without it, and the boot record keeps the offsets for the clock units,
    which apply them through the app's driver. Offsets past the safe limit
    need ``allow_extreme``; their record then goes through the extreme
    program. The boot files go first (one batch) and ZenSMU's profile last,
    so a failed batch leaves ZenSMU's boot profile as it was."""
    extras, err = load_sidecar(toml)
    res = Steps()
    steps = ["ZenSMU boot profile", "iGPU startup cap", "CPU clock limit at boot"]
    if err:
        res.failed = ("ZenWatt settings file", err)
        res.skipped = steps
        return res
    co, co_err = boot_co(toml, smu, allow_extreme)
    if co_err:
        res.failed, res.skipped = ("Curve Optimizer", co_err), steps
        return res
    extras = extras or Extras(igpu_set=False)  # a plain ZenSMU file sets no iGPU clock
    if (extras.core_max_mhz or co) and getattr(boot_profile, "helper_too_old", lambda: False)() is True:
        # Checked before anything is written: an old helper cannot keep the per-core set for boot.
        from corecycler.power.boot_profile import HELPER_TOO_OLD

        res.failed = ("Hardware access", HELPER_TOO_OLD)
        res.skipped = steps
        return res
    if extras.igpu_set and extras.igpu_max_mhz is not None:
        from corecycler.power.igpu_boot import CARD_REFUSALS

        if (refusal := getattr(igpu_boot, "card_refusal", str)()) in CARD_REFUSALS:
            res.failed = ("Hardware access", refusal)
            res.skipped = steps
            return res
    if co:
        with tempfile.TemporaryDirectory(prefix="zenwatt-boot-") as tmp:
            copy = zensmu_boot_copy(toml, Path(tmp))
            return _set_boot(toml, lambda: persist(copy), igpu_boot, boot_profile, spec, keep_minutes, extras, co, smu)
    return _set_boot(toml, persist, igpu_boot, boot_profile, spec, keep_minutes, extras, {}, smu)


def _restore_boot(igpu_boot, boot_profile, spec, old_igpu, old, had_units: bool, smu) -> str | None:
    """Set the boot files back to what they were; the reason when that failed."""

    def igpu_step() -> tuple[bool, str]:
        if igpu_boot.status() == old_igpu:
            return True, ""
        return igpu_boot.enable(old_igpu.mhz, old_igpu.check_minutes) if old_igpu.enabled else igpu_boot.disable()

    co = old.core_co or {}
    held = bool(co) and co_past_safe(co) is not None

    def clock_step() -> tuple[bool, str]:
        if old.name is None:
            return boot_profile.disable()
        if old.core_invalid or old.co_invalid:
            return False, "the earlier boot record cannot be read"
        return boot_profile.enable(
            old.name,
            old.source or "",
            old.cpu_mhz,
            old.igpu_mhz,
            python=spec.python,
            pythonpath=spec.pythonpath,
            owner=spec.owner,
            core_mhz=dict(old.core_mhz or {}),
            has_co=had_units,
            **({"core_co": co, "co_range": tuple(smu.commands.co_range), "extreme": held} if co and smu else {}),
        )

    if co and not smu:
        return "the SMU driver that set its Curve Optimizer is not available"
    def both() -> tuple[bool, str]:
        """One part that fails must not keep the other from coming back."""
        errors = [
            f"{name}: {why}"
            for name, (ok, why) in (("iGPU startup cap", igpu_step()), ("CPU clock limit at boot", clock_step()))
            if not ok
        ]
        return not errors, "; ".join(errors)

    res = run_steps_batched([("startup files", both)])
    if not res.ok:
        boot_profile.discard_pending()
    elif held:
        res = run_steps([("Curve Optimizer at boot", boot_profile.finish_pending)], res)
    return None if res.ok else ": ".join(res.failed)


def _set_boot(toml, persist, igpu_boot, boot_profile, spec, keep_minutes, extras: Extras, co, smu) -> Steps:
    """set_boot's steps once every check passed (``co``: per-core CO for the clock units)."""

    old_igpu, old_boot, had_units = igpu_boot.status(), boot_profile.status(), boot_profile.has_units()

    def put_back(res: Steps) -> Steps:
        """The boot files changed but a later part did not go through: bring the
        earlier ones back, so the PC never starts on half of each profile."""
        error = _restore_boot(igpu_boot, boot_profile, spec, old_igpu, old_boot, had_units, smu)
        name, why = res.failed
        if error:
            from corecycler.power.boot_profile import HELPER_TOO_OLD
            from corecycler.power.igpu_boot import CARD_REFUSALS

            res.needs_access = any(text in error for text in (HELPER_TOO_OLD, *CARD_REFUSALS))
            first = "open Hardware access to solve this, then " if res.needs_access else ""
            error = error.replace(" Nothing was changed.", "")  # true for its own step only
            # What is back is not "done". The cap's re-check target is not part of what is set at boot.
            back = [igpu] if igpu_boot.status()[:3] == old_igpu[:3] else []
            back += [clock, extreme_co] if boot_profile.status() == old_boot else []
            res.applied = [n for n in res.applied if n not in back]
            why += f". The earlier boot settings could not be put back ({error}): {first}use a profile at boot again"
        else:
            why += ". The earlier boot settings were put back"
            res.applied = []
        res.failed = (name, why)
        return res

    def igpu_step() -> tuple[bool, str]:
        if not extras.igpu_set:
            return True, ""  # not set by this profile: an existing startup cap stays
        if extras.igpu_max_mhz is not None:
            return igpu_boot.enable(extras.igpu_max_mhz, keep_minutes)
        if igpu_boot.status().enabled:
            return igpu_boot.disable()
        return True, ""

    def clock_step() -> tuple[bool, str]:
        igpu_mhz = extras.igpu_max_mhz
        if not extras.igpu_set:  # the record shows the startup cap left in place
            st = igpu_boot.status()
            igpu_mhz = st.mhz if st.enabled else None
        return boot_profile.enable(
            toml.stem,
            toml,
            extras.cpu_clock_limit_mhz,
            igpu_mhz,
            python=spec.python,
            pythonpath=spec.pythonpath,
            owner=spec.owner,
            core_mhz=dict(extras.core_max_mhz),
            has_co=sets_cpu_co(toml),
            **(
                {"core_co": co, "co_range": tuple(smu.commands.co_range), "extreme": co_past_safe(co) is not None}
                if co
                else {}
            ),
        )

    if not extras.igpu_set:
        igpu = "iGPU startup cap unchanged"
    elif extras.igpu_max_mhz:
        igpu = f"iGPU startup cap {extras.igpu_max_mhz} MHz"
    else:
        igpu = "iGPU startup cap off"
    cpu = extras.cpu_clock_limit_mhz
    per_core = f" and {len(extras.core_max_mhz)} per-core limit(s)" if extras.core_max_mhz else ""
    clock = (
        f"CPU clock limit {cpu} MHz{per_core} at boot"
        if cpu
        else (
            f"{len(extras.core_max_mhz)} per-core CPU clock limit(s) at boot"
            if per_core
            else "no CPU clock limit at boot"
        )
    )
    if co:
        clock += f", Curve Optimizer on {len(co)} core(s) through the app's driver"
    extreme_co = "Curve Optimizer past the safe limit at boot"
    zen = "ZenSMU boot profile" + (" (without per-core Curve Optimizer)" if co else "")
    res = run_steps_batched([(igpu, igpu_step), (clock, clock_step)])
    held = co and co_past_safe(co) is not None  # its boot record goes after the batch (extreme program)
    if not res.ok:
        if held:
            boot_profile.discard_pending()
        res.skipped.append(zen)
        # a cancelled password changed nothing, so it needs no second one
        same = (igpu_boot.status(), boot_profile.status()) == (old_igpu, old_boot)
        return res if same else put_back(res)
    if held:
        res = run_steps([(extreme_co, boot_profile.finish_pending)], res)
        if not res.ok:
            res.skipped.append(zen)
            return put_back(res)
    res = run_steps([(zen, persist)], res)
    if not res.ok:
        return put_back(res)
    if co:
        from corecycler.power.boot_profile import clear_co_guard

        clear_co_guard()  # chosen again: a guard tripped by an earlier set is cleared
    return res


# --- file management ------------------------------------------------------------


def _check_name(name: str) -> str | None:
    name = name.strip()
    if not name:
        return "Enter a name"
    if "/" in name or "\x00" in name or "\n" in name or name.startswith("."):
        return "A name cannot contain '/' or a line break, or start with '.'"
    if name.startswith("@"):
        return "A name cannot start with '@' (reserved for built-in profiles)"
    if len(name) > 120:
        return "The name is too long"
    return None


def same_file(a: Path | str | None, b: Path) -> bool:
    if a is None:
        return False
    try:
        return Path(a).resolve() == b.resolve()
    except OSError:
        return False


def rename(toml: Path, new_name: str, boot_source: Path | str | None = None) -> tuple[bool, str, Path | None]:
    """Rename the TOML and its sidecar. Refuses an existing name and the boot profile.

    Each file is hard-linked to its new name first (link fails if the name
    exists, so nothing is ever overwritten); the old names are removed only
    once every new name is in place.
    """
    err = _check_name(new_name)
    if err:
        return False, err, None
    if same_file(boot_source, toml):
        return False, "This profile is used at boot; set another boot profile first, then rename it", None
    new = toml.with_name(new_name.strip() + ".toml")
    if new == toml:
        return False, "That is already its name", None
    pairs = [(toml, new)]
    if sidecar_path(toml).exists():
        pairs.append((sidecar_path(toml), sidecar_path(new)))
    for dst in (new, sidecar_path(new)):  # a stray sidecar would be picked up too
        if dst.exists() or dst.is_symlink():
            return False, f"{dst.name} already exists; not overwriting", None
    made: list[Path] = []
    try:
        for src, dst in pairs:
            os.link(src, dst)
            made.append(dst)
    except OSError as e:
        for p in made:  # only the new links just made; the originals are untouched
            p.unlink(missing_ok=True)
        return False, f"Could not rename: {e}", None
    for src, _ in pairs:
        src.unlink()
    return True, f"Renamed to {new.name}", new


def duplicate(toml: Path) -> tuple[bool, str, Path | None]:
    """Copy the TOML and its sidecar to a unique "name (2)"."""
    dest = unique_path(toml.parent, toml.stem)
    err = _check_name(dest.stem)
    if err:
        return False, f"Could not duplicate: {err}", None
    pairs = [(sidecar_path(toml), sidecar_path(dest))] if sidecar_path(toml).exists() else []
    pairs.append((toml, dest))  # TOML last: it is what makes the profile visible
    try:
        for src, dst in pairs:
            data = src.read_bytes()
            with as_user(), open(dst, "xb") as f:  # "x": never overwrite
                f.write(data)
    except OSError as e:
        return False, f"Could not duplicate: {e}", None
    return True, f"Duplicated as {dest.name}", dest


def trash(
    toml: Path,
    boot_source: Path | str | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> tuple[bool, str]:
    """Move the TOML and its sidecar to the desktop Trash (``gio trash``), never a
    permanent delete. Refused for the profile used at boot."""
    if same_file(boot_source, toml):
        return False, "This profile is used at boot; set another boot profile first, then delete it"
    gio = shutil.which("gio")
    if gio is None:
        return False, "gio is not installed, so the profile cannot be moved to the Trash; nothing deleted"
    targets = [str(p) for p in files(toml)]
    if not targets:
        return False, "The profile file is gone"
    argv = [gio, "trash", "--", *targets]
    if os.geteuid() == 0:
        # As root the files would land in root's Trash, out of the owner's reach.
        user = os.environ.get("SUDO_USER")
        runuser = shutil.which("runuser")
        if not user or user == "root" or runuser is None:
            return False, "Cannot use your Trash while running as root without sudo; nothing deleted"
        argv = [runuser, "-u", user, "--", *argv]
    try:
        r = run(argv, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"Could not move to the Trash: {e}"
    if r.returncode != 0:
        return False, f"Could not move to the Trash: {(r.stderr or '').strip() or r.returncode}"
    return True, f"Moved {toml.stem} to the Trash"


# --- export and import ----------------------------------------------------------


def bundle_name(toml: Path) -> str:
    return toml.stem + BUNDLE_SUFFIX


def export_bundle(toml: Path, dest: Path, overwrite: bool = False) -> tuple[bool, str]:
    """Write one zip holding the TOML and its sidecar. Only reads the profile.

    An existing ``dest`` is replaced only with ``overwrite`` (after the save
    dialog asked); the new file is written beside it and renamed over it.
    """
    if dest.exists() and not overwrite:
        return False, f"{dest.name} already exists; not overwriting"
    buf = io.BytesIO()
    try:
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(BUNDLE_TOML, toml.read_bytes())
            if sidecar_path(toml).exists():
                z.writestr(BUNDLE_SIDECAR, sidecar_path(toml).read_bytes())
    except OSError as e:
        return False, f"Could not read the profile: {e}"
    tmp = dest.with_name(f".{dest.name}.tmp")
    # In the user's folders with only their rights: a link they placed leads nowhere new.
    with as_user() if in_users_hands(dest) else contextlib.nullcontext():
        try:
            with open(tmp, "xb") as f:  # "x": a stray temp file of the same name is left alone
                f.write(buf.getvalue())
        except OSError as e:
            return False, f"Could not write {dest.name}: {e}"
        try:
            if overwrite:
                os.replace(tmp, dest)
            else:
                os.link(tmp, dest)  # fails rather than overwrite a file made meanwhile
        except OSError as e:
            return False, f"Could not write {dest.name}: {e}"
        finally:
            tmp.unlink(missing_ok=True)  # only the temp file made above
    return True, f"Exported to {dest}"


def _read_capped(path: Path) -> bytes:
    with open(path, "rb") as f:
        data = f.read(MAX_IMPORT_BYTES + 1)
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError(f"the file is larger than {MAX_IMPORT_BYTES // 1024} KiB")
    return data


def read_import(path: Path) -> tuple[str, str | None, str]:
    """(toml text, sidecar text or None, suggested name) from a bundle or a
    plain .toml. Untrusted input: sizes are capped, a bundle's member names
    must be plain, and only the two known members are read."""
    data = _read_capped(path)
    name = path.name
    for suffix in (BUNDLE_SUFFIX, ".zip", ".toml"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    if data[:4] == b"PK\x03\x04":
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as e:
            raise ValueError(f"not a valid profile bundle ({e})") from None
        with z:
            infos = z.infolist()
            if len(infos) > MAX_MEMBERS:
                raise ValueError("the bundle has too many files")
            for info in infos:
                n = info.filename
                if n.startswith(("/", "\\")) or ".." in Path(n.replace("\\", "/")).parts or ":" in n:
                    raise ValueError(f"unsafe path in bundle: {n!r}")
            members = {i.filename: i for i in infos if i.filename in (BUNDLE_TOML, BUNDLE_SIDECAR)}

            def member(key: str) -> str | None:
                info = members.get(key)
                if info is None:
                    return None
                if info.file_size > MAX_MEMBER_BYTES:
                    raise ValueError(f"{key} in the bundle is too large")
                with z.open(info) as f:
                    raw = f.read(MAX_MEMBER_BYTES + 1)
                if len(raw) > MAX_MEMBER_BYTES:
                    raise ValueError(f"{key} in the bundle is too large")
                try:
                    return raw.decode("utf-8")
                except UnicodeDecodeError:
                    raise ValueError(f"{key} in the bundle is not text") from None

            toml_text = member(BUNDLE_TOML)
            if toml_text is None:
                raise ValueError(f"the bundle has no {BUNDLE_TOML}")
            return toml_text, member(BUNDLE_SIDECAR), name or "imported"
    if len(data) > MAX_MEMBER_BYTES:
        raise ValueError(f"the profile is larger than {MAX_MEMBER_BYTES // 1024} KiB")
    try:
        return data.decode("utf-8"), None, name or "imported"
    except UnicodeDecodeError:
        raise ValueError("not a text TOML profile") from None


def import_profile(path: Path, directory: Path, zen, allow_extreme: bool = False) -> tuple[bool, str, Path | None]:
    """Check a bundle or plain TOML and save it as a new profile with a unique
    name. Never applies it and never sets it for boot."""
    try:
        toml_text, side_text, name = read_import(path)
        data = tomllib.loads(toml_text)
        target = data.get("target")
        if not isinstance(target, dict) or not isinstance(target.get("codename"), str):
            raise ValueError("the profile names no target CPU ([target] codename)")
        extras = parse_sidecar(side_text) if side_text is not None else None
    except (OSError, ValueError) as e:  # tomllib.TOMLDecodeError is a ValueError
        return False, f"Not imported: {e}", None
    with tempfile.TemporaryDirectory(prefix="corecycler-import-") as tmp:
        cand = Path(tmp) / "candidate.toml"
        cand.write_text(toml_text, encoding="utf-8")
        ok, msg = zen.profile_check("validate", cand, allow_extreme)
    if not ok:
        return False, f"Not imported: {msg}", None
    err = _check_name(name)
    if err:
        name = "imported"
    try:
        mkdir_for_user(directory)
        dest = unique_path(directory, name)
        if extras is not None:
            with as_user(), open(sidecar_path(dest), "x", encoding="utf-8") as f:
                f.write(sidecar_text(extras))
        with as_user(), open(dest, "x", encoding="utf-8") as f:
            f.write(toml_text)
    except OSError as e:
        return False, f"Could not save the import: {e}", None
    return True, f"Imported as {dest.name} (not applied)", dest


def open_folder(path: Path, popen: Callable[..., object] = subprocess.Popen) -> tuple[bool, str]:
    """Open ``path`` in the desktop's file manager."""
    return _open_in_desktop(str(path), "folder", "a file manager", popen)


def open_page(url: str, popen: Callable[..., object] = subprocess.Popen) -> tuple[bool, str]:
    """Open ``url`` in the user's browser."""
    return _open_in_desktop(url, "page", "a browser", popen)


def _open_in_desktop(target: str, what: str, program: str, popen: Callable[..., object]) -> tuple[bool, str]:
    """As the desktop user when run under sudo: neither a file manager nor a browser should ever run as root."""
    xdg = shutil.which("xdg-open")
    if xdg is None:
        return False, f"xdg-open is not installed; the {what} is {target}"
    argv = [xdg, target]
    user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0:
        runuser = shutil.which("runuser")
        if not user or user == "root" or runuser is None:
            return False, f"Not opening {program} as root; the {what} is {target}"
        argv = [runuser, "-u", user, "--", *argv]
    try:
        popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        return False, f"Could not open the {what}: {e}"
    return True, f"Opened {target}"
