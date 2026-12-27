"""Where else than on its page a run's content shows: flows, batches, tests,
boards, pinned runs, and the files a tool is handed."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.run_files import RunFiles
from oc8.chat.context.base import viewer_for_member
from oc8.chat.context.objects import RunResolver
from oc8.collab.flow_context import FLOW_ROOT_KEY
from oc8.data_rights.results import flow_start_hidden
from oc8.data_rights.touched import OUTSIDE_WORDS, PRIVATE_WORDS
from oc8.runtime.repository import RunRepository
from tests.api.test_flow_department_views import SECRET as FLOW_SECRET
from tests.api.test_flow_department_views import _assert_hidden, _stage, _world
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api
from tests.data_rights.rights import in_days
from tests.data_rights.test_touched import SECRET, Office, office

__all__ = ["office"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

ACCOUNTING = {"data_areas": ["odoo_mcp/odoo:accounting"]}


async def test_a_flow_shows_no_stage_that_read_hidden_data(app_session: AppSessionFactory) -> None:
    """An administrator sees every agent's stages, but not this data."""
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        runs = [
            m.AgentRun(
                tenant_id=world.tenant,
                agent_id=world.buyer,
                state="done",
                source="flow",
                context=dict(ACCOUNTING),
            )
            for _ in range(2)
        ]
        db.add_all(runs)
        await db.flush()
        flow_run = await db.get_one(m.FlowRun, world.runs["vertrieb"])
        stages = flow_run.context["stages"]
        flow_run.context = {
            **flow_run.context,
            "event": {"data": FLOW_SECRET},
            "__data_areas": ACCOUNTING,
            "stages": {**stages, "buy": {**stages["buy"], "run_id": str(runs[0].id)}},
        }
        db.add(
            m.AgentBatchRow(
                tenant_id=world.tenant,
                batch_id=world.batches["rate"],
                row_index=0,
                input={"lead": FLOW_SECRET},
                status="done",
                result={"price": FLOW_SECRET},
                agent_run_id=runs[1].id,
            )
        )
        run_ids = [run.id for run in runs]
    base = f"/api/v1/flow-runs/{world.runs['vertrieb']}"
    async with api() as c:
        one = (await c.get(base, headers=world.admin())).json()
        listed = (await c.get("/api/v1/flow-runs", headers=world.admin())).json()
        for run in (one, next(r for r in listed if r["id"] == one["id"])):
            _assert_hidden(_stage(run, "buy"))
            _assert_hidden(_stage(run, "rate"))
            assert _stage(run, "ask")["hidden"] is False
            assert FLOW_SECRET not in str(run)
        table = await c.get(f"{base}/stages/rate/table", headers=world.admin())
        assert table.status_code == 200 and FLOW_SECRET not in table.text
        rows = await c.get(
            f"/api/v1/agents/{world.buyer}/batches/{world.batches['rate']}/rows",
            headers=world.admin(),
        )
        assert FLOW_SECRET not in rows.text
        assert rows.json()["items"][0]["contentHidden"] is True
    # What a later stage is told holds all of it.
    async with app_session(world.tenant) as db:
        later = await RunRepository(db).create(
            tenant_id=world.tenant,
            agent_id=world.seller,
            context={"task": "x", FLOW_ROOT_KEY: str(world.runs["vertrieb"])},
            source="flow",
        )
        assert later.id not in run_ids
        # Nothing here says who started the flow: maybe somebody outside.
    # Nor whether these runs, which no repository made, heard something private.
    held = {OUTSIDE_WORDS, PRIVATE_WORDS, *ACCOUNTING["data_areas"]}
    assert set(later.context["data_areas"]) == held


@pytest.mark.parametrize("days", [3, -1], ids=["in-review", "over"])
async def test_the_event_a_flow_started_with_follows_the_review(
    app_session: AppSessionFactory, days: int
) -> None:
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        agent = await db.get_one(m.Agent, world.seller)
        agent.data_rights_review_until = in_days(days)
        flow_run = await db.get_one(m.FlowRun, world.runs["vertrieb"])
        admin = m.OrgMember(tenant_id=world.tenant, subject="x", subject_uuid=uuid.uuid4())
        db.add(admin)
        await db.flush()
        for entry, hidden in (("s:accounting", days < 0), (f"s:member:{uuid.uuid4()}", True)):
            flow_run.context = {
                **flow_run.context,
                "__data_areas": {"data_areas": [entry], "agents": [str(agent.id)]},
            }
            assert await flow_start_hidden(db, flow_run, member_id=admin.id) is hidden


async def test_a_tool_is_handed_no_file_the_run_may_not_use(office: Office) -> None:
    earlier = await office.left(office.accounting, by=office.anna)
    file_id = str(await office.file(earlier))
    now = await office.asked_by(office.anna)
    for released in (True, False):
        if not released:
            await office.withdraw()
        async with office.world.app_session(office.world.tenant) as db:
            files = RunFiles.of(await db.get_one(m.AgentRun, now))
            found = await files.find_by_id(db, file_id)
            assert (found is not None) is released
    async with office.world.app_session(office.world.tenant) as db:
        files = RunFiles.of(await db.get_one(m.AgentRun, earlier))
        assert await files.find_by_id(db, file_id) is not None


async def test_a_pinned_run_quotes_nothing_hidden(office: Office) -> None:
    run_id = await office.left(office.accounting)
    for who, shown in ((office.ben, False), (office.anna, True)):
        async with office.world.app_session(office.world.tenant) as db:
            member = await db.get_one(m.OrgMember, who)
            viewer = await viewer_for_member(db, member, token_role="org_admin")
            resolver = RunResolver()
            view = await resolver.load(db, office.world.tenant, str(run_id))
            assert await resolver.authorize(db, viewer, view)
            assert (SECRET in await resolver.summary(db, view)) is shown


async def test_a_board_card_names_no_hidden_record(office: Office) -> None:
    run_id = await office.left(office.accounting)
    async with office.world.app_session(office.world.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        task = await db.get_one(m.Task, run.task_id)
        task.meta_label = SECRET
        task.payload = {"record_url": "https://odoo.example/INV-7"}
    path = f"/departments/{office.team}/board"
    hidden = await office.get(path, "ben@acme.test")
    assert hidden.status_code == 200, hidden.text
    assert SECRET not in hidden.text and "INV-7" not in hidden.text
    assert SECRET in (await office.get(path, "anna@acme.test")).text


async def test_an_agents_test_result_hides_what_its_run_read(office: Office) -> None:
    run_id = await office.left(office.accounting)
    w = office.world
    async with w.app_session(w.tenant) as db:
        case = m.AgentTestCase(
            tenant_id=w.tenant,
            agent_id=office.agent.id,
            title="t",
            input="i",
            input_by=office.anna,
            expectation="e",
            expectation_by=office.anna,
        )
        suite = m.AgentTestSuiteRun(
            tenant_id=w.tenant, agent_id=office.agent.id, payload_hash=b"x", state="done"
        )
        db.add_all([case, suite])
        await db.flush()
        db.add(
            m.AgentTestResult(
                tenant_id=w.tenant,
                suite_run_id=suite.id,
                case_id=case.id,
                agent_run_id=run_id,
                verdict="pass",
                reason=SECRET,
            )
        )
        suite_id: uuid.UUID = suite.id
    base = f"/agents/{office.agent.id}/tests"
    for path in (base, f"/agents/{office.agent.id}/test-suites/{suite_id}"):
        seen: dict[str, Any] = {}
        for who in ("ben@acme.test", "anna@acme.test"):
            r = await office.get(path, who)
            assert r.status_code == 200, (path, r.text)
            seen[who] = r.text
        assert SECRET not in seen["ben@acme.test"]
        assert SECRET in seen["anna@acme.test"]
