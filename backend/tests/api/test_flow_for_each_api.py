"""The flow API with for-each stages: publish and start refuse an agent the
caller may not start, a run shows a for-each stage's live progress and pause
state (read for every stage on the page in one query), and a flow viewer
downloads the stage's whole table -- the link to the agent's Batch tab only
shows to who may see the agent's runs."""

from __future__ import annotations

import csv
import io
import uuid
from typing import Any

import openpyxl
import pytest
from sqlalchemy import event, update
from sqlalchemy.engine import Engine

from oc8 import models as m
from oc8.authz.permissions import FLOW, SEAT_VIEWER, VIEW, perm
from oc8.authz.scope import subject_uuid_for
from oc8.batches import driver
from oc8.collab.flow_context import stage_state
from tests.api.test_flow_agent_stages_api import (
    _agent_stage,
    _flow_run,
    _h,
    _http,
    _publish,
    _run_count,
    _spec,
    _start,
    _stored_version,
    _World,
    _world,
)
from tests.batches.test_driver import _BUDGET_PAUSED, _end, _runs
from tests.collab.test_flow_for_each_stage import _idle
from tests.conftest import AppSessionFactory

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

FLOW_VIEW = perm(FLOW, VIEW)


def _for_each(stage_id: str, agent_id: uuid.UUID, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "for_each",
        "for_each": {
            "agent_id": str(agent_id),
            "items": "leads",
            "instruction": "Rate {{item}}",
            "result_fields": [{"name": "price", "type": "number"}],
        },
        **extra,
    }


async def _started(
    app_session: AppSessionFactory,
    world: _World,
    spec: dict[str, Any],
    *,
    subject: str = "root",
    stored: bool = False,
    **context: Any,
) -> m.FlowRun:
    """A flow run of `spec` started over HTTP, its for-each batches created."""
    async with _http() as client:
        if stored:
            version_id = await _stored_version(app_session, world, spec)
        else:
            version_id = (await _publish(client, world, spec))["id"]
        started = await _start(client, world, version_id, subject, **context)
        assert started.status_code == 201, started.text
    await _idle()
    return await _flow_run(app_session, world, started.json()["id"])


async def _stage(world: _World, run: m.FlowRun, stage_id: str, subject: str = "root") -> Any:
    async with _http() as client:
        got = await client.get(f"/api/v1/flow-runs/{run.id}", headers=_h(world, subject))
        listed = await client.get("/api/v1/flow-runs", headers=_h(world, subject))
    assert got.status_code == 200, got.text
    assert listed.status_code == 200, listed.text
    (stage,) = [s for s in got.json()["stages"] if s["id"] == stage_id]
    (in_list,) = [r for r in listed.json() if r["id"] == str(run.id)]
    assert [s for s in in_list["stages"] if s["id"] == stage_id] == [stage]
    return stage


async def _table(
    world: _World, run: m.FlowRun, stage_id: str, fmt: str = "csv", subject: str = "root"
) -> Any:
    async with _http() as client:
        return await client.get(
            f"/api/v1/flow-runs/{run.id}/stages/{stage_id}/table",
            params={"format": fmt},
            headers=_h(world, subject),
        )


def _batch_id(run: m.FlowRun, stage_id: str) -> uuid.UUID:
    return uuid.UUID(stage_state(run, stage_id)["batch_id"])


# ------------------------------------------------------------------ reach


async def test_publish_refused_without_start_reach_on_for_each_stage(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    async with _http() as client:
        refused = await client.post(
            "/api/v1/flows",
            json={"spec": _spec(world, _for_each("check", world.private_agent))},
            headers=_h(world, "root"),
        )
    assert refused.status_code == 403, refused.text
    (entry,) = refused.json()["detail"]["agents"]
    assert entry["agentId"] == str(world.private_agent)
    assert "Pia" in entry["reason"]


async def test_start_refused_for_an_unreachable_for_each_agent(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    version_id = await _stored_version(
        app_session,
        world,
        _spec(
            world,
            _agent_stage("rate", world.agent),
            _for_each("check", world.private_agent, after="rate.completed"),
        ),
    )
    async with _http() as client:
        refused = await _start(client, world, version_id, leads=["a"])
    assert refused.status_code == 403, refused.text
    agents = refused.json()["detail"]["agents"]
    assert [a["agentId"] for a in agents] == [str(world.private_agent)]
    assert await _run_count(app_session, world) == 0


# -------------------------------------------------------------------- DTO


async def test_run_shows_live_counts_and_pause_state(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    run = await _started(
        app_session, world, _spec(world, _for_each("check", world.agent)), leads=["a", "b", "c"]
    )
    stage = await _stage(world, run, "check")
    assert stage["status"] == "running"
    assert stage["batchId"] == str(_batch_id(run, "check"))
    assert (stage["done"], stage["failed"], stage["total"], stage["itemsCount"]) == (0, 0, 3, 3)
    assert (stage["batchStatus"], stage["pausedReason"]) == ("running", None)
    assert stage["rows"] is None and stage["truncated"] is None
    assert stage["canOpenBatch"] is True

    # The first item is done while the agent's budget is used up: the batch
    # pauses, and the run shows why.
    (first,) = await _runs(app_session, world.tenant)
    async with app_session(world.tenant) as db:
        await db.execute(update(m.Agent).where(m.Agent.id == world.agent).values(**_BUDGET_PAUSED))
    await _end(app_session, first, result={"price": 1})
    await _idle()
    stage = await _stage(world, run, "check")
    assert stage["status"] == "running"
    assert (stage["done"], stage["failed"], stage["total"]) == (1, 0, 3)
    assert (stage["batchStatus"], stage["pausedReason"]) == ("paused", driver.AGENT_PAUSED)


async def test_settled_stage_shows_its_table(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    run = await _started(
        app_session, world, _spec(world, _for_each("check", world.agent)), leads=["a"]
    )
    (first,) = await _runs(app_session, world.tenant)
    await _end(app_session, first, result={"price": 4})
    await _idle()
    stage = await _stage(world, run, "check")
    assert stage["status"] == "completed"
    assert (stage["done"], stage["failed"], stage["total"]) == (1, 0, 1)
    assert stage["rows"] == [{"item": "a", "result": {"price": 4}, "status": "done", "error": None}]
    assert stage["truncated"] is False
    assert (stage["batchStatus"], stage["pausedReason"]) == ("completed", None)


async def test_publish_refuses_tokens_per_item_out_of_range(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    async with _http() as client:
        for value in (9_999, 2_000_001):
            stage = _for_each("check", world.agent)
            stage["for_each"]["max_tokens_per_item"] = value
            refused = await client.post(
                "/api/v1/flows",
                json={"spec": _spec(world, stage)},
                headers=_h(world, "root"),
            )
            assert refused.status_code == 400, refused.text
            assert "max_tokens_per_item" in refused.text


async def test_stage_shows_its_tokens_per_item_and_its_batch_caps_by_it(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    stage = _for_each("check", world.agent)
    stage["for_each"]["max_tokens_per_item"] = 250_000
    run = await _started(app_session, world, _spec(world, stage), leads=["a", "b"])
    shown = await _stage(world, run, "check")
    assert shown["maxTokensPerItem"] == 250_000
    async with app_session(world.tenant) as db:
        batch = await db.get(m.AgentBatch, _batch_id(run, "check"))
        assert batch is not None
        assert batch.token_cap == 2 * 250_000


async def test_cancelled_stage_keeps_its_counts_and_rows(app_session: AppSessionFactory) -> None:
    """A cancel ends the stage skipped before its batch could settle it: the
    run still shows how far it got, and the rows done so far."""
    world = await _world(app_session)
    run = await _started(
        app_session, world, _spec(world, _for_each("check", world.agent)), leads=["a", "b", "c"]
    )
    (first,) = await _runs(app_session, world.tenant)
    await _end(app_session, first, result={"price": 4})
    await _idle()
    async with _http() as client:
        cancelled = await client.post(
            f"/api/v1/flow-runs/{run.id}/cancel", headers=_h(world, "root")
        )
    assert cancelled.status_code == 200, cancelled.text
    await _idle()
    stage = await _stage(world, run, "check")
    assert stage["status"] == "skipped"
    assert (stage["done"], stage["failed"], stage["total"]) == (1, 0, 3)
    assert [r["status"] for r in stage["rows"]] == ["done", "skipped", "skipped"]
    assert stage["rows"][0] == {
        "item": "a",
        "result": {"price": 4},
        "status": "done",
        "error": None,
    }


async def test_non_for_each_stages_carry_no_table_fields(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    run = await _started(
        app_session, world, _spec(world, _agent_stage("rate", world.agent)), leads=["a"]
    )
    stage = await _stage(world, run, "rate")
    for key in ("batchId", "rows", "truncated", "itemsCount", "batchStatus", "pausedReason"):
        assert stage[key] is None, key
    assert stage["canOpenBatch"] is None


async def test_for_each_progress_is_read_in_one_query_for_every_stage(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    spec = _spec(world, _for_each("one", world.agent), _for_each("two", world.agent))
    async with _http() as client:
        version_id = (await _publish(client, world, spec))["id"]
        for _ in range(2):
            started = await _start(client, world, version_id, leads=["a", "b"])
            assert started.status_code == 201, started.text
    await _idle()

    statements: list[str] = []

    def _record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if "agent_batch_row" in statement:
            statements.append(statement)

    event.listen(Engine, "before_cursor_execute", _record)
    try:
        async with _http() as client:
            listed = await client.get("/api/v1/flow-runs", headers=_h(world, "root"))
            run_id = listed.json()[0]["id"]
            listed_statements = len(statements)
            got = await client.get(f"/api/v1/flow-runs/{run_id}", headers=_h(world, "root"))
    finally:
        event.remove(Engine, "before_cursor_execute", _record)
    assert listed.status_code == 200, listed.text
    assert got.status_code == 200, got.text
    stages = [s for r in listed.json() for s in r["stages"]]
    assert len(stages) == 4
    assert {s["total"] for s in stages} == {2}
    assert all(s["batchStatus"] == "running" for s in stages)
    # Four stages, two runs: one query, and one for a single run.
    assert listed_statements == 1
    assert len(statements) == 2


# ----------------------------------------------------------------- export


async def test_export_has_every_row_as_csv_and_xlsx(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    leads = ["=SUM(A1)"] + [f"{i:03d} " + "x" * 600 for i in range(1, 300)]
    spec = _spec(world, _for_each("check", world.agent))
    run = await _started(app_session, world, spec, leads=leads)
    batch_id = _batch_id(run, "check")
    (first,) = await _runs(app_session, world.tenant)
    async with app_session(world.tenant) as db:
        await db.execute(
            update(m.AgentBatchRow)
            .where(m.AgentBatchRow.batch_id == batch_id, m.AgentBatchRow.row_index > 0)
            .values(status="done", result={"price": 2}, attempts=1)
        )
    await _end(app_session, first, result={"price": 1})
    await _idle()
    stage = await _stage(world, run, "check")
    assert stage["status"] == "completed"
    assert stage["truncated"] is True and len(stage["rows"]) == 50

    got = await _table(world, run, "check", "csv")
    assert got.status_code == 200, got.text
    assert got.headers["content-type"].startswith("text/csv")
    disposition = got.headers["content-disposition"]
    assert f'filename="{spec["id"]}-check-results.csv"' in disposition
    lines = list(csv.reader(io.StringIO(got.content.decode("utf-8-sig"))))
    assert lines[0] == ["task", "item", "price", "Status", "Error", "Run"]
    assert len(lines) == 301
    # Every item in full, and a formula is never written live.
    assert lines[1][1] == "'=SUM(A1)"
    assert [line[1] for line in lines[2:]] == leads[1:]
    assert {line[3] for line in lines[1:]} == {"done"}

    got = await _table(world, run, "check", "xlsx")
    assert got.status_code == 200, got.text
    assert f"{spec['id']}-check-results.xlsx" in got.headers["content-disposition"]
    sheet = openpyxl.load_workbook(io.BytesIO(got.content)).active
    assert sheet is not None
    cells = list(sheet.iter_rows())
    assert len(cells) == 301
    # A text cell, never a formula.
    assert (cells[1][1].value, cells[1][1].data_type) == ("=SUM(A1)", "s")
    assert cells[300][1].value == leads[299]


async def test_export_refuses_what_is_no_for_each_table(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    run = await _started(
        app_session,
        world,
        _spec(
            world,
            _agent_stage("rate", world.agent),
            _for_each("check", world.agent, after="rate.completed"),
        ),
        leads=["a"],
    )
    # An agent stage, a for-each stage without its batch yet, a stage the
    # flow does not have.
    for stage_id in ("rate", "check", "nope"):
        got = await _table(world, run, stage_id)
        assert got.status_code == 404, (stage_id, got.text)
    async with _http() as client:
        unknown = await client.get(
            f"/api/v1/flow-runs/{uuid.uuid4()}/stages/check/table", headers=_h(world, "root")
        )
        bad = await client.get(
            f"/api/v1/flow-runs/{run.id}/stages/check/table",
            params={"format": "pdf"},
            headers=_h(world, "root"),
        )
    assert unknown.status_code == 404, unknown.text
    assert bad.status_code == 422, bad.text


async def test_viewer_without_run_reach_exports_but_cannot_open_the_batch(
    app_session: AppSessionFactory,
) -> None:
    """Bert's role lets him see flows, not runs, and his seat is in the
    flow's department: he sees the flow run and its whole table, never a
    link into the agent's runs."""
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        role = m.Role(tenant_id=world.tenant, name="flow viewer", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=world.tenant, role_id=role.id, permission=FLOW_VIEW))
        bert = m.OrgMember(
            tenant_id=world.tenant,
            subject="bert",
            subject_uuid=subject_uuid_for("bert"),
            display_name="Bert",
            role_id=role.id,
        )
        db.add(bert)
        await db.flush()
        # A tenant-defined role's `flow:view` sees the flows of its seats'
        # departments (`flow_access.viewable_flow_departments`).
        db.add(
            m.OrgMemberDepartment(
                tenant_id=world.tenant,
                member_id=bert.id,
                department_id=world.department,
                seat_role=SEAT_VIEWER,
            )
        )
    run = await _started(
        app_session, world, _spec(world, _for_each("check", world.agent)), leads=["a", "b"]
    )
    assert (await _stage(world, run, "check", "root"))["canOpenBatch"] is True
    stage = await _stage(world, run, "check", "bert")
    assert stage["canOpenBatch"] is False
    assert (stage["total"], stage["batchStatus"]) == (2, "running")

    got = await _table(world, run, "check", subject="bert")
    assert got.status_code == 200, got.text
    lines = list(csv.reader(io.StringIO(got.content.decode("utf-8-sig"))))
    assert [line[1] for line in lines[1:]] == ["a", "b"]
    # No link into runs the reader may not open; who may, gets it.
    assert {line[5] for line in lines[1:]} == {""}
    got = await _table(world, run, "check", subject="root")
    lines = list(csv.reader(io.StringIO(got.content.decode("utf-8-sig"))))
    assert "tab=livelog&runId=" in lines[1][5]
