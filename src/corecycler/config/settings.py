"""Application settings and test profile management."""

from __future__ import annotations

import contextlib
import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import UTC
from typing import TYPE_CHECKING

from corecycler.engine.backends.base import FFTPreset, StressMode

from .paths import atomic_write, mkdir_for_user, unique_file, user_home

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger(__name__)

CONFIG_DIR = user_home() / ".config" / "corecycler"
DEFAULT_PROFILE = CONFIG_DIR / "default.json"
TRUST_CO_WRITES_ENV = "CORECYCLER_TRUST_CO_WRITES"


@dataclass(slots=True)
class TestProfile:
    __test__ = False  # Not a pytest test class
    name: str = "Default"
    backend: str = "mprime"
    stress_mode: str = "SSE"
    fft_preset: str = "SMALL"
    fft_min: int | None = None
    fft_max: int | None = None
    threads: int = 1
    seconds_per_core: int = 600
    iterations_per_core: int = 0
    cycle_count: int = 1
    stop_on_error: bool = False
    test_smt: bool = False
    cores_to_test: list[int] | None = None
    # Old per-profile stop temperature: still read from old files, but the
    # stress test uses AppSettings.tuner_stop_temp_c ("CPU stop temperature").
    max_temperature: float = 95.0
    # Test mode preset
    test_mode: str = "STANDARD"
    # Advanced testing
    variable_load: bool = False
    idle_stability_test: float = 0.0
    idle_between_cores: float = 0.0

    def get_stress_mode(self) -> StressMode:
        return StressMode[self.stress_mode]

    def get_fft_preset(self) -> FFTPreset:
        return FFTPreset[self.fft_preset]


@dataclass(slots=True)
class AppSettings:
    work_dir: str = ""
    theme: str = "system"
    poll_interval: float = 1.0
    show_smt_threads: bool = False
    profiles: list[TestProfile] = field(default_factory=lambda: [TestProfile()])
    active_profile_idx: int = 0
    window_width: int = 1200
    window_height: int = 800
    # History
    record_history: bool = True
    record_telemetry: bool = True
    history_retention_days: int = 0  # older runs are deleted at start; 0 keeps everything
    # Notifications
    notify_on_completion: bool = True
    # Curve Optimizer: trust SMU-accepted writes on CPUs whose CO read-back is
    # unsupported, and optionally re-apply them every N minutes (0 = off).
    trust_co_writes: bool = False
    co_reapply_minutes: int = 0
    # Legacy (unused): the old Auto-Tuner splitter state; kept so older files still load.
    tuner_splitter_state: str = ""
    # Sections the user made shorter than their full height: stable name -> pixels
    section_heights: dict[str, int] = field(default_factory=dict)
    # Auto-Tuner core and log table column widths (empty = default)
    tuner_core_columns: list[int] = field(default_factory=list)
    tuner_log_columns: list[int] = field(default_factory=list)
    # Continue automatically after a crash: tuning runs in the background
    # service, which resumes after a reboot once the desktop has settled, and
    # stops resuming after this many automatic resumes of one session.
    auto_resume_service: bool = False
    service_settle_seconds: int = 120
    service_max_auto_resumes: int = 6
    # CPU stop temperature (C): the one safety backstop for the stress test
    # and the Auto-Tuner. Applied to every run, including resumed sessions.
    tuner_stop_temp_c: int = 95
    # Left core list: show only the core being tested (all cores when idle)
    core_panel_tested_only: bool = False
    # Left core list: normally shown only while a run is active or results are on it; True keeps it always
    always_show_core_list: bool = False
    # Its width in pixels, dragged by the user (the text grows with it)
    core_list_width: int = 200
    # Main tab order as tab keys (dragged by the user; empty = default order)
    tab_order: list[str] = field(default_factory=list)
    # Closing the window keeps ZenWatt running in the top bar (tray) with the desktop widget
    keep_running_in_tray: bool = True
    tray_notice_shown: bool = False
    # Decorative theme background: "plain", "pattern" (static) or "animated"
    background_fx: str = "plain"
    # Ask GitHub for a newer ZenWatt at start and once a day; off: only when the user asks
    check_updates: bool = False
    # Size of the whole app in percent (Ctrl + scroll)
    zoom_percent: int = 100

    @property
    def active_profile(self) -> TestProfile:
        if 0 <= self.active_profile_idx < len(self.profiles):
            return self.profiles[self.active_profile_idx]
        return self.profiles[0] if self.profiles else TestProfile()


def trust_forced_by_env() -> bool:
    """The launcher forces trust-writes mode via CORECYCLER_TRUST_CO_WRITES."""
    return os.environ.get(TRUST_CO_WRITES_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def trust_co_writes_enabled(settings: AppSettings, flag: bool | None = None) -> bool:
    """Trust-writes mode: an explicit flag wins, else the setting, else the
    CORECYCLER_TRUST_CO_WRITES=1 environment fallback."""
    if flag is not None:
        return flag
    if settings.trust_co_writes:
        return True
    return trust_forced_by_env()


def load_settings() -> AppSettings:
    """Load settings from disk, or return defaults."""
    settings_file = CONFIG_DIR / "settings.json"
    if not settings_file.exists():
        return AppSettings()

    try:
        data = json.loads(settings_file.read_text())
        raw_profiles = data.pop("profiles", None)
        profiles = [TestProfile(**p) for p in raw_profiles] if raw_profiles is not None else [TestProfile()]
        if "tuner_stop_temp_c" not in data:
            migrated = _migrated_stop_temp(raw_profiles, data.get("active_profile_idx", 0))
            if migrated is not None:
                data["tuner_stop_temp_c"] = migrated
        if data.get("history_retention_days") == 90:
            data["history_retention_days"] = 0  # the old default, which nobody was told about
        if data.get("work_dir") == "/tmp/corecycler":
            data["work_dir"] = ""
        return AppSettings(**data, profiles=profiles)
    except (json.JSONDecodeError, TypeError, KeyError) as e:
        # Never silently reset: preserve the bad file for diagnosis and say why.
        corrupt = unique_file(settings_file.with_suffix(".json.corrupt"))  # an earlier one stays
        log.warning("Settings file unreadable (%s) — moved to %s, using defaults", e, corrupt)
        with contextlib.suppress(OSError):
            settings_file.replace(corrupt)
        return AppSettings()


def _migrated_stop_temp(raw_profiles: object, active_idx: object) -> int | None:
    """The CPU stop temperature from an old file's active test profile.

    Older versions kept the stop temperature per test profile. When no shared
    value was saved yet, the active profile's value becomes the shared one.
    The old key stays in the file and is ignored from then on.
    """
    from corecycler.power.limits_ranges import clamp_stop_temp

    if not isinstance(raw_profiles, list) or not raw_profiles:
        return None
    idx = active_idx if isinstance(active_idx, int) and 0 <= active_idx < len(raw_profiles) else 0
    raw = raw_profiles[idx]
    old = raw.get("max_temperature") if isinstance(raw, dict) else None
    if isinstance(old, bool) or not isinstance(old, (int, float)):
        return None
    value = clamp_stop_temp(old)
    if value != old:
        log.warning("Old stop temperature %s C is outside the allowed range; using %s C", old, value)
    return value


def save_settings(settings: AppSettings) -> None:
    """Save settings to disk."""
    mkdir_for_user(CONFIG_DIR)
    settings_file = CONFIG_DIR / "settings.json"

    data = asdict(settings)
    atomic_write(settings_file, json.dumps(data, indent=2))


def load_profile(path: Path) -> TestProfile:
    """Load a test profile from a JSON file."""
    data = json.loads(path.read_text())
    return TestProfile(**data)


def save_profile(profile: TestProfile, path: Path) -> None:
    """Save a test profile to a JSON file."""
    mkdir_for_user(path.parent)
    atomic_write(path, json.dumps(asdict(profile), indent=2))


def save_co_profile(
    offsets: dict[int, int],
    path: Path,
    cpu_model: str = "",
    source: str = "manual",
) -> None:
    """Save a CO offset profile to a JSON file."""
    from datetime import datetime

    data = {
        "format": "corecycler-co-profile",
        "version": 1,
        "cpu_model": cpu_model,
        "created_at": datetime.now(UTC).isoformat(),
        "source": source,
        "offsets": {str(k): v for k, v in sorted(offsets.items())},
    }
    mkdir_for_user(path.parent)
    atomic_write(path, json.dumps(data, indent=2))


def load_co_profile(path: Path) -> dict[int, int]:
    """Load a CO offset profile from a JSON file.

    Returns {core_id: offset}. Ignores unknown fields for forward compatibility.
    """
    data = json.loads(path.read_text())
    raw = data.get("offsets", data)  # support bare {core: offset} dicts too
    return {int(k): int(v) for k, v in raw.items() if k.lstrip("-").isdigit()}
