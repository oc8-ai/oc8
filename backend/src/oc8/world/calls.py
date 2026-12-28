"""What the tools of the map, and the one for what is somebody's own, have in common: how
a call is read, and an answer before it is cut to size (`tools`)."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.ids import uuid_or_none
from oc8.runtime.fencing import one_line
from oc8.world.read import Marks

#: The most characters of an answer, with all that is around it.
MOST_CHARS: Final = 6000


@dataclass(frozen=True)
class Told:
    """An answer of the map as the model gets it, before it is cut to size."""

    made_from: Marks
    #: Of the whole answer.
    head: Mapping[str, Any] = field(default_factory=dict)
    #: Its lists, the most important first, and so within each.
    parts: Mapping[str, Sequence[Mapping[str, Any]]] = field(default_factory=dict)
    more: bool = False
    #: How to get what is not in it, by the kinds of the things left out.
    rest: Callable[[Collection[str]], str] = lambda _: "Ask more narrowly for the rest."
    #: What oc8 has to say of it, in its own words.
    notes: Sequence[str] = ()
    silent: Collection[str] = ()
    by_own_login: bool = False
    #: The most characters of the text.
    room: int = MOST_CHARS
    #: What the person is shown with it (`ControlOutcome.rendered_component`).
    card: dict[str, Any] | None = None


class Refused(Exception):
    """A call that cannot be answered, and why: nothing was looked up."""


def words_of(raw: Any) -> str:
    return one_line(str(raw), 200) if raw is not None else ""


def ref_of(arguments: Mapping[str, Any], name: str) -> uuid.UUID:
    if (ref := uuid_or_none(arguments.get(name))) is None:
        raise Refused(f"`{name}` has to be a `ref` from an answer of these tools")
    return ref


async def zone_of(db: AsyncSession, run: m.AgentRun) -> dt.tzinfo:
    """Where the organisation is."""
    from oc8.agent.harness.prompts import resolve_timezone

    org = await db.get(m.Organization, run.tenant_id)
    return resolve_timezone(org.timezone if org else "UTC")[1]


def time_of(raw: Any, name: str, zone: dt.tzinfo, *, ends: bool = False) -> dt.datetime | None:
    """A day begins where the organisation is. `ends`: of a day its end is meant."""
    if not (said := words_of(raw)):
        return None
    try:
        time = dt.datetime.fromisoformat(said)
        if ends and len(said) <= len("2026-12-01"):
            time += dt.timedelta(days=1)
        time = time if time.tzinfo is not None else time.replace(tzinfo=zone)
        time.astimezone(dt.UTC)  # one that no clock shows is refused here
        return time
    except (ValueError, OverflowError):
        raise Refused(f"`{name}` has to be a date or time such as 2026-12-01") from None


__all__ = ["MOST_CHARS", "Refused", "Told", "ref_of", "time_of", "words_of", "zone_of"]
