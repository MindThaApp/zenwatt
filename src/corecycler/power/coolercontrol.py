"""Client for the CoolerControl service (case and CPU fans), over its local web interface.

CoolerControl is optional: every failure to use it is a ``FansUnavailable`` with a
state and a sentence for the user. ZenWatt never sees the CoolerControl password;
the user makes an access token there and pastes it here once.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import shutil
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from pathlib import Path
from urllib.parse import quote

from corecycler.config import paths, settings
from corecycler.power import service_state

HOST, PORT = "127.0.0.1", 11987
PAGE = f"http://{HOST}:{PORT}"  # the service's own page, with everything the desktop app has
TIMEOUT_S = 8.0
TOKEN_FILE = "coolercontrol-token"  # noqa: S105 (a file name)
DEFAULT_USER = "CCAdmin"
DEFAULT_PASSWORD = "coolAdmin"  # noqa: S105 (CoolerControl's documented initial password)
DEFAULT_TOKEN_LABEL = "ZenWatt"
SERVICE = "/usr/bin/coolercontrold"

AUTO, FIXED, CURVE, OTHER = "auto", "fixed", "curve", "other"
NOT_INSTALLED, NOT_RUNNING, NO_TOKEN, FAILED = "not installed", "not running", "no token", "failed"

CURVE_TEMPS = (40, 50, 60, 70, 80, 90)
DEFAULT_CURVE = {40: 30, 50: 40, 60: 55, 70: 75, 80: 100, 90: 100}
FULL_AT = 90  # every curve runs the fan at 100% here
MIN_SPEED = 20  # percent; a fan set lower may stop
PROFILE_PREFIX = "zenwatt-"

TESTED = (5, 2)  # the CoolerControl this was made with
UPDATE_COMMAND = "sudo apt update && sudo apt install --only-upgrade coolercontrold"


def update_command(*, desktop_app: bool | None = None) -> str:
    """Upgrade CoolerControl, including the desktop app only when it is installed."""
    if desktop_app is None:
        desktop_app = shutil.which("coolercontrol") is not None
    return f"{UPDATE_COMMAND} coolercontrol" if desktop_app else UPDATE_COMMAND


START_COMMAND = "sudo systemctl enable --now coolercontrold"
TEXT = {
    NOT_INSTALLED: "CoolerControl is not installed. It controls the case and CPU fans; "
    "the rest of ZenWatt works without it.",
    NOT_RUNNING: "CoolerControl is installed but its service is not running.",
    NO_TOKEN: "CoolerControl needs your permission once before ZenWatt can use the fans.",
}
REJECTED = "CoolerControl no longer accepts ZenWatt's access token. Make a new one."
NOT_ACCEPTED = "CoolerControl did not accept this token. Copy it again, or make a new one."
TOO_FEW_RIGHTS = "This access token has too few rights. Make one with write access in CoolerControl."
BAD_TOKEN = "This is not a CoolerControl token: a token has only plain letters, digits and signs, without spaces."
READ_ONLY = "This access token may only read. Make one with write access in CoolerControl."
SHOWN_ONLY = "This access token may only read, so the fans are only shown. Use Change token for one with write access."
SAFE_MODE = "CoolerControl changes nothing until its settings are repaired. Open CoolerControl to see what is wrong."
NO_FUNCTION = "CoolerControl has no default function for curves, so nothing was saved"
UNKNOWN = "CoolerControl sent an answer ZenWatt does not understand. Its version may not fit this ZenWatt"


class FansError(Exception):
    """CoolerControl refused or failed a request."""

    status = 0  # the HTTP status of the answer, if there was one
    unsure = False  # the service may have done what was asked, or part of it, all the same


class FansNotKept(FansError):
    """The setting was sent, and the fan runs on something else."""


class FansReadOnly(FansError):
    """The token may look but not change anything."""

    def __init__(self) -> None:
        super().__init__(READ_ONLY)


class FansLocked(FansError):
    """Nothing was sent: the service may not be changed now."""


class FansUnavailable(FansError):
    """The fans cannot be shown at all; ``state`` says what is missing."""

    def __init__(self, state: str, text: str = "") -> None:
        super().__init__(text or TEXT[state])
        self.state = state


@dataclass(frozen=True)
class Plan:
    """How a fan is driven. ``source`` is (device uid, temperature name) for a curve."""

    mode: str = AUTO
    speed: int = 50
    curve: dict[int, int] = field(default_factory=lambda: dict(DEFAULT_CURVE))
    source: tuple[str, str] | None = None
    other: str = ""  # name of a CoolerControl profile that is not this fan's own ZenWatt curve
    changed: bool = False  # it was, until something else made it one ZenWatt would refuse


@dataclass(frozen=True)
class Fan:
    device: str
    channel: str
    name: str
    device_name: str
    rpm: int | None
    duty: float | None
    lowest: int
    highest: int
    controllable: bool
    plan: Plan

    @property
    def key(self) -> tuple[str, str]:
        return self.device, self.channel

    @property
    def profile_uid(self) -> str:
        return f"{PROFILE_PREFIX}{self.device[:16]}-{self.channel}"


@dataclass(frozen=True)
class State:
    """What the service says about itself. A field that an older version does not have keeps its harmless value."""

    version: str = ""
    safe_mode: bool = False  # its settings files are broken: it changes nothing until they are repaired
    read_only: bool = False
    at_boot: bool = True  # it sets the fans again when the PC starts
    power_link: bool = False  # the power mode of Linux switches fan settings
    card_fans: tuple[str, ...] = ()  # graphics cards whose fan it drives, which is LACT's work here
    trouble: dict[tuple[str, str], str] = field(default_factory=dict)  # by fan: what is wrong with it

    @property
    def age(self) -> str:
        return service_state.compare(self.version, TESTED)

    @property
    def locked(self) -> str:
        """Why no fan can be changed now, or an empty string."""
        if self.safe_mode:
            return SAFE_MODE
        if self.age == service_state.OLDER:
            return (
                f"CoolerControl {self.version} is too old for ZenWatt, so the fans are only shown. "
                f"Update it to {TESTED[0]}.{TESTED[1]} or newer."
            )
        return SHOWN_ONLY if self.read_only else ""


@dataclass(frozen=True)
class Temp:
    device: str
    name: str
    label: str
    celsius: float | None
    cpu: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return self.device, self.name


def token_path() -> Path:
    return settings.CONFIG_DIR / TOKEN_FILE


def load_token() -> str:
    try:
        with paths.as_user():
            return token_path().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def save_token(token: str) -> None:
    """Keep the token where only this user can read it."""
    path = token_path()
    paths.hand_back_tree(path)
    with paths.as_user():  # under sudo it still belongs to the user who started ZenWatt
        path.parent.mkdir(parents=True, exist_ok=True)
        new = path.with_suffix(".new")
        new.unlink(missing_ok=True)  # never write into a file someone else made readable
        with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write(token + "\n")
        new.replace(path)


def _usable(token: str) -> bool:
    """Whether it can be sent at all: anything else breaks the request itself."""
    return bool(token) and token.isascii() and token.isprintable() and " " not in token


def lowest(fan: Fan) -> int:
    return max(MIN_SPEED, fan.lowest)


def problem(plan: Plan, fan: Fan) -> str:
    """Why *plan* would not be safe for *fan*, or an empty string."""
    if not fan.controllable:
        return f"{fan.name}: this fan cannot be controlled."
    if plan.mode == AUTO:
        return ""
    if plan.mode == FIXED:
        speeds = [plan.speed]
    elif plan.mode == CURVE:
        if not plan.curve:
            return f"{fan.name}: the curve has no points."
        if max(plan.curve) > FULL_AT:
            return f"{fan.name}: the curve has a point above {FULL_AT} °C."
        speeds = [speed for temp, speed in sorted(plan.curve.items()) if temp != FULL_AT]  # always 100% there
    else:
        return f"{fan.name}: choose how it should run."
    if any(speed < lowest(fan) for speed in speeds):
        return f"{fan.name}: the speed must be at least {lowest(fan)}%."
    if any(speed > fan.highest for speed in speeds):
        return f"{fan.name}: the speed must be at most {fan.highest}%."
    if speeds != sorted(speeds):
        return f"{fan.name}: the fan must not slow down as it gets hotter."
    if plan.mode == CURVE and plan.source is None:
        return f"{fan.name}: choose which temperature the curve follows."
    return ""


@contextlib.contextmanager
def _understood():
    """An answer that is not what was asked for becomes a plain error."""
    try:
        yield
    except (KeyError, TypeError, IndexError, AttributeError, ValueError):
        raise FansError(UNKNOWN) from None


class CoolerControl:
    def __init__(self, host: str = HOST, port: int | None = None) -> None:
        self.host, self.port = host, port or PORT
        self.token = load_token()
        self._refused = False  # wrong tokens make the service lock out everyone for a while
        self._read_only: bool | None = None  # what this token may do; None: not known yet
        self._said: dict[str, dict] = {}  # the last answers to _ask()
        self._wrong = ""  # the last new one it refused: never sent a second time

    def set_token(self, token: str) -> None:
        self.token, self._refused, self._read_only = token.strip(), False, None

    def connect(self, token: str) -> tuple[list[Fan], list[Temp], State]:
        """Read with a new token; one that does not work leaves the token in use as it was."""
        if not _usable(token.strip()):
            raise FansUnavailable(NO_TOKEN, BAD_TOKEN)
        if token.strip() == self._wrong:
            raise FansUnavailable(NO_TOKEN, NOT_ACCEPTED)
        before = self.token, self._refused, self._read_only
        self.set_token(token)
        try:
            return self.look()
        except BaseException as e:
            refused = self._refused
            self.token, self._refused, self._read_only = before
            if refused:
                self._wrong = token.strip()
                raise FansUnavailable(NO_TOKEN, NOT_ACCEPTED) from e
            raise

    def create_token(self, password: str = DEFAULT_PASSWORD, label: str = DEFAULT_TOKEN_LABEL) -> str:
        """Log in to CoolerControl with *password* and mint a write-access API token for ZenWatt."""
        if not password:
            raise FansUnavailable(NO_TOKEN, "Enter your CoolerControl password.")
        creds = base64.b64encode(f"{DEFAULT_USER}:{password}".encode()).decode("ascii")
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT_S)
        try:
            conn.request("POST", "/login", headers={"Authorization": f"Basic {creds}", "Accept": "application/json"})
            reply = conn.getresponse()
            status, raw = reply.status, reply.read()
            cookies = "; ".join(
                c.split(";", 1)[0].strip() for c in reply.headers.get_all("Set-Cookie", []) if c.strip()
            )
        except ConnectionRefusedError:
            raise FansUnavailable(NOT_RUNNING if self._installed() else NOT_INSTALLED) from None
        except (OSError, http.client.HTTPException) as e:
            raise FansUnavailable(FAILED, f"CoolerControl did not answer: {str(e) or type(e).__name__}") from e
        finally:
            conn.close()
        if status in (401, 403):
            raise FansUnavailable(NO_TOKEN, "CoolerControl rejected that password.")
        if status >= 300:
            raise FansError(_error_text(raw) or f"CoolerControl login failed with error {status}.")
        if not cookies:
            raise FansError("CoolerControl login succeeded but returned no session cookie.")

        payload = json.dumps({"label": label, "write_access": True, "expires_at": None})
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT_S)
        try:
            conn.request(
                "POST",
                "/tokens",
                body=payload,
                headers={"Cookie": cookies, "Content-Type": "application/json", "Accept": "application/json"},
            )
            reply = conn.getresponse()
            status, raw = reply.status, reply.read()
        except ConnectionRefusedError:
            raise FansUnavailable(NOT_RUNNING if self._installed() else NOT_INSTALLED) from None
        except (OSError, http.client.HTTPException) as e:
            raise FansUnavailable(FAILED, f"CoolerControl did not answer: {str(e) or type(e).__name__}") from e
        finally:
            conn.close()
        if status >= 300:
            raise FansError(_error_text(raw) or f"CoolerControl could not create an access token (error {status}).")
        try:
            token = json.loads(raw).get("token", "")
        except (ValueError, AttributeError):
            raise FansError(UNKNOWN) from None
        if not isinstance(token, str) or not _usable(token):
            raise FansError(UNKNOWN)
        return token

    def connect_with_password(self, password: str = DEFAULT_PASSWORD) -> tuple[str, list[Fan], list[Temp], State]:
        """Create a write-access token using *password* and immediately read fans with it."""
        token = self.create_token(password)
        return (token, *self.connect(token))

    # -- requests -------------------------------------------------------
    def request(self, method: str, path: str, body: dict | None = None, *, auth: bool = True):
        headers = {"Accept": "application/json"}
        if auth:
            if self._refused or not _usable(self.token):
                raise FansUnavailable(NO_TOKEN, REJECTED if self._refused else "")
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body), "application/json"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT_S)
        try:
            conn.request(method, path, body=data, headers=headers)
            reply = conn.getresponse()
            status, raw = reply.status, reply.read()
        except ConnectionRefusedError:
            raise FansUnavailable(NOT_RUNNING if self._installed() else NOT_INSTALLED) from None
        except (OSError, http.client.HTTPException) as e:
            error = FansUnavailable(FAILED, f"CoolerControl did not answer: {str(e) or type(e).__name__}")
            error.unsure = method != "GET"
            raise error from e
        finally:
            conn.close()
        if status == 401:
            self._refused = True
            raise FansUnavailable(NO_TOKEN, REJECTED)
        if status == 403:
            if method == "GET":
                raise FansUnavailable(NO_TOKEN, TOO_FEW_RIGHTS)
            self._read_only = True
            raise FansReadOnly
        if status >= 300:
            error = FansError(
                _error_text(raw)
                or f"CoolerControl answered with error {status} and gave no reason. "
                "Its log may say more (journalctl -u coolercontrold)"
            )
            error.status = status
            raise error
        try:
            return json.loads(raw) if raw.strip() else None
        except ValueError:
            error = FansError(UNKNOWN)
            error.unsure = method != "GET"
            raise error from None

    @staticmethod
    def _installed() -> bool:
        return os.path.exists(SERVICE) or shutil.which("coolercontrold") is not None

    # -- reading --------------------------------------------------------
    def read(self) -> tuple[list[Fan], list[Temp]]:
        """Every case and CPU fan, and every temperature a curve can follow."""
        return self.look()[:2]

    def look(self) -> tuple[list[Fan], list[Temp], State]:
        """The fans and temperatures, and how the service itself is doing."""
        if self._refused or not _usable(self.token):
            self.request("GET", "/handshake", auth=False)  # says when it is missing or stopped
            raise FansUnavailable(NO_TOKEN, REJECTED if self._refused else "")
        with _understood():
            devices = self.request("GET", "/devices")["devices"]
            # A device that just appeared has no values yet; the others still count.
            status = {
                d["uid"]: d["status_history"][-1]
                for d in self.request("GET", "/status")["devices"]
                if d.get("status_history")
            }
            profiles = {p["uid"]: p for p in self.request("GET", "/profiles")["profiles"]}
            fans, temps, curves, cards = [], [], {}, []
            for device in devices:
                now = status.get(device["uid"], {})
                temps += _temps(device, now)
                channels = {
                    name: info for name, info in device["info"].get("channels", {}).items() if info.get("speed_options")
                }
                if device["type"] == "GPU":  # graphics card fans belong to the Graphics card page
                    if channels and self._drives(device["uid"], channels):
                        cards.append(device["name"])
                elif channels:
                    held = {s["channel_name"]: s for s in self._settings(device["uid"])}
                    curves |= {(device["uid"], n): held.get(n, {}).get("profile_uid") for n in channels}
                    fans += [_fan(device, n, i, now, held.get(n, {}), profiles) for n, i in channels.items()]
            temps.sort(key=_order)
        fans.sort(key=lambda f: (not f.rpm, f.device_name, f.channel))
        return fans, temps, self._state(tuple(cards), curves)

    def _state(self, cards: tuple[str, ...], curves: dict[tuple[str, str], str | None]) -> State:
        return State(
            version=self._version(),
            safe_mode=self._safe_mode(),
            read_only=self._may_only_read(),
            at_boot=self._ask("/settings").get("apply_on_boot") is not False,
            power_link=bool(self._ask("/power-profiles").get("modes")),
            card_fans=cards,
            trouble=_trouble(self._ask("/devices/health"), curves),
        )

    def _version(self) -> str:
        details = self._ask("/health").get("details")
        version = details.get("version") if isinstance(details, dict) else None
        return version if isinstance(version, str) else ""

    def _safe_mode(self) -> bool:
        return self._ask("/handshake").get("safe_mode") is True

    def _check_lock(self) -> None:
        """Right before a change: the service can have locked since the page was read."""
        if text := State(version=self._version(), safe_mode=self._safe_mode()).locked:
            raise FansLocked(text.rstrip("."))

    def _ask(self, path: str) -> dict:
        """An answer the page can do without: older versions do not have all of them. When a version that has
        it fails for once, its last answer stands, so that no lock opens by accident."""
        try:
            reply = self.request("GET", path, auth=path != "/handshake")
        except FansUnavailable:
            raise
        except FansError as e:
            if e.status != HTTPStatus.NOT_FOUND:
                return self._said.get(path, {})
            reply = None
        self._said[path] = reply if isinstance(reply, dict) else {}
        return self._said[path]

    def _may_only_read(self) -> bool:
        """Known before the first change: this is the one thing to look at that asks for write access.
        Asked again while the answer is no, because the same token can get more rights."""
        if self._read_only is not False:
            try:
                self.request("GET", "/stress-test")
                self._read_only = False
            except FansUnavailable as e:
                if e.state != NO_TOKEN or self._refused:
                    raise
                self._read_only = True
            except FansError as e:
                if e.status == HTTPStatus.NOT_FOUND and self._read_only is None:
                    self._read_only = False  # not in this version; then a refused change tells
        return self._read_only is True

    @staticmethod
    def _settings_path(device: str) -> str:
        return f"/devices/{quote(device, safe='')}/settings"

    def _settings(self, device: str) -> list[dict]:
        return self.request("GET", self._settings_path(device))["settings"]

    def _drives(self, device: str, channels: dict) -> bool:
        """Whether the service holds a speed or curve for one of *channels*."""
        held = self._ask(self._settings_path(device)).get("settings") or []
        return any(s["channel_name"] in channels and not _is_auto(s) for s in held)

    # -- changing -------------------------------------------------------
    def apply(self, fan: Fan, plan: Plan) -> None:
        """Drive *fan* as *plan* says, then check that CoolerControl holds it."""
        if text := problem(plan, fan):
            raise FansError(text)
        self._check_lock()
        base = f"/devices/{quote(fan.device, safe='')}/settings/{quote(fan.channel, safe='')}"
        with _understood():
            if plan.mode == AUTO:
                self.request("PUT", f"{base}/reset")
                want = None
            elif plan.mode == FIXED:
                self.request("PUT", f"{base}/manual", {"speed_fixed": plan.speed})
                want = ("speed_fixed", plan.speed)
            else:  # a curve: problem() lets nothing else through
                self._use_curve(fan, plan, base)
                want = ("profile_uid", fan.profile_uid)
        try:
            with _understood():
                held = self._held(fan)
                kept = held.get(want[0]) == want[1] if want else _is_auto(held)
        except FansError as e:
            e.unsure = True  # it was sent; only the check failed
            raise
        if not kept:
            raise FansNotKept(f"CoolerControl did not keep the setting for {fan.name}")

    def _held(self, fan: Fan) -> dict:
        return next((s for s in self._settings(fan.device) if s["channel_name"] == fan.channel), {})

    def _use_curve(self, fan: Fan, plan: Plan, base: str) -> None:
        running = self._held(fan).get("profile_uid") == fan.profile_uid  # then saving it changes the fan
        saved = False
        try:
            self._save_profile(fan, plan)
            saved = True
            self.request("PUT", f"{base}/profile", {"profile_uid": fan.profile_uid})
        except FansError as e:
            e.unsure = running and (saved or e.unsure) or saved and e.unsure
            raise

    def _save_profile(self, fan: Fan, plan: Plan) -> None:
        device, temp = plan.source
        if "0" not in [f["uid"] for f in self.request("GET", "/functions")["functions"]]:
            raise FansError(NO_FUNCTION)  # with another one the fan could react much too slowly
        body = {
            "uid": fan.profile_uid,
            "name": f"ZenWatt {fan.name}"[:50],
            "p_type": "Graph",
            "function_uid": "0",
            "speed_profile": [[float(t), s] for t, s in sorted({**plan.curve, FULL_AT: 100}.items())],
            "temp_source": {"device_uid": device, "temp_name": temp},
        }
        known = {p["uid"] for p in self.request("GET", "/profiles")["profiles"]}
        self.request("PUT" if fan.profile_uid in known else "POST", "/profiles", body)

    def rename(self, fan: Fan, name: str) -> None:
        """Give the fan a name, also in CoolerControl; an empty one brings back the original."""
        path = f"/settings/devices/{quote(fan.device, safe='')}/channels/{quote(fan.channel, safe='')}/overrides"
        self._check_lock()
        self.request("PUT", path, {"label": name.strip()[:50] or None})


def _error_text(raw: bytes) -> str:
    try:
        return str(json.loads(raw)["error"])
    except (ValueError, KeyError, TypeError):
        return ""


def _trouble(health: dict, curves: dict[tuple[str, str], str | None]) -> dict[tuple[str, str], str]:
    """What the service noticed about each fan of *curves* (its profile, or None). Entries that
    are not understood are left out: this only adds to what the page shows."""

    def entries(name: str) -> list[dict]:
        found = health.get(name)
        return [e for e in found if isinstance(e, dict)] if isinstance(found, list) else []

    silent = {e.get("device_uid") for e in entries("unreachable")}
    blind = {(e.get("device_uid"), e.get("name")) for e in entries("failsafe") if e.get("kind") == "Channel"}
    bios = {
        (e.get("device_uid"), e.get("channel_name"))
        for e in entries("firmware_overrides")
        if e.get("verdict") == "firmware_override"
    }
    sources = entries("missing") + entries("stale_source")
    lost = {e.get("entity_uid") for e in sources if e.get("entity_type") == "Profile"}
    out = {}
    for fan, profile in curves.items():
        text = []
        if fan[0] in silent:
            text.append("Its controller does not answer, so the fan may keep its last speed whatever you set.")
        elif fan in blind:
            text.append("CoolerControl gets no readings of this fan, so the speed shown here is not real.")
        if fan in bios:
            text.append("The BIOS took this fan back, so it may not do what is set here.")
        if profile is not None and profile in lost:
            text.append("The temperature of its curve is lost. CoolerControl counts that as 100 °C, for safety.")
        if text:
            out[fan] = " ".join(text)
    return out


def _is_auto(held: dict) -> bool:
    # Profile "0" is CoolerControl's own "leave it alone" profile.
    return held.get("speed_fixed") is None and held.get("profile_uid") in (None, "0")


CPU_NAMES = ("tctl", "tdie", "package")  # what a processor's own whole-chip sensor is called, best first


def _rank(name: str) -> int:
    return next((i for i, part in enumerate(CPU_NAMES) if part in name.lower()), len(CPU_NAMES))


def _order(temp: Temp) -> tuple[bool, int]:
    """The processor's sensors first, and of those the one for the whole chip."""
    return not temp.cpu, _rank(f"{temp.name} {temp.label}")


def _temps(device: dict, now: dict) -> list[Temp]:
    values = {t["name"]: t["temp"] for t in now.get("temps", [])}
    cpu = device["type"] == "CPU"
    return [
        Temp(
            device["uid"],
            name,
            f"{device['name']}: {info.get('label') or name}",
            values.get(name),
            cpu or _rank(f"{name} {info.get('label')}") < len(CPU_NAMES),
        )
        for name, info in device["info"].get("temps", {}).items()
    ]


def _fan(device: dict, channel: str, info: dict, now: dict, held: dict, profiles: dict) -> Fan:
    live = next((c for c in now.get("channels", []) if c["name"] == channel), {})
    speed = info["speed_options"]
    label = info.get("label") or channel
    if label == channel and channel.startswith("fan") and channel[3:].isdigit():
        label = f"Fan {channel[3:]}"
    fan = Fan(
        device["uid"],
        channel,
        label,
        device["name"],
        live.get("rpm"),
        live.get("duty"),
        speed["min_duty"],
        speed["max_duty"],
        bool(speed["fixed_enabled"]),
        Plan(),
    )
    return replace(fan, plan=_plan(held, profiles, fan))


def _plan(held: dict, profiles: dict, fan: Fan) -> Plan:
    """What drives the fan now. Only a curve ZenWatt could have made is called one:
    the page has no way to show another truthfully."""
    if _is_auto(held):
        return Plan()
    if held.get("speed_fixed") is not None:
        return Plan(FIXED, speed=held["speed_fixed"])
    uid = held["profile_uid"]
    profile = profiles.get(uid, {})
    other = Plan(OTHER, other=profile.get("name") or uid)
    if uid != fan.profile_uid:
        return other
    if profile.get("p_type") != "Graph":
        return replace(other, changed=True)
    pairs, source = profile.get("speed_profile") or [], profile.get("temp_source")
    points = dict(pairs)
    default = profile.get("function_uid", "0") == "0"  # any other can make the fan react slowly
    if default and tuple(sorted(t for t, _ in pairs)) == CURVE_TEMPS and points[FULL_AT] == 100 and source:
        curve = {int(temp): speed for temp, speed in points.items()}
        plan = Plan(CURVE, curve=curve, source=(source["device_uid"], source["temp_name"]))
        if not problem(plan, fan):
            return plan
    return replace(other, changed=True)
