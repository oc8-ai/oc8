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
from oc8.connections.acting import ACTING_PERSON_WITHHELD, _active
from oc8.connections.causal import causal_root, has_causal_link
from oc8.ids import uuid_or_none
from oc8.runtime.busy import is_conversation_key
from oc8.runtime.person import PERSON_KEYS, present

#: The context key a run carries its asker under when nothing else on it can
#: tell. Written by core only (`asker_stamp`); `intake.enqueue_run` drops it
#: from every run whose source is not in `STAMPED_SOURCES`.
ASKER_KEY: Final = "asker"
STAMPED_SOURCES: Final = frozenset({"handoff", "decision"})
#: Runs another run or a handoff started. What they carry (`trigger_id`,
#: `on_behalf_of`) is a copy, which says whose account applies, not who asked.
_CONTINUED_SOURCES: Final = frozenset({"delegation", "decision", "handoff"})


@dataclass(frozen=True)
class Asker:
    kind: Literal["person", "unidentified", "automatic"]
    member_id: uuid.UUID | None


UNIDENTIFIED: Final = Asker("unidentified", None)
AUTOMATIC: Final = Asker("automatic", None)


def asker_stamp(asker: Asker) -> dict[str, Any]:
    """The context keys that hand `asker` on to a run with no causal link."""
    member_id = str(asker.member_id) if asker.member_id is not None else None
    return {ASKER_KEY: {"kind": asker.kind, "member_id": member_id}}


async def resolve_asker(db: AsyncSession, run: m.AgentRun) -> Asker:
    """The person `run` answers to, `automatic`, or `unidentified`.

    A run started from another one is answered by the run at the root of its
    chain, before anything it carries itself: a sub-run of a stranger's
    conversation carries only the trigger, and a schedule's sub-run carries
    the schedule's creator."""
    ctx = _context(run)
    if is_conversation_key(run.coalesce_key):
        return UNIDENTIFIED  # somebody outside the organisation
    if present(ctx.get("chat_session_id")):
        return await _chat_asker(db, run, ctx)
    if ASKER_KEY in ctx:
        return await _stamped(db, run, ctx[ASKER_KEY])
    if has_causal_link(run):
        root = await causal_root(db, run)
        # A root has no link of its own, so this goes one level down at most.
        return await resolve_asker(db, root) if root is not None else UNIDENTIFIED
    if run.source in _CONTINUED_SOURCES:
        return UNIDENTIFIED
    if present(ctx.get("trigger_id")):
        return AUTOMATIC
    if present(ctx.get("originating_operator")):
        # Deferred: the rehearsal module loads the agent package.
        from oc8.agent.rehearsal import withholds_personal_accounts

        if await withholds_personal_accounts(db, run):
            return UNIDENTIFIED  # a colleague wrote the case the starter runs
        return await _by_subject(db, run, str(ctx["originating_operator"]))
    return await _member(db, run, ctx.get("on_behalf_of"))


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
    return await _member(db, run, owner.id)


async def _stamped(db: AsyncSession, run: m.AgentRun, stamp: object) -> Asker:
    if not isinstance(stamp, Mapping):
        return UNIDENTIFIED
    if stamp.get("kind") == "automatic":
        return AUTOMATIC
    if stamp.get("kind") == "person":
        return await _member(db, run, stamp.get("member_id"))
    return UNIDENTIFIED


async def _member(db: AsyncSession, run: m.AgentRun, raw: object) -> Asker:
    """The live member of the run's own organisation with this id."""
    member_id = await _active(db, run.tenant_id, uuid_or_none(raw))
    return Asker("person", member_id) if member_id is not None else UNIDENTIFIED


async def _by_subject(db: AsyncSession, run: m.AgentRun, subject: str) -> Asker:
    # Deferred: scope loads the permission catalogue.
    from oc8.authz.scope import _member_by_subject

    member = await _member_by_subject(db, run.tenant_id, subject)
    return Asker("person", member.id) if member is not None else UNIDENTIFIED
