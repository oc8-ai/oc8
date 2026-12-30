"""Trigger an agent run (durable): create an AgentRun, enqueue it for the worker,
and return its queued status. Poll GET /runs/{id} for progress."""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import Collection
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import func, select

from oc8 import models as m
from oc8.agents.repo import (
    RunReach,
    in_start_reach,
    own_conversations,
    resolve_cancel_reach,
    resolve_run_reach,
    resolve_start_reach,
    restrict_runs_to_reach,
    run_reachable_agent,
)
from oc8.agents.versioning import pinned_version_no
from oc8.api.deps import DbSession, require_departmental
from oc8.approvals.changed_system import shown_on_run
from oc8.authz.authority import authority_for_principal
from oc8.authz.permissions import RUN, RUN_CONTROL, RUN_START, VIEW, WORLD, perm
from oc8.authz.scope import HumanActor
from oc8.chat.questions import QuestionError
from oc8.chat.service import record_answer_turn
from oc8.connections.tool_connection import RETIRED_KEY, handed_on
from oc8.connections.usable import agent_connections
from oc8.copilot.privacy import is_others_oscar_run
from oc8.data_rights.asker import load_chats_and_triggers, resolve_asker
from oc8.data_rights.decide import ACCESS_REFUSED
from oc8.data_rights.results import (
    asked_of_another,
    for_one_alone,
    hidden_runs,
    may_see_content,
    readable_runs,
)
from oc8.db.lists import one_of
from oc8.db.once import each_query_once
from oc8.departments.repo import is_private_to
from oc8.runtime.cancellation import record_operator_cancel, stop_fields, stop_requests
from oc8.runtime.clarification import AnswerRefused, resolve_clarification
from oc8.runtime.intake import enqueue_run, publish_run
from oc8.runtime.person import Whose, whose_run, whose_runs
from oc8.runtime.run_inputs import may_stop_run
from oc8.runtime.states import TERMINAL, RunState
from oc8.runtime.step_record import step_timing_dto
from oc8.schemas.dto import (
    RunDTO,
    RunSummaryDTO,
    StoppedRunDTO,
    WorkspaceFileDTO,
    WorkspaceFilesDTO,
)
from oc8.schemas.paging import Page
from oc8.schemas.requests import RunAgentRequest, StopRunRequest
from oc8.world.given import GIVEN_KEY, THING_KEY, Named, named

router = APIRouter()
_SPILL_BASENAME = re.compile(r"^step-\d+-.*\.txt$")

#: The doors. `require_departmental` rather than `require_permission`: it admits
#: on the same tenant-wide hold (none of the three is a seat permission today)
#: and also hands the route body the caller's `DepartmentScope`, which
#: `resolve_run_reach` needs to narrow to the agents the caller may see.
_RunViewer = Annotated[HumanActor, Depends(require_departmental(perm(RUN, VIEW)))]
_RunStarter = Annotated[HumanActor, Depends(require_departmental(RUN_START))]
_RunController = Annotated[HumanActor, Depends(require_departmental(RUN_CONTROL))]


async def _reachable_run(
    db: DbSession, reach: RunReach, actor: HumanActor, run_id: uuid.UUID
) -> m.AgentRun:
    """One run `reach` admits, or a 404 -- the same 404 for "no such run", "a
    run of an agent you may not see" and "a colleague's run with Oscar", so a
    run id cannot be used to learn that the run, or its agent, exists."""
    run_row = await _reaches(db, reach, actor, run_id)
    if run_row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")
    return run_row


async def _refuse_personal_run(db: DbSession, actor: HumanActor, run_row: m.AgentRun) -> None:
    """Only the owner acts on a personal agent: resuming or steering one of its
    runs is refused to anybody else with the same 404 as no run at all. The
    read reach already leaves such a run out (`RunReach.private`); this stays
    as the door's own answer, asked of the run it was handed."""
    if await _private_to_caller(db, actor, run_row):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")


async def _refuse_anothers_run(
    db: DbSession, actor: HumanActor, run_row: m.AgentRun, *, answer: bool = False
) -> None:
    """Words go into a run only from whoever steers it, or into the agent's own
    autonomous run (Ruling R59): a person's run goes on through that person's
    account, whoever wrote to it. An `answer` to its question from its person
    also once somebody else wrote into it (R63). The same 404 as no run at all."""
    if not await _takes_words_of(db, actor, run_row, answer=answer):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")


async def _takes_words_of(
    db: DbSession, actor: HumanActor, run_row: m.AgentRun, *, answer: bool
) -> bool:
    if answer and await asked_of_another(db, run_row.id, actor.member.id):
        return False
    return _takes_words(await whose_run(db, run_row), actor, answer=answer)


def _takes_words(whose: Whose, actor: HumanActor, *, answer: bool) -> bool:
    writer = whose.answered_by if answer else whose.steered_by
    return whose.autonomous or (writer is not None and writer == actor.member.id)


async def _reaches(
    db: DbSession, reach: RunReach, actor: HumanActor, run_id: uuid.UUID
) -> m.AgentRun | None:
    stmt = select(m.AgentRun).where(
        m.AgentRun.id == run_id, m.AgentRun.tenant_id == actor.principal.tenant_id
    )
    return (
        await db.execute(
            restrict_runs_to_reach(stmt, reach).execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _reached(
    db: DbSession, reach: RunReach, actor: HumanActor, run_ids: Collection[uuid.UUID]
) -> frozenset[uuid.UUID]:
    """Those of the runs `reach` admits (`_reaches`), without loading them."""
    stmt = select(m.AgentRun.id).where(
        one_of(m.AgentRun.id, run_ids), m.AgentRun.tenant_id == actor.principal.tenant_id
    )
    return frozenset(await db.scalars(restrict_runs_to_reach(stmt, reach)))


async def reader_doors(
    request: Request, db: DbSession, actor: HumanActor, run_row: m.AgentRun
) -> dict[str, Any]:
    """`reader_doors_of` one run."""
    return (await reader_doors_of(request, db, actor, [run_row]))[run_row.id]


async def reader_doors_of(
    request: Request, db: DbSession, actor: HumanActor, runs: Collection[m.AgentRun]
) -> dict[uuid.UUID, dict[str, Any]]:
    """What `actor` may do with these runs now, as `RunDTO` fields: each asked with
    the rules of the route it opens (`answer_run`, `cancel_run`, `stop_run`), so
    the app never offers what that route refuses. Both routes that read one run
    fill them, since they fill one cache entry. `may_answer` is said before the
    run asks anything: the app hears of a question by an event."""
    going = {run.id: run for run in runs if RunState(run.state) not in TERMINAL}
    answerable: frozenset[uuid.UUID] = frozenset()
    cancellable: frozenset[uuid.UUID] = frozenset()
    whose: dict[uuid.UUID, Whose] = {}
    private: frozenset[uuid.UUID] = frozenset()
    alone: dict[uuid.UUID, uuid.UUID | None] = {}
    if going:
        control = await resolve_run_reach(request, db, actor, RUN_CONTROL)
        answerable = await _reached(db, control, actor, going)
        stops = await resolve_cancel_reach(request, db, actor)
        cancellable = await _reached(db, stops, actor, going)
        whose = await whose_runs(db, answerable)
        alone = await for_one_alone(db, answerable)
        private = await _agents_private_to(db, actor, {run.agent_id for run in going.values()})
    authority = await authority_for_principal(request, db, actor.principal)
    doors: dict[uuid.UUID, dict[str, Any]] = {}
    with each_query_once(db):
        await load_chats_and_triggers(db, runs)
        for run in runs:
            doors[run.id] = {
                "login_is_yours": (await resolve_asker(db, run)).member_id == actor.member.id,
                "system_changed": await shown_on_run(db, run, actor=actor),
            }
            if run.id not in going:
                continue
            stop_via: Literal["cancel", "stop"] | None = None
            if run.id in cancellable:
                stop_via = "cancel"
            elif await may_stop_run(
                db, run=run, member=actor.member, authority=authority, scope=actor.scope
            ):
                stop_via = "stop"
            doors[run.id] |= {
                "may_answer": run.id in whose
                and run.agent_id not in private
                and alone.get(run.id, actor.member.id) == actor.member.id
                and _takes_words(whose[run.id], actor, answer=True),
                "stop_via": stop_via,
            }
    return doors


async def _agents_private_to(
    db: DbSession, actor: HumanActor, agent_ids: Collection[uuid.UUID]
) -> frozenset[uuid.UUID]:
    """Those of the agents in a department private to this caller
    (`departments.repo.is_private_to`)."""
    rows = await db.execute(
        select(m.Agent.id, m.Agent.department_id, m.Department.kind)
        .join(m.Department, m.Department.id == m.Agent.department_id)
        .where(one_of(m.Agent.id, agent_ids))
    )
    return frozenset(
        agent_id
        for agent_id, department_id, kind in rows.tuples()
        if is_private_to(actor.scope, kind=kind, department_id=department_id)
    )


async def _private_to_caller(db: DbSession, actor: HumanActor, run_row: m.AgentRun) -> bool:
    """Whether `run_row`'s agent lies in a department private to this caller --
    the one question `cancel_run` asks after a reach that deliberately does not."""
    return bool(await _agents_private_to(db, actor, [run_row.agent_id]))


class AnswerRequest(BaseModel):
    answer: str


class RunMessageRequest(BaseModel):
    body: str


#: `repr(exc)` of an exception the executor stored as `context["error"]`:
#: `RuntimeError('provider said no')` -> the message alone.
_EXC_REPR = re.compile(r"^[A-Za-z_][\w.]*\((['\"])(?P<message>.*)\1\)$", re.DOTALL)


def failure_reason(run: m.AgentRun) -> str | None:
    """Why a failed run failed, or None.

    A runtime that gives up on its own (the answer budget, a spent quota, a
    rate limit) records a sentence for the operator as the run's `output`; an
    exception that escaped the runtime is recorded as `error`, as its repr.
    The sentence wins, and the repr is cut down to its message.
    """
    if run.state != RunState.FAILED.value:
        return None
    ctx = run.context or {}
    output = ctx.get("output")
    if isinstance(output, str) and output.strip():
        return output.strip()
    error = ctx.get("error")
    if isinstance(error, str) and error.strip():
        match = _EXC_REPR.match(error.strip())
        return match.group("message") if match else error.strip()
    return None


def run_to_dto(
    run: m.AgentRun, *, agent_version_no: int | None = None, hidden: bool = False
) -> RunDTO:
    """`agent_version_no` is passed IN rather than resolved here, and so is
    `hidden`: the reader may not see what the run made of the data it read
    (`data_rights.results.hidden_runs`).

    This function is synchronous and has five callers, three of which are write
    routes (`run`, `answer_run`, `cancel_run`) that return immediately after
    `db.commit()` -- at which point the transaction-local `app.tenant_id`
    binding is gone and any further query would silently return zero rows
    under RLS. Only `get_run` (here) and
    `get_session_run` (chat.py) read the number, via the shared
    `versioning.pinned_version_no` helper -- both serialize a `RunDTO` for the
    same frontend query-cache entry (`["run", runId]`), so both must fill this
    identically or whichever refetches last would blank out the other's value.
    """
    if hidden:
        return _withheld_dto(run, agent_version_no=agent_version_no)
    ctx = run.context or {}
    return RunDTO(
        id=str(run.id),
        agent_id=str(run.agent_id),
        state=run.state,
        thing=thing_of(run, hidden=hidden),
        phase=run.phase,
        output=ctx.get("output"),
        failure_reason=failure_reason(run),
        steps=int(ctx.get("steps", 0)),
        tool_calls=ctx.get("toolCalls", []),
        task_id=str(run.task_id) if run.task_id else None,
        question=ctx.get("pending_question"),
        rendered_components=ctx.get("rendered_components", []),
        todos=ctx.get("todos", []),
        agent_version_no=agent_version_no,
        updated_at=run.updated_at.isoformat(),
        step_timings=[step_timing_dto(e) for e in ctx.get("stepTimings", [])],
        connection_required=ctx.get("connection_required")
        if isinstance(ctx.get("connection_required"), dict)
        else None,
        tool_denied=ctx.get("tool_denied") if isinstance(ctx.get("tool_denied"), dict) else None,
        access_refused=ctx.get(ACCESS_REFUSED) is True,
        tool_notices=_notices_shown(ctx),
    )


def _notices_shown(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """`RunDTO.tool_notices`: without the system the run asks for by a prompt
    (`connection_required`), which says the same and what to do."""
    raw, prompt = ctx.get("tool_notices"), ctx.get("connection_required")
    asked = prompt.get("integration") if isinstance(prompt, dict) else None
    return [
        n
        for n in (raw if isinstance(raw, list) else [])
        if isinstance(n, dict) and (asked is None or n.get("integration") != asked)
    ]


def thing_of(run: m.AgentRun, *, hidden: bool) -> Literal["given", "nothing", "not_read"] | None:
    """`RunDTO.thing`, also for the Live timeline. Another run may carry the key, too."""
    if hidden or run.source != "manual":
        return None
    return (run.context or {}).get(GIVEN_KEY)


def _withheld_dto(run: m.AgentRun, *, agent_version_no: int | None) -> RunDTO:
    """A run without its content: its state, its times and its cost."""
    ctx = run.context or {}
    timings = [step_timing_dto(e) for e in ctx.get("stepTimings", [])]
    return RunDTO(
        id=str(run.id),
        agent_id=str(run.agent_id),
        state=run.state,
        phase=run.phase,
        steps=int(ctx.get("steps", 0)),
        task_id=str(run.task_id) if run.task_id else None,
        agent_version_no=agent_version_no,
        updated_at=run.updated_at.isoformat(),
        # Numbers only: a step's reasoning quotes what it read.
        step_timings=[{k: v for k, v in t.items() if isinstance(v, int | float)} for t in timings],
        content_hidden=True,
    )


#: How many runs one list request may return. Deliberately small: a RunDTO
#: carries the run's whole toolCalls list and its stepTimings, so this is not
#: a cheap row -- and the two consumers (the My Work activity widget, the
#: needs-me queue) each show a handful.
_MAX_RUNS = 20


@router.get("/runs", response_model=list[RunDTO])
async def list_runs(
    request: Request,
    db: DbSession,
    actor: _RunViewer,
    state: str | None = None,
    limit: int = 10,
) -> list[RunDTO]:
    """This tenant's most recently touched runs, newest first.

    Why it exists: nothing else lists runs. The activity feed cannot stand in
    for it -- its lines name no run, and `AgentDTO` carries no run id
    either -- so "show me what my agents are doing, with the steps"
    had no query behind it at all.

    `state` is a comma-separated filter over `RunState` values; an unknown one
    is a 400 rather than a silent empty list, because a caller that misspells
    `waiting_for_aproval` would otherwise read the empty result as "nothing is
    parked". Omitted means every state.

    Scoping is RLS (tenant) plus `resolve_run_reach` -- the runs of agents the
    caller may see, with `run:view` -- the same rule `GET /runs/{id}` applies,
    because two different answers to "may I see this run" is how one of them
    ends up wrong. Narrowed in the statement, before the limit.
    """
    reach = await resolve_run_reach(request, db, actor, perm(RUN, VIEW))
    stmt = restrict_runs_to_reach(
        select(m.AgentRun).where(
            m.AgentRun.tenant_id == actor.principal.tenant_id,
            # A rehearsal (test run) is seen only on the agent's Tests tab.
            m.AgentRun.source != "rehearsal",
        ),
        reach,
    )
    if state:
        wanted = [s.strip() for s in state.split(",") if s.strip()]
        known = {s.value for s in RunState}
        unknown = sorted(set(wanted) - known)
        if unknown:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, f"unknown run state(s): {', '.join(unknown)}"
            )
        stmt = stmt.where(m.AgentRun.state.in_(wanted))
    rows = (
        (
            await db.execute(
                stmt.order_by(m.AgentRun.updated_at.desc(), m.AgentRun.id.desc()).limit(
                    max(1, min(limit, _MAX_RUNS))
                )
            )
        )
        .scalars()
        .all()
    )
    hidden = await hidden_runs(db, rows, member_id=actor.member.id)
    return [run_to_dto(row, hidden=row.id in hidden) for row in rows]


#: How many history rows one page may hold. A summary is a small row, but the
#: tab shows one page at a time and twenty is already more than fits on screen.
_MAX_HISTORY = 50
#: Characters of task / answer a history row carries -- enough to recognise the
#: run, not to read it. The detail view fetches the whole run.
_EXCERPT_CHARS = 160


def _excerpt(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text:
        return None
    return text if len(text) <= _EXCERPT_CHARS else text[: _EXCERPT_CHARS - 1].rstrip() + "…"


def run_to_summary(
    run: m.AgentRun,
    *,
    started_at: dt.datetime | None,
    finished_at: dt.datetime | None,
    hidden: bool,
) -> RunSummaryDTO:
    """`hidden` as on `run_to_dto`; the task goes too, as it may quote what the
    run before it read."""
    ctx = run.context or {}
    duration_ms = (
        int((finished_at - started_at).total_seconds() * 1000)
        if started_at is not None and finished_at is not None
        else None
    )
    return RunSummaryDTO(
        id=str(run.id),
        agent_id=str(run.agent_id),
        state=run.state,
        source=run.source,
        created_at=run.created_at.isoformat(),
        started_at=started_at.isoformat() if started_at else None,
        finished_at=finished_at.isoformat() if finished_at else None,
        duration_ms=duration_ms,
        steps=int(ctx.get("steps", 0)),
        task_excerpt=None if hidden else _excerpt(ctx.get("task")),
        output_excerpt=(
            None if hidden or run.state == RunState.FAILED.value else _excerpt(ctx.get("output"))
        ),
        failure_reason=None if hidden else failure_reason(run),
        content_hidden=hidden,
    )


@router.get("/agents/{agent_id}/runs", response_model=Page[RunSummaryDTO])
async def list_agent_runs(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: _RunViewer,
    limit: Annotated[int, Query(ge=1, le=_MAX_HISTORY)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    source: Literal["batch"] | None = None,
) -> Page[RunSummaryDTO]:
    """One agent's runs, newest first, a page at a time (the History tab).

    Ordered by `created_at`, not `updated_at` like `GET /runs`: a history is
    read in the order things were started, and a heartbeat must not move a run
    up the list while somebody is paging through it.

    Same rule as `GET /runs/{id}` (`resolve_run_reach`) for the same reason
    `list_runs` gives: two answers to "may I see this run" is how one of them
    ends up wrong. An agent the caller may not see is a 404, exactly as
    `GET /agents/{id}` answers it. A deleted agent's history stays readable to
    a tenant-wide reader and to whoever may see its department; an agent of
    another tenant is a 404.
    """
    reach = await resolve_run_reach(request, db, actor, perm(RUN, VIEW))
    agent = await run_reachable_agent(
        db, reach=reach, tenant_id=actor.principal.tenant_id, agent_id=agent_id
    )
    if agent is None or agent.tenant_id != actor.principal.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")

    base = select(m.AgentRun).where(
        m.AgentRun.tenant_id == actor.principal.tenant_id,
        m.AgentRun.agent_id == agent_id,
        # A rehearsal (test run) is seen only on the agent's Tests tab.
        m.AgentRun.source != "rehearsal",
        # Oscar's history is each member's own, count included.
        own_conversations(reach),
    )
    if source is not None:
        base = base.where(m.AgentRun.source == source)
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    rows = list(
        (
            await db.execute(
                base.order_by(m.AgentRun.created_at.desc(), m.AgentRun.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    # Start and end come from the transition log, not from created_at /
    # updated_at: a queued run waits before it starts, and updated_at moves on
    # every heartbeat and every later bookkeeping write (the evidence sweep).
    started: dict[uuid.UUID, dt.datetime] = {}
    finished: dict[uuid.UUID, dt.datetime] = {}
    terminal = [s.value for s in TERMINAL]
    if rows:
        tr = m.RunStateTransition
        spans = await db.execute(
            select(
                tr.run_id,
                func.min(tr.at).filter(tr.to_state == RunState.RUNNING.value),
                func.max(tr.at).filter(tr.to_state.in_(terminal)),
            )
            .where(tr.run_id.in_([r.id for r in rows]))
            .group_by(tr.run_id)
        )
        for run_id, first_running, last_terminal in spans.all():
            if first_running is not None:
                started[run_id] = first_running
            if last_terminal is not None:
                finished[run_id] = last_terminal

    hidden = await hidden_runs(db, rows, member_id=actor.member.id)
    return Page(
        items=[
            run_to_summary(
                r,
                hidden=r.id in hidden,
                started_at=started.get(r.id),
                # Only a run that is terminal NOW has an end.
                finished_at=finished.get(r.id) if r.state in terminal else None,
            )
            for r in rows
        ],
        total_count=int(total),
    )


@router.post("/agents/{agent_id}/run", response_model=RunDTO)
async def run(
    agent_id: uuid.UUID,
    body: RunAgentRequest,
    request: Request,
    db: DbSession,
    actor: _RunStarter,
) -> RunDTO:
    principal = actor.principal
    # The start reach (`agents.repo.start_reach`) is what the boards, the
    # Copilot's roster, delegation and agent match ask too: never a personal
    # agent the caller does not own, answered with the same 404 as no agent.
    reach = await resolve_start_reach(request, db, actor)
    agent = await run_reachable_agent(
        db, reach=reach, tenant_id=actor.principal.tenant_id, agent_id=agent_id
    )
    if agent is None or agent.deleted_at is not None or not in_start_reach(reach, agent):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    if agent.status == "pending_approval":
        raise HTTPException(status.HTTP_409_CONFLICT, "agent awaiting hire approval")

    context: dict[str, object] = {"task": body.task}
    if body.thing_ref_id is not None:
        await _refuse_unseen_thing(request, db, actor, body.thing_ref_id)
        context[THING_KEY] = str(body.thing_ref_id)
    # Record the originating operator ONLY for an operator principal (§12.5 A3):
    # this route has no role gate, so a plugin/agent token could reach it, and its
    # subject must NOT be resolved as ("operator", subject) in the audit trail --
    # that mirrors resolve_responsible's own kind=="operator" guard on the live
    # principal. A non-operator run falls through to agent/tenant attribution.
    if principal.kind == "operator":
        context["originating_operator"] = principal.subject
        # Whose run it is, and whose account it acts through, is told by the
        # member id alone (`runtime.person`, `connections.acting`).
        context["on_behalf_of"] = str(actor.member.id)
    if body.mcp_connection_id is not None:
        # Every gate of the run takes the connection its context names. One
        # answer for all the others, so an id tells nobody that it exists.
        own = await agent_connections(db, agent)
        named = next(
            (
                c
                for c in own
                if c.id == body.mcp_connection_id and RETIRED_KEY not in (c.config or {})
            ),
            None,
        )
        if named is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "connection_not_available"}
            )
        # Disconnected while the run is queued is disconnected for it.
        context.update(await handed_on(db, named, by=None))

    # enqueue_run commits `db` before publishing; run_to_dto(run_row) below only
    # reads already-loaded attributes (safe because the sessionmaker uses
    # expire_on_commit=False).
    run_row, _published = await enqueue_run(
        db, tenant_id=principal.tenant_id, agent_id=agent.id, context=context, source="manual"
    )
    return run_to_dto(run_row)


async def _refuse_unseen_thing(
    request: Request, db: DbSession, actor: HumanActor, ref_id: uuid.UUID
) -> None:
    """The answers of the map's own pages for what the person cannot open. Whether the agent
    may see it is not said here: it is looked up when the run begins (`world.given`)."""
    authority = await authority_for_principal(request, db, actor.principal)
    found = Named()
    # Whoever is no person asks for nobody, and the run would see nothing.
    if actor.principal.kind == "operator" and perm(WORLD, VIEW) in authority.tenant_wide:
        found = await named(
            db,
            tenant_id=actor.principal.tenant_id,
            member_id=actor.member.id,
            ref_ids=[ref_id],
        )
    if found.busy_for is not None:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            {"code": "too_many_queries"},
            headers={"Retry-After": str(found.busy_for)},
        )
    if ref_id not in found.names:
        silent = {"silent": list(found.silent)} if found.silent else {}
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "nothing_to_see", **silent})


@router.get("/agents/{agent_id}/workspace/files", response_model=WorkspaceFilesDTO)
async def list_workspace_files(
    agent_id: uuid.UUID, request: Request, db: DbSession, actor: _RunViewer
) -> WorkspaceFilesDTO:
    """Every file any of this agent's runs has produced -- via the
    `write_output_file` control tool or a synced `/workspace/output/` mount
    (see `oc8.runtime.workspace`) -- newest first. Every runtime can produce
    these now, so unlike the old disk-based listing there is no more
    per-runtime "not applicable" case: an agent that has never produced one
    just gets an empty list. Content is downloaded via the shared
    `GET /files/{attachment_id}` route, not a route of its own here.

    The files are run output, so they follow the run rule: an agent whose runs
    the caller may not see is a 404."""
    principal = actor.principal
    reach = await resolve_run_reach(request, db, actor, perm(RUN, VIEW))
    agent = await run_reachable_agent(
        db, reach=reach, tenant_id=actor.principal.tenant_id, agent_id=agent_id
    )
    if agent is None or agent.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")

    of_agent = m.AgentRun.agent_id == agent_id
    readable = await readable_runs(db, of_agent, member_id=actor.member.id)
    # A run still in its leg may not say yet what its file holds.
    readable_file = await readable_runs(
        db,
        m.FileAttachment.owner_id.in_(select(m.AgentRun.id).where(of_agent)),
        member_id=actor.member.id,
        stored=m.FileAttachment.data_rights.expression,
    )
    rows = (
        (
            await db.execute(
                select(m.FileAttachment)
                .join(m.AgentRun, m.AgentRun.id == m.FileAttachment.owner_id)
                .where(
                    m.FileAttachment.tenant_id == principal.tenant_id,
                    m.FileAttachment.owner_type == "agent_run",
                    of_agent,
                    own_conversations(reach),
                    readable,
                    readable_file,
                )
                .order_by(m.FileAttachment.created_at.desc(), m.FileAttachment.id.desc())
            )
        )
        .scalars()
        .all()
    )
    return WorkspaceFilesDTO(
        files=[
            WorkspaceFileDTO(
                id=str(row.id),
                filename=row.filename,
                content_type=row.content_type,
                size_bytes=row.size_bytes,
                run_id=str(row.owner_id),
                created_at=row.created_at.isoformat(),
            )
            for row in rows
            if _SPILL_BASENAME.fullmatch(row.filename) is None
        ]
    )


@router.get("/runs/{run_id}", response_model=RunDTO)
async def get_run(run_id: uuid.UUID, request: Request, db: DbSession, actor: _RunViewer) -> RunDTO:
    reach = await resolve_run_reach(request, db, actor, perm(RUN, VIEW))
    run_row = await _reachable_run(db, reach, actor, run_id)
    dto = run_to_dto(
        run_row,
        agent_version_no=await pinned_version_no(db, run_row),
        hidden=not await may_see_content(db, run_row, member_id=actor.member.id),
    )
    dto = dto.model_copy(update=await reader_doors(request, db, actor, run_row))
    if RunState(run_row.state) in TERMINAL:
        return dto
    # A stop on its way survives a reload and shows to every viewer.
    stops = await stop_requests(db, [run_row.id])
    return dto.model_copy(update=stop_fields(stops.get(run_row.id)))


@router.post("/runs/{run_id}/answer", response_model=RunDTO)
async def answer_run(
    run_id: uuid.UUID,
    body: AnswerRequest,
    request: Request,
    db: DbSession,
    actor: _RunController,
) -> RunDTO:
    principal = actor.principal
    # Run reach first: a run of an agent the caller may not reach is the same
    # 404 as no run at all, before any lock or answer is looked at.
    reach = await resolve_run_reach(request, db, actor, RUN_CONTROL)
    run_row = await _reachable_run(db, reach, actor, run_id)
    await _refuse_personal_run(db, actor, run_row)
    await _refuse_anothers_run(db, actor, run_row, answer=True)
    # The same lock the inbox and chat doors take, on the CLARIFICATION rows
    # (never the run, which a running executor holds): two answers to the same
    # question serialise, and the second finds it already answered.
    open_rows = list(
        (
            await db.execute(
                select(m.Clarification)
                .where(m.Clarification.run_id == run_row.id, m.Clarification.status == "open")
                .order_by(m.Clarification.created_at.desc())
                .execution_options(populate_existing=True)
                .with_for_update()
            )
        ).scalars()
    )
    await db.refresh(run_row)
    if run_row.state != RunState.WAITING_FOR_INPUT.value or not open_rows:
        raise HTTPException(status.HTTP_409_CONFLICT, "run is not waiting for input")
    # Record the answer, fold it into the run context, and re-queue the
    # already-existing run (not a new one, so publish_run, not enqueue_run).
    pending = (run_row.context or {}).get("pending_questions")
    try:
        structured = await resolve_clarification(
            db, run=run_row, answer=body.answer, answered_by=actor.member.id
        )
    except AnswerRefused as exc:
        # The secret gate every answer door shares: nothing was written.
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except QuestionError as exc:
        # Structured questions (spec §4.1): the written answer must fit them.
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    # A chat run's question answered here still shows in its chat (spec §4.1).
    await record_answer_turn(
        db,
        run=run_row,
        question=open_rows[0].question,
        pending=pending,
        structured=structured,
        text=body.answer,
        author_member_id=None,
        acting_member_id=actor.member.id,
        acting_role=principal.role,
    )
    # Built BEFORE the commit: the commit expires the row, and reading it
    # afterwards is IO outside the request's greenlet (MissingGreenlet) -- and
    # would run without the transaction-local tenant binding anyway.
    # `updated_at` is server-set on the flush, so reload it first.
    await db.refresh(run_row)
    hidden = not await may_see_content(db, run_row, member_id=actor.member.id)
    dto = run_to_dto(run_row, hidden=hidden)
    run_id = run_row.id
    await db.commit()
    await publish_run(run_id=run_id, tenant_id=principal.tenant_id)
    return dto


@router.post("/runs/{run_id}/message", status_code=status.HTTP_202_ACCEPTED)
async def message_run(
    run_id: uuid.UUID,
    body: RunMessageRequest,
    request: Request,
    db: DbSession,
    actor: _RunController,
) -> dict[str, str]:
    """Send a message to a RUNNING agent (live steering). Recorded in the
    append-only run_message table; the executor injects it as a user turn at its
    next step boundary (READ COMMITTED), so the agent answers inline without the
    run being suspended. Distinct from /answer, which resolves an ask_user."""
    text = body.body.strip()
    if not text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "body must not be empty")
    principal = actor.principal
    reach = await resolve_run_reach(request, db, actor, RUN_CONTROL)
    run_row = await _reachable_run(db, reach, actor, run_id)
    await _refuse_personal_run(db, actor, run_row)
    await _refuse_anothers_run(db, actor, run_row)
    if run_row.state in TERMINAL:
        raise HTTPException(status.HTTP_409_CONFLICT, "run has already finished")
    db.add(
        m.RunMessage(
            tenant_id=principal.tenant_id,
            run_id=run_id,
            # The id: by the time the run reads it, the name may be another's.
            author=str(actor.member.id),
            body=text,
        )
    )
    await db.commit()
    return {"status": "queued"}


@router.post("/runs/{run_id}/cancel", response_model=StoppedRunDTO)
async def cancel_run(
    run_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: _RunController,
    body: StopRunRequest | None = None,
) -> StoppedRunDTO:
    """Cancel a run cooperatively (§7.2, Paperclip A5). Records the operator's
    intent as a run_cancellation row; the executor (the sole agent_run.state
    mutator) applies it. This is deliberately NOT synchronous, so the returned
    DTO reports the run's CURRENT state, not `interrupted`:

    - queued  -> skipped before start on the worker's next pickup (agent freed then).
    - running -> stopped at the next step boundary, before the next LLM call.
    - waiting_for_approval -> the cards it waits on are expired and the run is
      re-queued, so it is skipped before start like a queued one.
    - waiting_for_input -> the same: its open questions are closed (nobody
      will answer them now) and the run is re-queued, so the before-start
      check ends it and frees its agent.

    `force` (optional body, `Stopp erzwingen`; the same permission): the
    executor that owns the run aborts the model or tool call in flight within
    about a second instead of waiting for the next step boundary; a run
    nothing owns any more (its heartbeat silent) is closed here at once.

    Callers must therefore inspect the returned `state` and `stopping` (and
    poll) rather than assume a 200 means the run has already stopped.

    409 if the run is already terminal; 404 if missing, cross-tenant (RLS), or
    a run of an agent the caller may not see.
    Idempotent: a second cancel adds no duplicate row.

    A run of a personal agent the caller does not own (ruling U1), or a
    colleague's run with Oscar: the stop is still theirs -- an emergency stop,
    so its reach (`cancel_reach`) keeps both -- but nothing of the run comes back: the answer
    is `_stopped_dto`, ids and state only, and the `run.cancel` audit entry
    names who stopped it (`actor_id`) and the run, never what it did.
    """
    principal = actor.principal
    reach = await resolve_cancel_reach(request, db, actor)
    run_row = await _reachable_run(db, reach, actor, run_id)
    private = await _private_to_caller(db, actor, run_row) or await is_others_oscar_run(
        db, run_row, actor.scope.member_id
    )

    current = RunState(run_row.state)
    if current in TERMINAL:
        raise HTTPException(status.HTTP_409_CONFLICT, f"run already {current.value}")

    # The same unlocked run_cancellation row the chat's Stop writes; see
    # oc8.runtime.cancellation.
    await record_operator_cancel(
        db,
        run=run_row,
        principal=principal,
        actor_id=actor.member.id,
        force=body is not None and body.force,
    )
    # A parked run was re-queued by the cancel, an ownerless forced one ended:
    # report that state, read back while the tenant binding of this
    # transaction still holds.
    await db.refresh(run_row)
    hidden = not await may_see_content(db, run_row, member_id=actor.member.id)
    dto = _stopped_dto(run_row) if private else run_to_dto(run_row, hidden=hidden)
    stopping = RunState(run_row.state) not in TERMINAL
    if stopping:
        stops = await stop_requests(db, [run_row.id])
        dto = dto.model_copy(update=stop_fields(stops.get(run_row.id)))
    stopped = StoppedRunDTO(**dto.model_dump(), stopping=stopping)
    await db.commit()
    return stopped


def _stopped_dto(run: m.AgentRun) -> RunDTO:
    """What a stop of a private run answers (U1): the metadata an admin keeps
    (R2) -- ids, state, phase, heartbeat -- and none of the content: no task,
    output, failure text, tool calls, question or rendered output."""
    return RunDTO(
        id=str(run.id),
        agent_id=str(run.agent_id),
        state=run.state,
        phase=run.phase,
        updated_at=run.updated_at.isoformat(),
    )
