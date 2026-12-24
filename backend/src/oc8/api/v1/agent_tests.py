"""Agent tests over HTTP: an agent's test cases, its suites and its test gate.

Reads (`GET .../tests`, `GET .../test-suites/{id}`) are whoever may read the
agent's Versions tab: the same gate, `agent_version:view` and the
personal-content 404 (`agents._visible_agent_or_404`) -- a test case is the
agent's content, and a suite's answers come from its configuration.

Writes to cases and starting a suite are agent writes (`require_agent_write`
and `authorize_agent_write`, first in the body). Switching the gate is the
publish shape (`agents_write._authorize_publish`) with its own right,
`agent_test_gate:manage`: whoever publishes must not by that alone be able to
turn off the check that may refuse the publish. While the gate blocks, editing
or archiving a case needs that right too -- otherwise an editor slips past the
gate by archiving the failing case. Adding a case only tightens it.

A rehearsal reads live systems, so its answer, its tool calls and the judge's
reason (which may quote the answer) are a run's transcript: shown only to a
caller with run reach over the agent (`run:view`, as `list_agent_runs` asks
it). Anybody else gets verdicts and a cut-down tool list (`details_hidden`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent_tests import cases as test_cases
from oc8.agent_tests import suites
from oc8.agent_tests.gate import evaluate_block
from oc8.agents.repo import resolve_run_reach, run_reachable_agent
from oc8.agents.versioning import payload_hash, snapshot_agent
from oc8.api.deps import (
    DbSession,
    authorize_agent_write,
    authorize_in_department,
    require_agent_write,
    require_departmental,
)
from oc8.api.v1.agents import _visible_agent_or_404
from oc8.api.v1.agents_write import _load_agent
from oc8.api.v1.run import run_to_dto
from oc8.audit import append_event
from oc8.authz.authority import authority_for_principal
from oc8.authz.permissions import AGENT_TEST_GATE_MANAGE, AGENT_VERSION, RUN, VIEW, perm
from oc8.authz.scope import HumanActor, holds_in_department
from oc8.data_rights.results import hidden_among
from oc8.runtime.registry import runtime_supports_rehearsal
from oc8.schemas.dto import (
    AgentTestCaseDTO,
    AgentTestResultDTO,
    AgentTestsDTO,
    AgentTestSuiteDTO,
)
from oc8.schemas.requests import (
    AgentTestCaseCreateRequest,
    AgentTestCaseUpdateRequest,
    AgentTestGateRequest,
)

router = APIRouter()

_AGENT_NOT_FOUND = "agent not found"

#: What of a tool call a caller without run reach sees: that it happened and
#: how it ended, never what it sent or got back.
_HIDDEN_CALL_KEYS = ("tool", "state", "step", "simulated", "wouldAsk")


async def _sees_runs(request: Request, db: AsyncSession, actor: HumanActor, agent: m.Agent) -> bool:
    """May the caller read this agent's runs? The question `list_agent_runs`
    asks, answered the same way."""
    reach = await resolve_run_reach(request, db, actor, perm(RUN, VIEW))
    reachable = await run_reachable_agent(
        db, reach=reach, tenant_id=actor.principal.tenant_id, agent_id=agent.id
    )
    return reachable is not None


async def _hidden(
    db: AsyncSession, actor: HumanActor, results: Iterable[m.AgentTestResult]
) -> frozenset[uuid.UUID]:
    """The results' runs that read data the caller may not see."""
    return await hidden_among(db, (r.agent_run_id for r in results), member_id=actor.member.id)


def _result_dto(
    result: m.AgentTestResult,
    case: m.AgentTestCase,
    run: m.AgentRun | None = None,
    *,
    sees_runs: bool,
) -> AgentTestResultDTO:
    """`run` given (a suite's detail): its answer and tool calls, read as the
    run detail reads them (`run.run_to_dto`). Without `sees_runs` the answer
    and the reason are dropped and each call is cut to `_HIDDEN_CALL_KEYS`."""
    answer: str | None = None
    tool_calls: list[dict[str, object]] = []
    if run is not None:
        detail = run_to_dto(run)
        answer = detail.output if isinstance(detail.output, str) else None
        tool_calls = [call for call in detail.tool_calls if isinstance(call, dict)]
    if not sees_runs:
        return AgentTestResultDTO(
            suite_id=str(result.suite_run_id),
            case_id=str(case.id),
            title=case.title,
            verdict=result.verdict,
            run_id=str(result.agent_run_id) if result.agent_run_id is not None else None,
            tool_calls=[
                {key: call[key] for key in _HIDDEN_CALL_KEYS if key in call} for call in tool_calls
            ],
            details_hidden=True,
        )
    return AgentTestResultDTO(
        suite_id=str(result.suite_run_id),
        case_id=str(case.id),
        title=case.title,
        verdict=result.verdict,
        reason=result.reason,
        run_id=str(result.agent_run_id) if result.agent_run_id is not None else None,
        answer=answer,
        tool_calls=tool_calls,
    )


def _case_dto(
    case: m.AgentTestCase,
    last_result: m.AgentTestResult | None = None,
    *,
    sees_runs: bool,
    hidden: Collection[uuid.UUID] = (),
) -> AgentTestCaseDTO:
    return AgentTestCaseDTO(
        id=str(case.id),
        title=case.title,
        input=case.input,
        expectation=case.expectation,
        source=case.source,
        last_result=(
            _result_dto(
                last_result, case, sees_runs=sees_runs and last_result.agent_run_id not in hidden
            )
            if last_result is not None
            else None
        ),
    )


def _suite_dto(
    suite: m.AgentTestSuiteRun,
    *,
    total: int,
    results: list[AgentTestResultDTO] | None = None,
) -> AgentTestSuiteDTO:
    return AgentTestSuiteDTO(
        id=str(suite.id),
        agent_version_id=str(suite.agent_version_id) if suite.agent_version_id else None,
        trigger=suite.trigger,
        state=suite.state,
        passed=suite.passed,
        failed=suite.failed,
        errored=suite.errored,
        total=total,
        tokens_in=suite.tokens_in,
        tokens_out=suite.tokens_out,
        started_by=str(suite.started_by) if suite.started_by else None,
        started_at=suite.started_at.isoformat(),
        finished_at=suite.finished_at.isoformat() if suite.finished_at else None,
        results=results or [],
    )


async def _case_dto_with_result(
    request: Request, db: AsyncSession, actor: HumanActor, agent: m.Agent, case: m.AgentTestCase
) -> AgentTestCaseDTO:
    last = await test_cases.last_results(db, [case.id])
    sees_runs = await _sees_runs(request, db, actor, agent)
    hidden = await _hidden(db, actor, last.values())
    return _case_dto(case, last.get(case.id), sees_runs=sees_runs, hidden=hidden)


async def _tests_dto(
    request: Request, db: AsyncSession, actor: HumanActor, agent: m.Agent
) -> AgentTestsDTO:
    """The whole Tests tab of an agent its caller is authorized for."""
    rows = await test_cases.active_cases(db, agent.id)
    last = await test_cases.last_results(db, [case.id for case in rows])
    latest = await suites.latest_suite(db, agent.id)
    draft = await suites.draft_suite(db, agent)
    counts = await suites.case_counts(db, [s.id for s in (latest, draft) if s is not None])
    authority = await authority_for_principal(request, db, actor.principal)
    sees_runs = await _sees_runs(request, db, actor, agent)
    hidden = await _hidden(db, actor, last.values())
    # The publish hook's own decision for the draft as it is now, so the
    # publish bar shows what a publish would meet (`gate.evaluate_block`).
    allowed, reason = await evaluate_block(db, agent, payload_hash(await snapshot_agent(db, agent)))
    return AgentTestsDTO(
        available=await runtime_supports_rehearsal(db, agent),
        gate=agent.test_gate,
        may_change_gate=holds_in_department(
            authority, actor.scope, AGENT_TEST_GATE_MANAGE, agent.department_id
        ),
        cases=[
            _case_dto(case, last.get(case.id), sees_runs=sees_runs, hidden=hidden) for case in rows
        ],
        latest_suite=_suite_dto(latest, total=counts.get(latest.id, 0)) if latest else None,
        draft_suite=_suite_dto(draft, total=counts.get(draft.id, 0)) if draft else None,
        publish_allowed=allowed,
        block_reason=reason,
    )


async def _writable_agent(
    request: Request, db: AsyncSession, actor: HumanActor, agent_id: uuid.UUID
) -> m.Agent:
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, _AGENT_NOT_FOUND),
    )
    return agent


async def _case_or_404(db: AsyncSession, agent: m.Agent, case_id: uuid.UUID) -> m.AgentTestCase:
    case = await test_cases.active_case(db, agent.id, case_id)
    if case is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "test case not found")
    return case


async def _refuse_unless_gate_manager(
    request: Request, db: AsyncSession, actor: HumanActor, agent: m.Agent
) -> None:
    """While the gate blocks, changing or archiving a case is changing the
    gate: it needs `agent_test_gate:manage` in the agent's department. The
    caller already passed `authorize_agent_write`, so the department is one
    they may see and a 403 confirms nothing new."""
    if agent.test_gate != "block":
        return
    authority = await authority_for_principal(request, db, actor.principal)
    if not holds_in_department(authority, actor.scope, AGENT_TEST_GATE_MANAGE, agent.department_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            {"error": "gate_manage_required", "permission": AGENT_TEST_GATE_MANAGE},
        )


async def _audit(
    db: AsyncSession, actor: HumanActor, action: str, resource: dict[str, object]
) -> None:
    await append_event(
        db,
        tenant_id=actor.principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action=action,
        resource=resource,
        principal=actor.principal,
    )


@router.get("/agents/{agent_id}/tests", response_model=AgentTestsDTO)
async def get_agent_tests(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT_VERSION, VIEW)))],
) -> AgentTestsDTO:
    agent = await _visible_agent_or_404(request, db, actor, agent_id)
    return await _tests_dto(request, db, actor, agent)


@router.post(
    "/agents/{agent_id}/tests",
    response_model=AgentTestCaseDTO,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent_test_case(
    agent_id: uuid.UUID,
    body: AgentTestCaseCreateRequest,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentTestCaseDTO:
    agent = await _writable_agent(request, db, actor, agent_id)
    try:
        case = await test_cases.create_case(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            title=body.title,
            input=body.input,
            expectation=body.expectation,
            source=body.source,
            source_message_id=body.source_message_id,
            created_by=actor.member.id,
        )
    except test_cases.TooManyCases as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"error": "too_many_cases", "limit": test_cases.MAX_CASES},
        ) from exc
    await _audit(
        db,
        actor,
        "agent_test.case_created",
        {"agent_id": str(agent.id), "case_id": str(case.id), "title": case.title},
    )
    return _case_dto(case, sees_runs=False)


@router.patch("/agents/{agent_id}/tests/{case_id}", response_model=AgentTestCaseDTO)
async def update_agent_test_case(
    agent_id: uuid.UUID,
    case_id: uuid.UUID,
    body: AgentTestCaseUpdateRequest,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentTestCaseDTO:
    agent = await _writable_agent(request, db, actor, agent_id)
    case = await _case_or_404(db, agent, case_id)
    await _refuse_unless_gate_manager(request, db, actor, agent)
    changed = body.model_dump(exclude_none=True)
    # Each field now this person's once they change it: a rehearsal lends the
    # suite starter's personal accounts only to a case whose input (what the
    # agent does) and expectation (the verdict anyone may read) are both the
    # starter's. A title edit, or resending the same text, changes neither.
    if "input" in changed and changed["input"] != case.input:
        case.input_by = actor.member.id
    if "expectation" in changed and changed["expectation"] != case.expectation:
        case.expectation_by = actor.member.id
    for field, value in changed.items():
        setattr(case, field, value)
    await db.flush()
    if changed:
        await _audit(
            db,
            actor,
            "agent_test.case_updated",
            {"agent_id": str(agent.id), "case_id": str(case.id), "fields": sorted(changed)},
        )
    return await _case_dto_with_result(request, db, actor, agent, case)


@router.delete(
    "/agents/{agent_id}/tests/{case_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def archive_agent_test_case(
    agent_id: uuid.UUID,
    case_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> Response:
    agent = await _writable_agent(request, db, actor, agent_id)
    case = await _case_or_404(db, agent, case_id)
    await _refuse_unless_gate_manager(request, db, actor, agent)
    await test_cases.archive_case(db, case)
    await _audit(
        db,
        actor,
        "agent_test.case_archived",
        {"agent_id": str(agent.id), "case_id": str(case.id)},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/agents/{agent_id}/test-suites",
    response_model=AgentTestSuiteDTO,
    status_code=status.HTTP_201_CREATED,
)
async def start_agent_test_suite(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentTestSuiteDTO:
    """Run every active case against the current draft, as the caller.

    `start_suite` commits (each rehearsal is enqueued committed); it refuses
    before writing anything, so a refusal leaves nothing behind. The audit
    event follows the start and is committed with the request."""
    agent = await _writable_agent(request, db, actor, agent_id)
    try:
        suite = await suites.start_suite(
            db, agent=agent, member_id=actor.member.id, trigger="manual"
        )
    except suites.SuiteRunning as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, {"error": "suite_running"}) from exc
    except suites.NoCases as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, {"error": "no_cases"}) from exc
    except suites.TestsUnavailable as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, {"error": "tests_unavailable"}) from exc
    await _audit(
        db,
        actor,
        "agent_test.suite_started",
        {"agent_id": str(agent.id), "suite_id": str(suite.id)},
    )
    counts = await suites.case_counts(db, [suite.id])
    return _suite_dto(suite, total=counts.get(suite.id, 0))


@router.get(
    "/agents/{agent_id}/test-suites/{suite_id}",
    response_model=AgentTestSuiteDTO,
)
async def get_agent_test_suite(
    agent_id: uuid.UUID,
    suite_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT_VERSION, VIEW)))],
) -> AgentTestSuiteDTO:
    agent = await _visible_agent_or_404(request, db, actor, agent_id)
    suite = await suites.suite_of_agent(db, agent.id, suite_id)
    if suite is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "test suite not found")
    rows = await suites.suite_results(db, suite.id)
    sees_runs = await _sees_runs(request, db, actor, agent)
    hidden = await _hidden(db, actor, (result for result, _case, _run in rows))
    return _suite_dto(
        suite,
        total=len(rows),
        results=[
            _result_dto(
                result, case, run, sees_runs=sees_runs and result.agent_run_id not in hidden
            )
            for result, case, run in rows
        ],
    )


@router.put(
    "/agents/{agent_id}/test-gate",
    response_model=AgentTestsDTO,
    # The governed act: `agent_test_gate:manage`, tenant-wide or by the
    # owner's seat in a personal department, narrowed to THIS agent's
    # department in the body. `require_agent_write` is the department door.
    dependencies=[Depends(require_departmental(AGENT_TEST_GATE_MANAGE))],
)
async def set_agent_test_gate(
    agent_id: uuid.UUID,
    body: AgentTestGateRequest,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentTestsDTO:
    agent = await _writable_agent(request, db, actor, agent_id)
    await authorize_in_department(
        request,
        db,
        actor.principal,
        AGENT_TEST_GATE_MANAGE,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, _AGENT_NOT_FOUND),
        scope=actor.scope,
    )
    before = agent.test_gate
    if body.gate != before:
        agent.test_gate = body.gate
        await db.flush()
        await _audit(
            db,
            actor,
            "agent.test_gate_changed",
            {"agent_id": str(agent.id), "from": before, "to": body.gate},
        )
    return await _tests_dto(request, db, actor, agent)
