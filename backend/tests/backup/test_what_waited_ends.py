"""After a restore nothing goes on by itself that was under way at the backup: a request
approved since is not carried out a second time, and what waited or was queued does not start."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.backup.at_rest import REASON
from oc8.backup.service import RestoreResult, restore_from_archive
from oc8.batches.driver import sweep_batches
from oc8.collab.flow_agent_stage import sweep_flow_agent_stages
from oc8.main import create_app
from oc8.runtime.reconcile import recover_stranded_runs
from tests.backup.test_oscar_chats_stay_out import _export
from tests.backup.test_restore_service import other_instance  # noqa: F401
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import builder_office
from tests.triggers.test_finished_triggers import (
    _agent_run,
    _lose_hooks,
    _setup,
    _started,
    _sweep,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


async def _organisation(db: Any, tenant: uuid.UUID) -> None:
    if await db.get(m.Organization, tenant) is None:
        db.add(m.Organization(id=tenant, name="ACME", slug=f"t-{tenant.hex[:12]}"))
        await db.flush()


async def _restore(
    app_session: AppSessionFactory, tenant: uuid.UUID, archive: bytes
) -> RestoreResult:
    async with app_session(tenant) as db:
        return await restore_from_archive(
            db,
            tenant_id=tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )


@asynccontextmanager
async def _admin(tenant: uuid.UUID) -> AsyncIterator[AsyncClient]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="admin", role="org_admin")
    app = create_app()
    async with (
        LifespanManager(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://t/api/v1",
            headers={"Authorization": f"Bearer {token}"},
        ) as http,
    ):
        yield http


async def _waiting(db: Any, tenant: uuid.UUID) -> tuple[m.Agent, m.AgentRun, m.ApprovalRequest]:
    """An agent's run that waits for a yes to send something."""
    office = await builder_office(db, tenant)
    await _organisation(db, tenant)
    agent = m.Agent(
        tenant_id=tenant,
        department_id=office.department_id,
        name="Buchhalter",
        mission="x",
        status="waiting_for_approval",
    )
    db.add(agent)
    await db.flush()
    task = m.Task(
        tenant_id=tenant,
        assigned_agent_id=agent.id,
        department_id=office.department_id,
        title="Rechnung",
        state="waiting_for_approval",
        payload={"pending_wakeups": [{"child_run_id": str(uuid.uuid4())}]},
    )
    db.add(task)
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        source="manual",
        state="waiting_for_approval",
        task_id=task.id,
        context={"task": "Rechnung senden", "output": "half an answer"},
    )
    db.add(run)
    await db.flush()
    card = m.ApprovalRequest(
        tenant_id=tenant,
        agent_id=agent.id,
        department_id=office.department_id,
        task_id=task.id,
        action_type="tool_send",
        title="Rechnung senden",
        detail="An Meier, 500 EUR",
        payload={"run_id": str(run.id), "tool": "mail__send", "arguments": {}},
    )
    db.add(card)
    await db.flush()
    return agent, run, card


async def test_a_yes_given_since_the_backup_is_not_given_twice(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, card = await _waiting(db, tenant)
    archive = await _export(app_session, tenant)
    async with _admin(tenant) as http:
        yes = await http.post(f"/approvals/{card.id}/decision", json={"decision": "approve"})
        assert yes.status_code == 200
        async with app_session(tenant) as db:
            (await db.get_one(m.AgentRun, run.id)).state = "done"
        result = await _restore(app_session, tenant, archive)
        assert (result.requests_expired, result.runs_ended) == (1, 1)
        again = await http.post(f"/approvals/{card.id}/decision", json={"decision": "approve"})
        assert again.status_code == 409, again.text
        shown = (await http.get(f"/runs/{run.id}")).json()
        assert (shown["state"], shown["failureReason"]) == ("failed", REASON)
    async with app_session(tenant) as db:
        back = await db.get_one(m.ApprovalRequest, card.id)
        assert (back.status, back.reason) == ("expired", REASON)
        assert back.decided_at is not None
        task = await db.get_one(m.Task, run.task_id)
        assert (task.state, task.payload) == ("failed", {})
        assert (await db.get_one(m.Agent, agent.id)).status == "idle"


async def test_nor_on_a_new_installation(
    app_session: AppSessionFactory,
    other_instance: AppSessionFactory,  # noqa: F811
) -> None:
    tenant, there = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        _, run, card = await _waiting(db, tenant)
    archive = await _export(app_session, tenant)
    async with other_instance(there) as db:
        await _organisation(db, there)
    result = await _restore(other_instance, there, archive)
    assert (result.requests_expired, result.runs_ended) == (1, 1)
    async with other_instance(there) as db:
        assert (await db.get_one(m.ApprovalRequest, card.id)).status == "expired"
        assert (await db.get_one(m.AgentRun, run.id)).state == "failed"


async def test_what_was_queued_or_asked_does_not_start(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _, _ = await _waiting(db, tenant)
        runs = [
            m.AgentRun(tenant_id=tenant, agent_id=agent.id, source="manual", state=state)
            for state in ("queued", "running", "waiting_for_input", "done")
        ]
        db.add_all(runs)
        await db.flush()
        asked = m.Clarification(
            tenant_id=tenant, run_id=runs[2].id, agent_id=agent.id, question="Which one?"
        )
        written = m.RunInput(
            tenant_id=tenant,
            run_id=runs[1].id,
            author_member_id=uuid.uuid4(),
            text="and then this",
            delivery="next_turn",
        )
        db.add_all([asked, written])
    archive = await _export(app_session, tenant)
    assert (await _restore(app_session, tenant, archive)).runs_ended == 4
    async with app_session(tenant) as db:
        states = [(await db.get_one(m.AgentRun, run.id)).state for run in runs]
        assert states == ["failed", "failed", "failed", "done"]
        assert (await db.get_one(m.Clarification, asked.id)).status == "answered"
        [came] = await db.scalars(select(m.RunInput).where(m.RunInput.tenant_id == tenant))
        assert came.consumed_at is not None
    mine = {run.id for run in runs}
    assert not mine & set(await recover_stranded_runs())


async def test_a_flow_and_a_list_do_not_go_on(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, _ = await _waiting(db, tenant)
        flow = m.Flow(tenant_id=tenant, name="F")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=tenant, flow_id=flow.id, semver="1.0.0", spec={}, artifact_hash=b"x"
        )
        db.add(version)
        await db.flush()
        stages = {
            "a": {"kind": "agent", "status": "completed"},
            "b": {"kind": "agent", "status": "running", "run_id": str(run.id)},
        }
        going = m.FlowRun(
            tenant_id=tenant,
            flow_version_id=version.id,
            status="running",
            current_stages=["b"],
            context={"stages": stages},
        )
        lists = [
            m.AgentBatch(
                tenant_id=tenant,
                agent_id=agent.id,
                created_by=uuid.uuid4(),
                name=status,
                status=status,
                pause_reason="manual" if status == "paused" else None,
                columns=["a"],
                token_cap=1000,
            )
            for status in ("running", "paused")
        ]
        db.add_all([going, *lists])
        await db.flush()
        rows = [
            m.AgentBatchRow(
                tenant_id=tenant, batch_id=one.id, row_index=0, input={"a": "1"}, status="queued"
            )
            for one in lists
        ]
        db.add_all(rows)
    archive = await _export(app_session, tenant)
    await _restore(app_session, tenant, archive)
    async with app_session(tenant) as db:
        await sweep_flow_agent_stages(db)
    async with app_session(tenant) as db:
        await sweep_batches(db)
    async with app_session(tenant) as db:
        back = await db.get_one(m.FlowRun, going.id)
        assert (back.status, back.current_stages) == ("cancelled", [])
        assert [one["status"] for one in back.context["stages"].values()] == [
            "completed",
            "skipped",
        ]
        ended = await db.get_one(m.AgentBatch, lists[0].id)
        assert (ended.status, ended.error) == ("failed", REASON)
        assert (await db.get_one(m.AgentBatchRow, rows[0].id)).status == "skipped"
        # A person paused it: it goes on when they say so, and not before.
        assert (await db.get_one(m.AgentBatch, lists[1].id)).status == "paused"
        assert (await db.get_one(m.AgentBatchRow, rows[1].id)).status == "queued"
        assert len(list(await db.scalars(select(m.AgentRun)))) == 1


async def test_a_hire_is_asked_for_again(app_session: AppSessionFactory) -> None:
    """Nobody else can: the agent would wait for ever."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _, _ = await _waiting(db, tenant)
        agent.status = "pending_approval"
        old = m.ApprovalRequest(
            tenant_id=tenant, agent_id=agent.id, action_type="hire_agent", title="Hire", payload={}
        )
        db.add(old)
    archive = await _export(app_session, tenant)
    await _restore(app_session, tenant, archive)
    async with app_session(tenant) as db:
        cards = await db.scalars(
            select(m.ApprovalRequest).where(m.ApprovalRequest.action_type == "hire_agent")
        )
        assert {card.status for card in cards if card.id == old.id} == {"expired"}
        [new] = await db.scalars(
            select(m.ApprovalRequest).where(
                m.ApprovalRequest.action_type == "hire_agent",
                m.ApprovalRequest.status == "pending",
            )
        )
        assert new.id != old.id


async def test_a_flow_does_not_start_for_what_ended_before(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session)
    async with app_session(agent.tenant_id) as db:
        await _organisation(db, agent.tenant_id)
    with monkeypatch.context() as lost:
        _lose_hooks(lost)
        await _agent_run(app_session, agent, result={"amount": 3})
    archive = await _export(app_session, agent.tenant_id)
    await _restore(app_session, agent.tenant_id, archive)
    assert await _sweep(app_session, agent.tenant_id) == 0
    assert await _started(app_session, trigger) == []


async def test_a_schedule_goes_on(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    due = dt.datetime.now(dt.UTC) - dt.timedelta(days=2)
    async with app_session(tenant) as db:
        agent, _, _ = await _waiting(db, tenant)
        schedule = m.Trigger(
            tenant_id=tenant,
            agent_id=agent.id,
            kind="cron",
            cron_expression="0 9 * * *",
            task_text="Report",
            next_run_at=due,
        )
        db.add(schedule)
    archive = await _export(app_session, tenant)
    await _restore(app_session, tenant, archive)
    async with app_session(tenant) as db:
        back = await db.get_one(m.Trigger, schedule.id)
        assert back.enabled and back.next_run_at == due
