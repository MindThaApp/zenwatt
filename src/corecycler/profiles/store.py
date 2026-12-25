"""Profiles on disk: one ZenSMU TOML plus ``<name>.zenwatt.json`` per profile.

The TOML holds what ZenSMU's profile format can express (APU limits, time
constants, SoC currents, skin temps, firmware mode, PBO limits, Fmax and the
Curve Optimizer values), so "Use at boot" can hand it to ZenSMU unchanged.
The sidecar (corecycler.power.zenwatt_profile) holds the rest: the Linux CPU
clock limit, the iGPU clock, the OS power mode, the chosen tuning results,
flat power and cores. A setting missing from both is "not set by this
profile". Parts of a TOML this app does not edit (Curve Shaper, target, ...)
are kept as they are when a profile is saved.

New profiles are created exclusively under a unique name, never over an
existing file. Saving a profile replaces only that profile's own two files.

``migrate`` copies the profiles of the old ``workloads.json`` into this
format once. It only ever creates new files; the old file stays untouched.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import logging
import os
import re
import stat
import tempfile
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.config.paths import fix_sudo_ownership, mkdir_for_user, user_home
from corecycler.power import core_limits, cpu_online, fmax_floor, os_power_mode, zenwatt_profile
from corecycler.power.zensmu import APU_MODES, dump_toml, unique_path
from corecycler.profiles import workload as wl
from corecycler.profiles.results import TuningResult, find_result, profiles_dir

if TYPE_CHECKING:
    from collections.abc import Iterable

log = logging.getLogger(__name__)

AUTOSWITCH_NAME = "autoswitch.json"
BUILTIN_STOCK_RULE = "@stock"  # the rule value for the built-in Stock, whatever files exist
MARKER_NAME = "workloads.migrated.json"
MAX_FILE_BYTES = 64 << 10

# Profile field -> [apu] key in the ZenSMU TOML.
TOML_APU = (
    ("stapm_time_s", "stapm_time_s"),
    ("slow_time_s", "slow_time_s"),
    ("apu_slow_w", "apu_slow_w"),
    ("tdc_soc_a", "tdc_soc_a"),
    ("edc_soc_a", "edc_soc_a"),
    ("apu_skin_c", "apu_skin_temp_c"),
    ("dgpu_skin_c", "dgpu_skin_temp_c"),
)
# Profile field -> [pbo] key (PPT and Fmax are handled on their own).
TOML_PBO = (("tdc_a", "tdc_a"), ("edc_a", "edc_a"), ("tctl_c", "tctl_c"), ("scalar", "scalar"))


def default_dir() -> Path:
    return user_home() / ".config" / "corecycler" / "zensmu-profiles"


@dataclass(frozen=True)
class Entry:
    """One profile file: its profile, or why it cannot be read."""

    name: str
    path: Path
    profile: wl.WorkloadProfile | None
    error: str | None = None
    migrated_from: str | None = None


# --- reading ----------------------------------------------------------------------


def _read_text(path: Path) -> str:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"{path.name} is too large")
    return path.read_text(encoding="utf-8")


def _num(v: object) -> int | float | None:
    """A number as stored (never rounded), or None."""
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    return v


def _raw_sidecar(toml: Path) -> dict | None:
    """The sidecar as a dict (None when there is none); ValueError when bad."""
    side = zenwatt_profile.sidecar_path(toml)
    if not side.exists():
        return None
    try:
        text = _read_text(side)
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"{side.name}: {e}") from None
    try:
        # The checks the boot path relies on; bad per-core limits are kept as
        # stored and refused at apply (core_max_error), so the rest stays editable.
        zenwatt_profile.parse_sidecar(text, check_core_limits=False)
    except ValueError as e:
        raise ValueError(f"{side.name}: {e}") from None
    return json.loads(text)


def from_files(name: str, data: dict, side: dict | None) -> wl.WorkloadProfile:
    """The profile a TOML (as a dict) and its sidecar (or None) describe."""
    apu = data.get("apu") if isinstance(data.get("apu"), dict) else {}
    pbo = data.get("pbo") if isinstance(data.get("pbo"), dict) else {}
    co = data.get("curve_optimizer") if isinstance(data.get("curve_optimizer"), dict) else {}
    side = side or {}
    limit = _num(side.get("cpu_clock_limit_mhz"))
    fmax = limit if limit is not None else _num(pbo.get("fmax_mhz"))
    mode = apu.get("power_mode") if apu.get("power_mode") in APU_MODES else None
    os_mode = side.get("os_power_mode") if side.get("os_power_mode") in os_power_mode.MODES else None
    cores = side.get("cores") if side.get("cores") in cpu_online.MODES else None
    per_core_raw = co.get("per_core") if isinstance(co.get("per_core"), dict) else {}
    per_core = {int(k): v for k, v in ((k, _num(v)) for k, v in per_core_raw.items()) if str(k).isdigit()}  # type: ignore[misc]
    per_core = {k: v for k, v in per_core.items() if v is not None}

    def result(key: str) -> str | None:
        v = side.get(key)
        return v if isinstance(v, str) and v else None

    prof = wl.WorkloadProfile(
        name,
        cpu_result=result("cpu_result"),
        gpu_result=result("gpu_result"),
        fmax_mhz=fmax,
        igpu_max_mhz=_num(side.get("igpu_max_mhz")),
        stapm_w=_num(apu.get("stapm_w")),
        slow_w=_num(apu.get("slow_w")),
        fast_w=_num(apu.get("fast_w")),
        mode=mode,
        flat_power=side.get("flat_power") is True,
        cores=cores,
        os_power_mode=os_mode,
        igpu_set="igpu_max_mhz" in side,
        ppt_w=_num(pbo.get("ppt_w")),
        co_all=_num(co.get("all")),
        co_per_core=per_core or None,
        co_igpu=_num(co.get("igpu")),
        clock_limit_mhz=limit,
    )
    try:
        prof.core_max_mhz = core_limits.parse(side.get("core_max_mhz")) or None
    except core_limits.InvalidLimits as e:
        prof.core_max_error = str(e)
    for attr, key in TOML_APU:
        setattr(prof, attr, _num(apu.get(key)))
    for attr, key in TOML_PBO:
        setattr(prof, attr, _num(pbo.get(key)))
    return prof


def load(toml: Path) -> wl.WorkloadProfile:
    """Read one profile; raises ValueError (or OSError) with a readable reason."""
    try:
        data = tomllib.loads(_read_text(toml))
    except UnicodeDecodeError as e:
        raise ValueError(f"{toml.name}: {e}") from None
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{toml.name} is not valid TOML ({e})") from None
    return from_files(toml.stem, data, _raw_sidecar(toml))


def list_entries(directory: Path | None = None) -> list[Entry]:
    """Every ``*.toml`` in the folder, sorted by name; unreadable ones carry an error."""
    directory = directory or default_dir()
    try:
        paths = [p for p in directory.glob("*.toml") if not p.name.startswith(".") and p.is_file()]
    except OSError:
        return []
    out = []
    for path in sorted(paths, key=lambda p: p.stem.casefold()):
        try:
            prof = load(path)
            side = _raw_sidecar(path) or {}
            src = side.get("migrated_from") if isinstance(side.get("migrated_from"), str) else None
            out.append(Entry(path.stem, path, prof, None, src))
        except (OSError, ValueError) as e:
            out.append(Entry(path.stem, path, None, str(e)))
    return out


def list_profiles(directory: Path | None = None) -> list[wl.WorkloadProfile]:
    return [e.profile for e in list_entries(directory) if e.profile is not None]


def find(name: str, directory: Path | None = None) -> Entry | None:
    return next((e for e in list_entries(directory) if e.name == name), None)


def target_from(directory: Path | None = None, codename: str = "") -> dict | None:
    """The ``[target]`` a new profile file gets: from another profile in the
    folder, else from ZenSMU's codename, else None (unknown; never guessed)."""
    directory = directory or default_dir()
    with contextlib.suppress(OSError):
        for path in sorted(directory.glob("*.toml")):
            try:
                target = tomllib.loads(_read_text(path)).get("target")
            except (OSError, ValueError):
                continue
            if isinstance(target, dict) and isinstance(target.get("codename"), str):
                return dict(target)
    return {"codename": codename} if codename else None


# --- writing ----------------------------------------------------------------------


def _co_from_results(data: dict, prof: wl.WorkloadProfile, results: list[TuningResult]) -> None:
    """Write the chosen results' Curve Optimizer values into the TOML, so the
    boot profile applies them too. Without a result the file's own values stay."""
    co = data.get("curve_optimizer") if isinstance(data.get("curve_optimizer"), dict) else {}
    cpu = find_result(results, prof.cpu_result) if prof.cpu_result else None
    if cpu is not None:
        offsets = {k: int(v) for k, v in cpu.offsets.items() if str(k).isdigit()}
        co.pop("all", None)
        co.pop("per_core", None)
        if cpu.stock or not offsets:
            co["all"] = 0
        else:
            co["per_core"] = {k: offsets[k] for k in sorted(offsets, key=int)}
    gpu = find_result(results, prof.gpu_result) if prof.gpu_result else None
    if gpu is not None:
        co["igpu"] = 0 if gpu.stock else int(gpu.offsets.get("igpu", 0))
    if co:
        data["curve_optimizer"] = co
    else:
        data.pop("curve_optimizer", None)


def _put(table: dict, key: str, value: object) -> None:
    if value is None:
        table.pop(key, None)
    else:
        table[key] = value


def to_files(
    prof: wl.WorkloadProfile,
    base_toml: dict | None = None,
    base_side: dict | None = None,
    results: Iterable[TuningResult] = (),
    target: dict | None = None,
) -> tuple[str, str]:
    """(TOML text, sidecar text) for a profile. ``base_toml``/``base_side`` are
    the profile's current files: a value the profile did not change is kept
    exactly as stored there, and parts this app does not edit stay too.
    Raises ValueError when the values cannot be stored."""
    data = copy.deepcopy(base_toml) if base_toml else {}
    orig = from_files(prof.name, base_toml, base_side) if base_toml is not None else None

    def changed(attr: str) -> bool:
        return orig is None or getattr(prof, attr) != getattr(orig, attr)

    data.setdefault("schema", 1)
    if not isinstance(data.get("target"), dict) and target:
        data["target"] = dict(target)
    apu = dict(data["apu"]) if isinstance(data.get("apu"), dict) else {}
    pbo = dict(data["pbo"]) if isinstance(data.get("pbo"), dict) else {}
    limits = prof.limits()
    old_limits = orig.limits() if orig is not None else (None, None, None)
    for i, key in enumerate(("stapm_w", "slow_w", "fast_w")):
        if orig is None or limits[i] != old_limits[i] or prof.flat_power != orig.flat_power:
            _put(apu, key, limits[i])
    if changed("mode"):
        _put(apu, "power_mode", prof.mode)
    for attr, key in TOML_APU:
        if changed(attr):
            _put(apu, key, getattr(prof, attr))
    if changed("ppt_w"):
        _put(pbo, "ppt_w", prof.ppt_w)
        fast_untouched = orig is not None and limits[2] == old_limits[2]
        follows = fast_untouched and orig.fast_w is not None and orig.fast_w == orig.ppt_w
        if prof.ppt_w is not None and (apu.get("fast_w") is None or follows):
            apu["fast_w"] = prof.ppt_w  # Fast PPT is the same limit; it follows PPT unless set on its own
    # ZenSMU requires pbo.ppt_w and apu.fast_w to agree on an APU.
    if pbo.get("ppt_w") is not None and apu.get("fast_w") is not None and pbo["ppt_w"] != apu["fast_w"]:
        raise ValueError(
            f"PPT ({pbo['ppt_w']} W) and Fast PPT ({apu['fast_w']} W) are the same limit on this chip; "
            "set one of them or give both the same value"
        )
    for attr, key in TOML_PBO:
        if changed(attr):
            _put(pbo, key, getattr(prof, attr))
    side = dict(base_side or {})
    side.setdefault("schema", zenwatt_profile.SCHEMA)
    side.setdefault("cpu_clock_limit_mhz", None)
    side.setdefault("os_power_mode", None)
    if changed("fmax_mhz"):
        # The requested Fmax. Below a known firmware floor the SMU gets the floor
        # and a Linux clock limit holds the request; with the floor unknown the
        # limit holds it too, so the profile never runs faster than it says.
        smu, side["cpu_clock_limit_mhz"] = fmax_floor.stored_split(prof.fmax_mhz)
        _put(pbo, "fmax_mhz", smu)
    for key, table in (("apu", apu), ("pbo", pbo)):
        if table:
            data[key] = table
        else:
            data.pop(key, None)
    if prof.cpu_result is None and prof.gpu_result is None:
        co = data.get("curve_optimizer") if isinstance(data.get("curve_optimizer"), dict) else {}
        if changed("co_all") or changed("co_per_core"):
            co.pop("all", None)
            co.pop("per_core", None)
            if prof.co_per_core:
                co["per_core"] = {str(k): v for k, v in sorted(prof.co_per_core.items())}
            if prof.co_all is not None:
                co["all"] = prof.co_all
        if changed("co_igpu"):
            _put(co, "igpu", prof.co_igpu)
        if co:
            data["curve_optimizer"] = co
        else:
            data.pop("curve_optimizer", None)
    else:
        _co_from_results(data, prof, list(results))

    if changed("os_power_mode"):
        side["os_power_mode"] = prof.os_power_mode
    if changed("igpu_set") or changed("igpu_max_mhz"):
        if prof.igpu_set:
            side["igpu_max_mhz"] = prof.igpu_max_mhz
        else:
            side.pop("igpu_max_mhz", None)
    for attr in ("cpu_result", "gpu_result", "cores"):
        if changed(attr):
            _put(side, attr, getattr(prof, attr))
    if changed("core_max_mhz"):  # unchanged: kept exactly as stored, even when invalid
        if prof.core_max_error:  # one core edited over a bad map would drop the rest unseen
            raise ValueError(core_limits.EDIT_INVALID)
        new = {str(c): v for c, v in sorted((prof.core_max_mhz or {}).items())}
        core_limits.parse(new)  # raises InvalidLimits (a ValueError) for a bad edit
        _put(side, "core_max_mhz", new or None)
    if changed("flat_power"):
        _put(side, "flat_power", True if prof.flat_power else None)
    side_text = json.dumps(side, indent=2) + "\n"
    zenwatt_profile.parse_sidecar(side_text, check_core_limits=False)  # what the boot path reads stays valid
    toml_text = dump_toml(data)
    # Read both back before anything is written: a file that would not say
    # exactly what was meant is never written.
    try:
        same = tomllib.loads(toml_text) == data and json.loads(side_text) == side
    except ValueError:
        same = False
    if not same:
        raise ValueError(f"{prof.name}: the profile could not be written exactly; nothing was saved")
    return toml_text, side_text


def _check_name(name: str) -> str | None:
    return zenwatt_profile._check_name(name)


def _safe_name(name: str) -> str:
    """A file name for an old profile name ('/', a leading '.' and a leading '@' are not allowed)."""
    clean = " ".join(name.replace("/", "-").replace("\x00", "").split()).lstrip(".@").strip()
    return clean[:120] or "profile"


def _create_exclusive(path: Path, text: str) -> None:
    with open(path, "x", encoding="utf-8") as f:  # "x": never overwrite
        f.write(text)
    fix_sudo_ownership(path)  # only the file just created


def create(
    directory: Path | None,
    prof: wl.WorkloadProfile,
    results: Iterable[TuningResult] = (),
    target: dict | None = None,
    extra: dict | None = None,
) -> Path:
    """Write a new profile under a unique name ("name (2)" on a clash).
    The TOML first (exclusive), then its sidecar; when the sidecar cannot be
    made, the TOML just made is removed again. Raises
    ValueError for bad values or a bad name, OSError when it cannot write."""
    directory = directory or default_dir()
    err = _check_name(prof.name)
    if err:
        raise ValueError(err)
    toml_text, side_text = to_files(prof, None, extra, results, target)
    mkdir_for_user(directory)
    dest = unique_path(directory, prof.name.strip())
    side = zenwatt_profile.sidecar_path(dest)
    _create_exclusive(dest, toml_text)
    try:
        _create_exclusive(side, side_text)
    except BaseException:
        dest.unlink(missing_ok=True)  # only the TOML this call just created
        raise
    return dest


def _replace(path: Path, text: str) -> None:
    """Swap a profile's own file for new content: a new temp file beside it,
    renamed over it, so the file is never half written."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".saving")
    tmp = Path(name)
    try:
        os.fchmod(fd, mode)  # the file's own mode, not mkstemp's 0600
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        fix_sudo_ownership(tmp)  # the temp file just created
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)  # only the temp file made above
        raise


def save(
    toml: Path,
    prof: wl.WorkloadProfile,
    results: Iterable[TuningResult] = (),
    target: dict | None = None,
    boot_source: Path | str | None = None,
) -> Path:
    """Store ``prof`` into the profile at ``toml`` (the user's Save). A new
    name renames both files first (refused for an existing name or the boot
    profile). Only this profile's TOML and sidecar are replaced."""
    try:
        base = tomllib.loads(_read_text(toml))
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{toml.name} is not valid TOML ({e}); not saving over it") from None
    base_side = _raw_sidecar(toml)
    toml_text, side_text = to_files(prof, base, base_side, results, target)
    new = prof.name.strip()
    if new != toml.stem:
        ok, msg, moved = zenwatt_profile.rename(toml, new, boot_source)
        if not ok or moved is None:
            raise ValueError(msg)
        rename_references(toml.parent, toml.stem, moved.stem)
        toml = moved
    side = zenwatt_profile.sidecar_path(toml)
    if side.exists():
        _replace(side, side_text)
    else:
        _create_exclusive(side, side_text)
    _replace(toml, toml_text)
    return toml


# --- auto-switch settings ---------------------------------------------------------


def _autoswitch_path(directory: Path | None) -> Path:
    return (directory or default_dir()) / AUTOSWITCH_NAME


def _read_autoswitch(path: Path) -> dict | None:
    """The stored settings; None when there is no file. Raises ValueError
    when a file is there but cannot be read."""
    try:
        data = json.loads(_read_text(path))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ValueError(f"{path.name} could not be read ({e})") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} could not be read (not a settings object)")
    return data


def load_autoswitch(directory: Path | None = None) -> dict:
    """Auto-switch settings. When the file is there but unreadable, the result
    is off with no rules and carries ``broken`` (the reason); such a file is
    never written over."""
    try:
        data = _read_autoswitch(_autoswitch_path(directory))
    except ValueError as e:
        return {**wl.default_autoswitch(), "enabled": False, "broken": str(e)}
    if data is None:
        return wl.default_autoswitch()
    rules = [r for r in data.get("rules") or [] if isinstance(r, dict)]
    default = data.get("default") if isinstance(data.get("default"), str) else None
    return {"enabled": data.get("enabled") is True, "rules": rules, "default": default}


def save_autoswitch(data: dict, directory: Path | None = None) -> None:
    """Store the settings. Raises ValueError, writing nothing, when the file
    on disk cannot be read: the user's file is kept for them to fix."""
    path = _autoswitch_path(directory)
    exists = _read_autoswitch(path) is not None
    mkdir_for_user(path.parent)
    keep = {"enabled": bool(data.get("enabled")), "rules": data.get("rules") or [], "default": data.get("default")}
    if exists:
        _replace(path, json.dumps(keep, indent=2) + "\n")
    else:
        _create_exclusive(path, json.dumps(keep, indent=2) + "\n")


def rename_references(directory: Path | None, old: str, new: str) -> str | None:
    """Auto-switch rules and the default follow a renamed profile. Returns a
    warning, and writes nothing, when the settings file cannot be read."""
    auto = load_autoswitch(directory)
    if auto.get("broken"):
        return f"Auto-switch rules not updated: {auto['broken']}"
    if old == BUILTIN_STOCK_RULE:  # that value means the built-in Stock, never a renamed file
        return None
    changed = False
    for r in auto["rules"]:
        if r.get("profile") == old:
            r["profile"] = new
            changed = True
    if auto.get("default") == old:
        auto["default"] = new
        changed = True
    if changed:
        try:
            save_autoswitch(auto, directory)
        except (OSError, ValueError) as e:
            return f"Auto-switch rules not updated: {e}"
    return None


# --- one-time copy of the old workload profiles -------------------------------------


_MIGRATE_LOCK = threading.Lock()
LOCK_NAME = ".workloads.migrate.lock"


def migrate(
    directory: Path | None = None,
    legacy_base: Path | None = None,
    results: Iterable[TuningResult] | None = None,
    target: dict | None = None,
) -> str | None:
    """Copy every profile of the old ``workloads.json`` into profile files,
    once. A fresh install starts with no files: Stock is built in.

    Only new files are created (unique names, exclusive create); workloads.json
    and every existing profile file stay byte for byte as they are. Each copy
    records the name it came from, so a run cut short continues where it
    stopped and never copies a profile twice. The marker file beside
    workloads.json is written last. Returns a message when something was
    copied or the old file could not be read, else None. One copy runs at a
    time (a thread lock, and a lock file for other processes).
    """
    legacy = legacy_base or profiles_dir()
    if (legacy / MARKER_NAME).exists():
        return None
    with _MIGRATE_LOCK:
        lock = None
        try:
            mkdir_for_user(legacy)
            lock_path = legacy / LOCK_NAME
            new_lock = not lock_path.exists()
            lock = open(lock_path, "a")  # noqa: SIM115 - held until the copy is done
            if new_lock:
                fix_sudo_ownership(lock_path)  # only a lock file made just now
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as e:
            log.info("profile copy lock not taken: %s", e)
        try:
            return _migrate(directory, legacy, legacy_base, results, target)
        except Exception as e:  # never stops the app: no marker, so the next start tries again
            log.warning("old workload profiles not copied: %s", e, exc_info=True)
            return f"Old workload profiles not copied: {e}; tried again at the next start"
        finally:
            if lock is not None:
                lock.close()


def migration_notice(legacy_base: Path | None = None) -> str | None:
    """What the one-time copy could not copy (from its marker), so the
    profiles panel can say it even when the copy ran from somewhere else."""
    legacy = legacy_base or profiles_dir()
    try:
        info = json.loads(_read_text(legacy / MARKER_NAME))
    except (OSError, ValueError):
        return None
    skipped = info.get("skipped") if isinstance(info, dict) else None
    if not skipped or not isinstance(skipped, dict | list):
        return None
    items = skipped.items() if isinstance(skipped, dict) else ((n, "") for n in skipped)
    bad = "; ".join(f"{n}: {why}" if why else str(n) for n, why in items)
    return f"Old profiles not copied (left in {info.get('from') or 'workloads.json'}): {bad}"


def _cut_off_copy(
    orphans: list[Path], prof: wl.WorkloadProfile, results: list[TuningResult], target: dict | None, src: str
) -> Path | None:
    """The TOML an earlier copy of ``prof`` wrote before it stopped: same
    name (or a numbered one) and exactly the content the copy writes. A
    user's own file never matches, so it is never taken over."""
    names = re.compile(re.escape(prof.name) + r"( \(\d+\))?")
    want = None
    for path in sorted(orphans):
        if not names.fullmatch(path.stem):
            continue
        if want is None:
            want = tomllib.loads(to_files(prof, None, {"migrated_from": src}, results, target)[0])
        try:
            if tomllib.loads(_read_text(path)) == want:
                return path
        except (OSError, ValueError):
            continue
    return None


def _migrate(
    directory: Path | None,
    legacy: Path,
    legacy_base: Path | None,
    results: Iterable[TuningResult] | None,
    target: dict | None,
) -> str | None:
    marker = legacy / MARKER_NAME
    if marker.exists():
        return None
    directory = directory or default_dir()
    try:
        old = wl.read_legacy(legacy)
    except ValueError as e:
        log.warning("old workload profiles not copied: %s", e)
        return f"Old workload profiles not copied: {e}"
    source = "a fresh install" if old is None else str(legacy / wl.WORKLOADS_NAME)
    profiles, auto = old if old is not None else ([], wl.default_autoswitch())
    if results is None:
        try:
            from corecycler.profiles.results import list_results

            results = list_results(base=legacy_base)
        except Exception as e:  # CO values then come from the results at apply time only
            log.info("tuning results not readable for the profile copy: %s", e)
            results = []
    results = list(results)
    target = target or target_from(directory)
    mkdir_for_user(directory)
    done: dict[str, str] = {}
    strays: dict[str, Path] = {}
    for e in list_entries(directory):
        if e.migrated_from:
            done.setdefault(e.migrated_from, e.name)
    with contextlib.suppress(OSError):
        for side in directory.glob("*" + zenwatt_profile.SIDECAR_SUFFIX):
            toml = side.with_name(side.name[: -len(zenwatt_profile.SIDECAR_SUFFIX)] + ".toml")
            if toml.exists():
                continue
            try:
                src = json.loads(_read_text(side)).get("migrated_from")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(src, str):
                strays.setdefault(src, toml)
    # TOMLs without a sidecar: a copy cut off between its two files, or the user's own.
    orphans: list[Path] = []
    with contextlib.suppress(OSError):
        orphans = [p for p in directory.glob("*.toml") if not zenwatt_profile.sidecar_path(p).exists()]
    copied = 0
    skipped: dict[str, str] = {}
    for prof in profiles:
        if prof.name in done:
            continue
        try:
            bad = wl._bad_number(prof)
            if bad:
                raise ValueError(bad)
            copy_ = copy.copy(prof)
            copy_.name = _safe_name(prof.name)
            orphan = _cut_off_copy(orphans, copy_, results, target, prof.name)
            if orphan is not None:
                # The run before stopped between the TOML and its sidecar: finish it.
                _toml, side_text = to_files(copy_, None, {"migrated_from": prof.name}, results, target)
                _create_exclusive(zenwatt_profile.sidecar_path(orphan), side_text)
                orphans.remove(orphan)
                done[prof.name] = orphan.stem
            elif prof.name in strays:
                # The run before stopped between the sidecar and the TOML: finish it.
                toml_text, _side = to_files(prof, None, {"migrated_from": prof.name}, results, target)
                _create_exclusive(strays[prof.name], toml_text)
                done[prof.name] = strays[prof.name].stem
            else:
                path = create(directory, copy_, results, target, {"migrated_from": prof.name})
                done[prof.name] = path.stem
            copied += 1
        except (OSError, ValueError, TypeError) as e:
            log.warning("profile %r not copied: %s", prof.name, e)
            skipped[prof.name] = str(e)

    def renamed(name: object) -> object:
        return done.get(name, name) if isinstance(name, str) else name

    auto_path = _autoswitch_path(directory)
    if not auto_path.exists():
        rules = [{**r, "profile": renamed(r.get("profile"))} for r in auto.get("rules", []) if isinstance(r, dict)]
        keep = {"enabled": auto.get("enabled") is True, "rules": rules, "default": renamed(auto.get("default"))}
        with contextlib.suppress(FileExistsError):
            _create_exclusive(auto_path, json.dumps(keep, indent=2) + "\n")
    try:
        mkdir_for_user(legacy)
        with contextlib.suppress(FileExistsError):
            info = {"from": source, "to": str(directory), "names": done, "skipped": dict(sorted(skipped.items()))}
            _create_exclusive(marker, json.dumps(info, indent=2))
    except OSError as e:
        log.warning("profile copy marker not written: %s", e)
    msg = None
    if copied:
        log.info("copied %d workload profiles from %s to %s", copied, source, directory)
        msg = f"Copied {copied} profiles into {directory}"
    if skipped:
        bad = "; ".join(f"{name}: {why}" for name, why in skipped.items())
        msg = (msg + ". " if msg else "") + f"Not copied (left in {source}): {bad}"
    return msg
