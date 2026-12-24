"""Signals for rule suggestions (`oc8.learning.rule_signals`): one row per
decision on an agent's held call, written after the decision commits, in the
background, and only for what a suggestion may learn from."""

from __future__ import annotations

import datetime as dt
import json
import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.approvals import decide_approval
from oc8.approvals.service import expire_approval
from oc8.learning import calls, rule_signals
from oc8.learning.rule_patterns import Signal
from tests.conftest import AppSessionFactory
from tests.learning.helpers import Jobs
from tests.learning.rule_fixtures import (
    VALUE_EUR,
    Office,
    actor,
    held_card,
    held_run,
    office,
    rule_set,
    warm_listing,
)


@pytest.fixture(autouse=True)
def _jobs(monkeypatch: pytest.MonkeyPatch) -> Iterator[Jobs]:
    """Background jobs are collected, and run by `_signals`; what the run's
    outcome schedules is not this file's concern."""
    jobs = Jobs()
    monkeypatch.setattr("oc8.learning.background._spawn", jobs)
    monkeypatch.setattr("oc8.learning.reflect.schedule_reflection", lambda **_: None)
    monkeypatch.setattr("oc8.learning.reflect.schedule_success_check", lambda **_: None)
    yield jobs


async def _signals(
    app_session: AppSessionFactory, tenant: uuid.UUID, jobs: Jobs
) -> list[m.RuleSignal]:
    await jobs.run_all()
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.RuleSignal).order_by(m.RuleSignal.created_at))).scalars()
        )


async def _decide(
    db: AsyncSession,
    o: Office,
    card: m.ApprovalRequest,
    decision: str = "approve",
    *,
    subject: str = "ap",
    via: str = "inbox",
    arguments: dict[str, Any] | None = None,
) -> None:
    await decide_approval(
        db,
        card,
        decision=decision,
        tenant_id=o.tenant,
        actor=await actor(db, o, subject=subject, via=via),
        reason="nein" if decision == "reject" else None,
        arguments=arguments,
    )


async def _one_decision(
    app_session: AppSessionFactory,
    jobs: Jobs,
    decision: str = "approve",
    *,
    guardrails: dict[str, Any] | None = None,
    run_source: str = "manual",
    run_context: dict[str, Any] | None = None,
    via: str = "inbox",
    **card: Any,
) -> tuple[Office, uuid.UUID, list[m.RuleSignal]]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant, guardrails)
        run = await held_run(db, o, source=run_source, context=run_context)
        row = await held_card(db, o, run, **card)
        await _decide(db, o, row, decision, via=via)
        card_id = row.id
    return o, card_id, await _signals(app_session, tenant, jobs)


async def test_an_approved_plain_hold_records_one_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o, card_id, [row] = await _one_decision(app_session, _jobs)
    assert row.approval_id == card_id and row.agent_id == o.agent.id
    assert (row.decision, row.hold, row.tier) == ("approved", "plain", "write")
    assert (row.connection, row.tool, row.own_action) == ("email", "mail_draft", "")
    assert row.decided_by == o.approver and row.rule_id is None
    assert row.decided_at is not None and row.marker


async def test_a_rejection_records_a_rejected_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    _o, _card_id, [row] = await _one_decision(app_session, _jobs, "reject")
    assert row.decision == "rejected" and row.hold == "plain"


async def test_the_compared_value_is_the_only_value_stored(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    _o, _card_id, [row] = await _one_decision(
        app_session, _jobs, arguments={"amount": 1940, "qty": 7, "to": "x@kunde.de"}
    )
    assert row.value == Decimal("1940")
    assert row.value_field == VALUE_EUR
    stored = [getattr(row, c.key) for c in m.RuleSignal.__table__.columns]
    assert not any(v == 7 or (isinstance(v, str) and "kunde" in v) for v in stored)


async def test_an_own_action_is_recorded_with_its_id(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    _o, _c, [row] = await _one_decision(
        app_session, _jobs, source="own_action", own_actions=["oa_1"]
    )
    assert row.own_action == "oa_1" and row.hold == "plain"


async def test_a_call_of_two_own_actions_is_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    *_, rows = await _one_decision(app_session, _jobs, own_actions=["oa_1", "oa_2"])
    assert rows == []


async def test_a_non_positive_value_is_not_kept(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    *_, [row] = await _one_decision(
        app_session, _jobs, compared={"field": dict(VALUE_EUR), "value": 0.0}
    )
    assert row.value is None and row.value_field is None


async def test_always_allow_decisions_are_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    *_, rows = await _one_decision(app_session, _jobs, via="always_allow")
    assert rows == []


async def test_person_and_department_stage_count_once(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    # On dev, two-stage cards come only from the Copilot's direct writes and
    # web holds, which are no signal (tenant assistant; source web_access).
    # The dedupe is defensive (G5): the two stage cards are built here on an
    # ordinary agent's held write.
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        run = await held_run(db, o)
        person = await held_card(
            db,
            o,
            run,
            direct_access={
                "member_id": str(o.approver),
                "decider": "member",
                "department_id": str(o.dept),
            },
        )
        await _decide(db, o, person)
        person_id = person.id
    assert await _signals(app_session, tenant, _jobs) == []

    async with app_session(tenant) as db:
        stage = next(
            row
            for row in (await db.execute(select(m.ApprovalRequest))).scalars()
            if (row.payload.get("direct_access") or {}).get("member_approval_id") == str(person_id)
        )
        await _decide(db, o, stage)
    [row] = await _signals(app_session, tenant, _jobs)
    assert row.approval_id == person_id and row.decision == "approved"


async def test_the_job_is_idempotent(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o, card_id, [first] = await _one_decision(app_session, _jobs)
    await rule_signals.record_rule_signal(o.tenant, card_id, via="inbox")
    assert [r.id for r in await _signals(app_session, o.tenant, _jobs)] == [first.id]


async def test_an_edited_card_keeps_only_a_value_the_edit_cannot_touch(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    amount_rule = {
        "id": "r-amount",
        "scope": {"connection": "email", "tool": "mail_draft", "kind": "write"},
        "state": "auto",
        "accepted": True,
        "conditions": [
            {
                "field": {"source": "arg", "path": "amount"},
                "type": "number",
                "op": "gt",
                "value": 1000,
                "then": "approval",
            }
        ],
    }
    tenant = uuid.uuid4()
    held = {"amount": 1940, "body": "Hallo"}
    edit = {"amount": 1940, "body": "Hallo, Frau Berg"}
    async with app_session(tenant) as db:
        o = await office(db, tenant, rule_set(amount_rule))
        # A plain hold compared on the capa's value: the edit may have moved it.
        plain = await held_card(db, o, await held_run(db, o), arguments=dict(held))
        await _decide(db, o, plain, arguments=dict(edit))
        # A condition on the `amount` argument, which no edit may change.
        on_arg = await held_card(
            db,
            o,
            await held_run(db, o),
            source="condition",
            rule_id="r-amount",
            compared={"field": {"source": "arg", "path": "amount"}, "value": 1940.0},
            arguments=dict(held),
        )
        await _decide(db, o, on_arg, arguments=dict(edit))
        plain_id, arg_id = plain.id, on_arg.id
    rows = {r.approval_id: r for r in await _signals(app_session, tenant, _jobs)}
    assert rows[plain_id].value is None and rows[plain_id].value_field is None
    assert rows[arg_id].value == Decimal("1940")
    assert rows[arg_id].value_field == {"source": "arg", "path": "amount"}
    assert rows[arg_id].rule_id == "r-amount" and rows[arg_id].hold == "condition"


@pytest.mark.parametrize(
    "action_type", ["flow_approval", "decision", "budget_incident", "memory_write"]
)
async def test_other_cards_are_no_signal(
    app_session: AppSessionFactory, _jobs: Jobs, action_type: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        row = await held_card(db, o, await held_run(db, o), action_type=action_type)
        row.status, row.decided_by = "approved", o.approver
        row.decided_at = dt.datetime.now(dt.UTC)
        await db.flush()
        assert rule_signals.card_key(row) is None
        card_id = row.id
    await rule_signals.record_rule_signal(tenant, card_id, via="inbox")
    assert await _signals(app_session, tenant, _jobs) == []


async def test_an_expired_card_is_no_signal(app_session: AppSessionFactory, _jobs: Jobs) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        row = await held_card(db, o, await held_run(db, o))
        await expire_approval(db, row)
        card_id = row.id
    assert _jobs.jobs == []
    await rule_signals.record_rule_signal(tenant, card_id, via=None)
    assert await _signals(app_session, tenant, _jobs) == []


@pytest.mark.parametrize("renamed", [True, False])
async def test_a_card_of_another_system_with_the_name_is_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, renamed: bool
) -> None:
    """A suggestion counts under the name, which is not the card's alone."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        run = await held_run(db, o)
        row = await held_card(db, o, run)
        if renamed:
            o.connection.name = "old mail"
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                name="email",
                server_url="",
                transport="stdio",
                scopes={"modify": ["mail_draft"]},
            )
        )
        await db.flush()
        await _decide(db, o, row)
    assert await _signals(app_session, tenant, _jobs) == []


async def test_core_tools_without_a_connection_are_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    *_, rows = await _one_decision(app_session, _jobs, connection_id=None)
    assert rows == []


@pytest.mark.parametrize("tier", ["read", "destructive", "irreversible"])
async def test_tiers_other_than_write_and_outward_are_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, tier: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        row = await held_card(db, o, await held_run(db, o), tier=tier)
        # Refused by the card's reading, not only by the table's CHECK.
        assert rule_signals.card_key(row) is None
        await _decide(db, o, row)
    assert await _signals(app_session, tenant, _jobs) == []


async def test_an_outward_hold_is_recorded_on_its_tier(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_listing(monkeypatch, "mail_send")
    *_, [row] = await _one_decision(app_session, _jobs, tool="mail_send", tier="outward")
    assert (row.tool, row.tier) == ("mail_send", "outward")


async def test_an_outward_hold_with_a_cold_listing_is_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    """The listing is cold in tests unless warmed: an outward tool's
    annotations are unknown, and outward hides a delete."""
    *_, rows = await _one_decision(app_session, _jobs, tool="mail_send", tier="outward")
    assert rows == []


async def test_a_write_hold_with_a_cold_listing_still_records_a_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    *_, [row] = await _one_decision(app_session, _jobs)
    assert (row.tool, row.tier) == ("mail_draft", "write")


async def test_copilot_decisions_are_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    """The model must not manufacture evidence for loosening rules."""
    *_, rows = await _one_decision(app_session, _jobs, via="copilot")
    assert rows == []


@pytest.mark.parametrize(
    "source", ["doubt", "strict", "admin", "skill", "risk_floor", "broken", "web_access"]
)
async def test_holds_a_suggestion_must_not_route_around_are_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, source: str
) -> None:
    *_, rows = await _one_decision(app_session, _jobs, source=source)
    assert rows == []


async def test_rehearsals_and_temporary_chats_are_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    *_, rows = await _one_decision(app_session, _jobs, run_source="rehearsal")
    assert rows == []
    *_, rows = await _one_decision(
        app_session, _jobs, run_context={"task": "x", "temporary_chat": True}
    )
    assert rows == []


async def test_learning_switched_off_records_nothing(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    for switch_off in ("agent", "tenant"):
        tenant = uuid.uuid4()
        async with app_session(tenant) as db:
            o = await office(db, tenant)
            if switch_off == "agent":
                o.agent.learn_from_outcomes = False
            else:
                db.add(
                    m.Organization(
                        id=tenant,
                        slug=f"t-{tenant.hex[:12]}",
                        name="T",
                        settings={calls.LEARNING_TENANT_SETTING: False},
                    )
                )
            await db.flush()
            await _decide(db, o, await held_card(db, o, await held_run(db, o)))
        assert await _signals(app_session, tenant, _jobs) == [], switch_off


async def test_the_tenant_assistant_is_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        o.agent.is_tenant_assistant = True
        await db.flush()
        row = await held_card(db, o, await held_run(db, o))
        card_id = row.id
        row.status, row.decided_by = "approved", o.approver
        row.decided_at = dt.datetime.now(dt.UTC)
    await rule_signals.record_rule_signal(tenant, card_id, via="inbox")
    assert await _signals(app_session, tenant, _jobs) == []


async def test_a_card_raised_under_older_rules_is_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        row = await held_card(db, o, await held_run(db, o))
        # A rule on the action is published between the hold and the decision.
        o.agent.guardrails = rule_set(
            {
                "id": "r-draft",
                "scope": {"connection": "email", "tool": "mail_draft"},
                "state": "approval",
                "accepted": True,
            }
        )
        await db.flush()
        await publish_version(db, o.agent, origin="system")
        await _decide(db, o, row)
    assert await _signals(app_session, tenant, _jobs) == []


async def test_a_run_without_a_pinned_version_is_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        run = await held_run(db, o)
        run.agent_version_id = None
        await db.flush()
        await _decide(db, o, await held_card(db, o, run))
    assert await _signals(app_session, tenant, _jobs) == []


_WIDE = {
    "id": "r-wide",
    "scope": {"connection": "email"},
    "state": None,
    "accepted": True,
    "conditions": [
        {
            "field": dict(VALUE_EUR),
            "type": "number",
            "op": "gt",
            "value": 1000,
            "then": "approval",
        }
    ],
}


async def test_a_condition_of_a_wider_rule_counts_without_its_value(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    *_, [row] = await _one_decision(
        app_session, _jobs, guardrails=rule_set(_WIDE), source="condition", rule_id="r-wide"
    )
    assert row.hold == "condition" and row.decision == "approved"
    assert row.rule_id is None and row.value is None and row.value_field is None


async def test_a_condition_of_the_persons_own_bound_keeps_its_value(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    own = {
        **_WIDE,
        "id": "r-own",
        "scope": {"connection": "email", "tool": "mail_draft", "kind": "write"},
    }
    *_, [row] = await _one_decision(
        app_session, _jobs, guardrails=rule_set(own), source="condition", rule_id="r-own"
    )
    assert row.hold == "condition" and row.rule_id == "r-own"
    assert row.value == Decimal("1940") and row.value_field == VALUE_EUR


async def test_a_condition_on_another_field_counts_without_its_value(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    own = {
        **_WIDE,
        "id": "r-own",
        "scope": {"connection": "email", "tool": "mail_draft", "kind": "write"},
    }
    *_, [row] = await _one_decision(
        app_session,
        _jobs,
        guardrails=rule_set(own),
        source="condition",
        rule_id="r-own",
        compared={"field": {"source": "arg", "path": "qty"}, "value": 7.0},
    )
    assert row.rule_id is None and row.value is None


async def test_a_failing_signal_write_never_fails_the_decision(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _broken(*_a: Any, **_kw: Any) -> bool:
        raise RuntimeError("insert failed")

    monkeypatch.setattr(rule_signals, "_insert_signal", _broken)
    o, card_id, rows = await _one_decision(app_session, _jobs)
    assert rows == []
    async with app_session(o.tenant) as db:
        stored = await db.get(m.ApprovalRequest, card_id)
        assert stored is not None and stored.status == "approved"


async def test_a_rolled_back_decision_records_nothing(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        card_id = (await held_card(db, o, await held_run(db, o))).id
    _jobs.jobs.clear()
    async with app_session(tenant) as db:
        card = await db.get(m.ApprovalRequest, card_id)
        assert card is not None
        await _decide(db, o, card)
        async with db.begin_nested():
            pass
        # A savepoint's release is not the commit, and the rollback drops
        # the queued work for good.
        await db.rollback()
    assert _jobs.jobs == []
    assert await _signals(app_session, tenant, _jobs) == []


async def test_signals_older_than_90_days_are_pruned(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    now = dt.datetime(2026, 12, 12, 12, tzinfo=dt.UTC)
    ages = {"kept": dt.timedelta(days=90), "gone": dt.timedelta(days=90, seconds=1)}
    async with app_session(tenant) as db:
        for age in ages.values():
            db.add(
                m.RuleSignal(
                    tenant_id=tenant,
                    agent_id=uuid.uuid4(),
                    approval_id=uuid.uuid4(),
                    connection="email",
                    tool="mail_draft",
                    tier="write",
                    decision="approved",
                    hold="plain",
                    decided_by=uuid.uuid4(),
                    marker="m",
                    decided_at=now - age,
                )
            )
        await db.flush()
        assert await rule_signals.prune_rule_signals(db, tenant_id=tenant, now=now) == 1
        left = list((await db.execute(select(m.RuleSignal))).scalars())
        assert [now - r.decided_at for r in left] == [ages["kept"]]


async def test_the_daily_tick_prunes_each_tenants_signals(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.learning import archive

    tenant = uuid.uuid4()
    pruned: list[uuid.UUID] = []

    async def _prune(_db: AsyncSession, *, tenant_id: uuid.UUID) -> int:
        pruned.append(tenant_id)
        return 1

    async def _claim() -> bool:
        return True

    async def _tenants() -> list[uuid.UUID]:
        return [tenant]

    monkeypatch.setattr(archive, "claim_daily_run", _claim)
    monkeypatch.setattr("oc8.triggers.scheduler.list_active_tenant_ids", _tenants)
    monkeypatch.setattr(rule_signals, "prune_rule_signals", _prune)
    await archive.archive_all_unused_lessons()
    assert pruned == [tenant]


# -- fix round 1 ---------------------------------------------------------------


async def _decided_on(
    app_session: AppSessionFactory,
    jobs: Jobs,
    pin: Any,
) -> list[m.RuleSignal]:
    """One decision on a card whose run is pinned by `pin(db, office, run)`."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        run = await held_run(db, o)
        await pin(db, o, run)
        await db.flush()
        await _decide(db, o, await held_card(db, o, run))
    return await _signals(app_session, tenant, jobs)


async def test_an_agent_without_a_published_version_is_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    async def _pin(_db: AsyncSession, o: Office, _run: m.AgentRun) -> None:
        o.agent.current_version_id = None

    assert await _decided_on(app_session, _jobs, _pin) == []


async def test_a_deleted_pinned_version_is_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    async def _pin(_db: AsyncSession, _o: Office, run: m.AgentRun) -> None:
        run.agent_version_id = uuid.uuid4()

    assert await _decided_on(app_session, _jobs, _pin) == []


async def test_another_agents_version_is_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    async def _pin(db: AsyncSession, o: Office, run: m.AgentRun) -> None:
        other = m.Agent(
            tenant_id=o.tenant,
            department_id=o.dept,
            name="Otto",
            definition={"oc8_agent": 1},
            guardrails=o.agent.guardrails,
        )
        db.add(other)
        await db.flush()
        version = await publish_version(db, other, origin="system")
        # The same rules, but not this agent's version.
        run.agent_version_id = version.id
        o.agent.current_version_id = version.id

    assert await _decided_on(app_session, _jobs, _pin) == []


_SKIPPABLE_DELETE = {
    "outward_tools": ["mail_send"],
    "destructive_tools": ["mail_send"],
    "outward_skip_spec": {"mail_send": {"subtype": ["note"]}},
}


async def test_a_tool_the_runtimes_may_tier_destructive_is_no_signal(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    listing = [SimpleNamespace(name="mail_send", parameters={}, annotations=None)]
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: listing)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        o.connection.config = dict(_SKIPPABLE_DELETE)
        await db.flush()
        row = await held_card(db, o, await held_run(db, o), tool="mail_send", tier="outward")
        await _decide(db, o, row)
    assert await _signals(app_session, tenant, _jobs) == []


async def test_a_kindless_bound_keeps_its_value_only_on_a_single_tier_tool(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    kindless = {**_WIDE, "id": "r-own", "scope": {"connection": "email", "tool": "mail_draft"}}
    for warm, kept in ((False, False), (True, True)):
        listing = [SimpleNamespace(name="mail_draft", parameters={}, annotations=None)]
        monkeypatch.setattr(
            "oc8.agent.mcp_pool.warm_tools", lambda _id, _l=listing if warm else None: _l
        )
        *_, [row] = await _one_decision(
            app_session,
            _jobs,
            guardrails=rule_set(kindless),
            source="condition",
            rule_id="r-own",
        )
        # A cold listing vouches for no tier: the bound is not raisable.
        assert (row.rule_id == "r-own") is kept and (row.value is not None) is kept, warm


def _old_signal(tenant: uuid.UUID, decided_at: dt.datetime, **kw: Any) -> m.RuleSignal:
    return m.RuleSignal(
        tenant_id=tenant,
        agent_id=kw.get("agent_id", uuid.uuid4()),
        approval_id=kw.get("approval_id", uuid.uuid4()),
        connection="email",
        tool="mail_draft",
        tier="write",
        decision="approved",
        hold="plain",
        decided_by=uuid.uuid4(),
        marker="m",
        decided_at=decided_at,
    )


async def test_the_prune_leaves_another_tenants_signals(app_session: AppSessionFactory) -> None:
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    now = dt.datetime(2026, 12, 12, 12, tzinfo=dt.UTC)
    old = now - dt.timedelta(days=200)
    async with app_session(theirs) as db:
        db.add(_old_signal(theirs, old))
    async with app_session(mine) as db:
        db.add(_old_signal(mine, old))
        await db.flush()
        assert await rule_signals.prune_rule_signals(db, tenant_id=mine, now=now) == 1
    async with app_session(theirs) as db:
        assert len(list((await db.execute(select(m.RuleSignal))).scalars())) == 1


async def test_the_prune_never_deletes_approval_cards(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    now = dt.datetime.now(dt.UTC)
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        card = await held_card(db, o, await held_run(db, o), status="approved")
        card.decided_at = now - dt.timedelta(days=200)
        db.add(
            _old_signal(
                tenant, now - dt.timedelta(days=200), agent_id=o.agent.id, approval_id=card.id
            )
        )
        await db.flush()
        assert await rule_signals.prune_rule_signals(db, tenant_id=tenant) == 1
        assert await db.get(m.ApprovalRequest, card.id) is not None


# -- fix round 2 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "annotations", "warm"),
    [
        ({"outward_tools": ["mail_send"], "destructive_tools": ["mail_send"]}, None, True),
        # Sends and cannot be undone, but also deletes: still nothing.
        (
            {
                "outward_tools": ["mail_send"],
                "irreversible_tools": ["mail_send"],
                "destructive_tools": ["mail_send"],
            },
            None,
            True,
        ),
        ({"outward_tools": ["mail_send"]}, {"destructiveHint": True}, True),
        # The config alone decides with a cold listing.
        ({"outward_tools": ["mail_send"], "destructive_tools": ["mail_send"]}, None, False),
        # The hint is unknown with a cold listing: an outward call counts not.
        ({"outward_tools": ["mail_send"]}, {"destructiveHint": True}, False),
        # Truthy, as `classify_tier` reads it.
        ({"outward_tools": ["mail_send"]}, {"destructiveHint": 1}, True),
    ],
    ids=[
        "destructive_tools",
        "irreversible_send_that_deletes",
        "destructive_hint",
        "cold_config",
        "cold_destructive_hint",
        "truthy_destructive_hint",
    ],
)
async def test_an_outward_tool_that_deletes_is_no_signal(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
    annotations: dict[str, Any] | None,
    warm: bool,
) -> None:
    from types import SimpleNamespace

    listing = [SimpleNamespace(name="mail_send", parameters={}, annotations=annotations)]
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: listing if warm else None)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        o.connection.config = dict(config)
        await db.flush()
        row = await held_card(db, o, await held_run(db, o), tool="mail_send", tier="outward")
        await _decide(db, o, row)
    assert await _signals(app_session, tenant, _jobs) == []


# -- recipient domains (pattern 3) ---------------------------------------------


async def _recipient_decision(
    app_session: AppSessionFactory,
    jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    recipients: dict[str, Any] | None,
    decision: str = "approve",
    *,
    config: dict[str, Any] | None = None,
    annotations: dict[str, Any] | None = None,
) -> tuple[Signal | None, list[m.RuleSignal]]:
    """One decided outward `mail_send` card carrying `recipients`, on a warm
    listing: the signal its card gives, and the rows recorded."""
    warm_listing(monkeypatch, "mail_send", annotations=annotations)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        if config is not None:
            o.connection.config = dict(config)
            await db.flush()
        row = await held_card(
            db, o, await held_run(db, o), tool="mail_send", tier="outward", recipients=recipients
        )
        await _decide(db, o, row, decision)
        found = rule_signals.signal_of(row, via="inbox")
    return (found[2] if found else None), await _signals(app_session, tenant, jobs)


async def test_a_clear_card_records_its_domains(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal, [row] = await _recipient_decision(
        app_session, _jobs, monkeypatch, {"domains": ["partner.de"]}
    )
    assert row.recipient_domains == {"domains": ["partner.de"]}
    assert signal is not None and signal.domains == ("partner.de",) and not signal.unclear


async def test_a_clear_rejection_records_its_domains(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal, [row] = await _recipient_decision(
        app_session, _jobs, monkeypatch, {"domains": ["kunde.de", "partner.de"]}, "reject"
    )
    assert row.decision == "rejected"
    assert row.recipient_domains == {"domains": ["kunde.de", "partner.de"]}
    assert signal is not None and signal.domains == ("kunde.de", "partner.de")


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_an_unclear_card_records_the_marker(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
) -> None:
    # Kept on an approval too: it marks the action as recipient-bearing,
    # while it counts towards no domain (no domains are stored).
    signal, [row] = await _recipient_decision(
        app_session, _jobs, monkeypatch, {"unclear": True}, decision
    )
    assert row.recipient_domains == {"unclear": True}
    assert signal is not None and signal.unclear and signal.domains is None


@pytest.mark.parametrize(
    "term",
    [
        {"domains": ["A@x.de"]},
        {"domains": ["Partner.de"]},
        {"domains": ["partner.de."]},
        {"domains": ["localhost"]},
        {"domains": []},
        {"domains": "partner.de"},
        {"domains": [1]},
        {"domains": ["partner.de", "partner.de"]},
        {"domains": ["partner.de"], "unclear": True},
        {"unclear": False},
        {"other": ["partner.de"]},
        {},
        "partner.de",
        ["partner.de"],
    ],
)
def test_a_malformed_recipients_term_counts_as_unclear(term: Any) -> None:
    assert rule_signals.recipients_of({"recipients": term}) == (None, True)


def test_recipients_of_reads_a_clear_term_sorted() -> None:
    term = {"domains": ["partner.de", "kunde.de"]}
    assert rule_signals.recipients_of({"recipients": term}) == (("kunde.de", "partner.de"), False)
    assert rule_signals.recipients_of({"recipients": {"unclear": True}}) == (None, True)
    assert rule_signals.recipients_of({}) == (None, False)


async def test_a_malformed_card_term_is_recorded_as_unclear(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal, [row] = await _recipient_decision(
        app_session, _jobs, monkeypatch, {"domains": ["A@x.de"]}
    )
    assert row.recipient_domains == {"unclear": True}
    assert signal is not None and signal.unclear and signal.domains is None


async def test_a_card_without_recipients_records_none(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An undeclared tool's card carries no term (R1): no domain signal.
    signal, [row] = await _recipient_decision(app_session, _jobs, monkeypatch, None)
    assert row.recipient_domains is None
    assert signal is not None and signal.domains is None and not signal.unclear


@pytest.mark.parametrize(
    "term", [{"domains": ["partner.de", "kunde.de"]}, {"unclear": True}, {"domains": ["a@x.de"]}]
)
async def test_the_signal_never_stores_an_address(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    term: dict[str, Any],
) -> None:
    _signal, [row] = await _recipient_decision(app_session, _jobs, monkeypatch, term)
    assert "@" not in json.dumps(row.recipient_domains)


async def test_an_irreversible_send_tool_records_its_signals(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Recorded for pattern 3 only (decision 4); the refresh keeps patterns
    # 1 and 2 off it.
    config = {"outward_tools": ["mail_send"], "irreversible_tools": ["mail_send"]}
    _signal, [row] = await _recipient_decision(
        app_session, _jobs, monkeypatch, {"domains": ["partner.de"]}, config=config
    )
    assert row.tool == "mail_send" and row.recipient_domains == {"domains": ["partner.de"]}


@pytest.mark.parametrize(
    ("config", "annotations"),
    [
        ({"outward_tools": ["mail_send"], "destructive_tools": ["mail_send"]}, None),
        ({"outward_tools": ["mail_send"]}, {"destructiveHint": True}),
        (
            {
                "outward_tools": ["mail_send"],
                "irreversible_tools": ["mail_send"],
                "destructive_tools": ["mail_send"],
            },
            None,
        ),
        (
            {"outward_tools": ["mail_send"], "irreversible_tools": ["mail_send"]},
            {"destructiveHint": True},
        ),
    ],
    ids=["destructive_tools", "destructive_hint", "irreversible_send_listed", "irreversible_hint"],
)
async def test_a_deleting_tool_records_nothing(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
    annotations: dict[str, Any] | None,
) -> None:
    _signal, rows = await _recipient_decision(
        app_session,
        _jobs,
        monkeypatch,
        {"domains": ["partner.de"]},
        config=config,
        annotations=annotations,
    )
    assert rows == []


async def test_an_irreversible_tool_that_does_not_send_records_nothing(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A write-tiered key (the config gives no outward tier) of a tool that
    # cannot be undone: refused for every pattern.
    warm_listing(monkeypatch, "mail_draft")
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        o.connection.config = {"irreversible_tools": ["mail_draft"]}
        await db.flush()
        row = await held_card(db, o, await held_run(db, o), recipients={"domains": ["partner.de"]})
        await _decide(db, o, row)
    assert await _signals(app_session, tenant, _jobs) == []


async def test_an_irreversible_send_tool_with_a_cold_listing_records_nothing(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    # Outward hides a delete; only a warm listing can vouch for the tool.
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        o.connection.config = {"outward_tools": ["mail_send"], "irreversible_tools": ["mail_send"]}
        await db.flush()
        row = await held_card(
            db,
            o,
            await held_run(db, o),
            tool="mail_send",
            tier="outward",
            recipients={"domains": ["partner.de"]},
        )
        await _decide(db, o, row)
    assert await _signals(app_session, tenant, _jobs) == []


async def test_a_copilot_decision_records_no_domains(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_listing(monkeypatch, "mail_send")
    *_, rows = await _one_decision(
        app_session,
        _jobs,
        via="copilot",
        tool="mail_send",
        tier="outward",
        recipients={"domains": ["partner.de"]},
    )
    assert rows == []
