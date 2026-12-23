"""What administrators are shown and may change about data rights. They decide
by the reach view, so it is held against the gates' own check cell by cell."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.chat.reach import member_can_reach_agent
from oc8.connections.confirmation import stamp_binding
from oc8.connections.tool_connection import RETIRED_KEY
from oc8.data_rights.decide import check_data
from oc8.data_rights.reach import askable_agents
from oc8.data_rights.review import tell_all_administrators
from oc8.db.engine import get_engine
from oc8.models.core import DEPARTMENT_KIND_ASSISTANT
from oc8.notifications import delivery, events, service
from oc8.notifications.events import on_agents_wait_for_a_decision
from oc8.runtime import housekeeping
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, credential_row, enable_plugin_row, headers
from tests.data_rights.rights import ALL_ODOO, World, custom, in_days, odoo

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas")]

BASE = "/api/v1/data-rights"
ADMIN = "admin@acme.test"
SECRET = "Geheimsache"
OPEN = {"enabled": True, "read": True, "modify": True}
FRAME = {"tools": {"odoo": OPEN, "billing": OPEN}}
#: A call of each area, and one no area lists.
CALLS: dict[str, dict[str, Any]] = {
    "contacts": {"model": "res.partner", "fields": ["name"]},
    "sales": {"model": "sale.order", "fields": ["name"]},
    "accounting": {"model": "account.move", "fields": ["name"]},
    "support": {"model": "helpdesk.ticket", "fields": ["name"]},
    "projects": {"model": "project.task", "fields": ["name"]},
}
UNLISTED = {"model": "x_maintenance.contract", "fields": ["name"]}


@dataclass
class Office:
    """Sales on the organisation's Odoo login and a billing server of its own,
    and Support."""

    world: World
    sales: uuid.UUID
    support: uuid.UUID
    odoo: m.McpConnection
    billing: m.McpConnection
    login: uuid.UUID

    @property
    def tenant(self) -> uuid.UUID:
        return self.world.tenant

    async def agent(self, name: str, team: uuid.UUID | None = None, **fields: Any) -> m.Agent:
        row = await self.world.agent(team or self.sales, status="running", **fields)
        await self.world.change(m.Agent, row.id, name=name)
        return row

    async def oscar(self) -> m.Agent:
        home = await self.world.team("Assistant", kind=DEPARTMENT_KIND_ASSISTANT)
        return await self.agent("Assistant", home, is_tenant_assistant=True)

    async def access(self, agent: m.Agent, **fields: Any) -> None:
        """The agent's choice of a login for Odoo, confirmed as it is now."""
        async with self.world.app_session(self.tenant) as db:
            row = m.AgentToolAccess(
                tenant_id=self.tenant,
                agent_id=agent.id,
                tool_key="odoo",
                set_with_manage=True,
                **fields,
            )
            db.add(row)
            await db.flush()
            await stamp_binding(db, row, await db.get_one(m.Agent, agent.id), confirmed_by=None)

    async def call(
        self, method: str, path: str, *, role: str = "org_admin", who: str = ADMIN, **kw: Any
    ) -> Response:
        async with api() as client:
            return await self.ask(client, method, path, role=role, who=who, **kw)

    async def ask(
        self,
        client: AsyncClient,
        method: str,
        path: str,
        *,
        role: str = "org_admin",
        who: str = ADMIN,
        **kw: Any,
    ) -> Response:
        return await client.request(
            method, BASE + path, headers=headers(self.tenant, who, role), **kw
        )

    async def get(self, path: str, **kw: Any) -> Any:
        r = await self.call("GET", path, **kw)
        assert r.status_code == 200, r.text
        return r.json()

    async def reach(self, member: uuid.UUID, **kw: Any) -> dict[str, dict[str, Any]]:
        return {s["toolKey"]: s for s in (await self.get(f"/members/{member}", **kw))["systems"]}

    async def events(self) -> list[tuple[str, uuid.UUID | None, dict[str, Any]]]:
        async with self.world.app_session(self.tenant) as db:
            rows = await db.execute(
                select(m.AuditEvent.action, m.AuditEvent.actor_id, m.AuditEvent.resource)
                .where(m.AuditEvent.category == "data_rights")
                .order_by(m.AuditEvent.seq)
            )
            return [tuple(row) for row in rows]


@pytest.fixture
async def office(app_session: AppSessionFactory) -> Office:
    world = World(app_session)
    await enable_plugin_row(app_session, world.tenant, "odoo_mcp")
    sales = await world.team("Sales", frame=FRAME)
    support = await world.team("Support", frame=FRAME)
    billing = custom(world.tenant)
    billing.connected, billing.department_id = True, sales
    shared = odoo(world.tenant)
    shared.connected = True
    return Office(
        world,
        sales,
        support,
        await world.system(shared),
        await world.system(billing),
        await credential_row(app_session, world.tenant, owner=None, name=SECRET),
    )


def _agents(system: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {
        agent["name"]: {area["area"]: area["reason"] for area in agent["areas"]}
        for agent in system["agents"]
    }


# ------------------------------------------------------------------ departments


async def test_a_departments_systems_and_areas_start_switched_off(office: Office) -> None:
    await office.world.release(office.sales, "odoo", {"sales"})
    found = await office.get(f"/departments/{office.sales}")
    assert (found["id"], found["name"]) == (str(office.sales), "Sales")
    assert [(s["toolKey"], s["label"], s["nameShared"]) for s in found["systems"]] == [
        ("billing", "billing", False),
        ("odoo", "Odoo", False),
    ]
    assert found["systems"][0]["areas"] == [{"area": "all", "released": False}]
    assert found["systems"][1]["areas"] == [
        {"area": area, "released": area == "sales"}
        for area in ("contacts", "sales", "accounting", "support", "projects")
    ]


async def test_a_retired_connection_is_no_system_and_an_unused_capa_is_one(
    office: Office,
) -> None:
    await office.world.change(
        m.McpConnection, office.billing.id, config={RETIRED_KEY: str(uuid.uuid4())}
    )
    async with office.world.app_session(office.tenant) as db:
        await db.delete(await db.get_one(m.McpConnection, office.odoo.id))
        capa = await db.scalar(select(m.Capa))
        assert capa is not None
        from oc8.capas.discovery import find_plugin

        plugin = find_plugin("odoo_mcp")
        assert plugin is not None and plugin.manifest is not None
        version = m.CapaVersion(
            tenant_id=office.tenant,
            capa_id=capa.id,
            semver="1.0.0",
            artifact_hash=b"",
            manifest=plugin.manifest,
            permissions=[],
        )
        db.add(version)
        await db.flush()
        capa.current_version_id = version.id
    found = await office.get(f"/departments/{office.sales}")
    assert [s["toolKey"] for s in found["systems"]] == ["odoo"]
    async with office.world.app_session(office.tenant) as db:
        assert (
            await db.scalar(select(func.count()).where(m.McpConnection.name == "odoo")) == 0
        )  # looking makes no row


async def test_an_administrator_releases_to_their_own_department_and_it_is_audited(
    office: Office,
) -> None:
    admin = await office.world.person(ADMIN, office.sales)
    path = f"/departments/{office.sales}/odoo"
    assert (await office.call("PUT", path, json={"areas": ["accounting"]})).status_code == 204
    found = await office.get(f"/departments/{office.sales}")
    assert [a["area"] for a in found["systems"][1]["areas"] if a["released"]] == ["accounting"]
    assert await office.events() == [
        (
            "data_rights.department_changed",
            admin,
            {
                "department_id": str(office.sales),
                "tool_key": "odoo",
                "before": [],
                "after": ["accounting"],
            },
        )
    ]


async def test_what_cannot_be_saved_says_so_with_a_code(office: Office) -> None:
    nora = await office.agent("Nora")
    mine = await office.world.personal(await office.world.person("bea@acme.test"))
    private = await office.agent("Private", mine)
    gone = await office.agent("Gone", deleted_at=in_days(-1))
    archived = await office.world.team("Old", deleted_at=in_days(-1))
    other = World(office.world.app_session)
    foreign = await other.team("Theirs")
    foreign_agent = await other.agent(foreign)
    everyone = {"areas": ["all"], "departmentIds": [str(office.sales)], "conversations": False}
    nobody = {"areas": ["sales"], "departmentIds": [], "conversations": False}
    unknown = uuid.uuid4()
    cases: list[tuple[str, dict[str, Any], int, str]] = [
        (f"/departments/{unknown}/odoo", {"areas": []}, 404, "unknown_department"),
        (f"/departments/{foreign}/odoo", {"areas": []}, 404, "unknown_department"),
        (f"/departments/{archived}/odoo", {"areas": []}, 404, "unknown_department"),
        (f"/departments/{mine}/odoo", {"areas": []}, 404, "unknown_department"),
        (f"/departments/{office.sales}/sap", {"areas": ["all"]}, 404, "unknown_system"),
        (f"/departments/{office.sales}/odoo", {"areas": ["hr"]}, 422, "unknown_area"),
        (f"/departments/{office.sales}/odoo", {"areas": ["all"]}, 422, "unknown_area"),
        (f"/agents/{unknown}/odoo", everyone, 404, "unknown_agent"),
        (f"/agents/{foreign_agent.id}/odoo", everyone, 404, "unknown_agent"),
        (f"/agents/{private.id}/odoo", everyone, 404, "unknown_agent"),
        (f"/agents/{gone.id}/odoo", everyone, 404, "unknown_agent"),
        (f"/agents/{nora.id}/sap", everyone, 404, "unknown_system"),
        (f"/agents/{nora.id}/odoo", nobody, 422, "no_audience"),
        (f"/agents/{nora.id}/odoo", {**everyone, "areas": ["hr"]}, 422, "unknown_area"),
        (
            f"/agents/{nora.id}/odoo",
            {**everyone, "departmentIds": [str(foreign)]},
            404,
            "unknown_department",
        ),
    ]
    async with api() as client:
        for path, body, status, code in cases:
            r = await office.ask(client, "PUT", path, json=body)
            assert (path, r.status_code, r.json()["detail"]) == (path, status, {"code": code})
        for path in (f"/departments/{foreign}", f"/departments/{mine}", f"/members/{unknown}"):
            assert (await office.ask(client, "GET", path)).status_code == 404
        assert (await office.ask(client, "GET", "/systems/sap/releases")).status_code == 404
        for agent in (unknown, private.id, foreign_agent.id, gone.id):
            assert (await office.ask(client, "POST", f"/agents/{agent}/enforce")).status_code == 404
    assert await office.events() == []


async def test_a_name_two_systems_share_counts_no_release_and_takes_none(office: Office) -> None:
    ben = await office.world.person("ben@acme.test", office.sales)
    nora = await office.agent("Nora", data_rights_review_until=in_days(5))
    await office.world.release(office.sales, "odoo", ALL_ODOO)
    await office.world.release_agent(nora, "odoo", {"all"}, office.sales)
    await office.world.system(custom(office.tenant, "odoo"))
    [_, system] = (await office.get(f"/departments/{office.sales}"))["systems"]
    assert system["nameShared"] is True
    assert not any(area["released"] for area in system["areas"])
    seen = (await office.reach(ben))["odoo"]
    assert seen["nameShared"] is True
    assert not any(area["departments"] for area in seen["areas"])
    assert set(_agents(seen)["Nora"].values()) == {"review"}
    [reviewed] = await office.get("/review")
    listed = next(s for s in reviewed["systems"] if s["toolKey"] == "odoo")
    assert listed["nameShared"] is True
    assert listed["release"] == {"areas": [], "departmentIds": [], "conversations": False}
    body = {"areas": ["sales"], "departmentIds": [str(office.sales)], "conversations": False}
    async with api() as client:
        for path in (f"/departments/{office.sales}/odoo", f"/agents/{nora.id}/odoo"):
            r = await office.ask(client, "PUT", path, json=body)
            assert (r.status_code, r.json()["detail"]) == (409, {"code": "name_shared"})


# ----------------------------------------------------------------- permission


async def test_without_the_permission_everything_is_refused_before_anything_is_looked_up(
    office: Office,
) -> None:
    anna = await office.world.person("anna@acme.test", office.sales)
    nora = await office.agent("Nora", data_rights_review_until=in_days(5))
    release = {"areas": [], "departmentIds": [], "conversations": False}
    async with api() as client:
        for some in (office.sales, uuid.uuid4()):
            agent = nora.id if some == office.sales else some
            member = anna if some == office.sales else some
            for method, path, body in (
                ("GET", f"/departments/{some}", None),
                ("PUT", f"/departments/{some}/odoo", {"areas": []}),
                ("GET", f"/members/{member}", None),
                ("GET", "/review", None),
                ("PUT", f"/agents/{agent}/odoo", release),
                ("POST", f"/agents/{agent}/enforce", None),
                ("GET", "/systems/odoo/releases", None),
                ("GET", "/systems/none/releases", None),
            ):
                for role in ("member", "operator", "auditor"):
                    r = await office.ask(
                        client, method, path, role=role, who="anna@acme.test", json=body
                    )
                    assert r.status_code == 403, (method, path, role, r.text)
    async with office.world.app_session(office.tenant) as db:
        assert (await db.get_one(m.Agent, nora.id)).data_rights_review_until is not None


# -------------------------------------------------------------- the reach view


async def _let_him(db: AsyncSession, session: m.ChatSession, tool_key: str) -> None:
    """The person allowed Oscar the system in this conversation."""
    approval = m.ApprovalRequest(
        tenant_id=session.tenant_id,
        agent_id=session.agent_id,
        action_type="direct_access",
        title="t",
        status="approved",
        payload={},
    )
    db.add(approval)
    await db.flush()
    db.add(
        m.DirectAccessGrant(
            tenant_id=session.tenant_id,
            chat_session_id=session.id,
            member_id=session.member_id,
            tool_key=tool_key,
            approval_id=approval.id,
        )
    )


async def _gate_says(
    office: Office, member: uuid.UUID, agent: m.Agent, conn: m.McpConnection, call: dict[str, Any]
) -> bool:
    """What a gate answers in a stored chat turn the member wrote."""
    async with office.world.app_session(office.tenant) as db:
        person = await db.get_one(m.OrgMember, member)
        session = m.ChatSession(tenant_id=office.tenant, agent_id=agent.id, member_id=member)
        db.add(session)
        await db.flush()
        run = m.AgentRun(
            tenant_id=office.tenant,
            agent_id=agent.id,
            state="running",
            source="chat",
            context={
                "chat_session_id": str(session.id),
                "door": "web",
                "originating_operator": person.subject,
                "for_member": str(member),
                "on_behalf_of": str(member),
            },
        )
        db.add(run)
        if agent.is_tenant_assistant:
            await _let_him(db, session, conn.name)
        await db.flush()
        check = await check_data(
            db,
            run=run,
            agent=await db.get_one(m.Agent, agent.id),
            conn=await db.get_one(m.McpConnection, conn.id),
            tool="search_records",
            arguments=call,
        )
        return check.refusal is None and check.may_answer


@pytest.mark.parametrize("shared", [False, True])
async def test_the_view_agrees_with_the_gates_in_every_cell(office: Office, shared: bool) -> None:
    w = office.world
    anna = await w.person("anna@acme.test", office.sales, last_token_role="member")
    ben = await w.person("ben@acme.test", office.sales, last_token_role="member")
    cara = await w.person("cara@acme.test", office.sales, office.support, last_token_role="member")
    own = await credential_row(w.app_session, office.tenant, owner=anna, name="Anna")
    await w.release(office.support, "odoo", {"contacts", "support"})
    await w.release(office.support, "billing", {"all"})
    plain = await office.agent("plain")
    some = await office.agent("some")
    await w.release_agent(some, "odoo", {"accounting"}, office.sales)
    everything = await office.agent("everything")
    await w.release_agent(everything, "odoo", {"all"}, office.sales)
    await w.release_agent(everything, "billing", {"all"}, office.support)
    reviewed = await office.agent("reviewed", data_rights_review_until=in_days(5))
    over = await office.agent("over", data_rights_review_until=in_days(-1))
    fixed = await office.agent("fixed", data_rights_review_until=in_days(5))
    await office.access(fixed, mode="fixed", credential_id=own)
    each_their_own = await office.agent("each", data_rights_review_until=in_days(5))
    await office.access(each_their_own, mode="user")
    outside = await office.agent("outside")
    await w.release_agent(outside, "odoo", {"all"}, None)
    if shared:
        for name in ("odoo", "billing"):
            await w.system(custom(office.tenant, name))
    oscar = await office.oscar()
    agents = [plain, some, everything, reviewed, over, fixed, each_their_own, outside, oscar]
    names = [
        *("plain", "some", "everything", "reviewed", "over", "fixed", "each", "outside"),
        "Assistant",
    ]

    cells: dict[str, int] = {"yes": 0, "no": 0}
    reasons: set[tuple[str, str, str]] = set()
    for who, member in (("anna", anna), ("ben", ben), ("cara", cara)):
        systems = await office.reach(member)
        assert systems["odoo"]["ownLogin"] is (member == anna)
        for conn in (office.odoo, office.billing):
            calls = CALLS if conn is office.odoo else {"all": {"q": "x"}}
            shown = {a["name"]: a for a in systems[conn.name]["agents"]}
            for name, agent in zip(names, agents, strict=True):
                found = shown.get(name)
                areas = {a["area"] for a in found["areas"]} if found else set()
                reasons |= {(who, name, a["reason"]) for a in (found or {"areas": []})["areas"]}
                for area, call in calls.items():
                    truth = await _gate_says(office, member, agent, conn, call)
                    cells["yes" if truth else "no"] += 1
                    assert (area in areas) is truth, (who, conn.name, name, area)
                if conn is office.odoo:
                    truth = await _gate_says(office, member, agent, conn, UNLISTED)
                    assert bool(found and found["everythingReason"]) is truth, (who, name)
    assert min(cells.values()) > 20
    # Each ground is among the cells.
    assert {
        ("anna", "plain", "own_login"),
        ("anna", "fixed", "own_login"),
        ("anna", "Assistant", "own_login"),
        ("ben", "fixed", "review"),
        ("ben", "reviewed", "review"),
    } <= reasons
    released = {
        ("ben", "some", "agent_released"),
        ("ben", "everything", "agent_released"),
        ("cara", "plain", "released"),
        ("cara", "Assistant", "released"),
    }
    assert (released & reasons) == (set() if shared else released)


async def test_each_reason_is_told_and_what_goes_further_is_marked(office: Office) -> None:
    w = office.world
    ben = await w.person("ben@acme.test", office.sales)
    await w.release(office.sales, "odoo", {"sales"})
    await office.agent("plain")
    some = await office.agent("some")
    await w.release_agent(some, "odoo", {"accounting"}, office.sales)
    await office.agent("reviewed", data_rights_review_until=in_days(5))
    system = (await office.reach(ben))["odoo"]
    assert {a["area"]: a["departments"] for a in system["areas"]} == {
        **{area: [] for area in ALL_ODOO},
        "sales": [{"id": str(office.sales), "name": "Sales"}],
    }
    assert _agents(system) == {
        "plain": {"sales": "released"},
        "some": {"sales": "released", "accounting": "agent_released"},
        "reviewed": {**dict.fromkeys(ALL_ODOO, "review"), "sales": "released"},
    }
    assert {a["name"]: (a["further"], a["everythingReason"]) for a in system["agents"]} == {
        "plain": (False, None),
        "some": (True, None),
        "reviewed": (True, "review"),
    }


async def test_an_agent_without_the_system_or_a_login_for_it_reaches_nothing(
    office: Office,
) -> None:
    w = office.world
    ben = await w.person("ben@acme.test", office.sales)
    await w.release(office.sales, "odoo", {"sales"})
    off = {"tools": {"odoo": {"enabled": False}}}
    await office.agent("without", narrowing=off, data_rights_review_until=in_days(5))
    await office.agent("not hired", data_rights_review_until=in_days(5))
    async with w.app_session(office.tenant) as db:
        row = await db.scalar(select(m.Agent).where(m.Agent.name == "not hired"))
        assert row is not None
        row.status = "pending_approval"
    plain = await office.agent("plain")
    assert set(_agents((await office.reach(ben))["odoo"])) == {"plain"}
    async with w.app_session(office.tenant) as db:
        await db.delete(await db.get_one(m.Credential, office.login))
    system = (await office.reach(ben))["odoo"]
    assert system["agents"] == [] and system["ownLogin"] is False
    assert not await _gate_says(office, ben, plain, office.odoo, CALLS["sales"])


async def test_a_server_of_another_department_is_not_reached(office: Office) -> None:
    ben = await office.world.person("ben@acme.test", office.sales, office.support)
    await office.agent("in sales", data_rights_review_until=in_days(5))
    await office.agent("in support", office.support, data_rights_review_until=in_days(5))
    assert set(_agents((await office.reach(ben))["billing"])) == {"in sales"}


async def test_only_agents_the_member_can_open_are_listed(office: Office) -> None:
    w = office.world
    here = await office.agent("here", data_rights_review_until=in_days(5))
    there = await office.agent("there", office.support, data_rights_review_until=in_days(5))
    seated = await w.person("ben@acme.test", office.sales)
    everywhere = await w.person("olga@acme.test", last_token_role="operator")
    nowhere = await w.person("nina@acme.test", last_token_role="member")
    for member in (seated, everywhere, nowhere):
        listed = set(_agents((await office.reach(member))["odoo"]))
        async with w.app_session(office.tenant) as db:
            row = await db.get_one(m.OrgMember, member)
            can = {
                name
                for name, agent in (("here", here), ("there", there))
                if await member_can_reach_agent(
                    db, member=row, agent_id=agent.id, token_role=row.last_token_role
                )
            }
            assert {a.name for a in await askable_agents(db, row, for_themselves=False)} == can
        assert listed == can


async def test_oscar_is_listed_like_an_agent_where_his_rule_lets_him(office: Office) -> None:
    w = office.world
    oscar = await office.oscar()
    ben = await w.person("ben@acme.test", office.sales, last_token_role="member")
    cut_off = await w.person("cara@acme.test", office.sales)
    await w.release(office.sales, "odoo", {"sales"})
    [entry] = (await office.reach(ben))["odoo"]["agents"]
    assert (entry["id"], entry["isAssistant"]) == (str(oscar.id), True)
    assert entry["areas"] == [{"area": "sales", "reason": "released"}]
    # Nobody who may not use Oscar reaches anything through him.
    assert (await office.reach(cut_off))["odoo"]["agents"] == []
    # He reaches a system only where a department of the person uses it.
    await w.change(m.Department, office.sales, frame={})
    assert (await office.reach(ben))["odoo"]["agents"] == []


async def test_nothing_private_and_no_content_is_in_any_answer(office: Office) -> None:
    w = office.world
    oscar = await office.oscar()
    bea = await w.person("bea@acme.test", office.sales, last_token_role="operator")
    mine = await w.personal(bea)
    async with w.app_session(office.tenant) as db:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=office.tenant,
                member_id=bea,
                department_id=mine,
                seat_role="dept_viewer",
            )
        )
        await db.flush()
    await w.change(m.Department, mine, name=SECRET, frame={**FRAME, "closed": True})
    private = await office.agent(SECRET, mine, data_rights_review_until=in_days(5))
    await w.release_agent(private, "odoo", {"all"}, office.sales)
    nora = await office.agent(
        "Nora", mission=SECRET, role_title=SECRET, data_rights_review_until=in_days(5)
    )
    await w.release_agent(nora, "odoo", {"all"}, office.sales)
    async with w.app_session(office.tenant) as db:
        for agent in (oscar, nora):
            task = m.Task(
                tenant_id=office.tenant,
                department_id=office.sales,
                assigned_agent_id=agent.id,
                title=SECRET,
                state="done",
            )
            chat = m.ChatSession(
                tenant_id=office.tenant, agent_id=agent.id, member_id=bea, title=SECRET
            )
            db.add_all([task, chat])
            await db.flush()
            db.add(
                m.ChatMessage(
                    tenant_id=office.tenant, session_id=chat.id, role="user", content=SECRET
                )
            )
            db.add(
                m.AgentRun(
                    tenant_id=office.tenant,
                    agent_id=agent.id,
                    task_id=task.id,
                    state="done",
                    source="chat",
                    context={"output": SECRET, "chat_session_id": str(chat.id)},
                )
            )
    async with api() as client:
        for path in (
            f"/departments/{office.sales}",
            f"/members/{bea}",
            "/review",
            "/systems/odoo/releases",
        ):
            r = await office.ask(client, "GET", path)
            assert r.status_code == 200
            assert SECRET not in r.text and str(private.id) not in r.text
            assert str(mine) not in r.text and str(office.login) not in r.text
    # Bea herself, when she is an administrator, sees her own agent.
    own = await office.reach(bea, who="bea@acme.test")
    assert SECRET in _agents(own["odoo"])


# ------------------------------------------------------------------ the review


async def test_the_review_lists_agents_that_reach_data_on_somebody_elses_login(
    office: Office,
) -> None:
    w = office.world
    until = in_days(5)
    anna = await w.person("anna@acme.test", office.sales)
    await w.person("ben@acme.test", office.support, last_token_role="operator")
    await w.person("cara@acme.test", office.support)
    archived = await w.team("Old", deleted_at=in_days(-1))
    own = await credential_row(w.app_session, office.tenant, owner=anna, name="Anna")
    only_odoo = {"tools": {"billing": {"enabled": False}}}
    nora = await office.agent("Nora", data_rights_review_until=until, narrowing=only_odoo)
    for team in (office.support, archived):
        await w.release_agent(nora, "odoo", {"sales"}, team)
    fixed = await office.agent("fixed", data_rights_review_until=in_days(6), narrowing=only_odoo)
    await office.access(fixed, mode="fixed", credential_id=own)
    theirs = await office.agent("theirs", data_rights_review_until=until, narrowing=only_odoo)
    await office.access(theirs, mode="user")
    nothing = {"tools": {"billing": {"enabled": False}, "odoo": {"enabled": False}}}
    await office.agent("nothing", data_rights_review_until=until, narrowing=nothing)
    await office.agent("new")
    await office.agent("over", data_rights_review_until=in_days(-1))
    await office.agent("gone", data_rights_review_until=until, deleted_at=in_days(-1))
    oscar = await office.oscar()
    await w.change(m.Agent, oscar.id, data_rights_review_until=until)

    found = await office.get("/review")
    assert [a["name"] for a in found] == ["Nora", "fixed"]
    first = found[0]
    assert dt.datetime.fromisoformat(first["reviewUntil"]) == until
    assert first["department"] == {"id": str(office.sales), "name": "Sales"}
    # Of Support only Ben, who may open every agent; not Cara.
    assert first["departments"] == [
        {"id": str(office.sales), "name": "Sales", "canAsk": 1, "members": 1},
        {"id": str(office.support), "name": "Support", "canAsk": 1, "members": 2},
    ]
    assert first["systems"] == [
        {
            "toolKey": "odoo",
            "label": "Odoo",
            "nameShared": False,
            "areas": ["contacts", "sales", "accounting", "support", "projects"],
            "release": {
                "areas": ["sales"],
                "departmentIds": [str(office.support)],
                "conversations": False,
            },
        }
    ]


async def test_a_release_leaves_the_review_running_and_enforcing_ends_it_once(
    office: Office,
) -> None:
    admin = await office.world.person(ADMIN)
    ben = await office.world.person("ben@acme.test", office.sales)
    until = in_days(5)
    nora = await office.agent("Nora", data_rights_review_until=until)
    body = {"areas": ["sales"], "departmentIds": [str(office.sales)], "conversations": True}
    async with api() as client:
        r = await office.ask(client, "PUT", f"/agents/{nora.id}/odoo", json=body)
        assert r.status_code == 204
        assert len((await office.ask(client, "GET", "/review")).json()) == 1
        assert len(_agents((await office.reach(ben))["odoo"])["Nora"]) == 5
        for _ in range(2):
            r = await office.ask(client, "POST", f"/agents/{nora.id}/enforce")
            assert r.status_code == 204
        assert (await office.ask(client, "GET", "/review")).json() == []
    assert _agents((await office.reach(ben))["odoo"]) == {"Nora": {"sales": "agent_released"}}
    events = await office.events()
    assert [(action, actor) for action, actor, _ in events] == [
        ("data_rights.agent_changed", admin),
        ("data_rights.review_ended", admin),
    ]
    assert events[1][2] == {"agent_id": str(nora.id), "review_until": until.isoformat()}


async def test_enforcing_an_agent_without_a_running_review_changes_nothing(
    office: Office,
) -> None:
    past = in_days(-1)
    over = await office.agent("over", data_rights_review_until=past)
    new = await office.agent("new")
    async with api() as client:
        for agent in (over, new):
            r = await office.ask(client, "POST", f"/agents/{agent.id}/enforce")
            assert r.status_code == 204
        oscar = await office.oscar()
        r = await office.ask(client, "POST", f"/agents/{oscar.id}/enforce")
        assert r.status_code == 404  # he never had one
    assert await office.events() == []
    async with office.world.app_session(office.tenant) as db:
        assert (await db.get_one(m.Agent, over.id)).data_rights_review_until == past


async def test_who_holds_a_release_for_a_system(office: Office) -> None:
    w = office.world
    archived = await w.team("Old", deleted_at=in_days(-1))
    nora = await office.agent("Nora")
    gone = await office.agent("Gone", deleted_at=in_days(-1))
    left = await office.agent("Left")
    await w.release(office.sales, "odoo", {"sales", "contacts"})
    await w.release(archived, "odoo", {"sales"})
    await w.release(office.support, "billing", {"all"})
    for team in (office.support, archived, None):
        await w.release_agent(nora, "odoo", {"all"}, team)
    await w.release_agent(gone, "odoo", {"all"}, office.sales)
    await w.release_agent(left, "odoo", {"all"}, archived)
    assert await office.get("/systems/odoo/releases") == {
        "toolKey": "odoo",
        "label": "Odoo",
        "nameShared": False,
        "departments": [{"id": str(office.sales), "name": "Sales", "areas": ["contacts", "sales"]}],
        "agents": [
            {
                "id": str(nora.id),
                "name": "Nora",
                "areas": ["all"],
                "departments": [{"id": str(office.support), "name": "Support"}],
                "conversations": True,
            }
        ],
    }


async def test_a_name_with_a_slash_can_be_saved(office: Office) -> None:
    await office.world.system(custom(office.tenant, "erp/live"))
    path = f"/departments/{office.sales}/erp%2Flive"
    assert (await office.call("PUT", path, json={"areas": ["all"]})).status_code == 204
    found = await office.get("/systems/erp%2Flive/releases")
    assert [d["name"] for d in found["departments"]] == ["Sales"]


# ------------------------------------------------------------- the notifications


@pytest.fixture
async def delivered(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    async def _deliver(**kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(delivery, "deliver", _deliver)
    yield calls
    await _drain()


async def _drain() -> None:
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks), return_exceptions=True)


async def _upkeep(office: Office, now: dt.datetime | None = None) -> None:
    async with office.world.app_session(office.tenant) as db:
        await on_agents_wait_for_a_decision(db, tenant_id=office.tenant, now=now)
    await _drain()


async def _notices(office: Office) -> list[m.MemberNotification]:
    async with office.world.app_session(office.tenant) as db:
        return list(
            await db.scalars(select(m.MemberNotification).order_by(m.MemberNotification.member_id))
        )


@pytest.fixture
async def waiting(office: Office) -> tuple[Office, uuid.UUID, dt.datetime]:
    """Two agents wait for a decision; one member administers."""
    async with office.world.app_session(office.tenant) as db:
        db.add(
            m.Organization(
                id=office.tenant,
                slug=str(office.tenant),
                name="Acme",
                timezone="Pacific/Kiritimati",
            )
        )
    admin = await office.world.person(ADMIN, last_token_role="org_admin")
    await office.world.person("ben@acme.test", office.sales, last_token_role="operator")
    await office.world.person("nobody@acme.test")
    until = dt.datetime(2099, 1, 14, 12, tzinfo=dt.UTC)
    await office.agent("Nora", data_rights_review_until=until)
    await office.agent("Paul", data_rights_review_until=until + dt.timedelta(days=1))
    return office, admin, until


async def test_administrators_are_told_once_and_reminded_once(
    waiting: tuple[Office, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, admin, until = waiting
    for days in (14, 13, 3.1):
        await _upkeep(office, until - dt.timedelta(days=days))
    [told] = await _notices(office)
    assert (told.member_id, told.kind, told.link) == (admin, "data_rights.review", "/governance")
    # The day where the organisation is, 14 hours ahead of UTC.
    assert told.body == {
        "en": "2 agents need a decision on who may ask them, by 15 January 2099.",
        "de": "2 Agents brauchen bis 15.01.2099 eine Entscheidung, wer sie fragen darf.",
    }
    assert len(delivered) == 1
    await office.world.change(
        m.Agent, (await office.get("/review"))[1]["id"], data_rights_review_until=None
    )
    for days in (3, 2, 1):
        await _upkeep(office, until - dt.timedelta(days=days))
    assert len(delivered) == 2
    assert delivered[1]["member_ids"] == [admin]
    assert delivered[1]["title"][0].startswith("Reminder")
    assert delivered[1]["body"][0].startswith("1 agent still needs a decision")


async def test_late_administrators_are_only_reminded(
    waiting: tuple[Office, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, _, until = waiting
    for days in (2, 1):
        await _upkeep(office, until - dt.timedelta(days=days))
    assert [call["title"][0] for call in delivered] == ["Reminder: agents need a decision"]


async def test_two_workers_at_once_tell_once(
    waiting: tuple[Office, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, _, until = waiting
    await asyncio.gather(*(_upkeep(office, until - dt.timedelta(days=9)) for _ in range(4)))
    assert len(delivered) == 1


async def test_nobody_is_told_while_nothing_waits(
    waiting: tuple[Office, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, _, until = waiting
    async with office.world.app_session(office.tenant) as db:
        for name in ("Nora", "Paul"):
            agent = await db.scalar(select(m.Agent).where(m.Agent.name == name))
            assert agent is not None
            agent.narrowing = {"tools": {k: {"enabled": False} for k in ("odoo", "billing")}}
    await _upkeep(office, until - dt.timedelta(days=9))
    await _upkeep(office, until - dt.timedelta(days=2))
    assert delivered == [] and await _notices(office) == []
    # Nothing is noted as told either: an agent may get a system later.
    async with office.world.app_session(office.tenant) as db:
        organization = await db.get_one(m.Organization, office.tenant)
        assert organization.data_rights_review_told_at is None
        assert organization.data_rights_review_reminded_at is None


async def test_a_notice_that_failed_is_sent_the_next_time(
    waiting: tuple[Office, uuid.UUID, dt.datetime],
    delivered: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    office, _, until = waiting

    async def _fails(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("no")

    with monkeypatch.context() as patched:
        patched.setattr(events, "notify", _fails)
        await _upkeep(office, until - dt.timedelta(days=9))
    assert delivered == []
    await _upkeep(office, until - dt.timedelta(days=8))
    assert len(delivered) == 1


async def test_the_upkeep_visits_every_organisation_once_a_day(
    waiting: tuple[Office, uuid.UUID, dt.datetime],
    delivered: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    office, _, _ = waiting
    held: dict[str, str] = {}

    class _Redis:
        async def set(self, key: str, value: str, *, nx: bool, ex: int) -> bool:
            assert nx and ex == 24 * 3600
            return held.setdefault(key, value) is value

        async def aclose(self) -> None:
            return None

    visited: list[uuid.UUID] = []

    async def _tenants() -> list[uuid.UUID]:
        visited.append(office.tenant)
        return [uuid.uuid4(), office.tenant]

    monkeypatch.setattr("oc8.triggers.scheduler.list_active_tenant_ids", _tenants)
    monkeypatch.setattr("oc8.runtime.job_record.redis_client", _Redis)
    await tell_all_administrators()
    await tell_all_administrators()
    await _drain()
    assert len(visited) == 1
    assert len(delivered) == 1
    assert "tell_all_administrators" in inspect.getsource(housekeeping.run_worker_housekeeping)


# ------------------------------------------------------------------- its size


async def test_the_reach_of_a_member_with_fifty_agents_stays_small(
    office: Office, capsys: pytest.CaptureFixture[str]
) -> None:
    """D12. The number is a guard against one decision per area, not a goal."""
    import time

    w = office.world
    shipped = {
        "github_mcp": "github_pat",
        "gitea_mcp": "gitea_login",
        "jira_mcp": "jira_login",
        "hubspot_mcp": "hubspot_login",
    }
    keys = ["odoo"]
    for capa, kind in shipped.items():
        await enable_plugin_row(w.app_session, office.tenant, capa)
        conn = odoo(office.tenant, capa)
        conn.connected = True
        keys.append((await w.system(conn)).name)
        await credential_row(
            w.app_session, office.tenant, owner=None, credential_type=kind, name=kind
        )
    frame = {"tools": dict.fromkeys(keys, OPEN)}
    for team in (office.sales, office.support):
        await w.change(m.Department, team, frame=frame)
    ben = await w.person("ben@acme.test", office.sales, office.support)
    await credential_row(w.app_session, office.tenant, owner=ben, name="Ben")
    for n in range(50):
        team = office.sales if n % 2 else office.support
        await office.agent(f"agent {n}", team, data_rights_review_until=in_days(5))
    count = 0

    def _count(*_a: Any) -> None:
        nonlocal count
        count += 1

    async with api() as client:
        await office.ask(client, "GET", f"/members/{ben}")
        engine = get_engine().sync_engine
        event.listen(engine, "before_cursor_execute", _count)
        try:
            started = time.perf_counter()
            r = await office.ask(client, "GET", f"/members/{ben}")
            took = time.perf_counter() - started
        finally:
            event.remove(engine, "before_cursor_execute", _count)
    systems = {s["toolKey"]: s for s in r.json()["systems"]}
    assert all(len(systems[key]["agents"]) == 50 for key in keys)
    with capsys.disabled():
        print(f"\nD12: {count} statements, {took:.2f} s")
    assert count < 2500
