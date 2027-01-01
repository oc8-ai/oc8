"""Where the data of a record is, how to reach it, and the checked queries."""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

import oc8
from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.harness.stages.b_direct_access import DirectAccessView
from oc8.agent.mcp_client import McpToolError
from oc8.agents.versioning import snapshot_agent
from oc8.capas.claude_hooks.runner import register_claude_hooks_for_capa
from oc8.capas.discovery import resolve_tool_pack_connection
from oc8.credentials.errors import CredentialCheckFailed
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, UNIDENTIFIED, Asker
from oc8.data_rights.touched import OUTSIDE_WORDS
from oc8.db.engine import get_engine
from oc8.secrets.service import SecretNotFound
from oc8.world import ways
from oc8.world.looks import NO_LOOK
from oc8.world.read import visible_refs
from oc8.world.sources import mapped, place_of
from oc8.world.ways import Nothing, Offered, QueryResult, offered, pointers, run_query, system_map
from tests.connections.helpers import enable_plugin_row
from tests.data_rights.rights import ALL_ODOO, in_days, odoo
from tests.world.chart import ENTITIES, Chart
from tests.world.source import MARKER
from tests.world.test_read import _call, statements
from tests.world.test_sight import REACH, _agent, _login_for, _rule, _rules, _team_of, _when

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

EVERY = ["open_invoices", "open_tickets", "quotes_and_orders"]


async def _person(chart: Chart, name: str, *areas: str, **frame: Any) -> uuid.UUID:
    """Somebody whose department may use the system itself, too."""
    who = await chart.person(name, *areas)
    tool = {**REACH["frame"]["tools"]["odoo"], **frame}
    await chart.acme.change(
        m.Department, await _team_of(chart, who), frame={"tools": {"odoo": tool}}
    )
    return who


async def _number(chart: Chart, ref: uuid.UUID) -> int:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return int((await db.get_one(m.WorldRef, ref)).record_id)


async def _holds(chart: Chart, *firms: uuid.UUID, **more: Any) -> None:
    """The system has an order and an open invoice of each of these."""
    records: dict[str, list[dict[str, Any]]] = {"sale.order": [], "account.move": []}
    for n, firm in enumerate(firms, 1):
        of = {"partner_id": await _number(chart, firm), "date_order": f"2026-01-0{n}", **more}
        records["sale.order"].append({"id": n, "name": f"S{n}", "state": "sale", **of})
        bill = {"move_type": "out_invoice", "state": "posted", "payment_state": "not_paid"}
        bill |= {"display_name": f"INV{n}", "invoice_date_due": f"2026-01-0{n}"}
        records["account.move"].append({"id": n, **of, **bill})
    chart.bridge.records |= records


def _granted(who: Asker | uuid.UUID, *systems: str) -> DirectAccessView:
    """What a conversation of theirs with Oscar was granted."""
    member = who.member_id if isinstance(who, Asker) else who
    return DirectAccessView(member, {system: () for system in systems})


async def _offered(
    chart: Chart,
    who: Asker | uuid.UUID,
    ref: uuid.UUID,
    agent: m.Agent | None = None,
    own_login: bool = True,
    grant: DirectAccessView | None = None,
    run: m.AgentRun | None = None,
) -> list[str] | None:
    """The keys of the queries on offer. None: there is no such record. `grant`: of a
    conversation with Oscar; without one, that of the system asked about."""
    asker = who if isinstance(who, Asker) else Asker("person", who)
    asking: dict[str, Any] = {"agent": agent, "run": run, "grant": grant or _granted(who, "odoo")}
    async with chart.acme.app_session(chart.acme.tenant) as db:
        found = await offered(db, asker=asker, own_login=own_login, ref_id=ref, **asking)
    return [query.key for query in found.queries] if isinstance(found, Offered) else None


async def _run(
    chart: Chart,
    who: Asker | uuid.UUID,
    ref: uuid.UUID,
    key: str = "quotes_and_orders",
    agent: m.Agent | None = None,
    own_login: bool = True,
    grant: DirectAccessView | None = None,
    run: m.AgentRun | None = None,
) -> QueryResult | Nothing:
    asker = who if isinstance(who, Asker) else Asker("person", who)
    asking: dict[str, Any] = {"agent": agent, "run": run, "grant": grant or _granted(who, "odoo")}
    return await run_query(
        chart.acme.tenant, asker=asker, own_login=own_login, ref_id=ref, key=key, **asking
    )


async def _names(*asked: Any, **more: Any) -> list[str] | None:
    """What a query finds, None where there is none."""
    found = await _run(*asked, **more)
    if isinstance(found, Nothing):
        return None
    assert found.problem is None
    return [record["name"] for record in found.records]


def _ids(chart: Chart) -> list[int]:
    """The ids the last query was asked with."""
    [test] = [t for t in chart.bridge.calls[-1].arguments["domain"] if t[0] == "partner_id"]
    return list(test[2])


# ------------------------------------------------------------- which queries there are


async def test_a_query_of_an_unreleased_area_is_neither_listed_nor_runnable(
    chart: Chart,
) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await _person(chart, "anna", "contacts", "sales")
    assert await _offered(chart, anna, firm) == ["quotes_and_orders"]
    assert await _names(chart, anna, firm) == ["S1"]
    chart.bridge.calls.clear()
    refused = await _run(chart, anna, firm, "open_invoices")
    # As one that does not exist, and as of a record that does not.
    assert refused == await _run(chart, anna, firm, "no_such_query")
    assert refused == await _run(chart, anna, uuid.uuid4())
    assert isinstance(refused, Nothing) and not chart.bridge.calls
    boss = await _person(chart, "boss", *ALL_ODOO)
    assert await _offered(chart, boss, firm) == EVERY


async def test_a_hidden_record_is_as_one_that_is_not_there(chart: Chart) -> None:
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    await _holds(chart, firm)
    anna, ben = await _person(chart, "anna", "sales"), await _person(chart, "ben", "sales")
    await chart.acme.credential(owner=ben)
    for who in (anna, ben):
        sent = []
        for ref in (firm, uuid.uuid4()):
            await chart.forget()
            chart.bridge.calls.clear()
            told = await _offered(chart, who, ref), await _run(chart, who, ref)
            sent.append((told, chart.bridge.sent()))
        assert sent[0] == sent[1] and sent[0][0][0] is None
    # Of an order nothing is declared: it is there, without a query.
    assert await _offered(chart, anna, order) == []
    for who in (chart.acme.admin, UNIDENTIFIED, OUTSIDE):
        assert await _offered(chart, who, firm) is None


async def test_a_person_needs_a_department_that_may_use_the_system(chart: Chart) -> None:
    """Their own call would be refused too, although the map shows the record."""
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await chart.person("anna", *ALL_ODOO)
    login = await chart.acme.credential(owner=anna)
    assert await _offered(chart, anna, firm) == [] and await _names(chart, anna, firm) is None
    await chart.acme.change(m.Credential, login, owner_member_id=chart.acme.admin)
    assert await _offered(chart, anna, firm) == [] and await _names(chart, anna, firm) is None


_ACTION = {"approval_actions": ["search_records"]}


@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize(
    "frame",
    [
        {"enabled": False},
        {"read": False, "modify": False},
        {"only": ["get_record"]},
        _ACTION,
        {"limits": [{"tools": ["search_records"], "max": 5, "per": "day"}]},
    ],
    ids=["off", "no right", "another tool", "ask first", "counted"],
)
async def test_what_a_department_closes_or_asks_about_is_no_query(
    chart: Chart, frame: dict[str, Any], own: bool
) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await _person(chart, "anna", *ALL_ODOO)
    if own:
        await chart.acme.credential(owner=anna)
    assert await _offered(chart, anna, firm) == EVERY
    tool = {**REACH["frame"]["tools"]["odoo"], **frame}
    await chart.acme.change(
        m.Department, await _team_of(chart, anna), frame={"tools": {"odoo": tool}}
    )
    chart.bridge.calls.clear()
    assert await _offered(chart, anna, firm) == [] and await _names(chart, anna, firm) is None
    assert not chart.bridge.calls


# --------------------------------------------------------------------- whose login


def _users(chart: Chart) -> set[str]:
    return {call.env["ODOO_USER"] for call in chart.bridge.calls}


async def test_a_query_runs_on_the_persons_own_login_if_there_is_one(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await _person(chart, "anna", *ALL_ODOO)
    assert await _names(chart, anna, firm) == ["S1"]
    assert _users(chart) == {"reader"}
    # Also where everything is released, and the map itself asks nobody.
    login = await chart.acme.credential(owner=anna, username="anna")
    chart.bridge.calls.clear()
    assert await _names(chart, anna, firm) == ["S1"]
    assert _users(chart) == {"anna"} and len(chart.bridge.calls) == 1
    # Not of another person, and of another database it is no login to these records.
    await chart.acme.change(m.Credential, login, owner_member_id=chart.acme.admin)
    chart.bridge.calls.clear()
    assert await _names(chart, anna, firm) == ["S1"] and _users(chart) == {"reader"}


async def test_no_login_to_another_place_is_sent_the_ids(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await _person(chart, "anna", *ALL_ODOO)
    agent = await _agent(chart, *ALL_ODOO)
    assert await _names(chart, AUTOMATIC, firm, agent=agent) == ["S1"]
    chart.bridge.calls.clear()
    # Her own call would go there.
    await chart.acme.credential(owner=anna, database="other")
    assert await _offered(chart, anna, firm) == [] and await _names(chart, anna, firm) is None
    assert not chart.bridge.calls


async def test_the_login_of_another_department_of_theirs_may_lead_elsewhere(
    chart: Chart,
) -> None:
    """One department shows the records, the other one's login makes the call."""
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    shows = await chart.acme.team("Shows")
    await chart.acme.release(shows, "odoo", ALL_ODOO)
    calls = await chart.acme.team("Calls", **REACH)
    anna = await chart.acme.person("anna@acme.test", shows, calls)
    await _login_for(chart, shows)
    login = await _login_for(chart, calls, username="calls")
    assert await _offered(chart, anna, firm) == EVERY
    assert await _names(chart, anna, firm) == ["S1"] and _users(chart) == {"calls"}
    chart.bridge.calls.clear()
    elsewhere = {"url": "https://odoo.acme.test", "database": "far", "username": "calls"}
    await chart.acme.change(m.Credential, login, field_values=elsewhere)
    assert await _offered(chart, anna, firm) == [] and await _names(chart, anna, firm) is None
    assert not chart.bridge.calls


async def test_without_consent_nothing_runs_as_the_person(chart: Chart) -> None:
    """Also where all is released, and the map needs no login to show it."""
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    agent = await _agent(chart, *ALL_ODOO)
    oscar = await chart.acme.agent(agent.department_id, is_tenant_assistant=True)
    anna = await chart.acme.person("anna@acme.test", agent.department_id)
    await chart.acme.credential(owner=anna, username="anna")
    assert await _names(chart, anna, firm, agent=agent) == ["S1"] and _users(chart) == {"anna"}
    chart.bridge.calls.clear()
    # A department's agent goes on with its own login, Oscar has none.
    assert await _names(chart, anna, firm, agent=agent, own_login=False) == ["S1"]
    assert _users(chart) == {"reader"}
    ben = await chart.acme.person("ben@acme.test", agent.department_id)
    for who in (anna, ben):
        for asked in (None, oscar):
            assert await _offered(chart, who, firm, asked, own_login=False) == []
            assert await _names(chart, who, firm, agent=asked, own_login=False) is None


async def test_a_call_nobody_can_place_is_no_query(chart: Chart) -> None:
    """A live call with such an id is refused, unless the login is the person's own."""
    firm = await chart.ref("Solar21", record_id="a7")
    chart.bridge.records["sale.order"] = []
    agent = await _agent(chart, *ALL_ODOO)
    anna = await chart.acme.person("anna@acme.test", agent.department_id)
    for asked in (None, agent):
        assert await _offered(chart, anna, firm, asked) == []
        assert await _names(chart, anna, firm, agent=asked) is None
    await chart.acme.credential(owner=anna)
    assert await _offered(chart, anna, firm) == EVERY


async def test_an_own_login_opens_queries_nothing_is_released_for(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna = await _person(chart, "anna")
    await chart.acme.credential(owner=anna, username="anna")
    await chart.opens(firm)
    await _holds(chart, firm)
    del chart.bridge.records["helpdesk.ticket"]
    # What her login may not read is no query.
    assert await _offered(chart, anna, firm) == ["open_invoices", "quotes_and_orders"]
    assert await _names(chart, anna, firm) == ["S1"]
    assert _users(chart) == {"anna"}
    # Without her word for it, it is not used.
    chart.bridge.calls.clear()
    assert await _offered(chart, anna, firm, own_login=False) is None
    assert isinstance(await _run(chart, anna, firm, own_login=False), Nothing)
    assert not chart.bridge.calls


async def test_oscar_asks_as_the_person_and_never_without_one(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await _person(chart, "anna", "contacts", "sales")
    oscar = await _agent(chart, *ALL_ODOO, is_tenant_assistant=True)
    assert await _offered(chart, anna, firm, oscar) == ["quotes_and_orders"]
    assert await _names(chart, anna, firm, agent=oscar) == ["S1"]
    for who in (AUTOMATIC, OUTSIDE, UNIDENTIFIED):
        assert not await _offered(chart, who, firm, oscar)
        assert await _names(chart, who, firm, agent=oscar) is None
    narrowing = {"tools": {"odoo": {"enabled": True, "read": False}}}
    await chart.acme.change(m.Agent, oscar.id, narrowing=narrowing)
    assert await _offered(chart, anna, firm, oscar) == []


async def test_oscar_needs_the_grant_of_the_conversation(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna, ben = await _person(chart, "anna", *ALL_ODOO), await _person(chart, "ben", *ALL_ODOO)
    oscar = await _agent(chart, is_tenant_assistant=True)
    assert await _offered(chart, anna, firm, oscar) == EVERY
    unknown = await _run(chart, anna, firm, "no_such_query", oscar)
    chart.bridge.calls.clear()
    for grant in (_granted(anna), _granted(anna, "desk"), _granted(ben, "odoo")):
        assert await _offered(chart, anna, firm, oscar, grant=grant) == []
        assert await _run(chart, anna, firm, agent=oscar, grant=grant) == unknown
    assert not chart.bridge.calls
    # The person themselves needs none.
    assert await _names(chart, anna, firm, grant=_granted(anna)) == ["S1"]


async def test_oscar_asks_on_the_persons_own_login_without_a_department(chart: Chart) -> None:
    """And no more once it is gone, blocked, or leads to other records than the map's."""
    from oc8.authz.pdp import ToolPolicy
    from oc8.capas.discovery import find_plugin
    from oc8.connections.blocked import set_blocked_systems

    await chart.on("desk")
    firm = await chart.ref("Solar21", system="desk")
    await _holds(chart, firm)
    anna = await chart.person("anna", desk=True)
    login = await chart.acme.credential(owner=anna, username="anna")
    await chart.acme.change(m.Credential, login, credential_type="desk_login")
    oscar = await _agent(chart, is_tenant_assistant=True)
    found = find_plugin("desk_mcp")
    assert found is not None and found.manifest is not None
    async with chart.acme.app_session(chart.acme.tenant) as db:
        capa = (await db.scalars(select(m.Capa).where(m.Capa.name == "desk_mcp"))).one()
        version = m.CapaVersion(
            tenant_id=capa.tenant_id,
            capa_id=capa.id,
            semver="1.0.0",
            manifest=found.manifest,
            artifact_hash=b"x",
            permissions=[],
        )
        db.add(version)
        await db.flush()
        capa.current_version_id = version.id
    own = DirectAccessView(anna, own={"desk": ToolPolicy(enabled=True, read=True)})
    assert await _offered(chart, anna, firm, oscar, grant=own) == EVERY
    chart.bridge.calls.clear()
    assert await _names(chart, anna, firm, agent=oscar, grant=own) == ["S1"]
    assert _users(chart) == {"anna"}
    chart.bridge.calls.clear()
    # A view from before does not lend the organisation's login in its place.
    await chart.acme.change(m.Credential, login, owner_member_id=chart.acme.admin)
    assert await _names(chart, anna, firm, agent=oscar, grant=own) is None
    await chart.acme.change(m.Credential, login, owner_member_id=anna)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        slug = f"t{chart.acme.tenant.hex[:8]}"
        db.add(
            m.Organization(id=chart.acme.tenant, slug=slug, name="A", tier="standard", region="eu")
        )
        await db.flush()
        await set_blocked_systems(db, tenant_id=chart.acme.tenant, tool_keys=["desk"])
    assert await _offered(chart, anna, firm, oscar, grant=own) is None
    assert await _names(chart, anna, firm, agent=oscar, grant=own) is None
    assert not chart.bridge.calls


async def test_a_run_is_held_to_the_rules_it_began_with(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    agent = await _agent(chart, *ALL_ODOO, narrowing=REACH["frame"])
    await _rule(chart, agent, _rules(_when("model", "account.move", "never")))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        payload = await snapshot_agent(db, await db.get_one(m.Agent, agent.id))
        fields = {"tenant_id": chart.acme.tenant, "agent_id": agent.id}
        began = m.AgentVersion(version_no=1, payload=payload, payload_hash=b"x", **fields)
        db.add(began)
        await db.flush()
        run = m.AgentRun(agent_version_id=began.id, context={}, **fields)
    await chart.acme.change(m.Agent, agent.id, guardrails={})
    left = ["open_tickets", "quotes_and_orders"]
    assert await _offered(chart, AUTOMATIC, firm, agent) == EVERY
    assert await _offered(chart, AUTOMATIC, firm, agent, run=run) == left
    chart.bridge.calls.clear()
    assert isinstance(await _run(chart, AUTOMATIC, firm, "open_invoices", agent, run=run), Nothing)
    assert not chart.bridge.calls


async def test_where_a_capa_checks_the_call_there_is_no_query(chart: Chart) -> None:
    """Nobody asks it here, so what it would block must not run."""
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    agent = await _agent(chart, *ALL_ODOO)
    anna = await chart.acme.person("anna@acme.test", agent.department_id)

    def checks(matcher: str) -> None:
        action = {"type": "http", "url": "https://hooks.example/vet"}
        register_claude_hooks_for_capa(
            chart.acme.tenant,
            capa_id=matcher,
            plugin_name="vet",
            capa_path="/nowhere",
            trust_level="community",
            granted_permissions=["hooks:claude:http"],
            claude_hooks={"events": {"PreToolUse": [{"matcher": matcher, "hooks": [action]}]}},
        )

    checks("create_record")
    for asked in (None, agent):
        assert await _offered(chart, anna, firm, asked) == EVERY
    checks("search_records")
    chart.bridge.calls.clear()
    for asked in (None, agent):
        assert await _offered(chart, anna, firm, asked) == []
        assert await _names(chart, anna, firm, agent=asked) is None
    assert not chart.bridge.calls


# ------------------------------------------------------------------- through an agent

_ORDERS = {"scope": {"connection": "odoo", "tool": "search_records"}}

RULED: dict[str, tuple[dict[str, Any], list[str]]] = {
    "never for one kind": (
        _rules(_when("model", "account.move", "never")),
        ["open_tickets", "quotes_and_orders"],
    ),
    "ask first for one kind": (
        _rules(_when("model", "account.move", "approval", tool="search_records")),
        ["open_tickets", "quotes_and_orders"],
    ),
    # The map's own list is allowed, this very call is not.
    "ask first for its order": (
        _rules(_when("order", "date_order desc,id desc", "approval", tool="search_records")),
        ["open_invoices", "open_tickets"],
    ),
    "never for its order": (
        _rules(_when("order", "date_order desc,id desc", "never", tool="search_records")),
        ["open_invoices", "open_tickets"],
    ),
}


@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize("rule", RULED)
async def test_a_query_is_judged_as_the_call_it_is(chart: Chart, rule: str, own: bool) -> None:
    firm = await chart.ref("Solar21")
    agent = await _agent(chart, *ALL_ODOO, narrowing=REACH["frame"])
    anna = await chart.acme.person("anna@acme.test", agent.department_id)
    if own:
        await chart.acme.credential(owner=anna)
    await chart.opens(firm)
    await _holds(chart, firm)
    assert await _offered(chart, anna, firm, agent) == EVERY
    guardrails, left = RULED[rule]
    await _rule(chart, agent, guardrails)
    for who in (anna, AUTOMATIC):
        assert await _offered(chart, who, firm, agent) == left
        for key in EVERY:
            chart.bridge.calls.clear()
            ran = isinstance(await _run(chart, who, firm, key, agent), QueryResult)
            assert ran == (key in left) == bool(chart.bridge.calls)


async def test_a_call_that_is_counted_counts(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    limit = {"tools": ["search_records"], "max": 2, "per": "day"}
    tool = {**REACH["frame"]["tools"]["odoo"], "limits": [limit]}
    agent = await _agent(chart, *ALL_ODOO)
    await chart.acme.change(
        m.Department, agent.department_id, frame={"closed": True, "tools": {"odoo": tool}}
    )
    for _ in range(2):
        assert await _offered(chart, AUTOMATIC, firm, agent) == EVERY
        assert await _names(chart, AUTOMATIC, firm, agent=agent) == ["S1"]
    assert await _offered(chart, AUTOMATIC, firm, agent) == []
    assert await _names(chart, AUTOMATIC, firm, agent=agent) is None

    # Used up by another run since it was looked at.
    async def not_full(*_: Any) -> bool:
        return False

    monkeypatch.setattr(ways._Asking, "full", not_full)
    chart.bridge.calls.clear()
    assert await _names(chart, AUTOMATIC, firm, agent=agent) is None and not chart.bridge.calls


async def _counted(chart: Chart, most: int) -> m.Agent:
    limit = {"tools": ["search_records"], "max": most, "per": "day"}
    tool = {**REACH["frame"]["tools"]["odoo"], "limits": [limit]}
    agent = await _agent(chart, *ALL_ODOO)
    await chart.acme.change(m.Department, agent.department_id, frame={"tools": {"odoo": tool}})
    return agent


async def test_a_call_that_never_went_out_is_not_counted(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    agent = await _counted(chart, 1)

    async def gone(*_: Any, **__: Any) -> str:
        raise SecretNotFound("gone")

    with monkeypatch.context() as patch:
        patch.setattr("oc8.agent.mcp_env.resolve_secret", gone)
        found = await _run(chart, AUTOMATIC, firm, agent=agent)
    assert isinstance(found, QueryResult) and found.problem == "login_incomplete"
    assert not chart.bridge.calls
    # Held back before it was sent, or no session came about.
    for fails in (mcp_pool.McpThrottled("odoo", 9.0), RuntimeError()):
        chart.bridge.fails = mcp_pool.mark_not_reached(fails)
        found = await _run(chart, AUTOMATIC, firm, agent=agent)
        assert isinstance(found, QueryResult) and found.problem in ("busy", "unreachable")
    # One that failed there may have been answered: it counts.
    chart.bridge.fails = TimeoutError()
    assert await _offered(chart, AUTOMATIC, firm, agent) == EVERY
    found = await _run(chart, AUTOMATIC, firm, agent=agent)
    assert isinstance(found, QueryResult) and found.problem == "no_answer"
    assert await _offered(chart, AUTOMATIC, firm, agent) == []


async def test_the_review_of_an_agent_runs_no_query(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    agent = await _agent(chart, data_rights_review_until=in_days(3))
    anna = await chart.acme.person("anna@acme.test", agent.department_id)
    assert await _offered(chart, anna, firm, agent) is None


async def test_an_agent_with_a_login_of_its_own_asks_with_it(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    agent = await _agent(chart, *ALL_ODOO)
    await _login_for(chart, agent.department_id, username="sales")
    assert await _names(chart, AUTOMATIC, firm, agent=agent) == ["S1"]
    assert _users(chart) == {"sales"}
    # Somebody's own, which it was lent, is nobody else's.
    lent = await chart.acme.credential(owner=chart.acme.admin, username="admin")
    await chart.acme.add_access(agent, mode="fixed", credential_id=lent)
    chart.bridge.calls.clear()
    assert not await _offered(chart, AUTOMATIC, firm, agent) and not chart.bridge.calls


# --------------------------------------------------------------- what is asked for


async def _family(chart: Chart) -> dict[str, uuid.UUID]:
    """A company, its address and employee, and another company's."""
    refs = {"firm": await chart.ref("Solar21"), "other": await chart.ref("Other")}
    for name, kind, link, of in (
        ("address", "address", "part_of", "firm"),
        ("employee", "person", "works_at", "firm"),
        ("stranger", "person", "works_at", "other"),
    ):
        refs[name] = await chart.ref(name, kind=kind)
        await chart.link(refs[name], refs[of], link)
    return refs


async def test_a_company_is_asked_about_with_its_addresses_and_people(chart: Chart) -> None:
    refs = await _family(chart)
    await _holds(chart, refs["firm"], refs["address"], refs["employee"], refs["stranger"])
    anna = await _person(chart, "anna", *ALL_ODOO)
    assert await _names(chart, anna, refs["firm"]) == ["S3", "S2", "S1"]
    ids = [await _number(chart, refs[name]) for name in ("firm", "address", "employee")]
    assert _ids(chart)[0] == ids[0] and sorted(_ids(chart)) == sorted(ids)
    # Of one of them only what is theirs.
    assert await _names(chart, anna, refs["employee"]) == ["S3"]


async def test_nobody_is_asked_about_whom_the_asker_may_not_see(chart: Chart) -> None:
    refs = await _family(chart)
    await _holds(chart, refs["firm"], refs["address"], refs["employee"])
    anna = await _person(chart, "anna")
    await chart.acme.credential(owner=anna)
    hidden = [record for record in chart.bridge.records["sale.order"]]
    await chart.opens(refs["firm"], refs["address"])
    chart.bridge.records["sale.order"] = hidden
    found = await _run(chart, anna, refs["firm"])
    assert isinstance(found, QueryResult) and not found.capped
    ids = [await _number(chart, refs[name]) for name in ("firm", "address")]
    assert _ids(chart) == ids
    # Nor does the system hear of anybody the map has beside.
    hidden_one = await _number(chart, refs["employee"])
    assert all(hidden_one not in asked for asked in chart.bridge.asked("res.partner"))
    assert [record["name"] for record in found.records] == ["S2", "S1"]


async def test_how_a_company_is_asked_about_tells_no_hidden_employee(chart: Chart) -> None:
    anna = await _person(chart, "anna")
    await chart.acme.credential(owner=anna)
    told = []
    for hidden in (0, 3):
        firm = await chart.ref("Solar21")
        for n in range(hidden):
            someone = await chart.ref(f"hidden {n}", kind="person")
            await chart.link(someone, firm, "works_at")
        await chart.opens(firm)
        await _holds(chart, firm)
        chart.bridge.calls.clear()
        found = await _run(chart, anna, firm)
        assert isinstance(found, QueryResult) and len(_ids(chart)) == 1
        told.append((found, chart.bridge.sent()))
    assert told[0] == told[1]


async def test_who_somebody_works_for_is_not_told_by_a_query(chart: Chart) -> None:
    """The login may read which people there are, and not whose they are."""
    refs = await _family(chart)
    anna = await _person(chart, "anna", "sales")
    await chart.acme.credential(owner=anna)
    await chart.opens(refs["firm"], refs["employee"])
    await _holds(chart, refs["firm"], refs["employee"])
    assert await _names(chart, anna, refs["firm"]) == ["S2", "S1"]
    await chart.forget()
    chart.bridge.unknown_fields = {"category_id", "email", "vat"}
    assert await _names(chart, anna, refs["firm"]) == ["S1"]


async def test_the_rules_see_the_ids_that_are_sent(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    refs = await _family(chart)
    await _holds(chart, refs["firm"], refs["employee"])
    agent = await _agent(chart, *ALL_ODOO)
    whose = await _number(chart, refs["employee"])
    decided = ways._decided
    monkeypatch.setattr(
        ways, "_decided", lambda c, t, a: decided(c, t, a) and str(whose) not in repr(a["domain"])
    )
    assert await _offered(chart, AUTOMATIC, refs["firm"], agent) == EVERY
    assert await _names(chart, AUTOMATIC, refs["firm"], agent=agent) is None
    assert not chart.bridge.calls


async def test_an_address_changed_meanwhile_is_no_answer(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await _person(chart, "anna", *ALL_ODOO)

    async def move() -> None:
        await chart.acme.change(m.McpConnection, chart.acme.conn.id, server_url="https://b.test")

    chart.bridge.meanwhile = move
    found = await _run(chart, anna, firm)
    assert isinstance(found, QueryResult)
    assert (found.problem, found.records) == ("place_changed", [])


async def test_a_long_list_is_capped_and_says_so(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ways, "MOST_IDS", 2)
    refs = await _family(chart)
    await _holds(chart, refs["firm"])
    anna = await _person(chart, "anna", *ALL_ODOO)
    capped = await _run(chart, anna, refs["firm"])
    assert isinstance(capped, QueryResult) and capped.capped and len(_ids(chart)) == 2
    assert _ids(chart)[0] == await _number(chart, refs["firm"])
    # One that is hidden is not counted.
    ben = await _person(chart, "ben")
    await chart.acme.credential(owner=ben)
    orders = chart.bridge.records["sale.order"]
    await chart.opens(refs["firm"], refs["address"])
    chart.bridge.records["sale.order"] = orders
    whole = await _run(chart, ben, refs["firm"])
    assert isinstance(whole, QueryResult) and not whole.capped and len(_ids(chart)) == 2


async def test_a_list_the_system_cuts_is_capped_too(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its newest may be such as the map has not read yet: some that the person sees
    were then not asked about."""
    monkeypatch.setattr(ways, "MOST_IDS", 2)
    anna = await _person(chart, "anna")
    await chart.acme.credential(owner=anna)
    told = []
    for many, hidden in ((1, 0), (600, 0), (600, 3)):
        await chart.forget()
        firm, employee = await chart.ref("Solar21"), await chart.ref("employee", kind="person")
        await chart.link(employee, firm, "works_at")
        for n in range(hidden):
            someone = await chart.ref(f"hidden {n}", kind="person")
            await chart.link(someone, firm, "works_at")
        await chart.opens(firm, employee)
        [_, known] = chart.bridge.records["res.partner"]
        chart.bridge.records["res.partner"] += [
            {**known, "id": 10_000 + n, "write_date": "2099-01-01T00:00:00+00:00"}
            for n in range(many)
        ]
        await _holds(chart, firm)
        found = await _run(chart, anna, firm)
        assert isinstance(found, QueryResult)
        told.append((found.capped, len(_ids(chart))))
    assert told == [(False, 2), (True, 1), (True, 1)]


async def test_what_the_kind_leaves_out_is_left_out_of_a_query(chart: Chart) -> None:
    """And nothing else is added to what the capa declares."""
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        found = mapped(await db.get_one(m.McpConnection, chart.acme.conn.id))
    assert found is not None
    [declared] = [query for query in found[1].queries if query.key == "open_invoices"]
    left_out = found[1].entities["account.move"].leave_out
    assert left_out
    anna = await _person(chart, "anna", *ALL_ODOO)
    await _run(chart, anna, firm, "open_invoices")
    [call] = chart.bridge.calls
    wanted = declared.call_arguments([await _number(chart, firm)])
    assert call.arguments == {
        **wanted,
        "domain": [*wanted["domain"], *left_out],
        "fields": ["id", *wanted["fields"]],
        "offset": 0,
    }
    assert call.tool == declared.tool and call.read


# ------------------------------------------------------------------- what comes back


async def test_only_the_fields_asked_for_come_back(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await _person(chart, "anna", *ALL_ODOO)

    def more(answer: dict[str, Any]) -> dict[str, Any]:
        return {**answer, "records": [{**r, "margin": MARKER} for r in answer["records"]]}

    chart.bridge.changes = more
    found = await _run(chart, anna, firm)
    assert isinstance(found, QueryResult) and MARKER not in repr(found)
    [record] = found.records
    assert record.keys() == {
        "id",
        *("name", "state", "date_order", "commitment_date", "amount_total", "currency_id"),
    }


def _cut(answer: dict[str, Any]) -> dict[str, Any]:
    return {**answer, "note": f"{MARKER} was cut"}


@pytest.mark.parametrize(
    ("changes", "fails", "code"),
    [
        (_cut, None, "incomplete"),
        (lambda a: {**a, "records": [*a["records"], *a["records"]]}, None, "incomplete"),
        (lambda a: MARKER, None, "incomplete"),
        (None, McpToolError(MARKER, refused=True), "kind_not_readable"),
        (None, McpToolError(MARKER), "unreachable"),
        (None, RuntimeError(MARKER), "unreachable"),
        (None, TimeoutError(MARKER), "no_answer"),
    ],
)
async def test_an_answer_is_whole_or_a_code(
    chart: Chart,
    caplog: pytest.LogCaptureFixture,
    changes: Callable[[dict[str, Any]], Any] | None,
    fails: BaseException | None,
    code: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await _person(chart, "anna", *ALL_ODOO)
    chart.bridge.changes, chart.bridge.fails = changes, fails
    found = await _run(chart, anna, firm)
    assert isinstance(found, QueryResult)
    assert (found.problem, found.records, found.more) == (code, [], False)
    assert MARKER not in f"{found!r}{caplog.text}"


async def test_more_than_a_query_asks_for_is_said(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    of = {"partner_id": await _number(chart, firm), "state": "sale", "date_order": "2026-01-01"}
    orders = [{"id": n, "name": f"S{n}", **of} for n in range(1, 102)]
    chart.bridge.records["sale.order"] = orders
    anna = await _person(chart, "anna", *ALL_ODOO)
    found = await _run(chart, anna, firm)
    assert isinstance(found, QueryResult) and (len(found.records), found.more) == (100, True)


async def test_nothing_of_an_answer_is_kept_or_logged(
    chart: Chart, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    firm = await chart.ref("Solar21")
    await _holds(chart, firm, commitment_date=MARKER)
    anna = await _person(chart, "anna", *ALL_ODOO)
    tables = [t for t in m.WorldRef.metadata.sorted_tables if "tenant_id" in t.c]

    async def rows() -> dict[str, int]:
        async with chart.acme.app_session(chart.acme.tenant) as db:
            return {
                t.name: await db.scalar(select(func.count()).select_from(t)) or 0 for t in tables
            }

    before = await rows()
    found = await _run(chart, anna, firm)
    assert isinstance(found, QueryResult) and found.records[0]["commitment_date"] == MARKER
    # But for the one event that it was asked.
    assert await rows() == before | {"audit_event": before["audit_event"] + 1}
    assert MARKER not in caplog.text
    # Asked anew each time.
    await _run(chart, anna, firm)
    assert len(chart.bridge.calls) == 2


async def _audited(chart: Chart) -> list[m.AuditEvent]:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return list(await db.scalars(select(m.AuditEvent).order_by(m.AuditEvent.seq)))


async def test_a_query_leaves_one_event_that_names_no_record(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm, commitment_date=MARKER)
    agent = await _agent(chart, *ALL_ODOO)
    anna = await chart.acme.person("anna@acme.test", agent.department_id)
    oscar = await chart.acme.agent(agent.department_id, is_tenant_assistant=True)
    told = {
        "tool": "search_records",
        "connection": "odoo",
        "query": "quotes_and_orders",
        "outcome": "ok",
    }
    ours, hers = {**told, "login": "organisation"}, {**told, "login": "own"}
    # What is only listed or refused is no call.
    await _offered(chart, anna, firm)
    await _run(chart, anna, firm, "no_such_query")
    assert await _audited(chart) == []
    await _run(chart, anna, firm)
    await _run(chart, AUTOMATIC, firm, agent=agent)
    await _run(chart, anna, firm, agent=agent)
    await chart.acme.credential(owner=anna)
    await _run(chart, anna, firm, agent=oscar)
    chart.bridge.fails = RuntimeError(MARKER)
    await _run(chart, anna, firm)
    events = await _audited(chart)
    assert {(e.category, e.action, e.decision) for e in events} == {
        ("tool_action", "world.query", "allow")
    }
    member = {"on_behalf_of": str(anna)}
    assert [(e.actor_type, e.actor_id, e.resource) for e in events] == [
        ("operator", anna, ours),
        ("agent", agent.id, ours),
        ("agent", agent.id, ours | member),
        ("agent", oscar.id, hers | member),
        ("operator", anna, {**hers, "outcome": "unreachable"}),
    ]
    assert {e.responsible_id for e in events if e.actor_type == "operator"} == {"anna@acme.test"}
    number = await _number(chart, firm)
    kept = "".join(repr(vars(e)) for e in events)
    assert not any(one in kept for one in (MARKER, "Solar21", "S1", str(firm), f"'{number}'"))


async def test_no_session_is_held_while_the_system_is_asked(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    await _person(chart, "anna", *ALL_ODOO)
    held = []

    async def look() -> None:
        held.append(get_engine().pool.checkedout())  # type: ignore[attr-defined]

    chart.bridge.meanwhile = look
    path = f"/things/{firm}/queries/quotes_and_orders"
    answer = await _call(chart, "POST", path, "anna@acme.test")
    assert answer.status_code == 200, answer.text
    assert held == [0]


async def test_no_session_is_held_while_a_query_is_counted_or_a_login_checked(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    await _person(chart, "anna", *ALL_ODOO)
    held: dict[str, int] = {}

    def look(where: str) -> None:
        held[where] = get_engine().pool.checkedout()  # type: ignore[attr-defined]

    async def count(*_: Any, **__: Any) -> None:
        look("count")

    async def validator(*_: Any, **__: Any) -> Any:
        async def validate(_: Any) -> None:
            look("login")
            raise CredentialCheckFailed(None, reason="auth")

        return validate

    monkeypatch.setattr("oc8.world.asking.take_within", count)
    monkeypatch.setattr("oc8.credentials.service._load_validator", validator)
    monkeypatch.setattr("oc8.credentials.service._guard_url_fields", lambda *_: look("address"))
    chart.bridge.fails = McpToolError(MARKER)
    path = f"/things/{firm}/queries/quotes_and_orders"
    answer = await _call(chart, "POST", path, "anna@acme.test")
    assert answer.json()["problem"] == "login_refused"
    assert held == {"count": 0, "address": 0, "login": 0}


async def test_a_validator_that_does_not_load_is_no_refused_login(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await _person(chart, "anna", *ALL_ODOO)

    async def broken(*_: Any, **__: Any) -> Any:
        raise ImportError(MARKER)

    monkeypatch.setattr("oc8.credentials.service._load_validator", broken)
    chart.bridge.fails = McpToolError(MARKER)
    found = await _run(chart, anna, firm)
    assert isinstance(found, QueryResult) and found.problem == "unreachable"


async def test_how_often_a_person_asks_is_limited(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.world.asking.QUERIES_PER_WINDOW", 2, raising=False)
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    for name in ("anna", "ben"):
        await _person(chart, name, *ALL_ODOO)
    path = f"/things/{firm}/queries/quotes_and_orders"
    # Also what there is not: the answer tells nothing of it.
    nowhere = f"/things/{uuid.uuid4()}/queries/quotes_and_orders"
    answers = [await _call(chart, "POST", p, "anna@acme.test") for p in (path, nowhere, path)]
    assert [one.status_code for one in answers] == [200, 404, 429]
    assert 1 <= int(answers[-1].headers["Retry-After"]) <= 60
    assert (await _call(chart, "POST", nowhere, "anna@acme.test")).text == answers[-1].text
    assert (await _call(chart, "POST", path, "ben@acme.test")).status_code == 200


async def test_an_answer_says_what_it_was_made_from(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    anna = await _person(chart, "anna", "contacts", "sales")
    found, none = await _run(chart, anna, firm), await _run(chart, anna, firm, "open_invoices")
    released = {chart.entry("contacts"), chart.entry("sales")}
    assert isinstance(found, QueryResult)
    assert found.made_from == none.made_from == released and not found.by_own_login
    # That there is nothing is an answer from all that may be seen.
    ben = await _person(chart, "ben", "contacts", "sales", "support")
    chart.bridge.records["sale.order"] = []
    assert (await _run(chart, ben, firm)).made_from == released | {chart.entry("support")}
    # An own login decided it: the person's alone.
    await chart.acme.credential(owner=anna)
    await _holds(chart, firm)
    hers = f"{chart.keys['odoo']}:member:{anna}"
    found = await _run(chart, anna, firm)
    assert isinstance(found, QueryResult) and found.by_own_login
    assert found.made_from == {chart.entry("contacts"), hers}
    assert OUTSIDE_WORDS not in found.made_from


# ------------------------------------------------------------------- the system map


async def _map(chart: Chart, who: Any, **asked: Any) -> dict[str, tuple[list[str], list[str]]]:
    found = await _whole_map(chart, who, **asked)
    return {one.system: (one.holds_kinds, one.holds_areas) for one in found.systems}


async def test_the_system_map_has_only_what_the_asker_reaches(chart: Chart) -> None:
    await chart.on("desk")
    anna = await _person(chart, "anna", "contacts", "accounting")
    kinds = ["address", "company", "credit_note", "invoice", "person"]
    assert await _map(chart, anna) == {"odoo": (kinds, ["accounting", "contacts"])}
    ben = await _in_team(chart, "ben", _switched_on("desk"), desk={"all"})
    assert (await _map(chart, ben)).keys() == {"desk"}
    assert await _map(chart, chart.acme.admin) == {}


async def test_what_an_own_login_opens_is_not_told_and_nobody_is_asked(chart: Chart) -> None:
    """The entry is of what the system can hold, and says that a login decides."""
    anna = await _person(chart, "anna", "contacts")
    [entry] = (await _whole_map(chart, anna)).systems
    assert entry.holds_areas == ["contacts"] and not entry.by_own_login
    login = await chart.acme.credential(owner=anna)
    told = []
    # One kind, all of them, a system that is away, and another database.
    for records in ({"sale.order": []}, {kind: [] for kind in ENTITIES}, {}):
        await chart.forget()
        chart.bridge.records = dict(records)
        chart.bridge.fails = None if records else TimeoutError()
        told.append(await _whole_map(chart, anna))
    assert told[0] == told[1] == told[2] and not chart.bridge.calls
    [entry] = told[0].systems
    assert entry.by_own_login and entry.holds_areas == sorted(ALL_ODOO)
    assert entry.on_map == entry.holds_kinds
    other = {"url": "https://odoo.acme.test", "database": "far", "username": "anna"}
    await chart.acme.change(m.Credential, login, field_values=other)
    [there] = (await _whole_map(chart, anna)).systems
    assert there.by_own_login and there.holds_areas == entry.holds_areas and there.on_map == []
    # Not without her word.
    assert await _map(chart, anna, own_login=False) == {}


async def test_the_list_marks_a_run_with_nothing_it_did_not_read(chart: Chart) -> None:
    """It holds no data: with the marks of an area its reader could not be a colleague."""
    await _connected(chart, "jira_mcp", "jira_login", url="https://acme.atlassian.net")
    team = await chart.acme.team("Agents", frame=_switched_on("odoo", "jira"))
    await chart.acme.release(team, "odoo", {"contacts"})
    agent = await chart.acme.agent(team)
    found = await _whole_map(chart, AUTOMATIC, agent=agent)
    assert {one.system: one.holds_areas for one in found.systems} == {
        "jira": ["all"],
        "odoo": sorted(ALL_ODOO),
    }
    assert found.made_from == {chart.entry("contacts")}


def _switched_on(*systems: str, **tool: Any) -> dict[str, Any]:
    on = {"enabled": True, "read": True, **tool}
    return {"tools": {system: on for system in systems}}


async def _connected(chart: Chart, capa: str, login_type: str, **values: str) -> uuid.UUID:
    """A system that is in use, and not switched on for the map."""
    acme = chart.acme
    await enable_plugin_row(acme.app_session, acme.tenant, capa)
    conn = odoo(acme.tenant, capa)
    conn.connected = True
    await acme.system(conn)
    login = await acme.credential(**values)
    await acme.change(m.Credential, login, credential_type=login_type)
    return conn.id


async def _in_team(chart: Chart, name: str, frame: dict[str, Any], **areas: set[str]) -> uuid.UUID:
    team = await chart.acme.team(f"Team of {name}", frame=frame)
    for system, released in areas.items():
        await chart.acme.release(team, system, released)
    return await chart.acme.person(f"{name}@acme.test", team)


async def _whole_map(chart: Chart, who: Any, **asked: Any) -> ways.SystemMap:
    asker = who if isinstance(who, Asker) else Asker("person", who)
    asked = {"agent": None, "run": None, "own_login": True, **asked}
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return await system_map(db, asker=asker, **asked)


async def test_a_system_the_map_does_not_know_is_listed_too(chart: Chart) -> None:
    await _connected(chart, "desk_mcp", "desk_login")
    await _connected(chart, "jira_mcp", "jira_login", url="https://acme.atlassian.net")
    every = _switched_on("odoo", "desk", "jira")
    anna = await _in_team(chart, "anna", every, odoo={"contacts"}, desk={"all"}, jira={"all"})
    found = await _whole_map(chart, anna)
    kinds = ["address", "company", "person"]
    desk, jira, odoo_ = {one.system: one for one in found.systems}.values()
    assert (desk.system, desk.holds_areas, desk.on_map) == ("desk", ["all"], [])
    assert {"company", "invoice", "order"} <= set(desk.holds_kinds)
    # Nothing but its areas is declared.
    assert jira == ways.SystemEntry("jira", [], ["all"], [], False)
    assert odoo_ == ways.SystemEntry("odoo", kinds, ["contacts"], kinds, False)
    assert found.made_from == {chart.entry("contacts")}


@pytest.mark.parametrize(
    "why", ["not released", "switched off", "no right", "ask first", "off for all"]
)
async def test_a_system_out_of_reach_is_missing_without_a_word(chart: Chart, why: str) -> None:
    frame = _switched_on("odoo", "desk")
    if why == "switched off":
        frame["tools"]["desk"] = {"enabled": False, "read": True}
    if why == "no right":
        frame["tools"]["desk"] = {"enabled": True, "modify": True}
    if why == "ask first":
        frame["tools"]["desk"] = {**frame["tools"]["desk"], **_ACTION}
    areas = {"odoo": {"contacts"}, "desk": set() if why == "not released" else {"all"}}
    anna = await _in_team(chart, "anna", frame, **areas)
    before = await _whole_map(chart, anna)
    assert [one.system for one in before.systems] == ["odoo"]
    await _connected(chart, "desk_mcp", "desk_login")
    if why == "off for all":
        async with chart.acme.app_session(chart.acme.tenant) as db:
            capa = await db.scalar(select(m.Capa.id).where(m.Capa.name == "desk_mcp"))
            [row] = await db.scalars(
                select(m.CapaInstallation).where(m.CapaInstallation.capa_id == capa)
            )
            row.status = "disabled"
    assert await _whole_map(chart, anna) == before
    # An administrator by role reaches nothing by that.
    assert (await _whole_map(chart, chart.acme.admin)).systems == []


async def test_a_mapped_system_switched_off_for_somebody_is_missing(chart: Chart) -> None:
    anna = await _in_team(chart, "anna", {}, odoo={"contacts"})
    assert (await _whole_map(chart, anna)).systems == []
    await chart.acme.credential(owner=anna)
    assert (await _whole_map(chart, anna)).systems == []


async def test_an_own_login_opens_a_system_nothing_is_released_of(chart: Chart) -> None:
    await _connected(chart, "jira_mcp", "jira_login", url="https://acme.atlassian.net")
    anna = await _in_team(chart, "anna", _switched_on("jira"))
    ben = await _in_team(chart, "ben", _switched_on("jira"))
    login = await chart.acme.credential(owner=anna, url="https://acme.atlassian.net")
    await chart.acme.change(m.Credential, login, credential_type="jira_login")
    found = await _whole_map(chart, anna)
    assert [one.system for one in found.systems] == ["jira"] and found.by_own_login
    assert found.systems[0].by_own_login
    assert (await _whole_map(chart, ben)).systems == []
    assert (await _whole_map(chart, anna, own_login=False)).systems == []


async def test_the_system_map_of_an_agent_keeps_to_its_rules(chart: Chart) -> None:
    await _connected(chart, "jira_mcp", "jira_login", url="https://acme.atlassian.net")
    team = await chart.acme.team("Agents", frame=_switched_on("odoo", "jira"))
    await chart.acme.release(team, "odoo", {"contacts", "accounting"})
    await chart.acme.release(team, "jira", {"all"})
    agent = await chart.acme.agent(team)
    anna = await chart.acme.person("anna@acme.test", team)

    async def areas(who: Any) -> dict[str, list[str]]:
        found = await _whole_map(chart, who, agent=agent)
        return {one.system: one.holds_areas for one in found.systems}

    assert await areas(anna) == {"odoo": ["accounting", "contacts"], "jira": ["all"]}
    # What it answers outside people with was not released.
    assert await areas(OUTSIDE) == {} == await areas(UNIDENTIFIED)
    never = {"scope": {"connection": "jira"}, "conditions": [], "state": "never"}
    await _rule(chart, agent, _rules(_when("model", "account.move", "never"), never))
    assert await areas(anna) == {"odoo": ["contacts"]}


async def test_somebodys_own_agent_tells_nobody_else_what_it_reaches(chart: Chart) -> None:
    anna = await _in_team(chart, "anna", _switched_on("odoo"))
    own = {"kind": "personal", "owner_member_id": chart.acme.admin}
    closed = {"closed": True, **_switched_on("odoo")}
    mine = await chart.acme.team("Mine", frame=closed, **own)
    hers = await chart.acme.agent(mine)
    await chart.acme.credential(owner=anna)
    for who in (anna, AUTOMATIC):
        assert (await _whole_map(chart, who, agent=hers)).systems == []
    await chart.acme.change(m.Department, mine, owner_member_id=anna)
    assert [one.system for one in (await _whole_map(chart, anna, agent=hers)).systems] == ["odoo"]


async def test_a_query_with_another_tool_is_not_offered(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody declares how its answer reads."""
    firm = await chart.ref("Solar21")
    anna = await _person(chart, "anna", *ALL_ODOO)

    def with_another_tool(conn: m.McpConnection) -> Any:
        found = mapped(conn)
        assert found is not None
        declared, world = found
        first, *rest = world.queries
        queries = [first.model_copy(update={"tool": "search_all_records"}), *rest]
        return declared, world.model_copy(update={"queries": queries})

    monkeypatch.setattr(ways, "mapped", with_another_tool)
    monkeypatch.setattr(ways._Asking, "allows", _yes)
    assert await _offered(chart, anna, firm) == EVERY[1:]


async def _yes(*_: Any) -> bool:
    return True


# ----------------------------------------------------------------------- the pointer


async def _pointer(chart: Chart, who: uuid.UUID, ref: uuid.UUID) -> ways.Pointer:
    async with chart.asks(who) as (db, sight):
        assert ref in await visible_refs(db, sight, [ref])
        return (await pointers(db, sight, [ref]))[ref]


async def test_a_pointer_says_how_to_reach_a_record(chart: Chart) -> None:
    login = {"credential_id": chart.acme.login}
    await chart.acme.change(m.WorldSource, chart.sources["odoo"], **login)
    bill = await chart.ref("INV1", "account.move")
    anna = await chart.person("anna", *ALL_ODOO)
    number = await _number(chart, bill)
    found = await _pointer(chart, anna, bill)
    assert (found.system, found.entity, found.record_id) == ("odoo", "account.move", str(number))
    assert found.url == f"https://odoo.acme.test/web#id={number}&model=account.move&view_type=form"
    assert found.tool == "get_record"
    fields = found.arguments.pop("fields")
    assert found.arguments == {"model": "account.move", "record_id": number}
    assert "amount_total" in fields and "partner_share" not in fields
    # With an own login, by the address of that one.
    ben = await chart.person("ben")
    await chart.acme.credential(owner=ben)
    await chart.opens(bill)
    await chart.acme.change(m.WorldSource, chart.sources["odoo"], credential_id=None)
    assert (await _pointer(chart, ben, bill)).url == found.url
    # And none by a guess where nobody can say the address.
    assert (await _pointer(chart, anna, bill)).url is None


async def test_many_pointers_cost_what_one_does(chart: Chart) -> None:
    refs = [await chart.ref(f"Firm {n}") for n in range(6)]
    anna = await _person(chart, "anna", *ALL_ODOO)
    async with chart.asks(anna) as (db, sight):
        assert len(await pointers(db, sight, refs)) == 6
        cost = []
        for some in (refs[:1], refs):
            with statements() as made:
                assert len(await pointers(db, sight, some)) == len(some)
            cost.append(len(made))
    assert cost[0] == cost[1]


async def test_a_pointer_takes_no_example_address(chart: Chart) -> None:
    """The capa has one for whoever leaves the field empty."""
    login = chart.acme.login
    await chart.acme.change(m.Credential, login, field_values={"database": "acme"})
    async with chart.acme.app_session(chart.acme.tenant) as db:
        place = place_of(
            await db.get_one(m.McpConnection, chart.acme.conn.id),
            await db.get_one(m.Credential, login),
        )
    source = chart.sources["odoo"]
    await chart.acme.change(m.WorldSource, source, target=place, credential_id=login)
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", *ALL_ODOO)
    assert (await _pointer(chart, anna, firm)).url is None


async def test_a_pointer_has_no_link_where_the_capa_gives_none(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    login = {"credential_id": chart.acme.login}
    await chart.acme.change(m.WorldSource, chart.sources["odoo"], **login)
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", *ALL_ODOO)
    assert (await _pointer(chart, anna, firm)).url

    def without(plugin: str, key: str) -> Any:
        declared = resolve_tool_pack_connection(plugin, key)
        assert declared is not None and declared.record_url is not None
        models = {k: v for k, v in declared.record_url.models.items() if k != "res.partner"}
        spec = declared.record_url.model_copy(update={"models": models})
        return declared.model_copy(update={"record_url": spec})

    monkeypatch.setattr("oc8.capas.discovery.resolve_tool_pack_connection", without)
    bare = await _pointer(chart, anna, firm)
    assert bare.url is None and bare.tool == "get_record"


# --------------------------------------------------------------------- the endpoints


async def test_the_endpoints_send_no_word_of_what_an_answer_was_made_from(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    await _person(chart, "anna", "contacts", "sales")
    who = "anna@acme.test"
    systems = await _call(chart, "GET", "/systems", who)
    kinds = ["address", "company", "deal", "order", "person"]
    areas = ["contacts", "sales"]
    entry = {"system": "odoo", "holdsKinds": kinds, "holdsAreas": areas, "onMap": kinds}
    listed = [{**entry, "byOwnLogin": False}]
    assert systems.json() == {"systems": listed, "byOwnLogin": False}
    queries = await _call(chart, "GET", f"/things/{firm}/queries", who)
    [query] = queries.json()["queries"]
    assert query == {
        "key": "quotes_and_orders",
        "label": "Quotes and orders",
        "labelTranslations": {"de": "Angebote und Aufträge"},
        "kind": "order",
    }
    answer = await _call(chart, "POST", f"/things/{firm}/queries/quotes_and_orders", who)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert [row["record"] for row in body.pop("rows")] == ["1"] and body.pop("columns")
    assert body == {
        "system": "odoo",
        "kind": "order",
        **{"more": False, "capped": False, "problem": None, "silent": [], "byOwnLogin": False},
    }
    for one in (systems, queries, answer):
        assert "madeFrom" not in one.text and "made_from" not in one.text


async def test_an_answer_reads_as_the_facts_of_a_record_do(chart: Chart) -> None:
    login = {"credential_id": chart.acme.login}  # else there are no links
    await chart.acme.change(m.WorldSource, chart.sources["odoo"], **login)
    firm = await chart.ref("Solar21")
    of = {"partner_id": await _number(chart, firm), "currency_id": [1, "EUR"]}
    first = {"id": 7, "name": "S7", "state": "sale", "amount_total": 12.5, **of}
    second = {"id": 8, "name": "S8", "state": "odd", "amount_total": 0, **of}
    chart.bridge.records["sale.order"] = [
        {**first, "date_order": "2026-01-02 10:00:00", "commitment_date": "2026-02-01 00:00:00"},
        {**second, "date_order": "2026-01-01 10:00:00", "commitment_date": False},
    ]
    await _person(chart, "anna", *ALL_ODOO)
    path = f"/things/{firm}/queries/quotes_and_orders"
    body = (await _call(chart, "POST", path, "anna@acme.test")).json()
    assert [(one["key"], one["label"], one["type"]) for one in body["columns"]] == [
        ("name", "Number", "text"),
        ("state", "Status", "text"),
        ("date_order", "Order date", "date"),
        ("commitment_date", "Delivery date", "date"),
        ("amount_total", "Total", "money"),
    ]
    assert all(one["labelTranslations"]["de"] for one in body["columns"])
    rows = {row["record"]: row for row in body["rows"]}
    assert rows.keys() == {"7", "8"}
    assert "id=7" in rows["7"]["url"] and "sale.order" in rows["7"]["url"]
    plain = {"valueLabel": None, "valueLabelTranslations": {}, "currency": None}
    assert rows["7"]["cells"] == [
        {**plain, "value": "S7"},
        {
            **{"value": "sale", "valueLabel": "Sales order", "currency": None},
            "valueLabelTranslations": {"de": "Auftrag"},
        },
        {**plain, "value": "2026-01-02T10:00:00+00:00"},
        {**plain, "value": "2026-02-01T00:00:00+00:00"},
        {**plain, "value": 12.5, "currency": "EUR"},
    ]
    # Nothing is said of what the capa has no word for, and an empty one keeps its place.
    assert rows["8"]["cells"][1] == {**plain, "value": "odd"}
    assert rows["8"]["cells"][3] == {**plain, "value": None}
    assert rows["8"]["cells"][4]["value"] == 0


async def test_a_column_without_a_word_of_the_capa_has_its_own_name(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm, amount_total="a lot")
    anna = await _person(chart, "anna", *ALL_ODOO)
    found = await _run(chart, anna, firm)
    assert isinstance(found, QueryResult)
    # What is no amount is not said to be one.
    assert [one.type for one in found.columns if one.key == "amount_total"] == ["text"]
    records = [{"id": 1, "state": "sale", "currency_id": [1, "EUR"]}]
    columns, [cells] = NO_LOOK.table("sale.order", ["state", "currency_id"], records)
    assert [(one.label, one.type) for one in columns] == [
        ("state", "text"),
        ("currency_id", "text"),
    ]
    assert [(one.value, one.value_label) for one in cells] == [("sale", None), ("EUR", None)]


async def test_the_columns_are_there_without_a_row(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    chart.bridge.records["sale.order"] = []
    anna = await _person(chart, "anna", *ALL_ODOO)
    found = await _run(chart, anna, firm)
    assert isinstance(found, QueryResult) and not found.rows
    assert [one.label for one in found.columns][:2] == ["Number", "Status"]


async def test_the_endpoints_refuse_all_alike(chart: Chart) -> None:
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    await _person(chart, "anna", "contacts")
    who = "anna@acme.test"
    refused = [
        await _call(chart, "GET", f"/things/{ref}/queries", who) for ref in (order, uuid.uuid4())
    ]
    refused += [
        await _call(chart, "POST", f"/things/{ref}/queries/{key}", who)
        for ref, key in (
            (firm, "open_invoices"),
            (firm, "no_such_query"),
            (order, "open_invoices"),
            (uuid.uuid4(), "open_invoices"),
        )
    ]
    # An administrator by role sees no more.
    refused.append(await _call(chart, "GET", f"/things/{firm}/queries"))
    assert {(one.status_code, one.text) for one in refused} == {
        (404, '{"detail":{"code":"nothing_to_see"}}')
    }


async def test_core_names_no_vendor() -> None:
    root = Path(oc8.__file__).parent
    vendors = re.compile(r"odoo|res\.partner|sale\.order|account\.move|salesforce|hubspot", re.I)
    files = [*sorted((root / "world").glob("*.py")), root / "api/v1/world.py"]
    assert root / "world/ways.py" in files
    assert not [path.name for path in files if vendors.search(path.read_text())]
