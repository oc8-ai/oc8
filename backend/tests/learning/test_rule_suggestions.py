"""The suggestion lifecycle (`oc8.learning.rule_suggestions`): one open
suggestion per action and tier, refreshed after each counted decision,
superseded when the evidence or the published rules on the action change."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.approvals import decide_approval
from oc8.authz.permissions import SEAT_VIEWER
from oc8.guardrails.learned_rule import ActionKey, learned_rule
from oc8.guardrails.model import parse_guardrails, rule_hash
from oc8.learning import rule_suggestions
from oc8.learning.rule_patterns import Evidence, Proposal
from oc8.notifications import delivery, service
from tests.conftest import AppSessionFactory
from tests.learning.helpers import Jobs
from tests.learning.rule_fixtures import (
    Office,
    actor,
    configure,
    held_card,
    held_run,
    mail_capa,
    office,
    rule_set,
    to_domains,
    warm_listing,
)

pytestmark = pytest.mark.asyncio

#: A card compared on nothing: its decisions can only make "always".
NO_VALUE: dict[str, Any] = {}


@pytest.fixture(autouse=True)
def _jobs(monkeypatch: pytest.MonkeyPatch) -> Iterator[Jobs]:
    jobs = Jobs()
    monkeypatch.setattr("oc8.learning.background._spawn", jobs)
    monkeypatch.setattr("oc8.learning.reflect.schedule_reflection", lambda **_: None)
    monkeypatch.setattr("oc8.learning.reflect.schedule_success_check", lambda **_: None)
    yield jobs


@pytest.fixture(autouse=True)
async def delivered(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    async def _fake(**kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(delivery, "deliver", _fake)
    yield calls
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks), return_exceptions=True)


@pytest.fixture(autouse=True)
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []

    class _Bus:
        async def publish_event(self, _tenant: Any, kind: str, data: Any, **_: Any) -> None:
            seen.append((kind, dict(data)))

    monkeypatch.setattr(rule_suggestions, "get_event_bus", lambda: _Bus())
    return seen


async def _approve(
    app_session: AppSessionFactory,
    o: Office,
    jobs: Jobs,
    n: int = 1,
    *,
    decision: str = "approve",
    **card: Any,
) -> None:
    """`n` held cards decided, each on a run of its own, then the jobs run."""
    async with app_session(o.tenant) as db:
        for _ in range(n):
            row = await held_card(db, o, await held_run(db, o), **card)
            await decide_approval(
                db,
                row,
                decision=decision,
                tenant_id=o.tenant,
                actor=await actor(db, o),
                reason="nein" if decision == "reject" else None,
            )
    await jobs.run_all()


async def _office(
    app_session: AppSessionFactory, guardrails: dict[str, Any] | None = None
) -> Office:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        return await office(db, tenant, guardrails)


async def _suggestions(app_session: AppSessionFactory, o: Office) -> list[m.RuleSuggestion]:
    async with app_session(o.tenant) as db:
        return list(
            (
                await db.execute(select(m.RuleSuggestion).order_by(m.RuleSuggestion.created_at))
            ).scalars()
        )


async def _open(app_session: AppSessionFactory, o: Office) -> list[m.RuleSuggestion]:
    return [s for s in await _suggestions(app_session, o) if s.state == "open"]


async def _events(app_session: AppSessionFactory, o: Office, action: str) -> list[m.AuditEvent]:
    async with app_session(o.tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AuditEvent)
                    .where(m.AuditEvent.action == action)
                    .order_by(m.AuditEvent.seq)
                )
            ).scalars()
        )


async def _set_state(
    app_session: AppSessionFactory, o: Office, row_id: uuid.UUID, **values: Any
) -> None:
    async with app_session(o.tenant) as db:
        row = await db.get(m.RuleSuggestion, row_id)
        assert row is not None
        for k, v in values.items():
            setattr(row, k, v)


async def _publish(app_session: AppSessionFactory, o: Office, guardrails: dict[str, Any]) -> None:
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        agent.guardrails = guardrails
        await db.flush()
        await publish_version(db, agent, origin="system")
        o.agent = agent


async def test_the_fifth_approval_creates_an_open_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, events: list[Any]
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 4, compared=NO_VALUE)
    assert await _suggestions(app_session, o) == []
    await _approve(app_session, o, _jobs, compared=NO_VALUE)
    [row] = await _suggestions(app_session, o)
    assert (row.state, row.pattern, row.bound, row.tier) == ("open", "always", None, "write")
    assert (row.connection, row.tool, row.own_action) == ("email", "mail_draft", "")
    assert row.evidence["approved"] == 5 and row.evidence["approvers"] == {str(o.approver): 5}
    assert row.proposal == {"change": "new_rule", "field": None, "target": None}
    [audit] = await _events(app_session, o, rule_suggestions.AUDIT_CREATED)
    assert audit.actor_type == "system"
    assert audit.resource["suggestion_id"] == str(row.id)
    assert audit.resource["approved"] == 5 and audit.resource["rejected"] == 0
    assert audit.resource["pattern"] == "always" and audit.resource["tier"] == "write"
    # No names, no member ids, no record values.
    assert str(o.approver) not in str(audit.resource) and "Nora" not in str(audit.resource)
    assert events == [(rule_suggestions.EVENT, {"agent_id": str(o.agent.id)})]


async def test_three_values_create_an_up_to_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    [row] = await _open(app_session, o)
    assert row.pattern == "up_to" and row.bound == Decimal("1900")
    assert Decimal(row.evidence["highest_approved"]) == Decimal("1940")
    assert row.proposal["change"] == "new_rule"
    assert row.proposal["field"] == {"source": "capa", "key": "value_eur"}
    [audit] = await _events(app_session, o, rule_suggestions.AUDIT_CREATED)
    # The bound is made from what the runs read, and can be a record's exact
    # value: neither it nor a compared one is in the audit (R71).
    assert "bound" not in audit.resource
    assert "1900" not in str(audit.resource) and "1940" not in str(audit.resource)


async def test_new_evidence_updates_the_open_suggestion_in_place(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    [first] = await _open(app_session, o)
    await _approve(
        app_session,
        o,
        _jobs,
        compared={"field": {"source": "capa", "key": "value_eur"}, "value": 1200.0},
    )
    [row] = await _suggestions(app_session, o)
    assert row.id == first.id and row.state == "open"
    assert row.evidence["approved"] == 4 and row.bound == Decimal("1900")
    async with app_session(o.tenant) as db:
        cards = set(await db.scalars(select(m.RuleSignal.approval_id)))
    assert set(row.evidence["approvals"]) == {str(card) for card in cards} and len(cards) == 4
    assert row.updated_at > first.updated_at
    assert len(await _events(app_session, o, rule_suggestions.AUDIT_CREATED)) == 1
    assert await _events(app_session, o, rule_suggestions.AUDIT_SUPERSEDED) == []


async def test_a_better_bound_supersedes_the_open_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    [old] = await _open(app_session, o)
    await _approve(
        app_session,
        o,
        _jobs,
        compared={"field": {"source": "capa", "key": "value_eur"}, "value": 4800.0},
    )
    rows = {r.id: r for r in await _suggestions(app_session, o)}
    assert rows[old.id].state == "superseded" and rows[old.id].decided_at is not None
    [new] = [r for r in rows.values() if r.state == "open"]
    assert new.bound == Decimal("4800")
    [audit] = await _events(app_session, o, rule_suggestions.AUDIT_SUPERSEDED)
    assert audit.reason == "evidence" and audit.resource["suggestion_id"] == str(old.id)
    assert "bound" not in audit.resource and "1900" not in str(audit.resource)


async def test_an_ambiguous_rejection_supersedes_the_open_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    await _approve(
        app_session,
        o,
        _jobs,
        decision="reject",
        compared={"field": {"source": "capa", "key": "value_eur"}, "value": 1000.0},
    )
    [row] = await _suggestions(app_session, o)
    assert row.state == "superseded"
    assert len(await _events(app_session, o, rule_suggestions.AUDIT_SUPERSEDED)) == 1


async def test_a_declined_suggestion_is_not_offered_again(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    await _set_state(app_session, o, row.id, state="declined", decided_by=o.editor)
    await _approve(app_session, o, _jobs, 3, compared=NO_VALUE)
    assert await _open(app_session, o) == []


async def test_a_declined_up_to_returns_only_at_twice_the_bound(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    [row] = await _open(app_session, o)
    await _set_state(app_session, o, row.id, state="declined", decided_by=o.editor)
    value = {"source": "capa", "key": "value_eur"}
    await _approve(app_session, o, _jobs, compared={"field": value, "value": 3000.0})
    assert await _open(app_session, o) == []
    await _approve(app_session, o, _jobs, compared={"field": value, "value": 3800.0})
    [again] = await _open(app_session, o)
    assert again.bound == Decimal("3800")


_WIDE = {
    "id": "r-wide",
    "scope": {"connection": "email"},
    "state": "approval",
    "accepted": True,
}
_OTHER_TOOL = {
    "id": "r-read",
    "scope": {"connection": "email", "tool": "mail_read"},
    "state": "auto",
    "accepted": True,
}


async def test_publishing_a_rule_change_on_the_action_supersedes_and_resets(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    await _publish(app_session, o, rule_set(_WIDE))
    [gone] = await _suggestions(app_session, o)
    assert gone.state == "superseded"
    [audit] = await _events(app_session, o, rule_suggestions.AUDIT_SUPERSEDED)
    assert audit.reason == "rules_changed"
    await _approve(app_session, o, _jobs, 4, compared=NO_VALUE)
    assert await _open(app_session, o) == []
    await _approve(app_session, o, _jobs, compared=NO_VALUE)
    [fresh] = await _open(app_session, o)
    assert fresh.id != row.id and fresh.evidence["approved"] == 5


async def test_publishing_another_tools_rule_keeps_the_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    await _publish(app_session, o, rule_set(_OTHER_TOOL))
    [kept] = await _open(app_session, o)
    assert kept.id == row.id
    await _approve(app_session, o, _jobs, compared=NO_VALUE)
    [still] = await _open(app_session, o)
    assert still.id == row.id and still.evidence["approved"] == 6


async def test_saving_a_draft_resets_nothing(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        agent.guardrails = rule_set(_WIDE)
    await _approve(app_session, o, _jobs, compared=NO_VALUE)
    [kept] = await _open(app_session, o)
    assert kept.id == row.id and kept.evidence["approved"] == 6


async def test_an_accepted_unpublished_suggestion_blocks_a_new_one_and_publish_marks_it(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    key = rule_suggestions.suggestion_key(row)
    rule = learned_rule(key, Proposal("always", None, None, None, Evidence(5, 0, None, None, {})))
    await _set_state(
        app_session,
        o,
        row.id,
        state="accepted",
        decided_by=o.editor,
        rule_id=rule.id,
        rule_hash=rule_hash(rule),
        published=False,
    )
    await _approve(app_session, o, _jobs, compared=NO_VALUE)
    assert await _open(app_session, o) == []
    await _publish(app_session, o, rule_set(rule.model_dump(mode="json", exclude_defaults=True)))
    [marked] = await _suggestions(app_session, o)
    assert (marked.state, marked.published) == ("accepted", True)


async def test_no_suggestion_when_another_rule_names_the_action(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    named = {
        "id": "r-named",
        "scope": {"connection": "email", "tool": "mail_draft"},
        "state": "approval",
        "accepted": True,
    }
    o = await _office(app_session, rule_set(named))
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    assert await _suggestions(app_session, o) == []


async def test_own_action_suggestion_needs_the_tools_own_tier(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    # mail_draft is a write tool: outward own-action signals suggest nothing.
    await _approve(
        app_session,
        o,
        _jobs,
        5,
        compared=NO_VALUE,
        source="own_action",
        own_actions=["oa_1"],
        tier="outward",
    )
    assert await _suggestions(app_session, o) == []
    await _approve(
        app_session, o, _jobs, 5, compared=NO_VALUE, source="own_action", own_actions=["oa_1"]
    )
    [row] = await _open(app_session, o)
    assert (row.own_action, row.tier) == ("oa_1", "write")


async def test_write_and_outward_are_counted_apart(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3, compared=NO_VALUE)
    await _approve(app_session, o, _jobs, 2, compared=NO_VALUE, tier="outward")
    assert await _suggestions(app_session, o) == []
    await _approve(app_session, o, _jobs, 2, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    assert row.tier == "write" and row.evidence["approved"] == 5


async def test_decisions_on_a_renamed_system_do_not_count_for_the_next_one(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 4, compared=NO_VALUE)
    async with app_session(o.tenant) as db:
        old = await db.get(m.McpConnection, o.connection.id)
        assert old is not None
        old.name = "old mail"
        new = m.McpConnection(
            tenant_id=o.tenant,
            name="email",
            server_url="",
            transport="stdio",
            config=dict(old.config),
            scopes=dict(old.scopes),
        )
        db.add(new)
        await db.flush()
        new_id = str(new.id)
    await _approve(app_session, o, _jobs, 1, compared=NO_VALUE, connection_id=new_id)
    assert await _suggestions(app_session, o) == []


async def test_no_suggestion_on_a_tool_that_deletes(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 4, compared=NO_VALUE)
    # The tool turns out to delete after its signals were counted.
    monkeypatch.setattr(rule_suggestions, "tool_harm", _deletes)
    await _approve(app_session, o, _jobs, compared=NO_VALUE)
    assert await _suggestions(app_session, o) == []


async def _deletes(*_: Any, **__: Any) -> str:
    return "deletes"


async def test_learning_switched_off_makes_no_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        published = parse_guardrails(rule_set(), strict=False)
        agent.learn_from_outcomes = False
        await db.flush()
        assert (
            await rule_suggestions.refresh_suggestion(
                db, agent=agent, key=rule_suggestions.suggestion_key(row), current=published
            )
            is None
        )
    [kept] = await _suggestions(app_session, o)
    assert kept.id == row.id and kept.state == "open"


async def test_two_decisions_at_once_leave_one_open_suggestion(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    caplog: pytest.LogCaptureFixture,
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 4, compared=NO_VALUE)
    async with app_session(o.tenant) as db:
        for _ in range(2):
            card = await held_card(db, o, await held_run(db, o), compared=NO_VALUE)
            await decide_approval(
                db, card, decision="approve", tenant_id=o.tenant, actor=await actor(db, o)
            )
    jobs, _jobs.jobs = _jobs.jobs, []
    assert len(jobs) >= 2
    with caplog.at_level(logging.WARNING):
        await asyncio.gather(*(job() for job in jobs))
    [row] = await _open(app_session, o)
    # The later refresh waited for the earlier one's commit and saw both.
    assert row.evidence["approved"] == 6
    assert len(await _events(app_session, o, rule_suggestions.AUDIT_CREATED)) == 1
    assert not [r for r in caplog.records if "rule" in r.getMessage()]


async def _editor_seat(db: AsyncSession, o: Office) -> None:
    db.add(
        m.OrgMemberDepartment(
            tenant_id=o.tenant,
            member_id=o.editor,
            department_id=o.dept,
            seat_role=SEAT_VIEWER,
            agent_manage=True,
        )
    )
    await db.flush()


async def test_editors_are_told_once_per_window(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, delivered: list[Any]
) -> None:
    o = await _office(app_session)
    async with app_session(o.tenant) as db:
        await _editor_seat(db, o)
    await _approve(app_session, o, _jobs, 3)
    # A better bound: a new suggestion within the window tells nobody again.
    await _approve(
        app_session,
        o,
        _jobs,
        compared={"field": {"source": "capa", "key": "value_eur"}, "value": 4800.0},
    )
    async with app_session(o.tenant) as db:
        rows = list((await db.execute(select(m.MemberNotification))).scalars())
    [row] = rows
    assert (row.member_id, row.kind, row.subject_id) == (
        o.editor,
        "agent_rule_suggested",
        o.agent.id,
    )
    assert row.link == f"/agents/{o.agent.id}?tab=guardrails"
    assert row.title == {
        "en": "Nora could do something on its own",
        "de": "Nora könnte etwas selbstständig erledigen",
    }
    assert row.body == {
        "en": "Open Nora's Tools & Access to see the suggestion.",
        "de": "Öffne „Tools & Zugriff“ von Nora, um den Vorschlag zu sehen.",
    }
    assert "1940" not in str(row.body) and "4800" not in str(row.body)
    assert [c["kind"] for c in delivered] == ["agent_rule_suggested"]
    assert delivered[0]["classification"] == "confidential"
    assert delivered[0]["messenger"] is False


async def test_open_suggestions_lists_the_agents_open_rows(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        rows = await rule_suggestions.open_suggestions(db, agent=agent)
        assert [r.state for r in rows] == ["open"]
        # Hidden while learning is off, not superseded.
        agent.learn_from_outcomes = False
        assert await rule_suggestions.open_suggestions(db, agent=agent) == []
        agent.learn_from_outcomes = True
        assert [r.id for r in await rule_suggestions.open_suggestions(db, agent=agent)] == [
            rows[0].id
        ]


async def test_a_failing_refresh_keeps_the_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(rule_suggestions, "find_pattern", _boom)
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    async with app_session(o.tenant) as db:
        assert len(list((await db.execute(select(m.RuleSignal))).scalars())) == 5
    assert await _suggestions(app_session, o) == []


async def test_suggestion_key_reads_the_row() -> None:
    agent_id = uuid.uuid4()
    row = m.RuleSuggestion(
        agent_id=agent_id, connection="email", tool="mail_draft", own_action="", tier="write"
    )
    assert rule_suggestions.suggestion_key(row) == ActionKey(
        agent_id, "email", "mail_draft", None, "write"
    )
    row.own_action = "oa_1"
    assert rule_suggestions.suggestion_key(row).own_action == "oa_1"


_KINDLESS = {
    "id": "r-own",
    "scope": {"connection": "email", "tool": "mail_draft"},
    "state": None,
    "accepted": True,
    "conditions": [
        {
            "field": {"source": "capa", "key": "value_eur"},
            "type": "number",
            "op": "gt",
            "value": 500,
            "then": "approval",
        }
    ],
}


@pytest.mark.parametrize("warm", [True, False], ids=["single_tier", "cold_listing"])
async def test_a_kindless_bound_is_raised_only_on_a_single_tier_tool(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    warm: bool,
) -> None:
    from types import SimpleNamespace

    listing = [SimpleNamespace(name="mail_draft", parameters={}, annotations=None)]
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: listing if warm else None)
    o = await _office(app_session, rule_set(_KINDLESS))
    await _approve(app_session, o, _jobs, 3, source="condition", rule_id="r-own")
    if not warm:
        # No tier vouched for: the person's kindless rule names the action
        # and cannot be raised, so nothing is suggested.
        assert await _suggestions(app_session, o) == []
        return
    [row] = await _open(app_session, o)
    assert row.pattern == "up_to" and row.bound == Decimal("1900")
    assert row.proposal["change"] == "raise_bound"
    assert row.proposal["target"]["rule_id"] == "r-own"
    assert row.proposal["target"]["old_bound"] == "500"


# -- fix round 1 ---------------------------------------------------------------


def _tiers(*tiers: str) -> Any:
    async def _fake(*_: Any, **__: Any) -> frozenset[str]:
        return frozenset(tiers)

    return _fake


async def test_no_suggestion_when_the_tool_can_be_tiered_destructive(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 4, compared=NO_VALUE)
    monkeypatch.setattr(rule_suggestions, "tool_tiers", _tiers("write", "destructive"))
    await _approve(app_session, o, _jobs, compared=NO_VALUE)
    assert await _suggestions(app_session, o) == []


async def test_an_open_suggestion_is_superseded_when_its_tool_turns_out_to_delete(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    monkeypatch.setattr(rule_suggestions, "tool_harm", _deletes)
    await _approve(app_session, o, _jobs, compared=NO_VALUE)
    [gone] = await _suggestions(app_session, o)
    assert gone.id == row.id and gone.state == "superseded"
    [audit] = await _events(app_session, o, rule_suggestions.AUDIT_SUPERSEDED)
    assert audit.reason == "evidence"


async def test_a_kindless_raise_is_superseded_when_the_tool_turns_mixed(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    listing = [SimpleNamespace(name="mail_draft", parameters={}, annotations=None)]
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: listing)
    o = await _office(app_session, rule_set(_KINDLESS))
    await _approve(app_session, o, _jobs, 3, source="condition", rule_id="r-own")
    [row] = await _open(app_session, o)
    assert row.proposal["change"] == "raise_bound"
    # The tool can now also be called outward: raising the kindless bound
    # would loosen those calls too.
    monkeypatch.setattr(rule_suggestions, "tool_tiers", _tiers("write", "outward"))
    await _approve(app_session, o, _jobs, source="condition", rule_id="r-own")
    assert [s.state for s in await _suggestions(app_session, o)] == ["superseded"]


async def test_the_refresh_reads_the_published_rules_under_its_lock(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    key = rule_suggestions.suggestion_key(row)
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        # A caller holding rules a publish has since replaced.
        stale = parse_guardrails(rule_set(_WIDE), strict=False)
        kept = await rule_suggestions.refresh_suggestion(db, agent=agent, key=key, current=stale)
    assert kept is not None and kept.id == row.id
    [still] = await _suggestions(app_session, o)
    assert still.state == "open" and still.marker == row.marker


async def test_a_refresh_after_a_missed_publish_supersedes_as_rules_changed(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)

    async def _missed(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(rule_suggestions, "after_publish", _missed)
    await _publish(app_session, o, rule_set(_WIDE))
    assert [s.state for s in await _suggestions(app_session, o)] == ["open"]
    await _approve(app_session, o, _jobs, compared=NO_VALUE)
    [gone] = await _suggestions(app_session, o)
    assert gone.id == row.id and gone.state == "superseded"
    [audit] = await _events(app_session, o, rule_suggestions.AUDIT_SUPERSEDED)
    assert audit.reason == "rules_changed"


async def test_an_accept_shaped_row_is_marked_published_and_never_superseded(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    """Task 8's contract: the accept writes the row's accepted shape and
    flushes before it publishes, in the same transaction."""
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    key = rule_suggestions.suggestion_key(row)
    rule = learned_rule(key, Proposal("always", None, None, None, Evidence(5, 0, None, None, {})))
    async with app_session(o.tenant) as db:
        suggestion = await db.get(m.RuleSuggestion, row.id)
        agent = await db.get(m.Agent, o.agent.id)
        assert suggestion is not None and agent is not None
        suggestion.state = "accepted"
        suggestion.rule_id = rule.id
        suggestion.rule_hash = rule_hash(rule)
        suggestion.published = False
        await db.flush()
        agent.guardrails = rule_set(rule.model_dump(mode="json", exclude_defaults=True))
        await db.flush()
        await publish_version(db, agent, origin="system")
    [marked] = await _suggestions(app_session, o)
    assert (marked.state, marked.published) == ("accepted", True)
    assert await _events(app_session, o, rule_suggestions.AUDIT_SUPERSEDED) == []


# -- final fix wave --------------------------------------------------------------


async def test_an_outward_tool_with_a_cold_listing_gets_no_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    """`mail_send` may carry a `destructiveHint` nobody can see while the
    listing is cold; outward hides it, so nothing is learnt (fail closed)."""
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE, tool="mail_send", tier="outward")
    assert await _suggestions(app_session, o) == []


async def test_an_outward_tool_with_a_destructive_hint_gets_no_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_listing(monkeypatch, "mail_send", annotations={"destructiveHint": True})
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE, tool="mail_send", tier="outward")
    assert await _suggestions(app_session, o) == []


async def test_an_open_outward_suggestion_is_superseded_when_its_listing_goes_cold(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_listing(monkeypatch, "mail_send")
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE, tool="mail_send", tier="outward")
    [row] = await _open(app_session, o)
    assert row.tier == "outward"
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: None)
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        current = parse_guardrails(rule_set(), strict=False)
        key = rule_suggestions.suggestion_key(row)
        refreshed = await rule_suggestions.refresh_suggestion(
            db, agent=agent, key=key, current=current
        )
    assert refreshed is None
    [gone] = await _suggestions(app_session, o)
    assert gone.id == row.id and gone.state == "superseded"


async def test_a_write_tool_with_a_cold_listing_still_gets_a_kind_scoped_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    assert (row.tier, row.proposal["change"]) == ("write", "new_rule")
    proposal = Proposal("always", None, None, None, Evidence(5, 0, None, None, {}))
    assert learned_rule(rule_suggestions.suggestion_key(row), proposal).scope.kind == "write"


async def test_a_decided_row_keeps_its_evidence(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An accept that commits between the refresh's read of the open row and
    its evidence update: the decided row keeps what it was decided on."""
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [first] = await _open(app_session, o)
    real_rows = rule_suggestions._rows

    async def _then_accepted(db: AsyncSession, key: Any, *where: Any) -> Any:
        found = await real_rows(db, key, *where)
        for row in found:
            if row.state == "open":
                await db.execute(
                    update(m.RuleSuggestion)
                    .where(m.RuleSuggestion.id == row.id)
                    .values(state="accepted", published=False)
                    .execution_options(synchronize_session=False)
                )
        return found

    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        key = rule_suggestions.suggestion_key(first)
        current = parse_guardrails(rule_set(), strict=False)
        # Evidence of one more approval, counted under the published marker.
        db.add(
            m.RuleSignal(
                id=uuid.uuid4(),
                tenant_id=o.tenant,
                agent_id=o.agent.id,
                approval_id=uuid.uuid4(),
                connection="email",
                tool="mail_draft",
                own_action="",
                tier="write",
                decision="approved",
                hold="plain",
                decided_by=o.approver,
                marker=first.marker,
                decided_at=first.created_at,
            )
        )
        await db.flush()
        monkeypatch.setattr(rule_suggestions, "_rows", _then_accepted)
        kept = await rule_suggestions.refresh_suggestion(db, agent=agent, key=key, current=current)
    assert kept is None
    [row] = await _suggestions(app_session, o)
    assert row.id == first.id and row.state == "accepted"
    assert row.evidence == first.evidence


# -- pattern 3: recipient domains ----------------------------------------------------


async def test_five_approvals_to_a_domain_open_a_domains_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    await _approve(app_session, o, _jobs, 4, **to_domains("partner.de"))
    assert await _suggestions(app_session, o) == []
    await _approve(app_session, o, _jobs, **to_domains("partner.de"))
    [row] = await _open(app_session, o)
    assert (row.pattern, row.bound, row.tier) == ("domains", None, "write")
    assert row.proposal["domains"] == ["partner.de"]
    assert row.proposal["accepted"] == []
    assert row.proposal["irreversible_send"] is False
    assert row.evidence["domains"] == {"partner.de": 5}
    assert row.evidence["approved"] == 5
    [audit] = await _events(app_session, o, rule_suggestions.AUDIT_CREATED)
    assert audit.resource["approved"] == 5 and "partner.de" not in str(audit.resource)
    words = rule_suggestions.suggestion_row_words(row)
    assert words["de"] == "Künftig an @partner.de selbstständig, an alle anderen mit Freigabe"


async def test_no_domains_suggestion_on_a_tool_without_declared_recipients(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Carry R1: a domains rule only loosens on a declared tool, so none is
    offered elsewhere -- and the recipient terms keep "always" off too."""
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, **to_domains("partner.de"))
    assert await _suggestions(app_session, o) == []
    o2 = await _office(app_session)
    await mail_capa(app_session, o2, monkeypatch, declared={"mail_draft": []})
    await _approve(app_session, o2, _jobs, 5, **to_domains("partner.de"))
    assert await _suggestions(app_session, o2) == []


async def test_internal_domains_are_not_suggested(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    async with app_session(o.tenant) as db:
        db.add(
            m.OrgMember(
                tenant_id=o.tenant,
                subject="kollegin",
                subject_uuid=uuid.uuid4(),
                email="kollegin@partner.de",
            )
        )
    await _approve(app_session, o, _jobs, 5, **to_domains("partner.de"))
    assert await _suggestions(app_session, o) == []


async def test_a_declined_domains_row_blocks_only_its_domains(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    await _approve(app_session, o, _jobs, 5, **to_domains("partner.de"))
    [first] = await _open(app_session, o)
    await _set_state(app_session, o, first.id, state="declined")
    await _approve(app_session, o, _jobs, **to_domains("partner.de"))
    assert await _open(app_session, o) == []
    await _approve(app_session, o, _jobs, 5, **to_domains("kunde.de"))
    [row] = await _open(app_session, o)
    assert row.proposal["domains"] == ["kunde.de"]
    assert row.evidence["domains"] == {"kunde.de": 5}


async def test_domains_removed_at_accept_are_not_proposed_again(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    await _approve(app_session, o, _jobs, 5, **to_domains("partner.de"))
    [first] = await _open(app_session, o)
    proposal = {**first.proposal, "removed": ["partner.de"]}
    await _set_state(app_session, o, first.id, state="accepted", published=True, proposal=proposal)
    await _approve(app_session, o, _jobs, 5, **to_domains("partner.de"))
    assert await _open(app_session, o) == []


async def test_a_declined_domains_row_does_not_block_up_to(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    await _approve(app_session, o, _jobs, 5, **to_domains("partner.de"))
    [first] = await _open(app_session, o)
    await _set_state(app_session, o, first.id, state="declined")
    await _approve(app_session, o, _jobs, 3)
    [row] = await _open(app_session, o)
    assert (row.pattern, row.bound) == ("up_to", Decimal(1900))
    assert "domains" not in row.proposal


async def test_after_an_accept_the_union_is_proposed(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    key = ActionKey(o.agent.id, "email", "mail_draft", None, "write")
    accepted = Proposal(
        "domains", None, None, None, Evidence(5, 0, None, None, {}), domains=("partner.de",)
    )
    rule = learned_rule(key, accepted).model_dump(mode="json", exclude_defaults=True)
    await _publish(app_session, o, rule_set(rule))
    await _approve(app_session, o, _jobs, 5, **to_domains("kunde.de"))
    [row] = await _open(app_session, o)
    assert row.pattern == "domains"
    assert row.proposal["domains"] == ["kunde.de", "partner.de"]
    assert row.proposal["accepted"] == ["partner.de"]
    assert row.evidence["domains"] == {"kunde.de": 5}


async def test_declining_a_union_keeps_the_accepted_domains(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A declined union declines only its new domains: the accepted ones stay
    in the next union, so accepting it never drops them."""
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    key = ActionKey(o.agent.id, "email", "mail_draft", None, "write")
    accepted = Proposal(
        "domains", None, None, None, Evidence(5, 0, None, None, {}), domains=("partner.de",)
    )
    rule = learned_rule(key, accepted).model_dump(mode="json", exclude_defaults=True)
    await _publish(app_session, o, rule_set(rule))
    await _approve(app_session, o, _jobs, 5, **to_domains("kunde.de"))
    [first] = await _open(app_session, o)
    assert first.proposal["domains"] == ["kunde.de", "partner.de"]
    await _set_state(app_session, o, first.id, state="declined")
    await _approve(app_session, o, _jobs, 5, **to_domains("firma2.de"))
    [row] = await _open(app_session, o)
    assert row.proposal["domains"] == ["firma2.de", "partner.de"]
    assert row.proposal["accepted"] == ["partner.de"]
    # The declined new domain stays declined.
    await _approve(app_session, o, _jobs, 5, **to_domains("kunde.de"))
    [again] = await _open(app_session, o)
    assert "kunde.de" not in again.proposal["domains"]


async def test_an_irreversible_send_tool_gets_a_domains_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_listing(monkeypatch, "mail_send")
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    await configure(app_session, o, irreversible_tools=["mail_send"])
    await _approve(
        app_session, o, _jobs, 5, tool="mail_send", tier="outward", **to_domains("partner.de")
    )
    [row] = await _open(app_session, o)
    assert (row.pattern, row.tier) == ("domains", "outward")
    assert row.proposal["domains"] == ["partner.de"]
    assert row.proposal["irreversible_send"] is True


async def test_an_irreversible_send_tool_with_a_cold_listing_gets_none(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The signals are recorded while the listing is warm; once it goes cold
    the tool's `destructiveHint` is unknown, so the refresh offers nothing
    (and supersedes the open row), at any tier."""
    warm_listing(monkeypatch, "mail_send")
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    await configure(app_session, o, irreversible_tools=["mail_send"])
    await _approve(
        app_session, o, _jobs, 5, tool="mail_send", tier="outward", **to_domains("partner.de")
    )
    [row] = await _open(app_session, o)
    assert row.proposal["irreversible_send"] is True
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: None)
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        current = parse_guardrails(rule_set(), strict=False)
        refreshed = await rule_suggestions.refresh_suggestion(
            db, agent=agent, key=rule_suggestions.suggestion_key(row), current=current
        )
    assert refreshed is None
    assert await _open(app_session, o) == []
    from oc8.guardrails import catalog

    assert catalog.refuses_suggestion(
        frozenset(), "irreversible_send", tier="write", pattern="domains"
    )


@pytest.mark.parametrize("how", ["config", "hint"])
async def test_a_deleting_tool_never_gets_a_domains_suggestion(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    if how == "hint":
        warm_listing(monkeypatch, "mail_send", annotations={"destructiveHint": True})
    else:
        warm_listing(monkeypatch, "mail_send")
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    await configure(app_session, o, irreversible_tools=["mail_send"])
    if how == "config":
        await configure(app_session, o, destructive_tools=["mail_send"])
    await _approve(
        app_session, o, _jobs, 5, tool="mail_send", tier="outward", **to_domains("partner.de")
    )
    assert await _suggestions(app_session, o) == []


async def test_a_malformed_destructive_list_counts_as_deleting(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_listing(monkeypatch, "mail_send")
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    await configure(app_session, o, irreversible_tools=["mail_send"], destructive_tools="mail_send")
    await _approve(
        app_session, o, _jobs, 5, tool="mail_send", tier="outward", **to_domains("partner.de")
    )
    assert await _suggestions(app_session, o) == []


async def test_an_irreversible_tool_that_does_not_send_gets_no_domains_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_listing(monkeypatch, "mail_draft")
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    await configure(app_session, o, irreversible_tools=["mail_draft"])
    await _approve(app_session, o, _jobs, 5, **to_domains("partner.de"))
    assert await _suggestions(app_session, o) == []


@pytest.mark.parametrize("pattern", ["always", "up_to"])
async def test_always_and_up_to_never_appear_on_an_irreversible_tool(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    pattern: str,
) -> None:
    warm_listing(monkeypatch, "mail_send")
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch, declared={"mail_send": []})
    await configure(app_session, o, irreversible_tools=["mail_send"])
    card: dict[str, Any] = {"compared": NO_VALUE} if pattern == "always" else {}
    await _approve(app_session, o, _jobs, 6, tool="mail_send", tier="outward", **card)
    assert await _suggestions(app_session, o) == []


async def test_an_outward_undeclared_key_with_a_cold_listing_never_gets_always(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling: an undeclared outward tool whose schema is unknown may carry
    recipients, so no "always" (fail closed). The outward gate refuses it too;
    the bearing check is pinned on its own below."""
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: None)
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE, tool="mail_send", tier="outward")
    assert await _suggestions(app_session, o) == []
    from oc8.guardrails.catalog import ActionEntry, ConnectionActions

    cold = ActionEntry("mail_send", "Senden", "outward", "outward", "modify", ())
    conn = ConnectionActions("email", "E-Mail", (cold,), (), schema_known=False)
    assert rule_suggestions._recipient_bearing(conn, cold, tier="outward")
    assert not rule_suggestions._recipient_bearing(conn, cold, tier="write")


async def test_a_write_undeclared_key_with_a_cold_listing_still_gets_always(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The background refresh often sees a cold listing (`warm_tools` is a
    process-local cache): a write key keeps its "always" then."""
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: None)
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    [row] = await _open(app_session, o)
    assert (row.pattern, row.tier) == ("always", "write")


@pytest.mark.parametrize("field", ["to", "toRecipients"])
async def test_an_undeclared_tool_whose_warm_schema_names_a_recipient_never_gets_always(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
) -> None:
    from types import SimpleNamespace

    schema = {"type": "object", "properties": {field: {"type": "string"}}}
    listing = [SimpleNamespace(name="mail_draft", parameters=schema, annotations=None)]
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: listing)
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    assert await _suggestions(app_session, o) == []


async def test_catalog_offers_recipients_reads_the_declaration(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    key = ActionKey(o.agent.id, "email", "mail_draft", None, "write")
    async with app_session(o.tenant) as db:
        assert not await rule_suggestions.catalog_offers_recipients(db, o.agent, key)
    await mail_capa(app_session, o, monkeypatch)
    async with app_session(o.tenant) as db:
        assert await rule_suggestions.catalog_offers_recipients(db, o.agent, key)
