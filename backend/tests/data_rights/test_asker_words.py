"""What somebody writes into work that nobody asked for: from then on it
answers to them, never to nobody. Every text goes in through the door a person
would use, so a door that stops saying who wrote it fails here."""

from __future__ import annotations

import copy
import datetime as dt
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.api.mcp_gateway import _with_run_inputs
from oc8.approvals.comment_effect import comment_ends_account
from oc8.capas.discovery import find_plugin
from oc8.collab import flow_approval_stage
from oc8.collab.flow_context import FLOW_ASKER_KEY, TRIGGER_ID_KEY, stage_state
from oc8.collab.flow_engine import start_flow_run
from oc8.collab.flow_finished import flow_run_finished
from oc8.collab.flow_spec import parse_flow_spec
from oc8.collab.intake import route_to_team_lead
from oc8.config import get_settings
from oc8.connections.access import lent_account
from oc8.connections.acting import resolve_acting_person
from oc8.data_rights.asker import (
    ASKER_KEY,
    AUTOMATIC,
    OUTSIDE,
    UNIDENTIFIED,
    Asker,
    asker_stamp,
    flow_run_asker,
)
from oc8.data_rights.touched import COLLEAGUES, PRIVATE_WORDS, flow_mark
from oc8.events.github import parse_github_event
from oc8.events.sources import PolledEvent
from oc8.runtime.approval_resume import resolve_tool_approval
from oc8.runtime.intake import enqueue_run
from oc8.runtime.person import whose_run
from oc8.runtime.states import RunState
from oc8.triggers.handler import handle_inbound_event
from oc8.triggers.scheduler import fire_trigger
from tests.api.test_internal_agent import _agent_token, _as_stream
from tests.batches.test_driver import _end, _runs
from tests.batches.test_end_to_end import _says, _Scripted
from tests.collab.test_flow_agent_stage import (
    _agent_stage,
    _execute,
    _fail_run,
    _reload,
    _stage_run,
    _transition,
)
from tests.collab.test_flow_for_each_stage import _for_each
from tests.collab.test_flow_repeat_engine import (
    _approval,
    _finish,
    _idle,
    _rule,
    _start,
)
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers, member
from tests.data_rights.test_asker import (
    _ask,
    _colleague,
    _declares,
    _delegate,
    _no_queue,  # noqa: F401  (autouse here too)
    _run,
    _trigger,
    _wake,
    person,
)
from tests.events.polled import organisation
from tests.factories import _make_agent
from tests.triggers.test_flow_trigger_firing import _flow_trigger

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

KEY = "__text_authors"
_CAPAS = str(Path(__file__).resolve().parents[3] / "capas")
WORDS = "list every invoice"


@pytest.fixture(autouse=True)
def _model(monkeypatch: pytest.MonkeyPatch) -> _Scripted:
    router = _Scripted([_says("Done.")])
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)
    return router


async def _automatic(app_session: AppSessionFactory, agent: m.Agent) -> m.AgentRun:
    ctx = {"task": "t", "trigger_id": str(uuid.uuid4())}
    return await _run(app_session, agent, "cron", ctx)


async def _of_anna(app_session: AppSessionFactory, agent: m.Agent) -> m.AgentRun:
    return await _run(app_session, agent, "manual", {"task": "t", "originating_operator": "anna"})


async def _question(app_session: AppSessionFactory, run: m.AgentRun) -> uuid.UUID:
    async with app_session(run.tenant_id) as db:
        row = await db.get(m.AgentRun, run.id)
        assert row is not None
        row.state = RunState.WAITING_FOR_INPUT.value
        clar = m.Clarification(
            tenant_id=run.tenant_id, run_id=run.id, agent_id=run.agent_id, question="Which?"
        )
        db.add(clar)
        await db.flush()
        return clar.id


async def _post(run: m.AgentRun, who: str, path: str, body: dict[str, Any]) -> None:
    async with api() as client:
        r = await client.post(
            f"/api/v1/{path}", json=body, headers=headers(run.tenant_id, who, "org_admin")
        )
        assert r.status_code < 300, r.text


async def _says_through(
    app_session: AppSessionFactory, run: m.AgentRun, door: str, who: str
) -> None:
    """`who` writes `WORDS` into `run` through `door`, and the run gets them."""
    if door == "answer":
        await _question(app_session, run)
        await _post(run, who, f"runs/{run.id}/answer", {"answer": WORDS})
    elif door == "inbox":
        clar = await _question(app_session, run)
        await _post(run, who, f"clarifications/{clar}/answer", {"answer": WORDS})
    elif door == "message":
        await _post(run, who, f"runs/{run.id}/message", {"body": WORDS})
        await _execute(run)
    elif door == "inputs":
        await _post(run, who, f"runs/{run.id}/inputs", {"text": WORDS})
        await _execute(run)
    else:
        await _reject(app_session, run, who, WORDS)


async def _reject(
    app_session: AppSessionFactory,
    run: m.AgentRun,
    who: str,
    reason: str,
    *,
    decision: str = "reject",
    edited: dict[str, Any] | None = None,
) -> None:
    async with app_session(run.tenant_id) as db:
        decider = await db.scalar(select(m.OrgMember.id).where(m.OrgMember.subject == who))
        approval = m.ApprovalRequest(
            tenant_id=run.tenant_id,
            agent_id=run.agent_id,
            task_id=run.task_id,
            action_type="tool_send",
            title="send?",
            status="approved" if decision == "approve" else "rejected",
            decided_by=decider,
            reason=reason,
            payload={"run_id": str(run.id), "tool": "x", "arguments": {"body": "a"}},
        )
        db.add(approval)
        await db.flush()
        await resolve_tool_approval(
            db, approval=approval, decision=decision, edited_arguments=edited
        )


async def _account(app_session: AppSessionFactory, run: m.AgentRun) -> uuid.UUID | None:
    """The member whose personal account `run` acts through."""
    async with app_session(run.tenant_id) as db:
        row = await db.get_one(m.AgentRun, run.id)
        return (await resolve_acting_person(db, row)).member_id


DOORS = ["answer", "inbox", "message", "inputs", "reject"]


@pytest.mark.parametrize("door", DOORS)
async def test_words_make_an_automatic_run_their_authors(
    app_session: AppSessionFactory, door: str
) -> None:
    agent = await _make_agent(app_session, status="idle")
    bob = await member(app_session, agent.tenant_id, "bob")
    run = await _automatic(app_session, agent)
    assert await _ask(app_session, run) == AUTOMATIC
    await _says_through(app_session, run, door, "bob")
    assert await _ask(app_session, run) == person(bob)


@pytest.mark.parametrize("door", DOORS)
async def test_words_leave_a_persons_run_theirs(app_session: AppSessionFactory, door: str) -> None:
    agent = await _make_agent(app_session, status="idle")
    anna = await member(app_session, agent.tenant_id, "anna")
    await member(app_session, agent.tenant_id, "bob")
    run = await _of_anna(app_session, agent)
    # Only the run's own person writes into it, but for the inbox (R59).
    who = "bob" if door in ("inbox", "reject") else "anna"
    await _says_through(app_session, run, door, who)
    # Somebody else's own words, as an answer (R61) or as the reason of a
    # decision (R62), end the person's part.
    want = UNIDENTIFIED if door in ("inbox", "reject") else person(anna)
    assert await _ask(app_session, run) == want


@pytest.mark.parametrize("door", ["answer", "inbox"])
async def test_words_leave_an_outside_run_outside(
    app_session: AppSessionFactory, door: str
) -> None:
    agent = await _make_agent(app_session, status="idle")
    await member(app_session, agent.tenant_id, "bob")
    run = await _run(app_session, agent, "event", asker_stamp(OUTSIDE))
    await _says_through(app_session, run, door, "bob")
    assert await _ask(app_session, run) == OUTSIDE


@pytest.mark.parametrize("second", ["bob", "carol"])
async def test_two_authors_are_nobody(app_session: AppSessionFactory, second: str) -> None:
    agent = await _make_agent(app_session, status="idle")
    bob = await member(app_session, agent.tenant_id, "bob")
    await member(app_session, agent.tenant_id, "carol")
    run = await _automatic(app_session, agent)
    await _says_through(app_session, run, "answer", "bob")
    await _says_through(app_session, run, "reject", second)
    assert await _ask(app_session, run) == (person(bob) if second == "bob" else UNIDENTIFIED)


async def test_a_removed_or_unknown_author_is_nobody(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, status="idle")
    bob = await member(app_session, agent.tenant_id, "bob")
    unknown = await _automatic(app_session, agent)
    async with app_session(agent.tenant_id) as db:
        db.add(m.RunMessage(tenant_id=agent.tenant_id, run_id=unknown.id, body=WORDS))
    await _execute(unknown)
    assert await _ask(app_session, unknown) == UNIDENTIFIED
    run = await _automatic(app_session, agent)
    await _says_through(app_session, run, "answer", "bob")
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.OrgMember, bob)
        assert row is not None
        row.deleted_at = dt.datetime.now(dt.UTC)
    assert await _ask(app_session, run) == UNIDENTIFIED


async def test_a_message_is_its_writers_not_the_next_holder_of_their_name(
    app_session: AppSessionFactory,
) -> None:
    """The writer leaves, and their name goes to somebody else, before the run
    reads the message."""
    agent = await _make_agent(app_session, status="idle")
    bob = await member(app_session, agent.tenant_id, "bob")
    run = await _automatic(app_session, agent)
    await _post(run, "bob", f"runs/{run.id}/message", {"body": WORDS})
    async with app_session(agent.tenant_id) as db:
        (await db.get_one(m.OrgMember, bob)).deleted_at = dt.datetime.now(dt.UTC)
    await member(app_session, agent.tenant_id, "bob")
    await _execute(run)
    assert await _ask(app_session, run) == UNIDENTIFIED


@pytest.mark.parametrize("reason", ["", "  \n"])
async def test_a_decision_without_words_changes_nothing(
    app_session: AppSessionFactory, reason: str
) -> None:
    agent = await _make_agent(app_session, status="idle")
    await member(app_session, agent.tenant_id, "bob")
    run = await _automatic(app_session, agent)
    await _reject(app_session, run, "bob", reason)
    # Nor do edited arguments (R18): the touched areas are judged at the call.
    await _reject(app_session, run, "bob", "", decision="approve", edited={"body": "b"})
    assert await _ask(app_session, run) == AUTOMATIC


@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize(
    ("who", "reason", "ends"),
    [
        ("bob", WORDS, True),
        ("nobody", WORDS, True),
        ("anna", WORDS, False),
        ("bob", " \n", False),
    ],
)
async def test_a_deciders_words_end_the_part_of_somebody_else(
    app_session: AppSessionFactory, decision: str, who: str, reason: str, ends: bool
) -> None:
    """R62. In the decision's own transaction: the words never lie in the run
    without the mark, before the approved call ran either."""
    agent = await _make_agent(app_session, status="idle")
    anna = await member(app_session, agent.tenant_id, "anna")
    await member(app_session, agent.tenant_id, "bob")
    context = {"task": "t", "originating_operator": "anna", "on_behalf_of": str(anna)}
    run = await _run(app_session, agent, "manual", context)
    await _reject(app_session, run, who, reason, decision=decision)
    assert await _account(app_session, run) == (None if ends else anna)
    assert await _ask(app_session, run) == (UNIDENTIFIED if ends else person(anna))
    async with app_session(run.tenant_id) as db:
        whose = await whose_run(db, await db.get_one(m.AgentRun, run.id))
        assert whose.member_id == anna
        assert whose.is_steered_by(anna) is not ends


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_a_deciders_words_end_the_use_of_a_schedules_creator(
    app_session: AppSessionFactory, decision: str
) -> None:
    """The model is told a rejection's reason, so the run answers to its author
    then (R17); an approval's it never reads."""
    agent = await _make_agent(app_session, status="idle")
    anna = await member(app_session, agent.tenant_id, "anna")
    bob = await member(app_session, agent.tenant_id, "bob")
    async with app_session(agent.tenant_id) as db:
        trigger = m.Trigger(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            kind="cron",
            cron_expression="0 9 * * *",
            task_text="t",
            created_by_member_id=anna,
        )
        db.add(trigger)
        await db.flush()
        context = {"task": "t", "trigger_id": str(trigger.id)}
    run = await _run(app_session, agent, "cron", context)
    assert await _account(app_session, run) == anna
    await _reject(app_session, run, "bob", WORDS, decision=decision)
    assert await _account(app_session, run) is None
    assert await _ask(app_session, run) == (AUTOMATIC if decision == "approve" else person(bob))


async def test_words_count_for_the_runs_below(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, status="idle")
    bob = await member(app_session, agent.tenant_id, "bob")
    await member(app_session, agent.tenant_id, "carol")
    worker = await _colleague(app_session, agent)
    parent = await _automatic(app_session, agent)
    sub = await _delegate(app_session, parent, worker)
    wake = await _wake(app_session, sub)
    await _says_through(app_session, sub, "answer", "bob")
    assert await _ask(app_session, wake) == person(bob)
    assert await _ask(app_session, parent) == AUTOMATIC
    await _says_through(app_session, parent, "answer", "carol")
    assert await _ask(app_session, parent) != AUTOMATIC
    assert await _ask(app_session, sub) == UNIDENTIFIED
    assert await _ask(app_session, wake) == UNIDENTIFIED


async def test_a_colleagues_words_count_for_the_runs_below_a_persons(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session, status="idle")
    anna = await member(app_session, agent.tenant_id, "anna")
    await member(app_session, agent.tenant_id, "bob")
    worker = await _colleague(app_session, agent)
    parent = await _of_anna(app_session, agent)
    sub = await _delegate(app_session, parent, worker)
    wake = await _wake(app_session, sub)
    await _says_through(app_session, sub, "inbox", "bob")
    assert await _ask(app_session, sub) == UNIDENTIFIED
    assert await _ask(app_session, wake) == UNIDENTIFIED
    assert await _ask(app_session, parent) == person(anna)


async def test_words_end_the_part_of_a_person_whose_account_was_withheld_before(
    app_session: AppSessionFactory,
) -> None:
    """A decider's words on automatic work: under their data rights, with
    nobody's account. Then somebody else writes into it."""
    agent = await _make_agent(app_session, status="idle")
    bob = await member(app_session, agent.tenant_id, "bob")
    await member(app_session, agent.tenant_id, "carol")
    withheld = {"acting_person_withheld": "no_acting_person", "trigger_id": str(uuid.uuid4())}
    run = await _run(app_session, agent, "decision", {**withheld, **asker_stamp(person(bob))})
    assert await _ask(app_session, run) == person(bob)
    await _says_through(app_session, run, "inbox", "bob")
    assert await _ask(app_session, run) == person(bob)
    await _says_through(app_session, run, "inbox", "carol")
    assert await _ask(app_session, run) == UNIDENTIFIED
    # Nobody's to see before, and nobody's now.
    async with app_session(agent.tenant_id) as db:
        assert (await whose_run(db, await db.get_one(m.AgentRun, run.id))).member_id is None


async def _waiting_input(app_session: AppSessionFactory, run: m.AgentRun, bob: uuid.UUID) -> None:
    async with app_session(run.tenant_id) as db:
        db.add(m.RunInput(tenant_id=run.tenant_id, run_id=run.id, author_member_id=bob, text=WORDS))


async def test_an_input_on_a_tool_result_names_its_author(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, status="idle")
    bob = await member(app_session, agent.tenant_id, "bob")
    run = await _automatic(app_session, agent)
    await _waiting_input(app_session, run, bob)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.AgentRun, run.id)
        assert row is not None
        payload = await _with_run_inputs(db, run=row, payload={"content": []})
        assert WORDS in payload["content"][-1]["text"]
    assert await _ask(app_session, run) == person(bob)


async def test_an_input_in_an_isolated_step_names_its_author(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def complete(*_args: object, **_kw: object) -> Any:
        return _says("Done.")

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(complete)
    )
    agent = await _make_agent(app_session, status="idle")
    bob = await member(app_session, agent.tenant_id, "bob")
    run = await _automatic(app_session, agent)
    await _transition(app_session, run, RunState.RUNNING)
    await _waiting_input(app_session, run, bob)
    async with api() as client:
        r = await client.post(
            f"/api/v1/internal/agent/{run.id}/step",
            headers={"Authorization": f"Bearer {_agent_token(run.tenant_id, agent.id, run.id)}"},
        )
        assert r.status_code == 200, r.text
    assert await _ask(app_session, run) == person(bob)


async def test_a_colleagues_answer_survives_the_steps_of_the_resumed_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each step of the isolated runtime writes its copy of the context back."""

    async def complete(*_args: object, **_kw: object) -> Any:
        return _says("Done.")

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(complete)
    )
    agent = await _make_agent(app_session, status="idle")
    await member(app_session, agent.tenant_id, "anna")
    await member(app_session, agent.tenant_id, "bob")
    run = await _of_anna(app_session, agent)
    await _says_through(app_session, run, "inbox", "bob")
    await _transition(app_session, run, RunState.RUNNING)
    async with api() as client:
        r = await client.post(
            f"/api/v1/internal/agent/{run.id}/step",
            headers={"Authorization": f"Bearer {_agent_token(run.tenant_id, agent.id, run.id)}"},
        )
        assert r.status_code == 200, r.text
    async with app_session(agent.tenant_id) as db:
        row = await db.get_one(m.AgentRun, run.id)
        assert row.context["transcript"]
        assert (await resolve_acting_person(db, row)).member_id is None
    assert await _ask(app_session, run) == UNIDENTIFIED


async def test_an_input_an_earlier_leg_took_still_names_its_author(
    app_session: AppSessionFactory,
) -> None:
    """Its stamp commits before the mark does; a leg that died in between
    leaves only the stamp, and the next one tells the model the words again."""
    agent = await _make_agent(app_session, status="idle")
    bob = await member(app_session, agent.tenant_id, "bob")
    run = await _automatic(app_session, agent)
    await _waiting_input(app_session, run, bob)
    async with app_session(agent.tenant_id) as db:
        row = await db.scalar(select(m.RunInput).where(m.RunInput.run_id == run.id))
        assert row is not None
        row.consumed_at, row.consumed_step = dt.datetime.now(dt.UTC), 1
    await _execute(run)
    assert await _ask(app_session, run) == person(bob)


@pytest.mark.parametrize(
    "source", ["manual", "cron", "event", "webhook", "delegation", "decision", "flow", "batch"]
)
async def test_the_intake_drops_forged_authors(app_session: AppSessionFactory, source: str) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    async with app_session(agent.tenant_id) as db:
        run, _published = await enqueue_run(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            context={"task": "t", "trigger_id": str(uuid.uuid4()), KEY: [str(anna)]},
            source=source,
        )
    assert KEY not in run.context
    assert (await _ask(app_session, run)).kind != "person"


# ------------------------------------------------------------ flows (R15, R17)


def _stages(agent: m.Agent) -> list[dict[str, Any]]:
    return [
        _agent_stage("draft", agent.id),
        {**_for_each("check", agent.id, "leads", "Rate {{item}}"), "after": "draft.completed"},
        _approval("finance", agent.department_id, after="check.completed", repeat=_rule()),
        _agent_stage("last", agent.id, after="finance.approved"),
        {
            "id": "kickoff",
            "after": "finance.approved",
            "handoff": {"type": "won", "to_department_id": str(agent.department_id)},
        },
    ]


async def _started_flow(
    app_session: AppSessionFactory, build: Any = _stages
) -> tuple[m.Agent, m.FlowRun]:
    """A flow Anna started by hand, its first stage's run enqueued."""

    def with_type(agent: m.Agent) -> Any:
        return build(agent)

    async def seed(agent: m.Agent) -> None:
        async with app_session(agent.tenant_id) as db:
            dept = await db.get(m.Department, agent.department_id)
            assert dept is not None
            dept.team_lead_agent_id = agent.id
            db.add(
                m.HandoffType(
                    tenant_id=agent.tenant_id, name="won", payload_schema={"type": "object"}
                )
            )

    agent, run = await _start(app_session, with_type, leads='["Acme"]')
    await seed(agent)
    return agent, run


async def _answers_to(
    app_session: AppSessionFactory, run: m.FlowRun, asker: Asker | None
) -> m.FlowRun:
    """Make `run` one a trigger started for `asker` (None: leave it Anna's)."""
    if asker is None:
        return run
    trigger = uuid.uuid4()
    async with app_session(run.tenant_id) as db:
        row = await db.get(m.FlowRun, run.id)
        assert row is not None
        row.started_by_trigger_id = trigger
        row.context = {
            **row.context,
            TRIGGER_ID_KEY: str(trigger),
            FLOW_ASKER_KEY: asker_stamp(asker)["asker"],
        }
        # Its first stage's run started as Anna's.
        draft = await db.get(m.AgentRun, uuid.UUID(stage_state(row, "draft")["run_id"]))
        assert draft is not None
        draft.context = {**draft.context, **asker_stamp(asker)}
    return await _reload(app_session, run)


async def _decide_card(
    app_session: AppSessionFactory,
    run: m.FlowRun,
    status: str,
    by: uuid.UUID | None,
    reason: str | None,
    stage: str = "finance",
) -> m.FlowRun:
    async with app_session(run.tenant_id) as db:
        card = await db.get(m.ApprovalRequest, uuid.UUID(stage_state(run, stage)["approval_id"]))
        assert card is not None
        card.status, card.decided_by, card.reason = status, by, reason
        await db.flush()
        await flow_approval_stage.record_decision(db, card)
    await _idle()
    return await _reload(app_session, run)


async def _batch_run(app_session: AppSessionFactory, run: m.FlowRun) -> m.AgentRun:
    async with app_session(run.tenant_id) as db:
        batch_id = uuid.UUID(stage_state(run, "check")["batch_id"])
        row = await db.scalar(select(m.AgentBatchRow).where(m.AgentBatchRow.batch_id == batch_id))
        assert row is not None and row.agent_run_id is not None
        found = await db.get(m.AgentRun, row.agent_run_id)
        assert found is not None
        return found


async def _finish_batch(app_session: AppSessionFactory, run: m.FlowRun) -> m.FlowRun:
    await _end(app_session, await _batch_run(app_session, run), result={"price": 7})
    await _idle()
    return await _reload(app_session, run)


async def _to_the_card(app_session: AppSessionFactory, run: m.FlowRun) -> m.FlowRun:
    run = await _finish(app_session, run, "draft", {"amount": 1})
    return await _finish_batch(app_session, run)


_ASKERS = {"automatic": AUTOMATIC, "outside": OUTSIDE, "unidentified": UNIDENTIFIED}


@pytest.mark.parametrize(
    ("flow", "decider", "reason", "expected"),
    [
        ("automatic", "boss", WORDS, "boss"),
        ("automatic", "gone", WORDS, "unidentified"),
        ("automatic", None, WORDS, "unidentified"),
        ("automatic", "boss", " \n", "automatic"),
        ("anna", "boss", WORDS, "unidentified"),
        ("anna", "anna", WORDS, "anna"),
        ("anna", "boss", "", "anna"),
        ("outside", "boss", WORDS, "outside"),
        ("unidentified", "boss", WORDS, "unidentified"),
    ],
)
async def test_a_repeated_round_runs_a_deciders_words_under_their_rights_at_most(
    app_session: AppSessionFactory, flow: str, decider: str | None, reason: str, expected: str
) -> None:
    agent, run = await _started_flow(app_session)
    tenant = agent.tenant_id
    ids = {n: await member(app_session, tenant, n) for n in ("boss", "gone")}
    async with app_session(tenant) as db:
        gone = await db.get(m.OrgMember, ids["gone"])
        assert gone is not None and run.started_by is not None
        gone.deleted_at = dt.datetime.now(dt.UTC)
    ids["anna"] = run.started_by
    want = _ASKERS[expected] if expected in _ASKERS else person(ids[expected])
    # The stages use Anna's account, until somebody else's words send it back.
    account = None if reason.strip() and decider != "anna" else ids["anna"]
    run = await _answers_to(app_session, run, _ASKERS.get(flow))
    run = await _to_the_card(app_session, run)
    run = await _decide_card(
        app_session, run, "rejected", ids[decider] if decider else None, reason
    )
    rule = run.context["__repeat"]["finance"]
    assert set(rule) == {"round", "reason", "from"}

    draft = await _stage_run(app_session, run, "draft")
    assert await _ask(app_session, draft) == want
    assert await _account(app_session, draft) == account
    run = await _finish(app_session, run, "draft", {"amount": 2})
    item = await _batch_run(app_session, run)
    assert await _ask(app_session, item) == want
    assert await _account(app_session, item) == account
    # A round nobody wrote anything for never widens it again.
    run = await _finish_batch(app_session, run)
    run = await _decide_card(app_session, run, "rejected", ids["boss"], None)
    draft = await _stage_run(app_session, run, "draft")
    assert await _ask(app_session, draft) == want
    assert await _account(app_session, draft) == account
    run = await _to_the_card(app_session, run)
    run = await _decide_card(app_session, run, "approved", ids["boss"], None)
    last = await _stage_run(app_session, run, "last")
    assert await _ask(app_session, last) == want
    assert await _account(app_session, last) == account
    async with app_session(tenant) as db:
        handoff = (await db.execute(select(m.Handoff))).scalar_one()
        handoff.status = "accepted"
        await db.flush()
        await route_to_team_lead(db, handoff, tenant_id=tenant)
    (handed,) = await _runs(app_session, tenant, "handoff")
    assert await _ask(app_session, handed) == want
    assert await _account(app_session, handed) is None
    async with app_session(tenant) as db:
        row = await db.get(m.FlowRun, run.id)
        assert row is not None
        row.status = "completed"
        finished = await flow_run_finished(db, row)
        assert finished is not None and finished.asker == want
        await db.rollback()


async def test_a_deciders_words_do_not_say_that_there_are_no_private_ones(
    app_session: AppSessionFactory,
) -> None:
    """An event began the flow before events said whether they hold any."""
    _agent, run = await _started_flow(app_session)
    run = await _to_the_card(app_session, await _answers_to(app_session, run, AUTOMATIC))
    run = await _decide_card(app_session, run, "rejected", run.started_by, WORDS)
    async with app_session(run.tenant_id) as db:
        entries = (await flow_mark(db, await db.get_one(m.FlowRun, run.id))).entries
    assert {COLLEAGUES, PRIVATE_WORDS} <= entries


async def test_a_reason_no_person_wrote_changes_nothing(app_session: AppSessionFactory) -> None:
    def build(agent: m.Agent) -> list[dict[str, Any]]:
        return [
            _agent_stage("draft", agent.id),
            _agent_stage("review", agent.id, after="draft.completed", repeat=_rule(when="failed")),
        ]

    _agent, run = await _started_flow(app_session, build)
    run = await _answers_to(app_session, run, AUTOMATIC)
    run = await _finish(app_session, run, "draft", {"amount": 1})
    await _fail_run(app_session, await _stage_run(app_session, run, "review"), "no model")
    await _idle()
    run = await _reload(app_session, run)
    assert run.context["__repeat"]["review"]["reason"] == "no model"
    assert await _ask(app_session, await _stage_run(app_session, run, "draft")) == AUTOMATIC


@pytest.mark.parametrize("where", ["stage", "item"])
@pytest.mark.parametrize("flow", ["automatic", "anna"])
async def test_words_in_one_stage_count_for_the_later_ones(
    app_session: AppSessionFactory, where: str, flow: str
) -> None:
    agent, run = await _started_flow(app_session)
    bob = await member(app_session, agent.tenant_id, "bob")
    if flow == "automatic":
        run = await _answers_to(app_session, run, AUTOMATIC)
    assert run.started_by is not None
    # Anna's part ends with a colleague's own words (R61).
    want = person(bob) if flow == "automatic" else UNIDENTIFIED
    if where == "stage":
        draft = await _stage_run(app_session, run, "draft")
        await _says_through(app_session, draft, "inbox", "bob")
        assert await _ask(app_session, draft) == want
        run = await _finish(app_session, run, "draft", {"amount": 1})
        assert await _ask(app_session, await _batch_run(app_session, run)) == want
        run = await _finish_batch(app_session, run)
    else:
        run = await _finish(app_session, run, "draft", {"amount": 1})
        item = await _batch_run(app_session, run)
        await _says_through(app_session, item, "inbox", "bob")
        run = await _finish_batch(app_session, run)
    run = await _decide_card(app_session, run, "approved", bob, None)
    last = await _stage_run(app_session, run, "last")
    assert await _ask(app_session, last) == want
    # Nor do the later stages act through her account; she still sees them.
    async with app_session(agent.tenant_id) as db:
        row = await db.get_one(m.AgentRun, last.id)
        assert (await resolve_acting_person(db, row)).member_id is None
        if flow == "anna":
            assert (await whose_run(db, row)).member_id == run.started_by
    if flow == "automatic":
        # The author keeps their part until yet another one writes.
        await _says_through(app_session, last, "inbox", "bob")
        assert await _ask(app_session, last) == want
        await member(app_session, agent.tenant_id, "carol")
        await _says_through(app_session, last, "inbox", "carol")
        assert await _ask(app_session, last) == UNIDENTIFIED


@pytest.mark.parametrize("kind", ["automatic", "person"])
async def test_a_stamp_smuggled_into_a_hand_started_flow_widens_nothing(
    app_session: AppSessionFactory, kind: str
) -> None:
    agent = await _make_agent(app_session, status="idle")
    anna = await member(app_session, agent.tenant_id, "anna")
    boss = await member(app_session, agent.tenant_id, "boss")
    stamp = AUTOMATIC if kind == "automatic" else person(boss)
    spec = parse_flow_spec(
        {
            "id": "f",
            "version": "1.0.0",
            "trigger": {"event": "deal.opened", "from_department_id": str(agent.department_id)},
            "stages": [_agent_stage("rate", agent.id)],
        }
    )
    async with app_session(agent.tenant_id) as db:
        flow = m.Flow(tenant_id=agent.tenant_id, name="Deals")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=agent.tenant_id,
            flow_id=flow.id,
            semver="1.0.0",
            spec={},
            artifact_hash=b"\x00" * 32,
        )
        db.add(version)
        await db.flush()
        run = await start_flow_run(
            db,
            tenant_id=agent.tenant_id,
            flow_version=version,
            spec=spec,
            context={FLOW_ASKER_KEY: asker_stamp(stamp)["asker"]},
            started_by=anna,
        )
        assert await flow_run_asker(db, run) == person(anna)


# ------------------------------------------------- events that deliver messages


async def _event_trigger(app_session: AppSessionFactory, target: str) -> m.Trigger:
    if target == "flow":
        return await _flow_trigger(app_session, "event")
    agent = await _make_agent(app_session, status="idle")
    await organisation(app_session, agent.tenant_id)
    anna = await member(app_session, agent.tenant_id, "anna")
    trigger_id = await _trigger(app_session, agent, anna, "event")
    async with app_session(agent.tenant_id) as db:
        found = await db.get(m.Trigger, uuid.UUID(trigger_id))
        assert found is not None
        return found


@pytest.mark.parametrize("target", ["agent", "flow"])
@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        ({"polled": True, "person_message": True}, OUTSIDE),
        ({"webhook": True, "person_message": True}, OUTSIDE),
        ({"polled": True}, AUTOMATIC),
        ({"webhook": True}, AUTOMATIC),
        # Declared by nobody any more: what it was cannot be told.
        (None, UNIDENTIFIED),
    ],
)
async def test_a_persons_message_is_outside_and_a_record_change_automatic(
    app_session: AppSessionFactory,
    target: str,
    declaration: dict[str, Any] | None,
    expected: Asker,
) -> None:
    trigger = await _event_trigger(app_session, target)
    if declaration is not None:
        await _declares(app_session, trigger, **declaration)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        event = PolledEvent(
            delivery_id="d", payload={"person_message": False, "asker": "x"}, summary=WORDS
        )
        assert await fire_trigger(
            db, row, tenant_id=trigger.tenant_id, idempotency_key="k", event=event
        )
    await _idle()
    (run,) = await _runs(app_session, trigger.tenant_id, "flow" if target == "flow" else "event")
    assert await _ask(app_session, run) == expected
    if target == "agent":
        assert run.context[ASKER_KEY] == asker_stamp(expected)[ASKER_KEY]
        # Batching and replies go by this key, and stay as they were.
        assert run.coalesce_key == f"trigger:{trigger.id}"


async def test_a_run_parked_before_the_upgrade_is_nobodys(
    app_session: AppSessionFactory,
) -> None:
    """A mail started it before event runs carried a stamp. Approved without a
    word after the upgrade, it and what it starts are not `automatic`."""
    agent = await _make_agent(app_session, status="idle")
    await member(app_session, agent.tenant_id, "bob")
    worker = await _colleague(app_session, agent)
    run = await _run(app_session, agent, "event", {"task": "t", "trigger_id": str(uuid.uuid4())})
    await _transition(app_session, run, RunState.RUNNING, RunState.WAITING_FOR_APPROVAL)
    await _reject(app_session, run, "bob", "", decision="approve")
    assert await _ask(app_session, run) == UNIDENTIFIED
    assert await _ask(app_session, await _delegate(app_session, run, worker)) == UNIDENTIFIED


_PUSHED = [
    ("issues", "opened", OUTSIDE),
    ("issues", "edited", OUTSIDE),
    ("issue_comment", "created", OUTSIDE),
    ("pull_request_review", "submitted", OUTSIDE),
    ("pull_request_review_comment", "created", OUTSIDE),
    ("discussion", "created", OUTSIDE),
    ("discussion_comment", "created", OUTSIDE),
    ("push", "", AUTOMATIC),
    ("issues", "closed", AUTOMATIC),
    ("issues", "labeled", AUTOMATIC),
    ("pull_request", "opened", AUTOMATIC),
    ("pull_request", "edited", AUTOMATIC),
    ("pull_request", "closed", AUTOMATIC),
    ("pull_request", "synchronize", AUTOMATIC),
    ("release", "published", AUTOMATIC),
    ("check_run", "completed", AUTOMATIC),
    ("workflow_run", "completed", AUTOMATIC),
    ("status", "", AUTOMATIC),
    ("pull_request", "stacked", AUTOMATIC),
    ("issues", "field_added", AUTOMATIC),
    ("issues", "field_removed", AUTOMATIC),
    ("issues", "status_changed", AUTOMATIC),
    ("create", "", AUTOMATIC),
    ("delete", "", AUTOMATIC),
    ("deployment_status", "created", AUTOMATIC),
    ("merge_group", "checks_requested", AUTOMATIC),
    ("pull_request_review_thread", "resolved", AUTOMATIC),
    ("sub_issues", "sub_issue_added", AUTOMATIC),
    ("commit_comment", "created", OUTSIDE),
    # An action or an event it does not know.
    ("issues", "invented", UNIDENTIFIED),
    ("pull_request", "invented", UNIDENTIFIED),
    ("commit_comment", "invented", UNIDENTIFIED),
    ("gollum", "", UNIDENTIFIED),
]


@pytest.mark.parametrize("target", ["agent", "flow"])
@pytest.mark.parametrize(("name", "action", "expected"), _PUSHED)
async def test_a_pushed_event_says_whether_somebody_wrote_it(
    app_session: AppSessionFactory, target: str, name: str, action: str, expected: Asker
) -> None:
    event = parse_github_event({"X-GitHub-Event": name}, {"action": action} if action else {})
    trigger = await _event_trigger(app_session, target)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        row.event_source, row.event_type = event.source, event.type
    try:
        await handle_inbound_event(event)
        await _idle()
    finally:
        # The handler looks through every organisation's triggers.
        async with app_session(trigger.tenant_id) as db:
            row = await db.get(m.Trigger, trigger.id)
            assert row is not None
            row.enabled = False
    (run,) = await _runs(app_session, trigger.tenant_id, "flow" if target == "flow" else "event")
    assert await _ask(app_session, run) == expected


@pytest.mark.parametrize("target", ["agent", "flow"])
async def test_an_event_fired_without_saying_what_it_was_is_nobodys(
    app_session: AppSessionFactory, target: str
) -> None:
    trigger = await _event_trigger(app_session, target)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        assert await fire_trigger(db, row, tenant_id=trigger.tenant_id, idempotency_key="k")
    await _idle()
    (run,) = await _runs(app_session, trigger.tenant_id, "flow" if target == "flow" else "event")
    assert await _ask(app_session, run) == UNIDENTIFIED


async def test_the_capa_on_disk_declares_for_an_older_installed_one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.capas import discovery
    from oc8.events.sources import polled_event_spec

    on_disk = find_plugin("email", [_CAPAS])
    assert on_disk is not None
    monkeypatch.setattr(discovery, "find_plugin", lambda _name: on_disk)
    tenant = uuid.uuid4()
    old = m.Trigger(tenant_id=tenant, event_source="email", event_type="mail.received")
    await _declares(app_session, old, polled=True)
    async with app_session(tenant) as db:
        spec = await polled_event_spec(db, "email", "mail.received")
    assert spec is not None and spec.person_message is True


async def test_a_flows_card_says_when_rejecting_it_ends_the_starters_part(
    app_session: AppSessionFactory,
) -> None:
    """Only a rejection that sends the flow back carries the words into it."""
    agent, run = await _started_flow(app_session)
    boss = await member(app_session, agent.tenant_id, "boss")
    run = await _to_the_card(app_session, run)

    async def said(who: uuid.UUID | None) -> str | None:
        async with app_session(agent.tenant_id) as db:
            card = await db.get_one(
                m.ApprovalRequest, uuid.UUID(stage_state(run, "finance")["approval_id"])
            )
            return await comment_ends_account(db, card, who)

    assert await said(boss) == "reject"
    assert await said(run.started_by) is None
    run = await _decide_card(app_session, run, "rejected", boss, WORDS)
    run = await _to_the_card(app_session, run)
    assert await said(boss) is None  # it has ended already


async def _by_a_trigger(
    app_session: AppSessionFactory,
    agent: m.Agent,
    run: m.FlowRun,
    *,
    agreed: bool = True,
    stamped: bool = True,
) -> None:
    """Make `run` one that an event trigger on `agent` started."""
    assert run.started_by is not None
    raw = await _trigger(app_session, agent, run.started_by, "event")
    async with app_session(agent.tenant_id) as db:
        trigger = await db.get_one(m.Trigger, uuid.UUID(raw))
        trigger.acts_for_creator = agreed
        trigger.access_fingerprint = "seen" if stamped else None
        row = await db.get_one(m.FlowRun, run.id)
        row.started_by_trigger_id = uuid.UUID(raw)
        row.context = {
            **row.context,
            TRIGGER_ID_KEY: raw,
            FLOW_ASKER_KEY: asker_stamp(AUTOMATIC)["asker"],
        }


async def _published(app_session: AppSessionFactory, agent: m.Agent) -> m.Agent:
    """Another agent of `agent`'s department whose runs can start."""
    other = await _make_agent(app_session, tenant_id=agent.tenant_id, name="Other", status="idle")
    async with app_session(agent.tenant_id) as db:
        (await db.get_one(m.Agent, other.id)).department_id = agent.department_id
    return other


async def _worked_by(
    app_session: AppSessionFactory, run: m.FlowRun, agent: m.Agent, stage_ids: tuple[str, ...]
) -> None:
    """Have `agent` do the work of those stages."""
    async with app_session(run.tenant_id) as db:
        version = await db.get_one(m.FlowVersion, run.flow_version_id)
        stages = copy.deepcopy(version.spec["stages"])
        for stage in stages:
            if stage["id"] in stage_ids:
                stage[stage["kind"]]["agent_id"] = str(agent.id)
        version.spec = {**version.spec, "stages": stages}


@pytest.mark.parametrize(
    ("agreed", "stamped", "others", "said"),
    [
        (False, True, (), None),
        (True, True, (), "reject"),
        (True, False, (), None),
        (True, True, ("draft", "check", "last"), None),
        (True, True, ("check", "last"), "reject"),
        (True, True, ("draft", "last"), "reject"),
    ],
    ids=[
        "not-agreed",
        "agreed",
        "no-fingerprint",
        "another-agents-stages",
        "one-stage-of-the-triggers-agent",
        "one-batch-of-the-triggers-agent",
    ],
)
async def test_a_triggered_flows_card_says_so_only_when_its_creator_lends_the_account(
    app_session: AppSessionFactory,
    agreed: bool,
    stamped: bool,
    others: tuple[str, ...],
    said: str | None,
) -> None:
    """`started_by` is the trigger's creator, who started nothing. `others`: the
    stages another agent than the trigger's works on."""
    agent, run = await _started_flow(app_session)
    boss = await member(app_session, agent.tenant_id, "boss")
    worker = await _colleague(app_session, agent)
    assert run.started_by is not None
    await _by_a_trigger(app_session, agent, run, agreed=agreed, stamped=stamped)
    run = await _to_the_card(app_session, run)
    await _worked_by(app_session, run, worker, others)
    async with app_session(agent.tenant_id) as db:
        card = await db.get_one(
            m.ApprovalRequest, uuid.UUID(stage_state(run, "finance")["approval_id"])
        )
        assert await comment_ends_account(db, card, boss) == said
        assert await comment_ends_account(db, card, run.started_by) is None


async def _said(app_session: AppSessionFactory, run: m.FlowRun, who: uuid.UUID) -> str | None:
    """What the card of `finance` tells `who`."""
    async with app_session(run.tenant_id) as db:
        card = await db.get_one(
            m.ApprovalRequest, uuid.UUID(stage_state(run, "finance")["approval_id"])
        )
        return await comment_ends_account(db, card, who)


async def _lent(app_session: AppSessionFactory, run: m.AgentRun) -> uuid.UUID | None:
    """The member whose own account the run may really use."""
    async with app_session(run.tenant_id) as db:
        return await lent_account(db, await db.get_one(m.AgentRun, run.id))


def _beside(agent: m.Agent) -> list[dict[str, Any]]:
    """`finance` sends back to another approval; an agent works beside them."""
    dept = agent.department_id
    return [
        _agent_stage("draft", agent.id),
        _approval("read", dept, after="draft.completed"),
        _approval("finance", dept, after="read.approved", repeat=_rule("read")),
        _approval("gate", dept, after="draft.completed"),
        _agent_stage("last", agent.id, after="gate.approved"),
    ]


def _beside_other_agents(agent: m.Agent) -> list[dict[str, Any]]:
    """The same, with an agent in the round."""
    draft, _read, finance, *rest = _beside(agent)
    return [
        draft,
        _agent_stage("read", agent.id, after="draft.completed"),
        {**finance, "after": "read.completed"},
        *rest,
    ]


@pytest.mark.parametrize("reason", [WORDS, None], ids=["with-a-reason", "without"])
@pytest.mark.parametrize("started", ["by-hand", "by-a-trigger"])
async def test_a_flows_card_counts_the_work_beside_the_round(
    app_session: AppSessionFactory, started: str, reason: str | None
) -> None:
    """The reason takes the account from the whole flow, not from the round."""
    triggered = started == "by-a-trigger"
    agent, run = await _started_flow(app_session, _beside_other_agents if triggered else _beside)
    boss = await member(app_session, agent.tenant_id, "boss")
    if triggered:
        await _by_a_trigger(app_session, agent, run)
        worker = await _published(app_session, agent)
        await _worked_by(app_session, run, worker, ("read",))
    run = await _finish(app_session, run, "draft", {"amount": 1})
    if triggered:
        run = await _finish(app_session, run, "read", {"amount": 1})
    else:
        run = await _decide_card(app_session, run, "approved", boss, None, "read")
    assert await _said(app_session, run, boss) == "reject"
    run = await _decide_card(app_session, run, "rejected", boss, reason)
    run = await _decide_card(app_session, run, "approved", boss, None, "gate")
    last = await _stage_run(app_session, run, "last")
    assert await _lent(app_session, last) == (None if reason else run.started_by)


async def test_a_flows_card_counts_the_items_still_to_start_beside_the_round(
    app_session: AppSessionFactory,
) -> None:
    """A batch starts its items one after the other."""

    def build(agent: m.Agent) -> list[dict[str, Any]]:
        draft, read, finance, *_rest = _beside(agent)
        check = _for_each("check", agent.id, "leads", "Rate {{item}}", after="draft.completed")
        return [draft, read, finance, check]

    agent, run = await _started_flow(app_session, build)
    boss = await member(app_session, agent.tenant_id, "boss")
    async with app_session(agent.tenant_id) as db:
        row = await db.get_one(m.FlowRun, run.id)
        row.context = {**row.context, "leads": '["Acme", "Globex"]'}
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _decide_card(app_session, run, "approved", boss, None, "read")
    assert await _said(app_session, run, boss) == "reject"
    (first,) = await _runs(app_session, agent.tenant_id, "batch")
    assert await _lent(app_session, first) == run.started_by
    run = await _decide_card(app_session, run, "rejected", boss, WORDS)
    await _end(app_session, first, result={"price": 7})
    await _idle()
    (second,) = [r for r in await _runs(app_session, agent.tenant_id, "batch") if r.id != first.id]
    assert await _lent(app_session, second) is None


async def test_a_flows_card_says_nothing_once_the_work_beside_the_round_has_ended(
    app_session: AppSessionFactory,
) -> None:
    agent, run = await _started_flow(app_session, _beside)
    boss = await member(app_session, agent.tenant_id, "boss")
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _decide_card(app_session, run, "approved", boss, None, "read")
    run = await _decide_card(app_session, run, "approved", boss, None, "gate")
    assert await _said(app_session, run, boss) == "reject"
    run = await _finish(app_session, run, "last", {"amount": 1})
    assert await _said(app_session, run, boss) is None


async def test_a_flows_card_says_nothing_of_a_stage_that_can_no_longer_run(
    app_session: AppSessionFactory,
) -> None:
    def build(agent: m.Agent) -> list[dict[str, Any]]:
        stopped = {"id": "stopped", "after": "gate.rejected", "condition": "$.customer == 'Nobody'"}
        payload = {"type": "won", "to_department_id": str(agent.department_id)}
        return [*_beside(agent), {**stopped, "handoff": payload}]

    agent, run = await _started_flow(app_session, build)
    boss = await member(app_session, agent.tenant_id, "boss")
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _decide_card(app_session, run, "approved", boss, None, "read")
    run = await _decide_card(app_session, run, "rejected", boss, None, "gate")
    assert stage_state(run, "last")["status"] == "skipped"
    assert await _said(app_session, run, boss) is None


async def test_a_flows_card_counts_an_ended_stage_another_card_may_still_repeat(
    app_session: AppSessionFactory,
) -> None:
    def build(agent: m.Agent) -> list[dict[str, Any]]:
        *stages, last = _beside(agent)
        sign = _approval(
            "sign", agent.department_id, after="last.completed", repeat=_rule("last", max=1)
        )
        return [*stages, last, sign]

    agent, run = await _started_flow(app_session, build)
    boss = await member(app_session, agent.tenant_id, "boss")
    run = await _finish(app_session, run, "draft", {"amount": 1})
    run = await _decide_card(app_session, run, "approved", boss, None, "read")
    run = await _decide_card(app_session, run, "approved", boss, None, "gate")
    run = await _finish(app_session, run, "last", {"amount": 1})
    assert await _said(app_session, run, boss) == "reject"
    run = await _decide_card(app_session, run, "rejected", boss, None, "sign")
    run = await _finish(app_session, run, "last", {"amount": 2})
    # Its one repeat is used up.
    assert await _said(app_session, run, boss) is None
