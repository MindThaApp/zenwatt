"""Per-session Fmax and power limits (TunerConfig.session_*), and the iGPU clock read.

Applied before a session starts so it tunes under the conditions the user
chose, then recorded with the session like the limits read at start.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from corecycler.power.igpu_clock import IgpuClock
    from corecycler.power.zensmu import ZenSmu
    from corecycler.tuner.config import TunerConfig


log = logging.getLogger(__name__)

POWER = ("stapm_w", "slow_w", "fast_w")
GROUPS = (("fmax_mhz",), POWER)


def wanted(cfg: TunerConfig) -> bool:
    return bool(cfg.session_fmax_mhz or cfg.session_power_w)


def ignored_igpu_note(cfg: TunerConfig) -> str:
    """A line for a CPU session saved with an iGPU clock ('' when none): the
    Auto-Tuner leaves the iGPU clock as it is in force."""
    if not cfg.session_igpu_mhz:
        return ""
    return (
        f"This session was saved with an iGPU clock of {cfg.session_igpu_mhz} MHz; it is ignored and the "
        "iGPU clock stays as it is (set it in the iGPU Tuning tab)."
    )


def apply_power_limits(watts: list[int], zen: ZenSmu) -> tuple[bool, list[str]]:
    """Write STAPM/Slow/Fast for a session. (ok, log lines)."""
    stapm, slow, fast = watts
    from corecycler.service import needs_password

    ok, msg = zen.set_limits(stapm, slow, fast, allow_extreme=needs_password(watts))
    if not ok and "firmware clamped" in msg:
        # Not above the board ceiling: zensmu reports the cap (and may roll back); safe to run.
        return True, [
            f"Session power limits {stapm}/{slow}/{fast} W capped by the board (actual limits logged next): {msg}"
        ]
    if not ok:
        return False, [f"Session power limits {stapm}/{slow}/{fast} W could not be set: {msg}"]
    return True, [f"Session power limits set to {stapm}/{slow}/{fast} W"]


def apply_session_limits(cfg: TunerConfig, zen: ZenSmu | None = None) -> tuple[bool, list[str]]:
    """Write the chosen limits. (ok, log lines); the first failure stops and
    is reported, because a session must not run under other conditions. The
    iGPU clock is not touched: the iGPU Tuning tab owns it."""
    if not wanted(cfg):
        return True, []
    from corecycler.power import zensmu as zs

    lines: list[str] = []
    zen = zen or zs.ZenSmu()
    if cfg.session_fmax_mhz:
        from corecycler.power import fmax_floor

        # The SMU alone (no Linux clock limit during tuning); the read-back
        # teaches the firmware floor.
        ok, msg, back = fmax_floor.write_fmax(zen, cfg.session_fmax_mhz)
        if not ok:
            return False, [f"Session Fmax {cfg.session_fmax_mhz} MHz could not be set: {msg}"]
        if back is not None and back > cfg.session_fmax_mhz + fmax_floor.SLACK_MHZ:
            lines.append(f"Session Fmax {cfg.session_fmax_mhz} MHz is below the firmware floor: runs at {back:g} MHz")
        else:
            lines.append(f"Session Fmax set to {cfg.session_fmax_mhz} MHz")
    if cfg.session_power_w:
        ok, more = apply_power_limits(cfg.session_power_w, zen)
        lines += more
        if not ok:
            return False, lines
    return True, lines


def read_igpu_cap(igpu: IgpuClock | None = None) -> int | None:
    """The iGPU maximum clock in force when it is capped (manual), else None."""
    from corecycler.power.igpu_clock import IgpuClock

    st = (igpu or IgpuClock()).read()
    if st is None or st.level != "manual":
        return None
    return st.od_max


def _number(v: object) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


class BootRecord:
    """A small file about what a session changed. It counts for this boot only:
    a restart resets what it is about."""

    NAME = ""

    def __init__(
        self,
        path: Path | None = None,
        *,
        boot: Callable[[], str] | None = None,
        asleep: Callable[[], float] | None = None,
    ) -> None:
        self._path = path
        self._boot = boot
        self._asleep = asleep

    @property
    def path(self) -> Path:
        from corecycler.power.power_writes import data_dir

        return self._path or data_dir() / self.NAME

    def _boot_id(self) -> str:
        from corecycler.power.power_writes import boot_id

        return (self._boot or boot_id)()

    def _slept(self, rec: dict) -> bool:
        """Whether the PC slept since the session's limits were last seen in force."""
        was = _number(rec.get("asleep"))
        return was is not None and self._asleep_s() > was + 1

    def _asleep_s(self) -> float:
        from corecycler.engine.execution import _suspended_seconds

        return (self._asleep or _suspended_seconds)()

    def load(self) -> dict | None:
        """The record of this boot, or None."""
        try:
            rec = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(rec, dict) or not isinstance(rec.get("before"), dict):
            return None
        return rec if rec.get("boot_id") == self._boot_id() else None

    def _save(self, rec: dict) -> None:
        from corecycler.config.paths import atomic_write, mkdir_for_user

        mkdir_for_user(self.path.parent)
        atomic_write(self.path, json.dumps(rec))

    def _try_save(self, rec: dict) -> bool:
        try:
            self._save(rec)
        except OSError as e:
            log.warning("%s not saved: %s", self.path.name, e)
            return False
        return True

    def drop(self) -> None:
        from corecycler.config.paths import rights_for

        try:
            with rights_for(self.path):
                self.path.unlink(missing_ok=True)
        except OSError as e:
            log.warning("could not remove %s: %s", self.path, e)


class LimitsBefore(BootRecord):
    """The Fmax and power limits from before a session set its own, kept in a
    file so they survive a crash. They count for this boot only: a restart
    resets every limit. They are put back only while the session's own values
    are still in force; a sleep, a profile or the user may have changed them."""

    def __init__(
        self,
        owner: str,
        path: Path | None = None,
        *,
        read: Callable[[], tuple[float | None, dict]] | None = None,
        boot: Callable[[], str] | None = None,
        zen: ZenSmu | None = None,
        asleep: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(path, boot=boot, asleep=asleep)
        self.owner = owner  # "cpu" or "igpu": whose session it is
        self.NAME = f"limits-before-{owner}.json"
        self._read = read
        self._zen = zen

    def load(self) -> dict | None:
        rec = super().load()
        if rec is not None and not isinstance(rec.get("session"), dict):
            rec.pop("session", None)  # damaged: the session's values are unknown
        return rec

    def _now(self) -> dict:
        from corecycler.tuner.retest import read_limits

        fmax, power = (self._read or read_limits)()
        return {"fmax_mhz": fmax, **{k: power.get(k) for k in POWER}}

    def remember(self, keys: Iterable[str], known: dict | None = None) -> None:
        """Call before the session writes these limits. What an earlier run of this
        boot recorded stays while that run's values are still in force. Changed
        since: the new ones are the user's own. A sleep resets them, so then the
        lower ones count. Not readable: unknown, and nothing goes back later.
        ``known``: given after a sleep, the values from before it for limits
        without a record. OSError when it cannot be saved."""
        rec = self.load() or {"boot_id": self._boot_id(), "before": {}}
        before, session, now = rec["before"], rec.get("session") or {}, self._now()
        slept, known, keys = self._slept(rec), known or {}, set(keys)
        for group in GROUPS:
            old = [k for k in group if k in before]
            if old and not _alike(group, session, now) and not _alike(old, before, now):
                sure = all(_same(k, session.get(k), now[k]) is not None for k in group)
                for k in old:
                    was, new = _number(before[k]), _number(now[k])
                    if not sure:
                        before[k] = None
                    elif not slept:
                        before[k] = new
                    elif was is not None and new is not None:
                        before[k] = min(was, new)
            before.update({k: known.get(k, now[k]) for k in group if k in keys and k not in before})
        rec["owner"] = self.owner
        rec.pop("session", None)
        self._save(rec)

    def in_force(self) -> None:
        """Call once the session's limits are written: they are told apart from later changes."""
        rec = self.load()
        if rec is None:
            return
        rec["session"], rec["asleep"] = self._now(), self._asleep_s()
        self._try_save(rec)

    def igpu_left(self, at_zero: bool | None) -> None:
        """Record whether the run left the iGPU at 0: only then may the limits go back.
        None: not at 0, but at a value the user chose since."""
        rec = self.load()
        if rec is not None:
            rec["igpu_at_zero"] = at_zero
            self._try_save(rec)

    def unchanged(self, chosen: Iterable[str], now: dict, *, after_sleep: bool = False) -> list[str]:
        """The session's own limits without those that somebody lowered since it set them.
        After a sleep that cannot be told from what sleep does: ``after_sleep`` counts it too."""
        rec = self.load()
        was = {} if rec is None or (self._slept(rec) and not after_sleep) else rec.get("session") or {}
        return [
            k
            for k in chosen
            if _same(k, was.get(k), now.get(k)) is not False or _number(now.get(k)) > _number(was.get(k))
        ]

    def left(self) -> tuple[str, bool]:
        """(the earlier values of what a session left set, whether some of it cannot be checked). Reads only."""
        rec = self.load()
        if rec is None:
            return "", False
        before, session, now = rec["before"], rec.get("session") or {}, self._now()
        can, unsure = {}, False
        for group in GROUPS:
            what = _standing(group, before, session, now)
            unsure = unsure or what == UNSURE
            if what == OURS:
                can.update({k: before[k] for k in group})
        return limits_text(can), unsure

    def text(self) -> str:
        """The recorded values in words, '' without a record."""
        rec = self.load()
        return limits_text(rec["before"]) if rec else ""

    def put_back(self, *, ask: bool = True) -> tuple[bool, list[str]]:
        """(ok, log lines). Not ok: something of the session's is still in force, and
        the lines say what. ``ask`` False: write nothing that needs a password."""
        rec = self.load()
        if rec is None:
            return True, []
        before, session, now = rec["before"], rec.get("session") or {}, self._now()
        lines: list[str] = []
        ok = True
        for group in GROUPS:
            if not any(k in before for k in group):
                continue
            power = group is POWER
            what = "power limits" if power else "Fmax"
            want = {k: _number(before.get(k)) for k in group}
            standing = _standing(group, before, session, now)
            if standing == BACK:
                continue
            if standing == CHANGED:
                lines.append(
                    f"{'The power limits were' if power else 'Fmax was'} changed since the session, by hand or "
                    "by sleep, so "
                    f"{'they stay as they are' if power else 'it stays as it is'}."
                )
                continue
            if standing == UNSURE:
                ok = False
                lines.append(
                    f"The session's {what} may still be set: {'they' if power else 'it'} could not be read, so "
                    f"nothing was changed. Sleep or a restart resets {'them' if power else 'it'}."
                )
                continue
            if standing == NO_VALUE:
                lines.append(
                    f"The session's {what} may still be set: the earlier value could not be read. "
                    f"Sleep or a restart resets {'them' if power else 'it'}."
                )
                continue
            done, msg = self._write(want, ask)  # type: ignore[arg-type]
            if done:
                lines.append(f"Back to the values from before the session: {limits_text(want)}")
            else:
                ok = False
                lines.append(
                    f"The session's {what} may still be set: {limits_text(want)} could not be put back ({msg}). "
                    f"Sleep or a restart resets {'them' if power else 'it'}."
                )
        if ok:
            self.drop()
        return ok, lines

    def _write(self, want: dict[str, float], ask: bool) -> tuple[bool, str]:
        from corecycler.power import zensmu as zs
        from corecycler.service import needs_password, write_watts

        zen = self._zen or zs.ZenSmu()
        try:
            if "fmax_mhz" in want:
                return zen.run_write(zs.pbo_set_args({"fmax": round(want["fmax_mhz"])}))
            if not ask and needs_password(want.values()):
                return False, "limits over 100 W need the administrator password"
            return write_watts(zen, {k.removesuffix("_w"): round(v) for k, v in want.items()})
        except Exception as e:
            return False, str(e)


def reapply_recorded(
    limits: dict,
    before: LimitsBefore,
    reapply: Callable[[dict], tuple[bool, list[str]]],
    known: dict | None = None,
) -> tuple[bool, list[str]]:
    """Set a session's recorded limits again, with what is in force now kept for afterwards."""
    try:
        before.remember(limits, known)
    except OSError as e:
        return False, [f"The limits in force now could not be recorded: {e}"]
    try:
        return reapply(limits)
    finally:
        before.in_force()


def chosen_limits(cfg) -> list[str]:
    """The limits a session sets itself."""
    return (["fmax_mhz"] if cfg.session_fmax_mhz else []) + (list(POWER) if cfg.session_power_w else [])


def lowered(limits: dict, chosen: Iterable[str], now: dict) -> tuple[list[str], list[str]]:
    """(recorded limits that are lower now, in words; names of those that cannot be read).
    Without the ones the session itself chose: the others are the user's own."""
    lower, unknown = [], []
    for key, label in (("fmax_mhz", "Fmax"), ("stapm_w", "STAPM"), ("slow_w", "Slow"), ("fast_w", "Fast")):
        want, have = _number(limits.get(key)), _number(now.get(key))
        if want is None or key in chosen:
            continue
        if have is None:
            unknown.append(label)
        elif have < want and not _same(key, want, have):
            unit = "MHz" if key == "fmax_mhz" else "W"
            lower.append(f"{label} {have:.0f} {unit} instead of {want:.0f}")
    return lower, unknown


def not_raised(lower: list[str], unknown: list[str]) -> str:
    """Why a session waits: its limits would replace ones that are lower now, or unreadable. '' when neither."""
    if lower and not unknown:
        return (
            f"Limits are lower now than when this session started: {', '.join(lower)}. A restart or sleep can do that "
            "too. ZenWatt does not raise them by itself, so the session waits. Resume in the window asks "
            "what to do. Without the window, set the earlier limits yourself, then resume."
        )
    if unknown:
        return (
            f"{', '.join(unknown)} cannot be read now, so no limit was changed and the session waits. "
            "Press Resume to try again."
        )
    return ""


def _same(key: str, a: object, b: object) -> bool | None:
    """Whether two readings are one setting; None when one is missing."""
    x, y = _number(a), _number(b)
    return None if x is None or y is None else abs(x - y) <= (15 if key == "fmax_mhz" else 1)


def _alike(keys: Iterable[str], a: dict, b: dict) -> bool:
    """Every one of these limits is known in both, and the same."""
    return all(_same(k, a.get(k), b.get(k)) for k in keys)


BACK, CHANGED, NO_VALUE, UNSURE, OURS, UNTOUCHED = "back", "changed", "no value", "unsure", "ours", "untouched"


def _standing(group: tuple[str, ...], before: dict, session: dict, now: dict) -> str:
    """What became of a session's limits. Only OURS may be written back: the
    session's own values, known to be in force still."""
    if not any(k in before for k in group):
        return UNTOUCHED
    if _alike(group, before, now):
        return BACK
    same = [_same(k, session.get(k), now[k]) for k in group]
    if False in same:
        return CHANGED
    if any(_number(before.get(k)) is None for k in group):
        return NO_VALUE
    return UNSURE if None in same else OURS


def limits_text(limits: dict) -> str:
    parts = []
    if "fmax_mhz" in limits:
        v = _number(limits["fmax_mhz"])
        parts.append("Fmax unknown" if v is None else f"Fmax {v:.0f} MHz")
    if any(k in limits for k in POWER):
        shown = ["?" if (v := _number(limits.get(k))) is None else f"{v:.0f}" for k in POWER]
        parts.append(f"STAPM/Slow/Fast {'/'.join(shown)} W")
    return ", ".join(parts)
