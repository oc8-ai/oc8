"""`/copilot/*` -- the calling member's own Copilot layer (design §7a, §9).

There is deliberately no way to address another member: every route reads
`actor.member.id`, and a foreign id is 404, never 403. (The human-reviewed
proposal API lives next door in `copilot.py`.)"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select, text

from oc8 import models as m
from oc8.agent.assistant import OSCAR_NAME, get_or_create_assistant
from oc8.agents.versioning import pinned_version_no
from oc8.api.deps import DbSession, require_departmental, require_permission
from oc8.api.v1._chat_common import actor_viewer, session_detail
from oc8.api.v1.run import reader_doors_of, run_to_dto
from oc8.authz.permissions import AGENT, COPILOT_USE, VIEW, perm
from oc8.authz.scope import HumanActor
from oc8.channels.binding import own_links
from oc8.channels.registry import label_of
from oc8.chat.main import MemberGone, get_or_create_main_session
from oc8.copilot import followups as fu
from oc8.copilot import member_skills as ms
from oc8.copilot import notes as nt
from oc8.copilot import profile as pr
from oc8.copilot import responsibilities as rs
from oc8.data_rights.pins import closed_duties
from oc8.data_rights.results import hidden_runs
from oc8.db.once import each_query_once
from oc8.learning import proposals as lp
from oc8.memory.router import MemoryWriteError, local_model_only, title_of
from oc8.realtime.emit import publish_copilot_changed
from oc8.schemas.dto import (
    ChatSessionDTO,
    CopilotMySkillsDTO,
    CopilotNoteDTO,
    CopilotOrganisationSkillDTO,
    CopilotOwnSkillDTO,
    CopilotProfileDTO,
    FollowupDTO,
    ResponsibilityDTO,
    RunDTO,
)
from oc8.schemas.requests import (
    CopilotNoteCreateRequest,
    CopilotNoteUpdateRequest,
    CopilotSkillChoiceRequest,
    CreateCopilotOwnSkillRequest,
    UpdateCopilotOwnSkillRequest,
    UpdateCopilotProfileRequest,
    UpdateResponsibilityRequest,
)
from oc8.triggers.zones import organisation_timezone

router = APIRouter(dependencies=[Depends(require_permission(COPILOT_USE))])
Actor = Annotated[
    HumanActor,
    Depends(require_departmental(perm(AGENT, VIEW), or_tenant_wide=COPILOT_USE)),
]


async def _profile_dto(db: DbSession, actor: HumanActor) -> CopilotProfileDTO:
    tenant = actor.principal.tenant_id
    assistant = await get_or_create_assistant(db, tenant_id=tenant)
    p = await pr.get_or_create_profile(db, tenant_id=tenant, member_id=actor.member.id)
    status_, count = await pr.computed_status(
        db, tenant_id=tenant, member_id=actor.member.id, assistant_id=assistant.id
    )
    return CopilotProfileDTO(
        # Oscar for everyone, whatever an old row still holds.
        display_name=OSCAR_NAME,
        avatar=p.avatar,
        paused_at=p.paused_at,
        status=status_,
        active_count=count,
        agent_id=str(assistant.id),
        channel=p.channel,
        channel_label=label_of(p.channel) if p.channel else None,
        timezone=p.timezone,
    )


def _responsibility_dto(r: m.Responsibility, *, blocked: bool) -> ResponsibilityDTO:
    return ResponsibilityDTO(
        id=str(r.id),
        title="" if blocked else r.title,
        goal="" if blocked else r.goal,
        state=r.state,
        next_step="" if blocked else r.next_step,
        hidden_because="blocked" if blocked else None,
        notify_rule=r.notify_rule,
        origin_channel=r.origin_channel,
        last_update_at=r.last_update_at,
        created_at=r.created_at,
        chat_session_id=str(r.chat_session_id),
    )


@router.get("/copilot/profile", response_model=CopilotProfileDTO)
async def get_profile(db: DbSession, actor: Actor) -> CopilotProfileDTO:
    dto = await _profile_dto(db, actor)
    await db.commit()
    return dto


@router.get("/copilot/main-session", response_model=ChatSessionDTO)
async def get_main_session(db: DbSession, actor: Actor) -> ChatSessionDTO:
    """The caller's main conversation, created on first use."""
    tenant = actor.principal.tenant_id
    assistant = await get_or_create_assistant(db, tenant_id=tenant)
    try:
        session = await get_or_create_main_session(
            db, tenant_id=tenant, member_id=actor.member.id, assistant_id=assistant.id
        )
    except MemberGone as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "member not found") from exc
    dto = await session_detail(db, viewer=await actor_viewer(db, actor), session=session)
    await db.commit()
    return dto


@router.patch("/copilot/profile", response_model=CopilotProfileDTO)
async def patch_profile(
    body: UpdateCopilotProfileRequest, db: DbSession, actor: Actor
) -> CopilotProfileDTO:
    """The messenger for the caller's notices and approvals, and their time zone."""
    tenant = actor.principal.tenant_id
    if not body.model_fields_set:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "nothing to change")
    profile = await pr.get_or_create_profile(db, tenant_id=tenant, member_id=actor.member.id)
    if "channel" in body.model_fields_set:
        if body.channel is not None:
            links = await own_links(db, tenant_id=tenant, member_id=actor.member.id)
            if body.channel not in {link.channel for link in links}:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT, "you have no messenger linked there"
                )
        profile.channel = body.channel
    if "timezone" in body.model_fields_set:
        profile.timezone = body.timezone
    await db.flush()
    dto = await _profile_dto(db, actor)
    await db.commit()
    await publish_copilot_changed(tenant, member_id=actor.member.id, kind="profile")
    return dto


@router.post("/copilot/pause", response_model=CopilotProfileDTO)
async def post_pause(db: DbSession, actor: Actor) -> CopilotProfileDTO:
    tenant = actor.principal.tenant_id
    await pr.pause(db, tenant_id=tenant, member_id=actor.member.id)
    dto = await _profile_dto(db, actor)
    await db.commit()
    await publish_copilot_changed(tenant, member_id=actor.member.id, kind="profile")
    return dto


@router.post("/copilot/resume", response_model=CopilotProfileDTO)
async def post_resume(db: DbSession, actor: Actor) -> CopilotProfileDTO:
    tenant = actor.principal.tenant_id
    await pr.resume(db, tenant_id=tenant, member_id=actor.member.id)
    await db.commit()
    # The commit ends the transaction-local tenant binding (chat/service.py
    # idiom); catch_up re-binds after each of its own commits.
    await db.execute(text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant)})
    await fu.catch_up(db, tenant_id=tenant, member_id=actor.member.id)
    dto = await _profile_dto(db, actor)
    await db.commit()
    await publish_copilot_changed(tenant, member_id=actor.member.id, kind="profile")
    return dto


@router.get("/copilot/responsibilities", response_model=list[ResponsibilityDTO])
async def list_responsibilities(
    db: DbSession, actor: Actor, state: str | None = None
) -> list[ResponsibilityDTO]:
    states = [s.strip() for s in state.split(",") if s.strip()] if state else None
    rows = await rs.list_responsibilities(
        db, tenant_id=actor.principal.tenant_id, member_id=actor.member.id, states=states
    )
    closed = await closed_duties(db, rows, tenant_id=actor.principal.tenant_id)
    return [_responsibility_dto(r, blocked=r.id in closed) for r in rows]


@router.patch("/copilot/responsibilities/{responsibility_id}", response_model=ResponsibilityDTO)
async def patch_responsibility(
    responsibility_id: uuid.UUID,
    body: UpdateResponsibilityRequest,
    db: DbSession,
    actor: Actor,
) -> ResponsibilityDTO:
    tenant = actor.principal.tenant_id
    try:
        if body.state == "done" or body.state == "cancelled":
            r = await rs.close_responsibility(
                db,
                tenant_id=tenant,
                member_id=actor.member.id,
                responsibility_id=responsibility_id,
                state=body.state,
                reason=body.reason,
                actor_agent_id=None,
                member_subject=actor.member.subject,
            )
        else:
            r = await rs.update_responsibility(
                db,
                tenant_id=tenant,
                member_id=actor.member.id,
                responsibility_id=responsibility_id,
                state=body.state,
            )
    except rs.ResponsibilityError as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in str(exc)
            else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        raise HTTPException(code, str(exc)) from exc
    await db.refresh(r)  # `updated_at` is the database's
    dto = _responsibility_dto(r, blocked=bool(await closed_duties(db, [r], tenant_id=tenant)))
    await db.commit()
    await publish_copilot_changed(tenant, member_id=actor.member.id, kind="responsibility")
    return dto


@router.get("/copilot/followups", response_model=list[FollowupDTO])
async def list_followups(db: DbSession, actor: Actor) -> list[FollowupDTO]:
    tenant = actor.principal.tenant_id
    triggers = await fu.list_followups(db, tenant_id=tenant, member_id=actor.member.id)
    duties = await rs.list_responsibilities(db, tenant_id=tenant, member_id=actor.member.id)
    closed = await closed_duties(db, duties, tenant_id=tenant)
    titles = {r.id: r.title for r in duties if r.id not in closed}
    return [
        FollowupDTO(
            id=str(t.id),
            responsibility_id=str(t.responsibility_id),
            responsibility_title=titles.get(t.responsibility_id, "") if t.responsibility_id else "",
            kind=t.kind,
            cron_expression=t.cron_expression,
            timezone=t.timezone,
            next_run_at=t.next_run_at,
            ends_at=t.ends_at,
            enabled=t.enabled,
            last_skip_reason=t.last_skip_reason,
            hidden_because="blocked" if t.responsibility_id in closed else None,
        )
        for t in triggers
    ]


@router.delete("/copilot/followups/{trigger_id}", status_code=status.HTTP_204_NO_CONTENT)
async def end_followup(trigger_id: uuid.UUID, db: DbSession, actor: Actor) -> Response:
    tenant = actor.principal.tenant_id
    if not await fu.cancel_followup(
        db, tenant_id=tenant, member_id=actor.member.id, trigger_id=trigger_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "follow-up not found")
    await db.commit()
    await publish_copilot_changed(tenant, member_id=actor.member.id, kind="followup")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/copilot/delegations", response_model=list[RunDTO])
async def list_delegations(
    request: Request, db: DbSession, actor: Actor, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> list[RunDTO]:
    """Runs of other agents that started from one of the caller's Oscar chats."""
    tenant = actor.principal.tenant_id
    assistant = await get_or_create_assistant(db, tenant_id=tenant)
    sessions = list(
        (
            await db.execute(
                select(m.ChatSession.id).where(
                    m.ChatSession.tenant_id == tenant,
                    m.ChatSession.member_id == actor.member.id,
                    m.ChatSession.agent_id == assistant.id,
                )
            )
        ).scalars()
    )
    if not sessions:
        return []
    rows = (
        (
            await db.execute(
                select(m.AgentRun)
                .where(
                    m.AgentRun.tenant_id == tenant,
                    m.AgentRun.agent_id != assistant.id,
                    m.AgentRun.context["chat_session_id"].astext.in_([str(s) for s in sessions]),
                )
                .order_by(m.AgentRun.created_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    hidden = await hidden_runs(db, rows, member_id=actor.member.id)
    doors = await reader_doors_of(request, db, actor, rows)
    with each_query_once(db):
        return [
            run_to_dto(
                run, agent_version_no=await pinned_version_no(db, run), hidden=run.id in hidden
            ).model_copy(update=doors[run.id])
            for run in rows
        ]


@router.get("/copilot/notes", response_model=list[CopilotNoteDTO])
async def list_notes(db: DbSession, actor: Actor) -> list[CopilotNoteDTO]:
    tenant = actor.principal.tenant_id
    assistant = await get_or_create_assistant(db, tenant_id=tenant)
    rows = await nt.list_notes(
        db, tenant_id=tenant, member_id=actor.member.id, assistant_id=assistant.id
    )
    return await _note_dtos(db, actor, rows)


async def _zone(db: DbSession, actor: HumanActor) -> ZoneInfo:
    """Where a note's last day ends, for the page as for Oscar."""
    return ZoneInfo(await organisation_timezone(db, actor.principal.tenant_id))


async def _note_dtos(
    db: DbSession, actor: HumanActor, notes: Collection[m.MemoryRecord]
) -> list[CopilotNoteDTO]:
    """The caller's own notes, as the page shows them."""
    hidden = await nt.hidden_notes(db, actor.principal.tenant_id, notes)
    only_when_needed = await nt.only_when_needed(db, notes, member_id=actor.member.id)
    oscar = await get_or_create_assistant(db, tenant_id=actor.principal.tenant_id)
    not_given = await local_model_only(db, oscar, notes)
    # What a hidden one may hold would tell of its text.
    only_when_needed -= hidden
    not_given -= hidden
    zone = await _zone(db, actor)
    return [
        CopilotNoteDTO(
            id=str(note.id),
            # The title may be the first line.
            content="" if note.id in hidden else note.content,
            title="" if note.id in hidden else title_of(note),
            hidden="blocked" if note.id in hidden else None,
            created_at=note.created_at,
            status=note.status,
            origin=note.origin,
            archived=note.archived_at is not None,
            kind=note.kind,
            expires_at=note.expires_at,
            last_day=nt.last_day(note.expires_at, zone) if note.expires_at else None,
            written_by_me=nt.written_by_member(note),
            only_when_needed=note.id in only_when_needed,
            local_model_only=note.id in not_given,
        )
        for note in notes
    ]


@asynccontextmanager
async def _note_errors(db: DbSession, actor: HumanActor) -> AsyncIterator[None]:
    """`copilot.notes`' refusals as HTTP, each with a `code` for the page to say it by.
    What was not saved because of notes of the caller's names them, for the page to let
    them decide."""

    def refused(
        code: int, name: str, exc: Exception, notes: Sequence[object] = ()
    ) -> HTTPException:
        return HTTPException(code, {"code": name, "message": str(exc), "notes": list(notes)})

    try:
        yield
    except nt.UnknownNote as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "note not found") from exc
    except nt.NotSaved as exc:
        notes = [
            note.model_dump(mode="json", by_alias=True)
            for note in await _note_dtos(db, actor, exc.notes)
        ]
        raise refused(status.HTTP_409_CONFLICT, exc.code, exc, notes) from exc
    except (nt.NoteBusy, nt.NoteBlocked, nt.NewerNoteBlocked) as exc:
        raise refused(status.HTTP_409_CONFLICT, exc.code, exc) from exc
    except lp.ProposalConflict as exc:
        raise refused(status.HTTP_409_CONFLICT, "note_changed", exc) from exc
    except lp.LessonTooLong as exc:
        raise refused(status.HTTP_422_UNPROCESSABLE_ENTITY, "lesson_too_long", exc) from exc
    except MemoryWriteError as exc:
        raise refused(status.HTTP_422_UNPROCESSABLE_ENTITY, exc.code, exc) from exc


@router.post("/copilot/notes", response_model=CopilotNoteDTO, status_code=status.HTTP_201_CREATED)
async def create_note(
    body: CopilotNoteCreateRequest, db: DbSession, actor: Actor
) -> CopilotNoteDTO:
    """The caller writes a note in Oscar's memory of them (`copilot.notes.save_note`)."""
    assistant = await get_or_create_assistant(db, tenant_id=actor.principal.tenant_id)
    async with _note_errors(db, actor):
        note = await nt.save_note(
            db,
            agent=assistant,
            member_id=actor.member.id,
            content=body.content,
            kind=body.kind,
            title=body.title,
            expires_at=nt.end_of(body.last_day, await _zone(db, actor)) if body.last_day else None,
            replaces=body.replaces,
            keep_both=body.keep_both,
        )
    [dto] = await _note_dtos(db, actor, [note])
    await db.commit()
    return dto


async def _my_note(
    db: DbSession, actor: HumanActor, note_id: uuid.UUID, *, unread: bool = False
) -> tuple[m.Agent, m.MemoryRecord]:
    """Oscar and the caller's own note `note_id`; another member's note
    is 404, like a missing one. One whose text is hidden from them is 409,
    unless what they do needs no reading (`unread`)."""
    tenant = actor.principal.tenant_id
    assistant = await get_or_create_assistant(db, tenant_id=tenant)
    note = await nt.member_note(
        db,
        tenant_id=tenant,
        member_id=actor.member.id,
        assistant_id=assistant.id,
        note_id=note_id,
    )
    if note is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "note not found")
    if not unread:
        async with _note_errors(db, actor):
            await nt.refuse_hidden(db, tenant, [note])
    return assistant, note


@router.patch("/copilot/notes/{note_id}", response_model=CopilotNoteDTO)
async def update_note(
    note_id: uuid.UUID, body: CopilotNoteUpdateRequest, db: DbSession, actor: Actor
) -> CopilotNoteDTO:
    """Change one of the caller's own notes (`copilot.notes.edit_note`)."""
    assistant, note = await _my_note(db, actor, note_id)
    sent = body.model_fields_set
    async with _note_errors(db, actor):
        end = nt.end_of(body.last_day, await _zone(db, actor)) if body.last_day else None
        await nt.edit_note(
            db,
            agent=assistant,
            note=note,
            member_id=actor.member.id,
            content=body.content,
            kind=body.kind,
            title=body.title if "title" in sent else nt.UNSET,
            expires_at=end if "last_day" in sent else nt.UNSET,
        )
    [dto] = await _note_dtos(db, actor, [note])
    await db.commit()
    return dto


@router.post("/copilot/notes/{note_id}/restore", response_model=CopilotNoteDTO)
async def restore_note(note_id: uuid.UUID, db: DbSession, actor: Actor) -> CopilotNoteDTO:
    """Bring back one of the caller's archived notes; any other live version
    of it is archived (`learning.proposals.restore_record`)."""
    _assistant, note = await _my_note(db, actor, note_id)
    async with _note_errors(db, actor):
        await nt.restore_note(db, note=note, member_id=actor.member.id)
    [dto] = await _note_dtos(db, actor, [note])
    await db.commit()
    return dto


@router.post("/copilot/notes/{note_id}/accept", response_model=CopilotNoteDTO)
async def accept_note(note_id: uuid.UUID, db: DbSession, actor: Actor) -> CopilotNoteDTO:
    """Accept a lesson Oscar proposed to the caller: it takes effect."""
    _assistant, note = await _my_note(db, actor, note_id)
    async with _note_errors(db, actor):
        await nt.accept_note(db, note=note, member_id=actor.member.id)
    [dto] = await _note_dtos(db, actor, [note])
    await db.commit()
    return dto


@router.post("/copilot/notes/{note_id}/reject", response_model=CopilotNoteDTO)
async def reject_note(note_id: uuid.UUID, db: DbSession, actor: Actor) -> CopilotNoteDTO:
    """Reject a lesson Oscar proposed to the caller: kept, never used."""
    _assistant, note = await _my_note(db, actor, note_id, unread=True)
    async with _note_errors(db, actor):
        await nt.reject_note(db, note=note)
    [dto] = await _note_dtos(db, actor, [note])
    await db.commit()
    return dto


@router.delete("/copilot/notes/{note_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_note(note_id: uuid.UUID, db: DbSession, actor: Actor) -> Response:
    tenant = actor.principal.tenant_id
    assistant = await get_or_create_assistant(db, tenant_id=tenant)
    async with _note_errors(db, actor):
        if not await nt.delete_note(
            db,
            tenant_id=tenant,
            member_id=actor.member.id,
            assistant_id=assistant.id,
            note_id=note_id,
        ):
            raise nt.UnknownNote
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---- The member's own skill set (`oc8.copilot.member_skills`) ----

#: What a person is told when their skill cannot be stored.
_SKILL_ERRORS = {
    "name_invalid": "Give the skill a name of up to 80 characters.",
    "name_taken": "You already have a skill with this name.",
    "description_too_long": "Keep the description to 300 characters.",
    "instructions_invalid": "Write the instructions, up to 20,000 characters.",
    "too_many": f"You can keep up to {ms.MAX_OWN_SKILLS} skills of your own.",
}


def _own_skill_dto(skill: m.CopilotMemberSkill) -> CopilotOwnSkillDTO:
    return CopilotOwnSkillDTO(
        id=str(skill.id),
        name=skill.name,
        description=skill.description,
        instructions=skill.instructions,
        enabled=skill.enabled,
        updated_at=skill.updated_at,
    )


def _skill_refused(err: ms.MemberSkillError) -> HTTPException:
    code = status.HTTP_409_CONFLICT if err.code in ("name_taken", "too_many") else 422
    return HTTPException(code, {"error": err.code, "message": _SKILL_ERRORS[err.code]})


async def _my_skills(db: DbSession, actor: HumanActor) -> CopilotMySkillsDTO:
    tenant, member = actor.principal.tenant_id, actor.member.id
    choices = await ms.list_organisation_choices(db, tenant_id=tenant, member_id=member)
    own = await ms.list_own_skills(db, tenant_id=tenant, member_id=member)
    return CopilotMySkillsDTO(
        organisation=[
            CopilotOrganisationSkillDTO(
                skill_id=str(c.skill_id),
                name=c.name,
                description=c.description,
                systems=list(c.systems),
                state=c.state,
            )
            for c in choices
        ],
        own=[_own_skill_dto(s) for s in own],
        max_own=ms.MAX_OWN_SKILLS,
    )


@router.get("/copilot/skills", response_model=CopilotMySkillsDTO)
async def list_my_skills(db: DbSession, actor: Actor) -> CopilotMySkillsDTO:
    """The organisation's skills as the caller's Oscar stands to each, and
    the skills the caller wrote."""
    out = await _my_skills(db, actor)
    await db.commit()
    return out


@router.put("/copilot/skills/organisation/{skill_id}", response_model=CopilotMySkillsDTO)
async def choose_organisation_skill(
    skill_id: uuid.UUID, body: CopilotSkillChoiceRequest, db: DbSession, actor: Actor
) -> CopilotMySkillsDTO:
    """Switch an organisation skill on or off for the caller's own Oscar."""
    if not await ms.choose_organisation_skill(
        db,
        tenant_id=actor.principal.tenant_id,
        member_id=actor.member.id,
        skill_id=skill_id,
        enabled=body.enabled,
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "skill not found")
    out = await _my_skills(db, actor)
    await db.commit()
    return out


@router.post(
    "/copilot/skills/own",
    response_model=CopilotOwnSkillDTO,
    status_code=status.HTTP_201_CREATED,
)
async def create_own_skill(
    body: CreateCopilotOwnSkillRequest, db: DbSession, actor: Actor
) -> CopilotOwnSkillDTO:
    try:
        skill = await ms.create_own_skill(
            db,
            tenant_id=actor.principal.tenant_id,
            member_id=actor.member.id,
            name=body.name,
            description=body.description,
            instructions=body.instructions,
        )
    except ms.MemberSkillError as err:
        raise _skill_refused(err) from err
    out = _own_skill_dto(skill)
    await db.commit()
    return out


async def _own_or_404(
    db: DbSession, actor: HumanActor, skill_id: uuid.UUID
) -> m.CopilotMemberSkill:
    skill = await ms.get_own_skill(
        db, tenant_id=actor.principal.tenant_id, member_id=actor.member.id, skill_id=skill_id
    )
    if skill is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "skill not found")
    return skill


@router.patch("/copilot/skills/own/{skill_id}", response_model=CopilotOwnSkillDTO)
async def update_own_skill(
    skill_id: uuid.UUID, body: UpdateCopilotOwnSkillRequest, db: DbSession, actor: Actor
) -> CopilotOwnSkillDTO:
    skill = await _own_or_404(db, actor, skill_id)
    try:
        await ms.update_own_skill(
            db,
            skill,
            name=body.name,
            description=body.description,
            instructions=body.instructions,
            enabled=body.enabled,
        )
    except ms.MemberSkillError as err:
        raise _skill_refused(err) from err
    await db.refresh(skill)
    out = _own_skill_dto(skill)
    await db.commit()
    return out


@router.delete("/copilot/skills/own/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_own_skill(skill_id: uuid.UUID, db: DbSession, actor: Actor) -> Response:
    skill = await _own_or_404(db, actor, skill_id)
    await db.delete(skill)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
