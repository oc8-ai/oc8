"""Map ORM rows to the frontend-facing DTOs (src/lib/*.ts shapes)."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import not_, select

from oc8 import models as m
from oc8.agents.pause import is_paused
from oc8.agents.versioning import version_meta, version_payload
from oc8.approvals.content import kept_from
from oc8.approvals.repo import RULE_LIMIT_KEY, SYSTEM_CHANGED, direct_access_owner
from oc8.authz.permissions import PERSONAL_OWNER_PERMISSIONS
from oc8.capas.i18n import translations_for
from oc8.copilot.privacy import cards_of_others_chats
from oc8.data_rights.results import hidden_among, tasks_hidden
from oc8.db.lists import one_of
from oc8.knowledge.access_report import AccessReport
from oc8.knowledge.browse import BrowseListing
from oc8.knowledge.chunks import ChunkRow, DocumentSummary
from oc8.knowledge.ingest import ACCESS_SWEEP_JOB
from oc8.knowledge.retrieval import SimilarChunkRow
from oc8.modelrouter.registry import canonical_provider
from oc8.modelrouter.speech import capability_of
from oc8.models.core import DEPARTMENT_KIND_STANDARD
from oc8.oauth import certificates
from oc8.schemas.dto import (
    AccessReportDTO,
    ActivityDTO,
    AgentDTO,
    AgentVersionDTO,
    AgentVersionSummaryDTO,
    ApprovalDTO,
    ApprovalOptionDTO,
    BrowseEntryDTO,
    BrowseListingDTO,
    ClarificationDTO,
    DataSourceDTO,
    DepartmentDTO,
    DirectAccessAgentDTO,
    DirectAccessChosenAgentDTO,
    DirectAccessInfoDTO,
    HeldFileDTO,
    HiddenAccessDTO,
    IngestionJobDTO,
    IntegrationDTO,
    KbChunkDTO,
    KnowledgeBaseDTO,
    KnowledgeDocumentDTO,
    MemberDTO,
    ModelDTO,
    OAuthConnectionDTO,
    QuestionDTO,
    QuestionOptionDTO,
    RecordLinkDTO,
    SeatDTO,
    SimilarChunkDTO,
    SkillDTO,
    SyncRunDTO,
    TaskBoardRowDTO,
    TaskDTO,
    TestSummaryDTO,
)
from oc8.skills.shipped import is_customized
from oc8.workspace import tasks as _workspace_tasks

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.ext.asyncio import AsyncSession

    from oc8.authz.scope import DecisionActor
    from oc8.workspace.members import MemberRow, Seat
    from oc8.workspace.queue import ClarificationRow
    from oc8.workspace.tasks import TaskRow

# Backend lifecycle status -> the five UI states the office view renders.
# "idle" is enabled-but-not-executing (distinct from "running", which is
# reserved for a run actually in flight) -- see agent.status writes in
# oc8/runtime/executor.py, which only sets "running" once execution begins.
AGENT_STATUS_TO_UI = {
    "running": "running",
    "idle": "waiting_for_task",
    "waiting_for_approval": "warning",
    "pending_approval": "warning",
    "paused": "paused",
    "stopped": "paused",
    "error": "error",
}
#: Re-exported from `workspace.tasks`, which owns it -- see that module for why.
TASK_STATE_TO_COLUMN = _workspace_tasks.TASK_STATE_TO_COLUMN


def _i18n_str(i18n: Any, field: str) -> dict[str, str]:
    """Pull `{locale: str}` for one field out of `{de: {field: …}}`."""
    if not isinstance(i18n, dict):
        return {}
    out: dict[str, str] = {}
    for locale, block in i18n.items():
        if isinstance(block, dict):
            value = block.get(field)
            if isinstance(value, str) and value:
                out[str(locale)] = value
    return out


def _i18n_str_list(i18n: Any, field: str) -> dict[str, list[str]]:
    """Pull `{locale: [str, …]}` for one field out of `{de: {field: […]}}`."""
    if not isinstance(i18n, dict):
        return {}
    out: dict[str, list[str]] = {}
    for locale, block in i18n.items():
        if isinstance(block, dict):
            value = block.get(field)
            if isinstance(value, list) and all(isinstance(v, str) for v in value):
                out[str(locale)] = list(value)
    return out


def agent_to_dto(a: m.Agent) -> AgentDTO:
    p: dict[str, Any] = a.presentation or {}
    i18n = p.get("i18n")
    return AgentDTO(
        id=str(a.id),
        name=a.name,
        role=a.role_title,
        llm=p.get("llm", ""),
        provider=p.get("provider", ""),
        status=AGENT_STATUS_TO_UI.get(a.status, "running"),
        awaiting_hire_approval=a.status == "pending_approval",
        paused=is_paused(a),
        pause_reason=a.pause_reason,
        tools=p.get("tools", []),
        last_action=p.get("last_action", ""),
        last_run=p.get("last_run", ""),
        tasks_today=p.get("tasks_today", 0),
        guardrails=p.get("guardrails", []),
        schedule=p.get("schedule", ""),
        avatar_color=p.get("avatar_color", ""),
        department_id=str(a.department_id) if a.department_id else None,
        model_config_id=str(a.model_config_id) if a.model_config_id else None,
        is_lead=a.is_team_lead,
        prompt_starters=[str(s) for s in (p.get("prompt_starters") or [])],
        deleted_at=a.deleted_at.isoformat() if a.deleted_at else None,
        role_translations=_i18n_str(i18n, "role"),
        last_action_translations=_i18n_str(i18n, "last_action"),
        last_run_translations=_i18n_str(i18n, "last_run"),
        schedule_translations=_i18n_str(i18n, "schedule"),
        mission_translations=_i18n_str(i18n, "mission"),
        guardrails_translations=_i18n_str_list(i18n, "guardrails"),
    )


#: What a reader who is not the owner's seat never sees of a personal agent
#: (`departments.repo.personal_content_hidden`): its instructions and what it
#: did. Everything else -- name, role, status, tools and policy, autonomy,
#: version numbers, sampling knobs -- is metadata and stays.
_AGENT_CONTENT_BLANKS: dict[str, object] = {
    "last_action": "",
    "last_action_translations": {},
    "last_run": "",
    "last_run_translations": {},
    "prompt_starters": [],
    "guardrails": [],
    "guardrails_translations": {},
    "mission_translations": {},
}


def without_agent_content[D: AgentDTO](dto: D) -> D:
    """`dto` with the agent's content fields blank -- `mission` too, on the
    detail DTO that carries it. The one blanking every reader of a personal
    agent's metadata goes through."""
    update = dict(_AGENT_CONTENT_BLANKS)
    if "mission" in type(dto).model_fields:
        update["mission"] = ""
    return dto.model_copy(update=update)


def department_to_dto(d: m.Department) -> DepartmentDTO:
    p: dict[str, Any] = d.presentation or {}
    i18n = p.get("i18n")
    return DepartmentDTO(
        id=str(d.id),
        name=d.name,
        icon=p.get("icon", "support"),
        goal=d.goal or "",
        okr=p.get("okr", ""),
        kpi_label=p.get("kpi_label", ""),
        kpi_value=p.get("kpi_value", ""),
        activity=p.get("activity", 0),
        accent=p.get("accent", ""),
        prompt_caching_enabled=d.prompt_caching_enabled,
        kind=d.kind or DEPARTMENT_KIND_STANDARD,
        deleted_at=d.deleted_at.isoformat() if d.deleted_at else None,
        name_translations=_i18n_str(i18n, "name"),
        goal_translations=_i18n_str(i18n, "goal"),
        okr_translations=_i18n_str(i18n, "okr"),
        kpi_label_translations=_i18n_str(i18n, "kpi_label"),
    )


def task_to_dto(t: m.Task) -> TaskDTO:
    payload: dict[str, Any] = t.payload or {}
    i18n = payload.get("i18n")
    return TaskDTO(
        id=str(t.id),
        department_id=str(t.department_id),
        title=t.title,
        agent_id=str(t.assigned_agent_id) if t.assigned_agent_id else None,
        column=TASK_STATE_TO_COLUMN.get(t.state, "backlog"),
        meta=t.meta_label,
        record_url=(
            payload.get("record_url") if isinstance(payload.get("record_url"), str) else None
        ),
        title_translations=_i18n_str(i18n, "title"),
        meta_translations=_i18n_str(i18n, "meta"),
    )


def task_withheld(task: TaskDTO) -> TaskDTO:
    """A task whose content is not the reader's (`data_rights.results.
    tasks_hidden`): its title is what was asked, often with what was found, and
    `meta` the record by name. Who works on it, and how far they got, stays."""
    return task.model_copy(
        update={
            "title": "",
            "title_translations": {},
            "meta": None,
            "meta_translations": {},
            "record_url": None,
            "content_hidden": True,
        }
    )


def activity_to_dto(e: m.ActivityEvent) -> ActivityDTO:
    i18n = e.i18n or {}
    return ActivityDTO(
        id=str(e.id),
        agent_id=str(e.agent_id) if e.agent_id else None,
        status=e.status,
        message=e.message,
        time=e.ts.strftime("%H:%M"),
        detail=e.detail,
        cache_hit=e.cache_hit,
        message_translations=_i18n_str(i18n, "message"),
        detail_translations=_i18n_str(i18n, "detail"),
    )


@dataclass(frozen=True)
class ApprovalNames:
    """The names an approvals list needs, resolved once for the whole page.

    A DTO carrying only ids makes the screen resolve four things per row, which
    is how a queue of a hundred approvals becomes four hundred and one requests.
    Empty by default so `approval_to_dto(row)` keeps working for the single-row
    doors (a decision response), where the caller already knows what it just
    acted on.
    """

    departments: dict[uuid.UUID, str] = field(default_factory=dict)
    agents: dict[uuid.UUID, str] = field(default_factory=dict)
    tasks: dict[uuid.UUID, str] = field(default_factory=dict)
    members: dict[uuid.UUID, str] = field(default_factory=dict)
    #: task_id -> the id of the run holding that task, for the approvals the
    #: queue must sort by how much work they block. One batched query like
    #: every other field here, never one per row.
    runs: dict[uuid.UUID, uuid.UUID] = field(default_factory=dict)
    #: raising run id (the payload's `run_id`) -> the message that run
    #: answers. Every turn of a chat runs on one task titled after the first
    #: message; the card quotes the turn that asked (E2E N8).
    turns: dict[str, str] = field(default_factory=dict)
    #: Cards from a colleague's chat with Oscar (`copilot.privacy`): shown
    #: without the chat's words and without a link to it or its run.
    others_chats: frozenset[uuid.UUID] = frozenset()
    #: Cards whose content is not for the reader (`approvals.content`).
    hidden: frozenset[uuid.UUID] = frozenset()
    #: Those of them the reader decides without a part of it.
    part_withheld: frozenset[uuid.UUID] = frozenset()
    #: Those of `hidden` nobody reads while a block lasts.
    blocked: frozenset[uuid.UUID] = frozenset()
    #: The reader's own cards of Oscar: they alone decide those.
    own: frozenset[uuid.UUID] = frozenset()


_NO_NAMES = ApprovalNames()


async def resolve_approval_names(
    db: AsyncSession, rows: Sequence[m.ApprovalRequest], *, reader: DecisionActor | None
) -> ApprovalNames:
    """Four batched lookups, never one per row.

    Deliberately NOT joined onto the approvals query itself: that query lives in
    `approvals/repo.py`, which is the security boundary, and widening it into a
    four-way join to decorate a screen is how a `WHERE` clause acquires a shape
    nobody can read. This runs afterwards, over rows the scope has already
    admitted, so it can see nothing the caller could not -- a personal agent's
    card is admitted to its owner alone (`approvals.repo.private_card`), and
    the run excerpt and run id are read only for runs of the cards' own agents,
    and never for a colleague's chat with Oscar (`reader` is the person who gets the
    cards). Whose words they get is `approvals.content`'s to say.
    """
    if not rows:
        return _NO_NAMES
    limits = await reader_limits(db, rows, reader=reader)

    department_ids = {a.department_id for a in rows if a.department_id is not None}
    # A flow stage's card has no agent (`agent_id` NULL).
    agent_ids = {a.agent_id for a in rows if a.agent_id is not None}
    task_ids = {a.task_id for a in rows if a.task_id is not None}
    member_ids = {a.decided_by for a in rows if a.decided_by is not None}
    member_id = reader.member.id if reader is not None else None
    # Whoever may read a card to decide it may still not read the task.
    withheld = await tasks_hidden(db, one_of(m.Task.id, task_ids), member_id=member_id)

    async def _names(column: Any, label: Any, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        found = (await db.execute(select(column, label).where(one_of(column, ids)))).all()
        return {row[0]: row[1] or "" for row in found}

    async def _turns() -> dict[str, str]:
        """The message each raising run answers, in two batched queries."""
        run_ids: set[uuid.UUID] = set()
        for a in rows:
            raw = (a.payload or {}).get("run_id")
            try:
                run_ids.add(uuid.UUID(str(raw)))
            except ValueError:
                continue
        if not run_ids:
            return {}
        hidden = await hidden_among(db, run_ids, member_id=member_id)
        replies = (
            await db.execute(
                select(m.AgentRun.id, m.AgentRun.context["reply_to_message_id"].astext).where(
                    one_of(m.AgentRun.id, run_ids),
                    # The raising agent's own run only: the card was admitted,
                    # so its agent is one the caller may see the content of.
                    one_of(m.AgentRun.agent_id, agent_ids),
                    not_(one_of(m.AgentRun.id, hidden)),
                )
            )
        ).all()
        message_of: dict[uuid.UUID, str] = {}
        for run_id, raw_message in replies:
            try:
                message_of[uuid.UUID(str(raw_message))] = str(run_id)
            except ValueError:
                continue
        if not message_of:
            return {}
        found = (
            await db.execute(
                select(m.ChatMessage.id, m.ChatMessage.content).where(
                    one_of(m.ChatMessage.id, message_of)
                )
            )
        ).all()
        return {message_of[mid]: (content or "")[:200] for mid, content in found if content}

    async def _runs(ids: set[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
        """task_id -> run_id. Ordered so a task with more than one run (a
        resumed run opens no new one, but a re-run of the same task does)
        resolves to the most recent, which is the one a person looking at a
        pending approval means."""
        if not ids:
            return {}
        rows = (
            await db.execute(
                select(m.AgentRun.task_id, m.AgentRun.id)
                .where(one_of(m.AgentRun.task_id, ids), one_of(m.AgentRun.agent_id, agent_ids))
                .order_by(m.AgentRun.updated_at.asc())
            )
        ).all()
        return {row[0]: row[1] for row in rows}

    return ApprovalNames(
        departments=await _names(m.Department.id, m.Department.name, department_ids),
        agents=await _names(m.Agent.id, m.Agent.name, agent_ids),
        tasks=await _names(m.Task.id, m.Task.title, task_ids - withheld),
        # The person who decided it, by the name an administrator gave them --
        # falling back to nothing rather than to the raw subject, because a
        # raw uuid printed under "entschieden von" is worse than a blank.
        members=await _names(m.OrgMember.id, m.OrgMember.display_name, member_ids),
        runs=await _runs(task_ids),
        turns=await _turns(),
        others_chats=limits.others_chats,
        hidden=limits.hidden,
        part_withheld=limits.part_withheld,
        blocked=limits.blocked,
        own=limits.own,
    )


async def reader_limits(
    db: AsyncSession, rows: Sequence[m.ApprovalRequest], *, reader: DecisionActor | None
) -> ApprovalNames:
    """No names, only what of these cards is not for the reader: enough for the
    answer to a decision, whose caller knows what it was about."""
    kept = await kept_from(db, rows, reader=reader)
    return ApprovalNames(
        others_chats=await cards_of_others_chats(
            db, rows, reader.member.id if reader is not None else None
        ),
        hidden=kept.hidden,
        part_withheld=kept.part,
        blocked=kept.blocked,
        own=frozenset(
            row.id
            for row in rows
            if reader is not None and direct_access_owner(row) == reader.member.id
        ),
    )


def _direct_access_dto(raw: Any, *, linked: bool = True) -> DirectAccessInfoDTO | None:
    if not isinstance(raw, dict):
        return None
    account = raw.get("account")
    # Nor does anybody but the member see the chat of a card that is not theirs.
    department_stage = raw.get("decider") == "department"
    outside = department_stage or not linked
    return DirectAccessInfoDTO(
        # A department's approvers decide the call, not the conversation: the
        # session id stays in the payload (deleting the chat expires the
        # card) but is the person's, so it never reaches them.
        session_id="" if outside else str(raw.get("session_id") or ""),
        tool_key=str(raw.get("tool_key") or ""),
        label=str(raw.get("label") or raw.get("tool_key") or ""),
        member_name=str(raw.get("member_name") or ""),
        account=str(account) if account in ("own", "organisation") else None,
        decider="department" if department_stage else "member",
        # The person's own choice, never a department stage's: its approvers
        # decide a held write, not which agent the person runs.
        agents=[] if department_stage else _offered_agents(raw.get("agents")),
        login_name="" if department_stage else str(raw.get("login_name") or ""),
        grant_hours=hours if isinstance(hours := raw.get("grant_hours"), int) else None,
        request="" if outside else str(raw.get("request") or "")[:2000],
        chosen_agent=None if department_stage else _chosen_agent(raw.get("chosen_agent")),
    )


def _offered_agents(raw: Any) -> list[DirectAccessAgentDTO]:
    if not isinstance(raw, list):
        return []
    out: list[DirectAccessAgentDTO] = []
    for entry in raw:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        try:
            score = float(entry.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        out.append(
            DirectAccessAgentDTO(
                id=str(entry["id"]),
                name=str(entry.get("name") or ""),
                department=str(entry.get("department") or ""),
                score=score,
            )
        )
    return out


def _chosen_agent(raw: Any) -> DirectAccessChosenAgentDTO | None:
    if not isinstance(raw, dict) or not raw.get("id") or not raw.get("run_id"):
        return None
    return DirectAccessChosenAgentDTO(
        id=str(raw["id"]), name=str(raw.get("name") or ""), run_id=str(raw["run_id"])
    )


def approval_to_dto(a: m.ApprovalRequest, names: ApprovalNames | None = None) -> ApprovalDTO:
    # Lazy import to avoid cycles: approvals -> records.links -> agent -> approvals
    from oc8.approvals.allow_rules import rule_eligible
    from oc8.records.links import safe_url

    payload: dict[str, Any] = a.payload or {}
    raw_options = payload.get("options") or []
    resolved = names or _NO_NAMES
    linked = a.id not in resolved.others_chats
    task_id = str(a.task_id) if a.task_id and linked else None
    # The raiser's own run first: a Copilot conversation runs every turn
    # on one task, so the task's run is only a guess there.
    run_id = (
        None
        if not linked
        else str(payload["run_id"])
        if isinstance(payload.get("run_id"), str)
        else str(resolved.runs[a.task_id])
        if a.task_id is not None and a.task_id in resolved.runs
        else None
    )
    if a.id in resolved.hidden:
        # Built from nothing, not blanked: a field added later stays out too.
        return ApprovalDTO(
            id=str(a.id),
            agent_id=str(a.agent_id) if a.agent_id is not None else None,
            title="",
            detail="",
            time=payload.get("time", ""),
            status=a.status,
            action_type=a.action_type,
            department_id=str(a.department_id) if a.department_id else None,
            department_name=(
                resolved.departments.get(a.department_id, "") if a.department_id else ""
            ),
            agent_name=resolved.agents.get(a.agent_id, "") if a.agent_id is not None else "",
            created_at=a.created_at.isoformat() if a.created_at else "",
            decided_by_name=resolved.members.get(a.decided_by, "") if a.decided_by else "",
            # Ids only: which work waits for it, whose page asks for itself.
            task_id=task_id,
            run_id=run_id,
            # A state of the card, like `status`: it quotes nothing.
            system_changed=payload.get(SYSTEM_CHANGED) is True,
            content_hidden=True,
            part_withheld=a.id in resolved.part_withheld,
            hidden_because="blocked" if a.id in resolved.blocked else None,
            # That the reader decides it, so that they can refuse it; not what it is about.
            direct_access=(
                DirectAccessInfoDTO(session_id="", tool_key="", label="", member_name="")
                if a.id in resolved.own
                else None
            ),
        )
    # Two keys out of `payload`, and never `payload` itself: `_announce` writes
    # `channel_handles` into it (which messenger accounts were notified), and the
    # raisers write whatever else they please. A DTO that serialized the whole
    # blob would put all of it on a screen the moment anybody added a field.
    raw_arguments = payload.get("arguments")
    tool_name = payload.get("tool")
    return ApprovalDTO(
        id=str(a.id),
        agent_id=str(a.agent_id) if a.agent_id is not None else None,
        title=a.title,
        detail=a.detail,
        amount=a.amount_text,
        time=payload.get("time", ""),
        status=a.status,
        action_type=a.action_type,
        options=[
            ApprovalOptionDTO(
                key=str(o.get("key", "")),
                label=str(o.get("label", "")),
                detail=str(o.get("detail", "")),
            )
            for o in raw_options
            if isinstance(o, dict) and o.get("key")
        ],
        recommendation=payload.get("recommendation"),
        decision_option=a.decision_option,
        reason=a.reason,
        department_id=str(a.department_id) if a.department_id else None,
        department_name=(resolved.departments.get(a.department_id, "") if a.department_id else ""),
        agent_name=resolved.agents.get(a.agent_id, "") if a.agent_id is not None else "",
        task_id=task_id,
        task_title=(
            resolved.turns.get(str(payload.get("run_id") or ""))
            or (resolved.tasks.get(a.task_id, "") if a.task_id else "")
            if linked
            else ""
        ),
        run_id=run_id,
        created_at=a.created_at.isoformat() if a.created_at else "",
        decided_by_name=resolved.members.get(a.decided_by, "") if a.decided_by else "",
        tool_name=str(tool_name) if isinstance(tool_name, str) else None,
        tool_arguments=raw_arguments if isinstance(raw_arguments, dict) else {},
        edited_arguments=(
            payload["edited_arguments"] if isinstance(payload.get("edited_arguments"), dict) else {}
        ),
        title_translations=_i18n_str(payload.get("i18n"), "title"),
        detail_translations=_i18n_str(payload.get("i18n"), "detail"),
        reason_context=a.reason_context,
        rule_limit_reached=payload.get(RULE_LIMIT_KEY) is True,
        # The column first; the payload key for rows raised before it existed
        # (and any raiser that still only writes the payload).
        record_url=a.record_url
        or (payload.get("record_url") if isinstance(payload.get("record_url"), str) else None),
        proposal_id=(
            str(payload["proposal_id"])
            if a.action_type == "copilot.agent_builder" and payload.get("proposal_id")
            else None
        ),
        direct_access=_direct_access_dto(payload.get("direct_access"), linked=linked),
        related_links=[
            RecordLinkDTO(label=x["label"], url=safe)
            for x in (a.related_links or [])
            if isinstance(x, dict)
            and isinstance(x.get("label"), str)
            and (safe := safe_url(x.get("url")))
        ],
        result_url=safe_url(a.result_url),
        system_changed=payload.get(SYSTEM_CHANGED) is True,
        always_allow_offered=a.status == "pending" and rule_eligible(a),
        scope=payload["scope"] if isinstance(payload.get("scope"), str) else None,
        held_files=_held_files(payload, created_at=a.created_at),
        held_target=(payload["file_target"] if isinstance(payload.get("file_target"), str) else ""),
    )


def _held_files(payload: dict[str, Any], *, created_at: dt.datetime | None) -> list[HeldFileDTO]:
    from oc8.previews.card import file_previews

    raw = payload.get("files")
    out: list[HeldFileDTO] = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        if not entry.get("resolved") or not entry.get("file_id"):
            out.append(HeldFileDTO(resolved=False, reference=str(entry.get("reference") or "")))
            continue
        size = entry.get("size")
        previews, note = file_previews(payload, entry, created_at=created_at)
        out.append(
            HeldFileDTO(
                resolved=True,
                file_id=str(entry["file_id"]),
                name=str(entry.get("name") or ""),
                size=size if isinstance(size, int) and not isinstance(size, bool) else 0,
                mime_type=str(entry.get("mime_type") or ""),
                previews=previews,
                preview_note=note,
            )
        )
    return out


def question_dtos(raw: Any) -> list[QuestionDTO]:
    """The structured questions a run parked on (`run.context["pending_questions"]`),
    as DTOs. Empty for a plain question -- and for a stored value that no longer
    parses, which then still shows as its readable text."""
    from oc8.chat.questions import QuestionError, questions_from_json

    if not raw:
        return []
    try:
        questions = questions_from_json(raw)
    except QuestionError:
        return []
    return [
        QuestionDTO(
            id=q.id,
            prompt=q.prompt,
            kind=q.kind,
            options=[
                QuestionOptionDTO(key=o.key, label=o.label, detail=o.detail) for o in q.options
            ],
            allow_other=q.allow_other,
            required=q.required,
        )
        for q in questions
    ]


def clarification_to_dto(
    row: ClarificationRow,
    *,
    words_end_account: bool = False,
    content_hidden: bool = False,
    may_answer: bool = False,
) -> ClarificationDTO:
    """`content_hidden`: nothing that comes from the run, its label included."""
    return ClarificationDTO(
        id=str(row.id),
        run_id=str(row.run_id),
        agent_id=str(row.agent_id),
        agent_name=row.agent_name,
        department_id=str(row.department_id),
        department_name=row.department_name,
        question="" if content_hidden else row.question,
        status=row.status,
        created_at=row.created_at.isoformat() if row.created_at else "",
        questions=[] if content_hidden else question_dtos(row.pending_questions),
        context_label=None if content_hidden else row.run_label,
        words_end_account=words_end_account and not content_hidden,
        content_hidden=content_hidden,
        may_answer=may_answer,
    )


def task_row_to_dto(row: TaskRow) -> TaskBoardRowDTO:
    return TaskBoardRowDTO(
        id=str(row.id),
        title=row.title,
        state=row.state,
        column=row.column,
        department_id=str(row.department_id),
        department_name=row.department_name,
        agent_id=str(row.agent_id) if row.agent_id else None,
        agent_name=row.agent_name,
        requested_by_member_id=(
            str(row.requested_by_member_id) if row.requested_by_member_id else None
        ),
        parent_task_id=str(row.parent_task_id) if row.parent_task_id else None,
        delegation_depth=row.delegation_depth,
        created_at=row.created_at.isoformat() if row.created_at else "",
        content_hidden=row.content_hidden,
    )


def seat_to_dto(seat: Seat) -> SeatDTO:
    return SeatDTO(
        department_id=str(seat.department_id),
        department_name=seat.department_name,
        seat_role=seat.seat_role,
        agent_manage=seat.agent_manage,
        flow_manage=seat.flow_manage,
        owner_permissions=sorted(PERSONAL_OWNER_PERMISSIONS) if seat.personal_owner else [],
    )


def member_to_dto(row: MemberRow) -> MemberDTO:
    return MemberDTO(
        id=str(row.id),
        subject=row.subject,
        display_name=row.display_name,
        all_departments=row.all_departments,
        first_seen_at=row.first_seen_at.isoformat() if row.first_seen_at else "",
        seats=[seat_to_dto(s) for s in row.seats],
        role_id=None if row.role_id is None else str(row.role_id),
        role_name=row.role_name,
        email=row.email,
        all_departments_by_linking=row.all_departments_by_linking,
    )


def integration_to_dto(i: m.Integration, slug_to_id: dict[str, str]) -> IntegrationDTO:
    used = [slug_to_id.get(s, s) for s in (i.used_by or [])]
    return IntegrationDTO(
        id=str(i.id),
        name=i.name,
        category=i.category,
        connected=i.connected,
        used_by=used,
        desc=i.description,
        hue=i.hue,
    )


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _int_or_none(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _dict_or_none(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) and value else None


def model_to_dto(
    mc: m.ModelConfig, assigned_to: list[str], *, decision_model_id: str | None = None
) -> ModelDTO:
    """`decision_model_id` is `Organization.settings["decision_model_id"]`."""
    health: dict[str, Any] = mc.health or {}
    cost: dict[str, Any] = mc.cost_meta or {}
    params = mc.params or {}
    raw_tiers = params.get("tiers")
    auto_tiers: dict[str, str] | None = None
    if isinstance(raw_tiers, dict) and raw_tiers:
        auto_tiers = {str(k): str(v) for k, v in raw_tiers.items()}
    examples = params.get("preference_examples")
    return ModelDTO(
        id=str(mc.id),
        # Normalize to the registry's canonical provider so the value matches the
        # provider dropdown options (POST already stores canonical; seeded rows may
        # carry a display alias like "Ollama"/"GPT" that must not mis-select the form).
        # `auto` is a virtual router provider, not in the adapter registry.
        provider=canonical_provider(mc.provider) or mc.provider,
        name=mc.display_name or mc.model,
        status=health.get("status", "healthy"),
        cost_tier=cost.get("cost_tier", "$"),
        latency=health.get("latency", "—"),
        assigned_to=assigned_to,
        note=cost.get("note", ""),
        model=mc.model,
        locality=mc.locality,
        display_name=mc.display_name,
        context_window=_int_or_none(params.get("context_window")),
        max_tokens=_int_or_none(params.get("max_tokens")),
        supports_vision=bool(params.get("supports_vision", False)),
        effort=_str_or_none(params.get("effort")),
        extra=_dict_or_none(params.get("extra")),
        # `mapped_column(default=False)` applies at INSERT, not at construction; a
        # row built and serialized before its first flush still reads None here.
        used_by_copilot=bool(mc.used_by_copilot),
        # Same INSERT-time default caveat as above; the column defaults to on.
        chat_enabled=mc.chat_enabled is not False,
        capability=capability_of(mc),
        used_for_decisions=decision_model_id is not None and decision_model_id == str(mc.id),
        # Same INSERT-time default caveat; the column defaults to off.
        supports_reasoning=bool(mc.supports_reasoning),
        credential_id=str(mc.credential_id) if mc.credential_id else None,
        health_error=health.get("error"),
        health_checked_at=health.get("checkedAt"),
        auto_tiers=auto_tiers,
        auto_shadow_only=bool(params.get("shadow_only")),
        auto_decision_shadow=bool(params.get("decision_shadow", True)),
        auto_cascade_verify=bool(params.get("cascade_verify")),
        auto_preference_router=bool(params.get("preference_router")),
        auto_preference_examples=examples if isinstance(examples, list) else None,
    )


def skill_to_dto(s: m.Skill, version: m.SkillVersion | None) -> SkillDTO:
    definition: dict[str, Any] = (version.definition if version else {}) or {}
    pres: dict[str, Any] = definition.get("presentation", {})
    i18n = pres.get("i18n")
    price = pres.get("price")
    return SkillDTO(
        id=str(s.id),
        name=s.name,
        description=s.description,
        category=s.category or "",
        origin=s.origin,
        version=version.semver if version else "",
        author=s.author,
        tools=pres.get("tools", []),
        knowledge=pres.get("knowledge", []),
        guardrails=pres.get("guardrails", []),
        instructions=definition.get("instruction", ""),
        used_by_agents=pres.get("used_by_agents", 0),
        installs=pres.get("installs"),
        price=price,
        updated_at=pres.get("updated_at", ""),
        current_version_id=str(s.current_version_id) if s.current_version_id else None,
        deleted_at=s.deleted_at.isoformat() if s.deleted_at else None,
        customized_at=s.customized_at.isoformat() if s.customized_at else None,
        customized=s.origin == "store" and is_customized(s),
        shipped_update_available=s.shipped_update_at is not None,
        name_translations=_i18n_str(i18n, "name"),
        description_translations=_i18n_str(i18n, "description"),
        instructions_translations=_i18n_str(i18n, "instructions"),
        guardrails_translations=_i18n_str_list(i18n, "guardrails"),
    )


def test_summary_dto(suite: m.AgentTestSuiteRun | None) -> TestSummaryDTO | None:
    if suite is None:
        return None
    return TestSummaryDTO(
        state=suite.state, passed=suite.passed, failed=suite.failed, errored=suite.errored
    )


def agent_version_to_summary_dto(
    v: m.AgentVersion,
    *,
    current_version_id: uuid.UUID | None,
    test_suite: m.AgentTestSuiteRun | None = None,
) -> AgentVersionSummaryDTO:
    """`is_current` is passed IN rather than read off the row.

    A version does not know whether it is live -- `agent.current_version_id`
    does -- and a serializer that re-read the agent to find out would issue one
    query per row and would also have to be async, which every other function
    in this module deliberately is not.
    """
    rolled_back_from = version_meta(v).get("rolled_back_from")
    return AgentVersionSummaryDTO(
        id=str(v.id),
        version_no=v.version_no,
        note=v.note,
        published_by=str(v.published_by) if v.published_by is not None else None,
        published_at=v.published_at.isoformat(),
        is_current=current_version_id is not None and v.id == current_version_id,
        rolled_back_from=(int(rolled_back_from) if isinstance(rolled_back_from, int) else None),
        test_summary=test_summary_dto(test_suite),
    )


def agent_version_to_dto(
    v: m.AgentVersion,
    *,
    current_version_id: uuid.UUID | None,
    test_suite: m.AgentTestSuiteRun | None = None,
) -> AgentVersionDTO:
    """The summary plus the configuration snapshot and its hash.

    `version_payload` strips the reserved `_meta` key: it is provenance, already
    surfaced as `rolled_back_from`, and leaving it inside `payload` would make
    every client's payload renderer show a field that is not configuration.
    """
    summary = agent_version_to_summary_dto(
        v, current_version_id=current_version_id, test_suite=test_suite
    )
    return AgentVersionDTO(
        **summary.model_dump(),
        payload=version_payload(v),
        payload_hash=v.payload_hash.hex(),
    )


def datasource_to_dto(
    d: m.DataSource,
    last_job_stats: dict[str, Any] | None = None,
    latest_job: tuple[uuid.UUID, str] | None = None,
    *,
    last_access_sweep_status: str | None = None,
    access_report: AccessReport | None = None,
) -> DataSourceDTO:
    cfg: dict[str, Any] = d.config or {}
    stats = last_job_stats or {}
    skipped = stats.get("skipped_by_reason")
    notes = stats.get("notes")
    return DataSourceDTO(
        id=str(d.id),
        kind=d.connector_type,
        name=d.name,
        connected=d.connected,
        last_sync=d.last_sync_at,
        doc_count=d.doc_count or None,
        schedule=cfg.get("schedule"),
        sensitivity=d.classification,
        scope=cfg.get("scope"),
        connector_type=d.connector_type,
        reconcile_state=d.reconcile_state,
        reconcile_note=d.reconcile_note,
        last_sync_status=d.last_sync_status,
        last_sync_error=d.last_sync_error,
        last_sync_skipped=skipped if isinstance(skipped, dict) and skipped else None,
        last_sync_notes=notes if isinstance(notes, list) and notes else None,
        latest_job_id=str(latest_job[0]) if latest_job else None,
        latest_job_status=latest_job[1] if latest_job else None,
        deleted_at=d.deleted_at.isoformat() if d.deleted_at else None,
        config=cfg,
        schedule_cron=d.schedule_cron,
        access_schedule_cron=d.access_schedule_cron,
        follow_source_access=bool(d.follow_source_access),
        org_wide_without_sign_in=bool(d.org_wide_without_sign_in),
        last_access_sweep_at=(
            d.last_access_sweep_at.isoformat() if d.last_access_sweep_at else None
        ),
        last_access_sweep_status=last_access_sweep_status,
        access_report=(
            AccessReportDTO(
                with_access=access_report.with_access,
                org_wide=access_report.org_wide,
                hidden_total=access_report.hidden_total,
                reasons_from=access_report.reasons_from,
                reasons_at=(
                    access_report.reasons_at.isoformat() if access_report.reasons_at else None
                ),
                hidden=[
                    HiddenAccessDTO(reason=reason, count=count)
                    for reason, count in access_report.hidden
                ],
            )
            if access_report is not None
            else None
        ),
    )


def knowledge_document_to_dto(doc: DocumentSummary) -> KnowledgeDocumentDTO:
    return KnowledgeDocumentDTO(
        source_uri=doc.source_uri,
        data_source_id=str(doc.data_source_id) if doc.data_source_id else None,
        kb_id=str(doc.kb_id),
        chunks=doc.chunks,
        created_at=doc.created_at.isoformat() if doc.created_at else None,
        deleted_at=doc.deleted_at.isoformat() if doc.deleted_at else None,
        deleted_reason=doc.deleted_reason,
        reduced_at=doc.reduced_at.isoformat() if doc.reduced_at else None,
    )


def chunk_to_dto(row: ChunkRow) -> KbChunkDTO:
    return KbChunkDTO(
        id=str(row.id),
        kb_id=str(row.kb_id),
        source_uri=row.source_uri,
        content=row.content,
        classification=row.classification,
        chunk_metadata=row.chunk_metadata,
        created_at=row.created_at.isoformat(),
    )


def similar_chunk_to_dto(row: SimilarChunkRow) -> SimilarChunkDTO:
    return SimilarChunkDTO(
        id=str(row.id),
        kb_id=str(row.kb_id),
        source_uri=row.source_uri,
        content=row.content,
        classification=row.classification,
        chunk_metadata=row.chunk_metadata,
        created_at=row.created_at.isoformat(),
        similarity=row.similarity,
    )


def ingestion_job_to_dto(job: m.IngestionJob) -> IngestionJobDTO:
    return IngestionJobDTO(
        id=str(job.id),
        status=job.status,
        stats=job.stats or {},
    )


#: Where a run-log row's error text is cut: a sync's joined per-document errors
#: can run to many kilobytes, and the row only needs to say what went wrong.
SYNC_RUN_ERROR_LIMIT = 1500


def sync_run_to_dto(job: m.IngestionJob, *, source_name: str, kb_name: str | None) -> SyncRunDTO:
    """A job as a run-log row. The error is what the job stored -- a fatal
    `error`, else its per-document `errors` -- never anything added here."""
    stats: dict[str, Any] = job.stats or {}
    error = stats.get("error")
    errors = stats.get("errors")
    if not isinstance(error, str) and isinstance(errors, list) and errors:
        error = "; ".join(str(e) for e in errors)
    text = error if isinstance(error, str) else None
    duration = None
    if job.started_at is not None and job.finished_at is not None:
        duration = max(0, int((job.finished_at - job.started_at).total_seconds() * 1000))
    return SyncRunDTO(
        id=str(job.id),
        data_source_id=str(job.data_source_id),
        data_source_name=source_name,
        kb_id=str(job.kb_id) if job.kb_id is not None else None,
        kb_name=kb_name,
        kind=ACCESS_SWEEP_JOB if stats.get("kind") == ACCESS_SWEEP_JOB else "sync",
        trigger=job.trigger,
        status=job.status,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        duration_ms=duration,
        counts={k: v for k, v in stats.items() if isinstance(v, int) and not isinstance(v, bool)},
        error=text[:SYNC_RUN_ERROR_LIMIT] if text is not None else None,
        error_omitted=max(0, len(text) - SYNC_RUN_ERROR_LIMIT) if text is not None else 0,
    )


def kb_to_dto(
    kb: m.KnowledgeBase,
    linked_departments: list[str],
    linked_agents: list[str],
    linked_source_ids: list[str] | None = None,
) -> KnowledgeBaseDTO:
    """`linked_source_ids` is the caller's own query over live `KbChunk` rows,
    not `kb.source_ids` -- that column is never written anywhere in this
    codebase (create_base doesn't set it, no sync path updates it), so it
    would always serialize as the create-time default. Defaults to `None` ->
    `[]` for call sites that genuinely have nothing to report (a base that
    was just created, before any source has ever synced into it)."""
    fresh: dict[str, Any] = kb.freshness or {}
    i18n = fresh.get("i18n")
    return KnowledgeBaseDTO(
        id=str(kb.id),
        name=kb.name,
        description=kb.description,
        source_ids=linked_source_ids or [],
        docs=fresh.get("docs", 0),
        chunks=fresh.get("chunks", 0),
        embedding_model=kb.embedding_model,
        sensitivity=kb.classification,
        updated=fresh.get("updated", ""),
        status=kb.status,
        linked_departments=linked_departments,
        linked_agents=linked_agents,
        roles=fresh.get("roles", []),
        local_only=kb.local_only,
        deleted_at=kb.deleted_at.isoformat() if kb.deleted_at else None,
        name_translations=_i18n_str(i18n, "name"),
        description_translations=_i18n_str(i18n, "description"),
        index_type=kb.index_type or "internal",
        index_config=dict(kb.index_config or {}),
        credential_id=str(kb.credential_id) if kb.credential_id else None,
    )


def browse_listing_to_dto(
    listing: BrowseListing, i18n: Mapping[str, Mapping[str, str]] | None = None
) -> BrowseListingDTO:
    """`i18n` is the connector's capa catalogs; only an `app` entry's name is
    the connector's own text, so only that one is translated."""
    return BrowseListingDTO(
        entries=[
            BrowseEntryDTO(
                id=e.id,
                name=e.name,
                is_folder=e.is_folder,
                size=e.size,
                content_type=e.content_type,
                kind=e.kind,
                note=e.note,
                name_translations=(
                    translations_for(i18n, e.name) if i18n and e.kind == "app" else {}
                ),
            )
            for e in listing.entries
        ],
        truncated=listing.truncated,
    )


def oauth_connection_to_dto(conn: m.OAuthConnection) -> OAuthConnectionDTO:
    certificate_pem = (conn.provider_metadata or {}).get("certificate_pem")
    details = (
        certificates.describe(certificate_pem)
        if conn.grant_type == "client_certificate" and isinstance(certificate_pem, str)
        else None
    )
    return OAuthConnectionDTO(
        id=str(conn.id),
        provider=conn.provider,
        account_label=conn.account_label,
        scopes=list(conn.scopes or []),
        status=conn.status,
        client_source=conn.client_source,
        expires_at=str(conn.expires_at) if conn.expires_at else None,
        created_at=str(conn.created_at),
        grant_type=conn.grant_type,
        # An unreadable certificate is shown as none at all, never half-shown.
        certificate_pem=certificate_pem if details is not None else None,
        certificate_thumbprint=details.thumbprint if details else None,
        certificate_thumbprint_s256=details.thumbprint_s256 if details else None,
        certificate_expires_at=details.expires_at.isoformat() if details else None,
    )
