"""The Curve Optimizer values from before a tuning run, kept in a file so they
survive a crash of ZenWatt, with the values the run wrote.

While the hardware still shows the run's values, the run ended without cleaning
up and a value that was never proven may be in force. A restart resets them,
most kinds of sleep too, and a value somebody else set is theirs: then there is
nothing to put back."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, NamedTuple

from corecycler.tuner.session_limits import BootRecord

if TYPE_CHECKING:
    from collections.abc import Iterable

log = logging.getLogger(__name__)


class Leftover(NamedTuple):
    session_id: int
    live: dict[int, int]  # cores that still hold the run's value; empty: they cannot be read
    before: dict[int, int | None]  # what those cores had; None: could not be read then


def _ints(values: object) -> dict[int, int | None]:
    if not isinstance(values, dict):
        return {}
    return {int(k): v if type(v) is int else None for k, v in values.items() if str(k).isdigit()}


class CoresBefore(BootRecord):
    NAME = "cores-before-session.json"

    def _read(self, smu, cores: Iterable[int]) -> dict[int, int | None]:
        cores = sorted(cores)
        try:
            return _ints(smu.get_co_offsets(cores))
        except Exception as e:
            log.warning("core values not read: %s", e)
            return dict.fromkeys(cores)

    @staticmethod
    def _finished(rec: dict) -> set[int]:
        """Cores a finished run left set on purpose, under limits that sleep resets."""
        cores = rec.get("finished")
        return {c for c in cores if type(c) is int} if isinstance(cores, list) else set()

    @classmethod
    def _wrote(cls, rec: dict, all_cores: bool = False) -> dict[int, list[int]]:
        """What each core may hold from the run: its last value, and the one
        before while it is not known whether the last write arrived. Without
        ``all_cores`` not those that a finished run left set on purpose."""
        out = {}
        finished = set() if all_cores else cls._finished(rec)
        for core, values in (rec.get("wrote") if isinstance(rec.get("wrote"), dict) else {}).items():
            if str(core).isdigit() and isinstance(values, list) and int(core) not in finished:
                out[int(core)] = [v for v in values if type(v) is int]
        return out

    def begin(self, session_id: int, smu, cores: Iterable[int]) -> None:
        """Call before a run's first write. What an unfinished run of this boot
        recorded stays for each core that still holds its value. OSError when it cannot be saved."""
        rec = self.load() or {"boot_id": self._boot_id(), "before": {}}
        slept, cores = self._slept(rec), set(cores)
        self.settle(smu)
        # After a sleep the limits are gone that made a finished run's values proven.
        wrote = self._wrote(rec, all_cores=slept)
        every = self._wrote(rec, all_cores=True)
        finished = {} if slept else {c: every[c] for c in self._finished(rec) & every.keys() - cores}
        before = {c: v for c, v in _ints(rec["before"]).items() if c in wrote or c in finished}
        live = self._read(smu, wrote) if wrote else {}
        for core, held in list(wrote.items()):
            now = live.get(core)
            if now is not None and (now not in held or (slept and now == 0)):  # set by somebody else, or by sleep
                before.pop(core, None)
                del wrote[core]
        new = self._read(smu, missing) if (missing := [c for c in cores if c not in before]) else {}
        before.update(new)
        wrote.update({c: [] if v is None else [v] for c, v in new.items()})
        self._save(
            {
                "boot_id": rec["boot_id"],
                "asleep": self._asleep_s(),
                "pid": os.getpid(),
                "session": session_id,
                "before": before,
                "wrote": {**finished, **wrote},
                "finished": sorted(finished),
            }
        )

    def earlier(self, values: dict[int, int]) -> dict[int, int]:
        """For each core whose value is only what an unfinished run left: the value from before that run."""
        rec = self.load()
        if rec is None:
            return {}
        slept, before = self._slept(rec), _ints(rec["before"])
        wrote = self._wrote(rec, all_cores=slept)
        return {
            c: _target(before.get(c))
            for c, v in values.items()
            if v in wrote.get(c, []) and v != _target(before.get(c)) and not (slept and v == 0)
        }

    def writing(self, core: int, value: int, now: int | None) -> None:
        """Call before each write. ``now``: what the core is known to hold."""
        rec = self.load()
        if rec is None:
            return
        wrote = self._wrote(rec, all_cores=True)
        wrote[core] = list(dict.fromkeys([*(wrote.get(core, []) if now is None else [now]), value]))
        self._try_save({**rec, "wrote": wrote, "finished": sorted(self._finished(rec) - {core})})

    def woke(self) -> None:
        """The run noticed a sleep and sets its values again."""
        rec = self.load()
        if rec is not None:
            self._try_save({**rec, "asleep": self._asleep_s(), "finished": []})  # their limits are gone

    def end(self, cores: Iterable[int], *, keep: bool = False) -> None:
        """These cores are where they are meant to be. ``keep``: only until the
        PC sleeps, because their values were proven under limits that sleep resets."""
        rec = self.load()
        if rec is None:
            return
        cores, was, finished = set(cores), _ints(rec["before"]), self._finished(rec)
        every = self._wrote(rec, all_cores=True)
        # What an earlier run left on other cores.
        wrote = {
            c: held for c, held in every.items() if c not in cores and any(v != _target(was.get(c)) for v in held)
        }
        if keep:
            wrote.update({c: held for c, held in every.items() if c in cores})
            finished |= cores
        else:
            finished -= cores
        if wrote:
            before = {c: v for c, v in was.items() if c in wrote}
            self._try_save({**rec, "wrote": wrote, "before": before, "finished": sorted(finished & wrote.keys())})
        else:
            self.drop()

    def slept(self) -> bool:
        """There is a record from before the PC slept."""
        rec = self.load()
        return rec is not None and self._slept(rec)

    def settle(self, smu) -> dict[int, int]:
        """After a sleep: the driver forgets what an unfinished run wrote, so it
        is never sent again. Writes no hardware. Returns the values those cores
        must get: not every kind of sleep resets them, so also a 0 has to be
        written. The record stays until the caller has done that and drops it.
        Hold the tuner lock: a run that is going on notices the sleep itself."""
        rec = self.load()
        if rec is None or not self._slept(rec):
            return {}
        recorded, before = smu.recorded_co() or {}, _ints(rec["before"])
        todo = {}
        for core, held in self._wrote(rec, all_cores=True).items():
            target = _target(before.get(core))
            if any(v != target for v in held) and recorded.get(core, 0) in (*held, target):
                todo[core] = target
        if any(recorded.get(c, 0) != v for c, v in todo.items()):
            smu.remember_co({**recorded, **todo})
        if not todo:
            self.drop()
        return todo

    def in_force(self) -> bool:
        """Values of an unfinished run may still be on some core."""
        rec = self.load()
        return rec is not None and not self._slept(rec) and bool(self._wrote(rec))

    def ours(self) -> bool:
        """The record belongs to a run of this very process."""
        rec = self.load()
        return rec is not None and rec.get("pid") == os.getpid()

    def unclear(self, smu) -> bool:
        """An unfinished run left a record, and nothing can tell whether its values are still set."""
        rec = self.load()
        if rec is None or not self._wrote(rec):
            return False
        return smu is None or (self._slept(rec) and smu.trust_writes is True)

    def find(self, smu) -> Leftover | None:
        """The values a run left in force, or None. Reads only. Each core counts
        for itself: one that somebody changed since is theirs. After a sleep
        only a real read-back can tell: trust mode shows what was last written."""
        rec = self.load()
        if rec is None or smu is None:
            return None
        slept = self._slept(rec)
        if slept and smu.trust_writes is True:
            return None
        wrote = {c: held for c, held in self._wrote(rec).items() if held}  # empty: never known, never written
        live = self._read(smu, wrote) if wrote else {}
        before = _ints(rec["before"])
        session = rec.get("session")
        session = session if type(session) is int else 0
        if any(live.get(c) is None for c in wrote):
            return Leftover(session, {}, before)
        held = {
            c: v
            for c, v in live.items()
            if v is not None
            and c in before
            and v in wrote[c]
            and v != _target(before[c])
            and not (slept and v == 0)  # what sleep leaves
        }
        return Leftover(session, held, {c: before[c] for c in held}) if held else None

    def put_back(self, smu, found: Leftover) -> list[int]:
        """Write the earlier values; the cores that failed. ``found`` is from :meth:`find`, just now."""
        failed = []
        for core in sorted(found.live):
            value = _target(found.before[core])
            self.writing(core, value, found.live[core])
            try:
                ok = smu.set_co_offset(core, value)
            except Exception as e:
                log.warning("core %d not put back: %s", core, e)
                ok = False
            if not ok:
                failed.append(core)
        if not failed:
            self.drop()
        return failed


def _target(before: int | None) -> int:
    return 0 if before is None else before  # stock is always safe


def values_text(values: dict[int, int | None]) -> str:
    """``core 1 at -30, cores 0, 2, 3 at -7``."""
    groups: dict[int | None, list[int]] = {}
    for core, value in sorted(values.items()):
        groups.setdefault(value, []).append(core)
    return ", ".join(
        f"core{'s' if len(cores) > 1 else ''} {', '.join(map(str, cores))} "
        + ("unknown (stock, 0, is used)" if value is None else f"at {value}")
        for value, cores in sorted(groups.items(), key=lambda g: _target(g[0]))
    )
