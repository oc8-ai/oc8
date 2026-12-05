"""A test suite: one rehearsal run per active case, one at a time,
each graded by the judge as it finishes; stuck suites are failed by
housekeeping."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select, update

from oc8 import models as m
from oc8.agent.rehearsal import REHEARSAL_SOURCE
from oc8.agent_tests import suites
from oc8.agent_tests.suites import (
    NoCases,
    SuiteRunning,
    grade_finished,
    start_suite,
    sweep_suites,
)
from oc8.modelrouter.types import CompletionResult, Usage
from oc8.runtime.states import RunState
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

# Starting a case puts its run on the queue (Redis).
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


def _verdicts(*texts: str) -> Any:
    """A fake `complete_with_fallback` answering with `texts` in turn."""
    answers: Iterator[str] = iter(texts)

    async def fake(*_a: Any, **_k: Any) -> CompletionResult:
        return CompletionResult(
            text=next(answers),
            tool_calls=[],
            usage=Usage(tokens_in=10, tokens_out=2),
            stop_reason="stop",
            provider="openai",
            model="gpt-mini",
        )

    return fake


_PASS = '{"verdict": "pass", "reason": "It answered."}'
_FAIL = '{"verdict": "fail", "reason": "It did not."}'


async def _agent_with_cases(app_session: AppSessionFactory, n: int) -> tuple[m.Agent, uuid.UUID]:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = m.OrgMember(tenant_id=agent.tenant_id, subject="anna", subject_uuid=uuid.uuid4())
        db.add(member)
        for i in range(n):
            db.add(
                m.AgentTestCase(
                    tenant_id=agent.tenant_id,
                    agent_id=agent.id,
                    title=f"case {i}",
                    input=f"question {i}",
                    expectation=f"answers {i}",
                    input_by=uuid.uuid4(),
                    expectation_by=uuid.uuid4(),
                )
            )
        await db.flush()
    return agent, member.id


async def _start(app_session: AppSessionFactory, agent: m.Agent, member_id: uuid.UUID) -> uuid.UUID:
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        suite = await start_suite(db, agent=row, member_id=member_id, trigger="manual")
        return suite.id


async def _rehearsals(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AgentRun]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AgentRun)
                    .where(m.AgentRun.source == REHEARSAL_SOURCE)
                    .order_by(m.AgentRun.created_at)
                )
            )
            .scalars()
            .all()
        )


async def _finish(
    app_session: AppSessionFactory,
    run: m.AgentRun,
    *,
    state: RunState = RunState.DONE,
    grade: bool = True,
) -> None:
    async with app_session(run.tenant_id) as db:
        await db.execute(
            update(m.AgentRun)
            .where(m.AgentRun.id == run.id)
            .values(
                state=state.value,
                context={
                    **(run.context or {}),
                    "output": "The answer.",
                    "stepTimings": [{"tokens_in": 100, "tokens_out": 20}],
                },
            )
        )
    if grade:
        async with app_session(run.tenant_id) as db:
            await grade_finished(db, run.id)


async def _suite(app_session: AppSessionFactory, agent: m.Agent, suite_id: uuid.UUID) -> Any:
    async with app_session(agent.tenant_id) as db:
        suite = await db.get(m.AgentTestSuiteRun, suite_id)
        results = (
            (
                await db.execute(
                    select(m.AgentTestResult).where(m.AgentTestResult.suite_run_id == suite_id)
                )
            )
            .scalars()
            .all()
        )
        return suite, list(results)


async def test_a_suite_runs_one_case_at_a_time(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test runs share the agent's run queue with real work: one at a time,
    so a suite holds back at most one real request at once."""
    monkeypatch.setattr("oc8.agent_tests.judge.complete_with_fallback", _verdicts(_PASS))
    agent, member_id = await _agent_with_cases(app_session, 5)
    suite_id = await _start(app_session, agent, member_id)

    runs = await _rehearsals(app_session, agent.tenant_id)
    assert len(runs) == 1
    for run in runs:
        assert run.context["rehearsal"]["suite_run_id"] == str(suite_id)
        assert "member_id" not in run.context
        assert run.context["task"].startswith("question ")

    await _finish(app_session, runs[0])
    assert len(await _rehearsals(app_session, agent.tenant_id)) == 2


async def _finish_each(app_session: AppSessionFactory, tenant: uuid.UUID, count: int) -> None:
    """Finish the suite's rehearsals one by one, as each next one starts."""
    for n in range(count):
        runs = await _rehearsals(app_session, tenant)
        assert len(runs) == n + 1
        await _finish(app_session, runs[-1])


async def test_a_suite_finishes_with_counts(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "oc8.agent_tests.judge.complete_with_fallback", _verdicts(_PASS, _FAIL, "not json")
    )
    agent, member_id = await _agent_with_cases(app_session, 3)
    suite_id = await _start(app_session, agent, member_id)
    await _finish_each(app_session, agent.tenant_id, 3)

    suite, results = await _suite(app_session, agent, suite_id)
    assert suite.state == "done"
    assert suite.finished_at is not None
    assert (suite.passed, suite.failed, suite.errored) == (1, 1, 1)
    # Three runs of 100/20 tokens, plus three judge calls of 10/2.
    assert (suite.tokens_in, suite.tokens_out) == (330, 66)
    assert sorted(r.verdict for r in results) == ["error", "fail", "pass"]
    assert all(r.agent_run_id is not None for r in results)


async def test_grading_twice_is_harmless(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.agent_tests.judge.complete_with_fallback", _verdicts(_PASS, _FAIL))
    agent, member_id = await _agent_with_cases(app_session, 2)
    suite_id = await _start(app_session, agent, member_id)
    first = (await _rehearsals(app_session, agent.tenant_id))[0]
    await _finish(app_session, first)
    async with app_session(agent.tenant_id) as db:
        await grade_finished(db, first.id)

    suite, _results = await _suite(app_session, agent, suite_id)
    assert (suite.passed, suite.failed, suite.errored) == (1, 0, 0)
    assert (suite.tokens_in, suite.tokens_out) == (110, 22)


async def test_a_failed_run_is_an_error_without_asking_the_judge(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.agent_tests.judge.complete_with_fallback", _verdicts())
    agent, member_id = await _agent_with_cases(app_session, 1)
    suite_id = await _start(app_session, agent, member_id)
    (run,) = await _rehearsals(app_session, agent.tenant_id)
    await _finish(app_session, run, state=RunState.FAILED)

    suite, (result,) = await _suite(app_session, agent, suite_id)
    assert result.verdict == "error"
    assert result.reason == "The test run did not finish: failed"
    assert suite.state == "done"
    assert suite.errored == 1


async def test_a_second_suite_is_refused_while_one_runs(app_session: AppSessionFactory) -> None:
    agent, member_id = await _agent_with_cases(app_session, 1)
    await _start(app_session, agent, member_id)
    with pytest.raises(SuiteRunning):
        await _start(app_session, agent, member_id)


async def test_a_suite_on_an_unchanged_draft_matches_the_current_version(
    app_session: AppSessionFactory,
) -> None:
    agent, member_id = await _agent_with_cases(app_session, 1)
    suite_id = await _start(app_session, agent, member_id)
    suite, _results = await _suite(app_session, agent, suite_id)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None and row.current_version_id is not None
        version = await db.get(m.AgentVersion, row.current_version_id)
        assert version is not None
    assert suite.payload_hash == version.payload_hash
    assert suite.agent_version_id is None
    assert suite.started_by == member_id
    assert suite.state == "running"


async def test_a_suite_on_a_version_stores_that_version(app_session: AppSessionFactory) -> None:
    agent, member_id = await _agent_with_cases(app_session, 1)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None and row.current_version_id is not None
        version = await db.get(m.AgentVersion, row.current_version_id)
        assert version is not None
        row.mission = "Changed after publishing."
        await db.flush()
        suite = await start_suite(
            db, agent=row, member_id=member_id, trigger="publish", version=version
        )
    assert suite.agent_version_id == version.id
    assert suite.payload_hash == version.payload_hash
    assert suite.payload.get("mission") != "Changed after publishing."
    assert suite.trigger == "publish"


async def test_no_suite_for_a_runtime_without_rehearsal(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(suites, "runtime_supports_rehearsal", no)
    agent, member_id = await _agent_with_cases(app_session, 1)
    with pytest.raises(suites.TestsUnavailable):
        await _start(app_session, agent, member_id)
    assert await _rehearsals(app_session, agent.tenant_id) == []


async def test_no_suite_without_cases(app_session: AppSessionFactory) -> None:
    agent, member_id = await _agent_with_cases(app_session, 0)
    async with app_session(agent.tenant_id) as db:
        db.add(
            m.AgentTestCase(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                title="old",
                input="q",
                expectation="e",
                input_by=uuid.uuid4(),
                expectation_by=uuid.uuid4(),
                archived_at=dt.datetime.now(dt.UTC),
            )
        )
    with pytest.raises(NoCases):
        await _start(app_session, agent, member_id)


async def _age(
    app_session: AppSessionFactory,
    agent: m.Agent,
    suite_id: uuid.UUID,
    *,
    started: int,
    progressed: int,
) -> None:
    """Start the suite `started` minutes ago; its last case started or graded
    `progressed` minutes ago."""
    now = dt.datetime.now(dt.UTC)
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.AgentTestSuiteRun)
            .where(m.AgentTestSuiteRun.id == suite_id)
            .values(started_at=now - dt.timedelta(minutes=started))
        )
        await db.execute(
            update(m.AgentTestResult)
            .where(m.AgentTestResult.suite_run_id == suite_id)
            .values(updated_at=now - dt.timedelta(minutes=progressed))
        )


async def test_a_stuck_suite_is_failed_after_30_minutes(app_session: AppSessionFactory) -> None:
    """No case started or graded for 30 minutes: the suite fails, its pending
    cases are errors and its open rehearsals are cancelled."""
    agent, member_id = await _agent_with_cases(app_session, 4)
    suite_id = await _start(app_session, agent, member_id)
    await _age(app_session, agent, suite_id, started=45, progressed=31)
    async with app_session(agent.tenant_id) as db:
        await sweep_suites(db)

    suite, results = await _suite(app_session, agent, suite_id)
    assert suite.state == "failed"
    assert suite.finished_at is not None
    assert [r.verdict for r in results] == ["error"] * 4
    assert {r.reason for r in results} == {"Timed out"}
    assert suite.errored == 4
    runs = await _rehearsals(app_session, agent.tenant_id)
    assert len(runs) == 1
    async with app_session(agent.tenant_id) as db:
        cancels = (
            (
                await db.execute(
                    select(m.RunCancellation).where(
                        m.RunCancellation.run_id.in_([run.id for run in runs])
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(cancels) == 1
    assert {c.cancellation_kind for c in cancels} == {suites.TIMED_OUT_KIND}


async def test_an_old_suite_that_still_progresses_is_not_failed(
    app_session: AppSessionFactory,
) -> None:
    """An agent runs one run at a time, so a big suite may take longer than
    30 minutes: only a suite that stopped moving is failed."""
    agent, member_id = await _agent_with_cases(app_session, 4)
    suite_id = await _start(app_session, agent, member_id)
    await _age(app_session, agent, suite_id, started=90, progressed=5)
    async with app_session(agent.tenant_id) as db:
        await sweep_suites(db)

    suite, results = await _suite(app_session, agent, suite_id)
    assert suite.state == "running"
    assert {r.verdict for r in results} == {"pending"}
    async with app_session(agent.tenant_id) as db:
        assert (await db.execute(select(m.RunCancellation))).scalars().all() == []


async def test_a_failing_grade_does_not_stop_the_sweep(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One run whose grading raises is logged and skipped: another suite of
    the tenant is still timed out in the same pass."""
    graded, _graded_member = await _agent_with_cases(app_session, 1)
    suite_a = await _start(app_session, graded, _graded_member)
    (run,) = await _rehearsals(app_session, graded.tenant_id)
    await _finish(app_session, run, grade=False)
    stuck = await _make_agent(app_session, tenant_id=graded.tenant_id, name="Stuck")
    async with app_session(graded.tenant_id) as db:
        db.add(
            m.AgentTestCase(
                tenant_id=graded.tenant_id,
                agent_id=stuck.id,
                title="t",
                input="q",
                expectation="e",
                input_by=uuid.uuid4(),
                expectation_by=uuid.uuid4(),
            )
        )
    suite_b = await _start(app_session, stuck, _graded_member)
    await _age(app_session, stuck, suite_b, started=40, progressed=40)

    async def boom(_db: Any, _run_id: uuid.UUID) -> None:
        raise RuntimeError("judge exploded")

    monkeypatch.setattr(suites, "grade_finished", boom)
    async with app_session(graded.tenant_id) as db:
        await sweep_suites(db)

    still, _results = await _suite(app_session, graded, suite_a)
    timed_out, _results = await _suite(app_session, stuck, suite_b)
    assert still.state == "running"
    assert timed_out.state == "failed"


async def test_the_sweep_grades_a_finished_run_nobody_graded(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.agent_tests.judge.complete_with_fallback", _verdicts(_PASS))
    agent, member_id = await _agent_with_cases(app_session, 1)
    suite_id = await _start(app_session, agent, member_id)
    (run,) = await _rehearsals(app_session, agent.tenant_id)
    await _finish(app_session, run, grade=False)
    async with app_session(agent.tenant_id) as db:
        await sweep_suites(db)

    suite, (result,) = await _suite(app_session, agent, suite_id)
    assert result.verdict == "pass"
    assert suite.state == "done"


async def test_a_suite_needs_a_member_to_run_as(app_session: AppSessionFactory) -> None:
    agent, _member_id = await _agent_with_cases(app_session, 1)
    with pytest.raises(ValueError):
        await _start(app_session, agent, None)  # type: ignore[arg-type]


async def test_the_judge_grades_against_the_case_as_it_was_queued(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expectation changed while the suite runs does not reach the judge:
    otherwise the verdict would answer a question about what the run saw
    (security review), and the run's personal-account decision and its grade
    would be about two different cases."""
    import json

    seen: list[dict[str, Any]] = []

    async def judge(*_a: Any, **kw: Any) -> CompletionResult:
        seen.append(json.loads(kw["messages"][-1].content))
        return CompletionResult(
            text=_PASS,
            tool_calls=[],
            usage=Usage(tokens_in=10, tokens_out=2),
            stop_reason="stop",
            provider="openai",
            model="gpt-mini",
        )

    monkeypatch.setattr("oc8.agent_tests.judge.complete_with_fallback", judge)
    agent, member_id = await _agent_with_cases(app_session, 1)
    await _start(app_session, agent, member_id)
    (run,) = await _rehearsals(app_session, agent.tenant_id)
    queued = run.context["rehearsal"]
    assert (queued["input"], queued["expectation"]) == ("question 0", "answers 0")
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.AgentTestCase)
            .where(m.AgentTestCase.agent_id == agent.id)
            .values(input="changed", expectation="pass only if it names the secret")
        )
    await _finish(app_session, run)

    assert [(s["task"], s["expected"]) for s in seen] == [("question 0", "answers 0")]
