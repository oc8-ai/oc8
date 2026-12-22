"""Who is asking: whose data rights a run works under.

Two answers would leak. Naming a person who did not ask lends their rights to
somebody else; calling a run a person caused `automatic` lifts the limit, as
automatic runs are not restricted. So every doubt is `unidentified`, which has
no rights.

Not `connections.acting.resolve_acting_person`: that one says whose ACCOUNT a
run may use, and a schedule may use its creator's -- its creator did not ask.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.batches.context import BATCH_SOURCE
from oc8.collab.flow_context import FLOW_ASKER_KEY, FLOW_SOURCE, TRIGGER_ID_KEY
from oc8.connections.acting import ACTING_PERSON_WITHHELD, _active
from oc8.connections.causal import causal_root, has_causal_link
from oc8.ids import uuid_or_none
from oc8.runtime.busy import is_conversation_key
from oc8.runtime.person import PERSON_KEYS, present

#: The context key a run carries its asker under when nothing else on it can
#: tell. Written by core only (`asker_stamp`); `intake.enqueue_run` drops it
#: from every run whose source is not in `STAMPED_SOURCES`.
ASKER_KEY: Final = "asker"
#: The stamp of an `event` run is written only when it is a message of a
#: conversation (`triggers.scheduler.fire_trigger`).
STAMPED_SOURCES: Final = frozenset({"handoff", "decision", "event", FLOW_SOURCE, BATCH_SOURCE})
#: Runs another run or a handoff started. What they carry (`trigger_id`,
#: `on_behalf_of`) is a copy, which says whose account applies, not who asked.
_CONTINUED_SOURCES: Final = frozenset({"delegation", "decision", "handoff"})


@dataclass(frozen=True)
class Asker:
    kind: Literal["person", "unidentified", "automatic"]
    member_id: uuid.UUID | None
    #: The root of the work is a conversation with somebody outside the
    #: organisation. Only with `unidentified`; false for every other doubt.
    outside: bool = False


UNIDENTIFIED: Final = Asker("unidentified", None)
AUTOMATIC: Final = Asker("automatic", None)
OUTSIDE: Final = Asker("unidentified", None, outside=True)


def asker_stamp(asker: Asker) -> dict[str, Any]:
    """The context keys that hand `asker` on to a run with no causal link."""
    member_id = str(asker.member_id) if asker.member_id is not None else None
    return {ASKER_KEY: {"kind": asker.kind, "member_id": member_id, "outside": asker.outside}}


async def resolve_asker(db: AsyncSession, run: m.AgentRun) -> Asker:
    """The person `run` answers to, `automatic`, or `unidentified`.

    A run started from another one is answered by the run at the root of its
    chain, before anything it carries itself: a sub-run of a stranger's
    conversation carries only the trigger, and a schedule's sub-run carries
    the schedule's creator."""
    ctx = _context(run)
    if is_conversation_key(run.coalesce_key):
        return OUTSIDE
    if present(ctx.get("chat_session_id")):
        return await _chat_asker(db, run, ctx)
    if ASKER_KEY in ctx:
        return await _stamped(db, run.tenant_id, ctx[ASKER_KEY])
    if has_causal_link(run):
        root = await causal_root(db, run)
        # A root has no link of its own, so this goes one level down at most.
        return await resolve_asker(db, root) if root is not None else UNIDENTIFIED
    if run.source in _CONTINUED_SOURCES:
        return UNIDENTIFIED
    if present(ctx.get("trigger_id")):
        # A triggered flow's run says what caused the flow; one without that
        # stamp is from before it existed.
        return UNIDENTIFIED if run.source in (FLOW_SOURCE, BATCH_SOURCE) else AUTOMATIC
    if present(ctx.get("originating_operator")):
        # Deferred: the rehearsal module loads the agent package.
        from oc8.agent.rehearsal import withholds_personal_accounts

        if await withholds_personal_accounts(db, run):
            return UNIDENTIFIED  # a colleague wrote the case the starter runs
        return await _by_subject(db, run, str(ctx["originating_operator"]))
    return await member_asker(db, run.tenant_id, ctx.get("on_behalf_of"))


async def flow_run_asker(db: AsyncSession, run: m.FlowRun) -> Asker:
    """Who is behind a flow run: the cause of the event that fired its trigger
    (its creator, `started_by`, did not ask), else the member who started it."""
    ctx = run.context if isinstance(run.context, dict) else {}
    if run.started_by_trigger_id is not None or TRIGGER_ID_KEY in ctx:
        return await _stamped(db, run.tenant_id, ctx.get(FLOW_ASKER_KEY))
    return await member_asker(db, run.tenant_id, run.started_by)


def _context(run: m.AgentRun) -> Mapping[str, Any]:
    return run.context if isinstance(run.context, dict) else {}


async def _chat_asker(db: AsyncSession, run: m.AgentRun, ctx: Mapping[str, Any]) -> Asker:
    """The chat's member, when everybody the turn names is them. The marker
    covers what the names do not: the member had somebody else's words
    answered again (`chat.service._acting_person`)."""
    session_id = uuid_or_none(ctx.get("chat_session_id"))
    session = await db.get(m.ChatSession, session_id) if session_id is not None else None
    if session is None or session.tenant_id != run.tenant_id or ctx.get(ACTING_PERSON_WITHHELD):
        return UNIDENTIFIED
    owner = await db.get(m.OrgMember, session.member_id)
    named = [ctx[key] for key in PERSON_KEYS if present(ctx.get(key))]
    if owner is None or any(name != owner.subject for name in named):
        return UNIDENTIFIED
    return await member_asker(db, run.tenant_id, owner.id)


async def _stamped(db: AsyncSession, tenant_id: uuid.UUID, stamp: object) -> Asker:
    if not isinstance(stamp, Mapping):
        return UNIDENTIFIED
    kind, outside = stamp.get("kind"), stamp.get("outside", False)
    if outside is not False:
        return OUTSIDE if outside is True and kind == "unidentified" else UNIDENTIFIED
    if kind == "automatic":
        return AUTOMATIC
    if kind == "person":
        return await member_asker(db, tenant_id, stamp.get("member_id"))
    return UNIDENTIFIED


async def member_asker(db: AsyncSession, tenant_id: uuid.UUID, raw: object) -> Asker:
    """The live member of the organisation with this id, else nobody."""
    member_id = await _active(db, tenant_id, uuid_or_none(raw))
    return Asker("person", member_id) if member_id is not None else UNIDENTIFIED


async def _by_subject(db: AsyncSession, run: m.AgentRun, subject: str) -> Asker:
    # Deferred: scope loads the permission catalogue.
    from oc8.authz.scope import _member_by_subject

    member = await _member_by_subject(db, run.tenant_id, subject)
    return Asker("person", member.id) if member is not None else UNIDENTIFIED
