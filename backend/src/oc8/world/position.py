"""How far a stream of changes was read. Pure.

The records come ordered by change time and id, and every page starts at the last
change time INCLUSIVE, without the ids already taken at it: a time says nothing
about how many records have it. Times count in whole seconds, as a filter writes
them; a system may order by more than it shows.

A round reads everything from the last one's end, less a look back. One page is a
round of its own. More pages take time, while people go on working, so such a
round is bounded: it reads up to the newest change there was before it began
(`limit`), and the next one begins there. That is what keeps these from hiding
records:
- What changes, or is stored late, behind the place that is being read. It is
  later than the limit less the look back, so the next round reads it.
- A record that changes between being found and being read. It comes with a time
  later than its place in the order, and going on from there would skip what lies
  between. Such a time is past the limit, and nothing goes on from there.

More records of one second than a few pages (an update of the system touches
thousands at once) are read by id (`walk`).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Final

from oc8.world.translate import as_id

#: How far a new round goes back: a change may be stored later than it says.
LOOK_BACK_S: Final = 120
#: The most records of the time looked back at that every round reads again. More
#: are read once more by the next round, which is later than they could be late.
MOST_TAKEN: Final = 500
#: More pages of one second are read by id.
MOST_SKIPPED_PAGES: Final = 4


class OutOfOrder(ValueError):
    """The pages are not what the filter and the order ask for."""


@dataclass(frozen=True)
class Position:
    #: Everything that changed before this second is taken. None: nothing yet.
    at: int | None = None
    #: Within a round: the ids taken since the look back before `at`, each with its
    #: change time.
    taken: Mapping[str, int] = field(default_factory=dict)
    #: In the middle of a round: there was more than the last page.
    behind: bool = False
    #: The last second a round of several pages reads.
    limit: int | None = None
    #: The round turned out to need one (`limited`), and begins again with it.
    long: bool = False
    #: Reading the second `at` by id: the last one, "" before the first.
    walk: str | None = None
    #: More than `MOST_TAKEN`. 1: they are read once more. 2: they were, and the
    #: next round begins behind them.
    many: int = 0
    #: The round that reads them once more began at this position.
    looked: int | None = None
    #: A page that held nothing from before the limit: see `after`.
    again: bool = False

    @classmethod
    def load(cls, stored: Mapping[str, Any] | None) -> Position:
        return cls(**stored) if stored else cls()

    def dump(self) -> dict[str, Any]:
        """Only what differs from a new one."""
        new = asdict(Position())
        return {name: value for name, value in asdict(self).items() if value != new[name]}

    @property
    def settled(self) -> bool:
        """The round is over."""
        return not self.behind and not self.long and self.limit is None

    def limited(self, newest: int, now: int) -> Position:
        """`newest`: the newest change there is, asked for before the round goes on.
        Not one in the future: until then nothing would be past it."""
        return replace(self, limit=min(newest, now), long=False)

    def _start(self) -> int | None:
        if self.at is None or self.behind:
            return self.at
        return self.at + 1 if self.many == 2 else self.at - LOOK_BACK_S

    def where(self, changed: str, time_format: str) -> list[Any]:
        def is_(operator: str, at: int) -> list[Any]:
            text = dt.datetime.fromtimestamp(at, dt.UTC).strftime(time_format)
            return [changed, operator, text]

        start = self._start()
        # One without a change time has no place in the order.
        found: list[Any] = [is_(">=", start) if start is not None else [changed, "!=", False]]
        if self.walk is not None and self.at is not None:
            found.append(is_("<", self.at + 1))
            return [*found, ["id", ">", as_id(self.walk)]] if self.walk else found
        if self.limit is not None:
            found.append(is_("<", self.limit + 1))
        if self.behind and self.at is not None and (skipped := self._skipped()):
            found += ["|", is_(">=", self.at + 1), ["id", "not in", [as_id(i) for i in skipped]]]
        return found

    def _skipped(self) -> list[str]:
        """Only within a round. What is looked back at is read again: one of those
        may have changed since, to a time that is before `at` as well."""
        return [id_ for id_, at in self.taken.items() if self.behind and at == self.at]

    def order(self, changed: str) -> str:
        return "id" if self.walk is not None else f"{changed},id"

    def after(
        self, page: Sequence[tuple[str, int]], *, total: int, size: int, now: int
    ) -> Position:
        """The position once `page` (id and change time) is stored. `total`: how
        many the filter found, this page included."""
        start = self._start()
        if start is not None and any(at < start for _, at in page):
            raise OutOfOrder("before the start")
        last = total <= len(page)
        if self.walk is not None:
            return self._walked(page, last=last)
        skipped = set(self._skipped())
        if any(id_ in skipped and at == self.at for id_, at in page):
            raise OutOfOrder("taken already")
        if self.limit is None:
            if not last:
                return replace(self, long=True)
            return self._settled(dict(page), now)
        # The others changed after they were found, or the next round has them.
        held = {id_: at for id_, at in page if at <= self.limit}
        taken = {**(self.taken if self.behind else {}), **held}
        if last:
            return self._settled(taken, now)
        before = [at for at in held.values() if at < self.limit]
        if before != sorted(before):
            raise OutOfOrder("not in order")
        if before:
            # One at the limit itself may have changed just then.
            reached = before[-1]
        elif held and (self.again or self.at == self.limit):
            reached = self.limit
        else:
            # The whole page changed meanwhile, or is of the limit's second. Asked
            # for again it tells: that second is over.
            return replace(self, again=bool(held))
        moved = self._moved(taken, reached)
        many = sum(at == reached for at in moved.taken.values()) > MOST_SKIPPED_PAGES * size
        return replace(moved, walk="") if many else moved

    def _walked(self, page: Sequence[tuple[str, int]], *, last: bool) -> Position:
        assert self.at is not None
        ids = [as_id(id_) for id_, _ in page]
        numbers = [id_ for id_ in ids if isinstance(id_, int)]
        after = as_id(self.walk) if self.walk else None
        if len(numbers) == len(ids) and (
            numbers != sorted(numbers)
            or (numbers and isinstance(after, int) and numbers[0] <= after)
        ):
            raise OutOfOrder("not by id")
        held = {id_: at for id_, at in page if at == self.at}
        moved = self._moved({**self.taken, **held}, self.at)
        if last:
            return replace(moved, at=self.at + 1)
        # Which of this second were taken, `walk` says.
        return replace(moved, walk=page[-1][0], taken={} if moved.many else moved.taken)

    def _moved(self, taken: Mapping[str, int], reached: int) -> Position:
        """The same round, at `reached`."""
        taken = {id_: at for id_, at in taken.items() if at >= reached - LOOK_BACK_S}
        # What was forgotten is not known until it is out of reach.
        forgotten = self.behind and self.many and self.at is not None
        many = bool(forgotten and self.at is not None and reached - LOOK_BACK_S <= self.at)
        if many or len(taken) > MOST_TAKEN:
            taken, many = {id_: at for id_, at in taken.items() if at == reached}, True
        looked = self.looked if self.behind else self.at if self.many == 1 else None
        return Position(
            reached, taken, behind=True, many=int(many), looked=looked, limit=self.limit
        )

    def _settled(self, taken: Mapping[str, int], now: int) -> Position:
        if self.limit is not None:
            reached = self.limit
        elif taken:
            # Not into the future: what changes until then would be missed.
            reached = min(max([*taken.values(), self.at or 0]), now)
        else:
            return self
        moved = self._moved(taken, reached)
        if not moved.many:
            return Position(reached)
        done = moved.looked is not None and reached <= moved.looked
        return Position(reached, many=2 if done else 1)


def second(time: dt.datetime) -> int:
    return int(time.timestamp() // 1)
