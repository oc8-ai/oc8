"""The explicit causal chain of a run, read on the server (never from the
model): a wake-up -> `wake_of_run_id` (the sub-run that finished) -> its
`parent_run_id` (the run that delegated) -> ... up to the run that started it
all.

`control_tools.person_token_role` inherits a web turn's role claim along it;
`connections.login.asker_with_own_login` lends a person's own login along it
only while the run it ends in is recent.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m

#: How old the run at the root of a chain may be for a run further down to
#: still use the own login of the person who asked.
LIVE_ORIGIN_MAX_AGE: Final = dt.timedelta(hours=24)


def _link(run: m.AgentRun) -> str | None:
    ctx = run.context if isinstance(run.context, dict) else {}
    link = ctx.get("wake_of_run_id") or ctx.get("parent_run_id")
    return str(link) if link else None


async def causal_ancestors(
    db: AsyncSession, run: m.AgentRun, *, same_session: bool = False
) -> AsyncIterator[m.AgentRun]:
    """The runs up `run`'s causal chain, nearest first. Stops (silently) at a
    malformed or repeated link, a run that is gone or of another tenant, after
    `2 * MAX_DELEGATION_DEPTH + 2` hops (each delegation is a sub-run plus the
    wake-up it causes), and -- with `same_session` -- at a run of another chat
    session than `run`'s. A caller that needs the root asks `causal_root`."""
    # Deferred: control_tools imports this module.
    from oc8.agent.control_tools import MAX_DELEGATION_DEPTH

    session = (run.context or {}).get("chat_session_id") if same_session else None
    current = run
    seen = {run.id}
    for _hop in range(2 * MAX_DELEGATION_DEPTH + 2):
        link = _link(current)
        try:
            next_id = uuid.UUID(link) if link else None
        except (ValueError, TypeError):
            return
        if next_id is None or next_id in seen:
            return
        seen.add(next_id)
        found = await db.get(m.AgentRun, next_id)
        if found is None or found.tenant_id != run.tenant_id:
            return
        if same_session and (found.context or {}).get("chat_session_id") != session:
            return
        current = found
        yield current


def has_causal_link(run: m.AgentRun) -> bool:
    """Whether `run` was started from another run and says which."""
    return _link(run) is not None


async def causal_root(
    db: AsyncSession, run: m.AgentRun, *, same_session: bool = False
) -> m.AgentRun | None:
    """The run at the top of `run`'s causal chain, or None when `run` has no
    link or `causal_ancestors` stopped before a run without one."""
    root: m.AgentRun | None = None
    async for ancestor in causal_ancestors(db, run, same_session=same_session):
        root = ancestor
    return root if root is not None and not has_causal_link(root) else None
