"""What of a run may be said on a messenger, and what is said in its place.

An answer, a question or a failure quotes what the run read, so it is as sensitive as
that: the least a channel has to be cleared for (`max_classification`) follows from it.
"""

from __future__ import annotations

import logging
import uuid
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.channels.notice import CLASSIFICATIONS
from oc8.config import get_settings
from oc8.data_rights.results import closed_runs
from oc8.data_rights.touched import (
    CONFIDENTIAL_KNOWLEDGE,
    RESTRICTED_KNOWLEDGE,
    flow_agent_runs,
    flow_mark,
    of_systems,
    run_entries,
)
from oc8.db.lists import one_of
from oc8.db.savepoints import contained
from oc8.ids import uuid_or_none

logger = logging.getLogger(__name__)

#: What nothing that quotes a run may be below: the class of whatever says nothing else.
USUAL: Final = "internal"
#: Data somebody's right decides on, theirs too, and confidential knowledge.
_BY_RIGHT: Final = "confidential"
#: Never on a messenger, whatever it is cleared for (`dispatch.may_carry`).
_NEVER_LEAVES: Final = "restricted"


async def classification_of(db: AsyncSession, run: m.AgentRun) -> str:
    """How sensitive what `run` says is, by what it read and was told: the earlier
    answers in its chat and those of the work it handed on are on it too
    (`data_rights.touched`). `restricted` also when that cannot be found out, and while an
    administrator blocks a system it holds something of (`results.closed_runs`)."""
    try:
        async with contained(db):
            if await closed_runs(db, [run.id], tenant_id=run.tenant_id):
                return _NEVER_LEAVES
    except Exception:
        logger.warning("run %s: could not tell what is blocked", run.id, exc_info=True)
        return _NEVER_LEAVES
    return await _class_by_reads(db, run)


async def _class_by_reads(db: AsyncSession, run: m.AgentRun) -> str:
    if (run.context or {}).get("contains_restricted"):
        return _NEVER_LEAVES
    try:
        async with contained(db):
            entries = await run_entries(db, [run.id])
    except Exception:
        logger.warning("run %s: could not tell what it read", run.id, exc_info=True)
        return _NEVER_LEAVES
    return _class_of(entries)


async def classification_of_flow(db: AsyncSession, flow_run: m.FlowRun) -> str:
    """The same of what a flow run says: by the event that started it and the runs of its
    stages, which it hands from one to the next."""
    try:
        async with contained(db):
            entries = (await flow_mark(db, flow_run)).entries
            runs = await flow_agent_runs(db, flow_run)
            told_restricted = await db.scalar(
                select(m.AgentRun.id)
                .where(
                    one_of(m.AgentRun.id, {run_id for run_id in runs if run_id is not None}),
                    m.AgentRun.context["contains_restricted"].astext == "true",
                )
                .limit(1)
            )
    except Exception:
        logger.warning("flow run %s: could not tell what it read", flow_run.id, exc_info=True)
        return _NEVER_LEAVES
    return _class_of(entries) if told_restricted is None else _NEVER_LEAVES


async def class_of_run(db: AsyncSession, run: m.AgentRun | None) -> dict[str, str]:
    """For the payload of such a card. It outlasts a block, which is asked when it is sent."""
    from oc8.approvals.repo import SAID_BY_RUN

    if run is None:
        return {}
    return {"classification": await _class_by_reads(db, run), SAID_BY_RUN: str(run.id)}


async def classification_of_card(db: AsyncSession, card: m.ApprovalRequest) -> str:
    """How sensitive what an approval says is: by what the run or the flow that raised it
    read, as it is now and never below what was stated when it was raised
    (`payload.classification`, which one that names neither has to have). A
    person's own card is confidential at least, and so is every one about a call for them,
    whoever decides it. `restricted` when it cannot be told."""
    from oc8.approvals.content import work_of
    from oc8.approvals.repo import is_member_owned

    stated = (card.payload or {}).get("classification")
    found = [stated if stated in CLASSIFICATIONS else _NEVER_LEAVES] if stated else []
    try:
        async with contained(db):
            runs, flow_runs, lost = await work_of(db, card)
            if lost or not (stated or runs or flow_runs):
                return _NEVER_LEAVES
            found += [await classification_of(db, run) for run in runs]
            found += [await classification_of_flow(db, flow_run) for flow_run in flow_runs]
    except Exception:
        logger.warning("card %s: could not tell what it was raised for", card.id, exc_info=True)
        return _NEVER_LEAVES
    if is_member_owned(card) or (card.payload or {}).get("direct_access") is not None:
        found.append(_BY_RIGHT)
    return max(found, key=CLASSIFICATIONS.index)


def _class_of(entries: frozenset[str]) -> str:
    if RESTRICTED_KNOWLEDGE in entries:
        return _NEVER_LEAVES
    if CONFIDENTIAL_KNOWLEDGE in entries or of_systems(entries):
        return _BY_RIGHT
    return USUAL


def withheld(run: m.AgentRun, *, question: bool = False) -> str:
    """Said in place of what a channel may not carry: that there is something, and where."""
    what = "a question" if question else "a reply"
    return (
        f"I have {what} for you that this channel may not show. Open the chat: {link_to_chat(run)}"
    )


def link_to_chat(run: m.AgentRun) -> str:
    """Where the conversation `run` answers in is read in oc8."""
    base = get_settings().frontend_base_url.rstrip("/")
    session_id = uuid_or_none((run.context or {}).get("chat_session_id"))
    return f"{base}/oscar" + (f"?session={session_id}" if session_id is not None else "")


async def member_of_chat(db: AsyncSession, run: m.AgentRun) -> uuid.UUID | None:
    """Whose chat `run` answers in: only they are told on a messenger."""
    session_id = uuid_or_none((run.context or {}).get("chat_session_id"))
    if session_id is None:
        return None
    member_id: uuid.UUID | None = await db.scalar(
        select(m.ChatSession.member_id).where(
            m.ChatSession.id == session_id, m.ChatSession.tenant_id == run.tenant_id
        )
    )
    return member_id
