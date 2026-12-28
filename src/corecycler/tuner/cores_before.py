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

    def _live(self, smu, wrote: Iterable[int]) -> dict[int, int | None]:
        """What the recorded cores hold now. In trust mode without the file of
        written values (a full disk) that is unknown, not 0; so is a core that
        ZenWatt did not write since something else set them all."""
        if getattr(smu, "trust_writes", False) is True:
            noted = smu.recorded_co()
            if noted is None or smu.co_unknown() is True:
                return {c: (noted or {}).get(c) for c in wrote}
        return self._read(smu, wrote) if wrote else {}

    def now(self, smu, cores: Iterable[int]) -> dict[int, int | None]:
        """What these cores hold; None: not known."""
        return self._live(smu, list(cores))

    def begin(self, session_id: int, smu, cores: Iterable[int]) -> dict[int, int]:
        """Call before a run's first write. What an unfinished run of this boot
        recorded stays for each core that still holds its value. Returns values
        that other cores must get after a sleep: write them, then :meth:`forget`
        those cores. OSError when it cannot be saved."""
        self.clear_settled(smu)
        rec = self.load() or {"boot_id": self._boot_id(), "before": {}}
        slept, cores, was = self._slept(rec), set(cores), self._was(rec)
        todo = {c: v for c, v in self.settle(smu).items() if c not in cores}
        # After a sleep the limits are gone that made a finished run's values proven.
        wrote = self._wrote(rec, all_cores=slept)
        every = self._wrote(rec, all_cores=True)
        finished = {} if slept else {c: every[c] for c in self._finished(rec) & every.keys() - cores}
        before = {c: v for c, v in was.items() if c in wrote or c in finished}
        live = self._live(smu, wrote)
        for core, held in list(wrote.items()):
            now = live.get(core)
            if core in todo and now and now not in held and getattr(smu, "trust_writes", False) is not True:
                del todo[core]  # set by another program since the sleep
            # Set by somebody else, or by sleep.
            if core not in todo and now is not None and (now not in held or (slept and now == 0)):
                before.pop(core, None)
                del wrote[core]
        new = self._live(smu, missing) if (missing := [c for c in cores if c not in before]) else {}
        before.update(new)
        wrote.update({c: [] if v is None else [v] for c, v in new.items()})
        # Finished cores tuned again: their value goes back to the older one once a sleep takes its limits.
        first = {} if slept else {c: v for c, v in _ints(rec.get("first")).items() if c in wrote and c not in new}
        if not slept:
            first.update({c: was.get(c) for c, v in new.items() if c in self._finished(rec) and v in every.get(c, [])})
        self._save(
            {
                "boot_id": rec["boot_id"],
                "asleep": self._asleep_s(),
                "pid": os.getpid(),
                "cores": sorted(cores),
                "session": session_id,
                "before": before,
                "wrote": {**finished, **wrote},
                "finished": sorted(finished),
                "first": first,
            }
        )
        return todo

    def _was(self, rec: dict) -> dict[int, int | None]:
        """What each core goes back to. After a sleep that is the value from before
        any session with limits of its own: those limits are gone."""
        before = _ints(rec["before"])
        return {**before, **_ints(rec.get("first"))} if self._slept(rec) else before

    def earlier(self, values: dict[int, int]) -> dict[int, int]:
        """For each core whose value is only what an unfinished run left: the value from before that run."""
        rec = self.load()
        if rec is None:
            return {}
        slept, before = self._slept(rec), self._was(rec)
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

    def arrived(self, values: dict[int, int]) -> None:
        """Call after writes that worked: from now on another value is somebody else's."""
        rec = self.load()
        if rec is not None:
            wrote = {**self._wrote(rec, all_cores=True), **{c: [v] for c, v in values.items()}}
            self._try_save({**rec, "wrote": wrote})

    def woke(self) -> None:
        """The run noticed a sleep and sets its values again."""
        rec = self.load()
        if rec is not None:
            now = {"before": self._was(rec), "finished": [], "first": {}}  # their limits are gone
            self._try_save({**rec, **now, "asleep": self._asleep_s()})

    def end(self, cores: Iterable[int], *, keep: bool = False, back: bool = False) -> None:
        """These cores are where they are meant to be. ``keep``: only until the
        PC sleeps, because their values were proven under limits that sleep resets.
        ``back``: they are at their values from before the run, not at new ones."""
        rec = self.load()
        if rec is None:
            return
        cores, was, finished = set(cores), _ints(rec["before"]), self._finished(rec)
        first = _ints(rec.get("first"))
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
        if back:  # proven under an earlier session's limits only
            again = {c: [_target(was.get(c))] for c in cores & first.keys()}
            wrote.update(again)
            finished |= again.keys()
        if keep or back:
            was.update({c: v for c, v in first.items() if c in cores})
        if wrote:
            left = {
                "wrote": wrote,
                "before": {c: v for c, v in was.items() if c in wrote},
                "finished": sorted(finished & wrote.keys()),
                "first": {c: v for c, v in first.items() if c in wrote and c not in cores},
            }
            self._try_save({**rec, **left})
        else:
            self.drop()

    def forget(self, core: int) -> None:
        """This one core is dealt with; the record of the run going on stays, whatever it holds."""
        rec = self.load()
        if rec is None:
            return
        parts = {
            "wrote": self._wrote(rec, all_cores=True),
            "before": _ints(rec["before"]),
            "first": _ints(rec.get("first")),
        }
        left = {name: {c: v for c, v in part.items() if c != core} for name, part in parts.items()}
        self._try_save({**rec, **left, "finished": sorted(self._finished(rec) - {core})})

    def zeroed(self, cores: Iterable[int] | None = None, now: dict[int, int] | None = None) -> bool:
        """These cores (None: all) were set to 0, or to ``now``: nothing older goes back later. Which values a
        finished run proved under its own limits only is kept, for Restore last known good. False: the older
        values could neither be replaced (a full disk) nor removed."""
        rec = self.load()
        if rec is None:
            return True
        every, was, finished = self._wrote(rec, all_cores=True), _ints(rec["before"]), self._finished(rec)
        done = set(every) if cores is None else set(cores)
        wrote = {c: held for c, held in every.items() if c not in done or c in finished}
        if not wrote:
            self.drop()
            return self.load() is None
        before = {c: (now or {}).get(c, 0) if c in done else was.get(c) for c in wrote}
        first = {c: v for c, v in _ints(rec.get("first")).items() if c in wrote and c not in done}
        left = {"wrote": wrote, "before": before, "first": first, "finished": sorted(finished & wrote.keys())}
        if self._try_save({**rec, **left}):
            return True
        self.drop()
        return self.load() is None

    def unknown(self) -> bool:
        """The user had ZenSMU set the cores, and nothing can tell to what: the values from before are no
        longer the ones to go back to. After a sleep the cores stay at 0, where it leaves them. False: not saved;
        the record stays, because it also says that untested values may be set."""
        rec = self.load()
        if rec is None:
            return True
        return self._try_save({**rec, "before": dict.fromkeys(self._wrote(rec, all_cores=True), 0), "first": {}})

    def limited(self, values: dict[int, int]) -> None:
        """These values were set again, but proven only under a session's own
        limits, which sleep resets. After the next sleep the cores go to their
        recorded value from before the tuning, else to stock."""
        if not values:
            return
        if self.slept():
            self.woke()  # these values are from after that sleep
        rec = self.load() or {"boot_id": self._boot_id(), "asleep": self._asleep_s(), "before": {}}
        first = {c: v for c, v in _ints(rec.get("first")).items() if c in values}
        self._try_save(
            {
                **rec,
                "wrote": {**self._wrote(rec, all_cores=True), **{c: [v] for c, v in values.items()}},
                "before": {**dict.fromkeys(values, 0), **_ints(rec["before"]), **first},
                "finished": sorted(self._finished(rec) | values.keys()),
                "first": {c: v for c, v in _ints(rec.get("first")).items() if c not in values},
            }
        )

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
        known, before = smu.recorded_co(), self._was(rec)
        recorded, todo = known or {}, {}
        for core, held in self._wrote(rec, all_cores=True).items():
            target = _target(before.get(core))
            if any(v != target for v in held) and (known is None or recorded.get(core, 0) in (*held, target)):
                todo[core] = target
        if known is not None and any(recorded.get(c, 0) != v for c, v in todo.items()):
            smu.remember_co({**recorded, **todo})
        if not todo:
            self.drop()
        return todo

    def in_force(self) -> bool:
        """Values of an unfinished run may still be on some core."""
        rec = self.load()
        return rec is not None and not self._slept(rec) and bool(self._wrote(rec))

    def pending(self) -> bool:
        """An unfinished run left untested values that nobody has dealt with, slept since or not."""
        rec = self.load()
        if rec is None:
            return False
        was = self._was(rec)
        return any(v != _target(was.get(c)) for c, held in self._wrote(rec).items() for v in held)

    def cores(self) -> set[int]:
        """Every core on record."""
        rec = self.load()
        return set() if rec is None else set(self._wrote(rec, all_cores=True))

    def bound(self) -> set[int]:
        """Cores of this run whose values from before it were proven under an earlier session's limits only."""
        rec = self.load()
        return set() if rec is None else set(_ints(rec.get("first")))

    def still_finished(self, values: dict[int, int]) -> set[int]:
        """Those of ``values`` that a finished run left set, proven only under its own limits."""
        rec = self.load()
        if rec is None:
            return set()
        every = self._wrote(rec, all_cores=True)
        return {c for c, v in values.items() if c in self._finished(rec) and v in every.get(c, [])}

    def ours(self) -> bool:
        """The record belongs to a run that is going on in this very process."""
        rec = self.load()
        return rec is not None and rec.get("pid") == os.getpid()

    def over(self) -> None:
        """The run that made the record has ended, not every core as it should be."""
        rec = self.load()
        if rec is not None and rec.pop("pid", None) is not None:
            self._try_save(rec)

    def foreign(self) -> set[int]:
        """Cores that hold what an earlier unfinished run left, not a value of the run going on."""
        rec = self.load()
        if rec is None:
            return set()
        cores = rec.get("cores")
        return self._wrote(rec).keys() - set(cores if isinstance(cores, list) else [])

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
        live = self._live(smu, wrote)
        before = self._was(rec)
        session = rec.get("session")
        session = session if type(session) is int else 0
        if any(live.get(c) is None for c in wrote) and self.pending():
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
        if all(v == 0 for v in live.values()) and any(0 not in values for values in wrote.values()):
            return None  # all at stock, where the run had another value: somebody reset them
        return Leftover(session, held, {c: before[c] for c in held}) if held else None

    def clear_settled(self, smu) -> None:
        """Forget the cores that hold nothing of the run any more. Hold the tuner lock.
        Only where the values can be read, and never those of a run in this process."""
        rec = self.load()
        if rec is None or smu is None or getattr(smu, "trust_writes", False) is True or is_dry(smu):
            return
        if self._slept(rec) or self.ours():
            return
        wrote = self._wrote(rec)
        live = self._live(smu, wrote)
        if any(v is None for v in live.values()):
            return
        found = self.find(smu)
        done = wrote.keys() - (found.live.keys() if found else set()) - _ints(rec.get("first")).keys()
        if done:
            if (recorded := smu.recorded_co()) is not None:  # else a sleep would bring the run's value back
                smu.remember_co({**recorded, **{c: live[c] for c in done}}, done)
            self.end(done)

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
            self.end(self._wrote(self.load() or {}), back=True)
        return failed


class CoresReset(CoresBefore):
    """The record a reset settled. A ZenSMU rollback brings the values from before the reset back."""

    NAME = "cores-before-reset.json"

    def keep(self) -> None:
        """Call before the reset clears the record."""
        record = CoresBefore()
        if record.pending() and (rec := record.load()) is not None:
            self._try_save(rec)
        else:
            self.drop()

    def bring_back(self) -> None:
        """After a rollback: what the run left may be set again."""
        record, rec = CoresBefore(), self.load()
        if rec is not None and not record.pending():
            record._try_save(rec)
        self.drop()


def is_dry(smu) -> bool:
    """Writes are only logged, not sent."""
    return getattr(smu, "dry_run", False) is True


def users_choice(smu, cores: Iterable[int]) -> None:
    """The user set these cores: no longer what a tuning run left. A dry run sets nothing."""
    if not is_dry(smu):
        CoresBefore().end(cores)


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
