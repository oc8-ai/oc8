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
from oc8.agent.engine import open_run_task
from oc8.chat.reach import member_can_reach_agent
from oc8.connections.access import trigger_fingerprint
from oc8.connections.confirmation import stamp_binding
from oc8.connections.tool_connection import RETIRED_KEY
from oc8.copilot.direct_access import execute_direct_access_tool
from oc8.data_rights.asker import OUTSIDE, asker_stamp
from oc8.data_rights.decide import check_data
from oc8.data_rights.reach import askable_agents
from oc8.data_rights.review import NOTICE_GATE_KEY, tell_all_administrators
from oc8.db.engine import get_engine
from oc8.events.github import parse_github_event
from oc8.events.sources import PolledEvent
from oc8.modelrouter.types import ToolCall
from oc8.models.core import DEPARTMENT_KIND_ASSISTANT
from oc8.notifications import delivery, events, service
from oc8.notifications.events import on_agents_wait_for_a_decision
from oc8.runtime import housekeeping
from oc8.triggers.scheduler import fire_trigger
from tests.conftest import AppSessionFactory
from tests.connections.helpers import (
    api,
    credential_row,
    enable_plugin_row,
    headers,
    oauth_row,
)
from tests.copilot.direct_access_helpers import DirectOffice, chat_run
from tests.data_rights.rights import ALL_ODOO, World, custom, in_days, odoo
from tests.events.polled import organisation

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
#: The state of a system for which nothing is released through an agent, as the
#: person saw it who saves another.
NOTHING: dict[str, Any] = {"areas": [], "departmentIds": [], "conversations": False}
UNSEEN = {**NOTHING, "inReview": False}
IN_REVIEW = {**NOTHING, "inReview": True}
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
    assert (
        await office.call("PUT", path, json={"areas": ["accounting"], "seen": []})
    ).status_code == 204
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
            seen = [] if path.startswith("/departments") else UNSEEN
            r = await office.ask(client, "PUT", path, json={**body, "seen": seen})
            assert (path, r.status_code, r.json()["detail"]) == (path, status, {"code": code})
        for path in (f"/departments/{foreign}", f"/departments/{mine}", f"/members/{unknown}"):
            assert (await office.ask(client, "GET", path)).status_code == 404
        assert (await office.ask(client, "GET", "/systems/sap/releases")).status_code == 404
        for agent in (unknown, private.id, foreign_agent.id, gone.id):
            assert (await office.ask(client, "POST", f"/agents/{agent}/enforce")).status_code == 404
            r = await office.ask(client, "GET", f"/agents/{agent}")
            assert (r.status_code, r.json()["detail"]) == (404, {"code": "unknown_agent"})
    assert await office.events() == []


async def test_a_name_two_systems_share_counts_no_release_and_takes_none(office: Office) -> None:
    ben = await office.world.person("ben@acme.test", office.sales)
    nora = await office.agent("Nora", data_rights_review_until=in_days(5))
    await office.world.release(office.sales, "odoo", ALL_ODOO)
    await office.world.release_agent(nora, "odoo", {"all"}, office.sales)
    second = await office.world.system(custom(office.tenant, "odoo"))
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
            seen_then = [] if path.startswith("/departments") else UNSEEN
            r = await office.ask(client, "PUT", path, json={**body, "seen": seen_then})
            assert (r.status_code, r.json()["detail"]) == (409, {"code": "name_shared"})
        # What the pages tell a person to do about it.
        r = await client.delete(
            f"/api/v1/mcp/connections/{second.id}",
            headers=headers(office.tenant, ADMIN, "org_admin"),
        )
        assert r.status_code == 204, r.text
    [_, system] = (await office.get(f"/departments/{office.sales}"))["systems"]
    assert system["nameShared"] is False


async def test_the_review_lists_the_systems_the_agents_page_lists(office: Office) -> None:
    """Also one with a release that the agent does not reach: a dialog opened
    from the review is held against the agent's page before it saves."""
    nora = await office.agent(
        "Nora",
        data_rights_review_until=in_days(5),
        narrowing={"tools": {"odoo": {"enabled": False}}},
    )
    await office.world.release_agent(nora, "odoo", {"sales"}, office.sales)
    [reviewed] = await office.get("/review")
    assert [s["toolKey"] for s in reviewed["systems"]] == ["billing", "odoo"]
    assert reviewed == await office.get(f"/agents/{nora.id}")


# ----------------------------------------------------------------- permission


async def test_without_the_permission_everything_is_refused_before_anything_is_looked_up(
    office: Office,
) -> None:
    anna = await office.world.person("anna@acme.test", office.sales)
    nora = await office.agent("Nora", data_rights_review_until=in_days(5))
    release = {"areas": [], "departmentIds": [], "conversations": False, "seen": UNSEEN}
    async with api() as client:
        for some in (office.sales, uuid.uuid4()):
            agent = nora.id if some == office.sales else some
            member = anna if some == office.sales else some
            for method, path, body in (
                ("GET", f"/departments/{some}", None),
                ("PUT", f"/departments/{some}/odoo", {"areas": [], "seen": []}),
                ("GET", f"/members/{member}", None),
                ("GET", "/review", None),
                ("GET", f"/agents/{agent}", None),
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


async def _switch_off(office: Office, capa: str) -> None:
    async with office.world.app_session(office.tenant) as db:
        row = await db.scalar(
            select(m.CapaInstallation)
            .join(m.Capa, m.Capa.id == m.CapaInstallation.capa_id)
            .where(m.Capa.name == capa)
        )
        assert row is not None
        row.status = "disabled"


async def test_a_switched_off_integration_is_reached_by_nobody(office: Office) -> None:
    w = office.world
    anna = await w.person("anna@acme.test", office.sales, last_token_role="member")
    ben = await w.person("ben@acme.test", office.sales, last_token_role="member")
    own = await credential_row(w.app_session, office.tenant, owner=anna, name="Anna")
    await w.release(office.sales, "odoo", ALL_ODOO)
    fixed = await office.agent("fixed", data_rights_review_until=in_days(5))
    await office.access(fixed, mode="fixed", credential_id=own)
    agents = [await office.agent("plain"), fixed, await office.oscar()]
    for off in (False, True):
        if off:
            await _switch_off(office, "odoo_mcp")
        for member in (anna, ben):
            systems = await office.reach(member)
            says = [
                await _gate_says(office, member, agent, office.odoo, CALLS["sales"])
                for agent in agents
            ]
            assert says == [not off] * 3
            assert ("odoo" in systems) is not off
            assert "billing" in systems
        assert [s["toolKey"] for s in (await office.get("/review"))[0]["systems"]] == (
            ["billing"] if off else ["billing", "odoo"]
        )


async def test_a_shared_name_whose_integration_is_off_shows_no_own_login(office: Office) -> None:
    anna = await office.world.person("anna@acme.test", office.sales)
    await credential_row(office.world.app_session, office.tenant, owner=anna, name="Anna")
    await office.world.system(custom(office.tenant, "odoo"))
    assert (await office.reach(anna))["odoo"]["ownLogin"] is True
    await _switch_off(office, "odoo_mcp")
    assert (await office.reach(anna))["odoo"]["ownLogin"] is False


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


async def test_all_departments_reaches_no_released_data(office: Office) -> None:
    """R138: only a seat does. The page says what the gate does."""
    w = office.world
    boss = await w.person("boss@acme.test", all_departments=True)
    seated = await w.person("seated@acme.test", office.sales, all_departments=True)
    await w.release(office.sales, "odoo", {"sales"})
    nora = await office.agent("Nora")
    await w.release_agent(nora, "odoo", {"accounting"}, office.sales)
    for member, reached in ((boss, False), (seated, True)):
        system = (await office.reach(member))["odoo"]
        listed = {a["area"] for a in system["areas"] if a["departments"]}
        assert listed == ({"sales"} if reached else set())
        assert set(_agents(system).get("Nora", {})) == (
            {"sales", "accounting"} if reached else set()
        )
        for area in ("sales", "accounting"):
            assert await _gate_says(office, member, nora, office.odoo, CALLS[area]) is reached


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


async def _oscar_offers(office: Office, member: uuid.UUID, oscar: m.Agent) -> bool:
    """Whether Oscar can offer the person Odoo in a chat of theirs."""
    async with office.world.app_session(office.tenant) as db:
        person = await db.get_one(m.OrgMember, member)
        agent = await db.get_one(m.Agent, oscar.id)
        task = await open_run_task(db, agent=agent, task_text="chat", tenant_id=office.tenant)
        session = m.ChatSession(tenant_id=office.tenant, agent_id=oscar.id, member_id=member)
        db.add(session)
        await db.flush()
        run = await chat_run(
            db,
            DirectOffice(
                tenant=office.tenant,
                copilot_id=oscar.id,
                department_id=office.sales,
                member_id=member,
                subject=person.subject,
                session_id=session.id,
                task_id=task.id,
                connection_id=office.odoo.id,
            ),
        )
        outcome = await execute_direct_access_tool(
            db,
            tenant_id=office.tenant,
            agent=agent,
            task=task,
            tc=ToolCall(
                id="c",
                name="offer_direct_access",
                arguments={"connection": "odoo", "purpose": "look it up"},
            ),
            run_id=run.id,
        )
        assert outcome is not None
        return outcome.suspend == "waiting_for_approval"


async def test_oscar_is_shown_only_where_he_is_left_a_tool_that_reads(office: Office) -> None:
    w = office.world
    oscar = await office.oscar()
    ben = await w.person("ben@acme.test", office.sales, last_token_role="member")
    await w.release(office.sales, "odoo", ALL_ODOO)
    scopes = office.odoo.scopes
    assert isinstance(scopes, dict)
    seen = []
    for only in (None, [scopes["read"][0]], [scopes["modify"][0]]):
        await w.change(
            m.Department, office.sales, frame={"tools": {"odoo": {**OPEN, "only": only}}}
        )
        shown = "Assistant" in _agents((await office.reach(ben))["odoo"])
        assert shown is await _oscar_offers(office, ben, oscar), only
        seen.append(shown)
    assert seen == [True, True, False]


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
        r = await office.ask(
            client, "PUT", f"/agents/{nora.id}/odoo", json={**body, "seen": IN_REVIEW}
        )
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


async def _stored(office: Office) -> tuple[set[Any], set[Any]]:
    async with office.world.app_session(office.tenant) as db:
        areas = await db.execute(select(m.DataAreaRelease.area))
        agents = await db.execute(select(m.AgentDataRelease.area, m.AgentDataRelease.department_id))
        return set(areas.scalars()), {tuple(row) for row in agents}


@pytest.mark.parametrize("stored", [set(), {"sales"}, {"sales", "contacts"}])
async def test_a_department_is_not_saved_over_what_the_person_did_not_see(
    office: Office, stored: set[str]
) -> None:
    """Somebody withdrew an area, or added one, since the page was read."""
    if stored:
        await office.world.release(office.sales, "odoo", stored)
    body = {"areas": ["contacts", "support"], "seen": ["contacts"]}
    r = await office.call("PUT", f"/departments/{office.sales}/odoo", json=body)
    assert (r.status_code, r.json()["detail"]) == (409, {"code": "changed"})
    assert (await _stored(office))[0] == stored
    assert await office.events() == []


async def test_an_area_no_page_shows_blocks_no_save(office: Office) -> None:
    """The system declared it once. The person could not see it."""
    await office.world.release(office.sales, "odoo", {"sales", "gone"})
    body = {"areas": ["contacts"], "seen": ["sales"]}
    r = await office.call("PUT", f"/departments/{office.sales}/odoo", json=body)
    assert r.status_code == 204, r.text
    assert (await _stored(office))[0] == {"contacts"}


async def test_an_agent_is_not_saved_over_what_the_person_did_not_see(office: Office) -> None:
    w = office.world
    archived = await w.team("Old", deleted_at=in_days(-1))
    nora = await office.agent("Nora", data_rights_review_until=in_days(5))
    for team in (office.sales, archived):
        await w.release_agent(nora, "odoo", {"sales"}, team)
    path = f"/agents/{nora.id}/odoo"
    shown = {"areas": ["sales"], "departmentIds": [str(office.sales)], "conversations": False}
    wider = {**shown, "areas": ["contacts", "sales"]}
    before = await _stored(office)
    async with api() as client:
        for seen in (
            NOTHING,
            wider,
            {**shown, "departmentIds": [str(office.support)]},
            {**shown, "conversations": True},
        ):
            r = await office.ask(
                client, "PUT", path, json={**wider, "seen": {**seen, "inReview": True}}
            )
            assert (r.status_code, r.json()["detail"]) == (409, {"code": "changed"}), seen
        assert await _stored(office) == before
        # The archived department is on no page, so it is no difference.
        r = await office.ask(
            client, "PUT", path, json={**wider, "seen": {**shown, "inReview": True}}
        )
        assert r.status_code == 204, r.text
        # Another administrator blocks the agent while the dialog is open.
        assert (await office.ask(client, "POST", f"/agents/{nora.id}/enforce")).status_code == 204
        after = await _stored(office)
        r = await office.ask(
            client, "PUT", path, json={**NOTHING, "seen": {**wider, "inReview": True}}
        )
        assert (r.status_code, r.json()["detail"]) == (409, {"code": "review_ended"})
        assert await _stored(office) == after
        r = await office.ask(
            client, "PUT", path, json={**NOTHING, "seen": {**wider, "inReview": False}}
        )
        assert r.status_code == 204, r.text


async def test_of_two_saves_at_once_one_is_refused(office: Office) -> None:
    nora = await office.agent("Nora")
    team = {"departmentIds": [str(office.sales)], "conversations": False, "seen": UNSEEN}
    async with api() as client:
        for path, bodies in (
            (f"/departments/{office.sales}/odoo", [{"areas": [a], "seen": []} for a in CALLS]),
            (f"/agents/{nora.id}/odoo", [{"areas": [a], **team} for a in CALLS]),
        ):
            answers = await asyncio.gather(
                *(office.ask(client, "PUT", path, json=body) for body in bodies)
            )
            assert sorted(r.status_code for r in answers) == [204, 409, 409, 409, 409]


async def test_one_agents_releases_are_shown_at_any_time(office: Office) -> None:
    w = office.world
    until = in_days(5)
    narrowed = {"narrowing": ONLY_ODOO}
    waiting = await office.agent("waiting", data_rights_review_until=until, **narrowed)
    over = await office.agent("over", data_rights_review_until=in_days(-1), **narrowed)
    for agent in (waiting, over):
        await w.release_agent(agent, "odoo", {"sales"}, office.support)
        await w.release_agent(agent, "odoo", {"sales"}, None)
    found = await office.get(f"/agents/{over.id}")
    assert (found["name"], found["reviewUntil"]) == ("over", None)
    [system] = found["systems"]
    assert system == {
        "toolKey": "odoo",
        "label": "Odoo",
        "nameShared": False,
        "areas": ["contacts", "sales", "accounting", "support", "projects"],
        "release": {
            "areas": ["sales"],
            "departmentIds": [str(office.support)],
            "conversations": True,
        },
    }
    # In the review it is what the list says.
    [listed] = await office.get("/review")
    assert await office.get(f"/agents/{waiting.id}") == listed
    # A system it no longer reaches is shown while something is released.
    nothing = {"tools": {"billing": {"enabled": False}, "odoo": {"enabled": False}}}
    await w.change(m.Agent, over.id, narrowing=nothing)
    assert (await office.get(f"/agents/{over.id}"))["systems"] == [system]
    none = await office.agent("none", narrowing=nothing)
    assert (await office.get(f"/agents/{none.id}"))["systems"] == []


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
        "lostOnDelete": None,
        "targetMayChange": False,
    }


async def test_a_name_with_a_slash_can_be_saved(office: Office) -> None:
    await office.world.system(custom(office.tenant, "erp/live"))
    path = f"/departments/{office.sales}/erp%2Flive"
    assert (await office.call("PUT", path, json={"areas": ["all"], "seen": []})).status_code == 204
    found = await office.get("/systems/erp%2Flive/releases")
    assert [d["name"] for d in found["departments"]] == ["Sales"]


# ------------------------------------------- triggers that bring in messages


MAIL = ("mailbox", "mail.received")
RECORD = ("mailbox", "record.changed")


@pytest.fixture
def _queue(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Queue:
        async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
            return None

    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", _Queue)


async def _mailbox(office: Office) -> None:
    """A capa whose mails are messages people wrote; its records are not."""
    async with office.world.app_session(office.tenant) as db:
        capa = m.Capa(tenant_id=office.tenant, name="mailbox", type="tool_pack")
        db.add(capa)
        await db.flush()
        version = m.CapaVersion(
            tenant_id=office.tenant,
            capa_id=capa.id,
            semver="1.0.0",
            artifact_hash=b"",
            manifest={
                "name": "mailbox",
                "version": "1.0.0",
                "type": "tool_pack",
                "triggers": [
                    {"type": MAIL[1], "polled": True, "person_message": True},
                    {"type": RECORD[1], "polled": True},
                ],
            },
        )
        db.add(version)
        await db.flush()
        db.add(
            m.CapaInstallation(
                tenant_id=office.tenant,
                capa_id=capa.id,
                version_id=version.id,
                status="enabled",
            )
        )


async def _trigger(
    office: Office, agent: m.Agent, creator: uuid.UUID, *, confirmed: bool = True, **fields: Any
) -> uuid.UUID:
    """A trigger as its creator saved it: hiring an agent for oneself makes
    an event trigger exactly so (`acts_for_creator`)."""
    if fields["kind"] == "webhook":
        fields["webhook_token"] = uuid.uuid4().hex
    async with office.world.app_session(office.tenant) as db:
        row = m.Trigger(
            tenant_id=office.tenant,
            agent_id=agent.id,
            task_text="answer it",
            created_by_member_id=creator,
            **{"acts_for_creator": True, **fields},
        )
        db.add(row)
        await db.flush()
        if confirmed:
            row.access_fingerprint = await trigger_fingerprint(db, row)
        return row.id


def _event(source: str, kind: str) -> dict[str, Any]:
    return {"kind": "event", "event_source": source, "event_type": kind}


async def _fired_gate_says(
    office: Office, trigger_id: uuid.UUID, conn: m.McpConnection, call: dict[str, Any]
) -> bool:
    """What a gate answers in the run the trigger starts when it fires."""
    async with office.world.app_session(office.tenant) as db:
        trigger = await db.get_one(m.Trigger, trigger_id)
        how: dict[str, Any] = {}
        if trigger.event_source == "github":
            _, name, *action = str(trigger.event_type).split(".")
            fired = parse_github_event({"X-GitHub-Event": name}, {"action": "".join(action)})
            assert fired.type == trigger.event_type
            how["cause"] = fired.cause
        elif trigger.kind == "event":
            how["event"] = PolledEvent(uuid.uuid4().hex, {}, "hi")
        else:
            how["payload"] = {"text": "hi"}
        assert await fire_trigger(
            db, trigger, tenant_id=office.tenant, idempotency_key=uuid.uuid4().hex, **how
        )
    async with office.world.app_session(office.tenant) as db:
        run = await db.scalar(
            select(m.AgentRun)
            .where(m.AgentRun.context["trigger_id"].astext == str(trigger_id))
            .order_by(m.AgentRun.created_at.desc())
            .limit(1)
        )
        assert run is not None
        check = await check_data(
            db,
            run=run,
            agent=await db.get_one(m.Agent, run.agent_id),
            conn=await db.get_one(m.McpConnection, conn.id),
            tool="search_records",
            arguments=call,
        )
        return check.refusal is None and check.may_answer


ONLY_ODOO = {"tools": {"billing": {"enabled": False}}}


@pytest.mark.usefixtures("_queue")
async def test_the_review_lists_whoever_stops_answering_when_it_ends(office: Office) -> None:
    """Each agent has only the person's own login and one trigger. It waits for
    a decision exactly when the trigger's runs work now and not afterwards."""
    w = office.world
    await organisation(w.app_session, office.tenant)
    await _mailbox(office)
    anna = await w.person("anna@acme.test", office.sales)
    ben = await w.person("ben@acme.test", office.sales)
    await credential_row(w.app_session, office.tenant, owner=anna, name="Anna")
    message = {"kind": "webhook", "carries_messages": True}
    triggers: dict[str, tuple[uuid.UUID, dict[str, Any]]] = {
        "a hired agent's mails": (anna, _event(*MAIL)),
        "a webhook with messages": (anna, message),
        "an issue somebody wrote": (anna, _event("github", "github.issues.opened")),
        "an event nobody can place": (anna, _event("github", "github.mystery")),
        "a record that changed": (anna, _event(*RECORD)),
        "a push": (anna, _event("github", "github.push")),
        "a webhook without messages": (anna, {"kind": "webhook"}),
        "a schedule": (anna, {"kind": "cron", "cron_expression": "0 8 * * *"}),
        "not for the creator": (anna, {**message, "acts_for_creator": False}),
        "never confirmed": (anna, {**message, "confirmed": False}),
        "a creator without a login": (ben, message),
    }
    until = in_days(5)
    waits = {}
    for name, (creator, fields) in triggers.items():
        agent = await office.agent(name, narrowing=ONLY_ODOO, data_rights_review_until=until)
        await office.access(agent, mode="user")
        trigger = await _trigger(office, agent, creator, **fields)
        now = await _fired_gate_says(office, trigger, office.odoo, CALLS["sales"])
        await w.change(m.Agent, agent.id, data_rights_review_until=None)
        later = await _fired_gate_says(office, trigger, office.odoo, CALLS["sales"])
        await w.change(m.Agent, agent.id, data_rights_review_until=until)
        waits[name] = now and not later
    listed = {agent["name"]: agent for agent in await office.get("/review")}
    assert set(listed) == {name for name, does in waits.items() if does}
    assert set(listed) == {
        "a hired agent's mails",
        "a webhook with messages",
        "an issue somebody wrote",
        "an event nobody can place",
    }
    assert [s["toolKey"] for s in listed["a webhook with messages"]["systems"]] == ["odoo"]


@pytest.mark.usefixtures("_queue")
async def _flow(office: Office, name: str, *agents: m.Agent, **fields: Any) -> m.Flow:
    kinds = ("agent", "for_each")
    stages = [
        {"id": f"s{n}", kinds[n % 2]: {"agent_id": str(agent.id)}} for n, agent in enumerate(agents)
    ]
    async with office.world.app_session(office.tenant) as db:
        flow = m.Flow(tenant_id=office.tenant, name=name, **fields)
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=office.tenant,
            flow_id=flow.id,
            semver="1.0.0",
            spec={"id": name, "stages": stages},
            artifact_hash=b"",
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
        return flow


async def _flow_webhook(office: Office, flow: m.Flow, creator: uuid.UUID, **fields: Any) -> Any:
    async with office.world.app_session(office.tenant) as db:
        row = m.Trigger(
            tenant_id=office.tenant,
            flow_id=flow.id,
            kind="webhook",
            webhook_token=uuid.uuid4().hex,
            created_by_member_id=creator,
            **fields,
        )
        db.add(row)
        await db.flush()
        return row.id


async def test_the_review_names_the_webhooks_no_decision_reaches(office: Office) -> None:
    """What comes in there is automatic work: `judge` lets it have everything,
    whatever is released and whether or not the review runs."""
    w = office.world
    anna = await w.person("anna@acme.test", office.sales)
    nora = await office.agent("Nora", data_rights_review_until=in_days(5))
    mia = await office.agent("Mia", data_rights_review_until=in_days(6))
    form = await _trigger(office, nora, anna, kind="webhook", name="Form")
    marked = await _trigger(office, nora, anna, kind="webhook", carries_messages=True)
    await _trigger(office, nora, anna, kind="webhook", enabled=False)
    await _trigger(office, nora, anna, kind="cron", cron_expression="0 9 * * *")
    intake = await _flow(office, "intake", nora, mia)
    through_flow = await _flow_webhook(office, intake, anna)
    await _flow_webhook(office, intake, anna, carries_messages=True)
    await _flow_webhook(office, intake, anna, enabled=False)
    await _flow_webhook(office, await _flow(office, "other"), anna)
    old = await _flow(office, "old", nora, archived_at=in_days(-1))
    await _flow_webhook(office, old, anna)

    found = {agent["name"]: agent for agent in await office.get("/review")}
    flow = {"id": str(through_flow), "name": None, "flow": {"id": str(intake.id), "name": "intake"}}
    assert found["Nora"]["webhooks"] == [{"id": str(form), "name": "Form", "flow": None}, flow]
    assert found["Mia"]["webhooks"] == [flow]
    assert (await office.get(f"/agents/{nora.id}"))["webhooks"] == found["Nora"]["webhooks"]
    await w.change(m.Trigger, form, carries_messages=True)
    await w.change(m.Trigger, through_flow, carries_messages=True)
    assert [a["webhooks"] for a in await office.get("/review")] == [[], []]
    assert marked


@pytest.mark.usefixtures("_queue")
async def test_a_webhook_without_the_mark_goes_on_after_the_review(office: Office) -> None:
    """Why it has to be named: ending the review changes nothing for it."""
    anna = await office.world.person("anna@acme.test", office.sales)
    nora = await office.agent("Nora", narrowing=ONLY_ODOO, data_rights_review_until=in_days(5))
    plain = await _trigger(office, nora, anna, kind="webhook", acts_for_creator=False)
    marked = await _trigger(
        office, nora, anna, kind="webhook", acts_for_creator=False, carries_messages=True
    )
    r = await office.call("POST", f"/agents/{nora.id}/enforce")
    assert r.status_code == 204
    assert await _fired_gate_says(office, plain, office.odoo, CALLS["sales"])
    assert not await _fired_gate_says(office, marked, office.odoo, CALLS["sales"])


async def test_the_review_says_who_else_can_ask(office: Office) -> None:
    w = office.world
    anna = await w.person("anna@acme.test")
    nobody = await office.agent("nobody", office.support, data_rights_review_until=in_days(5))
    outside = await office.agent("outside", office.support, data_rights_review_until=in_days(6))
    flow = await office.agent("flow", office.support, data_rights_review_until=in_days(7))
    await _trigger(office, outside, anna, kind="webhook", carries_messages=True)
    await _flow_webhook(office, await _flow(office, "intake", flow), anna, carries_messages=True)

    def said(found: list[dict[str, Any]]) -> dict[str, Any]:
        return {a["name"]: (a["departments"], a["outside"], a["withoutDepartment"]) for a in found}

    # The administrator who looks is in no department and may open every agent.
    assert said(await office.get("/review")) == {
        "nobody": ([], False, 1),
        "outside": ([], True, 1),
        "flow": ([], True, 1),
    }
    await w.person("ben@acme.test", last_token_role="operator")
    assert {who[2] for who in said(await office.get("/review")).values()} == {2}
    assert nobody


async def test_a_switched_off_trigger_makes_no_agent_wait(office: Office) -> None:
    w = office.world
    anna = await w.person("anna@acme.test", office.sales)
    await credential_row(w.app_session, office.tenant, owner=anna, name="Anna")
    agent = await office.agent("Nora", narrowing=ONLY_ODOO, data_rights_review_until=in_days(5))
    await office.access(agent, mode="user")
    trigger = await _trigger(office, agent, anna, kind="webhook", carries_messages=True)
    assert len(await office.get("/review")) == 1
    await w.change(m.Trigger, trigger, enabled=False)
    assert await office.get("/review") == []


async def test_the_agent_a_flow_listens_through_waits_as_well(office: Office) -> None:
    """Its stage runs carry the flow's trigger; only the agent the trigger
    listens through uses the creator's login in them."""
    w = office.world
    anna = await w.person("anna@acme.test", office.sales)
    await credential_row(w.app_session, office.tenant, owner=anna, name="Anna")
    until = in_days(5)
    listens = await office.agent("listens", narrowing=ONLY_ODOO, data_rights_review_until=until)
    later = await office.agent("later", narrowing=ONLY_ODOO, data_rights_review_until=until)
    trigger = await _trigger(
        office, listens, anna, flow_id=uuid.uuid4(), **_event("github", "github.issues.opened")
    )
    says = {}
    for agent in (listens, later):
        await office.access(agent, mode="user")
    # Confirmed again: the agent's choice of a login is part of it.
    async with w.app_session(office.tenant) as db:
        row = await db.get_one(m.Trigger, trigger)
        row.access_fingerprint = await trigger_fingerprint(db, row)
    for agent in (listens, later):
        async with w.app_session(office.tenant) as db:
            run = m.AgentRun(
                tenant_id=office.tenant,
                agent_id=agent.id,
                state="running",
                source="flow",
                context={
                    "trigger_id": str(trigger),
                    "on_behalf_of": str(anna),
                    "originating_operator": "anna@acme.test",
                    **asker_stamp(OUTSIDE),
                },
            )
            db.add(run)
            await db.flush()
            check = await check_data(
                db,
                run=run,
                agent=await db.get_one(m.Agent, agent.id),
                conn=await db.get_one(m.McpConnection, office.odoo.id),
                tool="search_records",
                arguments=CALLS["sales"],
            )
            says[agent.id] = check.refusal is None and check.may_answer
    assert says == {listens.id: True, later.id: False}
    assert [agent["name"] for agent in await office.get("/review")] == ["listens"]


@pytest.mark.usefixtures("_queue")
async def test_an_agent_that_signs_in_as_its_triggers_creator_waits_too(office: Office) -> None:
    """A system one signs in to, without an app's own access: nothing is chosen
    for the agent, and its runs still use the creator's sign-in."""
    w = office.world
    await organisation(w.app_session, office.tenant)
    await enable_plugin_row(w.app_session, office.tenant, "microsoft365")
    mail = odoo(office.tenant, "microsoft365")
    mail.connected = True
    mail = await w.system(mail)
    await w.change(m.Department, office.sales, frame={"tools": {mail.name: OPEN}})
    anna = await w.person("anna@acme.test", office.sales)
    await oauth_row(w.app_session, office.tenant, owner=anna)
    agent = await office.agent("Nora", data_rights_review_until=in_days(5))
    off = {"tools": {"billing": {"enabled": False}, "odoo": {"enabled": False}}}
    await w.change(m.Agent, agent.id, narrowing=off)
    assert await office.get("/review") == []
    trigger = await _trigger(office, agent, anna, kind="webhook", carries_messages=True)
    assert await _fired_gate_says(office, trigger, mail, {"query": "x"})
    [found] = await office.get("/review")
    assert [s["toolKey"] for s in found["systems"]] == [mail.name]
    await w.change(m.Agent, agent.id, data_rights_review_until=in_days(-1))
    assert not await _fired_gate_says(office, trigger, mail, {"query": "x"})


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


async def test_administrators_are_told_of_an_agent_that_answers_on_a_creators_login(
    waiting: tuple[Office, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, admin, until = waiting
    w = office.world
    anna = await w.person("anna@acme.test", office.sales)
    await credential_row(w.app_session, office.tenant, owner=anna, name="Anna")
    async with w.app_session(office.tenant) as db:
        for agent in await db.scalars(select(m.Agent)):
            agent.data_rights_review_until = None
    hired = await office.agent("Hired", narrowing=ONLY_ODOO, data_rights_review_until=until)
    await office.access(hired, mode="user")
    await _trigger(office, hired, anna, kind="webhook", carries_messages=True)
    for days in (9, 2):
        await _upkeep(office, until - dt.timedelta(days=days))
    assert [call["member_ids"] for call in delivered] == [[admin], [admin]]
    assert all(call["body"][0].startswith("1 agent") for call in delivered)


@pytest.fixture
async def private(
    waiting: tuple[Office, uuid.UUID, dt.datetime],
) -> tuple[Office, uuid.UUID, uuid.UUID, dt.datetime]:
    """Bea's own agent, on the organisation's Odoo login, is the only one in
    review."""
    office, _, until = waiting
    w = office.world
    async with w.app_session(office.tenant) as db:
        for agent in await db.scalars(select(m.Agent)):
            agent.data_rights_review_until = None
    bea = await w.person("bea@acme.test")
    mine = await w.personal(bea)
    await w.change(m.Department, mine, frame={"closed": True, "tools": {"odoo": OPEN}})
    agent = await office.agent(SECRET, mine, data_rights_review_until=until)
    return office, bea, agent.id, until


EN = f"From 15 January 2099 your agent {SECRET} "
DE = f"Ab 15.01.2099 {{}} dein Agent {SECRET} "
OTHERS = (
    f"{EN}no longer gives other people data from Odoo.",
    f"{DE.format('gibt')}anderen Personen keine Daten mehr aus Odoo.",
)
NEEDS_LOGIN = (
    f"{EN}needs your own login for Odoo in your own chats.",
    f"{DE.format('braucht')}in deinen eigenen Chats deinen eigenen Zugang für Odoo.",
)


async def test_the_owner_alone_is_told_about_their_own_agent_once_and_reminded_once(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, bea, agent, until = private
    for days in (14, 13, 3.1):
        await _upkeep(office, until - dt.timedelta(days=days))
    [told] = await _notices(office)
    assert (told.member_id, told.kind, told.link) == (
        bea,
        "data_rights.review",
        f"/agents/{agent}",
    )
    assert (told.body["en"], told.body["de"]) == NEEDS_LOGIN
    for days in (3, 2, 1):
        await _upkeep(office, until - dt.timedelta(days=days))
    assert [call["member_ids"] for call in delivered] == [[bea], [bea]]
    assert delivered[1]["title"][0].startswith("Reminder")
    assert delivered[1]["title"][1].startswith("Erinnerung")
    # Nothing of it is an administrator's.
    assert await office.get("/review") == []


async def test_the_owner_is_told_though_the_administrators_are_done(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, bea, _, until = private
    past = until - dt.timedelta(days=10)
    await office.world.change(
        m.Organization,
        office.tenant,
        data_rights_review_told_at=past,
        data_rights_review_reminded_at=past,
    )
    await asyncio.gather(*(_upkeep(office, until - dt.timedelta(days=9)) for _ in range(4)))
    assert [call["member_ids"] for call in delivered] == [[bea]]


async def test_administrators_count_no_agent_of_somebodys_own(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, bea, _, until = private
    await office.agent("Nora", data_rights_review_until=until)
    await _upkeep(office, until - dt.timedelta(days=9))
    [to_admin] = [call for call in delivered if call["member_ids"] != [bea]]
    assert to_admin["body"][0].startswith("1 agent needs")
    assert SECRET not in str(to_admin)
    assert len(delivered) == 2


async def test_an_owner_whose_agent_uses_their_own_login_is_told_nothing(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, bea, _, until = private
    await credential_row(office.world.app_session, office.tenant, owner=bea, name="Bea")
    for days in (9, 2):
        await _upkeep(office, until - dt.timedelta(days=days))
    assert delivered == []
    async with office.world.app_session(office.tenant) as db:
        person = await db.get_one(m.OrgMember, bea)
        assert person.data_rights_review_told_at is None
        assert person.data_rights_review_reminded_at is None


@pytest.mark.usefixtures("_queue")
@pytest.mark.parametrize("login", ["own", "organisation"])
@pytest.mark.parametrize(
    ("fields", "ends"),
    [
        ({"kind": "webhook", "carries_messages": True}, True),
        (_event("github", "github.issues.opened"), True),
        ({"kind": "webhook"}, False),
        (_event("github", "github.push"), False),
        ({"kind": "cron", "cron_expression": "0 8 * * *"}, False),
    ],
    ids=["messages", "issue", "webhook", "push", "schedule"],
)
async def test_the_owner_is_told_when_their_agent_stops_answering_outside_people(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime],
    delivered: list[dict[str, Any]],
    login: str,
    fields: dict[str, Any],
    ends: bool,
) -> None:
    """The owner has their own login, so only what the trigger's runs lose is
    at stake, and connecting one would not help."""
    office, bea, agent_id, until = private
    w = office.world
    await credential_row(w.app_session, office.tenant, owner=bea, name="Bea")
    async with w.app_session(office.tenant) as db:
        agent = await db.get_one(m.Agent, agent_id)
    if login == "own":
        await office.access(agent, mode="user")
    trigger = await _trigger(office, agent, bea, **fields)
    now = await _fired_gate_says(office, trigger, office.odoo, CALLS["sales"])
    await w.change(m.Agent, agent_id, data_rights_review_until=None)
    later = await _fired_gate_says(office, trigger, office.odoo, CALLS["sales"])
    await w.change(m.Agent, agent_id, data_rights_review_until=until)
    assert (now, later) == (True, not ends)
    for days in (9, 8, 2, 1):
        await _upkeep(office, until - dt.timedelta(days=days))
    assert [call["member_ids"] for call in delivered] == [[bea]] * (2 if ends else 0)
    assert all(call["body"] == OTHERS for call in delivered)
    assert [call["title"][0].startswith("Reminder") for call in delivered] == (
        [False, True] if ends else []
    )
    # An administrator learns nothing of it.
    assert await office.get("/review") == []


async def _server_of_its_own(office: Office, agent_id: uuid.UUID, frame: dict[str, Any]) -> None:
    """The personal department gets the server added by hand."""
    w = office.world
    async with w.app_session(office.tenant) as db:
        mine = (await db.get_one(m.Agent, agent_id)).department_id
    await w.change(m.Department, mine, frame={"closed": True, "tools": frame})
    await w.change(m.McpConnection, office.billing.id, department_id=mine)


async def test_a_login_nobody_can_connect_is_not_asked_for(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    """A server added by hand has the one login it was set up with."""
    office, bea, agent_id, until = private
    await _server_of_its_own(office, agent_id, {"billing": OPEN})
    await _upkeep(office, until - dt.timedelta(days=9))
    assert [(call["member_ids"], call["body"]) for call in delivered] == [
        (
            [bea],
            (
                f"{EN}no longer reaches billing in your own chats.",
                f"{DE.format('erreicht')}billing in deinen eigenen Chats nicht mehr.",
            ),
        )
    ]


async def test_every_change_is_told_in_one_notice(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, bea, agent_id, until = private
    await _server_of_its_own(office, agent_id, {"billing": OPEN, "odoo": OPEN})
    async with office.world.app_session(office.tenant) as db:
        agent = await db.get_one(m.Agent, agent_id)
    await _trigger(office, agent, bea, kind="webhook", carries_messages=True)
    await _upkeep(office, until - dt.timedelta(days=9))
    assert [call["body"] for call in delivered] == [
        (
            f"{EN}no longer gives other people data from billing, Odoo. "
            "It needs your own login for Odoo in your own chats. "
            "It no longer reaches billing in your own chats.",
            f"{DE.format('gibt')}anderen Personen keine Daten mehr aus billing, Odoo. "
            "Er braucht in deinen eigenen Chats deinen eigenen Zugang für Odoo. "
            "Er erreicht billing in deinen eigenen Chats nicht mehr.",
        )
    ]


@pytest.mark.parametrize("shared", [False, True])
async def test_an_owner_whose_department_has_all_of_the_system_released_is_told_nothing(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime],
    delivered: list[dict[str, Any]],
    shared: bool,
) -> None:
    """GitHub has the one area `all`. Under a name two systems have, no
    release counts, and the notice comes."""
    office, _, _, until = private
    w = office.world
    await enable_plugin_row(w.app_session, office.tenant, "github_mcp")
    row = odoo(office.tenant, "github_mcp")
    row.connected = True
    github = await w.system(row)
    await credential_row(
        w.app_session, office.tenant, owner=None, credential_type="github_pat", name="GitHub"
    )
    bea = await w.person("bea.two@acme.test", office.sales)
    mine = await w.personal(bea)
    await w.change(m.Department, mine, frame={"closed": True, "tools": {github.name: OPEN}})
    await w.release(office.sales, github.name, {"all"})
    if shared:
        await w.system(custom(office.tenant, github.name))
    async with w.app_session(office.tenant) as db:
        for other in await db.scalars(select(m.Agent)):
            other.data_rights_review_until = None
    agent = await office.agent("Hub", mine, data_rights_review_until=until)
    call = {"query": "x"}
    assert await _gate_says(office, bea, agent, github, call)
    await w.change(m.Agent, agent.id, data_rights_review_until=None)
    assert await _gate_says(office, bea, agent, github, call) is not shared
    await w.change(m.Agent, agent.id, data_rights_review_until=until)
    for days in (9, 2):
        await _upkeep(office, until - dt.timedelta(days=days))
    assert [call["member_ids"] for call in delivered] == ([[bea], [bea]] if shared else [])


async def test_calls_no_area_lists_are_lost_though_every_area_is_released(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime], delivered: list[dict[str, Any]]
) -> None:
    office, bea, agent_id, until = private
    w = office.world
    async with w.app_session(office.tenant) as db:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=office.tenant,
                member_id=bea,
                department_id=office.sales,
                seat_role="dept_viewer",
            )
        )
        agent = await db.get_one(m.Agent, agent_id)
    await w.release(office.sales, "odoo", ALL_ODOO)
    await w.change(m.Agent, agent_id, data_rights_review_until=None)
    assert await _gate_says(office, bea, agent, office.odoo, CALLS["sales"])
    assert not await _gate_says(office, bea, agent, office.odoo, UNLISTED)
    await w.change(m.Agent, agent_id, data_rights_review_until=until)
    await _upkeep(office, until - dt.timedelta(days=9))
    assert [call["body"] for call in delivered] == [
        (
            f"{EN}needs your own login for parts of Odoo in your own chats.",
            f"{DE.format('braucht')}in deinen eigenen Chats deinen eigenen Zugang für "
            "Teile von Odoo.",
        )
    ]


@pytest.mark.usefixtures("_queue")
@pytest.mark.parametrize("areas", [{"all"}, {"sales"}], ids=["everything", "some"])
async def test_a_trigger_counts_only_for_what_its_runs_lose(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime],
    delivered: list[dict[str, Any]],
    areas: set[str],
) -> None:
    """A release for outside people from before the agent was somebody's own
    still applies to it."""
    office, bea, agent_id, until = private
    w = office.world
    await credential_row(w.app_session, office.tenant, owner=bea, name="Bea")
    async with w.app_session(office.tenant) as db:
        agent = await db.get_one(m.Agent, agent_id)
    await w.release_agent(agent, "odoo", areas, None)
    trigger = await _trigger(office, agent, bea, kind="webhook", carries_messages=True)
    await w.change(m.Agent, agent_id, data_rights_review_until=None)
    assert await _fired_gate_says(office, trigger, office.odoo, CALLS["sales"])
    keeps_all = await _fired_gate_says(office, trigger, office.odoo, UNLISTED)
    assert keeps_all is (areas == {"all"})
    await w.change(m.Agent, agent_id, data_rights_review_until=until)
    await _upkeep(office, until - dt.timedelta(days=9))
    assert [call["body"] for call in delivered] == (
        []
        if keeps_all
        else [
            (
                f"{EN}no longer gives other people data from parts of Odoo.",
                f"{DE.format('gibt')}anderen Personen keine Daten mehr aus Teilen von Odoo.",
            )
        ]
    )


async def test_a_notice_to_an_owner_that_failed_is_sent_the_next_time(
    private: tuple[Office, uuid.UUID, uuid.UUID, dt.datetime],
    delivered: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    office, bea, _, until = private

    async def _fails(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("no")

    with monkeypatch.context() as patched:
        patched.setattr(events, "notify", _fails)
        await _upkeep(office, until - dt.timedelta(days=9))
    assert delivered == []
    await _upkeep(office, until - dt.timedelta(days=8))
    assert [call["member_ids"] for call in delivered] == [[bea]]


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The gates of the day."""
    held: dict[str, str] = {}

    class _Redis:
        async def set(self, key: str, value: str, *, nx: bool, ex: int) -> bool:
            assert nx and 0 < ex <= 24 * 3600
            return held.setdefault(key, value) is value

        async def delete(self, *keys: str) -> None:
            for key in keys:
                held.pop(key, None)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr("oc8.runtime.job_record.redis_client", _Redis)
    return held


async def test_the_upkeep_tries_an_organisation_again_whose_notice_failed(
    waiting: tuple[Office, uuid.UUID, dt.datetime],
    delivered: list[dict[str, Any]],
    held: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    office, _, _ = waiting
    asked: list[uuid.UUID] = []
    fails, other = True, uuid.uuid4()
    really = events.on_agents_wait_for_a_decision

    async def tell(db: Any, *, tenant_id: uuid.UUID, **kw: Any) -> bool:
        asked.append(tenant_id)
        if fails and tenant_id == office.tenant:
            raise RuntimeError("no")
        return tenant_id == other or await really(db, tenant_id=tenant_id, **kw)

    async def _tenants() -> list[uuid.UUID]:
        return [office.tenant, other]

    monkeypatch.setattr("oc8.triggers.scheduler.list_active_tenant_ids", _tenants)
    monkeypatch.setattr(events, "on_agents_wait_for_a_decision", tell)
    await tell_all_administrators()
    await _drain()
    # The next tick asks for it alone, and then it is done for the day.
    fails = False
    for _ in range(2):
        await tell_all_administrators()
        await _drain()
    assert asked == [office.tenant, other, office.tenant]
    assert len(delivered) == 1


async def test_the_upkeep_tries_again_when_the_notice_itself_cannot_be_written(
    waiting: tuple[Office, uuid.UUID, dt.datetime],
    delivered: list[dict[str, Any]],
    held: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hook hides that from its caller, who only ever does without it."""
    office, _, _ = waiting

    async def _tenants() -> list[uuid.UUID]:
        return [office.tenant]

    async def _fails(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr("oc8.triggers.scheduler.list_active_tenant_ids", _tenants)
    with monkeypatch.context() as patched:
        patched.setattr(events, "notify", _fails)
        await tell_all_administrators()
    for _ in range(2):
        await tell_all_administrators()
        await _drain()
    assert len(delivered) == 1


async def test_two_workers_tell_an_organisation_once(
    waiting: tuple[Office, uuid.UUID, dt.datetime],
    delivered: list[dict[str, Any]],
    held: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _tenants() -> list[uuid.UUID]:
        return [waiting[0].tenant]

    monkeypatch.setattr("oc8.triggers.scheduler.list_active_tenant_ids", _tenants)
    await asyncio.gather(tell_all_administrators(), tell_all_administrators())
    await _drain()
    assert len(delivered) == 1


async def test_the_upkeep_visits_every_organisation_once_a_day(
    waiting: tuple[Office, uuid.UUID, dt.datetime],
    delivered: list[dict[str, Any]],
    held: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    office, _, _ = waiting

    async def _tenants() -> list[uuid.UUID]:
        return [uuid.uuid4(), office.tenant]

    monkeypatch.setattr("oc8.triggers.scheduler.list_active_tenant_ids", _tenants)
    await tell_all_administrators()
    await tell_all_administrators()
    await _drain()
    # The other one is gone, so it stays open.
    assert list(held) == [f"{NOTICE_GATE_KEY}:{office.tenant}"]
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
