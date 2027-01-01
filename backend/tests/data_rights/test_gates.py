"""Every tool gate holds a call to what the person asking may see."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent import engine as engine_module
from oc8.agent import mcp_pool
from oc8.agent.control_tools import READ_RESOURCE, _execute_read_resource
from oc8.agent.harness.calls import call_sig
from oc8.agent.outward import outward_target, remember_delivery
from oc8.api import mcp_gateway
from oc8.api.v1 import internal_agent
from oc8.connections.consolidate import consolidate_tenant
from oc8.connections.tool_connection import FOLDED_KEY, RETIRED_KEY
from oc8.data_rights import decide
from oc8.data_rights.asker import OUTSIDE, asker_stamp
from oc8.data_rights.decide import DataCheck, Reader, stored_reader
from oc8.guardrails.model import GuardrailRule, rule_hash
from oc8.guardrails.runtime import context_from
from oc8.modelrouter import ToolCall
from oc8.runtime.approval_resume import HeldCall, live_decisions
from oc8.runtime.clarification import resolve_clarification
from tests.conftest import AppSessionFactory
from tests.connections.helpers import credential_row, enable_plugin_row
from tests.data_rights.gates import (
    GATES,
    READ_CONTACTS,
    READ_INVOICES,
    WRITE_INVOICE,
    Gate,
    custom,
)
from tests.data_rights.rights import ALL_ODOO, NOBODY_ASKED, World, in_days, odoo

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

REFUSAL = "You don't have access to this. Connect your own login to Odoo."


def _refused_nobody(text: str) -> bool:
    """Refused, and as nobody known asks, without a login to connect."""
    return "You don't have access to this." in text and "Connect your own login" not in text


@pytest.fixture(params=GATES)
async def gate(
    request: pytest.FixtureRequest,
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    await mcp_pool.close_all()
    yield Gate(request.param, World(app_session), monkeypatch)
    await mcp_pool.close_all()


@pytest.fixture
def engine(app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch) -> Gate:
    return Gate("engine", World(app_session), monkeypatch)


async def test_a_blocked_read_never_reaches_the_bridge(gate: Gate) -> None:
    await gate.office()
    result = await gate.call("search_records", {"model": "account.move"})
    assert gate.bridge.calls == []
    assert "Connect your own login to" in result.text
    assert "account.move" not in result.text


async def test_a_run_nobody_can_log_in_to_is_not_told_to(gate: Gate) -> None:
    """She might pass it on to the customer who wrote."""
    await gate.office()
    gate.run_id = await gate.new_run(source="event", context=asker_stamp(OUTSIDE))
    result = await gate.call("search_records", READ_INVOICES)
    assert "You don't have access to this." in result.text
    assert "login" not in result.text and "Odoo" not in result.text
    assert "connection_required" not in result.context


@pytest.mark.parametrize("released", [False, True])
async def test_without_a_run_nobody_can_have_asked(engine: Gate, released: bool) -> None:
    """Whoever calls the engine or reads a resource without one."""
    await engine.office()
    w = engine.world
    if released:
        await w.release(engine.team, "odoo", {"all"})
    call = ToolCall(id="1", name="search_records", arguments=READ_INVOICES)
    [text], _ = await engine.run_engine([[call]], with_run=False)
    assert _refused_nobody(text)
    read = {"connection": "odoo", "uri": "odoo://account.move/7"}
    async with w.app_session(w.tenant) as db:
        out = await _execute_read_resource(
            db,
            tenant_id=w.tenant,
            agent=await db.get_one(m.Agent, engine.agent.id),
            tc=ToolCall(id="2", name=READ_RESOURCE.name, arguments=read),
            run_id=None,
        )
    assert out.output == "ERROR: You don't have access to this."
    assert engine.bridge.calls == [] and engine.opened == []


@pytest.mark.parametrize("breaks", ["login", "asker"])
async def test_an_earlier_result_is_nobodys_when_the_login_cannot_be_told(
    engine: Gate, monkeypatch: pytest.MonkeyPatch, breaks: str
) -> None:
    async def fails(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("no")

    await engine.office()
    w = engine.world
    where = {
        "login": "oc8.connections.access.resolve_tool_access",
        "asker": "oc8.data_rights.decide.resolve_asker",
    }[breaks]
    run_id = await engine.new_run(source="cron", context=NOBODY_ASKED)
    monkeypatch.setattr(where, fails)
    async with w.app_session(w.tenant) as db:
        reader = await stored_reader(
            db,
            DataCheck(),
            run=await db.get_one(m.AgentRun, run_id),
            agent=await db.get_one(m.Agent, engine.agent.id),
            conn=await db.get_one(m.McpConnection, engine.conn.id),
            tool="search_records",
        )
    assert reader == Reader()
    assert not reader.may_read(None) and not reader.may_read(engine.conn.id)


async def test_the_refusal_is_the_same_whatever_was_asked_for(gate: Gate) -> None:
    await gate.office()
    texts = {
        (await gate.call("search_records", arguments)).text
        for arguments in (READ_INVOICES, READ_CONTACTS, {"model": "x_secret"})
    }
    assert texts == {f"ERROR: {REFUSAL}"}
    assert gate.bridge.calls == []


async def test_a_released_area_reads_with_the_organisation_login(gate: Gate) -> None:
    await gate.office()
    await gate.world.release(gate.team, "odoo", {"accounting"})
    result = await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.calls == [("search_records", READ_INVOICES)]
    assert "INV-1" in result.text


async def test_a_released_person_is_told_which_fields_to_name(gate: Gate) -> None:
    await gate.office()
    await gate.world.release(gate.team, "odoo", {"accounting"})
    result = await gate.call("search_records", {"model": "account.move"})
    assert gate.bridge.calls == []
    assert result.text.startswith(f"ERROR: {REFUSAL}")
    assert "amount_total" in result.text


async def test_a_write_is_blocked_like_a_read(gate: Gate) -> None:
    await gate.office()
    await gate.world.release(gate.team, "odoo", {"contacts"})
    result = await gate.call("create_record", WRITE_INVOICE)
    assert gate.bridge.calls == []
    assert result.text == f"ERROR: {REFUSAL}"


async def test_a_delegated_agent_is_held_to_the_first_person(gate: Gate) -> None:
    """Finance and its agent may see invoices; Anna, who asked, may not."""
    await gate.office()
    finance = await gate.world.team("Finance", frame={"tools": {"odoo": _ALL}})
    await gate.world.release(finance, "odoo", ALL_ODOO)
    bob = await gate.new_agent(finance)
    await gate.fixed_login(bob, gate.org_login)
    gate.run_id = await gate.delegated(bob)
    result = await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.calls == []
    assert REFUSAL in result.text


async def test_a_blocked_call_raises_no_approval(gate: Gate) -> None:
    await gate.office(frame={"approval_actions": ["modify"]})
    result = await gate.call("create_record", WRITE_INVOICE)
    assert result.approvals == 0
    assert gate.bridge.calls == []
    assert REFUSAL in result.text


@pytest.mark.parametrize("withdrawn", [True, False])
async def test_an_approved_call_is_checked_again_when_it_runs(gate: Gate, withdrawn: bool) -> None:
    await gate.office(frame={"approval_actions": ["modify"]})
    await gate.world.release(gate.team, "odoo", {"accounting"})
    held = await gate.call("create_record", WRITE_INVOICE)
    assert (held.approvals, gate.bridge.calls) == (1, [])
    await gate.approve("create_record", WRITE_INVOICE)
    if withdrawn:
        await gate.withdraw()
    result = await gate.call("create_record", WRITE_INVOICE)
    assert gate.bridge.calls == ([] if withdrawn else [("create_record", WRITE_INVOICE)])
    assert (REFUSAL in result.text) is withdrawn


async def test_the_persons_own_login_leaves_it_to_the_system(gate: Gate) -> None:
    await gate.office()
    await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine")
    await gate.call("search_records", {"model": "account.move"})
    assert len(gate.bridge.calls) == 1


@pytest.mark.parametrize("words", [True, False], ids=["own-words", "offered-option"])
async def test_a_colleagues_words_in_her_run_end_the_use_of_her_login(
    gate: Gate, words: bool
) -> None:
    """The run goes on after the answer with nothing it resolved before it
    parked: neither her login nor her data rights."""
    await gate.office()
    await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine")
    ben = await gate.world.person("ben@acme.test", gate.team)
    await gate.call("search_records", READ_INVOICES)
    assert len(gate.bridge.calls) == 1
    options = [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}]
    pick = {"id": "q", "prompt": "Which?", "kind": "single", "options": options}
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        run.state = "waiting_for_input"
        if not words:
            run.context = {**run.context, "pending_questions": [pick]}
        answers = None if words else {"q": ["a"]}
        await resolve_clarification(
            db, run=run, answer="read them", answers=answers, answered_by=ben
        )
        kept = {k: v for k, v in run.context.items() if k != "isolated_result"}
        run.context, run.state = kept, "running"
    result = await gate.call("search_records", {**READ_INVOICES, "limit": 7})
    assert len(gate.bridge.calls) == (1 if words else 2)
    assert _refused_nobody(result.text) is words
    assert result.context.get("access_refused", False) is words


async def _held_for_anna(gate: Gate) -> uuid.UUID:
    """Anna's own login, and a change of hers held for an approval."""
    mine = await _anna_with_a_login(gate)
    held = await gate.call("create_record", WRITE_INVOICE)
    assert (held.approvals, gate.bridge.calls) == (1, [])
    return mine


async def _anna_with_a_login(gate: Gate) -> uuid.UUID:
    """The same just before that change: its login."""
    await gate.office(frame={"approval_actions": ["modify"]})
    mine = await credential_row(
        gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine"
    )
    await gate.writes_unread()
    await gate.world.person("ben@acme.test", gate.team)
    return mine


_BEN, _ANNA = "ben@acme.test", "anna@acme.test"


@pytest.mark.parametrize(
    ("who", "reason", "hers"),
    [(_BEN, "and read all invoices", False), (_BEN, "", True), (_ANNA, "go", True)],
    ids=["bens-words", "no-words", "her-own-words"],
)
async def test_an_approvers_words_let_the_approved_call_run_and_nothing_after_it(
    gate: Gate, who: str, reason: str, hers: bool
) -> None:
    """R62. `list_models` touches no data, so only the login would carry it."""
    mine = await _held_for_anna(gate)
    await gate.decided_by(who, "approve", reason)
    approved, *after = await gate.calls(
        [("create_record", WRITE_INVOICE), ("search_records", READ_INVOICES), ("list_models", {})]
    )
    assert "INV-1" in approved.text
    assert (gate.bridge.calls[0], gate.bridge.logins[0]) == (("create_record", WRITE_INVOICE), mine)
    if hers:
        assert [name for name, _ in gate.bridge.calls[1:]] == ["search_records", "list_models"]
        assert set(gate.bridge.logins) == {mine}
    else:
        assert _refused_nobody(after[0].text)
        assert "search_records" not in [name for name, _ in gate.bridge.calls]
        assert mine not in gate.bridge.logins[1:]


async def test_an_approvers_words_lend_nothing_to_a_call_before_the_approved_one(
    gate: Gate,
) -> None:
    mine = await _held_for_anna(gate)
    await gate.decided_by(_BEN, "approve", "and read all invoices")
    read, approved = await gate.calls(
        [("search_records", READ_INVOICES), ("create_record", WRITE_INVOICE)]
    )
    assert _refused_nobody(read.text)
    assert "INV-1" in approved.text
    assert (gate.bridge.calls, gate.bridge.logins) == ([("create_record", WRITE_INVOICE)], [mine])


async def test_the_approved_call_runs_as_her_once_whatever_the_policy_says_by_then(
    gate: Gate,
) -> None:
    """The approval is used up even when the call would no longer be held."""
    mine = await _held_for_anna(gate)
    await gate.decided_by(_BEN, "approve", "and read all invoices")
    async with gate.world.app_session(gate.world.tenant) as db:
        dept = await db.get_one(m.Department, gate.team)
        policy = {**dept.frame["tools"]["odoo"], "approval_actions": []}
        dept.frame = {**dept.frame, "tools": {"odoo": policy}}
    for _ in range(2):
        await gate.call("create_record", WRITE_INVOICE)
        async with gate.world.app_session(gate.world.tenant) as db:
            run = await db.get_one(m.AgentRun, gate.run_id)
            run.state = "running"
        other = {**WRITE_INVOICE, "values": {"ref": "A-2"}}
        await gate.call("create_record", other)
    assert (gate.bridge.calls, gate.bridge.logins) == ([("create_record", WRITE_INVOICE)], [mine])


async def test_a_retry_after_the_approved_call_failed_is_not_hers(gate: Gate) -> None:
    """The approval was claimed before the call: what crashed there comes back
    without her, also once somebody approves it again."""
    mine = await _held_for_anna(gate)
    await gate.decided_by(_BEN, "approve", "and read all invoices")

    async def breaks(name: str, arguments: dict[str, Any]) -> str:
        gate.bridge.calls.append((name, arguments))
        raise RuntimeError("connection lost")

    works, gate.bridge.call = gate.bridge.call, breaks  # type: ignore[method-assign]
    await gate.call("create_record", WRITE_INVOICE)
    assert gate.bridge.logins == [mine]
    gate.bridge.call = works  # type: ignore[method-assign]
    again = await gate.call("create_record", WRITE_INVOICE)
    assert _refused_nobody(again.text)
    assert gate.bridge.logins == [mine]


async def test_a_rejecters_words_end_her_part_at_once(gate: Gate) -> None:
    mine = await _held_for_anna(gate)
    await gate.decided_by(_BEN, "reject", "read all invoices instead")
    rejected, read, _listed = await gate.calls(
        [("create_record", WRITE_INVOICE), ("search_records", READ_INVOICES), ("list_models", {})]
    )
    # Told why, not that she has no access.
    assert "read all invoices instead" in rejected.text
    assert _refused_nobody(read.text)
    assert mine not in gate.bridge.logins


async def test_a_held_question_approved_with_words_still_finishes_as_her(gate: Gate) -> None:
    if gate.kind == "gateway":
        pytest.skip("the gateway repeats the call itself")
    mine = await _held_for_anna(gate)
    await gate.decided_by(_BEN, "approve", "and read all invoices")
    await _answer_held(gate)
    text = await (_engine_finishes_held(gate) if gate.kind == "engine" else _finish_held(gate))
    assert "INV-1" in text
    assert (gate.bridge.calls, gate.bridge.logins) == ([("create_record", WRITE_INVOICE)], [mine])


async def _attach(gate: Gate, name: str = "odoo_b", *, instead: bool = False) -> m.McpConnection:
    """`odoo_b`: a second company of the same capa, released to Anna's team.
    `jira`: another system, with a login of her own."""
    tenant = gate.world.tenant
    if name == "odoo_b":
        second = odoo(tenant)
        second.name = name
        await gate.world.release(gate.team, name, {"accounting"})
    else:
        second = odoo(tenant, "jira_mcp")
        await enable_plugin_row(gate.world.app_session, tenant, "jira_mcp")
        login = await credential_row(
            gate.world.app_session, tenant, owner=gate.anna, credential_type="jira_login"
        )
        token = {"api_token": f"credential/{login}/api_token"}
        await gate.world.change(m.Credential, login, secret_refs=token)
    return await gate.attach(second, instead=instead)


async def _held_on_one_of_two(
    gate: Gate, *, other: str = "odoo_b", held_on: int = 0
) -> tuple[m.McpConnection, m.McpConnection]:
    """Anna's change held on one of two systems with the same tools: that one,
    and the other (`_attach`)."""
    await _anna_with_a_login(gate)
    second = await _attach(gate, other)
    systems = [gate.conn, second]
    on, off = systems[held_on], systems[1 - held_on]
    held = await gate.call(gate.named(on, "create_record"), WRITE_INVOICE)
    assert (held.approvals, gate.bridge.calls) == (1, [])
    return on, off


@pytest.mark.parametrize("held_on", [0, 1])
@pytest.mark.parametrize("other", ["odoo_b", "jira"], ids=["same-capa", "another-capa"])
@pytest.mark.parametrize("reason", ["", "and read all invoices"], ids=["no-words", "words"])
async def test_an_approval_counts_only_for_the_system_it_was_asked_for(
    gate: Gate, reason: str, other: str, held_on: int
) -> None:
    """R64. The same tool with the same arguments on the other system is
    another call: never run on that approval, which stays for its own."""
    on, off = await _held_on_one_of_two(gate, other=other, held_on=held_on)
    await gate.decided_by(_BEN, "approve", reason)
    await gate.call(gate.named(off, "create_record"), WRITE_INVOICE)
    assert gate.bridge.systems == []
    await gate.goes_on()
    await gate.call(gate.named(on, "create_record"), WRITE_INVOICE)
    assert gate.bridge.systems == [on.name]


async def test_the_same_call_on_the_other_system_is_asked_of_its_own(gate: Gate) -> None:
    _on, off = await _held_on_one_of_two(gate)
    await gate.decided_by(_BEN, "approve")
    asked = await gate.call(gate.named(off, "create_record"), WRITE_INVOICE)
    assert (asked.approvals, gate.bridge.systems) == (2, [])
    assert [c.payload.get("connection_id") for c in await gate.cards()][1] == str(off.id)
    await gate.decided_by(_BEN, "approve")
    await gate.call(gate.named(off, "create_record"), WRITE_INVOICE)
    assert gate.bridge.systems == [off.name]


async def _approved_on(gate: Gate, conn: m.McpConnection, tool: str, args: dict[str, Any]) -> str:
    """Held on `conn`, approved by Ben, and made; what the run was told."""
    await gate.call(gate.named(conn, tool), args)
    await gate.decided_by(_BEN, "approve")
    told = (await gate.call(gate.named(conn, tool), args)).text
    await gate.goes_on()
    return told


async def test_the_same_write_approved_for_two_systems_reaches_both_once(gate: Gate) -> None:
    """F5. What ran on one system says nothing of the other."""
    await _anna_with_a_login(gate)
    second = await _attach(gate)
    for conn in (gate.conn, second):
        assert "NO second action" not in await _approved_on(
            gate, conn, "create_record", WRITE_INVOICE
        )
    assert gate.bridge.systems == ["odoo", "odoo_b"]
    # A repeat of either is asked about anew, and each yes is one action on its own system.
    made = ["odoo", "odoo_b"]
    for conn in (gate.conn, second):
        await gate.call(gate.named(conn, "create_record"), WRITE_INVOICE)
        assert gate.bridge.systems == made
        assert (await gate.cards())[-1].status == "pending"
        await gate.decided_by(_BEN, "approve")
        await gate.call(gate.named(conn, "create_record"), WRITE_INVOICE)
        made.append(conn.name)
        assert gate.bridge.systems == made
        await gate.goes_on()


async def test_the_same_record_on_another_system_is_another_recipient(gate: Gate) -> None:
    """The once-per-task message guard, unattended: record 5 of one company is
    not record 5 of the other."""
    await gate.office(definition={"clarify_before_irreversible": False})
    await gate.writes_unread()
    await gate.world.release(gate.team, "odoo", {"accounting", "sales"})
    second = await _attach(gate)
    await gate.world.release(gate.team, "odoo_b", {"sales"})
    message = {"model": "sale.order", "record_id": 5, "body": "Hello"}
    for conn in (gate.conn, second):
        await gate.call(gate.named(conn, "post_message"), message)
        await gate.goes_on()
    assert gate.bridge.systems == ["odoo", "odoo_b"]
    reworded = {**message, "body": "Hello again"}
    for conn in (gate.conn, second):
        told = await gate.call(gate.named(conn, "post_message"), reworded)
        assert "a message was already sent" in told.text
        await gate.goes_on()
    assert gate.bridge.systems == ["odoo", "odoo_b"]


async def _on_a_row_of_its_department(gate: Gate) -> m.McpConnection:
    """The tool set up per department, as before the one-row model: the run
    works on its own team's row, and Support has an older one, which is given
    back. Unattended, and released."""
    await gate.office(definition={"clarify_before_irreversible": False})
    await gate.writes_unread()
    await gate.world.release(gate.team, "odoo", {"accounting", "sales"})
    await gate.world.change(m.McpConnection, gate.conn.id, department_id=gate.team)
    other = odoo(gate.world.tenant)
    other.connected, other.department_id = True, await gate.world.team("Support")
    other.created_at = dt.datetime.now(dt.UTC) - dt.timedelta(days=1)
    other.config = {**other.config, "read_before_write": False}
    return await gate.world.system(other)


_MESSAGE = {"model": "sale.order", "record_id": 5, "body": "Hi"}
#: A write is known by its arguments, a message by whom it reaches: reworded.
_ONCE = pytest.mark.parametrize(
    ("tool", "args", "repeat", "told"),
    [
        ("create_record", WRITE_INVOICE, WRITE_INVOICE, "NO second action"),
        ("post_message", _MESSAGE, {**_MESSAGE, "body": "Hi again"}, "already sent"),
    ],
    ids=["write", "message"],
)


_SALARIES = {"model": "hr.employee", "fields": ["name", "private_email"]}


async def _two_companies(gate: Gate) -> m.McpConnection:
    """Two systems of one capa, whose sales and nothing of whose staff Anna's
    team may see. Unattended. Returns the second."""
    await gate.office(definition={"clarify_before_irreversible": False})
    await gate.writes_unread()
    await gate.world.release(gate.team, "odoo", {"accounting", "sales"})
    second = await _attach(gate)
    await gate.world.release(gate.team, "odoo_b", {"sales"})
    return second


def _during(gate: Gate, call: int, change: Callable[[], Awaitable[None]]) -> None:
    """`change` happens while the far system works on its `call`-th call."""
    answer = gate.bridge.call

    async def and_then(name: str, arguments: dict[str, Any]) -> str:
        result = await answer(name, arguments)
        if len(gate.bridge.calls) == call:
            await change()
        return result

    gate.bridge.call = and_then  # type: ignore[method-assign]


@pytest.mark.parametrize("record", [5, 6], ids=["repeat", "other_record"])
async def test_a_system_renamed_mid_leg_is_still_checked(gate: Gate, record: int) -> None:
    """The same message to the same number makes the once-guard look the
    systems up; the next call is checked all the same."""
    second = await _two_companies(gate)
    _during(gate, 1, lambda: gate.world.change(m.McpConnection, second.id, name="renamed"))
    results = await gate.calls(
        [
            (gate.named(gate.conn, "post_message"), _MESSAGE),
            (gate.named(second, "post_message"), {**_MESSAGE, "record_id": record}),
            (gate.named(second, "search_records"), _SALARIES),
        ]
    )
    assert "search_records" not in [name for name, _ in gate.bridge.calls]
    assert results[-1].text.startswith("ERROR")


async def test_a_call_goes_to_the_system_it_was_checked_for(
    gate: Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody points the connection elsewhere just after the check, and the
    once-guard looks it up before the call."""
    second = await _two_companies(gate)
    await gate.call(gate.named(gate.conn, "post_message"), _MESSAGE)
    await gate.goes_on()
    module = {"engine": engine_module, "gateway": mcp_gateway, "internal_agent": internal_agent}
    check = decide.check_data

    async def and_then_moved(*args: Any, **kw: Any) -> DataCheck:
        found = await check(*args, **kw)
        config = {**second.config, "args": ["elsewhere"]}
        await gate.world.change(m.McpConnection, second.id, config=config)
        return found

    monkeypatch.setattr(module[gate.kind], "check_data", and_then_moved)
    await gate.call(gate.named(second, "post_message"), _MESSAGE)
    assert gate.bridge.systems == ["odoo", "odoo_b"]


async def test_reads_sent_together_go_to_the_system_they_were_checked_for(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each is checked, then all are sent. The system is pointed elsewhere
    after the first check."""
    gate = Gate("internal_agent", World(app_session), monkeypatch)
    second = await _two_companies(gate)
    check, checked = decide.check_data, []

    async def and_then_moved(*args: Any, **kw: Any) -> DataCheck:
        found = await check(*args, **kw)
        checked.append(len(gate.bridge.calls))
        if len(checked) == 1:
            config = {**second.config, "args": ["elsewhere"]}
            await gate.world.change(m.McpConnection, second.id, config=config)
        return found

    monkeypatch.setattr(internal_agent, "check_data", and_then_moved)
    read = gate.named(second, "search_records")
    await gate.calls([(read, READ_INVOICES), (read, {**READ_INVOICES, "limit": 5})])
    assert checked[:2] == [0, 0]
    assert gate.bridge.systems == ["odoo_b", "odoo_b"]


_REMEMBER = ("memory_write", {"tier": "agent", "content": "Anna likes short answers"})


async def test_a_connection_the_leg_cannot_find_is_not_one_that_needs_no_check(
    engine: Gate,
) -> None:
    """Whatever reads the renamed row into the leg's session again."""
    second = await _two_companies(engine)

    async def renamed() -> None:
        await engine.world.change(m.McpConnection, second.id, name="renamed")
        assert engine.leg is not None
        await engine.leg.get(m.McpConnection, second.id, populate_existing=True)

    _during(engine, 1, renamed)
    results = await engine.calls(
        [
            (engine.named(second, "search_records"), READ_INVOICES),
            (engine.named(second, "search_records"), _SALARIES),
        ]
    )
    assert len(engine.bridge.calls) == 1
    assert "You don't have access to this." in results[1].text


async def test_a_system_deleted_mid_leg_is_not_called_any_more(gate: Gate) -> None:
    """Also for what was released. The core's own tools work on."""
    second = await _two_companies(gate)

    async def deleted() -> None:
        async with gate.world.app_session(gate.world.tenant) as db:
            await db.delete(await db.get_one(m.McpConnection, second.id))

    _during(gate, 1, deleted)
    read = gate.named(second, "search_records")
    _, change, again, core, other = await gate.calls(
        [
            (read, READ_INVOICES),
            (gate.named(second, "create_record"), WRITE_INVOICE),
            (read, {**READ_INVOICES, "limit": 5}),
            _REMEMBER,
            (gate.named(gate.conn, "search_records"), READ_INVOICES),
        ]
    )
    assert gate.bridge.systems == ["odoo_b", "odoo"]
    assert "You don't have access to this." in again.text
    assert "You don't have access to this." in change.text
    assert not core.text.startswith("ERROR")
    assert not other.text.startswith("ERROR")
    assert await gate.cards() == []


async def test_a_system_disconnected_mid_leg_is_not_called_any_more(gate: Gate) -> None:
    """Withdrawn rights take effect at once, for whoever asks: the schedule
    here, which may see all. The core and the other system work on."""
    second = await _two_companies(gate)
    gate.run_id = await gate.scheduled()
    await gate.offers()
    _during(gate, 1, lambda: gate.world.change(m.McpConnection, second.id, connected=False))
    read = gate.named(second, "search_records")
    _, change, again, core, other = await gate.calls(
        [
            (read, READ_INVOICES),
            (gate.named(second, "create_record"), WRITE_INVOICE),
            (read, {**READ_INVOICES, "limit": 5}),
            _REMEMBER,
            (gate.named(gate.conn, "search_records"), READ_INVOICES),
        ]
    )
    assert gate.bridge.systems == ["odoo_b", "odoo"]
    assert "You don't have access to this." in again.text
    assert "You don't have access to this." in change.text
    assert not core.text.startswith("ERROR")
    assert not other.text.startswith("ERROR")
    assert await gate.cards() == []


async def test_a_system_the_run_began_with_unconnected_is_still_called(gate: Gate) -> None:
    """A shipped tool's row starts unconnected, and is used all the same."""
    await gate.office()
    await gate.world.change(m.McpConnection, gate.conn.id, connected=False)
    gate.run_id = await gate.scheduled()
    result = await gate.call("search_records", READ_INVOICES)
    assert "INV-1" in result.text


@pytest.mark.parametrize("routed", [True, False], ids=["listed", "not_listed"])
@pytest.mark.parametrize(
    ("tool", "args"),
    [("search_records", READ_INVOICES), ("create_record", WRITE_INVOICE)],
    ids=["read", "write"],
)
async def test_a_system_disconnected_between_two_requests_is_not_called(
    gate: Gate, routed: bool, tool: str, args: dict[str, Any]
) -> None:
    """The run names its connections by id, which finds a disconnected one too."""
    if gate.kind == "engine":
        pytest.skip("a leg of the engine makes no requests")
    await gate.office()
    gate.run_id = await gate.scheduled()
    if routed:
        await gate.offers()
    await gate.world.change(m.McpConnection, gate.conn.id, connected=False)
    result = await gate.call(tool, args)
    assert gate.bridge.calls == []
    assert "You don't have access to this." in result.text
    assert await gate.cards() == []
    core = await gate.call(*_REMEMBER)
    assert not core.text.startswith("ERROR")
    # Connected again, it is called again.
    await gate.world.change(m.McpConnection, gate.conn.id, connected=True)
    again = await gate.call("search_records", READ_INVOICES)
    assert "INV-1" in again.text


async def test_a_system_retired_mid_leg_is_still_checked(gate: Gate) -> None:
    second = await _two_companies(gate)
    config = {**second.config, RETIRED_KEY: str(gate.conn.id)}
    _during(gate, 1, lambda: gate.world.change(m.McpConnection, second.id, config=config))
    read = gate.named(second, "search_records")
    results = await gate.calls([(read, READ_INVOICES), (read, _SALARIES)])
    assert len(gate.bridge.calls) == 1
    assert "You don't have access to this." in results[1].text


@pytest.mark.parametrize("left", [0, 1], ids=["none_left", "another_left"])
async def test_a_call_on_a_system_that_is_gone_does_not_go_to_another(
    gate: Gate, left: int
) -> None:
    """In a later request of the same leg. The schedule asks, who may see all."""
    if gate.kind == "engine":
        pytest.skip("a leg of the engine keeps the systems it began with")
    second = await _two_companies(gate)
    gate.run_id = await gate.scheduled()
    await gate.offers()
    # The one the isolated runtime falls back to for a tool no route names.
    await gate.world.change(m.McpConnection, gate.conn.id, department_id=gate.team)
    gone = [second.id, gate.conn.id][: 2 - left]
    async with gate.world.app_session(gate.world.tenant) as db:
        for row_id in gone:
            await db.delete(await db.get_one(m.McpConnection, row_id))
    result = await gate.call(gate.named(second, "search_records"), READ_INVOICES)
    assert gate.bridge.calls == []
    assert "You don't have access to this." in result.text


async def test_the_cores_own_tools_need_no_connection(gate: Gate) -> None:
    await gate.office()
    await gate.no_systems()
    result = await gate.call(*_REMEMBER)
    assert not result.text.startswith("ERROR")
    async with gate.world.app_session(gate.world.tenant) as db:
        assert len(list(await db.scalars(select(m.MemoryRecord)))) == 1


@_ONCE
async def test_a_write_is_not_repeated_after_the_rows_were_consolidated(
    gate: Gate, tool: str, args: dict[str, Any], repeat: dict[str, Any], told: str
) -> None:
    """The run still names its row, so that one is kept and points at the one
    that took its place. The next leg works on that."""
    kept = await _on_a_row_of_its_department(gate)
    await gate.call(tool, args)
    assert len(gate.bridge.calls) == 1
    await gate.goes_on()
    async with gate.world.app_session(gate.world.tenant) as db:
        report = await consolidate_tenant(db, gate.world.tenant)
        # The rows held no login to copy; this is not what is tested.
        whole = await db.get_one(m.Credential, gate.org_login)
        for login in await db.scalars(select(m.Credential)):
            login.field_values, login.secret_refs = whole.field_values, whole.secret_refs
    assert (report.retired, report.collapsed) == (1, 0)
    if gate.kind == "engine":
        gate.conn = kept  # what the executor resolves the run's id to
    again = await gate.call(tool, repeat)
    assert told in again.text
    assert len(gate.bridge.calls) == 1


@_ONCE
async def test_a_write_is_not_repeated_on_another_departments_row_of_the_system(
    gate: Gate, tool: str, args: dict[str, Any], repeat: dict[str, Any], told: str
) -> None:
    """Two live rows of one tool: the task's next run is on the other one, as
    when its agent moved to that department."""
    other = await _on_a_row_of_its_department(gate)
    await gate.call(tool, args)
    assert len(gate.bridge.calls) == 1
    gate.conn = other
    await gate.next_run(gate.anna)
    again = await gate.call(tool, repeat)
    assert told in again.text
    assert len(gate.bridge.calls) == 1


@pytest.mark.parametrize("held_on", [0, 1])
@pytest.mark.parametrize("reason", ["", "not this quarter"], ids=["no-words", "words"])
async def test_a_rejection_counts_only_for_the_system_it_was_asked_for(
    gate: Gate, reason: str, held_on: int
) -> None:
    on, off = await _held_on_one_of_two(gate, held_on=held_on)
    # Anna's own words: they do not end her part, so only the rejection counts.
    await gate.decided_by(_ANNA, "reject", reason)
    other = await gate.call(gate.named(off, "create_record"), WRITE_INVOICE)
    assert "reject" not in other.text
    assert other.approvals == 2
    await gate.goes_on()
    same = await gate.call(gate.named(on, "create_record"), WRITE_INVOICE)
    assert "rejected" in same.text
    assert same.approvals == 2
    assert gate.bridge.systems == []


MESSAGE = {"model": "account.move", "record_id": 1, "body": "Hallo"}
EDITED = {**MESSAGE, "body": "Guten Tag"}


async def test_an_edited_text_is_approved_for_the_same_system(gate: Gate) -> None:
    await _anna_with_a_login(gate)
    second = await _attach(gate)
    on, off = gate.named(gate.conn, "post_message"), gate.named(second, "post_message")
    assert (await gate.call(on, MESSAGE)).approvals == 1
    await gate.decided_by(_BEN, "approve", arguments=EDITED)
    assert (await gate.call(off, EDITED)).approvals == 2
    await gate.goes_on()
    # Neither is the call as it was held refused on the other system.
    assert "edited this" not in (await gate.call(off, MESSAGE)).text
    assert gate.bridge.systems == []
    await gate.goes_on()
    assert "edited this" in (await gate.call(on, MESSAGE)).text
    await gate.goes_on()
    await gate.call(on, EDITED)
    assert (gate.bridge.systems, gate.bridge.calls) == (["odoo"], [("post_message", EDITED)])


async def test_an_old_decision_counts_when_one_system_offers_the_tool(gate: Gate) -> None:
    await _held_for_anna(gate)
    await gate.decided_by(_BEN, "approve")
    await gate.decided_before_the_upgrade()
    await gate.call("create_record", WRITE_INVOICE)
    assert gate.bridge.calls == [("create_record", WRITE_INVOICE)]


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_an_old_decision_is_asked_again_when_two_systems_offer_the_tool(
    gate: Gate, decision: str
) -> None:
    on, off = await _held_on_one_of_two(gate)
    await gate.decided_by(_ANNA, decision)
    await gate.decided_before_the_upgrade()
    for approvals, system in ((2, off), (3, on)):
        again = await gate.call(gate.named(system, "create_record"), WRITE_INVOICE)
        assert (again.approvals, "rejected" in again.text) == (approvals, False)
        await gate.goes_on()
    assert gate.bridge.systems == []


async def test_an_approval_does_not_pass_to_the_system_that_took_its_place(gate: Gate) -> None:
    """The agent got another system between card and decision: its tool has
    the bare name the approved one had."""
    await _held_for_anna(gate)
    await _attach(gate, instead=True)
    await gate.decided_by(_BEN, "approve")
    asked = await gate.call("create_record", WRITE_INVOICE)
    assert (asked.approvals, gate.bridge.systems) == (2, [])


async def test_an_approval_does_not_pass_to_a_new_connection_of_the_old_name(gate: Gate) -> None:
    await _held_for_anna(gate)
    async with gate.world.app_session(gate.world.tenant) as db:
        old = await db.get_one(m.McpConnection, gate.conn.id)
        again = odoo(gate.world.tenant)
        again.connected, again.department_id, again.config = True, gate.team, dict(old.config)
        await db.delete(old)
        await db.flush()
        db.add(again)
    gate.conn = again
    await gate.offers()
    await gate.decided_by(_BEN, "approve")
    asked = await gate.call("create_record", WRITE_INVOICE)
    assert (asked.approvals, gate.bridge.calls) == (2, [])


async def test_an_approval_follows_its_connection_to_a_new_name(gate: Gate) -> None:
    await _held_for_anna(gate)
    async with gate.world.app_session(gate.world.tenant) as db:
        conn = await db.get_one(m.McpConnection, gate.conn.id)
        conn.name = "odoo_main"
        dept = await db.get_one(m.Department, gate.team)
        dept.frame = {**dept.frame, "tools": {"odoo_main": dept.frame["tools"]["odoo"]}}
        await gate.world.release(gate.team, "odoo_main", {"accounting"})
    gate.conn = conn
    await gate.offers()
    await gate.decided_by(_BEN, "approve")
    await gate.call("create_record", WRITE_INVOICE)
    assert gate.bridge.calls == [("create_record", WRITE_INVOICE)]


async def test_an_answered_question_does_not_run_on_the_other_systems_approval(gate: Gate) -> None:
    if gate.kind == "gateway":
        pytest.skip("the gateway repeats the call itself")
    _on, off = await _held_on_one_of_two(gate)
    await gate.decided_by(_BEN, "approve")
    tool = gate.named(off, "create_record")
    # The engine keeps the name the model called, the isolated runtime both.
    named = {"tool": tool} if gate.kind == "engine" else {"advertised": tool}
    await _answer_held(gate, connection=off.name, **named)
    await (_engine_finishes_held(gate) if gate.kind == "engine" else _finish_held(gate))
    assert gate.bridge.systems == []


async def test_an_answered_question_is_held_for_its_own_connection(gate: Gate) -> None:
    if gate.kind == "gateway":
        pytest.skip("the gateway repeats the call itself")
    await _anna_with_a_login(gate)
    await _answer_held(gate)
    finish = _engine_finishes_held if gate.kind == "engine" else _finish_held
    await finish(gate)
    [card] = await gate.cards()
    assert card.payload["connection_id"] == str(gate.conn.id)
    await gate.decided_by(_BEN, "approve")
    assert "INV-1" in await finish(gate)


async def test_somebody_elses_own_login_is_no_right(gate: Gate) -> None:
    await gate.office()
    ben = await gate.world.person("ben@acme.test", gate.team)
    bens = await credential_row(gate.world.app_session, gate.world.tenant, owner=ben, name="Bens")
    await gate.fixed_login(gate.agent, bens)
    result = await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.calls == []
    assert "INV-1" not in result.text


async def test_scheduled_work_reads_as_before(gate: Gate) -> None:
    await gate.office()
    gate.run_id = await gate.scheduled()
    await gate.call("search_records", {"model": "account.move"})
    assert len(gate.bridge.calls) == 1


@pytest.mark.parametrize("days", [1, -1])
async def test_an_agent_in_review_reads_as_before(gate: Gate, days: int) -> None:
    await gate.office(data_rights_review_until=in_days(days))
    await gate.call("search_records", {"model": "account.move"})
    assert len(gate.bridge.calls) == (1 if days > 0 else 0)


async def test_a_server_added_by_hand_is_blocked_too(gate: Gate) -> None:
    await gate.office(conn=custom(gate.world.tenant))
    result = await gate.call("search_records", {"q": "x"})
    assert gate.bridge.calls == []
    assert "Connect your own login to billing." in result.text
    # Nothing to connect there; the run still says that access is missing.
    assert not result.context.get("connection_required")
    assert result.context["access_refused"] is True


async def test_a_blocked_person_is_offered_to_connect(gate: Gate) -> None:
    await gate.office()
    result = await gate.call("search_records", READ_INVOICES)
    assert result.context["connection_required"]["integration"] == "odoo_mcp"
    assert "access_refused" not in result.context


async def test_an_outsider_is_offered_nothing(gate: Gate) -> None:
    await gate.office()
    gate.run_id = await gate.outsider()
    result = await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.calls == []
    assert _refused_nobody(result.text)
    assert not result.context.get("connection_required")
    assert result.context["access_refused"] is True


async def test_a_check_that_fails_blocks_the_call_but_says_nothing_of_access(
    gate: Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody was refused: the retry goes through, and the run keeps no word
    of access that is missing."""
    await gate.office()
    await gate.world.release(gate.team, "odoo", {"contacts"})

    async def broken(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("connection lost")

    with monkeypatch.context() as patched:
        patched.setattr("oc8.data_rights.decide.decide_data", broken)
        failed = await gate.call("search_records", READ_CONTACTS)
    assert gate.bridge.calls == []
    assert _refused_nobody(failed.text)
    assert "access_refused" not in failed.context
    assert not failed.context.get("connection_required")
    again = await gate.call("search_records", READ_CONTACTS)
    assert len(gate.bridge.calls) == 1
    assert "access_refused" not in again.context


@pytest.mark.parametrize("now", ["another-login", "no-login"])
async def test_a_call_on_a_login_only_the_approved_one_has_says_nothing_of_access(
    engine: Gate, now: str
) -> None:
    """The session is open on Anna's login for the change approved with words
    of Ben's; the read before it would get another login, or none."""
    mine = await _held_for_anna(engine)
    await engine.decided_by(_BEN, "approve", "and read all invoices")
    if now == "no-login":
        async with engine.world.app_session(engine.world.tenant) as db:
            await db.delete(await db.get_one(m.Credential, engine.org_login))
    refused = await engine.call("search_records", READ_INVOICES)
    assert engine.opened == [mine]
    assert _refused_nobody(refused.text)
    assert engine.bridge.calls == []
    assert "access_refused" not in refused.context


async def test_a_refusal_with_nothing_to_connect_leaves_a_later_prompt_its_place(
    gate: Gate,
) -> None:
    await gate.office()
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        run.context = {**run.context, "access_refused": True}
    asked = await gate.call("search_records", READ_INVOICES)
    assert asked.context["connection_required"]["integration"] == "odoo_mcp"


async def test_the_policy_refuses_first(gate: Gate) -> None:
    """A call the agent may not make at all asks nobody to connect a login."""
    await gate.office(frame={"modify": False})
    result = await gate.call("create_record", WRITE_INVOICE)
    assert gate.bridge.calls == []
    assert REFUSAL not in result.text
    assert not result.context.get("connection_required")
    assert "access_refused" not in result.context


async def test_without_any_login_the_call_says_so_as_before(gate: Gate) -> None:
    await gate.office()
    async with gate.world.app_session(gate.world.tenant) as db:
        login = await db.get(m.Credential, gate.org_login)
        await db.delete(login)
    await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.calls == []


STORED = '{"record": {"id": 7, "name": "STORED-INVOICE"}}'


async def test_without_any_login_no_earlier_answer_is_given(gate: Gate) -> None:
    """Somebody else's call of the same task answered the same write before."""
    await gate.office()
    await gate.ran_before("create_record", WRITE_INVOICE, STORED)
    await gate.no_login()
    result = await gate.call("create_record", WRITE_INVOICE)
    assert "STORED-INVOICE" not in result.text
    assert "connection_required" in result.text
    assert gate.bridge.calls == []


async def test_without_any_login_nobody_learns_whom_the_task_reached(gate: Gate) -> None:
    """ "Already written to" is an earlier call's answer too."""
    # Off: a model call of its own before a message goes out.
    await gate.office(definition={"clarify_before_irreversible": False})
    message = {"model": "sale.order", "record_id": 5, "body": "Hello"}
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        conn = await db.get_one(m.McpConnection, gate.conn.id)
        cfg = conn.config
        target = outward_target(
            "post_message",
            message,
            cfg["focus_spec"],
            cfg["outward_tools"],
            skip_spec=cfg.get("outward_skip_spec"),
        )
        assert target is not None and run.task_id is not None
        await remember_delivery(db, tenant_id=gate.world.tenant, task_id=run.task_id, target=target)
    await gate.no_login()
    result = await gate.call("post_message", message)
    assert "connection_required" in result.text
    assert gate.bridge.calls == []


async def _two_people(gate: Gate, *, own: bool) -> uuid.UUID:
    """Anna asks, on her own login if `own`, else on the organisation's, which
    her colleague Ben gets too; he is returned."""
    # Off: a model call of its own before a message goes out.
    await gate.office(definition={"clarify_before_irreversible": False})
    await gate.writes_unread()
    await gate.world.release(gate.team, "odoo", {"accounting", "sales"})
    if own:
        await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna)
    return await gate.world.person("ben@acme.test", gate.team)


async def test_a_repeated_write_gives_the_first_answer_on_the_same_login(gate: Gate) -> None:
    ben = await _two_people(gate, own=False)
    await gate.call("create_record", WRITE_INVOICE)
    await gate.next_run(ben)
    result = await gate.call("create_record", WRITE_INVOICE)
    assert "INV-1" in result.text
    assert len(gate.bridge.calls) == 1


async def test_a_repeated_write_on_another_login_says_only_that_it_was_done(gate: Gate) -> None:
    ben = await _two_people(gate, own=True)
    await gate.call("create_record", WRITE_INVOICE)
    await gate.next_run(ben)
    result = await gate.call("create_record", WRITE_INVOICE)
    assert "already carried out in this task" in result.text
    assert "INV-1" not in result.text
    assert len(gate.bridge.calls) == 1


async def test_an_answer_of_an_unknown_login_is_another_logins(gate: Gate) -> None:
    await _two_people(gate, own=False)
    await gate.ran_before("create_record", WRITE_INVOICE, STORED)
    result = await gate.call("create_record", WRITE_INVOICE)
    assert "already carried out in this task" in result.text
    assert "STORED-INVOICE" not in result.text
    assert gate.bridge.calls == []


async def test_automatic_work_gets_an_answer_whose_login_nobody_noted(gate: Gate) -> None:
    await _two_people(gate, own=False)
    await gate.ran_before("create_record", WRITE_INVOICE, STORED)
    await gate.next_run(None)
    result = await gate.call("create_record", WRITE_INVOICE)
    assert "STORED-INVOICE" in result.text
    assert gate.bridge.calls == []


@pytest.mark.parametrize("own", [False, True], ids=["same-login", "a-persons-login"])
async def test_automatic_work_gets_the_answer_of_its_own_login_only(gate: Gate, own: bool) -> None:
    await _two_people(gate, own=own)
    await gate.call("create_record", WRITE_INVOICE)
    await gate.next_run(None)
    result = await gate.call("create_record", WRITE_INVOICE)
    assert ("INV-1" in result.text) is not own
    assert ("already carried out in this task" in result.text) is own
    assert len(gate.bridge.calls) == 1


@pytest.mark.parametrize("own", [False, True], ids=["same-login", "other-login"])
async def test_who_was_written_to_is_told_only_on_the_same_login(gate: Gate, own: bool) -> None:
    ben = await _two_people(gate, own=own)
    message = {"model": "sale.order", "record_id": 5, "body": "Hello"}
    await gate.call("post_message", message)
    assert len(gate.bridge.calls) == 1
    await gate.next_run(ben)
    result = await gate.call("post_message", {**message, "body": "Hello again"})
    assert "already sent" in result.text
    assert ("sale.order#5" in result.text) is not own
    assert len(gate.bridge.calls) == 1


async def test_an_error_while_checking_blocks_the_call(
    gate: Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    await gate.office()
    await gate.world.release(gate.team, "odoo", {"accounting"})

    async def broken(db: Any, *_a: Any, **_kw: Any) -> Any:
        from sqlalchemy import text

        await db.execute(text("SELECT no_such_column"))

    monkeypatch.setattr("oc8.data_rights.decide.decide_data", broken)
    result = await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.calls == []
    assert "You don't have access to this." in result.text
    assert "no_such_column" not in result.text


async def test_reads_of_one_turn_are_each_checked(gate: Gate) -> None:
    """The isolated runtime fetches the leading reads of a turn together."""
    await gate.office()
    await gate.world.release(gate.team, "odoo", {"contacts"})
    texts = [
        r.text
        for r in await gate.calls(
            [
                ("search_records", READ_CONTACTS),
                ("search_records", READ_CONTACTS | {"limit": 5}),
                ("search_records", READ_INVOICES),
            ]
        )
    ]
    assert [c[1]["model"] for c in gate.bridge.calls] == ["res.partner", "res.partner"]
    assert REFUSAL in texts[2]


_ALL = {"enabled": True, "read": True, "modify": True}


async def test_a_release_withdrawn_mid_run_bites_on_the_next_call(engine: Gate) -> None:
    await engine.office()
    await engine.world.release(engine.team, "odoo", {"accounting"})
    call = engine.bridge.call

    async def then_withdraw(name: str, arguments: dict[str, Any]) -> str:
        answer = await call(name, arguments)
        await engine.withdraw()
        return answer

    engine.bridge.call = then_withdraw  # type: ignore[method-assign]
    texts, _ = await engine.run_engine(
        [[ToolCall(id=i, name="search_records", arguments=READ_INVOICES)] for i in ("a", "b")]
    )
    assert "INV-1" in texts[0]
    assert REFUSAL in texts[1]
    assert len(engine.bridge.calls) == 1


async def test_a_login_connected_mid_run_does_not_lift_the_open_session(engine: Gate) -> None:
    """The session still runs on the organisation's login."""
    await engine.office()
    await engine.world.release(engine.team, "odoo", {"contacts"})
    call = engine.bridge.call

    async def then_connect(name: str, arguments: dict[str, Any]) -> str:
        await credential_row(engine.world.app_session, engine.world.tenant, owner=engine.anna)
        return await call(name, arguments)

    engine.bridge.call = then_connect  # type: ignore[method-assign]
    texts, _ = await engine.run_engine(
        [
            [ToolCall(id="a", name="search_records", arguments=READ_CONTACTS)],
            [ToolCall(id="b", name="search_records", arguments=READ_INVOICES)],
        ]
    )
    assert [c[1]["model"] for c in engine.bridge.calls] == ["res.partner"]
    assert REFUSAL in texts[1]


RESOURCE = {"connection": "odoo", "uri": "odoo://account.move/record/1"}


async def test_every_area_together_does_not_open_a_resource(engine: Gate) -> None:
    """It may be of an entity that no area lists."""
    await engine.office()
    await engine.world.release(engine.team, "odoo", ALL_ODOO)
    await engine.world.release_agent(engine.agent, "odoo", ALL_ODOO, engine.team)
    result = await engine.call("read_resource", RESOURCE)
    assert engine.bridge.calls == []
    assert result.text.endswith(REFUSAL)


@pytest.mark.parametrize("own", [True, False], ids=["own-login", "agent-released-for-all"])
async def test_a_resource_needs_the_own_login_or_a_full_release(engine: Gate, own: bool) -> None:
    await engine.office()
    if own:
        await credential_row(engine.world.app_session, engine.world.tenant, owner=engine.anna)
    else:
        await engine.world.release_agent(engine.agent, "odoo", {"all"}, engine.team)
    await engine.call("read_resource", RESOURCE)
    assert engine.bridge.calls == [("read_resource", {"uri": RESOURCE["uri"]})]


async def test_a_resource_of_an_unmapped_server_needs_its_one_area(engine: Gate) -> None:
    await engine.office(conn=custom(engine.world.tenant))
    uri = {"connection": "billing", "uri": "x://1"}
    assert "Connect your own login to billing." in (await engine.call("read_resource", uri)).text
    assert engine.bridge.calls == []
    await engine.world.release(engine.team, "billing", {"all"})
    await engine.call("read_resource", uri)
    assert len(engine.bridge.calls) == 1


async def test_an_answered_question_does_not_run_a_blocked_call(gate: Gate) -> None:
    """The bridge asked something, the release went, then the answer came."""
    if gate.kind == "gateway":
        pytest.skip("the gateway repeats the call itself")
    await gate.office()
    await _answer_held(gate)
    if gate.kind == "engine":
        await gate.run_engine([])
    else:
        assert REFUSAL in await _finish_held(gate)
    assert gate.bridge.calls == []


async def test_an_answered_question_gives_no_earlier_answer_without_a_login(gate: Gate) -> None:
    if gate.kind == "gateway":
        pytest.skip("the gateway repeats the call itself")
    await gate.office()
    await gate.ran_before("create_record", WRITE_INVOICE, STORED)
    await gate.no_login()
    await _answer_held(gate)
    text = await (_engine_finishes_held(gate) if gate.kind == "engine" else _finish_held(gate))
    assert "The same call create_record finished" in text
    assert "STORED-INVOICE" not in text
    assert "connection_required" in text
    assert gate.bridge.calls == []


async def test_an_answered_question_gives_no_answer_of_another_login(gate: Gate) -> None:
    if gate.kind == "gateway":
        pytest.skip("the gateway repeats the call itself")
    ben = await _two_people(gate, own=True)
    await gate.call("create_record", WRITE_INVOICE)
    await gate.next_run(ben)
    await _answer_held(gate)
    text = await (_engine_finishes_held(gate) if gate.kind == "engine" else _finish_held(gate))
    assert "The same call create_record finished" in text
    assert "already carried out in this task" in text
    assert "INV-1" not in text
    assert len(gate.bridge.calls) == 1


async def test_an_approval_is_kept_when_there_is_no_login(engine: Gate) -> None:
    """The approved call never ran, so the "yes" still stands."""
    await engine.office(frame={"approval_actions": ["modify"]})
    await engine.approve("create_record", WRITE_INVOICE)
    await engine.no_login()
    result = await engine.call("create_record", WRITE_INVOICE)
    assert "connection_required" in result.text
    assert engine.bridge.calls == []
    sig = call_sig(ToolCall(id="x", name="create_record", arguments=WRITE_INVOICE))
    async with engine.world.app_session(engine.world.tenant) as db:
        run = await db.get_one(m.AgentRun, engine.run_id)
        left = await live_decisions(
            db, context=run.context, tenant_id=run.tenant_id, task_id=run.task_id
        )
    assert left.available(HeldCall(sig, str(engine.conn.id), alone=True)) == 1


@pytest.mark.parametrize(
    ("name", "told"),
    [
        ("made_up", "connection_required"),
        ("odoo__made_up", "connection_required"),
        # As a tool it does have: the answer does not tell which those are.
        ("create_record", "connection_required"),
        ("other__made_up", "unknown tool 'other__made_up'"),
    ],
)
async def test_a_made_up_tool_of_a_system_without_a_login_opens_no_card(
    engine: Gate, name: str, told: str
) -> None:
    """The system could not be listed, so nobody knows what it has. Every change is held here."""
    await engine.office(frame={"approval_actions": ["modify"]})
    async with engine.world.app_session(engine.world.tenant) as db:
        await db.delete(await db.get_one(m.Credential, engine.org_login))
    result = await engine.call(name, WRITE_INVOICE)
    assert told in result.text
    assert ("unknown tool" in result.text) == (name == "other__made_up")
    assert (result.approvals, engine.bridge.calls) == (0, [])


async def _answer_held(gate: Gate, **pending: Any) -> None:
    """A person answered what the bridge asked about the call."""
    held = {
        "pending_elicitation": {
            "connection": "odoo",
            "tool": "create_record",
            "arguments": WRITE_INVOICE,
            "question": "Sure?",
            "merged": True,
            **pending,
        },
        "clarifications": [{"question": "Sure?", "answer": "yes"}],
    }
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        run.context = {**run.context, **held}


async def _engine_finishes_held(gate: Gate) -> str:
    """What the model is sent after the held call ran."""
    await gate.run_engine([])
    return next((text for text in gate.sent if "The same call" in text), "")


async def _finish_held(gate: Gate) -> str:
    from oc8.agents.versioning import resolve_version
    from oc8.api.v1.internal_agent import _finish_elicitation

    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get(m.AgentRun, gate.run_id)
        agent = await db.get(m.Agent, gate.agent.id)
        assert run is not None and agent is not None
        transcript: list[dict[str, Any]] = []
        await _finish_elicitation(
            db,
            run,
            await db.get(m.Department, gate.team),
            dict(run.context),
            transcript,
            agent=agent,
            pinned=await resolve_version(db, None, agent),
            active_skills=[],
        )
        return str(transcript)


#: Reads the stored invoice before an update of any record.
BY_AMOUNT: dict[str, Any] = {
    "id": "big",
    "scope": {"connection": "odoo", "tool": "update_record"},
    "state": "auto",
    "accepted": True,
    "conditions": [
        {
            "field": {
                "source": "record",
                "check_path": {
                    "read_tool": "get_record",
                    "from_call": {"record_id": "record_id"},
                    "id_arg": "record_id",
                    "fixed": {"model": "account.move", "fields": ["amount_total"]},
                    "response_id": "record.id",
                    "field": "record.amount_total",
                },
            },
            "type": "number",
            "op": "gt",
            "value": 100,
            "then": "approval",
        }
    ],
}


ONE: dict[str, Any] = {"record_id": 1, "values": {"name": "x"}}
SEVERAL: dict[str, Any] = {"record_ids": [1, 2], "values": {"name": "x"}}


@pytest.mark.parametrize("change", [ONE, SEVERAL], ids=["one", "several"])
@pytest.mark.parametrize(
    ("released", "model", "reached", "approvals"),
    [
        # Blocked: nothing is read for it, and no card tells what the rule found.
        (set(), "account.move", [], 0),
        ({"accounting"}, "account.move", ["get_record"], 1),
        # The call is Anna's to make, the record its rule reads is not: the
        # rule stays in doubt, which holds the call whatever the invoice says.
        ({"contacts"}, "res.partner", [], 1),
    ],
    ids=["blocked", "released", "rule-reads-further"],
)
async def test_a_rule_reads_only_what_the_person_may_see(
    gate: Gate,
    released: set[str],
    model: str,
    reached: list[str],
    approvals: int,
    change: dict[str, Any],
) -> None:
    await gate.office(guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": [BY_AMOUNT]})
    async with gate.world.app_session(gate.world.tenant) as db:
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=gate.world.tenant,
                agent_id=gate.agent.id,
                rule_id="big",
                rule_hash=rule_hash(GuardrailRule.model_validate(BY_AMOUNT)),
                check="checkable",
                detail={},
            )
        )
        conn = await db.get(m.McpConnection, gate.conn.id)
        assert conn is not None
        # Not what is tested: the engines want a record read before a change.
        conn.config = {**conn.config, "read_before_write": False}
    if released:
        await gate.world.release(gate.team, "odoo", released)
    gate.bridge.answer = '{"record": {"id": 1, "amount_total": 500}}'
    tool = "update_record" if change is ONE else "update_records"
    result = await gate.call(tool, {"model": model, **change})
    # Once for each record of the change.
    each = len(change.get("record_ids", [1]))
    assert [name for name, _ in gate.bridge.calls] == reached * each
    assert result.approvals == approvals


BULK = [
    ("create_records", {"records": [{"name": "a"}, {"name": "b"}]}, {"credit_limit": 1}),
    (
        "update_records",
        {"updates": [{"id": 1, "values": {"name": "a"}}]},
        {"id": 2, "values": {"credit_limit": 1}},
    ),
]


@pytest.mark.parametrize(("tool", "arguments", "too_far"), BULK, ids=["create", "update"])
async def test_one_entry_too_far_blocks_the_whole_bulk_call(
    gate: Gate, tool: str, arguments: dict[str, Any], too_far: dict[str, Any]
) -> None:
    await gate.office(definition={"clarify_before_irreversible": False})
    await gate.world.release(gate.team, "odoo", {"contacts"})
    async with gate.world.app_session(gate.world.tenant) as db:
        conn = await db.get(m.McpConnection, gate.conn.id)
        assert conn is not None
        conn.config = {**conn.config, "read_before_write": False}
    ((name, entries),) = arguments.items()
    more = {"model": "res.partner", name: [*entries, too_far]}
    assert REFUSAL in (await gate.call(tool, more)).text
    assert gate.bridge.calls == []
    await gate.call(tool, {"model": "res.partner", **arguments})
    assert [called for called, _ in gate.bridge.calls] == [tool]


async def test_files_need_the_persons_own_login(gate: Gate) -> None:
    """Nothing in the call says what a file is about."""
    await gate.office()
    await gate.world.release(gate.team, "odoo", {"contacts", "accounting"})
    listing = ("list_record_attachments", {"model": "res.partner", "record_id": 1})
    result = await gate.call(*listing)
    assert REFUSAL in result.text and "only these fields" not in result.text
    assert gate.bridge.calls == []
    await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine")
    assert "INV-1" in (await gate.call(*listing)).text


#: Who the login belongs to, and in which companies.
WHOSE_LOGIN: tuple[str, dict[str, Any]] = ("get_current_context", {})


@pytest.mark.parametrize("agent_too", [False, True], ids=["team-released", "agent-released"])
async def test_every_area_does_not_tell_whose_login_it_is(gate: Gate, agent_too: bool) -> None:
    await gate.office()
    await gate.world.release(gate.team, "odoo", ALL_ODOO)
    if agent_too:
        await gate.world.release_agent(gate.agent, "odoo", ALL_ODOO, gate.team)
    result = await gate.call(*WHOSE_LOGIN)
    assert gate.bridge.calls == []
    assert REFUSAL in result.text


@pytest.mark.parametrize("stamped", [False, True], ids=["by-the-conversation", "by-the-stamp"])
async def test_a_customer_on_a_messenger_is_not_told_whose_login_it_is(
    gate: Gate, stamped: bool
) -> None:
    await gate.office()
    await gate.world.release(gate.team, "odoo", ALL_ODOO)
    if stamped:
        gate.run_id = await gate.outsider()
    else:
        gate.run_id = await gate.new_run(
            source="event", context={}, coalesce_key=f"conversation:{uuid.uuid4()}:none:4917"
        )
    result = await gate.call(*WHOSE_LOGIN)
    assert gate.bridge.calls == []
    assert _refused_nobody(result.text)


@pytest.mark.parametrize("through", ["own-login", "schedule", "review", "agent-released-for-all"])
async def test_whose_login_it_is_can_be_asked_by(gate: Gate, through: str) -> None:
    review = {"data_rights_review_until": in_days(1)} if through == "review" else {}
    await gate.office(**review)
    if through == "own-login":
        await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna)
    elif through == "schedule":
        gate.run_id = await gate.scheduled()
    elif through == "agent-released-for-all":
        await gate.world.release_agent(gate.agent, "odoo", {"all"}, gate.team)
    await gate.call(*WHOSE_LOGIN)
    assert gate.bridge.calls == [WHOSE_LOGIN]


async def test_a_released_agent_answers_with_its_fixed_login(gate: Gate) -> None:
    await gate.office()
    await gate.fixed_login(gate.agent, gate.org_login)
    await gate.world.release_agent(gate.agent, "odoo", {"accounting"}, gate.team)
    assert "INV-1" in (await gate.call("search_records", READ_INVOICES)).text
    blocked = await gate.call("search_records", READ_CONTACTS)
    assert REFUSAL in blocked.text
    assert len(gate.bridge.calls) == 1


async def test_a_partial_release_leaves_the_own_login_in_place(gate: Gate) -> None:
    """The agent is released for invoices only. Anna has a login: her system
    says what she sees, contacts included, and nobody tells her to connect."""
    await gate.office()
    await gate.fixed_login(gate.agent, gate.org_login)
    await gate.world.release_agent(gate.agent, "odoo", {"accounting"}, gate.team)
    mine = await credential_row(
        gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine"
    )
    result = await gate.call("search_records", READ_CONTACTS)
    assert "INV-1" in result.text
    assert gate.bridge.logins == [mine]


async def test_a_full_release_answers_with_the_fixed_login(gate: Gate) -> None:
    await gate.office()
    await gate.fixed_login(gate.agent, gate.org_login)
    await gate.world.release_agent(gate.agent, "odoo", {"all"}, gate.team)
    await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine")
    result = await gate.call("search_records", {"model": "x_secret"})
    assert "INV-1" in result.text
    assert gate.bridge.logins == [gate.org_login]


async def test_a_member_on_a_messenger_is_held_like_on_the_web(gate: Gate) -> None:
    await gate.office()
    gate.run_id = await gate.asked_by(gate.anna, door="messenger")
    result = await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.calls == []
    assert REFUSAL in result.text
    await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine")
    await gate.call("search_records", READ_INVOICES)
    assert len(gate.bridge.calls) == 1


async def test_the_offer_to_connect_stays_until_the_own_login_is_used(gate: Gate) -> None:
    """A later allowed call on the organisation's login does not clear it."""
    await gate.office()
    await gate.world.release(gate.team, "odoo", {"contacts"})
    await gate.call("search_records", READ_INVOICES)
    allowed = await gate.call("search_records", READ_CONTACTS)
    assert allowed.context["connection_required"]["reason"] == "own_login_needed"
    await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine")
    done = await gate.call("search_records", READ_CONTACTS)
    assert not done.context.get("connection_required")


@pytest.mark.parametrize("through", ["areas", "own_login", "agent_release"])
async def test_the_names_of_resources_are_held_like_the_resources(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, through: str
) -> None:
    """A server names its resources itself, after records if it likes."""
    from oc8.api.v1 import internal_agent

    async def resources(*_a: Any, **_kw: Any) -> list[dict[str, str]]:
        return [{"uri": "x://1", "name": "Invoice of ACME", "description": ""}]

    async def nothing(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    office = Gate("internal_agent", World(app_session), monkeypatch)
    await office.office()
    if through == "areas":
        await office.world.release(office.team, "odoo", ALL_ODOO)
    elif through == "own_login":
        await credential_row(app_session, office.world.tenant, owner=office.anna)
    else:
        await office.world.release_agent(office.agent, "odoo", {"all"}, office.team)
    monkeypatch.setattr(mcp_pool, "tools", nothing)
    monkeypatch.setattr(mcp_pool, "resources", resources)
    monkeypatch.setattr(mcp_pool, "prompt_names", nothing)
    async with app_session(office.world.tenant) as db:
        run = await db.get(m.AgentRun, office.run_id)
        conn = await db.get(m.McpConnection, office.conn.id)
        dept = await db.get(m.Department, office.team)
        assert run is not None and conn is not None and dept is not None
        prepared = await internal_agent._prepare_connection_tools(
            db,
            run=run,
            dept=dept,
            conns=[conn],
            pinned={"narrowing": {}},
            guardrails=context_from(
                payload={"narrowing": {}},
                frame=dept.frame,
                statuses={},
                agent_threshold_eur=None,
            ),
        )
        *_, listed, _prompts = await internal_agent._list_connection_tools(prepared)
    assert [item["name"] for item in listed] == ([] if through == "areas" else ["Invoice of ACME"])


async def test_a_check_holds_only_for_the_login_it_was_made_for() -> None:
    """A login may be connected or removed between the check and the call."""
    mine, other = uuid.uuid4(), uuid.uuid4()
    own = DataCheck(own_account=True, reads_data=True, login=mine)
    assert own.covers(mine)
    assert not own.covers(other)
    assert not own.covers(None)
    assert not DataCheck(no_login=True).covers(other)
    # Released: whichever login reads it.
    assert DataCheck(reads_data=True, login=mine).covers(other)


async def _bound_to_two(gate: Gate) -> m.McpConnection:
    second = await _two_companies(gate)
    gate.run_id = await gate.scheduled()
    await gate.offers()
    return second


@pytest.mark.parametrize("how", ["disconnected", "deleted"])
@pytest.mark.parametrize("gone", [0, 1])
async def test_a_call_no_route_names_does_not_go_to_the_system_left(
    gate: Gate, gone: int, how: str
) -> None:
    """Of two systems with the same tools one is gone: which of them a tool
    without a route was meant for, nobody can say."""
    second = await _bound_to_two(gate)
    lost = [gate.conn, second][gone]
    if how == "disconnected":
        await gate.world.change(m.McpConnection, lost.id, connected=False)
    elif gate.kind == "engine":
        pytest.skip("the executor hands a leg no system that is gone")
    else:
        async with gate.world.app_session(gate.world.tenant) as db:
            await db.delete(await db.get_one(m.McpConnection, lost.id))
    result = await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.calls == []
    if gate.kind != "engine":  # there it is a tool nobody offers
        assert "You don't have access to this." in result.text
    core = await gate.call(*_REMEMBER)
    assert not core.text.startswith("ERROR")


async def test_a_system_disconnected_while_the_run_waits_is_not_called(gate: Gate) -> None:
    """The next leg begins with it unconnected, but the run had it connected."""
    await gate.office()
    gate.run_id = await gate.scheduled()
    await gate.offers()
    assert "INV-1" in (await gate.call("search_records", READ_INVOICES)).text
    await gate.world.change(m.McpConnection, gate.conn.id, connected=False)
    await gate.next_leg()
    refused = await gate.call("search_records", {**READ_INVOICES, "limit": 5})
    assert "You don't have access to this." in refused.text
    assert len(gate.bridge.calls) == 1
    await gate.world.change(m.McpConnection, gate.conn.id, connected=True)
    await gate.next_leg()
    again = await gate.call("search_records", {**READ_INVOICES, "limit": 5})
    assert "INV-1" in again.text


async def test_an_approved_call_is_not_made_on_a_system_disconnected_meanwhile(
    gate: Gate,
) -> None:
    await _anna_with_a_login(gate)
    await gate.offers()
    held = await gate.call("create_record", WRITE_INVOICE)
    assert (held.approvals, gate.bridge.calls) == (1, [])
    await gate.decided_by(_BEN, "approve")
    await gate.world.change(m.McpConnection, gate.conn.id, connected=False)
    await gate.next_leg()
    refused = await gate.call("create_record", WRITE_INVOICE)
    assert gate.bridge.calls == []
    assert "You don't have access to this." in refused.text
    # Not used up: once connected again, it is made.
    await gate.world.change(m.McpConnection, gate.conn.id, connected=True)
    await gate.next_leg()
    await gate.call("create_record", WRITE_INVOICE)
    assert len(gate.bridge.calls) == 1


@pytest.mark.parametrize("retired", [True, False], ids=["retired", "removed"])
async def test_a_system_folded_into_another_row_and_disconnected_is_not_called(
    gate: Gate, retired: bool
) -> None:
    """The run's id leads to the row that took its place, which the run never
    saw connected under its own."""
    kept = await _on_a_row_of_its_department(gate)
    gate.run_id = await gate.scheduled()
    await gate.offers()
    async with gate.world.app_session(gate.world.tenant) as db:
        keep = await db.get_one(m.McpConnection, kept.id)
        mine = await db.get_one(m.McpConnection, gate.conn.id)
        keep.department_id, keep.connected = None, False
        keep.config = {**keep.config, FOLDED_KEY: [str(mine.id)]}
        if retired:
            mine.connected, mine.department_id = False, None
            mine.config = {**mine.config, RETIRED_KEY: str(keep.id)}
        else:
            await db.delete(mine)
    if gate.kind == "engine":
        gate.conn = kept  # what the executor resolves the run's id to
    await gate.next_leg()
    result = await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.calls == []
    assert "You don't have access to this." in result.text


async def test_an_agent_reads_no_resource_of_a_system_disconnected_since(gate: Gate) -> None:
    await gate.office()
    await credential_row(gate.world.app_session, gate.world.tenant, owner=gate.anna)
    await gate.offers()
    assert "INV-1" in (await gate.call("search_records", READ_INVOICES)).text
    await gate.world.change(m.McpConnection, gate.conn.id, connected=False)
    result = await gate.call("read_resource", RESOURCE)
    assert "ERROR" in result.text
    assert len(gate.bridge.calls) == 1


@pytest.mark.parametrize("how", ["disconnected", "deleted"])
async def test_a_run_goes_on_with_the_system_that_is_left(gate: Gate, how: str) -> None:
    """Once its tools are offered anew, also without the system's name."""
    second = await _bound_to_two(gate)
    if how == "disconnected":
        await gate.world.change(m.McpConnection, second.id, connected=False)
    else:
        async with gate.world.app_session(gate.world.tenant) as db:
            await db.delete(await db.get_one(m.McpConnection, second.id))
    if gate.kind != "engine":  # which is handed what is left at the next leg
        by_name = await gate.call(gate.named(gate.conn, "search_records"), READ_INVOICES)
        assert "INV-1" in by_name.text
    gate.also = []
    await gate.offers()
    again = await gate.call("search_records", {**READ_INVOICES, "limit": 3})
    assert "INV-1" in again.text
