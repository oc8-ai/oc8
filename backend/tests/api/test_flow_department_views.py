"""Seeing and managing flows by their owning department (review focus 2, 4, 5).

A flow's owning department `D` is its current version's; a run's is its own
version's. A seat in `D` sees the flow and its runs; a tenant-wide `flow:view`
holder sees every flow. In a run, a stage whose agent sits in a department
the reader cannot see shows its status only -- in the run DTO, in the run
list and in the table download. Archive, layout and cancel need management
rights in `D`: 403 where the reader sees `D`, 404 where they do not. A flow
without a usable `D` is tenant-wide only.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.authz.permissions import RUN_START, SEAT_VIEWER
from oc8.authz.scope import subject_uuid_for
from oc8.main import create_app
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

SECRET = "geheimer-einkaufspreis"


def _headers(tenant: uuid.UUID, subject: str, role: str) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


@dataclass
class World:
    tenant: uuid.UUID
    vertrieb: uuid.UUID
    einkauf: uuid.UUID
    seller: uuid.UUID
    buyer: uuid.UUID
    #: Flows by owner: "vertrieb", "einkauf", "none" (no usable owner).
    flows: dict[str, uuid.UUID]
    #: One running run of each flow, by the same keys.
    runs: dict[str, uuid.UUID]
    #: The for-each batches of the Vertrieb run, by stage id.
    batches: dict[str, uuid.UUID]

    def admin(self) -> dict[str, str]:
        return _headers(self.tenant, "die-admin", "org_admin")

    def anna(self) -> dict[str, str]:
        """A viewer seat in Vertrieb; no toggle."""
        return _headers(self.tenant, "anna", "member")

    def mia(self) -> dict[str, str]:
        """Vertrieb with the flow toggle; a plain viewer seat in Einkauf."""
        return _headers(self.tenant, "mia", "member")

    def otto(self) -> dict[str, str]:
        """No seat anywhere."""
        return _headers(self.tenant, "otto", "member")

    def veit(self) -> dict[str, str]:
        """Vertrieb with the flow toggle; no seat in Einkauf."""
        return _headers(self.tenant, "veit", "member")

    def max(self) -> dict[str, str]:
        """The flow toggle in both Vertrieb and Einkauf."""
        return _headers(self.tenant, "max", "member")


def _agent_stage(stage_id: str, agent_id: uuid.UUID) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "agent",
        "agent": {
            "agent_id": str(agent_id),
            "instruction": "Rate {{customer}}",
            "result_fields": [{"name": "amount", "type": "number"}],
        },
    }


def _for_each_stage(stage_id: str, agent_id: uuid.UUID) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "for_each",
        "for_each": {
            "agent_id": str(agent_id),
            "items": "leads",
            "instruction": "Rate {{item}}",
            "result_fields": [{"name": "price", "type": "number"}],
        },
    }


def _spec(name: str, owner: uuid.UUID, seller: uuid.UUID, buyer: uuid.UUID) -> dict[str, Any]:
    return {
        "id": name,
        "version": "1.0.0",
        "trigger": {"event": "deal.opened", "from_department_id": str(owner)},
        "stages": [
            _agent_stage("ask", seller),
            _agent_stage("buy", buyer),
            _for_each_stage("rate", buyer),
            _for_each_stage("list", seller),
        ],
    }


def _stage_states(batches: dict[str, uuid.UUID]) -> dict[str, Any]:
    table = {"done": 1, "failed": 0, "total": 1, "rows": [{"price": SECRET}], "truncated": False}
    return {
        "ask": {"kind": "agent", "status": "done", "result": {"amount": 1}, "fired_at": "t"},
        "buy": {
            "kind": "agent",
            "status": "failed",
            "result": {"amount": SECRET},
            "error": f"failed on {SECRET}",
            "failure": {"code": "answer_budget", "tokens": 1},
            "last_attempt_error": f"timeout near {SECRET}",
            "run_id": str(uuid.uuid4()),
            "fired_at": "t",
        },
        "rate": {
            "kind": "for_each",
            "status": "done",
            "batch_id": str(batches["rate"]),
            "result": table,
        },
        "list": {
            "kind": "for_each",
            "status": "done",
            "batch_id": str(batches["list"]),
            "result": {**table, "rows": [{"price": 7}]},
        },
    }


async def _world(app_session: AppSessionFactory) -> World:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        departments = {}
        for name in ("Vertrieb", "Einkauf"):
            row = m.Department(tenant_id=tenant, name=name)
            db.add(row)
            await db.flush()
            departments[name] = row.id
        seller = m.Agent(tenant_id=tenant, department_id=departments["Vertrieb"], name="Vera")
        buyer = m.Agent(tenant_id=tenant, department_id=departments["Einkauf"], name="Ede")
        db.add_all([seller, buyer])
        await db.flush()
        members = {}
        for subject in ("anna", "mia", "otto", "veit", "max"):
            row = m.OrgMember(
                tenant_id=tenant, subject=subject, subject_uuid=subject_uuid_for(subject)
            )
            db.add(row)
            await db.flush()
            members[subject] = row.id
        for subject, department, toggle in (
            ("anna", "Vertrieb", False),
            ("mia", "Vertrieb", True),
            ("mia", "Einkauf", False),
            ("veit", "Vertrieb", True),
            ("max", "Vertrieb", True),
            ("max", "Einkauf", True),
        ):
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=members[subject],
                    department_id=departments[department],
                    seat_role=SEAT_VIEWER,
                    flow_manage=toggle,
                )
            )
        await db.flush()

        flows: dict[str, uuid.UUID] = {}
        runs: dict[str, uuid.UUID] = {}
        batches: dict[str, uuid.UUID] = {}
        for key, owner in (
            ("vertrieb", departments["Vertrieb"]),
            ("einkauf", departments["Einkauf"]),
            ("none", None),
        ):
            flow = m.Flow(tenant_id=tenant, name=f"flow-{key}")
            db.add(flow)
            await db.flush()
            version = m.FlowVersion(
                tenant_id=tenant,
                flow_id=flow.id,
                semver="1.0.0",
                spec=_spec(f"flow-{key}", owner or departments["Vertrieb"], seller.id, buyer.id),
                artifact_hash=uuid.uuid4().bytes,
                department_id=owner,
            )
            db.add(version)
            await db.flush()
            flow.current_version_id = version.id
            run = m.FlowRun(
                tenant_id=tenant, flow_version_id=version.id, status="running", context={}
            )
            db.add(run)
            await db.flush()
            if key == "vertrieb":
                for stage_id, agent in (("rate", buyer), ("list", seller)):
                    batch = m.AgentBatch(
                        tenant_id=tenant,
                        agent_id=agent.id,
                        created_by=members["mia"],
                        name=stage_id,
                        status="completed",
                        columns=["lead"],
                        token_cap=1000,
                        flow_run_id=run.id,
                        flow_stage_id=stage_id,
                    )
                    db.add(batch)
                    await db.flush()
                    batches[stage_id] = batch.id
            run.context = {
                "customer": "ACME",
                "stages": _stage_states(batches) if key == "vertrieb" else {},
                "__history": {
                    "buy": [
                        {
                            "round": 1,
                            "status": "failed",
                            "result": {"amount": SECRET},
                            "error": SECRET,
                            "reason": SECRET,
                            "reason_source": "error",
                        }
                    ]
                },
            }
            await db.flush()
            flows[key] = flow.id
            runs[key] = run.id
    return World(
        tenant=tenant,
        vertrieb=departments["Vertrieb"],
        einkauf=departments["Einkauf"],
        seller=seller.id,
        buyer=buyer.id,
        flows=flows,
        runs=runs,
        batches=batches,
    )


def _stage(run: dict[str, Any], stage_id: str) -> dict[str, Any]:
    return next(s for s in run["stages"] if s["id"] == stage_id)


# ---------------------------------------------------------------- the flow list


async def test_a_seat_lists_only_its_departments_flows(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    r = await client.get("/api/v1/flows", headers=world.anna())
    assert r.status_code == 200, r.text
    assert [(f["id"], f["mayManage"]) for f in r.json()] == [(str(world.flows["vertrieb"]), False)]


async def test_the_flow_toggle_marks_the_flows_it_manages(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    r = await client.get("/api/v1/flows", headers=world.mia())
    assert r.status_code == 200, r.text
    assert {f["id"]: f["mayManage"] for f in r.json()} == {
        str(world.flows["vertrieb"]): True,
        str(world.flows["einkauf"]): False,
    }


async def test_a_member_without_a_seat_is_refused_the_flows(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    assert (await client.get("/api/v1/flows", headers=world.otto())).status_code == 403
    assert (await client.get("/api/v1/flow-runs", headers=world.otto())).status_code == 403


async def test_a_tenant_wide_admin_lists_every_flow_and_manages_it(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Review focus 4 and 5: the ownerless flow too."""
    world = await _world(app_session)
    r = await client.get("/api/v1/flows", headers=world.admin())
    assert r.status_code == 200, r.text
    assert {f["id"]: f["mayManage"] for f in r.json()} == {
        str(fid): True for fid in world.flows.values()
    }


async def test_the_flow_list_says_who_may_manage_triggers(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """`mayManageTriggers` follows `may_manage_flow_triggers` per flow."""
    world = await _world(app_session)
    mia = await client.get("/api/v1/flows", headers=world.mia())
    assert {f["id"]: f["mayManageTriggers"] for f in mia.json()} == {
        str(world.flows["vertrieb"]): True,
        str(world.flows["einkauf"]): False,
    }
    anna = await client.get("/api/v1/flows", headers=world.anna())
    assert [f["mayManageTriggers"] for f in anna.json()] == [False]
    admin = await client.get("/api/v1/flows", headers=world.admin())
    assert {f["id"]: f["mayManageTriggers"] for f in admin.json()} == {
        str(fid): True for fid in world.flows.values()
    }


# ------------------------------------------------------------------- the runs


async def test_a_seat_sees_only_its_departments_runs(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    r = await client.get("/api/v1/flow-runs", headers=world.anna())
    assert r.status_code == 200, r.text
    assert [run["id"] for run in r.json()] == [str(world.runs["vertrieb"])]
    for key in ("einkauf", "none"):
        one = await client.get(f"/api/v1/flow-runs/{world.runs[key]}", headers=world.anna())
        assert one.status_code == 404, one.text


async def test_the_pages_hold_the_runs_the_whole_list_held(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Newest first, each run once, and for each reader those it always held."""
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        db.add(m.OrgMember(tenant_id=world.tenant, subject="aud", subject_uuid=uuid.uuid4()))
        versions = list(await db.scalars(select(m.FlowVersion)))
        moment = dt.datetime.now(dt.UTC)
        for n in range(20):
            db.add(
                m.FlowRun(
                    tenant_id=world.tenant,
                    flow_version_id=versions[n % 3].id,
                    status="completed",
                    context={},
                    created_at=moment - dt.timedelta(minutes=n // 4),
                )
            )
    seats = {"anna": {world.vertrieb}, "mia": {world.vertrieb, world.einkauf}}
    readers = {
        "anna": world.anna(),
        "mia": world.mia(),
        "admin": world.admin(),
        "aud": _headers(world.tenant, "aud", "auditor"),
    }
    for who, headers in readers.items():
        for flow in (None, *world.flows.values()):
            async with app_session(world.tenant) as db:
                # The statement of before, which named every run at once.
                before = select(m.FlowRun).join(
                    m.FlowVersion, m.FlowVersion.id == m.FlowRun.flow_version_id
                )
                if who in seats:
                    before = before.where(m.FlowVersion.department_id.in_(seats[who]))
                if flow is not None:
                    before = before.where(m.FlowVersion.flow_id == flow)
                held = sorted(
                    await db.scalars(before), key=lambda r: (r.created_at, r.id), reverse=True
                )
            params = {"limit": "3"} | ({"flowId": str(flow)} if flow else {})
            seen: list[str] = []
            while True:
                r = await client.get("/api/v1/flow-runs", params=params, headers=headers)
                assert r.status_code == 200, r.text
                seen += [run["id"] for run in r.json()]
                if len(r.json()) < 3:
                    break
                params["before"] = seen[-1]
            assert seen == [str(run.id) for run in held], (who, flow)
    # A run the reader may not see says nothing, not even where it would be.
    foreign = {"before": str(world.runs["einkauf"])}
    for params in (foreign, {"before": str(uuid.uuid4())}):
        r = await client.get("/api/v1/flow-runs", params=params, headers=world.anna())
        assert r.json() == []


async def test_runs_with_more_versions_and_cards_than_one_statement_takes(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        run = await db.get_one(m.FlowRun, world.runs["vertrieb"])
        round_ = {"round": 1, "status": "rejected"}
        cards = [round_ | {"approval_id": str(uuid.uuid4())} for _ in range(33_000)]
        run.context = {**run.context, "__history": {"buy": cards}}
        await db.execute(
            text(
                "INSERT INTO flow_run (id, tenant_id, flow_version_id, status, current_stages,"
                " context, started_by_trigger_id) SELECT gen_random_uuid(), tenant_id,"
                " flow_version_id, status, current_stages, '{}', gen_random_uuid()"
                " FROM flow_run, generate_series(1, 33000) WHERE id = :run"
            ),
            {"run": world.runs["none"]},
        )
    r = await client.get("/api/v1/flow-runs", headers=world.admin())
    assert (r.status_code, len(r.json())) == (200, 100), r.text[:300]
    r = await client.get("/api/v1/flow-runs", headers=world.mia())
    assert (r.status_code, len(r.json())) == (200, 2), r.text[:300]


def _assert_hidden(stage: dict[str, Any]) -> None:
    assert stage["hidden"] is True
    assert stage["status"] in {"failed", "done"}
    for key in (
        "result",
        "error",
        "failure",
        "lastAttemptError",
        "lastAttemptFailure",
        "rows",
        "runId",
        "batchId",
    ):
        assert stage[key] is None, key
    for entry in stage["history"]:
        assert {k for k, v in entry.items() if v is not None} <= {"round", "status"}, entry
    assert SECRET not in str(stage)


async def test_a_stage_of_an_agent_the_reader_cannot_see_shows_its_status_only(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Review focus 2: Anna sits in Vertrieb; `buy` and `rate` ran Einkauf's
    agent. Their status shows, nothing else -- in the run, in the list, in
    the run's context."""
    world = await _world(app_session)
    one = await client.get(f"/api/v1/flow-runs/{world.runs['vertrieb']}", headers=world.anna())
    assert one.status_code == 200, one.text
    listed = await client.get("/api/v1/flow-runs", headers=world.anna())
    assert listed.status_code == 200, listed.text
    for run in (one.json(), listed.json()[0]):
        _assert_hidden(_stage(run, "buy"))
        assert [h["status"] for h in _stage(run, "buy")["history"]] == ["failed"]
        _assert_hidden(_stage(run, "rate"))
        assert _stage(run, "ask")["hidden"] is False
        assert _stage(run, "ask")["result"] == {"amount": 1}
        assert _stage(run, "list")["rows"] == [{"price": 7}]
        assert SECRET not in str(run), run


async def test_the_table_of_a_hidden_stage_is_not_found(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    base = f"/api/v1/flow-runs/{world.runs['vertrieb']}/stages"
    hidden = await client.get(f"{base}/rate/table", headers=world.anna())
    assert hidden.status_code == 404, hidden.text
    own = await client.get(f"{base}/list/table", headers=world.anna())
    assert own.status_code == 200, own.text
    foreign = await client.get(
        f"/api/v1/flow-runs/{world.runs['einkauf']}/stages/rate/table", headers=world.anna()
    )
    assert foreign.status_code == 404, foreign.text


async def test_a_tenant_wide_admin_sees_every_run_in_full(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Review focus 4."""
    world = await _world(app_session)
    listed = await client.get("/api/v1/flow-runs", headers=world.admin())
    assert listed.status_code == 200, listed.text
    assert {run["id"] for run in listed.json()} == {str(r) for r in world.runs.values()}
    one = await client.get(f"/api/v1/flow-runs/{world.runs['vertrieb']}", headers=world.admin())
    buy = _stage(one.json(), "buy")
    assert buy["hidden"] is False
    assert buy["result"] == {"amount": SECRET}
    assert buy["history"][0]["result"] == {"amount": SECRET}
    table = await client.get(
        f"/api/v1/flow-runs/{world.runs['vertrieb']}/stages/rate/table", headers=world.admin()
    )
    assert table.status_code == 200, table.text


async def _move_flow(app_session: AppSessionFactory, world: World, key: str, to: uuid.UUID):
    """Republish flow `key` into department `to`, with a running run of the
    new version; returns that run's id. The old run keeps its own version."""
    async with app_session(world.tenant) as db:
        flow = await db.get(m.Flow, world.flows[key])
        assert flow is not None
        old = await db.get(m.FlowVersion, flow.current_version_id)
        assert old is not None
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.1",
            spec=old.spec,
            artifact_hash=uuid.uuid4().bytes,
            department_id=to,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
        run = m.FlowRun(
            tenant_id=world.tenant, flow_version_id=version.id, status="running", context={}
        )
        db.add(run)
        await db.flush()
        return run.id


async def test_may_cancel_follows_each_runs_own_department_after_a_move(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    new_run = await _move_flow(app_session, world, "vertrieb", world.einkauf)
    old_run = world.runs["vertrieb"]
    mia = await client.get("/api/v1/flow-runs", headers=world.mia())
    flags = {r["id"]: r["mayCancel"] for r in mia.json()}
    assert flags[str(old_run)] is True  # Vertrieb toggle, the run's own D
    assert flags[str(new_run)] is False  # Einkauf: a viewer seat only
    assert flags[str(world.runs["einkauf"])] is False
    one = await client.get(f"/api/v1/flow-runs/{old_run}", headers=world.mia())
    assert one.json()["mayCancel"] is True
    one = await client.get(f"/api/v1/flow-runs/{new_run}", headers=world.mia())
    assert one.json()["mayCancel"] is False
    anna = await client.get(f"/api/v1/flow-runs/{old_run}", headers=world.anna())
    assert anna.json()["mayCancel"] is False
    admin = await client.get("/api/v1/flow-runs", headers=world.admin())
    assert all(r["mayCancel"] for r in admin.json())
    # The route agrees with the flag.
    assert (
        await client.post(f"/api/v1/flow-runs/{new_run}/cancel", headers=world.mia())
    ).status_code == 403
    assert (
        await client.post(f"/api/v1/flow-runs/{old_run}/cancel", headers=world.mia())
    ).status_code == 200


# ---------------------------------------------------- archive, layout, cancel


async def test_the_toggle_archives_lays_out_and_cancels_in_its_department(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    flow = world.flows["vertrieb"]
    layout = await client.put(
        f"/api/v1/flows/{flow}/layout",
        json={"layout": {"ask": {"x": 1, "y": 2}}},
        headers=world.mia(),
    )
    assert layout.status_code == 200, layout.text
    cancel = await client.post(
        f"/api/v1/flow-runs/{world.runs['vertrieb']}/cancel", headers=world.mia()
    )
    assert cancel.status_code == 200, cancel.text
    archive = await client.post(f"/api/v1/flows/{flow}/archive", headers=world.mia())
    assert archive.status_code == 200, archive.text


@pytest.mark.parametrize(("key", "expected"), [("einkauf", 403), ("none", 404)])
async def test_managing_elsewhere_is_refused_by_what_the_reader_sees(
    app_session: AppSessionFactory, client: AsyncClient, key: str, expected: int
) -> None:
    """Mia sees Einkauf (a plain seat) but may not manage there: 403. The
    ownerless flow she cannot even see: 404, like a missing one."""
    world = await _world(app_session)
    flow = world.flows[key]
    responses = [
        await client.put(
            f"/api/v1/flows/{flow}/layout",
            json={"layout": {"ask": {"x": 1, "y": 2}}},
            headers=world.mia(),
        ),
        await client.post(f"/api/v1/flows/{flow}/archive", headers=world.mia()),
        await client.post(f"/api/v1/flow-runs/{world.runs[key]}/cancel", headers=world.mia()),
    ]
    assert [r.status_code for r in responses] == [expected] * 3, [r.text for r in responses]
    if expected == 403:
        assert all(r.json()["detail"]["error"] == "flow_department_forbidden" for r in responses)
    async with app_session(world.tenant) as db:
        row = await db.get(m.Flow, flow)
        assert row is not None and row.archived_at is None and row.layout is None
        run = await db.get(m.FlowRun, world.runs[key])
        assert run is not None and run.status == "running"


async def test_a_seat_without_the_toggle_is_refused_at_the_manage_door(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    flow = world.flows["vertrieb"]
    assert (
        await client.post(f"/api/v1/flows/{flow}/archive", headers=world.anna())
    ).status_code == 403
    assert (
        await client.post(
            f"/api/v1/flow-runs/{world.runs['vertrieb']}/cancel", headers=world.anna()
        )
    ).status_code == 403
    assert (
        await client.get("/api/v1/flows/startable-agents", headers=world.anna())
    ).status_code == 403


async def test_a_tenant_wide_admin_manages_the_ownerless_flow(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Review focus 4 and 5."""
    world = await _world(app_session)
    cancel = await client.post(
        f"/api/v1/flow-runs/{world.runs['none']}/cancel", headers=world.admin()
    )
    assert cancel.status_code == 200, cancel.text
    archive = await client.post(
        f"/api/v1/flows/{world.flows['none']}/archive", headers=world.admin()
    )
    assert archive.status_code == 200, archive.text


async def test_the_toggle_opens_the_startable_agents(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session)
    r = await client.get("/api/v1/flows/startable-agents", headers=world.mia())
    assert r.status_code == 200, r.text


async def test_a_run_whose_spec_no_longer_parses_hides_by_what_is_known(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Review focus 5: nothing crashes. Without a spec a stage's agent is not
    known, so deny by default: an agent stage shows its status only, to an
    org admin too. A stage's table is judged by its batch's own agent row:
    the admin downloads it, a seat only its own department's."""
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        run = await db.get(m.FlowRun, world.runs["vertrieb"])
        assert run is not None
        version = await db.get(m.FlowVersion, run.flow_version_id)
        assert version is not None
        version.spec = {**version.spec, "stages": "not a list"}
    path = f"/api/v1/flow-runs/{world.runs['vertrieb']}"
    admin = await client.get(path, headers=world.admin())
    assert admin.status_code == 200, admin.text
    stages = admin.json()["stages"]
    assert all(s["hidden"] for s in stages if s["kind"] in {"agent", "for_each"}), stages
    assert SECRET not in str(admin.json())
    table = await client.get(f"{path}/stages/rate/table", headers=world.admin())
    assert table.status_code == 200, table.text
    anna = await client.get(path, headers=world.anna())
    assert anna.status_code == 200, anna.text
    assert SECRET not in str(anna.json())
    assert (await client.get(f"{path}/stages/list/table", headers=world.anna())).status_code == 200
    assert (await client.get(f"{path}/stages/rate/table", headers=world.anna())).status_code == 404


async def _moved_to_vertrieb_with_an_open_einkauf_run(
    app_session: AppSessionFactory, world: World
) -> uuid.UUID:
    """The Einkauf flow, republished into Vertrieb while its Einkauf run is
    still open: the flow's `D` is Vertrieb now, that run's is still Einkauf."""
    flow_id = world.flows["einkauf"]
    async with app_session(world.tenant) as db:
        flow = await db.get(m.Flow, flow_id)
        assert flow is not None
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.1",
            spec=_spec("flow-einkauf", world.vertrieb, world.seller, world.buyer),
            artifact_hash=uuid.uuid4().bytes,
            department_id=world.vertrieb,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
    return flow_id


@pytest.mark.parametrize(("who", "expected"), [("mia", 403), ("veit", 403)])
async def test_archive_refuses_open_runs_owned_by_a_department_the_caller_does_not_manage(
    app_session: AppSessionFactory, client: AsyncClient, who: str, expected: int
) -> None:
    """Archiving cancels the open runs, and a run's `D` is its own version's:
    managing the flow's new department is not enough to cancel a run the old
    one owns. Mia sees Einkauf, Veit does not: both 403, since the flow
    itself is visible to them. Nothing changes."""
    world = await _world(app_session)
    flow_id = await _moved_to_vertrieb_with_an_open_einkauf_run(app_session, world)
    r = await client.post(f"/api/v1/flows/{flow_id}/archive", headers=getattr(world, who)())
    assert r.status_code == expected, r.text
    assert r.json()["detail"]["error"] == "open_runs_in_other_department"
    async with app_session(world.tenant) as db:
        flow = await db.get(m.Flow, flow_id)
        assert flow is not None and flow.archived_at is None
        run = await db.get(m.FlowRun, world.runs["einkauf"])
        assert run is not None and run.status == "running"


@pytest.mark.parametrize("who", ["max", "admin"])
async def test_archive_cancels_open_runs_of_every_department_the_caller_manages(
    app_session: AppSessionFactory, client: AsyncClient, who: str
) -> None:
    world = await _world(app_session)
    flow_id = await _moved_to_vertrieb_with_an_open_einkauf_run(app_session, world)
    r = await client.post(f"/api/v1/flows/{flow_id}/archive", headers=getattr(world, who)())
    assert r.status_code == 200, r.text
    async with app_session(world.tenant) as db:
        run = await db.get(m.FlowRun, world.runs["einkauf"])
        assert run is not None and run.status != "running"


async def _with_run_start(app_session: AppSessionFactory, world: World, subject: str) -> None:
    """Give `subject` a tenant-defined role holding `run:start`."""
    async with app_session(world.tenant) as db:
        role = m.Role(tenant_id=world.tenant, name="starter", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=world.tenant, role_id=role.id, permission=RUN_START))
        member = (
            await db.execute(select(m.OrgMember).where(m.OrgMember.subject == subject))
        ).scalar_one()
        member.role_id = role.id


async def _current_version(app_session: AppSessionFactory, world: World, key: str) -> uuid.UUID:
    async with app_session(world.tenant) as db:
        flow = await db.get(m.Flow, world.flows[key])
        assert flow is not None and flow.current_version_id is not None
        return flow.current_version_id


@pytest.mark.parametrize(
    ("key", "found"), [("vertrieb", True), ("einkauf", False), ("none", False)]
)
async def test_starting_a_flow_the_caller_cannot_see_is_not_found(
    app_session: AppSessionFactory, client: AsyncClient, key: str, found: bool
) -> None:
    """Veit may start runs (`run:start`) and sits in Vertrieb only: a version
    of a flow he cannot see is not found, like a missing one. Nothing starts."""
    world = await _world(app_session)
    await _with_run_start(app_session, world, "veit")
    version_id = await _current_version(app_session, world, key)
    r = await client.post(
        f"/api/v1/flow-versions/{version_id}/start", json={"context": {}}, headers=world.veit()
    )
    if found:
        assert r.status_code != 404, r.text
    else:
        assert r.status_code == 404, r.text
        assert r.json()["detail"] == "flow version not found"
        async with app_session(world.tenant) as db:
            runs = (
                await db.execute(select(m.FlowRun).where(m.FlowRun.flow_version_id == version_id))
            ).scalars()
            assert [run.id for run in runs] == [world.runs[key]]


async def test_a_stage_whose_agent_has_no_row_is_hidden_from_everyone(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Deny by default: an agent id with no row may have been somebody's
    personal agent, and only its row could say so -- so its stage shows its
    status only, to an org admin too."""
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        run = await db.get(m.FlowRun, world.runs["vertrieb"])
        assert run is not None
        version = await db.get(m.FlowVersion, run.flow_version_id)
        assert version is not None
        version.spec = _spec("flow-vertrieb", world.vertrieb, uuid.uuid4(), world.buyer)
    path = f"/api/v1/flow-runs/{world.runs['vertrieb']}"
    for headers in (world.admin(), world.anna()):
        view = await client.get(path, headers=headers)
        assert view.status_code == 200, view.text
        assert _stage(view.json(), "ask")["hidden"] is True
        assert _stage(view.json(), "ask")["result"] is None


async def test_a_personal_agents_stage_is_hidden_even_from_an_org_admin(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Personal content is its owner's alone (`departments.repo.is_private_to`):
    a stage that ran Anna's personal agent shows its status to an org admin,
    and its work to Anna."""
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        anna = (
            await db.execute(select(m.OrgMember).where(m.OrgMember.subject == "anna"))
        ).scalar_one()
        personal = m.Department(
            tenant_id=world.tenant,
            name="Annas Bereich",
            kind="personal",
            owner_member_id=anna.id,
            frame={"closed": True},
        )
        db.add(personal)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=world.tenant,
                member_id=anna.id,
                department_id=personal.id,
                seat_role=SEAT_VIEWER,
            )
        )
        seller = await db.get(m.Agent, world.seller)
        assert seller is not None
        seller.department_id = personal.id
    path = f"/api/v1/flow-runs/{world.runs['vertrieb']}"
    admin = await client.get(path, headers=world.admin())
    assert _stage(admin.json(), "ask")["hidden"] is True
    assert _stage(admin.json(), "ask")["result"] is None
    anna_view = await client.get(path, headers=world.anna())
    assert _stage(anna_view.json(), "ask")["hidden"] is False
    assert _stage(anna_view.json(), "ask")["result"] == {"amount": 1}


async def test_a_start_refusal_names_only_the_agents_the_caller_sees(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Veit sees the Vertrieb flow and its Vertrieb agent Vera, not Einkauf's
    Ede: the refusal words Ede by id, never by name."""
    world = await _world(app_session)
    await _with_run_start(app_session, world, "veit")
    version_id = await _current_version(app_session, world, "vertrieb")
    r = await client.post(
        f"/api/v1/flow-versions/{version_id}/start", json={"context": {}}, headers=world.veit()
    )
    assert r.status_code == 403, r.text
    reasons = {a["agentId"]: a["reason"] for a in r.json()["detail"]["agents"]}
    assert "Vera" in reasons[str(world.seller)]
    assert "Ede" not in reasons[str(world.buyer)]
    assert str(world.buyer) in reasons[str(world.buyer)]
    # A tenant-wide reader is told every name, as before.
    admin = await client.post(
        f"/api/v1/flow-versions/{version_id}/start", json={"context": {}}, headers=world.admin()
    )
    assert admin.status_code == 403, admin.text
    assert "Ede" in str(admin.json())
