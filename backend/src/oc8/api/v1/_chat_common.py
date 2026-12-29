"""What the chat routers share: how a chat is serialized, who the caller is to
the context registry, and the owner-only session gate."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.v1._serializers import question_dtos
from oc8.authz.scope import HumanActor
from oc8.chat.context.base import Viewer, viewer_for_member
from oc8.chat.context.things import Things
from oc8.chat.main import MainSessionKept, refuse_if_main
from oc8.chat.projects import pinned_refs_for_viewer
from oc8.chat.service import active_runs_for_session, get_session, parked_session_question
from oc8.data_rights.results import asked_of_another, may_see_content
from oc8.modelrouter.levels import as_level
from oc8.runtime.cancellation import StopRequest, stop_fields, stop_requests
from oc8.runtime.person import may_answer_its_question
from oc8.schemas.dto import ActiveRunDTO, ChatSessionDTO, ContextRefViewDTO, PendingQuestionDTO
from oc8.workspace.queue import asked_of_the_department


def session_dto(
    session: m.ChatSession,
    *,
    active_runs: Sequence[m.AgentRun] = (),
    read_only: bool = False,
    pending_question: PendingQuestionDTO | None = None,
    stops: Mapping[uuid.UUID, StopRequest] | None = None,
) -> ChatSessionDTO:
    return ChatSessionDTO(
        id=str(session.id),
        agent_id=str(session.agent_id),
        title=session.title,
        created_at=session.created_at.isoformat(),
        last_message_at=session.last_message_at.isoformat() if session.last_message_at else None,
        model_override_id=str(session.model_override_id) if session.model_override_id else None,
        kind=getattr(session, "kind", "chat") or "chat",
        active_runs=[
            ActiveRunDTO(
                run_id=str(run.id),
                reply_to_id=(run.context or {}).get("reply_to_message_id"),
                state=run.state,
                **stop_fields((stops or {}).get(run.id)),
            )
            for run in active_runs
        ],
        read_only=read_only,
        pending_question=pending_question,
        task_id=str(session.task_id) if session.task_id else None,
        project_id=str(session.project_id) if session.project_id else None,
        pinned=bool(session.pinned),
        mode=session.mode,
        effort=as_level(session.effort),
        current_leaf_id=str(session.current_leaf_id) if session.current_leaf_id else None,
        temporary=bool(session.temporary),
        main=bool(session.main),
    )


async def may_answer_in_chat(
    db: AsyncSession, session: m.ChatSession, run: m.AgentRun, member: m.OrgMember
) -> bool:
    """Whether `member` answers what `run` asks in this chat: the answer route's
    rule, and what the chat says before anybody tries."""
    return (
        session.member_id == member.id
        and may_answer_its_question(run.context or {}, member)
        and not await asked_of_another(db, run.id, member.id)
    )


async def pending_question(
    db: AsyncSession, session: m.ChatSession, runs: Sequence[m.AgentRun], member: m.OrgMember
) -> PendingQuestionDTO | None:
    """What the session's active run is parked on, for the question card, and
    whether `member` may answer it here."""
    parked = await parked_session_question(db, runs=runs)
    if parked is None:
        return None
    run, clarification = parked
    may_answer = await may_answer_in_chat(db, session, run, member)
    hidden = not may_answer and (
        await asked_of_another(db, run.id, member.id)
        or not await may_see_content(db, run, member_id=member.id)
    )
    return PendingQuestionDTO(
        clarification_id=str(clarification.id),
        run_id=str(run.id),
        text="" if hidden else clarification.question,
        questions=[] if hidden else question_dtos((run.context or {}).get("pending_questions")),
        content_hidden=hidden,
        may_answer=may_answer,
        answered_in_inbox=await asked_of_the_department(db, run.agent_id),
    )


async def actor_viewer(db: AsyncSession, actor: HumanActor) -> Viewer:
    """The caller, with the role on THIS request's token (never a stored one)."""
    return await viewer_for_member(db, actor.member, token_role=actor.principal.role)


async def ref_views(
    db: AsyncSession,
    viewer: Viewer,
    refs: Sequence[Mapping[str, Any]],
    things: Things | None = None,
) -> list[ContextRefViewDTO]:
    """Stored pins as `viewer` sees them now."""
    views = await pinned_refs_for_viewer(
        db, viewer=viewer, refs=[r for r in refs if isinstance(r, Mapping)], things=things
    )
    return [
        ContextRefViewDTO(
            kind=v.kind, id=v.id, label=v.label, available=v.available, not_read=v.not_read
        )
        for v in views
    ]


async def session_detail(
    db: AsyncSession, *, viewer: Viewer, session: m.ChatSession, read_only: bool = False
) -> ChatSessionDTO:
    """One chat in full: the runs still answering it (so a page knows which
    run to watch), the question one is parked on, and its pins re-checked for
    `viewer`. Every route that answers with a single chat answers with this,
    so a cache write from any of them keeps the run watcher."""
    runs = await active_runs_for_session(db, tenant_id=session.tenant_id, session_id=session.id)
    # A reader (read-only share) sees no parked question and never the label the
    # owner stored for a pin the reader cannot open.
    dto = session_dto(
        session,
        active_runs=runs,
        read_only=read_only,
        pending_question=None
        if read_only
        else await pending_question(db, session, runs, viewer.member),
        # A stop on its way (`Wird gestoppt …`) survives a reload.
        stops=await stop_requests(db, [r.id for r in runs]),
    )
    pins = await ref_views(db, viewer, list(session.pinned_refs or []))
    if read_only:
        pins = [p if p.available else p.model_copy(update={"label": ""}) for p in pins]
    return dto.model_copy(update={"pinned_refs": pins})


async def session_owned_by_caller(
    session_id: uuid.UUID, db: AsyncSession, actor: HumanActor
) -> m.ChatSession:
    """A chat is its member's alone: reading it, writing in it, rating an
    answer or rearranging it. No permission opens somebody else's, chats with
    Oscar included (`copilot.privacy`); it is the same 404 as no chat at all."""
    session = await get_session(db, tenant_id=actor.principal.tenant_id, session_id=session_id)
    if session is None or session.member_id != actor.member.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "chat session not found")
    return session


def refuse_if_temporary(session: m.ChatSession, what: str) -> None:
    """409 for what would keep something of a temporary chat (spec §5.6):
    rating an answer, naming, pinning or exporting it, moving it into a
    project."""
    if session.temporary:
        raise HTTPException(status.HTTP_409_CONFLICT, f"a temporary chat cannot {what}")


def refuse_for_main(session: m.ChatSession, what: str) -> None:
    """409 for what the main conversation cannot do (`oc8.chat.main`)."""
    try:
        refuse_if_main(session, what)
    except MainSessionKept as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
