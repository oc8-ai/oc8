"""What a watch is on and what fits it, the same for one that tells a member (a row of
`WorldWatch`) and one that starts an agent (the `event_config` of a `Trigger` on
`core/world.changed`)."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal, cast, get_args

from pydantic import TypeAdapter, ValidationError

from oc8.world.contract import EventCode, Kind
from oc8.world.joins import Name

#: `Trigger.event_type`, with the `event_source` "core".
WORLD_CHANGED: Final = "world.changed"

_RECORD: Final = ("system_key", "target", "entity", "record_id")
_KIND: Final[TypeAdapter[str]] = TypeAdapter(Kind)


@dataclass(frozen=True, slots=True)
class WatchOn:
    kind: Literal["thing", "list"]
    #: What has to happen, one of these: sorted, each once, at least one.
    events: tuple[EventCode, ...]
    #: What was made in its system before is not `created` for this watch.
    since: dt.datetime
    #: Of a thing: the record it was opened by. What is joined to it is looked up when an
    #: event is matched.
    record_ref: Name | None = None
    #: Of a list: the kind of its records, and whether it has only open ones.
    list_kind: str | None = None
    open_only: bool = False
    #: Only while a record of this kind is linked, and `link_open`: an open one. Both or
    #: neither.
    link_kind: str | None = None
    link_open: bool | None = None

    @classmethod
    def parse(cls, given: Mapping[str, Any]) -> WatchOn:
        """From an `event_config` or the columns of a `WorldWatch`, which have the same
        names; others are passed over. Raises ValueError, which quotes nothing of it."""
        record = [given.get(part) for part in _RECORD]
        kind, list_kind = given.get("kind"), _kind(given.get("list_kind"), "list_kind")
        link_kind, link_open = _kind(given.get("link_kind"), "link_kind"), given.get("link_open")
        open_only = given.get("open_only", False)
        if not isinstance(open_only, bool) or not isinstance(link_open, bool | None):
            raise ValueError("open_only and link_open are yes or no")
        if (link_kind is None) != (link_open is None):
            raise ValueError("link_kind and link_open belong together")
        rest: dict[str, Any] = {"link_kind": link_kind, "link_open": link_open}
        if kind == "thing":
            if not all(isinstance(part, str) and part for part in record):
                raise ValueError("a watch on a thing names its record")
            if list_kind is not None or open_only:
                raise ValueError("a watch on a thing is on no list")
            rest["record_ref"] = cast(Name, tuple(record))
        elif kind == "list":
            if list_kind is None or any(part is not None for part in record):
                raise ValueError("a watch on a list names its kind and no record")
            rest |= {"list_kind": list_kind, "open_only": open_only}
        else:
            raise ValueError("a watch is on a thing or on a list")
        return cls(
            kind=cast(Any, kind),
            events=_events(given.get("events")),
            since=_time(given.get("since")),
            **rest,
        )

    def as_config(self) -> dict[str, Any]:
        """The `event_config` of a trigger. `parse` reads it again."""
        record = self.record_ref or (None,) * len(_RECORD)
        return {
            "kind": self.kind,
            **dict(zip(_RECORD, record, strict=True)),
            "list_kind": self.list_kind,
            "open_only": self.open_only,
            "events": list(self.events),
            "link_kind": self.link_kind,
            "link_open": self.link_open,
            "since": self.since.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class Hit:
    """An event that fits a watch. Whether whoever watches may know of it is still to be
    asked."""

    #: The watch or the trigger it is of.
    of: uuid.UUID
    watch_on: WatchOn
    event_id: uuid.UUID
    #: Of what it happened to: for a thing one of its records.
    record_ref: Name
    happened_at: dt.datetime


def _kind(given: Any, what: str) -> str | None:
    if given is None:
        return None
    try:
        return _KIND.validate_python(given, strict=True)
    except ValidationError:
        raise ValueError(f"{what} is no kind of record") from None


def _events(given: Any) -> tuple[EventCode, ...]:
    if not isinstance(given, list | tuple) or not given:
        raise ValueError("a watch names what has to happen")
    if any(one not in get_args(EventCode) for one in given):
        raise ValueError("a watch names only events there are")
    return tuple(sorted(set(given)))


def _time(given: Any) -> dt.datetime:
    if isinstance(given, str):
        try:
            given = dt.datetime.fromisoformat(given)
        except ValueError:
            given = None
    if not isinstance(given, dt.datetime) or given.tzinfo is None:
        raise ValueError("a watch says since when, with a time zone")
    return given


__all__ = ["WORLD_CHANGED", "Hit", "WatchOn"]
