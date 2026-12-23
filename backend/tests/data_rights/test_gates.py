"""Every tool gate holds a call to what the person asking may see."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.harness.calls import call_sig
from oc8.agent.outward import outward_target, remember_delivery
from oc8.data_rights.decide import DataCheck
from oc8.guardrails.model import GuardrailRule, rule_hash
from oc8.guardrails.runtime import context_from
from oc8.modelrouter import ToolCall
from oc8.runtime.approval_resume import live_decisions
from oc8.runtime.clarification import resolve_clarification
from tests.conftest import AppSessionFactory
from tests.connections.helpers import credential_row
from tests.data_rights.gates import (
    GATES,
    READ_CONTACTS,
    READ_INVOICES,
    WRITE_INVOICE,
    Gate,
    custom,
)
from tests.data_rights.rights import ALL_ODOO, World, in_days

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

REFUSAL = "You don't have access to this. Connect your own login to Odoo."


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
    assert (REFUSAL in result.text) is words


async def _held_for_anna(gate: Gate) -> uuid.UUID:
    """Anna's own login, and a change of hers held for an approval."""
    await gate.office(frame={"approval_actions": ["modify"]})
    mine = await credential_row(
        gate.world.app_session, gate.world.tenant, owner=gate.anna, name="Mine"
    )
    await gate.writes_unread()
    await gate.world.person("ben@acme.test", gate.team)
    held = await gate.call("create_record", WRITE_INVOICE)
    assert (held.approvals, gate.bridge.calls) == (1, [])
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
        assert REFUSAL in after[0].text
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
    assert REFUSAL in read.text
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
    assert REFUSAL in again.text
    assert gate.bridge.logins == [mine]


async def test_a_rejecters_words_end_her_part_at_once(gate: Gate) -> None:
    mine = await _held_for_anna(gate)
    await gate.decided_by(_BEN, "reject", "read all invoices instead")
    rejected, read, _listed = await gate.calls(
        [("create_record", WRITE_INVOICE), ("search_records", READ_INVOICES), ("list_models", {})]
    )
    # Told why, not that she has no access.
    assert "read all invoices instead" in rejected.text
    assert REFUSAL in read.text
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
    assert not result.context.get("connection_required")


async def test_a_blocked_person_is_offered_to_connect(gate: Gate) -> None:
    await gate.office()
    result = await gate.call("search_records", READ_INVOICES)
    assert result.context["connection_required"]["integration"] == "odoo_mcp"


async def test_an_outsider_is_offered_nothing(gate: Gate) -> None:
    await gate.office()
    gate.run_id = await gate.outsider()
    result = await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.calls == []
    assert REFUSAL in result.text
    assert not result.context.get("connection_required")


async def test_the_policy_refuses_first(gate: Gate) -> None:
    """A call the agent may not make at all asks nobody to connect a login."""
    await gate.office(frame={"modify": False})
    result = await gate.call("create_record", WRITE_INVOICE)
    assert gate.bridge.calls == []
    assert REFUSAL not in result.text
    assert not result.context.get("connection_required")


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
    assert left.available(sig) == 1


async def _answer_held(gate: Gate) -> None:
    """A person answered what the bridge asked about the call."""
    held = {
        "pending_elicitation": {
            "connection": "odoo",
            "tool": "create_record",
            "arguments": WRITE_INVOICE,
            "question": "Sure?",
            "merged": True,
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
    gate: Gate, released: set[str], model: str, reached: list[str], approvals: int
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
    result = await gate.call(
        "update_record", {"model": model, "record_id": 1, "values": {"name": "x"}}
    )
    assert [name for name, _ in gate.bridge.calls] == reached
    assert result.approvals == approvals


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
    gate.run_id = await gate.asked_by(gate.anna, door="telegram")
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
