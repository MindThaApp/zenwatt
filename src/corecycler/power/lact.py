"""Client for the LACT daemon (GPU control), over its local JSON socket.

LACT is optional: every failure to reach it is a ``LactUnavailable`` with a
sentence for the user. Settings go through ``get_gpu_config``/``set_gpu_config``
as LACT's API document asks: read the whole config, change the named keys, send
it back. LACT reverts a change by itself unless ``confirm`` follows in time.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import socket
from dataclasses import dataclass

from corecycler.power import service_state

SOCKET_PATH = "/run/lactd.sock"
READ_TIMEOUT_S = 5.0
APPLY_TIMEOUT_S = 20.0
# lact-schema's default_fan_curve(), shown when the GPU has no curve yet.
DEFAULT_CURVE = {40: 0.3, 50: 0.35, 60: 0.5, 70: 0.75, 80: 1.0}

TEMPERATURES = {"edge": "GPU temperature", "junction": "Hotspot", "mem": "Memory temperature"}

FAN_AUTO, FAN_STATIC, FAN_CURVE = "auto", "static", "curve"

PAGE = "https://github.com/ilya-zlobintsev/LACT"
NOT_INSTALLED = (
    "LACT is not installed. It controls the graphics card; the rest of ZenWatt works without it.\n"
    f"On Ubuntu 24.04, Ubuntu 26.04 and Debian 13 ZenWatt's installer can add it. Its own page: {PAGE}"
)
NOT_RUNNING = "LACT is installed but its service is not running."
START_COMMAND = "sudo systemctl enable --now lactd"
TESTED = (0, 10)  # the LACT this was made with
NOT_KNOWN = "Failed to deserialize"  # how LACT answers a question its version does not have
WAITING = "LACT waits for an answer in its own window. Answer there, then try again"
SWITCHES = (
    "LACT switches its profiles by itself, so the settings are locked here: they could land in the wrong profile. "
    "Switch that off in LACT to change them here."
)
NOT_ALLOWED = (
    "Your user may not use the LACT service. Set daemon.admin_user to your user name in /etc/lact/config.yaml, "
    "then restart the lactd service."
)


class LactError(Exception):
    """LACT answered with an error."""


class LactLocked(LactError):
    """Nothing was sent: LACT's settings may not be changed now. ``state`` says why."""

    def __init__(self, state: State) -> None:
        super().__init__(state.locked.rstrip("."))
        self.state = state


class LactUnavailable(LactError):
    """LACT cannot be reached; the text says why, and ``command`` fixes it when there is one."""

    def __init__(self, text: str, command: str = "") -> None:
        super().__init__(text)
        self.command = command


@dataclass(frozen=True)
class State:
    """What the service says about itself. A field that an older version does not have keeps its harmless value."""

    version: str = ""
    overclocking: bool = True  # False: the AMD driver was started without support for it
    profile: str = ""  # LACT's own active profile; empty for its default one
    switches: bool = False  # LACT changes profiles by itself

    @property
    def age(self) -> str:
        return service_state.compare(self.version, TESTED)

    @property
    def locked(self) -> str:
        """Why no card can be changed now, or an empty string."""
        if self.age == service_state.OLDER:
            return (
                f"LACT {self.version} is too old for ZenWatt, so its settings are only shown. "
                f"Get {TESTED[0]}.{TESTED[1]} or newer from its own page: {PAGE}"
            )
        return SWITCHES if self.switches else ""


@dataclass(frozen=True)
class Setting:
    """One number the GPU accepts: its range, what is in force, and whether LACT holds a value for it."""

    key: str
    minimum: int
    maximum: int
    value: int
    is_set: bool


def card_label(device: dict) -> str:
    """Name of a card with what tells it from the others: ``RX 9070 (separate card, 05:00.0)``."""
    kind = {"Dedicated": "separate card", "Integrated": "built into the processor"}.get(device.get("device_type"))
    slot = re.search(r"[0-9a-f]{4}:([0-9a-f]{2}:[0-9a-f]{2}\.[0-7])$", device["id"], re.IGNORECASE)
    more = ", ".join(x for x in (kind, slot and slot[1]) if x)
    return (device.get("name") or device["id"]) + (f" ({more})" if more else "")


class LactClient:
    def __init__(self, path: str = SOCKET_PATH) -> None:
        self.path = path
        self._said: dict[str, dict] = {}  # the last answers to _ask()

    def request(self, command: str, /, timeout: float = READ_TIMEOUT_S, **args):
        message: dict = {"command": command}
        if args:
            message["args"] = args
        raw = b""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                sock.connect(self.path)
                sock.sendall(json.dumps(message).encode() + b"\n")
                while not raw.endswith(b"\n"):
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    raw += chunk
        except (FileNotFoundError, ConnectionRefusedError):
            if shutil.which("lact"):
                raise LactUnavailable(NOT_RUNNING, START_COMMAND) from None
            raise LactUnavailable(NOT_INSTALLED, service_state.install_command("card")) from None
        except PermissionError:
            raise LactUnavailable(NOT_ALLOWED) from None
        except OSError as e:
            raise LactUnavailable(f"The LACT service did not answer: {e}. ZenWatt keeps trying.") from e
        if not raw:
            raise LactUnavailable("The LACT service stopped before it answered. ZenWatt keeps trying.")
        try:
            reply = json.loads(raw)
            status, data = reply["status"], reply.get("data")
        except (ValueError, KeyError, TypeError, AttributeError):
            text = "LACT sent an answer ZenWatt does not understand. Its version may not fit this ZenWatt"
            raise LactError(text) from None
        if status != "ok":
            raise LactError(_error_text(data))
        return data

    def devices(self) -> list[dict]:
        """Every GPU LACT manages, dedicated cards first."""
        return sorted(self.request("list_devices") or [], key=lambda d: d.get("device_type") != "Dedicated")

    def state(self) -> State:
        system, profiles = self._ask("system_info"), self._ask("list_profiles", include_state=False)
        version, profile = system.get("version"), profiles.get("current_profile")
        return State(
            version=version if isinstance(version, str) else "",
            overclocking=system.get("amdgpu_overdrive_enabled") is not False,
            profile=profile if isinstance(profile, str) else "",
            switches=profiles.get("auto_switch") is True,
        )

    def _ask(self, command: str, **args) -> dict:
        """An answer the page can do without: older versions do not have all of them. When a version that has
        it fails for once, its last answer stands, so that no lock opens by accident."""
        try:
            data = self.request(command, **args)
        except LactUnavailable:
            raise
        except LactError as e:
            if not str(e).startswith(NOT_KNOWN):
                return self._said.get(command, {})
            data = None
        self._said[command] = data if isinstance(data, dict) else {}
        return self._said[command]

    def read(self, gpu: str) -> dict:
        """Live values, limits and LACT's saved settings of one GPU."""
        try:
            clocks = self.request("device_clocks_info", id=gpu) or {}
        except LactUnavailable:
            raise
        except LactError:  # no clock table on this GPU
            clocks = {}
        return {
            "stats": self.request("device_stats", id=gpu) or {},
            "clocks": clocks,
            "config": self.request("get_gpu_config", id=gpu) or {},
        }

    def apply(self, gpu: str, changes: dict) -> int:
        """Send *changes* on top of the current config; returns the seconds left to confirm."""
        state = self.state()
        if state.locked:  # it can have changed since the page was read
            raise LactLocked(state)
        config = merge(self.request("get_gpu_config", id=gpu) or {}, changes)
        return int(self.request("set_gpu_config", timeout=APPLY_TIMEOUT_S, id=gpu, config=config) or 0)

    def confirm(self, keep: bool) -> None:
        self.request("confirm_pending_config", timeout=APPLY_TIMEOUT_S, command="confirm" if keep else "revert")


def _error_text(data) -> str:
    parts = []
    while isinstance(data, dict):
        if data.get("description"):
            parts.append(str(data["description"]))
        data = data.get("source")
    if isinstance(data, str):
        parts.append(data)
    if any("unconfirmed configuration change pending" in part for part in parts):
        return WAITING
    return ": ".join(parts) or "LACT refused this and gave no reason. Its log may say more (journalctl -u lactd)"


def merge(config: dict, changes: dict) -> dict:
    """*config* with *changes* applied; everything not named stays. None removes a value (GPU default)."""
    out = copy.deepcopy(config)
    out.setdefault("fan_control_enabled", False)
    for key, value in changes.items():
        if key == "core_offset":
            offsets = dict(out.get("gpu_clock_offsets") or {})
            offsets.pop("0", None)
            if value is not None:
                offsets["0"] = value
            out["gpu_clock_offsets"] = offsets
        elif key == "fan":
            out["fan_control_enabled"] = value["mode"] != FAN_AUTO
            if value["mode"] != FAN_AUTO:
                settings = dict(out.get("fan_control_settings") or {})
                settings["mode"] = value["mode"]
                if value["mode"] == FAN_STATIC:
                    settings["static_speed"] = value["speed"]
                else:
                    settings["curve"] = {str(t): s for t, s in sorted(value["curve"].items())}
                out["fan_control_settings"] = settings
        elif value is None:
            out.pop(key, None)
        else:
            out[key] = value
    return out


def _span(entry) -> tuple[int, int] | None:
    if not isinstance(entry, dict) or entry.get("min") is None or entry.get("max") is None:
        return None
    return int(entry["min"]), int(entry["max"])


def settings(data: dict) -> dict[str, Setting]:
    """The numbers this GPU lets LACT change. A GPU that does not report a range does not get the setting."""
    config, out = data["config"], {}

    def add(key: str, span, live, held) -> None:
        if span is not None and span[0] < span[1] and (held is not None or live is not None):
            out[key] = Setting(key, *span, round(live if held is None else held), held is not None)

    power = data["stats"].get("power") or {}
    add(
        "power_cap",
        _span({"min": power.get("cap_min"), "max": power.get("cap_max")}),
        power.get("cap_current"),
        config.get("power_cap"),
    )
    table = data["clocks"].get("table") or {}
    value = table.get("value") if table.get("type") == "amd" else None
    amd = (value or {}).get("data")
    if isinstance(amd, dict):
        ranges = amd.get("od_range") or {}
        add(
            "voltage_offset",
            _span(ranges.get("voltage_offset")),
            amd.get("voltage_offset"),
            config.get("voltage_offset"),
        )
        offsets = config.get("gpu_clock_offsets") or {}
        add("core_offset", _span(ranges.get("sclk_offset")), amd.get("sclk_offset"), offsets.get("0"))
        memory = (amd.get("current_mclk_range") or {}).get("max")
        add("max_memory_clock", _span(ranges.get("mclk")), memory, config.get("max_memory_clock"))
    return out


def _follows(fan: dict, held: dict) -> str:
    """Which temperature the card's fan curve follows."""
    if fan.get("temperature_range"):  # the curve runs in the card's firmware, which takes no sensor
        return "The card itself chooses which of its temperatures this curve follows."
    sensor = held.get("temperature_key") or "edge"
    return f"The curve follows: {TEMPERATURES.get(sensor, sensor)}"


def fan_state(data: dict) -> dict | None:
    """Fan mode, fixed speed and curve in percent, with the lowest speed allowed, and what the curve follows;
    None without a controllable fan."""
    fan = data["stats"].get("fan") or {}
    if not fan.get("pwm_max"):
        return None
    config = data["config"]
    held = config.get("fan_control_settings") or {}
    mode = held.get("mode", FAN_CURVE) if config.get("fan_control_enabled") else FAN_AUTO
    curve = {int(t): float(s) for t, s in (held.get("curve") or DEFAULT_CURVE).items()}
    speed = held.get("static_speed")
    return {
        "mode": mode,
        "speed": round(100 * (0.5 if speed is None else speed)),
        "curve": {t: round(100 * s) for t, s in sorted(curve.items())},
        "follows": _follows(fan, held),
        "minimum": -(-100 * int(fan.get("pwm_min") or 0) // int(fan["pwm_max"])),
    }


def readings(stats: dict) -> list[tuple[str, str]]:
    """Live values as (name, text); values the GPU does not report are left out."""
    out: list[tuple[str, str]] = []

    def add(name: str, value, unit: str, digits: int = 0) -> None:
        if isinstance(value, (int, float)):
            out.append((name, f"{value:.{digits}f} {unit}"))

    temps = stats.get("temps") or {}
    for key, name in TEMPERATURES.items():
        add(name, (temps.get(key) or {}).get("current"), "°C")
    power, clocks = stats.get("power") or {}, stats.get("clockspeed") or {}
    draw = power.get("average")
    add("Power", power.get("current") if draw is None else draw, "W")
    add("Load", stats.get("busy_percent"), "%")
    add("Core clock", clocks.get("gpu_clockspeed"), "MHz")
    add("Memory clock", clocks.get("vram_clockspeed"), "MHz")
    add("Voltage", (stats.get("voltage") or {}).get("gpu"), "mV")
    vram = stats.get("vram") or {}
    if vram.get("total") and vram.get("used") is not None:
        out.append(("VRAM", f"{vram['used'] / 2**30:.1f} of {vram['total'] / 2**30:.1f} GB"))
    add("Fan", (stats.get("fan") or {}).get("speed_current"), "RPM")
    return out
