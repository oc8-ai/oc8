"""Accepting and declining a rule suggestion (`guardrails.learned_rule`):
only a person who may edit the agent decides, the accept runs the save's
checks and publishes as their own change, and a decline is stored so it does
not come back."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from typing import Any, cast

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.approvals import decide_approval
from oc8.approvals.allow_rules import NotEligible
from oc8.guardrails import learned_rule
from oc8.guardrails.card_rule import rule_published
from oc8.guardrails.learned_rule import (
    AUDIT_ACCEPTED,
    AUDIT_DECLINED,
    PUBLISH_NOTE,
    SuggestionRefused,
    accept_suggestion,
    decline_suggestion,
    learned_rule_id,
)
from oc8.guardrails.model import parse_guardrails, rule_hash
from oc8.guardrails.validate import RuleRefused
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

_R1: dict[str, Any] = {
    "id": "r1",
    "scope": {"connection": "email", "tool": "mail_draft", "kind": "write"},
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

#: A rule on the whole connection: bears on the action without naming it.
_WIDE: dict[str, Any] = {
    "id": "r-wide",
    "scope": {"connection": "email"},
    "state": "approval",
    "accepted": True,
}


@pytest.fixture(autouse=True)
def _jobs(monkeypatch: pytest.MonkeyPatch) -> Iterator[Jobs]:
    jobs = Jobs()
    monkeypatch.setattr("oc8.learning.background._spawn", jobs)
    monkeypatch.setattr("oc8.learning.reflect.schedule_reflection", lambda **_: None)
    monkeypatch.setattr("oc8.learning.reflect.schedule_success_check", lambda **_: None)
    yield jobs


@pytest.fixture(autouse=True)
async def _delivered(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    async def _fake(**_: Any) -> None:
        return None

    monkeypatch.setattr(delivery, "deliver", _fake)
    yield
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks), return_exceptions=True)


@pytest.fixture(autouse=True)
def _bus(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Bus:
        async def publish_event(self, *_: Any, **__: Any) -> None:
            return None

    monkeypatch.setattr(rule_suggestions, "get_event_bus", lambda: _Bus())


async def _office(
    app_session: AppSessionFactory, guardrails: dict[str, Any] | None = None
) -> Office:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        return await office(db, tenant, guardrails)


async def _approve(
    app_session: AppSessionFactory, o: Office, jobs: Jobs, n: int = 1, **card: Any
) -> None:
    async with app_session(o.tenant) as db:
        for _ in range(n):
            row = await held_card(db, o, await held_run(db, o), **card)
            await decide_approval(
                db, row, decision="approve", tenant_id=o.tenant, actor=await actor(db, o)
            )
    await jobs.run_all()


async def _suggestions(app_session: AppSessionFactory, o: Office) -> list[m.RuleSuggestion]:
    async with app_session(o.tenant) as db:
        return list(
            (
                await db.execute(select(m.RuleSuggestion).order_by(m.RuleSuggestion.created_at))
            ).scalars()
        )


async def _open_one(app_session: AppSessionFactory, o: Office) -> m.RuleSuggestion:
    [row] = [s for s in await _suggestions(app_session, o) if s.state == "open"]
    return row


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


async def _agent(db: AsyncSession, o: Office) -> m.Agent:
    agent = await db.get(m.Agent, o.agent.id)
    assert agent is not None
    return agent


async def _version_no(db: AsyncSession, agent_id: uuid.UUID) -> int:
    no = (
        await db.execute(
            select(func.max(m.AgentVersion.version_no)).where(m.AgentVersion.agent_id == agent_id)
        )
    ).scalar()
    return int(no or 0)


async def _accept(
    app_session: AppSessionFactory,
    o: Office,
    row: m.RuleSuggestion,
    *,
    member: uuid.UUID | None = None,
    role: str = "org_admin",
    **kwargs: Any,
) -> learned_rule.Accepted:
    async with app_session(o.tenant) as db:
        return await accept_suggestion(
            db,
            suggestion_id=row.id,
            agent=await _agent(db, o),
            member_id=member or o.editor,
            token_role=role,
            **kwargs,
        )


async def _refused(
    app_session: AppSessionFactory, o: Office, row: m.RuleSuggestion, **kwargs: Any
) -> str:
    """The code of the accept's refusal; the session commits afterwards, so
    what the refusal wrote (a supersede) is kept as the route keeps it."""
    async with app_session(o.tenant) as db:
        with pytest.raises(SuggestionRefused) as info:
            await accept_suggestion(
                db,
                suggestion_id=row.id,
                agent=await _agent(db, o),
                member_id=o.editor,
                token_role="org_admin",
                **kwargs,
            )
    return info.value.code


async def _stored(app_session: AppSessionFactory, o: Office) -> dict[str, Any]:
    async with app_session(o.tenant) as db:
        return dict((await _agent(db, o)).guardrails or {})


async def _miss_publish_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _missed(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(rule_suggestions, "after_publish", _missed)


# -- accept ---------------------------------------------------------------------------


async def test_accept_adds_a_learned_rule_and_publishes(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        before = await _version_no(db, o.agent.id)

    accepted = await _accept(app_session, o, row, may_publish=True)

    rule = accepted.rule
    assert rule.origin == "learned" and rule.accepted and rule.state == "auto"
    assert rule.id == learned_rule_id(rule_suggestions.suggestion_key(row))
    assert not rule.risk_acknowledged
    assert accepted.published is True and accepted.bound_change is None
    async with app_session(o.tenant) as db:
        agent = await _agent(db, o)
        assert await _version_no(db, agent.id) == before + 1
        version = await db.get(m.AgentVersion, agent.current_version_id)
        assert version is not None and version.note == PUBLISH_NOTE == "Vorschlag aus Freigaben"
        assert version.published_by == o.editor
        assert await rule_published(db, agent.id, rule)
        status = (
            await db.execute(
                select(m.AgentGuardrailRuleStatus).where(
                    m.AgentGuardrailRuleStatus.rule_id == rule.id
                )
            )
        ).scalar_one()
        assert status.rule_hash == rule_hash(rule)
    [done] = await _suggestions(app_session, o)
    assert (done.state, done.published) == ("accepted", True)
    assert (done.rule_id, done.rule_hash) == (rule.id, rule_hash(rule))
    assert done.decided_by == o.editor and done.decided_at is not None
    # Exactly one accept audit, and its own publish never superseded it.
    [audit] = await _events(app_session, o, AUDIT_ACCEPTED)
    assert audit.resource["rule_hash"] == rule_hash(rule)
    assert audit.resource["suggestion_id"] == str(row.id)
    assert audit.resource["published"] is True and audit.resource["change"] == "new_rule"
    assert audit.resource["shown"] == {"approved": 5, "rejected": 0}
    assert audit.resource["by"] == "ed"
    assert await _events(app_session, o, rule_suggestions.AUDIT_SUPERSEDED) == []


async def test_accept_waits_in_the_working_copy_when_the_draft_is_dirty(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        agent = await _agent(db, o)
        before = await _version_no(db, agent.id)
        agent.mission = "Antworte freundlich."
        await db.flush()
        accepted = await accept_suggestion(
            db,
            suggestion_id=row.id,
            agent=agent,
            member_id=o.editor,
            token_role="org_admin",
            may_publish=True,
        )
        assert accepted.published is False
        assert await _version_no(db, agent.id) == before
        assert not await rule_published(db, agent.id, accepted.rule)
        stored = parse_guardrails(agent.guardrails, strict=False)
        assert accepted.rule.id in {r.id for r in stored.rules}
    [done] = await _suggestions(app_session, o)
    assert (done.state, done.published) == ("accepted", False)
    [audit] = await _events(app_session, o, AUDIT_ACCEPTED)
    assert audit.resource["published"] is False


async def test_accept_waits_without_the_publish_right(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        before = await _version_no(db, o.agent.id)
    accepted = await _accept(app_session, o, row)
    assert accepted.published is False
    async with app_session(o.tenant) as db:
        assert await _version_no(db, o.agent.id) == before
    [done] = await _suggestions(app_session, o)
    assert (done.state, done.published) == ("accepted", False)


async def _raise_suggestion(app_session: AppSessionFactory, jobs: Jobs) -> tuple[Office, Any]:
    o = await _office(app_session, rule_set(_R1))
    await _approve(app_session, o, jobs, 3, source="condition", rule_id="r1")
    row = await _open_one(app_session, o)
    assert row.proposal["change"] == "raise_bound" and row.bound == Decimal("1900")
    return o, row


async def test_accept_raises_the_persons_bound_old_to_new(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o, row = await _raise_suggestion(app_session, _jobs)
    accepted = await _accept(app_session, o, row, may_publish=True)
    rule = accepted.rule
    assert rule.id == "r1" and rule.origin == "user"
    assert rule.conditions[0].value == 1900 and isinstance(rule.conditions[0].value, int)
    assert accepted.bound_change == (Decimal(500), Decimal(1900))
    stored = parse_guardrails(await _stored(app_session, o), strict=False)
    assert [r.id for r in stored.rules] == ["r1"]
    [audit] = await _events(app_session, o, AUDIT_ACCEPTED)
    assert audit.resource["change"] == "raise_bound"
    assert audit.resource["bound"] == {"suggested": "1900", "before": "500", "after": "1900"}
    [done] = await _suggestions(app_session, o)
    assert (done.state, done.published) == ("accepted", True)


async def test_grenze_aendern_accepts_any_bound(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    row = await _open_one(app_session, o)
    assert row.pattern == "up_to" and row.bound == Decimal("1900")
    accepted = await _accept(app_session, o, row, bound=Decimal("5000.00"))
    value = accepted.rule.conditions[0].value
    assert value == 5000 and isinstance(value, int)
    [audit] = await _events(app_session, o, AUDIT_ACCEPTED)
    assert audit.resource["bound"] == {"suggested": "1900", "before": None, "after": "5000"}


async def test_a_bound_on_an_always_suggestion_is_refused(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    assert await _refused(app_session, o, row, bound=Decimal(100)) == "bound_not_allowed"
    assert (await _open_one(app_session, o)).id == row.id


@pytest.mark.parametrize("bound", [Decimal(0), Decimal(-1), Decimal("Infinity"), Decimal("NaN")])
async def test_a_non_positive_bound_is_refused(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, bound: Decimal
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    row = await _open_one(app_session, o)
    assert await _refused(app_session, o, row, bound=bound) == "bound_invalid"
    assert await _stored(app_session, o) == rule_set()


async def test_outward_needs_the_extra_tick(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_listing(monkeypatch, "mail_send")
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, tool="mail_send", tier="outward", compared=NO_VALUE)
    row = await _open_one(app_session, o)
    assert row.tier == "outward"
    assert await _refused(app_session, o, row) == "outward_not_acknowledged"
    assert await _stored(app_session, o) == rule_set()
    accepted = await _accept(app_session, o, row, outward_acknowledged=True)
    assert accepted.rule.scope.kind == "outward"
    # A gate for the learning only: never stored as the risk tick.
    assert accepted.rule.risk_acknowledged is False
    stored = parse_guardrails(await _stored(app_session, o), strict=False)
    assert [r.risk_acknowledged for r in stored.rules] == [False]


async def test_only_an_editor_may_accept_or_decline(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        with pytest.raises(NotEligible):
            await accept_suggestion(
                db,
                suggestion_id=row.id,
                agent=await _agent(db, o),
                member_id=o.approver,
                token_role="member",
                may_publish=True,
            )
        with pytest.raises(NotEligible):
            await decline_suggestion(
                db,
                suggestion_id=row.id,
                agent=await _agent(db, o),
                member_id=o.approver,
                token_role="member",
            )
    assert await _stored(app_session, o) == rule_set()
    assert (await _open_one(app_session, o)).id == row.id
    assert await _events(app_session, o, AUDIT_ACCEPTED) == []
    assert await _events(app_session, o, AUDIT_DECLINED) == []


async def test_a_stale_suggestion_is_refused_and_superseded(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    # A publish whose hook missed the row: it is still open on the old marker.
    await _miss_publish_hook(monkeypatch)
    async with app_session(o.tenant) as db:
        agent = await _agent(db, o)
        agent.guardrails = rule_set(_WIDE)
        await db.flush()
        await publish_version(db, agent, origin="system")
    assert (await _open_one(app_session, o)).id == row.id

    assert await _refused(app_session, o, row) == "stale"

    [gone] = await _suggestions(app_session, o)
    assert gone.state == "superseded"
    assert await _stored(app_session, o) == rule_set(_WIDE)
    [audit] = await _events(app_session, o, rule_suggestions.AUDIT_SUPERSEDED)
    assert audit.reason == "rules_changed"


async def test_a_suggestion_learned_on_another_system_is_stale(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    """The system was renamed and another got its name: the rule would allow
    on the new one what was approved on the old."""
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        old = await db.get(m.McpConnection, o.connection.id)
        assert old is not None
        old.name = "old mail"
        db.add(
            m.McpConnection(
                tenant_id=o.tenant,
                name="email",
                server_url="",
                transport="stdio",
                config=dict(old.config),
                scopes=dict(old.scopes),
            )
        )

    assert await _refused(app_session, o, row) == "stale"
    assert [s.state for s in await _suggestions(app_session, o)] == ["superseded"]
    assert await _stored(app_session, o) == rule_set()


@pytest.mark.parametrize("cards", [None, [], ["no id"], [str(uuid.uuid4())]])
async def test_a_suggestion_nobody_can_tell_the_system_of_is_stale(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, cards: list[str] | None
) -> None:
    """From before its decisions were kept with it (None), with an id that is
    none, or of a card that is gone. The next decision brings it back."""
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        stored = await db.get(m.RuleSuggestion, row.id)
        assert stored is not None
        evidence = {k: v for k, v in stored.evidence.items() if k != "approvals"}
        stored.evidence = evidence if cards is None else {**evidence, "approvals": cards}

    assert await _refused(app_session, o, row) == "stale"
    assert [s.state for s in await _suggestions(app_session, o)] == ["superseded"]
    assert await _stored(app_session, o) == rule_set()

    await _approve(app_session, o, _jobs, compared=NO_VALUE)
    again = await _open_one(app_session, o)
    assert again.id != row.id and again.evidence["approved"] == 6
    await _accept(app_session, o, again)
    assert await _stored(app_session, o) != rule_set()


async def test_a_tool_that_now_deletes_makes_the_suggestion_stale(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)

    async def _deletes(*_: Any, **__: Any) -> str:
        return "deletes"

    monkeypatch.setattr(learned_rule, "tool_harm", _deletes)
    assert await _refused(app_session, o, row) == "stale"
    assert [s.state for s in await _suggestions(app_session, o)] == ["superseded"]
    assert await _stored(app_session, o) == rule_set()


async def test_a_tool_that_can_be_tiered_destructive_makes_the_suggestion_stale(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)

    async def _tiers(*_: Any, **__: Any) -> frozenset[str]:
        return frozenset({"write", "destructive"})

    monkeypatch.setattr(learned_rule, "tool_tiers", _tiers)
    assert await _refused(app_session, o, row) == "stale"
    assert await _stored(app_session, o) == rule_set()


async def test_accept_refuses_when_another_rule_now_names_the_action(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    mine = {
        "id": "r-mine",
        "scope": {"connection": "email", "tool": "mail_draft"},
        "state": "approval",
        "accepted": True,
    }
    async with app_session(o.tenant) as db:
        # A draft save: the published marker stays, the working copy moved.
        (await _agent(db, o)).guardrails = rule_set(mine)
    assert await _refused(app_session, o, row) == "rule_exists"
    assert await _stored(app_session, o) == rule_set(mine)
    assert (await _open_one(app_session, o)).id == row.id


async def test_a_raise_whose_target_changed_in_the_draft_is_stale(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o, row = await _raise_suggestion(app_session, _jobs)
    edited = {**_R1, "conditions": [{**_R1["conditions"][0], "value": 700}]}
    async with app_session(o.tenant) as db:
        (await _agent(db, o)).guardrails = rule_set(edited)
    assert await _refused(app_session, o, row) == "stale"
    assert await _stored(app_session, o) == rule_set(edited)


async def test_a_raise_whose_target_is_no_longer_accepted_is_stale(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o, row = await _raise_suggestion(app_session, _jobs)
    unaccepted = {**_R1, "accepted": False}
    async with app_session(o.tenant) as db:
        (await _agent(db, o)).guardrails = rule_set(unaccepted)
    assert await _refused(app_session, o, row) == "stale"
    assert await _stored(app_session, o) == rule_set(unaccepted)


async def test_accept_refuses_an_admin_locked_target(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    o, row = await _raise_suggestion(app_session, _jobs)
    # The admin closed the frame meanwhile and the bound became theirs.
    monkeypatch.setattr(learned_rule, "admin_rule_ids", lambda *_: frozenset({"r1"}))
    async with app_session(o.tenant) as db:
        with pytest.raises(RuleRefused) as info:
            await accept_suggestion(
                db,
                suggestion_id=row.id,
                agent=await _agent(db, o),
                member_id=o.editor,
                token_role="org_admin",
            )
    assert info.value.code == "admin_rule_locked"
    assert await _stored(app_session, o) == rule_set(_R1)


async def test_accept_runs_the_save_checks(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        agent = await _agent(db, o)
        agent.narrowing = {
            "tools": {"email": {**agent.narrowing["tools"]["email"], "enabled": False}}
        }
    async with app_session(o.tenant) as db:
        with pytest.raises(RuleRefused) as info:
            await accept_suggestion(
                db,
                suggestion_id=row.id,
                agent=await _agent(db, o),
                member_id=o.editor,
                token_role="org_admin",
            )
    assert info.value.code == "unknown_connection"
    assert await _stored(app_session, o) == rule_set()
    assert (await _open_one(app_session, o)).id == row.id


@pytest.mark.parametrize(
    ("guardrails", "code"),
    [
        ({}, "not_converted"),
        (rule_set({"id": "bad", "scope": {"connection": "email"}, "state": "maybe"}), "unreadable"),
    ],
)
async def test_a_broken_or_unconverted_set_is_never_rewritten(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    guardrails: dict[str, Any],
    code: str,
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        (await _agent(db, o)).guardrails = guardrails
    assert await _refused(app_session, o, row) == code
    assert await _stored(app_session, o) == guardrails
    assert (await _open_one(app_session, o)).id == row.id


async def test_accepting_breaks_another_persons_confirmation_when_it_loosens(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    from oc8.connections.access import binding_fingerprint
    from oc8.connections.confirmation import confirmation_holds, split_fingerprint

    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        agent = await _agent(db, o)
        digest = await binding_fingerprint(db, agent, "email", version_id=agent.current_version_id)
        split = await split_fingerprint(
            db, agent, "email", version_id=agent.current_version_id, held_back=True
        )
        accepted = await accept_suggestion(
            db,
            suggestion_id=row.id,
            agent=agent,
            member_id=o.editor,
            token_role="org_admin",
            may_publish=True,
        )
        assert await rule_published(db, agent.id, accepted.rule)
        await db.refresh(agent)
        assert not await confirmation_holds(
            db,
            agent,
            "email",
            version_id=agent.current_version_id,
            digest=digest,
            split=split.to_json(),
        )


async def test_approving_a_card_never_creates_a_rule(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    async with app_session(o.tenant) as db:
        version = (await _agent(db, o)).current_version_id
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    assert await _stored(app_session, o) == rule_set()
    async with app_session(o.tenant) as db:
        assert (await _agent(db, o)).current_version_id == version
    [only] = await _suggestions(app_session, o)
    assert only.state == "open"
    assert await _events(app_session, o, AUDIT_ACCEPTED) == []


async def test_learning_off_refuses_accept(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        (await _agent(db, o)).learn_from_outcomes = False
    assert await _refused(app_session, o, row) == "learning_off"
    # Hidden while off, not superseded: switching back on restores it.
    assert (await _open_one(app_session, o)).id == row.id
    assert await _stored(app_session, o) == rule_set()


async def _decline_code(app_session: AppSessionFactory, o: Office, suggestion_id: uuid.UUID) -> str:
    async with app_session(o.tenant) as db:
        with pytest.raises(SuggestionRefused) as info:
            await decline_suggestion(
                db,
                suggestion_id=suggestion_id,
                agent=await _agent(db, o),
                member_id=o.editor,
                token_role="org_admin",
            )
    return info.value.code


async def test_learning_off_refuses_decline_after_the_row_checks(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    """As accept: the row's own checks first (`not_open` for an unknown id),
    then the learning switch; the row stays open."""
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        (await _agent(db, o)).learn_from_outcomes = False
    assert await _decline_code(app_session, o, row.id) == "learning_off"
    assert await _decline_code(app_session, o, uuid.uuid4()) == "not_open"
    async with app_session(o.tenant) as db:
        with pytest.raises(SuggestionRefused) as info:
            await accept_suggestion(
                db,
                suggestion_id=uuid.uuid4(),
                agent=await _agent(db, o),
                member_id=o.editor,
                token_role="org_admin",
            )
    assert info.value.code == "not_open"
    assert (await _open_one(app_session, o)).id == row.id
    assert await _events(app_session, o, AUDIT_DECLINED) == []


async def test_another_agents_suggestion_is_not_locked(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    """`_decidable` locks only a row of the agent it decides for: a foreign
    id answers `not_open` and leaves that row free for its own agent."""
    o = await _office(app_session)
    async with app_session(o.tenant) as db:
        other = m.Agent(
            tenant_id=o.tenant,
            department_id=o.dept,
            name="Otto",
            definition={"oc8_agent": 1},
            guardrails=rule_set(),
        )
        db.add(other)
        await db.flush()
        foreign = m.RuleSuggestion(
            tenant_id=o.tenant,
            agent_id=other.id,
            connection="email",
            tool="mail_draft",
            tier="write",
            pattern="always",
            proposal={"change": "new_rule", "field": None, "target": None},
            evidence={"approved": 5, "rejected": 0, "approvers": {}},
            marker="m",
        )
        db.add(foreign)
        await db.flush()
        foreign_id = foreign.id
    async with app_session(o.tenant) as db:
        with pytest.raises(SuggestionRefused) as info:
            await decline_suggestion(
                db,
                suggestion_id=foreign_id,
                agent=await _agent(db, o),
                member_id=o.editor,
                token_role="org_admin",
            )
        assert info.value.code == "not_open"
        # Still inside the refused decline's transaction.
        async with app_session(o.tenant) as other_db:
            locked = (
                await other_db.execute(
                    select(m.RuleSuggestion.id)
                    .where(m.RuleSuggestion.id == foreign_id)
                    .with_for_update(nowait=True)
                )
            ).scalar_one()
            assert locked == foreign_id


# -- decline --------------------------------------------------------------------------


async def test_decline_stores_the_pattern_and_audits(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        declined = await decline_suggestion(
            db,
            suggestion_id=row.id,
            agent=await _agent(db, o),
            member_id=o.editor,
            token_role="org_admin",
        )
        assert declined.state == "declined"
    [done] = await _suggestions(app_session, o)
    assert (done.state, done.pattern, done.bound) == ("declined", "up_to", Decimal("1900"))
    assert done.decided_by == o.editor and done.decided_at is not None
    assert await _stored(app_session, o) == rule_set()
    [audit] = await _events(app_session, o, AUDIT_DECLINED)
    assert audit.actor_id == o.editor
    assert audit.resource["pattern"] == "up_to"
    assert "bound" not in audit.resource and "1900" not in str(audit.resource)
    assert audit.resource["shown"] == {"approved": 3, "rejected": 0}
    # Not offered again on the same evidence.
    await _approve(app_session, o, _jobs, 2)
    assert [s.state for s in await _suggestions(app_session, o)] == ["declined"]


async def test_a_decided_suggestion_cannot_be_decided_again(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    await _accept(app_session, o, row)
    assert await _refused(app_session, o, row) == "not_open"
    async with app_session(o.tenant) as db:
        with pytest.raises(SuggestionRefused) as info:
            await decline_suggestion(
                db,
                suggestion_id=row.id,
                agent=await _agent(db, o),
                member_id=o.editor,
                token_role="org_admin",
            )
    assert info.value.code == "not_open"
    assert len(await _events(app_session, o, AUDIT_ACCEPTED)) == 1
    assert await _events(app_session, o, AUDIT_DECLINED) == []


# -- fix round 1 ----------------------------------------------------------------------


async def _try_accept(
    app_session: AppSessionFactory,
    o: Office,
    row: m.RuleSuggestion,
    *,
    delay: float = 0.0,
    **kwargs: Any,
) -> tuple[str, Any]:
    """An accept in a session of its own that holds its locks a moment."""
    await asyncio.sleep(delay)
    try:
        async with app_session(o.tenant) as db:
            done = await accept_suggestion(
                db,
                suggestion_id=row.id,
                agent=await _agent(db, o),
                member_id=o.editor,
                token_role="org_admin",
                **kwargs,
            )
            await asyncio.sleep(0.3)
            return ("accepted", done.published)
    except SuggestionRefused as exc:
        return ("refused", exc.code)
    except Exception as exc:  # the deadlock this pins
        return ("error", f"{type(exc).__name__}: {exc}")


async def test_an_accept_waits_for_a_publish_that_holds_the_agent(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    """A publish (as the card rule's) holds the agent row and supersedes the
    open suggestion in `after_publish`; the accept waits for the agent first,
    so the two serialize instead of deadlocking."""
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)

    async def _publisher() -> tuple[str, Any]:
        try:
            async with app_session(o.tenant) as db:
                agent = (
                    await db.execute(
                        select(m.Agent)
                        .where(m.Agent.id == o.agent.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one()
                agent.guardrails = rule_set(_WIDE)
                await db.flush()
                await asyncio.sleep(0.4)
                await publish_version(db, agent, origin="person")
                return ("published", None)
        except Exception as exc:
            return ("error", f"{type(exc).__name__}: {exc}")

    published, accepted = await asyncio.gather(
        _publisher(), _try_accept(app_session, o, row, delay=0.1, may_publish=True)
    )
    assert published == ("published", None)
    # The publish superseded the row before the accept could read it.
    assert accepted == ("refused", "not_open")
    assert [s.state for s in await _suggestions(app_session, o)] == ["superseded"]
    assert await _stored(app_session, o) == rule_set(_WIDE)


async def test_two_accepts_on_sibling_tiers_serialize(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write accept's publish supersedes the outward suggestion on the
    same tool, which the other accept is deciding: one goes through, the
    other finds its row decided."""
    warm_listing(monkeypatch, "mail_draft")
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE, tier="outward")
    rows = {s.tier: s for s in await _suggestions(app_session, o) if s.state == "open"}
    assert set(rows) == {"write", "outward"}

    results = await asyncio.gather(
        _try_accept(app_session, o, rows["write"], may_publish=True),
        _try_accept(
            app_session,
            o,
            rows["outward"],
            delay=0.05,
            may_publish=True,
            outward_acknowledged=True,
        ),
    )
    assert not [r for r in results if r[0] == "error"], results
    assert sorted(results) == [("accepted", True), ("refused", "not_open")]
    states = sorted(s.state for s in await _suggestions(app_session, o))
    assert states == ["accepted", "superseded"]


async def test_grenze_aendern_to_the_old_bound_is_refused(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o, row = await _raise_suggestion(app_session, _jobs)
    async with app_session(o.tenant) as db:
        with pytest.raises(SuggestionRefused) as info:
            await accept_suggestion(
                db,
                suggestion_id=row.id,
                agent=await _agent(db, o),
                member_id=o.editor,
                token_role="org_admin",
                may_publish=True,
                bound=Decimal("500.0"),
            )
    assert info.value.code == "bound_invalid"
    assert info.value.detail == "that is already the bound"
    assert (await _open_one(app_session, o)).id == row.id
    assert await _stored(app_session, o) == rule_set(_R1)
    assert await _events(app_session, o, AUDIT_ACCEPTED) == []


async def test_a_lowered_bound_is_audited_as_a_change(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o, row = await _raise_suggestion(app_session, _jobs)
    accepted = await _accept(app_session, o, row, bound=Decimal(100))
    assert accepted.rule.conditions[0].value == 100
    assert accepted.bound_change == (Decimal(500), Decimal(100))
    [audit] = await _events(app_session, o, AUDIT_ACCEPTED)
    assert audit.resource["change"] == "change_bound"
    assert audit.resource["bound"] == {"suggested": "1900", "before": "500", "after": "100"}


async def test_raising_a_migrated_bound_makes_it_the_persons(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    """No write produces a changed rule with a reserved origin other than
    `learned`: a raised migrated rule becomes `user`, as a hand edit does."""
    o = await _office(app_session, rule_set({**_R1, "origin": "migrated"}))
    await _approve(app_session, o, _jobs, 3, source="condition", rule_id="r1")
    row = await _open_one(app_session, o)
    assert row.proposal["change"] == "raise_bound"
    accepted = await _accept(app_session, o, row, may_publish=True)
    assert accepted.rule.id == "r1" and accepted.rule.origin == "user"
    [stored] = parse_guardrails(await _stored(app_session, o), strict=False).rules
    assert stored.origin == "user" and stored.conditions[0].value == 1900


async def test_a_bound_with_more_than_28_integer_digits_is_refused(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    row = await _open_one(app_session, o)
    assert await _refused(app_session, o, row, bound=Decimal("1E+28")) == "bound_invalid"
    assert await _stored(app_session, o) == rule_set()
    largest = Decimal("9" * 28)
    accepted = await _accept(app_session, o, row, bound=largest)
    assert accepted.rule.conditions[0].value == int("9" * 28)
    [audit] = await _events(app_session, o, AUDIT_ACCEPTED)
    assert audit.resource["bound"]["after"] == "9" * 28


def test_plain_formats_any_bound() -> None:
    plain = learned_rule._plain
    assert plain(Decimal("1E+30")) == "1" + "0" * 30
    assert plain(Decimal("1.9E+3")) == "1900"
    assert plain(Decimal("5000.00")) == "5000"
    assert plain(Decimal("12.50")) == "12.5"


async def test_a_kindless_raise_whose_tool_turned_mixed_is_stale(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    listing = [SimpleNamespace(name="mail_draft", parameters={}, annotations=None)]
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: listing)
    kindless = {**_R1, "scope": {"connection": "email", "tool": "mail_draft"}}
    o = await _office(app_session, rule_set(kindless))
    await _approve(app_session, o, _jobs, 3, source="condition", rule_id="r1")
    row = await _open_one(app_session, o)
    assert row.proposal["change"] == "raise_bound"

    async def _mixed(*_: Any, **__: Any) -> frozenset[str]:
        return frozenset({"write", "outward"})

    # Raising it now would loosen the tool's outward calls too.
    monkeypatch.setattr(learned_rule, "tool_tiers", _mixed)
    assert await _refused(app_session, o, row) == "stale"
    assert [s.state for s in await _suggestions(app_session, o)] == ["superseded"]
    assert await _stored(app_session, o) == rule_set(kindless)


async def test_an_own_action_whose_tool_changed_tier_is_stale(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    o = await _office(app_session)
    await _approve(
        app_session, o, _jobs, 5, compared=NO_VALUE, source="own_action", own_actions=["oa_1"]
    )
    row = await _open_one(app_session, o)
    assert (row.own_action, row.tier) == ("oa_1", "write")

    async def _outward(*_: Any, **__: Any) -> str:
        return "outward"

    monkeypatch.setattr(rule_suggestions, "catalog_tier", _outward)
    assert await _refused(app_session, o, row) == "stale"
    assert [s.state for s in await _suggestions(app_session, o)] == ["superseded"]
    assert await _stored(app_session, o) == rule_set()


async def test_a_declined_up_to_comes_back_only_at_twice_the_bound(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        await decline_suggestion(
            db,
            suggestion_id=row.id,
            agent=await _agent(db, o),
            member_id=o.editor,
            token_role="org_admin",
        )
    value = {"source": "capa", "key": "value_eur"}
    await _approve(app_session, o, _jobs, compared={"field": value, "value": 3000.0})
    assert [s.state for s in await _suggestions(app_session, o)] == ["declined"]
    await _approve(app_session, o, _jobs, compared={"field": value, "value": 3800.0})
    again = await _open_one(app_session, o)
    assert again.bound == Decimal("3800")


# -- final fix wave --------------------------------------------------------------


async def _open_outward(
    app_session: AppSessionFactory, jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> tuple[Office, m.RuleSuggestion]:
    warm_listing(monkeypatch, "mail_send")
    o = await _office(app_session)
    await _approve(app_session, o, jobs, 5, tool="mail_send", tier="outward", compared=NO_VALUE)
    row = await _open_one(app_session, o)
    assert row.tier == "outward"
    return o, row


async def test_an_outward_suggestion_with_a_cold_listing_is_stale(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing went cold (a restart): the tool's `destructiveHint` is
    unknown, and outward hides it, so the accept fails closed."""
    o, row = await _open_outward(app_session, _jobs, monkeypatch)
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: None)
    assert await _refused(app_session, o, row, outward_acknowledged=True) == "stale"
    assert [s.state for s in await _suggestions(app_session, o)] == ["superseded"]
    assert await _stored(app_session, o) == rule_set()


async def test_an_outward_suggestion_whose_tool_now_hints_destructive_is_stale(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Warm, the listing shows the `destructiveHint` (`tool_harm`)."""
    o, row = await _open_outward(app_session, _jobs, monkeypatch)
    warm_listing(monkeypatch, "mail_send", annotations={"destructiveHint": True})
    seen: list[str] = []
    from oc8.guardrails.catalog import tool_harm as real

    async def _spy(*args: Any, **kwargs: Any) -> str:
        seen.append(await real(*args, **kwargs))
        return seen[-1]

    monkeypatch.setattr(learned_rule, "tool_harm", _spy)
    assert await _refused(app_session, o, row, outward_acknowledged=True) == "stale"
    assert seen == ["deletes"]
    assert await _stored(app_session, o) == rule_set()


# -- pattern 3: a domains suggestion -------------------------------------------------

#: What the capa declares for `mail_send` (`rule_fixtures.mail_capa`).
_DECLARED: dict[str, tuple[str, ...]] = {"mail_send": ("to", "cc", "bcc")}


async def _open_domains(
    app_session: AppSessionFactory,
    jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tool: str = "mail_draft",
    tier: str = "write",
    irreversible: bool = False,
) -> tuple[Office, m.RuleSuggestion]:
    """A domains suggestion for kunde.de and partner.de: on `mail_draft`
    (write), or on `mail_send` (outward), sending irreversibly if told."""
    warm_listing(monkeypatch, tool)
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    if irreversible:
        await configure(app_session, o, irreversible_tools=[tool])
    await _approve(
        app_session, o, jobs, 5, tool=tool, tier=tier, **to_domains("kunde.de", "partner.de")
    )
    row = await _open_one(app_session, o)
    assert row.pattern == "domains"
    assert row.proposal["domains"] == ["kunde.de", "partner.de"]
    assert row.proposal["irreversible_send"] is irreversible
    return o, row


async def test_accepting_a_domains_suggestion_writes_the_learned_rule(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    accepted = await _accept(app_session, o, row, may_publish=True)
    rule = accepted.rule
    assert rule.id == learned_rule_id(rule_suggestions.suggestion_key(row))
    assert rule.state is None and rule.origin == "learned" and rule.accepted
    [cond] = rule.conditions
    assert (cond.field.source, cond.op, cond.then) == ("recipients", "all_in_domains", "auto")
    assert cond.value == ["kunde.de", "partner.de"]
    assert rule.scope.kind == "write"
    assert accepted.published is True and accepted.bound_change is None
    assert rule.risk_acknowledged is False
    [done] = await _suggestions(app_session, o)
    assert (done.state, done.published) == ("accepted", True)
    assert done.proposal["removed"] == []


async def test_an_outward_domains_accept_needs_the_tick(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch, tool="mail_send", tier="outward")
    assert await _refused(app_session, o, row) == "outward_not_acknowledged"
    accepted = await _accept(app_session, o, row, outward_acknowledged=True)
    assert accepted.rule.scope.kind == "outward"
    assert accepted.rule.risk_acknowledged is False


async def test_an_irreversible_send_accept_needs_the_stronger_acknowledgement(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(
        app_session, _jobs, monkeypatch, tool="mail_send", tier="outward", irreversible=True
    )
    for kwargs in ({}, {"outward_acknowledged": True}):
        assert await _refused(app_session, o, row, **kwargs) == "irreversible_not_acknowledged"
    assert await _stored(app_session, o) == rule_set()
    assert (await _open_one(app_session, o)).id == row.id


async def test_an_irreversible_send_accept_stores_risk_acknowledged(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(
        app_session, _jobs, monkeypatch, tool="mail_send", tier="outward", irreversible=True
    )
    # The stronger acknowledgement replaces the outward tick.
    accepted = await _accept(app_session, o, row, may_publish=True, irreversible_acknowledged=True)
    assert accepted.rule.risk_acknowledged is True
    assert accepted.published is True
    stored = parse_guardrails(await _stored(app_session, o), strict=False)
    assert [r.risk_acknowledged for r in stored.rules] == [True]


async def _decide_send(
    app_session: AppSessionFactory, o: Office, arguments: dict[str, Any], tier: str = "outward"
) -> Any:
    """The B gate on `mail_send` under the agent's stored rules, each checked."""
    from oc8.agent.harness.stages.b_authorize import _rules_decision
    from oc8.guardrails.model import GuardrailRule, RuleStatus
    from oc8.guardrails.runtime import context_from
    from oc8.modelrouter import ToolCall

    async with app_session(o.tenant) as db:
        agent = await _agent(db, o)
        payload = {
            "guardrails": dict(agent.guardrails or {}),
            "narrowing": dict(agent.narrowing or {}),
            "definition": {},
        }
    statuses = {
        r["id"]: RuleStatus(
            rule_hash=rule_hash(GuardrailRule.model_validate(r)), check="checkable", detail={}
        )
        for r in payload["guardrails"]["rules"]
    }
    ctx = context_from(payload=payload, frame={}, statuses=statuses, agent_threshold_eur=None)
    return _rules_decision(
        ToolCall(id="c1", name="mail_send", arguments=arguments),
        guardrails=ctx,
        connection_key="email",
        tier=cast(Any, tier),
        right="modify",
        input_schema={"type": "object", "properties": {"to": {"type": "string"}}},
        skill_thresholds=(),
        value_spec=None,
        guardrail_attribute_specs=(),
        recipient_fields=_DECLARED,
    )


async def _accepted_irreversible(
    app_session: AppSessionFactory, jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> Office:
    o, row = await _open_domains(
        app_session, jobs, monkeypatch, tool="mail_send", tier="outward", irreversible=True
    )
    await _accept(app_session, o, row, may_publish=True, irreversible_acknowledged=True)
    return o


async def test_the_accepted_irreversible_send_rule_runs_inside_its_domains(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.authz.pdp import Effect

    o = await _accepted_irreversible(app_session, _jobs, monkeypatch)
    # The call is tiered outward: outward ranks above irreversible
    # (`classify_tier`), so the kind "outward" scope applies (ruling P2).
    d = await _decide_send(app_session, o, {"to": "a@partner.de"})
    assert d.effect is Effect.ALLOW
    # A call the `outward_skip_spec` skips is tiered irreversible: the kind
    # "outward" scope does not apply, so the exception widens nothing beyond
    # sending.
    d = await _decide_send(app_session, o, {"to": "a@partner.de"}, tier="irreversible")
    assert d.effect is Effect.REQUIRE_APPROVAL


async def test_the_accepted_irreversible_send_rule_holds_other_recipients(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.authz.pdp import Effect

    o = await _accepted_irreversible(app_session, _jobs, monkeypatch)
    for args in ({"to": "a@evil.de"}, {"to": "a@partner.de", "cc": "b@evil.de"}):
        assert (await _decide_send(app_session, o, args)).effect is Effect.REQUIRE_APPROVAL, args


async def test_an_irreversible_send_row_turned_deleting_is_stale(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(
        app_session, _jobs, monkeypatch, tool="mail_send", tier="outward", irreversible=True
    )
    await configure(app_session, o, destructive_tools=["mail_delete", "mail_send"])
    assert await _refused(app_session, o, row, irreversible_acknowledged=True) == "stale"
    [gone] = await _suggestions(app_session, o)
    assert gone.state == "superseded"
    assert await _stored(app_session, o) == rule_set()


async def test_a_domains_row_whose_tool_no_longer_sends_irreversibly_is_stale(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored class is the one the person was shown: a changed class
    supersedes the row, in either direction."""
    o, row = await _open_domains(
        app_session, _jobs, monkeypatch, tool="mail_send", tier="outward", irreversible=True
    )
    await configure(app_session, o, irreversible_tools=None)
    assert await _refused(app_session, o, row, outward_acknowledged=True) == "stale"
    o, row = await _open_domains(app_session, _jobs, monkeypatch, tool="mail_send", tier="outward")
    await configure(app_session, o, irreversible_tools=["mail_send"])
    assert await _refused(app_session, o, row, irreversible_acknowledged=True) == "stale"


async def test_domains_change_may_only_remove(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    for domains in (["evil.de"], [], ["partner.de", "evil.de"], ["not a domain"], [None]):
        assert await _refused(app_session, o, row, domains=domains) == "domains_invalid", domains
    assert await _stored(app_session, o) == rule_set()
    assert (await _open_one(app_session, o)).id == row.id


async def test_domains_change_keeps_the_rest(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    accepted = await _accept(app_session, o, row, may_publish=True, domains=["@Partner.de"])
    assert accepted.rule.conditions[0].value == ["partner.de"]
    [done] = await _suggestions(app_session, o)
    assert done.state == "accepted"
    assert done.proposal["removed"] == ["kunde.de"]
    assert done.proposal["domains"] == ["kunde.de", "partner.de"]


async def test_removed_domains_are_never_proposed_again(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    await _accept(app_session, o, row, may_publish=True, domains=["partner.de"])
    async with app_session(o.tenant) as db:
        # The runs are pinned to the version the accept published.
        o.agent = await _agent(db, o)
    await _approve(app_session, o, _jobs, 5, **to_domains("kunde.de"))
    later = [s for s in await _suggestions(app_session, o) if s.id != row.id]
    assert [s for s in later if "kunde.de" in (s.proposal.get("domains") or [])] == []
    # The count itself works: a new domain is still proposed, with the
    # accepted one kept (the union), and never the removed one.
    await _approve(app_session, o, _jobs, 5, **to_domains("neu.de"))
    again = await _open_one(app_session, o)
    assert again.proposal["domains"] == ["neu.de", "partner.de"]


async def test_an_accept_that_changes_nothing_is_refused(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    await _accept(app_session, o, row, may_publish=True, domains=["partner.de"])
    async with app_session(o.tenant) as db:
        o.agent = await _agent(db, o)
    await _approve(app_session, o, _jobs, 5, **to_domains("neu.de"))
    union = await _open_one(app_session, o)
    stored = await _stored(app_session, o)
    # Removing the only new domain keeps exactly the published rule.
    assert await _refused(app_session, o, union, domains=["partner.de"]) == "domains_invalid"
    assert await _stored(app_session, o) == stored
    assert (await _open_one(app_session, o)).id == union.id


async def test_a_bound_on_a_domains_row_is_not_allowed(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    assert await _refused(app_session, o, row, bound=Decimal(5)) == "bound_not_allowed"


async def test_domains_on_an_up_to_row_are_not_allowed(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    row = await _open_one(app_session, o)
    assert row.pattern == "up_to"
    assert await _refused(app_session, o, row, domains=["kunde.de"]) == "domains_not_allowed"


async def test_accept_refuses_a_domains_row_over_another_learned_pattern(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    key = rule_suggestions.suggestion_key(row)
    up_to = Proposal(
        "up_to",
        Decimal(1900),
        {"source": "capa", "key": "value_eur"},
        None,
        Evidence(5, 0, None, None, {}),
    )
    rule = learned_rule.learned_rule(key, up_to).model_dump(mode="json", exclude_defaults=True)
    # In the working copy only: the published marker (the row's) is unchanged.
    async with app_session(o.tenant) as db:
        agent = await _agent(db, o)
        agent.guardrails = rule_set(rule)
    assert await _refused(app_session, o, row) == "rule_exists"
    assert (await _open_one(app_session, o)).id == row.id


async def test_the_accept_audit_names_domains_only(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    await _accept(app_session, o, row, domains=["partner.de"])
    [audit] = await _events(app_session, o, AUDIT_ACCEPTED)
    assert audit.resource["domains"] == {
        "suggested": ["kunde.de", "partner.de"],
        "after": ["partner.de"],
    }
    assert audit.resource["bound"] == {"suggested": None, "before": None, "after": None}
    assert not re.search(r"[^\s\"'@]@", json.dumps(audit.resource))


async def test_a_person_who_may_only_approve_cannot_accept_domains(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    async with app_session(o.tenant) as db:
        with pytest.raises(NotEligible):
            await accept_suggestion(
                db,
                suggestion_id=row.id,
                agent=await _agent(db, o),
                member_id=o.approver,
                token_role="member",
                domains=["partner.de"],
            )
    assert await _stored(app_session, o) == rule_set()
    assert (await _open_one(app_session, o)).id == row.id


def test_the_irreversible_acknowledgement_copy() -> None:
    assert learned_rule.IRREVERSIBLE_ACKNOWLEDGEMENT == {
        "de": "Der Agent schickt E-Mails an diese Domains dann ohne Rückfrage — das kann nicht "
        "zurückgeholt werden.",
        "en": "The agent will then send mail to these domains without asking — this can't be "
        "undone.",
    }
