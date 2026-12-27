"""What a task is called is what was asked, often with what was found: it is for
whoever may see what the task's run read (R101)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import event, select

from oc8 import models as m
from oc8.agent.decision_followup import board_title, instruction_for
from oc8.api.v1._serializers import approval_to_dto, resolve_approval_names
from oc8.auth import get_identity_provider
from oc8.workspace.tasks import visible_tasks
from tests.connections.helpers import api
from tests.data_rights.test_touched import SECRET, Office, office

__all__ = ["office"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


async def _task(o: Office, *entries: str) -> uuid.UUID:
    """The task of a schedule's run that read `entries`."""
    run_id = await o.left(*entries)
    async with o.world.app_session(o.world.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        task = await db.get_one(m.Task, run.task_id)
        task.title, task.meta_label = SECRET, SECRET
        task.payload = {"record_url": "https://x.example", "i18n": {"de": {"title": SECRET}}}
        return task.id


@pytest.mark.parametrize("path", ["/tasks", "/departments/{team}/board"])
async def test_the_boards_withhold_it_and_keep_the_rest(office: Office, path: str) -> None:
    hidden, plain = await _task(office, office.accounting), await _task(office)
    for who, sees in (("ben@acme.test", False), ("anna@acme.test", True)):
        body = (await office.get(path.format(team=office.team), who)).json()
        by_id = {row["id"]: row for row in (body if isinstance(body, list) else body["tasks"])}
        assert by_id[str(plain)]["title"] == SECRET
        assert by_id[str(plain)]["contentHidden"] is False
        row = by_id[str(hidden)]
        assert row["contentHidden"] is not sees
        assert (SECRET in str(row)) is sees
        assert row["agentId"] == str(office.agent.id) and row["column"]


@pytest.mark.parametrize("path", ["/tasks", "/departments/{team}/board"])
async def test_handed_on_work_whose_run_nobody_finds_is_shown_to_nobody(
    office: Office, path: str
) -> None:
    """Rows of runs that failed before their run named its task."""
    asked, handed_on = await _task(office), await _task(office)
    async with office.world.app_session(office.world.tenant) as db:
        (await db.get_one(m.Task, handed_on)).parent_task_id = asked
        for run in await db.scalars(select(m.AgentRun)):
            run.task_id = None
    for who in ("ben@acme.test", "anna@acme.test"):
        body = (await office.get(path.format(team=office.team), who)).json()
        by_id = {row["id"]: row for row in (body if isinstance(body, list) else body["tasks"])}
        assert SECRET not in str(by_id[str(handed_on)]) and by_id[str(handed_on)]["contentHidden"]
        # Of its own text, as somebody or a schedule gave it.
        assert by_id[str(asked)]["title"] == SECRET


async def test_whoever_decides_a_card_is_not_told_its_task(office: Office) -> None:
    """They read the card, not the work behind it."""
    team = await office.world.team("Support")
    async with office.world.app_session(office.world.tenant) as db:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=office.world.tenant,
                member_id=office.ben,
                department_id=team,
                seat_role="dept_approver",
            )
        )
    task_id = await _task(office, office.accounting)
    for who, sees in ((office.ben, False), (office.anna, True)):
        reader = await office.world.actor(who)
        async with office.world.app_session(office.world.tenant) as db:
            run_id = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.task_id == task_id))
            card = m.ApprovalRequest(
                tenant_id=office.world.tenant,
                agent_id=office.agent.id,
                department_id=team,
                task_id=task_id,
                title="Go?",
                action_type="decision",
                status="pending",
                payload={"run_id": str(run_id)},
            )
            db.add(card)
            await db.flush()
            names = await resolve_approval_names(db, [card], reader=reader)
            dto = approval_to_dto(card, names)
        assert dto.title == "Go?" and not dto.content_hidden
        assert dto.task_title == (SECRET if sees else "")


async def test_a_plugin_is_told_no_title_of_work_that_read_data(office: Office) -> None:
    token = get_identity_provider().mint(
        subject="plugin:x",
        tenant_id=office.world.tenant,
        role="plugin",
        kind="plugin",
        scopes=["api:tasks.read"],
    )
    for entries, title in (((office.accounting,), ""), ((), SECRET)):
        task_id = await _task(office, *entries)
        async with api() as client:
            r = await client.get(
                f"/api/v1/capas/internal/tasks/{task_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert r.status_code == 200, r.text
        assert r.json()["title"] == title and r.json()["contentHidden"] is (title == "")


async def test_the_work_a_decision_starts_has_a_title_of_its_own() -> None:
    card = m.ApprovalRequest(title=SECRET, detail=SECRET, payload={})
    for decision in ("approve", "reject"):
        told = instruction_for(card, decision=decision, reason=SECRET)
        assert SECRET in told and board_title(told) == "Carry out a decision"
    assert board_title("Clean the list") == "Clean the list"


async def test_a_long_board_asks_no_more_than_a_short_one(office: Office) -> None:
    async def asked(hidden: int) -> int:
        reader = await office.world.actor(office.ben)
        statements: list[str] = []
        async with office.world.app_session(office.world.tenant) as db:
            connection = (await db.connection()).sync_connection
            assert connection is not None
            event.listen(
                connection, "before_cursor_execute", lambda *a: statements.append(str(a[2]))
            )
            rows = await visible_tasks(db, actor=reader)
        assert sum(row.content_hidden for row in rows) == hidden, rows
        return len(statements)

    await _task(office, office.accounting)
    short = await asked(1)
    for _ in range(4):
        await _task(office, office.accounting)
    assert await asked(5) == short


async def test_a_board_reads_no_transcript(office: Office) -> None:
    """Of a run it takes what the rule asks for, not all its context."""
    await _task(office, office.accounting)
    reader = await office.world.actor(office.ben)
    statements: list[str] = []
    async with office.world.app_session(office.world.tenant) as db:
        connection = (await db.connection()).sync_connection
        assert connection is not None
        event.listen(connection, "before_cursor_execute", lambda *a: statements.append(str(a[2])))
        rows = await visible_tasks(db, actor=reader)
    assert [row.content_hidden for row in rows].count(True) == 1
    asked = [s.split("FROM")[0] for s in statements if "agent_run.context" in s.split("FROM")[0]]
    assert asked and not any("agent_run.context," in columns for columns in asked), asked
