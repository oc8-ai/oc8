"""The explicit causal chain of a run, read on the server (never from the
model): a wake-up -> `wake_of_run_id` (the sub-run that finished) -> its
`parent_run_id` (the run that delegated) -> ... up to the run that started it
all.

`control_tools.person_token_role` inherits a web turn's role claim along it;
`connections.login.asker_with_own_login` lends a person's own login along it
only while the run it ends in is recent. The run that carries out a decision
names the run that asked for it (`DECISION_OF_KEY`); only a caller that says
`through_decisions` follows that. `person_token_role` does not: a decision's
run inherits no role claim. `asker_with_own_login` does, and there the claim
of the run the chain ends in counts across a decision too, only to judge
whether the person could have started the agent (`member_may_run_agent`).
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.copilot.door import Door, chat_door, door_of
from oc8.runtime.person import keeps_a_sign_in_role, took_words_from_a_messenger

#: How old the run at the root of a chain may be for a run further down to
#: still use the own login of the person who asked.
LIVE_ORIGIN_MAX_AGE: Final = dt.timedelta(hours=24)

#: In a `decision` run's context: the run that asked for the decision. Written
#: by `agent.decision_followup` only; `enqueue_run` drops it from any other run.
DECISION_OF_KEY: Final = "decision_of_run_id"


def _link(run: m.AgentRun, *, through_decisions: bool = False) -> str | None:
    ctx = run.context if isinstance(run.context, dict) else {}
    link = ctx.get("wake_of_run_id") or ctx.get("parent_run_id")
    if not link and through_decisions and run.source == "decision":
        link = ctx.get(DECISION_OF_KEY)
    return str(link) if link else None


async def causal_ancestors(
    db: AsyncSession,
    run: m.AgentRun,
    *,
    same_session: bool = False,
    through_decisions: bool = False,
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
        link = _link(current, through_decisions=through_decisions)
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


def has_causal_link(run: m.AgentRun, *, through_decisions: bool = False) -> bool:
    """Whether `run` was started from another run and says which."""
    return _link(run, through_decisions=through_decisions) is not None


async def causal_root(
    db: AsyncSession,
    run: m.AgentRun,
    *,
    same_session: bool = False,
    through_decisions: bool = False,
) -> m.AgentRun | None:
    """The run at the top of `run`'s causal chain, or None when `run` has no
    link or `causal_ancestors` stopped before a run without one."""
    root: m.AgentRun | None = None
    async for ancestor in causal_ancestors(
        db, run, same_session=same_session, through_decisions=through_decisions
    ):
        root = ancestor
    if root is None or has_causal_link(root, through_decisions=through_decisions):
        return None
    return root


async def words_came_by_messenger(db: AsyncSession, run: m.AgentRun) -> bool:
    """Whether words from a messenger went into `run` or a run it goes on from, decisions
    included: what it does may then be what they say. Also when that cannot be told."""
    last = run
    if await took_words_from_a_messenger(db, run):
        return True
    async for last in causal_ancestors(db, run, through_decisions=True):
        if await took_words_from_a_messenger(db, last):
            return True
    return has_causal_link(last, through_decisions=True)


async def rights_door(db: AsyncSession, run: m.AgentRun) -> Door:
    """The door whose rules hold for what `run` may do. Its own, but words from a messenger
    open nothing that is the web's alone: with some in it, a turn of the web is taken as one
    of theirs from then on. Where its answer goes is `door_of`'s to tell."""
    door = door_of(run.context)
    return "messenger" if door == "web" and await words_came_by_messenger(db, run) else door


async def rights_chat_door(db: AsyncSession, run: m.AgentRun) -> Door | None:
    """The same of a chat run's stamp, None without one: `copilot.door.chat_door`."""
    return None if chat_door(run.source, run.context) is None else await rights_door(db, run)


async def goes_on_with_a_sign_in_role(db: AsyncSession, run: m.AgentRun) -> bool:
    """Whether `run`, or a run it goes on from, was started with the role of somebody's
    token, still good or not."""
    if keeps_a_sign_in_role(run):
        return True
    async for before in causal_ancestors(db, run, through_decisions=True):
        if keeps_a_sign_in_role(before):
            return True
    return False
