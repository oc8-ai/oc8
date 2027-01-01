"""A flow started with a role known only from sign-in goes on with it for as long as it
takes, and not once its starter has been here with another role, or with none."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.authz.permissions import MEMBER_ROLE, ORG_ADMIN
from oc8.collab.flow_context import STARTER_TOKEN_ROLE_KEY, stage_state
from oc8.collab.flow_engine import _starter_sees_stage_work
from oc8.collab.flow_spec import parse_flow_spec
from oc8.runtime.states import RunState
from tests.batches.test_driver import _rows
from tests.collab.test_flow_agent_stage import (
    _agent_stage,
    _flow_run,
    _reload,
    _spec,
    _stage_run,
    _starter,
    _transition,
)
from tests.collab.test_flow_for_each_stage import _batch_of, _end_and_settle, _for_each, _idle
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

_REFUSED = "The member who started the flow may not start the agent"
_AFTER = ["first.completed", "first.failed"]


def _ago(**kw: float) -> dt.datetime:
    return dt.datetime.now(dt.UTC) - dt.timedelta(**kw)


async def _started(
    app_session: AppSessionFactory, second: str, *, assigned: bool = False
) -> tuple[m.Agent, uuid.UUID, m.FlowRun]:
    """A flow Ben started as org admin: `first` runs the agent, and `second` runs it after."""
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        if assigned:
            ben = await _starter(db, agent)
        else:
            ben = m.OrgMember(tenant_id=agent.tenant_id, subject="ben", subject_uuid=uuid.uuid4())
            db.add(ben)
        ben.last_token_role = ORG_ADMIN
        ben.last_token_role_at = ben.last_seen_at = _ago(days=90)
        await db.flush()
        stage = (
            _for_each("next", agent.id, "leads", "Check {{item}}", after=_AFTER)
            if second == "for_each"
            else _agent_stage("next", agent.id, after=_AFTER)
        )
        run = await _flow_run(
            db,
            agent,
            _spec(agent.department_id, _agent_stage("first", agent.id), stage),
            started_by=ben.id,
            **{STARTER_TOKEN_ROLE_KEY: ORG_ADMIN, "customer": "ACME", "leads": ["a", "b", "c"]},
        )
        member_id = ben.id
    await _idle()
    return agent, member_id, await _reload(app_session, run)


async def _since(
    app_session: AppSessionFactory, agent: m.Agent, member_id: uuid.UUID, **known: Any
) -> None:
    async with app_session(agent.tenant_id) as db:
        ben = await db.get_one(m.OrgMember, member_id)
        for key, value in known.items():
            setattr(ben, key, value)


async def _first_ends(app_session: AppSessionFactory, run: m.FlowRun) -> dict[str, Any]:
    """The state of the stage after it."""
    first = await _stage_run(app_session, run, "first")
    await _transition(app_session, first, RunState.RUNNING, RunState.FAILED)
    await _idle()
    return dict(stage_state(await _reload(app_session, run), "next"))


@pytest.mark.parametrize("role", [MEMBER_ROLE, None])
@pytest.mark.parametrize("second", ["agent", "for_each"])
async def test_no_further_stage_starts_with_a_role_taken_away(
    app_session: AppSessionFactory, second: str, role: str | None
) -> None:
    agent, ben, run = await _started(app_session, second)
    await _since(app_session, agent, ben, last_token_role=role, last_token_role_at=_ago(hours=1))
    state = await _first_ends(app_session, run)
    assert state["status"] == "failed"
    assert state["error"].startswith(_REFUSED)
    assert state.get("run_id") is None and state.get("batch_id") is None


@pytest.mark.parametrize("dated", [True, False], ids=["seen", "no visit noted yet"])
@pytest.mark.parametrize("second", ["agent", "for_each"])
async def test_it_goes_on_after_days_with_the_role_unchanged(
    app_session: AppSessionFactory, second: str, dated: bool
) -> None:
    agent, ben, run = await _started(app_session, second)
    if not dated:
        await _since(app_session, agent, ben, last_token_role_at=None, last_seen_at=None)
    async with app_session(agent.tenant_id) as db:
        (await db.get_one(m.FlowRun, run.id)).created_at = _ago(days=3)
    state = await _first_ends(app_session, run)
    assert state["status"] == "running", state


@pytest.mark.parametrize("second", ["agent", "for_each"])
async def test_an_assigned_role_is_judged_alone(
    app_session: AppSessionFactory, second: str
) -> None:
    agent, ben, run = await _started(app_session, second, assigned=True)
    await _since(
        app_session, agent, ben, last_token_role=MEMBER_ROLE, last_token_role_at=_ago(hours=1)
    )
    state = await _first_ends(app_session, run)
    assert state["status"] == "running", state


@pytest.mark.parametrize("withdrawn", [True, False])
async def test_the_next_item_of_a_batch_asks_again(
    app_session: AppSessionFactory, withdrawn: bool
) -> None:
    agent, ben, run = await _started(app_session, "for_each")
    assert (await _first_ends(app_session, run))["status"] == "running"
    batch = await _batch_of(app_session, await _reload(app_session, run), "next")
    if withdrawn:
        await _since(
            app_session, agent, ben, last_token_role=MEMBER_ROLE, last_token_role_at=_ago(hours=1)
        )
    async with app_session(agent.tenant_id) as db:
        rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
        item = await db.get_one(m.AgentRun, rows[0].agent_run_id)
    await _end_and_settle(app_session, item, result={"price": 1})
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    state = stage_state(await _reload(app_session, run), "next")
    if withdrawn:
        assert [row.status for row in rows] == ["done", "failed", "skipped"]
        assert state["status"] == "failed"
        assert state["error"].startswith(_REFUSED)
    else:
        assert [row.status for row in rows] == ["done", "running", "queued"]


async def test_nor_does_it_show_what_a_stage_failed_on(app_session: AppSessionFactory) -> None:
    """The notice at the end quotes the error to whoever sees the agent's work."""
    agent, ben, run = await _started(app_session, "agent")
    spec = parse_flow_spec(_spec(agent.department_id, _agent_stage("first", agent.id)))
    async with app_session(agent.tenant_id) as db:
        assert await _starter_sees_stage_work(db, run, spec, "first") is True
    await _since(
        app_session, agent, ben, last_token_role=MEMBER_ROLE, last_token_role_at=_ago(hours=1)
    )
    async with app_session(agent.tenant_id) as db:
        assert await _starter_sees_stage_work(db, run, spec, "first") is False
