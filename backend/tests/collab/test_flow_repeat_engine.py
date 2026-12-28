"""Flow repeat (engine): a stage's repeat rule sends the run back to an
earlier stage as a new round. The round set's open work is withdrawn, its
states archived to `__history` and re-armed, and late results of an earlier
round decide nothing. A scripted model stands in for the real one."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select, update

from oc8 import models as m
from oc8.approvals.service import decide_approval
from oc8.authz.scope import AgentActor
from oc8.batches import driver
from oc8.collab import flow_agent_stage, flow_approval_stage
from oc8.collab.flow_agent_stage import run_key
from oc8.collab.flow_context import (
    FLOW_SOURCE,
    FLOW_STAGE_KEY,
    HISTORY_KEY,
    REPEAT_KEY,
    stage_state,
)
from oc8.collab.flow_engine import (
    FLOW_CANCELLED_KIND,
    HISTORY_ENTRIES,
    HISTORY_TEXT_CHARS,
    REPEAT_REASON_CHARS,
    cancel_flow_run,
    on_handoff_completed,
    record_outcome,
)
from oc8.collab.flow_for_each_stage import record_batch_end
from oc8.config import get_settings
from oc8.data_rights.touched import COLLEAGUES, PRIVATE_WORDS, entries_of
from oc8.runtime.states import RunState
from tests.batches.test_driver import _runs
from tests.batches.test_end_to_end import _says, _Scripted, _submits
from tests.collab.test_flow_agent_stage import (
    _age_transitions,
    _agent_stage,
    _cancellations,
    _execute,
    _fail_run,
    _flow_run,
    _reload,
    _set_context,
    _spec,
    _stage_run,
    _starter,
    _transition,
)
from tests.collab.test_flow_approval_stage import _approver, _card, _decide
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


def _approval(stage_id: str, dept_id: uuid.UUID, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "approval",
        "approval": {"department_id": str(dept_id), "title": "Go?"},
        **extra,
    }


def _rule(back_to: str = "draft", when: str = "rejected", **extra: Any) -> dict[str, Any]:
    return {"back_to": back_to, "when": when, **extra}


async def _idle() -> None:
    """Wait for every background start, record and settle of agent stages,
    for-each batches and approval decisions, and every one they scheduled."""
    while driver._recording or flow_agent_stage._pending or flow_approval_stage._pending:
        await asyncio.gather(
            *list(driver._recording),
            *list(flow_agent_stage._pending),
            *list(flow_approval_stage._pending),
            return_exceptions=True,
        )


async def _start(
    app_session: AppSessionFactory, build: Any, **context: Any
) -> tuple[m.Agent, m.FlowRun]:
    """A published agent, a starter who may run it, and a started flow whose
    stages `build(agent)` returns."""
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        spec = _spec(agent.department_id, *build(agent))
        run = await _flow_run(
            db, agent, spec, started_by=member.id, **{"customer": "ACME", **context}
        )
    await _idle()
    return agent, await _reload(app_session, run)


async def _finish(
    app_session: AppSessionFactory, run: m.FlowRun, stage_id: str, result: dict[str, Any]
) -> m.FlowRun:
    """End the stage's current run DONE with `result`; the hook records it."""
    agent_run = await _stage_run(app_session, run, stage_id)
    await _set_context(app_session, agent_run, result=result)
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.DONE)
    await _idle()
    return await _reload(app_session, run)


async def _reject(
    app_session: AppSessionFactory, run: m.FlowRun, stage_id: str, reason: str | None = None
) -> m.FlowRun:
    """A person rejects the stage's current card."""
    card = await _card(app_session, run, stage_id)
    assert card.department_id is not None
    await _decide(app_session, card, card.department_id, "reject", reason)
    await _idle()
    return await _reload(app_session, run)


async def _record(app_session: AppSessionFactory, run: m.FlowRun, stage_id: str, **kw: Any) -> None:
    async with app_session(run.tenant_id) as db:
        await record_outcome(db, flow_run_id=run.id, stage_id=stage_id, **kw)
    await _idle()


def _offer(agent: m.Agent, **rule: Any) -> list[dict[str, Any]]:
    """draft -> finance (repeats back to draft when rejected)."""
    return [
        _agent_stage("draft", agent.id),
        _approval("finance", agent.department_id, after="draft.completed", repeat=_rule(**rule)),
    ]


# --- keys --------------------------------------------------------------------


async def test_round1_keys_unchanged(app_session: AppSessionFactory) -> None:
    run_id = uuid.uuid4()
    assert run_key(run_id, "draft") == f"flow:{run_id}:draft"
    assert run_key(run_id, "draft", 2) == f"flow:{run_id}:draft:2"
    assert run_key(run_id, "draft", 1, 2) == f"flow:{run_id}:draft:r2"
    assert run_key(run_id, "draft", 3, 2) == f"flow:{run_id}:draft:r2:3"

    _agent, run = await _start(app_session, _offer)
    first = await _stage_run(app_session, run, "draft")
    # A flow with a repeat rule runs round 1 exactly as before repeats.
    assert first.idempotency_key == f"flow:{run.id}:draft"
    assert first.context["flow_stage"] == {
        "flow_run_id": str(run.id),
        "stage_id": "draft",
        "attempt": 1,
    }
    assert "round" not in stage_state(run, "draft")

    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _reject(app_session, run, "finance")
    second = await _stage_run(app_session, run, "draft")
    assert second.idempotency_key == f"flow:{run.id}:draft:r2"
    assert second.context["flow_stage"]["round"] == 2
    assert stage_state(run, "draft")["round"] == 2


# --- the round set -------------------------------------------------------------


async def test_round_set_includes_downstream_stages(app_session: AppSessionFactory) -> None:
    def build(agent: m.Agent) -> list[dict[str, Any]]:
        return [
            # Outside the round set, sharing a prefix with `draft`.
            _agent_stage("draft2", agent.id),
            _agent_stage("draft", agent.id),
            _agent_stage("check", agent.id, after="draft.completed"),
            _agent_stage("escalate", agent.id, after="check.failed"),
            _approval("finance", agent.department_id, after="check.completed", repeat=_rule()),
            _agent_stage("handover", agent.id, after="finance.approved"),
        ]

    agent, run = await _start(app_session, build)
    outside = await _stage_run(app_session, run, "draft2")
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _finish(app_session, run, "check", {"amount": 2})
    assert stage_state(run, "escalate")["status"] == "skipped"
    first_card = await _card(app_session, run, "finance")

    run = await _reject(app_session, run, "finance")

    assert run.status == "running"
    # Outside the round set: untouched, its run still going.
    assert stage_state(run, "draft2")["run_id"] == str(outside.id)
    assert stage_state(run, "draft2")["status"] == "running"
    assert outside.id not in await _cancellations(app_session, agent.tenant_id)
    # back_to fired again as round 2; everything downstream is re-armed.
    draft = stage_state(run, "draft")
    assert (draft["status"], draft["round"]) == ("running", 2)
    for stage_id in ("check", "escalate", "finance", "handover"):
        assert stage_state(run, stage_id) == {"round": 2}, stage_id
    assert run.current_stages == ["draft2", "draft"]
    assert run.context[REPEAT_KEY] == {"finance": {"round": 2, "reason": "", "from": "finance"}}
    history = run.context[HISTORY_KEY]
    assert set(history) == {"draft", "check", "escalate", "finance"}
    assert history["draft"][0]["result"] == {"amount": 1}
    assert history["draft"][0]["round"] == 1
    assert history["escalate"][0]["status"] == "skipped"
    assert history["finance"][0]["status"] == "rejected"
    assert history["finance"][0]["approval_id"] == str(first_card.id)
    # The rule stage's entry keeps why it went back, marked as an approval's.
    assert history["finance"][0]["reason"] == ""
    assert history["finance"][0]["reason_source"] == "approval"
    assert "reason" not in history["draft"][0]


async def test_side_listener_fires_in_a_later_round(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = _Scripted([_says("Nothing to do.")])
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)

    def build(agent: m.Agent) -> list[dict[str, Any]]:
        return [
            _agent_stage("draft", agent.id),
            _agent_stage("check", agent.id, after="draft.completed"),
            _agent_stage("escalate", agent.id, after="check.failed"),
            _approval("finance", agent.department_id, after="check.completed", repeat=_rule()),
        ]

    _agent, run = await _start(app_session, build)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _finish(app_session, run, "check", {"amount": 2})
    assert stage_state(run, "escalate")["status"] == "skipped"
    run = await _reject(app_session, run, "finance")

    run = await _finish(app_session, run, "draft", {"amount": 3})
    # Round 2's check ends without a result: it fails.
    await _execute(await _stage_run(app_session, run, "check"))
    run = await _reload(app_session, run)
    assert stage_state(run, "check")["status"] == "failed"
    assert stage_state(run, "finance") == {"round": 2, "kind": "approval", "status": "skipped"}
    # The listener skipped in round 1 runs on round 2's outcome.
    escalate = stage_state(run, "escalate")
    assert (escalate["status"], escalate["round"]) == ("running", 2)
    assert run.status == "running"
    assert run.current_stages == ["escalate"]


async def test_after_max_rounds_the_outcome_settles(app_session: AppSessionFactory) -> None:
    _agent, run = await _start(app_session, lambda agent: _offer(agent, max=1))
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _reject(app_session, run, "finance")
    assert run.status == "running"
    assert run.context[REPEAT_KEY]["finance"]["round"] == 2

    run = await _finish(app_session, run, "draft", {"amount": 2})
    run = await _reject(app_session, run, "finance")
    # No rounds left: the rejection settles, nothing handles it, the run ends.
    assert stage_state(run, "finance")["status"] == "rejected"
    assert stage_state(run, "finance")["round"] == 2
    assert run.status == "rejected"
    assert run.context[REPEAT_KEY]["finance"]["round"] == 2
    assert len(run.context[HISTORY_KEY]["finance"]) == 1


async def test_reason_reaches_the_rerun_agent_instruction(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = _Scripted([_submits({"amount": 7}), _says("Drafted.")])
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)

    def build(agent: m.Agent) -> list[dict[str, Any]]:
        stages = _offer(agent)
        stages[0]["agent"]["instruction"] = (
            "Draft for {{customer}} (round {{repeat.round}}). Feedback: {{repeat.reason}}"
        )
        return stages

    _agent, run = await _start(app_session, build)
    first = await _stage_run(app_session, run, "draft")
    assert first.context["task"].startswith("Draft for ACME (round 1). Feedback: \n")
    run = await _finish(app_session, run, "draft", {"amount": 1})

    await _record(app_session, run, "finance", outcome="rejected", reason="Too expensive")
    run = await _reload(app_session, run)
    assert run.context[REPEAT_KEY]["finance"]["reason"] == "Too expensive"
    assert run.context[HISTORY_KEY]["finance"][-1]["reason"] == "Too expensive"
    second = await _stage_run(app_session, run, "draft")
    assert second.context["task"].startswith("Draft for ACME (round 2). Feedback: Too expensive\n")
    await _execute(second)
    prompt = "\n".join(str(msg.content) for msg in router.requests[0].messages)
    assert "Feedback: Too expensive" in prompt
    run = await _reload(app_session, run)
    assert stage_state(run, "draft")["result"] == {"amount": 7}
    assert stage_state(run, "finance")["status"] == "waiting"


async def test_history_is_capped(app_session: AppSessionFactory) -> None:
    _agent, run = await _start(app_session, _offer)
    run = await _finish(app_session, run, "draft", {"amount": 1, "note": "x" * 900})
    # Twenty earlier entries already (seeded): the oldest one goes.
    async with app_session(run.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None
        seeded = [{"round": 0, "status": "completed", "result": {"n": i}} for i in range(20)]
        live.context = {**live.context, HISTORY_KEY: {"draft": seeded}}

    await _record(app_session, run, "finance", outcome="rejected", reason="r" * 1500)
    run = await _reload(app_session, run)
    history = run.context[HISTORY_KEY]["draft"]
    assert len(history) == HISTORY_ENTRIES
    assert history[0]["result"] == {"n": 1}
    newest = history[-1]
    assert newest["round"] == 1
    assert newest["status"] == "completed"
    assert newest["result"] == {"amount": 1, "note": "x" * HISTORY_TEXT_CHARS}
    assert newest["run_id"] is not None and newest["at"]
    assert run.context[REPEAT_KEY]["finance"]["reason"] == "r" * REPEAT_REASON_CHARS


async def test_retry_inside_round_two(app_session: AppSessionFactory) -> None:
    def build(agent: m.Agent) -> list[dict[str, Any]]:
        stages = _offer(agent)
        stages[0]["agent"]["retries"] = 1
        return stages

    agent, run = await _start(app_session, build)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _reject(app_session, run, "finance")

    first = await _stage_run(app_session, run, "draft")
    assert first.idempotency_key == f"flow:{run.id}:draft:r2"
    await _fail_run(app_session, first, "The model is unavailable")
    await _idle()
    run = await _reload(app_session, run)
    draft = stage_state(run, "draft")
    assert (draft["status"], draft["round"], draft["attempt"]) == ("running", 2, 2)
    second = await _stage_run(app_session, run, "draft")
    assert second.idempotency_key == f"flow:{run.id}:draft:r2:2"
    assert second.context["flow_stage"]["round"] == 2
    assert second.context["flow_stage"]["attempt"] == 2

    # The sweep leaves the running attempt alone.
    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage.sweep_flow_agent_stages(db)
    await _idle()
    run = await _finish(app_session, run, "draft", {"amount": 5})
    assert stage_state(run, "draft")["status"] == "completed"
    assert stage_state(run, "draft")["result"] == {"amount": 5}
    assert stage_state(run, "finance")["status"] == "waiting"
    assert len(await _runs(app_session, agent.tenant_id, FLOW_SOURCE)) == 3


# --- staleness -----------------------------------------------------------------


async def test_late_round1_results_are_ignored_for_every_kind(
    app_session: AppSessionFactory,
) -> None:
    from tests.collab.test_flow_for_each_stage import _for_each

    target: dict[str, uuid.UUID] = {}

    def build(agent: m.Agent) -> list[dict[str, Any]]:
        return [
            _agent_stage("draft", agent.id),
            _for_each("items", agent.id, "leads", "Rate {{item}}", after="draft.completed"),
            {
                "id": "handover",
                "kind": "handoff",
                "handoff": {"type": "deal.handover", "to_department_id": str(target["dept"])},
                "after": "draft.completed",
            },
            _approval("sign", agent.department_id, after="draft.completed"),
            _agent_stage(
                "review",
                agent.id,
                after="draft.completed",
                repeat=_rule(when="failed"),
            ),
        ]

    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        dept = m.Department(tenant_id=agent.tenant_id, name="Delivery")
        db.add(dept)
        db.add(m.HandoffType(tenant_id=agent.tenant_id, name="deal.handover", payload_schema={}))
        await db.flush()
        target["dept"] = dept.id
        member = await _starter(db, agent)
        run = await _flow_run(
            db,
            agent,
            _spec(agent.department_id, *build(agent)),
            started_by=member.id,
            customer="ACME",
            leads=["a"],
        )
    await _idle()
    run = await _reload(app_session, run)
    draft1 = await _stage_run(app_session, run, "draft")
    run = await _finish(app_session, run, "draft", {"amount": 1})
    batch1 = stage_state(run, "items")["batch_id"]
    handoff1 = stage_state(run, "handover")["handoff_id"]
    card1 = await _card(app_session, run, "sign")
    assert (batch1, handoff1) != (None, None)

    # The review fails: everything after draft (and draft) runs again.
    review1 = await _stage_run(app_session, run, "review")
    await _fail_run(app_session, review1, "Too vague")
    await _idle()
    run = await _reload(app_session, run)
    assert run.context[REPEAT_KEY]["review"] == {
        "round": 2,
        "reason": "Too vague",
        "from": "review",
    }
    (entry,) = run.context[HISTORY_KEY]["review"]
    assert (entry["reason"], entry["reason_source"]) == ("Too vague", "error")
    draft2 = await _stage_run(app_session, run, "draft")
    assert draft2.id != draft1.id
    async with app_session(agent.tenant_id) as db:
        assert (await db.get(m.AgentBatch, uuid.UUID(batch1))).status == "cancelled"  # type: ignore[union-attr]
        assert (await db.get(m.Handoff, uuid.UUID(handoff1))).status == "rejected"  # type: ignore[union-attr]
        assert (await db.get(m.ApprovalRequest, card1.id)).status == "expired"  # type: ignore[union-attr]

    # Round 1's agent runs ending (again) late decide nothing.
    async with app_session(agent.tenant_id) as db:
        for stale in (draft1, review1):
            live = await db.get(m.AgentRun, stale.id)
            assert live is not None
            await flow_agent_stage.record_agent_run(db, live)
    await _idle()
    run = await _reload(app_session, run)
    assert stage_state(run, "draft")["status"] == "running"
    assert stage_state(run, "draft")["run_id"] == str(draft2.id)
    assert stage_state(run, "review") == {"round": 2}

    # Round 2 reaches the same stages; round 1's batch, card and handoff end.
    run = await _finish(app_session, run, "draft", {"amount": 2})
    for stage_id in ("items", "handover", "sign", "review"):
        assert stage_state(run, stage_id)["status"] in ("running", "waiting"), stage_id
        assert stage_state(run, stage_id)["round"] == 2
    before = {s: stage_state(run, s) for s in ("items", "handover", "sign")}
    assert before["items"]["batch_id"] != batch1
    assert before["handover"]["handoff_id"] != handoff1
    assert before["sign"]["approval_id"] != str(card1.id)
    # Each recorded (and committed) as its own late arrival would be.
    async with app_session(agent.tenant_id) as db:
        await record_batch_end(db, uuid.UUID(batch1))
    async with app_session(agent.tenant_id) as db:
        stale_card = await db.get(m.ApprovalRequest, card1.id)
        assert stale_card is not None  # expired: it records as `rejected`
        await flow_approval_stage.record_decision(db, stale_card)
    async with app_session(agent.tenant_id) as db:
        stale_handoff = await db.get(m.Handoff, uuid.UUID(handoff1))
        assert stale_handoff is not None
        await on_handoff_completed(db, stale_handoff)
    await _idle()
    run = await _reload(app_session, run)
    assert run.status == "running"
    for stage_id, state in before.items():
        assert stage_state(run, stage_id) == state, stage_id


async def test_cancel_in_round_two_stops_everything(app_session: AppSessionFactory) -> None:
    def build(agent: m.Agent) -> list[dict[str, Any]]:
        return [
            *_offer(agent),
            # In the round set, still running when finance rejects.
            _agent_stage("notes", agent.id, after="draft.completed"),
        ]

    agent, run = await _start(app_session, build)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    notes1 = await _stage_run(app_session, run, "notes")
    await _transition(app_session, notes1, RunState.RUNNING)
    run = await _reject(app_session, run, "finance")
    # Asked to stop; still winding down as round 2 starts.
    assert (await _cancellations(app_session, agent.tenant_id)) == {notes1.id: FLOW_CANCELLED_KIND}
    async with app_session(agent.tenant_id) as db:
        assert (await db.get(m.AgentRun, notes1.id)).state == RunState.RUNNING.value  # type: ignore[union-attr]

    run = await _finish(app_session, run, "draft", {"amount": 2})
    notes2 = await _stage_run(app_session, run, "notes")
    card2 = await _card(app_session, run, "finance")
    assert notes2.idempotency_key == f"flow:{run.id}:notes:r2"

    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id, with_for_update=True)
        assert live is not None
        await cancel_flow_run(db, live)
    await _idle()

    cancelled = await _cancellations(app_session, agent.tenant_id)
    assert cancelled[notes1.id] == FLOW_CANCELLED_KIND
    assert cancelled[notes2.id] == FLOW_CANCELLED_KIND
    async with app_session(agent.tenant_id) as db:
        assert (await db.get(m.ApprovalRequest, card2.id)).status == "expired"  # type: ignore[union-attr]
        open_cards = (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.status == "pending"))
        ).all()
    assert open_cards == []

    # Both rounds' runs wind down; nothing records or fires afterwards.
    await _transition(app_session, notes1, RunState.INTERRUPTED)
    await _transition(app_session, notes2, RunState.INTERRUPTED)
    await _idle()
    run = await _reload(app_session, run)
    assert run.status == "cancelled"
    assert stage_state(run, "notes")["status"] == "skipped"
    assert stage_state(run, "finance")["status"] == "skipped"
    assert stage_state(run, "notes")["round"] == 2


async def _go_back_once(app_session: AppSessionFactory, build: Any = _offer, **context: Any) -> Any:
    """Start `build`, finish draft and reject finance: round 2 is running."""
    agent, run = await _start(app_session, build, **context)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _reject(app_session, run, "finance")
    assert stage_state(run, "draft")["round"] == 2
    return agent, run


async def test_round1_refusal_after_go_back_leaves_round_two_untouched(
    app_session: AppSessionFactory,
) -> None:
    agent, run = await _go_back_once(app_session)
    draft = stage_state(run, "draft")
    assert draft["status"] == "running" and draft.get("run_id")

    # A round-1 start refusal (a reach check that ran before the go-back)
    # lands now: round 2 keeps running.
    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage._fail(
            db, agent.tenant_id, run.id, "draft", "The agent was archived", round_no=1, attempt=1
        )
    # A late outcome for a stage the repeat re-armed (not fired again yet).
    await _record(app_session, run, "finance", outcome="failed", error="The card is gone")
    run = await _reload(app_session, run)
    assert run.status == "running"
    assert stage_state(run, "draft") == draft
    assert stage_state(run, "finance") == {"round": 2}


async def test_stamp_cancels_a_stale_round_run(app_session: AppSessionFactory) -> None:
    from oc8.runtime.intake import enqueue_run

    agent, run = await _go_back_once(app_session)
    draft = stage_state(run, "draft")
    # A round-1 retry whose enqueue committed only after the go-back's
    # withdraw looked for runs to stop.
    async with app_session(agent.tenant_id) as db:
        stray, _ = await enqueue_run(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            context={"task": "late"},
            source=FLOW_SOURCE,
            idempotency_key=run_key(run.id, "draft", 2, 1),
        )
    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage._stamp(
            db, flow_run_id=run.id, stage_id="draft", agent_run_id=stray.id, attempt=2
        )
    assert (await _cancellations(app_session, agent.tenant_id))[stray.id] == FLOW_CANCELLED_KIND
    run = await _reload(app_session, run)
    assert stage_state(run, "draft") == draft


async def test_stage_scoped_withdraw_leaves_outside_work_untouched(
    app_session: AppSessionFactory,
) -> None:
    from tests.collab.test_flow_for_each_stage import _for_each

    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        dept = m.Department(tenant_id=agent.tenant_id, name="Delivery")
        db.add(dept)
        db.add(m.HandoffType(tenant_id=agent.tenant_id, name="deal.ship", payload_schema={}))
        await db.flush()
        member = await _starter(db, agent)
        stages = [
            # Outside the round set, each with open work.
            _for_each("rate", agent.id, "leads", "Rate {{item}}"),
            _approval("sign", agent.department_id),
            {
                "id": "ship",
                "kind": "handoff",
                "handoff": {"type": "deal.ship", "to_department_id": str(dept.id)},
            },
            *_offer(agent),
        ]
        run = await _flow_run(
            db,
            agent,
            _spec(agent.department_id, *stages),
            started_by=member.id,
            customer="ACME",
            leads=["a"],
        )
    await _idle()
    run = await _reload(app_session, run)
    outside = {s: stage_state(run, s) for s in ("rate", "sign", "ship")}
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _reject(app_session, run, "finance")
    assert stage_state(run, "draft")["round"] == 2

    for stage_id, state in outside.items():
        assert stage_state(run, stage_id) == state, stage_id
    async with app_session(agent.tenant_id) as db:
        batch = await db.get(m.AgentBatch, uuid.UUID(outside["rate"]["batch_id"]))
        card = await db.get(m.ApprovalRequest, uuid.UUID(outside["sign"]["approval_id"]))
        handoff = await db.get(m.Handoff, uuid.UUID(outside["ship"]["handoff_id"]))
    assert batch is not None and batch.status not in ("cancelled", "failed")
    assert card is not None and card.status == "pending"
    assert handoff is not None and handoff.status == "pending"
    assert await _cancellations(app_session, agent.tenant_id) == {}


async def test_timeout_sweep_ignores_a_round1_run(app_session: AppSessionFactory) -> None:
    def build(agent: m.Agent) -> list[dict[str, Any]]:
        notes = _agent_stage("notes", agent.id, after="draft.completed")
        notes["agent"]["timeout_minutes"] = 5
        return [*_offer(agent), notes]

    agent, run = await _start(app_session, build)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    notes1 = await _stage_run(app_session, run, "notes")
    await _transition(app_session, notes1, RunState.RUNNING)
    run = await _reject(app_session, run, "finance")
    # Asked to stop by the go-back; still running, and now past its limit.
    await _age_transitions(app_session, notes1, 10)
    async with app_session(agent.tenant_id) as db:
        timed_out = await flow_agent_stage._time_out(
            db, flow_run_id=run.id, stage_id="notes", run_id=notes1.id, minutes=5
        )
    assert timed_out is False
    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage.sweep_flow_agent_stages(db)
    await _idle()

    assert await _cancellations(app_session, agent.tenant_id) == {notes1.id: FLOW_CANCELLED_KIND}
    run = await _reload(app_session, run)
    assert stage_state(run, "notes") == {"round": 2}
    assert stage_state(run, "draft")["status"] == "running"


async def test_back_to_skipped_in_the_new_round_settles_the_outcome(
    app_session: AppSessionFactory,
) -> None:
    def build(agent: m.Agent) -> list[dict[str, Any]]:
        stages = _offer(agent)
        stages[0]["condition"] = "$.go > 0"
        return stages

    agent, run = await _start(app_session, build, go=1)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    # The condition no longer holds when finance rejects.
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None
        live.context = {**live.context, "go": 0}
    run = await _reject(app_session, run, "finance")

    # Nothing re-ran: the rejection settles and, unhandled, ends the run.
    assert stage_state(run, "draft")["status"] == "skipped"
    assert stage_state(run, "finance")["status"] == "rejected"
    assert stage_state(run, "finance")["round"] == 2
    assert run.status == "rejected"
    assert run.context[REPEAT_KEY]["finance"]["round"] == 2


async def test_all_skipped_round_still_fires_the_rejection_listener(
    app_session: AppSessionFactory,
) -> None:
    def build(agent: m.Agent) -> list[dict[str, Any]]:
        stages = _offer(agent)
        stages[0]["condition"] = "$.go > 0"
        stages.append(_approval("escalate", agent.department_id, after="finance.rejected"))
        return stages

    agent, run = await _start(app_session, build, go=1)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None
        live.context = {**live.context, "go": 0}
    run = await _reject(app_session, run, "finance")

    # Round 2 is all skipped: finance keeps its rejection, and the listener
    # downstream of it (skipped with the round) is judged against it again.
    assert stage_state(run, "draft")["status"] == "skipped"
    assert stage_state(run, "finance")["status"] == "rejected"
    escalate = stage_state(run, "escalate")
    assert (escalate["status"], escalate["round"]) == ("waiting", 2)
    assert run.status == "running"
    assert run.current_stages == ["escalate"]


# --- reason ------------------------------------------------------------------


async def test_decided_rejection_note_reaches_the_rerun_instruction(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = _Scripted([_submits({"amount": 7}), _says("Drafted.")])
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)

    def build(agent: m.Agent) -> list[dict[str, Any]]:
        stages = _offer(agent)
        stages[0]["agent"]["instruction"] = "Draft it. Feedback: {{repeat.reason}}"
        return stages

    _agent, run = await _start(app_session, build)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _reject(app_session, run, "finance", "Preis zu hoch")

    assert run.context[REPEAT_KEY]["finance"]["reason"] == "Preis zu hoch"
    entry = run.context[HISTORY_KEY]["finance"][-1]
    assert (entry["reason"], entry["reason_source"]) == ("Preis zu hoch", "approval")
    second = await _stage_run(app_session, run, "draft")
    assert "Feedback: Preis zu hoch" in second.context["task"]
    await _execute(second)
    prompt = "\n".join(str(msg.content) for msg in router.requests[0].messages)
    assert "Feedback: Preis zu hoch" in prompt


@pytest.mark.parametrize(
    ("oscar", "reason", "private"),
    [(True, "They are broke", True), (False, "They are broke", False), (True, None, False)],
)
async def test_a_reason_marks_the_next_round_as_told_it(
    app_session: AppSessionFactory, oscar: bool, reason: str | None, private: bool
) -> None:
    """It is a colleague's word. Oscar has his out of a conversation with whom he decides
    for."""
    _agent, run = await _start(app_session, _offer)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    first = entries_of((await _stage_run(app_session, run, "draft")).context)
    assert not {PRIVATE_WORDS, COLLEAGUES} & first
    card = await _card(app_session, run, "finance")
    assert card.department_id is not None
    async with app_session(card.tenant_id) as db:
        actor: Any = await _approver(db, card.tenant_id, card.department_id)
        if oscar:
            actor = AgentActor(member=actor.member, scope=actor.scope)
        live = await db.get_one(m.ApprovalRequest, card.id)
        of = {"tenant_id": card.tenant_id, "actor": actor, "reason": reason}
        await decide_approval(db, live, decision="reject", **of)
    await _idle()
    second = await _stage_run(app_session, await _reload(app_session, run), "draft")
    assert second.context[FLOW_STAGE_KEY]["round"] == 2
    assert (PRIVATE_WORDS in entries_of(second.context)) is private
    assert (COLLEAGUES in entries_of(second.context)) is (reason is not None)


async def test_expired_card_settles_rejected_without_repeat(
    app_session: AppSessionFactory,
) -> None:
    _agent, run = await _start(app_session, _offer)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    card = await _card(app_session, run, "finance")
    async with app_session(run.tenant_id) as db:
        await db.execute(
            update(m.ApprovalRequest)
            .where(m.ApprovalRequest.id == card.id)
            .values(expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1))
        )
    async with app_session(run.tenant_id) as db:
        await flow_approval_stage.expire_due_flow_approvals(db)
    await _idle()
    run = await _reload(app_session, run)

    assert (await _card(app_session, run, "finance")).status == "expired"
    assert stage_state(run, "finance")["status"] == "rejected"
    assert run.status == "rejected"
    assert REPEAT_KEY not in run.context
    assert HISTORY_KEY not in run.context


async def test_agent_failure_reason_is_its_error(app_session: AppSessionFactory) -> None:
    def build(agent: m.Agent) -> list[dict[str, Any]]:
        return [
            _agent_stage("draft", agent.id),
            _agent_stage("review", agent.id, after="draft.completed", repeat=_rule(when="failed")),
        ]

    _agent, run = await _start(app_session, build)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    review = await _stage_run(app_session, run, "review")
    await _fail_run(app_session, review, "The model is unavailable")
    await _idle()
    run = await _reload(app_session, run)

    assert run.context[REPEAT_KEY]["review"]["reason"] == "The model is unavailable"
    (entry,) = run.context[HISTORY_KEY]["review"]
    assert (entry["reason"], entry["reason_source"]) == ("The model is unavailable", "error")


async def test_reason_is_capped(app_session: AppSessionFactory) -> None:
    _agent, run = await _start(app_session, _offer)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _reject(app_session, run, "finance", "n" * 5000)

    assert run.context[REPEAT_KEY]["finance"]["reason"] == "n" * REPEAT_REASON_CHARS
    assert len(run.context[HISTORY_KEY]["finance"][-1]["reason"]) == REPEAT_REASON_CHARS
