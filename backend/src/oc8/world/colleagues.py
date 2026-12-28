"""`colleague_find`: the directory for a run that works for a member. It is asked and fenced
as the tools of the map are (`world.tools`). Every member may see it, so what it told marks
the run as `COLLEAGUES` alone: that hides nothing inside, and keeps it from anybody outside.

For whom is decided here alone (`who_asks`), for the offer of the tool and for its call."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.touched import COLLEAGUES
from oc8.directory import read as directory
from oc8.world.asking import AsAsked, Asked, ask_map
from oc8.world.calls import Refused, Told, words_of
from oc8.world.own.whose import follows_up
from oc8.world.sight import WorldSight, may_open_world
from oc8.world.telling import clean, filled

MOST_COLLEAGUES: Final = 20
#: Characters of the answer: so many have room with long names and titles.
_ROOM: Final = 7_800


async def who_asks(db: AsyncSession, run: m.AgentRun) -> uuid.UUID | None:
    """The member who gets an answer, or None: the directory is off, or they may not see
    it, or `run` is not a turn of theirs in a chat, or work handed on from one. So nobody
    outside, nothing a trigger, a flow or a batch began, no follow-up and no wake-up."""
    from oc8.connections.login import live_member_for  # it reaches modules that import the map

    member_id = await live_member_for(db, run)
    if (
        member_id is None
        or await follows_up(db, run)
        or not await may_open_world(db, run, member_id)
    ):
        return None
    return member_id if await directory.switched_on(db, run.tenant_id) else None


async def find(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, arguments: Mapping[str, Any]
) -> Asked[Told | None]:
    text = words_of(arguments.get("text")).strip()
    if not text:
        raise Refused("`text` has to be there: a part of the name, department or job title")

    async def colleagues(db: AsyncSession, _: WorldSight, __: AsAsked) -> Told:
        found = await directory.people(db, text=text, after=None, limit=MOST_COLLEAGUES)
        entries = [
            filled(
                name=clean(one.name),
                department=clean(one.department),
                job_title=clean(one.job_title),
            )
            for one in found.items
        ]
        return Told(
            frozenset({COLLEAGUES}) if entries else frozenset(),
            parts={"colleagues": entries},
            more=found.next is not None,
            room=_ROOM,
        )

    asked = await ask_map(db, run, agent, colleagues, own=True)
    # Without the systems that did not answer: none was asked.
    return Asked(asked.answer, frozenset(), busy_for=asked.busy_for)


__all__ = ["MOST_COLLEAGUES", "find", "who_asks"]
