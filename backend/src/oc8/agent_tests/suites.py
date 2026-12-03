"""Test suites: every active case of an agent run as a rehearsal against one
frozen configuration, at most `MAX_PARALLEL` at a time, each graded by the
judge as its run ends.

A suite moves on in two ways: the executor grades a rehearsal as soon as it
ends (`schedule_grading`), and housekeeping (`sweep_all_suites`) grades any
ended run nobody graded -- a worker can die in between -- and fails a suite
that made no progress for `SUITE_TIMEOUT`, so none stays `running` for ever.

Several functions here COMMIT the session they are given: starting a case is
`enqueue_run`, which commits. They re-bind the tenant afterwards, so the
caller's session stays usable."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from typing import Any, Literal

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.rehearsal import REHEARSAL_SOURCE
from oc8.agent_tests import judge
from oc8.agents.versioning import payload_hash, snapshot_agent, version_payload
from oc8.realtime.bus import get_event_bus
from oc8.runtime.intake import enqueue_run
from oc8.runtime.registry import runtime_supports_rehearsal
from oc8.runtime.states import TERMINAL, RunState

logger = logging.getLogger(__name__)

#: Cases of one suite running at the same time. One: a rehearsal takes the
#: agent's run slot like any run, so test runs wait in the same queue as real
#: work and can delay it -- one at a time keeps that delay to a single run.
MAX_PARALLEL = 1
#: An open suite where no case started or was graded for this long is failed
#: by housekeeping.
SUITE_TIMEOUT = dt.timedelta(minutes=30)
SUITE_EVENT = "agent_test.suite"
TIMED_OUT = "Timed out"
#: The cancellation kind of a rehearsal stopped because its suite timed out.
TIMED_OUT_KIND = "agent_test_timed_out"

_OPEN_STATES = ("queued", "running")
_TERMINAL_STATES = tuple(state.value for state in TERMINAL)


class SuiteRunning(Exception):
    """The agent already has a suite queued or running."""


class TestsUnavailable(Exception):
    """The agent's runtime does not declare rehearsal support."""


class NoCases(Exception):
    """The agent has no active test case."""


async def _rebind(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """The tenant binding is transaction-local; a commit ends it."""
    await db.execute(
        text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
    )


async def _publish(suite: m.AgentTestSuiteRun) -> None:
    await get_event_bus().publish_event(
        suite.tenant_id,
        SUITE_EVENT,
        {"agent_id": str(suite.agent_id), "suite_id": str(suite.id), "state": suite.state},
        source=f"oc8/agent-test/{suite.id}",
    )


def rehearsal_context(suite: m.AgentTestSuiteRun, case: m.AgentTestCase) -> dict[str, Any]:
    """The context a case's rehearsal starts with. `rehearsal` holds what the
    case said when its run was queued -- the input, the expectation and who
    wrote each -- so a later edit changes neither whose personal accounts the
    run may use (`agent.rehearsal.withholds_personal_accounts`) nor what the
    judge grades against (`_verdict`). Server-set: intake strips a
    `rehearsal` key from any other source."""
    return {
        "rehearsal": {
            "suite_run_id": str(suite.id),
            "case_id": str(case.id),
            "input": case.input,
            "expectation": case.expectation,
            "input_by": str(case.input_by),
            "expectation_by": str(case.expectation_by),
        },
        "task": case.input,
    }


async def _start_case(
    db: AsyncSession,
    suite: m.AgentTestSuiteRun,
    result: m.AgentTestResult,
    case: m.AgentTestCase,
) -> None:
    """Enqueue the rehearsal for one case. The idempotency key makes a second
    start of the same case (two graders racing to fill a free slot) reuse the
    first run. Commits."""
    run, _published = await enqueue_run(
        db,
        tenant_id=suite.tenant_id,
        agent_id=suite.agent_id,
        context=rehearsal_context(suite, case),
        source=REHEARSAL_SOURCE,
        idempotency_key=f"agent-test:{suite.id}:{case.id}",
    )
    await _rebind(db, suite.tenant_id)
    result.agent_run_id = run.id
    await db.flush()


async def _finish(
    db: AsyncSession, suite: m.AgentTestSuiteRun, state: Literal["done", "failed"]
) -> None:
    """End the suite, commit, then tell the Tests tab."""
    suite.state = state
    suite.finished_at = dt.datetime.now(dt.UTC)
    await db.commit()
    await _rebind(db, suite.tenant_id)
    await _publish(suite)


async def start_suite(
    db: AsyncSession,
    *,
    agent: m.Agent,
    member_id: uuid.UUID,
    trigger: Literal["manual", "publish"],
    version: m.AgentVersion | None = None,
) -> m.AgentTestSuiteRun:
    """Start a suite for `agent`'s active cases against `version`, or against
    the current draft when None. Every rehearsal runs as `member_id`: a
    rehearsal with nobody to act as fails, so a suite needs a member (a
    publish-triggered one runs as the publisher). Commits."""
    if member_id is None:
        raise ValueError("a test suite runs as a member")
    # One suite per agent: two starts at once serialise here, and the second
    # sees the first.
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"agent-test-suite:{agent.id}", 0)))
    )
    open_suite = await db.scalar(
        select(m.AgentTestSuiteRun.id)
        .where(
            m.AgentTestSuiteRun.agent_id == agent.id,
            m.AgentTestSuiteRun.state.in_(_OPEN_STATES),
        )
        .limit(1)
    )
    if open_suite is not None:
        raise SuiteRunning(str(open_suite))
    if not await runtime_supports_rehearsal(db, agent):
        raise TestsUnavailable(str(agent.id))
    cases = list(
        (
            await db.execute(
                select(m.AgentTestCase)
                .where(
                    m.AgentTestCase.agent_id == agent.id,
                    m.AgentTestCase.archived_at.is_(None),
                )
                .order_by(m.AgentTestCase.created_at, m.AgentTestCase.id)
            )
        )
        .scalars()
        .all()
    )
    if not cases:
        raise NoCases(str(agent.id))

    if version is not None:
        payload = version_payload(version)
        digest = version.payload_hash
    else:
        payload = await snapshot_agent(db, agent)
        digest = payload_hash(payload)
    suite = m.AgentTestSuiteRun(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        agent_version_id=version.id if version is not None else None,
        payload=payload,
        payload_hash=digest,
        trigger=trigger,
        state="running",
        started_by=member_id,
    )
    db.add(suite)
    await db.flush()
    results = [
        m.AgentTestResult(tenant_id=agent.tenant_id, suite_run_id=suite.id, case_id=case.id)
        for case in cases
    ]
    db.add_all(results)
    await db.flush()
    for result, case in list(zip(results, cases, strict=True))[:MAX_PARALLEL]:
        await _start_case(db, suite, result, case)
    await _publish(suite)
    return suite


def _run_tokens(run: m.AgentRun) -> tuple[int, int]:
    """(in, out) the run's model steps used, as its steps recorded them -- the
    count the run's own token limit reads (`run_limits.run_tokens`)."""
    tokens_in = tokens_out = 0
    for step in (run.context or {}).get("stepTimings") or []:
        if isinstance(step, dict):
            tokens_in += int(step.get("tokens_in") or 0)
            tokens_out += int(step.get("tokens_out") or 0)
    return tokens_in, tokens_out


def _suite_and_case(run: m.AgentRun) -> tuple[uuid.UUID, uuid.UUID] | None:
    rehearsal = (run.context or {}).get("rehearsal")
    if not isinstance(rehearsal, dict):
        return None
    try:
        return uuid.UUID(str(rehearsal.get("suite_run_id"))), uuid.UUID(
            str(rehearsal.get("case_id"))
        )
    except ValueError:
        return None


async def _result_of(
    db: AsyncSession, suite_id: uuid.UUID, case_id: uuid.UUID, *, lock: bool = False
) -> m.AgentTestResult | None:
    query = select(m.AgentTestResult).where(
        m.AgentTestResult.suite_run_id == suite_id, m.AgentTestResult.case_id == case_id
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


async def _verdict(
    db: AsyncSession, run: m.AgentRun, suite: m.AgentTestSuiteRun, case_id: uuid.UUID
) -> judge.Verdict:
    if run.state != RunState.DONE.value:
        return judge.Verdict("error", f"The test run did not finish: {run.state}")
    agent = await db.get(m.Agent, suite.agent_id)
    # Graded against the case as it was when its run was queued
    # (`rehearsal_context`), never the live row: an expectation changed while
    # the suite ran would turn the verdict into an oracle on what the run saw.
    ctx = run.context or {}
    case = judge.GradedCase.of_run(case_id, ctx.get("rehearsal"))
    if case is None or agent is None:
        return judge.Verdict("error", "The test case or its agent is gone.")
    # Read as the run detail reads them (`api/v1/run.run_to_dto`).
    output = ctx.get("output")
    return await judge.grade(
        db,
        tenant_id=run.tenant_id,
        agent=agent,
        case=case,
        answer=output if isinstance(output, str) else "",
        tool_calls=list(ctx.get("toolCalls") or []),
        run=run,
        contains_restricted=bool(ctx.get("contains_restricted")),
    )


async def grade_finished(db: AsyncSession, run_id: uuid.UUID) -> None:
    """Grade the ended rehearsal `run_id`, start the suite's next case, and
    finish the suite after its last one. A no-op unless the run has ended and
    its result is still pending, so it is safe to call more than once."""
    run = await db.get(m.AgentRun, run_id)
    if run is None or run.source != REHEARSAL_SOURCE or run.state not in _TERMINAL_STATES:
        return
    ids = _suite_and_case(run)
    if ids is None:
        return
    suite_id, case_id = ids
    suite = await db.get(m.AgentTestSuiteRun, suite_id)
    result = await _result_of(db, suite_id, case_id)
    if (
        suite is None
        or suite.agent_id != run.agent_id
        or suite.state != "running"
        or result is None
        or result.verdict != "pending"
    ):
        return
    # The judge is asked outside any lock: it is a model call.
    verdict = await _verdict(db, run, suite, case_id)

    suite = await db.get(
        m.AgentTestSuiteRun, suite_id, with_for_update=True, populate_existing=True
    )
    result = await _result_of(db, suite_id, case_id, lock=True)
    if suite is None or suite.state != "running" or result is None or result.verdict != "pending":
        return
    result.verdict = verdict.verdict
    result.reason = verdict.reason
    result.agent_run_id = run.id
    if verdict.verdict == "pass":
        suite.passed += 1
    elif verdict.verdict == "fail":
        suite.failed += 1
    else:
        suite.errored += 1
    tokens_in, tokens_out = _run_tokens(run)
    if verdict.usage is not None:
        tokens_in += verdict.usage.tokens_in
        tokens_out += verdict.usage.tokens_out
    suite.tokens_in += tokens_in
    suite.tokens_out += tokens_out
    await db.flush()
    await _advance(db, suite)


async def _advance(db: AsyncSession, suite: m.AgentTestSuiteRun) -> None:
    """Fill the free slots with the next cases, or finish a suite with none
    left. The caller holds the suite's row lock."""
    pending = list(
        (
            await db.execute(
                select(m.AgentTestResult)
                .join(m.AgentTestCase, m.AgentTestCase.id == m.AgentTestResult.case_id)
                .where(
                    m.AgentTestResult.suite_run_id == suite.id,
                    m.AgentTestResult.verdict == "pending",
                )
                .order_by(m.AgentTestCase.created_at, m.AgentTestCase.id)
            )
        )
        .scalars()
        .all()
    )
    if not pending:
        await _finish(db, suite, "done")
        return
    running = sum(1 for result in pending if result.agent_run_id is not None)
    waiting = [result for result in pending if result.agent_run_id is None]
    for result in waiting[: max(0, MAX_PARALLEL - running)]:
        case = await db.get(m.AgentTestCase, result.case_id)
        assert case is not None  # joined above
        await _start_case(db, suite, result, case)


async def sweep_suites(db: AsyncSession) -> None:
    """One housekeeping pass over the session's tenant: grade every ended
    rehearsal still pending, then fail open suites with no progress for
    `SUITE_TIMEOUT`. One run or suite that fails is logged and skipped; the
    rest of the pass goes on. Commits."""
    tenant_id = uuid.UUID(str(await db.scalar(text("SELECT current_setting('app.tenant_id')"))))
    ended = (
        (
            await db.execute(
                select(m.AgentRun.id)
                .join(m.AgentTestResult, m.AgentTestResult.agent_run_id == m.AgentRun.id)
                .join(
                    m.AgentTestSuiteRun,
                    m.AgentTestSuiteRun.id == m.AgentTestResult.suite_run_id,
                )
                .where(
                    m.AgentTestSuiteRun.state == "running",
                    m.AgentTestResult.verdict == "pending",
                    m.AgentRun.state.in_(_TERMINAL_STATES),
                )
            )
        )
        .scalars()
        .all()
    )
    for run_id in ended:
        try:
            await grade_finished(db, run_id)
        except Exception:
            logger.exception("agent tests: grading run %s failed in the sweep", run_id)
            await db.rollback()
            await _rebind(db, tenant_id)

    for suite_id in await _stalled_suites(db):
        try:
            await _time_out(db, suite_id)
        except Exception:
            logger.exception("agent tests: timing out suite %s failed", suite_id)
            await db.rollback()
            await _rebind(db, tenant_id)


async def _stalled_suites(db: AsyncSession) -> list[uuid.UUID]:
    """Open suites where nothing moved for `SUITE_TIMEOUT`: no case started
    or graded. A result's `updated_at` moves on both (its run is stamped on
    start, its verdict on grading), so the newest one is the suite's last
    progress. Not the suite's age: an agent runs one run at a time
    (`take_run_slot`), so a big suite may rightly take longer."""
    last_progress = (
        select(func.max(m.AgentTestResult.updated_at))
        .where(m.AgentTestResult.suite_run_id == m.AgentTestSuiteRun.id)
        .scalar_subquery()
    )
    cutoff = dt.datetime.now(dt.UTC) - SUITE_TIMEOUT
    return list(
        (
            await db.execute(
                select(m.AgentTestSuiteRun.id).where(
                    m.AgentTestSuiteRun.state.in_(_OPEN_STATES),
                    func.coalesce(last_progress, m.AgentTestSuiteRun.started_at) < cutoff,
                )
            )
        )
        .scalars()
        .all()
    )


async def _time_out(db: AsyncSession, suite_id: uuid.UUID) -> None:
    """Fail a stalled suite: its pending cases become errors and its open
    rehearsals are cancelled, so they stop spending tokens."""
    from oc8.runtime.cancellation import record_operator_cancel

    suite = await db.get(
        m.AgentTestSuiteRun, suite_id, with_for_update=True, populate_existing=True
    )
    if suite is None or suite.state not in _OPEN_STATES:
        return
    pending = (
        (
            await db.execute(
                select(m.AgentTestResult)
                .where(
                    m.AgentTestResult.suite_run_id == suite.id,
                    m.AgentTestResult.verdict == "pending",
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for result in pending:
        result.verdict = "error"
        result.reason = TIMED_OUT
    suite.errored += len(pending)
    # By the suite named in the run's context, not `agent_run_id`: a run
    # enqueued just before a crash may not carry its result's stamp.
    open_runs = (
        (
            await db.execute(
                select(m.AgentRun).where(
                    m.AgentRun.agent_id == suite.agent_id,
                    m.AgentRun.source == REHEARSAL_SOURCE,
                    m.AgentRun.context["rehearsal"]["suite_run_id"].astext == str(suite.id),
                    m.AgentRun.state.notin_(_TERMINAL_STATES),
                )
            )
        )
        .scalars()
        .all()
    )
    for run in open_runs:
        await record_operator_cancel(
            db,
            run=run,
            principal=None,
            actor_id=None,
            resource_extra={"reason": TIMED_OUT_KIND, "agent_test_suite_id": str(suite.id)},
            cancellation_kind=TIMED_OUT_KIND,
            actor_type="system",
        )
    logger.warning(
        "agent test suite %s timed out: %d cases left, %d runs cancelled",
        suite.id,
        len(pending),
        len(open_runs),
    )
    await _finish(db, suite, "failed")


async def sweep_all_suites() -> None:
    """`sweep_suites` in every active tenant; one tenant's failure does not
    stop the others. One tick of the run worker's housekeeping."""
    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_active_tenant_ids

    for tenant_id in await list_active_tenant_ids():
        try:
            async with tenant_session(tenant_id) as db:
                await sweep_suites(db)
        except Exception:
            logger.warning("agent tests: sweep failed for tenant %s", tenant_id, exc_info=True)


#: Grading tasks in flight. The event loop holds tasks only weakly; this set
#: keeps them alive until they finish.
_grading: set[asyncio.Task[None]] = set()


async def _grade_in_own_session(tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    from oc8.db.session import tenant_session

    try:
        async with tenant_session(tenant_id) as db:
            await grade_finished(db, run_id)
    except Exception:
        # Housekeeping grades it on its next pass.
        logger.warning("agent tests: grading run %s failed", run_id, exc_info=True)


def schedule_grading(*, tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    """Grade an ended rehearsal in the background, in a session of its own:
    the judge is a model call the worker must not wait for."""
    task = asyncio.get_running_loop().create_task(_grade_in_own_session(tenant_id, run_id))
    _grading.add(task)
    task.add_done_callback(_grading.discard)


# ------------------------------------------------------------------- reads


async def latest_suite(db: AsyncSession, agent_id: uuid.UUID) -> m.AgentTestSuiteRun | None:
    """The agent's newest suite, in any state."""
    suite: m.AgentTestSuiteRun | None = await db.scalar(
        select(m.AgentTestSuiteRun)
        .where(m.AgentTestSuiteRun.agent_id == agent_id)
        .order_by(m.AgentTestSuiteRun.started_at.desc(), m.AgentTestSuiteRun.id.desc())
        .limit(1)
    )
    return suite


async def draft_suite(db: AsyncSession, agent: m.Agent) -> m.AgentTestSuiteRun | None:
    """The newest suite, in any state, of the configuration the agent's draft
    has now -- what a publish now would be checked against."""
    digest = payload_hash(await snapshot_agent(db, agent))
    suite: m.AgentTestSuiteRun | None = await db.scalar(
        select(m.AgentTestSuiteRun)
        .where(
            m.AgentTestSuiteRun.agent_id == agent.id,
            m.AgentTestSuiteRun.payload_hash == digest,
        )
        .order_by(m.AgentTestSuiteRun.started_at.desc(), m.AgentTestSuiteRun.id.desc())
        .limit(1)
    )
    return suite


async def suite_of_agent(
    db: AsyncSession, agent_id: uuid.UUID, suite_id: uuid.UUID
) -> m.AgentTestSuiteRun | None:
    suite: m.AgentTestSuiteRun | None = await db.scalar(
        select(m.AgentTestSuiteRun).where(
            m.AgentTestSuiteRun.id == suite_id, m.AgentTestSuiteRun.agent_id == agent_id
        )
    )
    return suite


async def case_counts(db: AsyncSession, suite_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """How many cases each suite holds, graded or not. One query."""
    if not suite_ids:
        return {}
    rows = await db.execute(
        select(m.AgentTestResult.suite_run_id, func.count())
        .where(m.AgentTestResult.suite_run_id.in_(suite_ids))
        .group_by(m.AgentTestResult.suite_run_id)
    )
    return {suite_id: int(count) for suite_id, count in rows.all()}


async def suites_of_versions(
    db: AsyncSession, version_ids: list[uuid.UUID]
) -> dict[uuid.UUID, m.AgentTestSuiteRun]:
    """The newest suite linked to each version. One query."""
    if not version_ids:
        return {}
    rows = (
        (
            await db.execute(
                select(m.AgentTestSuiteRun)
                .where(m.AgentTestSuiteRun.agent_version_id.in_(version_ids))
                .distinct(m.AgentTestSuiteRun.agent_version_id)
                .order_by(
                    m.AgentTestSuiteRun.agent_version_id,
                    m.AgentTestSuiteRun.started_at.desc(),
                    m.AgentTestSuiteRun.id.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return {row.agent_version_id: row for row in rows if row.agent_version_id is not None}


async def suite_results(
    db: AsyncSession, suite_id: uuid.UUID
) -> list[tuple[m.AgentTestResult, m.AgentTestCase, m.AgentRun | None]]:
    """Every result of the suite with its case and rehearsal run, in the order
    the suite runs its cases. Archived cases included: they were run."""
    rows = await db.execute(
        select(m.AgentTestResult, m.AgentTestCase, m.AgentRun)
        .join(m.AgentTestCase, m.AgentTestCase.id == m.AgentTestResult.case_id)
        .outerjoin(m.AgentRun, m.AgentRun.id == m.AgentTestResult.agent_run_id)
        .where(m.AgentTestResult.suite_run_id == suite_id)
        .order_by(m.AgentTestCase.created_at, m.AgentTestCase.id)
    )
    return [(result, case, run) for result, case, run in rows.tuples().all()]
