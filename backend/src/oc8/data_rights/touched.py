"""Which data areas a run read, so that what it leaves behind can inherit them."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m


async def note_areas(
    db: AsyncSession,
    run: m.AgentRun,
    *,
    tool_key: str,
    areas: frozenset[str],
    own_account: bool,
) -> None:
    """Record that `run` touches `areas` of the system. `own_account`: on the
    asking person's own login, so only they are known to be allowed to see it.
    An error blocks the call but not the run, so whatever this writes goes in a
    savepoint. Nothing is stored yet."""
