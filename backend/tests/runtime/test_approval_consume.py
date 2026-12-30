"""One approval covers exactly one run of the call it approved (E2E N1,
security review). `Decisions` is what every dispatch path reads."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.authz.pdp import Decision, Effect
from oc8.runtime.approval_resume import (
    UNRESOLVED,
    Decisions,
    HeldCall,
    call_target,
    claim_approval,
    live_decisions,
    not_carried_out,
    runs_as_asked,
    told_why,
    waits_as_asked,
)
from tests.conftest import AppSessionFactory

#: The call of these tests: nothing else of the run offers its tool.
S = HeldCall("s", alone=True)


def _approve(sig: str, approval_id: str | None = None) -> dict[str, str]:
    entry = {"sig": sig, "decision": "approve"}
    if approval_id is not None:
        entry["approval_id"] = approval_id
    return entry


def test_an_approval_its_call_used_up_approves_nothing_more() -> None:
    ctx = {
        "resolved_tool_approvals": [_approve("s", "a1")],
        "consumed_tool_approvals": [{"sig": "s", "key": "a1"}],
    }
    decisions = Decisions(ctx)
    assert decisions.get(S) is None
    assert not decisions.approved(S)
    assert decisions  # still a resume leg: somebody decided


def test_two_approvals_of_the_same_call_cover_two_runs() -> None:
    ctx = {"resolved_tool_approvals": [_approve("s", "a1"), _approve("s", "a2")]}
    assert Decisions(ctx).open_for(S) == ["a1", "a2"]
    assert Decisions(ctx).available(S) == 2
    used = {**ctx, "consumed_tool_approvals": [{"sig": "s", "key": "a1"}]}
    assert Decisions(used).open_for(S) == ["a2"]
    both = {**ctx, "consumed_tool_approvals": [{"sig": "s", "key": k} for k in ("a1", "a2")]}
    assert Decisions(both).get(S) is None


def test_an_approval_without_an_id_is_counted() -> None:
    ctx = {
        "resolved_tool_approvals": [_approve("s"), _approve("s")],
        "consumed_tool_approvals": [{"sig": "s", "key": "s#1"}],
    }
    assert Decisions(ctx).open_for(S) == ["s#2"]


def test_a_rejection_is_never_used_up() -> None:
    ctx = {
        "resolved_tool_approvals": [{"sig": "s", "decision": "reject"}],
        "consumed_tool_approvals": [{"sig": "s", "key": "s#1"}],
    }
    assert Decisions(ctx).get(S) == "reject"


def test_dropping_forgets_the_approval_in_this_process() -> None:
    decisions = Decisions({"resolved_tool_approvals": [_approve("s", "a1")]})
    assert decisions.drop(S) == "a1"
    assert decisions.get(S) is None
    assert decisions.drop(S) is None


def test_a_plain_map_reads_as_unused_decisions() -> None:
    decisions = Decisions.of({"s": "approve", "t": "reject"})
    assert decisions is not None
    assert (decisions.get(S), decisions.get(HeldCall("t", alone=True))) == ("approve", "reject")


def test_a_call_id_an_approval_was_claimed_for_is_known() -> None:
    ctx = {
        "resolved_tool_approvals": [_approve("s", "a1")],
        "consumed_tool_approvals": [{"sig": "s", "key": "a1", "call_id": "c1"}],
    }
    decisions = Decisions(ctx)
    assert decisions.claimed_call("c1", S) == "a1"
    assert decisions.claimed_call("c2", S) is None
    # The same id on a DIFFERENT call does not ride on the claim (security
    # scan: a model's call ids are not unique).
    assert decisions.claimed_call("c1", HeldCall("other", alone=True)) is None
    assert not decisions.approved(S)


# ------------------------------------------------ one system, one decision (R64)

HERE, THERE = HeldCall("s", "conn-1"), HeldCall("s", "conn-2")
CORE = HeldCall("s", None)


def _on(connection_id: str | None, decision: str = "approve", **more: Any) -> dict[str, Any]:
    key = f"{decision}-{connection_id}"
    entry = {"sig": "s", "decision": decision, "connection_id": connection_id, "approval_id": key}
    return entry | more


@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize("asked", [HERE, THERE, CORE], ids=["here", "there", "core"])
def test_a_decision_is_about_the_system_it_was_asked_for(asked: HeldCall, decision: str) -> None:
    decisions = Decisions({"resolved_tool_approvals": [_on(asked.connection_id, decision)]})
    for call in (HERE, THERE, CORE):
        # `alone` says nothing about a decision that names its system.
        for alone in (False, True):
            told = decisions.get(HeldCall(call.sig, call.connection_id, alone))
            assert told == (decision if call == asked else None)


def test_a_rejection_on_one_system_leaves_the_approval_on_the_other() -> None:
    ctx = {"resolved_tool_approvals": [_on("conn-1"), _on("conn-2", "reject")]}
    decisions = Decisions(ctx)
    assert (decisions.get(HERE), decisions.get(THERE)) == ("approve", "reject")
    assert decisions.drop(HERE) == "approve-conn-1"
    assert (decisions.get(HERE), decisions.get(THERE)) == (None, "reject")


def test_a_claim_is_known_for_its_own_system_only() -> None:
    used = {"sig": "s", "key": "approve-conn-1", "call_id": "c1"}
    ctx = {"resolved_tool_approvals": [_on("conn-1")], "consumed_tool_approvals": [used]}
    decisions = Decisions(ctx)
    assert decisions.claimed_call("c1", HERE) == "approve-conn-1"
    assert decisions.claimed_call("c1", THERE) is None


def test_only_the_approved_system_runs_as_asked() -> None:
    ctx = {"resolved_tool_approvals": [_on("conn-1", as_asked=True), _on("conn-2")]}
    decisions = Decisions(ctx)
    assert runs_as_asked(decisions, HERE)
    assert not runs_as_asked(decisions, THERE)
    assert waits_as_asked(ctx)


def test_a_decision_without_its_system_counts_only_for_a_call_nothing_else_offers() -> None:
    decisions = Decisions({"resolved_tool_approvals": [_approve("s", "a1")]})
    assert decisions.get(HERE) is None
    assert decisions.get(HeldCall("s", "conn-1", alone=True)) == "approve"


def test_a_refused_call_of_a_system_that_is_gone_is_told_why_it_was_rejected() -> None:
    """The words that rejected it may have ended the access to its system."""
    gone = HeldCall("s", UNRESOLVED)
    refused = Decision(Effect.DENY, "no access")
    rejected = _on("conn-1", "reject", reason="wrong customer")
    one = Decisions({"resolved_tool_approvals": [rejected]})
    assert "wrong customer" in told_why(refused, one, gone).reason
    assert told_why(refused, one, THERE) == refused
    assert one.get(gone) is None
    # Two systems: whose words they are is not known.
    both = Decisions({"resolved_tool_approvals": [_on("conn-2"), rejected]})
    assert told_why(refused, both, gone) == refused
    assert not Decisions({"resolved_tool_approvals": [_on("conn-1")]}).available(gone)


_ID = uuid.uuid4()


@pytest.mark.parametrize(
    ("offered", "systems", "core", "alone"),
    [
        ({"send": ["mail", "send"]}, ["mail"], False, True),
        ({"send": ["mail", "send"], "list": ["crm", "list"]}, ["mail", "crm"], False, True),
        ({"a": ["mail", "send"], "b": ["crm", "send"]}, ["mail", "crm"], False, False),
        # `crm` did not answer when the run listed its tools: it may offer it.
        ({"send": ["mail", "send"]}, ["mail", "crm"], False, False),
        ({"list": ["mail", "list"]}, ["mail"], True, True),
        ({"mail__send": ["mail", "send"]}, ["mail"], True, False),
        (None, ["mail"], False, True),
        (None, ["mail", "crm"], False, False),
    ],
)
def test_whether_one_system_offers_a_tool(
    offered: dict[str, list[str]] | None, systems: list[str], core: bool, alone: bool
) -> None:
    target = call_target(
        {"tool_routes": offered},
        connection_id=None if core else _ID,
        core=core,
        tool="send",
        systems=systems,
        core_names=(),
    )
    assert (target.connection_id, target.alone) == (None if core else str(_ID), alone)


# ------------------------------------------- claimed before the call (review)


async def _run(db: Any, tenant: uuid.UUID, context: dict[str, Any]) -> m.AgentRun:
    dept = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        status="running",
        narrowing={},
        definition={},
        presentation={},
    )
    db.add(agent)
    await db.flush()
    task = m.Task(tenant_id=tenant, department_id=dept.id, title="t", state="in_progress")
    db.add(task)
    await db.flush()
    run = m.AgentRun(tenant_id=tenant, agent_id=agent.id, task_id=task.id, context=context)
    db.add(run)
    await db.flush()
    return run


@pytest.mark.asyncio
async def test_one_approval_is_claimed_once(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        run = await _run(db, tenant, {"resolved_tool_approvals": [_approve("s", "a1")]})
        decisions = Decisions(run.context)
        assert await claim_approval(db, run, decisions, S, call_id="c1") == "a1"
        assert await claim_approval(db, run, decisions, S, call_id="c2") is None
        assert run.context["consumed_tool_approvals"] == [
            {"sig": "s", "key": "a1", "call_id": "c1"}
        ]
        # A fresh read -- another leg, a redelivered request -- sees it used.
        fresh = await live_decisions(
            db,
            context={"resolved_tool_approvals": [_approve("s", "a1")]},
            tenant_id=tenant,
            task_id=run.task_id,
        )
        assert not fresh.approved(S)


@pytest.mark.asyncio
async def test_two_approvals_cover_two_claims(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        run = await _run(
            db, tenant, {"resolved_tool_approvals": [_approve("s", "a1"), _approve("s", "a2")]}
        )
        decisions = Decisions(run.context)
        assert await claim_approval(db, run, decisions, S) == "a1"
        assert await claim_approval(db, run, decisions, S) == "a2"
        assert await claim_approval(db, run, decisions, S) is None


@pytest.mark.asyncio
async def test_two_concurrent_claims_of_one_approval_let_exactly_one_win(
    app_session: AppSessionFactory,
) -> None:
    """Two requests that both read the approval as unused before either
    committed: the marker insert decides, and the loser waits, then loses."""
    tenant = uuid.uuid4()
    context = {"resolved_tool_approvals": [_approve("s", "a1")]}
    async with app_session(tenant) as db:
        run_id = (await _run(db, tenant, context)).id

    both_have_read = asyncio.Barrier(2)

    async def claim() -> str | None:
        async with app_session(tenant) as db:
            run = await db.get(m.AgentRun, run_id)
            assert run is not None
            decisions = await live_decisions(
                db, context=run.context, tenant_id=tenant, task_id=run.task_id
            )
            assert decisions.approved(S)  # both see it unused
            await asyncio.wait_for(both_have_read.wait(), 30)
            return await claim_approval(db, run, decisions, S)

    results = await asyncio.gather(claim(), claim())
    assert sorted(r or "" for r in results) == ["", "a1"]


def test_a_resumed_leg_is_told_what_is_still_to_do() -> None:
    def entry(id_: str, decision: str) -> dict[str, Any]:
        return {"sig": "s", "approval_id": id_, "decision": decision}

    ctx = {
        "resolved_tool_approvals": [
            entry("a1", "approve"),
            entry("a2", "approve"),
            entry("a3", "reject"),
        ],
        "consumed_tool_approvals": [{"sig": "s", "key": "a1"}],
    }
    decisions = Decisions(ctx)
    assert [e["approval_id"] for e in not_carried_out(decisions)] == ["a2", "a3"]
    # Known as used by its delivery marker alone.
    decisions.discard("a2")
    assert [e["approval_id"] for e in not_carried_out(decisions)] == ["a3"]
    assert not_carried_out(Decisions(None)) == []
