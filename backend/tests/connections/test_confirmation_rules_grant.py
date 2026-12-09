"""An agent's rules count in a person's confirmation as a part that may
only tighten: anyone else loosening them breaks it, tightening keeps it
(`guardrails.tightening`, `connections.confirmation`)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.connections.access import binding_fingerprint
from oc8.connections.confirmation import confirmation_holds, split_fingerprint
from oc8.guardrails.model import GuardrailRule, GuardrailSet, RuleStatus, rule_hash
from oc8.guardrails.tightening import rules_loosenings, snapshot
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

MAIL = {"enabled": True, "read": True, "modify": True}

THRESHOLD = {
    "id": "amount",
    "scope": {"connection": "mail"},
    "state": None,
    "conditions": [
        {
            "field": {"source": "capa", "key": "value_eur"},
            "type": "number",
            "op": "gt",
            "value": 500,
            "then": "approval",
        }
    ],
    "accepted": True,
}


def _rule(rule_id: str, scope: dict[str, Any], state: Any, **kw: Any) -> dict[str, Any]:
    return {"id": rule_id, "scope": scope, "state": state, "accepted": True, **kw}


def _set(*rules: dict[str, Any], basic: str = "ausgewogen") -> dict[str, Any]:
    return {"schema_version": 1, "basic": basic, "rules": list(rules)}


def _part(raw: dict[str, Any], in_effect: tuple[str, ...] | None = None) -> dict[str, Any]:
    gs = GuardrailSet.model_validate(raw)
    ids = {r.id for r in gs.rules} if in_effect is None else set(in_effect)
    statuses = {r.id: RuleStatus(rule_hash(r), "checkable", {}) for r in gs.rules if r.id in ids}
    return snapshot(gs, statuses)


# -- the pure check ------------------------------------------------------------------


def test_unchanged_rules_hold() -> None:
    part = _part(_set(THRESHOLD, _rule("s", {"connection": "mail", "tool": "send"}, "approval")))
    assert rules_loosenings(part, part) == []


@pytest.mark.parametrize(
    "tighter",
    [
        _set(THRESHOLD, basic="vorsichtig"),
        _set(THRESHOLD, _rule("n", {"connection": "mail"}, "never")),
        _set(THRESHOLD, _rule("a", {"connection": "mail", "tool": "send"}, "approval")),
        _set(
            THRESHOLD,
            _rule("lim", {"connection": "mail"}, None, limit={"max": 3, "per": "day"}),
        ),
    ],
)
def test_tightening_holds(tighter: dict[str, Any]) -> None:
    assert rules_loosenings(_part(_set(THRESHOLD)), _part(tighter)) == []


@pytest.mark.parametrize(
    "looser",
    [
        _set(THRESHOLD, basic="selbststaendig"),
        _set(),  # the threshold dropped
        _set({**THRESHOLD, "conditions": [{**THRESHOLD["conditions"][0], "value": 900}]}),
        _set(THRESHOLD, _rule("go", {"connection": "mail", "tool": "send"}, "auto")),
        _set(
            THRESHOLD,
            _rule(
                "small",
                {"connection": "mail"},
                "approval",
                conditions=[{**THRESHOLD["conditions"][0], "op": "lt", "then": "auto"}],
            ),
        ),
    ],
)
def test_loosening_breaks(looser: dict[str, Any]) -> None:
    assert "rules:mail" in rules_loosenings(_part(_set(THRESHOLD)), _part(looser))


def test_status_is_not_part_of_the_grant() -> None:
    """Ruling I2: only content counts. A rule's check status (pending,
    checkable) moving does not change the grant; every accepted rule is
    judged as in effect."""
    rules = _set(THRESHOLD, _rule("go", {"connection": "mail", "tool": "send"}, "approval"))
    assert _part(rules, in_effect=()) == _part(rules)
    assert rules_loosenings(_part(rules, in_effect=()), _part(rules)) == []


def test_accepting_a_loosening_rule_counts_as_looser() -> None:
    small = _rule(
        "small",
        {"connection": "mail"},
        "approval",
        conditions=[{**THRESHOLD["conditions"][0], "op": "lt", "then": "auto"}],
    )
    assert rules_loosenings(_part(_set({**small, "accepted": False})), _part(_set(small))) == [
        "rules:mail"
    ]


def test_dropping_a_condition_of_an_unaccepted_rule_counts_as_looser() -> None:
    """Probe I1: un-accepting a rule must not let an edit of its conditions
    skip the comparison."""
    cond = {
        "field": {"source": "arg", "path": "to"},
        "type": "text",
        "op": "ends_with",
        "value": "@firma.de",
        "then": "never",
    }
    was = _rule("send", {"connection": "mail", "tool": "send"}, "approval", conditions=[cond])
    now = {**was, "conditions": [], "accepted": False}
    assert rules_loosenings(_part(_set(was)), _part(_set(now))) == ["rules:mail"]


def test_an_unreadable_part_counts_as_looser() -> None:
    part = _part(_set(THRESHOLD))
    assert rules_loosenings({}, part) == ["rules"]
    assert rules_loosenings(part, {"set": "?"}) == ["rules"]
    assert rules_loosenings({}, {}) == []


def test_a_rule_without_a_connection_is_judged_for_every_connection() -> None:
    every = _set(_rule("all-change", {"kind": "change"}, "approval"))
    assert rules_loosenings(_part(every), _part(_set())) == ["rules:*"]


# -- the confirmation ------------------------------------------------------------------


async def _agent(app_session: AppSessionFactory, guardrails: dict[str, Any]) -> tuple[Any, ...]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Eng", frame={"tools": {"mail": MAIL}})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="A",
            narrowing={"tools": {"mail": MAIL}},
            guardrails=guardrails,
        )
        db.add(agent)
        await db.flush()
        for rule in GuardrailSet.model_validate(guardrails).rules:
            db.add(
                m.AgentGuardrailRuleStatus(
                    tenant_id=tenant,
                    agent_id=agent.id,
                    rule_id=rule.id,
                    rule_hash=rule_hash(rule),
                    check="checkable",
                )
            )
        await db.flush()
        await publish_version(db, agent, origin="system")
        digest = await binding_fingerprint(db, agent, "mail", version_id=agent.current_version_id)
        split = await split_fingerprint(
            db, agent, "mail", version_id=agent.current_version_id, held_back=True
        )
        return tenant, agent.id, digest, split.to_json()


async def _holds_after(
    app_session: AppSessionFactory, guardrails: dict[str, Any], new: dict[str, Any]
) -> bool:
    tenant, agent_id, digest, split = await _agent(app_session, guardrails)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        if new != guardrails:
            agent.guardrails = new
            old = {r.id for r in GuardrailSet.model_validate(guardrails).rules}
            for rule in GuardrailSet.model_validate(new).rules:
                if rule.id in old:
                    continue
                db.add(
                    m.AgentGuardrailRuleStatus(
                        tenant_id=tenant,
                        agent_id=agent.id,
                        rule_id=rule.id,
                        rule_hash=rule_hash(rule),
                        check="checkable",
                    )
                )
            await db.flush()
            await publish_version(db, agent, origin="person")
        assert split["grant"]["rules"]["set"] == GuardrailSet.model_validate(guardrails).model_dump(
            mode="json", exclude={"broken"}
        )
        return await confirmation_holds(
            db,
            agent,
            "mail",
            version_id=agent.current_version_id,
            digest=digest,
            split=split,
        )


async def test_unchanged_rules_keep_the_confirmation(app_session: AppSessionFactory) -> None:
    assert await _holds_after(app_session, _set(THRESHOLD), _set(THRESHOLD))


async def test_tightened_rules_keep_the_confirmation(app_session: AppSessionFactory) -> None:
    tighter = _set(THRESHOLD, _rule("n", {"connection": "mail", "tool": "send"}, "never"))
    assert await _holds_after(app_session, _set(THRESHOLD), tighter)


async def test_loosened_rules_break_the_confirmation(app_session: AppSessionFactory) -> None:
    assert not await _holds_after(app_session, _set(THRESHOLD), _set(basic="selbststaendig"))


def test_a_grant_rule_model_round_trips() -> None:
    rule = GuardrailRule.model_validate(THRESHOLD)
    part = snapshot(
        GuardrailSet(rules=[rule]), {"amount": RuleStatus(rule_hash(rule), "checkable", {})}
    )
    assert part["in_effect"] == ["amount"]
    unaccepted = GuardrailRule.model_validate({**THRESHOLD, "accepted": False})
    assert snapshot(GuardrailSet(rules=[unaccepted]), {})["in_effect"] == []


def test_a_lower_threshold_is_tighter_a_higher_one_looser() -> None:
    lower = {**THRESHOLD, "conditions": [{**THRESHOLD["conditions"][0], "value": 100}]}
    higher = {**THRESHOLD, "conditions": [{**THRESHOLD["conditions"][0], "value": 900}]}
    assert rules_loosenings(_part(_set(THRESHOLD)), _part(_set(lower))) == []
    assert rules_loosenings(_part(_set(THRESHOLD)), _part(_set(higher))) == ["rules:mail"]


def test_a_connection_the_agent_lost_is_not_judged() -> None:
    gone = _part(_set(THRESHOLD))
    assert rules_loosenings(gone, _part(_set()), connections=["odoo"]) == []
    assert rules_loosenings(gone, _part(_set()), connections=["mail"]) == ["rules:mail"]


@pytest.mark.parametrize("tools", ["unreadable", {"*": {"enabled": True, "unreadable": "[]"}}])
def test_an_unreadable_tools_part_judges_every_connection(tools: Any) -> None:
    from oc8.authz.tightening import grant_loosenings

    confirmed = {"tools": tools, "rules": _part(_set(THRESHOLD))}
    current = {"tools": tools, "rules": _part(_set())}
    assert "rules:mail" in grant_loosenings(confirmed, current)
    # A readable part without the connection: it is gone, nothing to judge.
    gone = {"tools": {"odoo": {"enabled": True}}, "rules": _part(_set())}
    assert "rules:mail" not in grant_loosenings({**confirmed, "tools": gone["tools"]}, gone)


def _states(gs: GuardrailSet, statuses: dict[str, RuleStatus]) -> list[str]:
    from oc8.guardrails.evaluate import static_state

    out = []
    for tool in ("send", "read", "\x00"):
        for tier, right in (
            ("read", "read"),
            ("write", "modify"),
            ("outward", "modify"),
            ("destructive", "modify"),
        ):
            out.append(
                static_state(
                    gs, statuses, connection="mail", tool=tool, tier=tier, right=right
                ).state
            )
    return out


def test_no_status_is_milder_than_every_accepted_rule_in_effect() -> None:
    """Why the grant may ignore status: under any status assignment the
    static state is never milder than with every accepted rule in effect."""
    import itertools
    import random

    from oc8.guardrails.model import STATE_RANK

    rng = random.Random(6)
    scopes = [
        {"connection": "mail"},
        {"connection": "mail", "tool": "send"},
        {"connection": "mail", "kind": "change"},
        {"kind": "outward"},
        {},
    ]
    conds = [None, {**THRESHOLD["conditions"][0], "then": "auto"}, THRESHOLD["conditions"][0]]
    for _ in range(300):
        rules = []
        for i in range(rng.randint(1, 4)):
            cond = rng.choice(conds)
            state = rng.choice(
                ["auto", "approval", "never", None] if cond else ["auto", "approval", "never"]
            )
            raw = _rule(
                f"r{i}",
                rng.choice(scopes),
                state,
                conditions=[cond] if cond else [],
                accepted=rng.random() < 0.8,
            )
            raw["risk_acknowledged"] = rng.random() < 0.3 and "tool" in raw["scope"]
            rules.append(GuardrailRule.model_validate(raw))
        gs = GuardrailSet(
            basic=rng.choice(["vorsichtig", "ausgewogen", "selbststaendig"]), rules=rules
        )
        all_in = {r.id: RuleStatus(rule_hash(r), "checkable", {}) for r in rules if r.accepted}
        reference = _states(gs, all_in)
        for checks in itertools.product(
            ["none", "pending", "checkable", "stale"], repeat=len(rules)
        ):
            statuses = {}
            for rule, check in zip(rules, checks, strict=True):
                if check == "pending":
                    statuses[rule.id] = RuleStatus(rule_hash(rule), "pending", {})
                elif check == "checkable":
                    statuses[rule.id] = RuleStatus(rule_hash(rule), "checkable", {})
                elif check == "stale":
                    statuses[rule.id] = RuleStatus("old", "checkable", {})
            for got, ref in zip(_states(gs, statuses), reference, strict=True):
                assert STATE_RANK[got] >= STATE_RANK[ref], (gs, statuses)


async def test_a_status_flip_keeps_the_confirmation(app_session: AppSessionFactory) -> None:
    """A rule checked after the stamp (pending -> checkable) keeps it."""
    from sqlalchemy import update

    tenant, agent_id, digest, split = await _agent(app_session, _set(THRESHOLD))
    async with app_session(tenant) as db:
        await db.execute(
            update(m.AgentGuardrailRuleStatus)
            .where(m.AgentGuardrailRuleStatus.agent_id == agent_id)
            .values(check="pending")
        )
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        pending = (
            await split_fingerprint(db, agent, "mail", version_id=agent.current_version_id)
        ).to_json()
        assert await confirmation_holds(
            db, agent, "mail", version_id=agent.current_version_id, digest=digest, split=split
        )
        await db.execute(
            update(m.AgentGuardrailRuleStatus)
            .where(m.AgentGuardrailRuleStatus.agent_id == agent_id)
            .values(check="checkable")
        )
        assert await confirmation_holds(
            db, agent, "mail", version_id=agent.current_version_id, digest=digest, split=pending
        )
