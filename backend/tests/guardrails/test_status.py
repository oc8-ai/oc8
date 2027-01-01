"""Rule statuses: the Stage 1 check (`check_rule`), the background refresh
(`refresh_statuses`) and when a rule takes effect."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.versioning import publish_version, version_payload
from oc8.copilot import guardrail_interpret as gi
from oc8.guardrails import status as st
from oc8.guardrails.catalog import ConnectionActions
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.evaluate import evaluate_rules, in_effect
from oc8.guardrails.facts import CallFacts
from oc8.guardrails.legacy import guardrails_json
from oc8.guardrails.model import GuardrailRule, GuardrailSet, parse_guardrails, rule_hash
from oc8.guardrails.runtime import load_guardrail_context
from oc8.guardrails.status import (
    RuleStatus,
    check_rule,
    needs_refresh,
    refresh_statuses,
    upsert_statuses,
)
from oc8.modelrouter.types import CompletionResult, ToolCall, Usage
from tests.conftest import AppSessionFactory
from tests.guardrails.test_instant import _catalog

EUR = {"source": "capa", "key": "value_eur"}
TO = {"source": "arg", "path": "to"}
RW = {"enabled": True, "read": True, "modify": True}


def _rule(**raw: Any) -> GuardrailRule:
    return GuardrailRule.model_validate({"id": "r1", "accepted": True, **raw})


def _cond(
    field: dict[str, Any], op: str, value: Any, then: str, type_: str = "number"
) -> dict[str, Any]:
    return {"field": field, "type": type_, "op": op, "value": value, "then": then}


# -- check_rule ---------------------------------------------------------------------


def test_check_rule_unconditional_is_checkable() -> None:
    found = check_rule(_rule(scope={"connection": "email"}, state="never"), _catalog("mail"))
    assert found.check == "checkable"
    assert found.detail["how"] == "Gilt für jeden Aufruf, ohne Bedingung"
    assert found.rule_hash == rule_hash(_rule(scope={"connection": "email"}, state="never"))


def test_check_rule_says_how_it_checks() -> None:
    rule = _rule(
        scope={"connection": "email", "tool": "mail_send"},
        state="approval",
        conditions=[_cond(TO, "ends_with", "@firma.de", "auto", "text")],
    )
    found = check_rule(rule, _catalog("mail"))
    assert found.check == "checkable"
    assert found.detail["how"] == "Feld 'Empfänger' aus dem Aufruf"
    assert found.detail["how_en"] == "Field 'Empfänger' from the call"


def test_check_rule_field_not_offered_is_uncheckable() -> None:
    # Any field not offered, not every: one offered field does not carry it.
    rule = _rule(
        scope={"connection": "email", "tool": "mail_send"},
        state="approval",
        conditions=[
            _cond(TO, "ends_with", "@firma.de", "auto", "text"),
            _cond({"source": "arg", "path": "bcc"}, "ends_with", "@firma.de", "auto", "text"),
        ],
    )
    found = check_rule(rule, _catalog("mail"))
    assert found.check == "uncheckable"
    assert found.detail["reason"] == "field_not_offered"
    assert found.detail["field"] == {"source": "arg", "path": "bcc"}


@pytest.mark.parametrize(
    ("catalog", "field", "scope"),
    [
        pytest.param("mail", EUR, {"connection": "email"}, id="value-eur-without-value-spec"),
        pytest.param(
            "odoo",
            {"source": "capa", "key": "undeclared"},
            {"connection": "odoo"},
            id="capa-key-undeclared",
        ),
        pytest.param("mail_odoo", EUR, {}, id="every-action-but-email-has-no-amount"),
    ],
)
def test_check_rule_fields_the_scope_does_not_offer(
    catalog: str, field: dict[str, Any], scope: dict[str, Any]
) -> None:
    rule = _rule(scope=scope, state=None, conditions=[_cond(field, "gt", 100, "approval")])
    found = check_rule(rule, _catalog(catalog))
    assert (found.check, found.detail["reason"]) == ("uncheckable", "field_not_offered")


def test_check_rule_an_argument_of_an_unlisted_connection_waits() -> None:
    """The tool listing is per process: where it is missing, an argument
    field is decided by a later refresh, and counts strictly until then."""
    rule = _rule(
        scope={"connection": "odoo", "tool": "create_record"},
        state="approval",
        conditions=[_cond({"source": "arg", "path": "partner"}, "eq", "x", "auto", "text")],
    )
    found = check_rule(rule, _catalog("odoo"))  # schema_known: false
    assert (found.check, found.detail) == ("pending", {"reason": "schema_unknown"})
    # A capa field the connection lacks is not waiting for anything.
    rule2 = rule.model_copy(
        update={
            "conditions": [
                *rule.conditions,
                *_rule(
                    scope={},
                    state=None,
                    conditions=[_cond({"source": "capa", "key": "nope"}, "gt", 1, "never")],
                ).conditions,
            ]
        }
    )
    assert check_rule(rule2, _catalog("odoo")).detail["reason"] == "field_not_offered"
    # Where the listing is known, a missing argument is not offered.
    mail = _rule(
        scope={"connection": "email", "tool": "mail_send"},
        state=None,
        conditions=[_cond({"source": "arg", "path": "partner"}, "eq", "x", "never", "text")],
    )
    assert check_rule(mail, _catalog("mail")).detail["reason"] == "field_not_offered"


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param({"connection": "email", "tool": "mail_sendd"}, id="misspelt-tool"),
        pytest.param({"connection": "e-mail"}, id="unknown-connection"),
        pytest.param(
            {"connection": "e-mail", "tool": "mail_send"}, id="tool-of-unknown-connection"
        ),
    ],
)
def test_a_never_rule_on_something_unknown_is_never_checkable(scope: dict[str, Any]) -> None:
    found = check_rule(_rule(scope=scope, state="never"), _catalog("mail"))
    assert (found.check, found.detail["reason"]) == ("uncheckable", "unknown_tool")


@pytest.mark.parametrize(
    "catalog",
    [
        pytest.param([], id="empty-catalog"),
        pytest.param(
            [ConnectionActions("email", "E-Mail", (), (), False)], id="connection-without-actions"
        ),
    ],
)
@pytest.mark.parametrize(
    "scope",
    [{"connection": "email", "tool": "mail_sendd"}, {"connection": "email"}, {}],
)
def test_an_unknown_catalog_leaves_the_rule_pending(
    catalog: list[ConnectionActions], scope: dict[str, Any]
) -> None:
    found = check_rule(_rule(scope=scope, state="never"), catalog)
    assert found.check == "pending"


def test_check_rule_a_field_of_the_wrong_type_is_not_offered() -> None:
    rule = _rule(
        scope={"connection": "odoo"},
        state=None,
        conditions=[_cond(EUR, "eq", "x", "approval", "text")],
    )
    assert check_rule(rule, _catalog("odoo")).detail["reason"] == "field_not_offered"


def test_check_rule_amount_on_every_action_of_odoo_alone_is_checkable() -> None:
    rule = _rule(scope={}, state=None, conditions=[_cond(EUR, "gt", 100, "approval")])
    assert check_rule(rule, _catalog("odoo")).check == "checkable"


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param({"kind": "outward"}, id="kind"),
        pytest.param({}, id="all"),
        pytest.param({"connection": "email", "kind": "outward"}, id="connection-and-kind"),
    ],
)
def test_check_rule_kind_limit_uncheckable(scope: dict[str, Any]) -> None:
    rule = _rule(scope=scope, state=None, limit={"max": 5, "per": "day"})
    found = check_rule(rule, _catalog("mail"))
    assert (found.check, found.detail["reason"]) == ("uncheckable", "limit_scope_unsupported")


def test_check_rule_connection_limit_is_checkable() -> None:
    rule = _rule(scope={"connection": "email"}, state=None, limit={"max": 5, "per": "hour"})
    found = check_rule(rule, _catalog("mail"))
    assert found.check == "checkable"
    assert found.detail["how"] == "Zählt die Aufrufe pro Stunde"


@pytest.mark.parametrize(
    "rule",
    [
        pytest.param(
            {"scope": {"connection": "email", "tool": "mail_fly"}, "state": "never"}, id="scope"
        ),
        pytest.param(
            {"scope": {"connection": "email", "except_tools": ["mail_fly"]}, "state": "never"},
            id="except-tools",
        ),
        pytest.param(
            {
                "scope": {"connection": "email"},
                "state": None,
                "limit": {"max": 1, "per": "day", "tools": ["mail_fly"]},
            },
            id="limit-tools",
        ),
    ],
)
def test_check_rule_unknown_tool(rule: dict[str, Any]) -> None:
    found = check_rule(_rule(**rule), _catalog("mail"))
    assert (found.check, found.detail["reason"], found.detail["tool"]) == (
        "uncheckable",
        "unknown_tool",
        "mail_fly",
    )


def test_check_rule_an_own_action_rule_without_its_own_action_is_uncheckable() -> None:
    """An own-action rule is checked through its own action
    (`test_own_actions`); one whose own action no version holds cannot be."""
    rule = {"scope": {"connection": "email", "tool": "mail_send", "own_action": "x"}}
    found = check_rule(_rule(**rule, state="never"), _catalog("mail"))
    assert (found.check, found.detail["reason"]) == ("uncheckable", "unknown_own_action")


def test_check_rule_text_only_is_pending() -> None:
    rule = _rule(scope={}, state=None, text="Mach nichts Dummes", accepted=False)
    assert check_rule(rule, _catalog("mail")).check == "pending"


def test_a_text_only_rule_needs_its_text_and_hashes_it() -> None:
    with pytest.raises(ValueError):
        _rule(scope={}, state=None, text="  ")
    a = _rule(scope={}, state=None, text="eins")
    b = _rule(scope={}, state=None, text="zwei")
    assert rule_hash(a) != rule_hash(b)
    # A structured rule's hash still ignores its text.
    c = _rule(scope={}, state="never", text="eins")
    d = _rule(scope={}, state="never", text="zwei")
    assert rule_hash(c) == rule_hash(d)


# -- every recipient ("Empfänger (alle)") ------------------------------------------

RECIPIENTS = {"source": "recipients"}
MAIL_SCOPES = {
    "read": ["mail_read", "mail_search"],
    "modify": ["mail_send", "mail_draft", "mail_move"],
}
#: The capa's declared recipient paths: `mail_draft` and `mail_search` are
#: not declared.
DECLARED = {"mail_send": ("to", "cc", "bcc"), "mail_read": (), "mail_move": ()}


def _mail(
    recipient_fields: dict[str, tuple[str, ...]] | None = DECLARED,
) -> list[ConnectionActions]:
    from oc8.guardrails.catalog import build_connection_actions

    return [
        build_connection_actions(
            "mail",
            label="Mail",
            scopes=MAIL_SCOPES,
            config={"outward_tools": ["mail_send", "mail_draft"]},
            tool_labels={},
            guardrail_attributes=[],
            value_spec=False,
            listing=None,
            capa=recipient_fields is not None,
            recipient_fields=recipient_fields,
        )
    ]


def _domain_rule(
    scope: dict[str, Any], then: str = "auto", state: str | None = None
) -> GuardrailRule:
    cond = _cond(RECIPIENTS, "all_in_domains", ["partner.de"], then, "text")
    return _rule(scope=scope, state=state, conditions=[cond])


def test_a_domain_rule_on_one_tool_is_checkable() -> None:
    found = check_rule(_domain_rule({"connection": "mail", "tool": "mail_send"}), _mail())
    assert found.check == "checkable"
    assert (
        "Jeder Empfänger aus dem Aufruf (An, Cc, Bcc), jede Adresse einzeln"
        in (found.detail["how"])
    )
    assert (
        "Every recipient of the call (to, cc, bcc), each address on its own"
        in (found.detail["how_en"])
    )
    # Which fields are read, and that addresses in the text do not count (R1b).
    assert "gelesen aus: to, cc, bcc." in found.detail["how"]
    assert "read from: to, cc, bcc." in found.detail["how_en"]
    assert "Text oder Betreff" in found.detail["how"]
    assert "body or subject" in found.detail["how_en"]


def test_a_domain_rule_on_a_tool_with_its_kind_is_checkable() -> None:
    """The learned rule's shape: `{connection, tool, kind: tier}`."""
    scope = {"connection": "mail", "tool": "mail_send", "kind": "outward"}
    assert check_rule(_domain_rule(scope), _mail()).check == "checkable"
    # A kind the tool is not: the rule covers no call.
    found = check_rule(_domain_rule({**scope, "kind": "read"}), _mail())
    assert (found.check, found.detail["reason"]) == ("uncheckable", "kind_not_of_tool")


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param({"connection": "mail"}, id="connection"),
        pytest.param({"connection": "mail", "kind": "outward"}, id="kind"),
        pytest.param({}, id="everything"),
        pytest.param(
            {"connection": "mail", "except_tools": ["mail_draft"]},
            id="except",
        ),
    ],
)
@pytest.mark.parametrize("then", ["auto", "approval"])
def test_a_domain_rule_on_a_connection_is_uncheckable(scope: dict[str, Any], then: str) -> None:
    found = check_rule(_domain_rule(scope, then), _mail())
    assert (found.check, found.detail["reason"]) == ("uncheckable", "recipients_scope_unsupported")


@pytest.mark.parametrize(
    ("declared", "tool"),
    [
        pytest.param(DECLARED, "mail_draft", id="tool-undeclared"),
        pytest.param(None, "mail_send", id="generic-connection"),
    ],
)
def test_a_loosening_domain_rule_on_an_undeclared_tool_never_takes_effect(
    declared: dict[str, tuple[str, ...]] | None, tool: str
) -> None:
    """Without the capa's declaration oc8 cannot know it saw every
    recipient, so the rule could never loosen a call (R1): say so."""
    for then, state in (("auto", None), ("approval", "never")):
        rule = _domain_rule({"connection": "mail", "tool": tool}, then, state)
        found = check_rule(rule, _mail(declared))
        assert (found.check, found.detail["reason"]) == ("uncheckable", "recipients_undeclared")


def test_a_tightening_domain_rule_on_an_undeclared_tool_holds() -> None:
    """Every call of an undeclared tool is doubt, and doubt holds: the rule
    does what it says, so it is checkable."""
    for declared, tool in ((DECLARED, "mail_draft"), (None, "mail_send")):
        rule = _domain_rule({"connection": "mail", "tool": tool}, "never", "auto")
        found = check_rule(rule, _mail(declared))
        assert found.check == "checkable"
        assert "nicht angegeben" in found.detail["how"]
        assert "not declared" in found.detail["how_en"]


def test_a_domain_rule_waits_for_nothing() -> None:
    """The declaration is the capa's manifest, never the warm listing: a
    cold connection checks the rule at once (`listing=None` above)."""
    found = check_rule(_domain_rule({"connection": "mail", "tool": "mail_send"}), _mail())
    assert not _mail()[0].schema_known
    assert found.check == "checkable"


@pytest.mark.parametrize("then", ["auto", "approval"])
def test_a_domain_rule_on_a_tool_without_recipients_is_uncheckable(then: str) -> None:
    rule = _domain_rule({"connection": "mail", "tool": "mail_move"}, then)
    found = check_rule(rule, _mail())
    assert (found.check, found.detail["reason"]) == ("uncheckable", "field_not_offered")
    assert found.detail["field"] == RECIPIENTS


# -- in the database ----------------------------------------------------------------

#: Accepted: "bis 5.000 € selbstständig, sonst mit Freigabe" on Odoo.
UP_TO = {
    "id": "up-to",
    "scope": {"connection": "odoo"},
    "state": "approval",
    "conditions": [_cond(EUR, "lte", 5000, "auto")],
    "accepted": True,
}


async def _agent(
    app_session: AppSessionFactory, rules: list[dict[str, Any]], *, publish: bool = True
) -> tuple[uuid.UUID, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(
            tenant_id=tenant, name="Buchhaltung", frame={"tools": {"odoo": RW, "email": RW}}
        )
        db.add(dept)
        await db.flush()
        gs = parse_guardrails(
            {"schema_version": 1, "basic": "ausgewogen", "rules": rules}, strict=True
        )
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Bea",
            narrowing={"tools": {"odoo": RW, "email": RW}},
            definition={},
            guardrails=guardrails_json(gs),
        )
        db.add(agent)
        await db.flush()
        await upsert_statuses(db, agent=agent, gs=gs, catalog=_catalog("mail_odoo"), member_id=None)
        if publish:
            await publish_version(db, agent, origin="system")
        return tenant, agent.id


@pytest.fixture(autouse=True)
def _catalog_of_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _agent_catalog(db: Any, agent: Any) -> Any:
        return _catalog("mail_odoo")

    monkeypatch.setattr(st, "agent_catalog", _agent_catalog)


async def _rows(
    app_session: AppSessionFactory, tenant: uuid.UUID
) -> dict[str, m.AgentGuardrailRuleStatus]:
    async with app_session(tenant) as db:
        rows = (await db.execute(select(m.AgentGuardrailRuleStatus))).scalars().all()
        return {r.rule_id: r for r in rows}


async def _refresh(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID
) -> list[str]:
    async with app_session(tenant) as db:
        return await refresh_statuses(db, tenant_id=tenant, agent_id=agent_id)


async def _events(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AuditEvent]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AuditEvent).where(
                        m.AuditEvent.action == "agent.guardrail_rule.took_effect"
                    )
                )
            ).scalars()
        )


async def _verdict(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID, eur: float
) -> str:
    """The next run's verdict on an Odoo write of `eur` (the published version)."""
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        version = await db.get(m.AgentVersion, agent.current_version_id)
        assert version is not None
        ctx = await load_guardrail_context(
            db,
            tenant_id=tenant,
            agent_id=agent_id,
            payload=version_payload(version),
            frame={"tools": {"odoo": RW, "email": RW}},
            agent_threshold_eur=None,
        )
    facts = CallFacts(
        connection="odoo",
        tool="create_record",
        tier="write",
        right="modify",
        values={("capa", "value_eur"): FieldValue(applicable=True, present=True, value=eur)},
    )
    return evaluate_rules(ctx.rules, ctx.statuses, facts, today=dt.date(2026, 12, 9)).state


@pytest.mark.asyncio
async def test_save_writes_pending_rows_for_the_background(app_session: AppSessionFactory) -> None:
    plain = {"id": "plain", "scope": {"connection": "odoo"}, "state": "never", "accepted": True}
    text = {"id": "text", "scope": {}, "state": None, "text": "irgendwas"}
    tenant, _agent_id = await _agent(app_session, [UP_TO, plain, text], publish=False)
    rows = await _rows(app_session, tenant)
    assert {k: r.check for k, r in rows.items()} == {
        "up-to": "pending",
        "plain": "checkable",
        "text": "pending",
    }


@pytest.mark.asyncio
async def test_effect_without_republish(app_session: AppSessionFactory) -> None:
    tenant, agent_id = await _agent(app_session, [UP_TO])
    # Published, accepted, still pending: it counts strictly.
    assert await _verdict(app_session, tenant, agent_id, 50) == "approval"
    assert await _events(app_session, tenant) == []

    assert await _refresh(app_session, tenant, agent_id) == ["up-to"]

    row = (await _rows(app_session, tenant))["up-to"]
    assert row.check == "checkable"
    assert row.detail["how"].startswith("'Betrag (€)'")
    assert row.effective_since is not None
    # The next run honours it, without a republish.
    assert await _verdict(app_session, tenant, agent_id, 50) == "auto"
    assert await _verdict(app_session, tenant, agent_id, 9000) == "approval"
    [event] = await _events(app_session, tenant)
    assert event.resource == {
        "agent_id": str(agent_id),
        "rule_id": "up-to",
        "rule_hash": row.rule_hash,
        "version_no": 1,
    }


@pytest.mark.asyncio
async def test_refresh_marks_effect_and_audits_once(app_session: AppSessionFactory) -> None:
    tenant, agent_id = await _agent(app_session, [UP_TO])
    assert await _refresh(app_session, tenant, agent_id) == ["up-to"]
    assert await _refresh(app_session, tenant, agent_id) == []
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        version = await db.get(m.AgentVersion, agent.current_version_id)
        assert version is not None
        assert await st.took_effect(db, agent, version_payload(version), by=None) == []
    assert len(await _events(app_session, tenant)) == 1


@pytest.mark.asyncio
async def test_a_pending_unpublished_rule_is_not_in_effect(app_session: AppSessionFactory) -> None:
    tenant, agent_id = await _agent(app_session, [])
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        gs = parse_guardrails({"schema_version": 1, "rules": [UP_TO]}, strict=True)
        agent.guardrails = guardrails_json(gs)
        await upsert_statuses(db, agent=agent, gs=gs, catalog=[], member_id=None)
    # Checked in the working copy, but the runtime reads the published version.
    assert await _refresh(app_session, tenant, agent_id) == []
    assert (await _rows(app_session, tenant))["up-to"].check == "checkable"
    assert await _verdict(app_session, tenant, agent_id, 9000) == "auto"  # basic: ausgewogen
    assert await _events(app_session, tenant) == []
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await publish_version(db, agent, origin="person")
    [event] = await _events(app_session, tenant)
    assert event.resource["version_no"] == 2
    assert await _verdict(app_session, tenant, agent_id, 9000) == "approval"


@pytest.mark.asyncio
async def test_refresh_never_downgrades_a_checked_row(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [UP_TO])
    await _refresh(app_session, tenant, agent_id)

    async def _cold(db: Any, agent: Any) -> Any:
        return []  # a process where the connection is not known

    monkeypatch.setattr(st, "agent_catalog", _cold)
    await _refresh(app_session, tenant, agent_id)
    assert (await _rows(app_session, tenant))["up-to"].check == "checkable"


def _model_answer(arguments: dict[str, Any] | None) -> Any:
    async def _complete(db: Any, router: Any, **kwargs: Any) -> CompletionResult:
        calls = (
            [] if arguments is None else [ToolCall(id="c", name="set_rule", arguments=arguments)]
        )
        return CompletionResult(
            text="",
            tool_calls=calls,
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="anthropic",
            model="claude-haiku",
        )

    return _complete


TEXT_ONLY = {
    "id": "t1",
    "scope": {"connection": "odoo"},
    "state": None,
    "text": "bis 5000 € selbst, darüber fragen",
}


@pytest.mark.asyncio
async def test_refresh_interprets_text_only_and_stays_strict_until_accepted(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id = await _agent(app_session, [TEXT_ONLY])
    # A text-only rule could say anything: until understood, Odoo asks.
    assert await _verdict(app_session, tenant, agent_id, 50) == "approval"
    with patch.object(gi, "complete_with_fallback", _model_answer(None)) as never_called:
        assert await _refresh(app_session, tenant, agent_id) == []
    del never_called  # the instant parser read it; no model call
    row = (await _rows(app_session, tenant))["t1"]
    assert row.check == "pending"
    proposal = row.interpretation
    assert proposal is not None and proposal["via"] == "instant"
    assert proposal["rule"]["id"] == "t1"
    assert proposal["rule"]["accepted"] is False
    assert proposal["understood_as_de"].startswith("Alle Aktionen von Odoo")
    # Proposed is not accepted: still strict, and a refresh does not ask again.
    assert await _verdict(app_session, tenant, agent_id, 50) == "approval"
    assert await _refresh(app_session, tenant, agent_id) == []

    # The person accepts "Verstanden als …" and publishes.
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        accepted = GuardrailRule.model_validate({**proposal["rule"], "accepted": True})
        gs = GuardrailSet(rules=[accepted])
        agent.guardrails = guardrails_json(gs)
        await upsert_statuses(db, agent=agent, gs=gs, catalog=[], member_id=None)
        await publish_version(db, agent, origin="person")
    assert await _verdict(app_session, tenant, agent_id, 50) == "approval"  # pending check
    assert await _refresh(app_session, tenant, agent_id) == ["t1"]
    assert await _verdict(app_session, tenant, agent_id, 50) == "auto"


@pytest.mark.asyncio
async def test_refresh_asks_the_model_for_what_the_parser_cannot_read(
    app_session: AppSessionFactory,
) -> None:
    vague = {**TEXT_ONLY, "text": "Große Aufträge nur nach Rücksprache"}
    tenant, agent_id = await _agent(app_session, [vague])
    answer = {
        "scope": {"connection": "odoo"},
        "state": "inherit",
        "conditions": [_cond(EUR, "gt", 10000, "approval")],
        "understood_as_de": "x",
        "understood_as_en": "x",
    }
    with patch.object(gi, "complete_with_fallback", _model_answer(answer)):
        await _refresh(app_session, tenant, agent_id)
    row = (await _rows(app_session, tenant))["t1"]
    assert row.check == "pending"
    assert row.interpretation is not None and row.interpretation["via"] == "model"
    assert row.interpretation["rule"]["conditions"][0]["value"] == 10000


@pytest.mark.asyncio
async def test_text_the_model_cannot_translate_is_uncheckable(
    app_session: AppSessionFactory,
) -> None:
    vague = {**TEXT_ONLY, "text": "Sei vernünftig"}
    tenant, agent_id = await _agent(app_session, [vague])
    with patch.object(gi, "complete_with_fallback", _model_answer(None)):
        await _refresh(app_session, tenant, agent_id)
    row = (await _rows(app_session, tenant))["t1"]
    assert (row.check, row.detail) == ("uncheckable", {"reason": "not_understood"})
    assert await _verdict(app_session, tenant, agent_id, 50) == "approval"


@pytest.mark.asyncio
async def test_a_failed_model_call_leaves_the_rule_pending_and_retries_later(
    app_session: AppSessionFactory,
) -> None:
    vague = {**TEXT_ONLY, "text": "Sei vernünftig"}
    tenant, agent_id = await _agent(app_session, [vague])

    async def _down(db: Any, router: Any, **kwargs: Any) -> CompletionResult:
        raise RuntimeError("provider down")

    with patch.object(gi, "complete_with_fallback", _down):
        await _refresh(app_session, tenant, agent_id)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        row = (await st.stored_statuses(db, agent_id=agent_id))[
            ("t1", rule_hash(GuardrailRule.model_validate(vague)))
        ]
        assert (row.check, row.interpretation) == ("pending", None)
        # Just tried: GET does not schedule again at once.
        assert await needs_refresh(db, agent) is False
        row.updated_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=2)
        await db.flush()
        assert await needs_refresh(db, agent) is True


@pytest.mark.asyncio
async def test_a_published_rule_without_a_row_gets_one(app_session: AppSessionFactory) -> None:
    tenant, agent_id = await _agent(app_session, [UP_TO])
    async with app_session(tenant) as db:
        for row in (await db.execute(select(m.AgentGuardrailRuleStatus))).scalars():
            await db.delete(row)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert await needs_refresh(db, agent) is True
    assert await _refresh(app_session, tenant, agent_id) == ["up-to"]


@pytest.mark.asyncio
async def test_in_effect_needs_the_checked_hash(app_session: AppSessionFactory) -> None:
    tenant, agent_id = await _agent(app_session, [UP_TO])
    await _refresh(app_session, tenant, agent_id)
    rule = GuardrailRule.model_validate(UP_TO)
    row = (await _rows(app_session, tenant))["up-to"]
    status = st.RuleStatus(row.rule_hash, row.check, row.detail)  # type: ignore[arg-type]
    assert in_effect(rule, status)
    edited = rule.model_copy(update={"state": "never"})
    assert not in_effect(edited, status)


def test_schedule_refresh_waits_for_the_commit() -> None:
    started: list[Any] = []

    class _Session:
        sync_session = None

    with (
        patch.object(st, "_spawn", started.append),
        patch("oc8.realtime.emit.publish_after_commit") as after,
    ):
        st.schedule_refresh(uuid.uuid4(), uuid.uuid4(), db=_Session())  # type: ignore[arg-type]
        assert started == []
        [(_db, factory)] = [c.args for c in after.call_args_list]
        asyncio.run(factory())
    assert len(started) == 1


@pytest.mark.asyncio
async def test_a_recheck_that_stays_pending_is_not_stale(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [UP_TO])

    async def _cold(db: Any, agent: Any) -> Any:
        return []  # the catalog is not known here: the check stays pending

    monkeypatch.setattr(st, "agent_catalog", _cold)
    await _refresh(app_session, tenant, agent_id)  # pending, detail catalog_unknown
    async with app_session(tenant) as db:
        row = (await db.execute(select(m.AgentGuardrailRuleStatus))).scalar_one()
        row.updated_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
    await _refresh(app_session, tenant, agent_id)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        row = (await db.execute(select(m.AgentGuardrailRuleStatus))).scalar_one()
        assert row.check == "pending"
        assert await needs_refresh(db, agent) is False


@pytest.mark.asyncio
async def test_at_most_five_rules_are_interpreted_per_run(app_session: AppSessionFactory) -> None:
    vague = [{**TEXT_ONLY, "id": f"t{i}", "text": f"Sei vernünftig {i}"} for i in range(7)]
    tenant, agent_id = await _agent(app_session, vague)
    calls: list[Any] = []

    async def _count(db: Any, router: Any, **kwargs: Any) -> CompletionResult:
        calls.append(kwargs)
        return await _model_answer(None)(db, router, **kwargs)

    with patch.object(gi, "complete_with_fallback", _count):
        await _refresh(app_session, tenant, agent_id)
    assert len(calls) == 5
    rows = await _rows(app_session, tenant)
    assert sorted(r.check for r in rows.values()) == ["pending"] * 2 + ["uncheckable"] * 5


@pytest.mark.asyncio
async def test_given_proposals_the_refresh_asks_no_model(app_session: AppSessionFactory) -> None:
    vague = {**TEXT_ONLY, "text": "Sei vernünftig"}
    tenant, agent_id = await _agent(app_session, [vague])

    async def _never(db: Any, router: Any, **kwargs: Any) -> CompletionResult:
        raise AssertionError("no model call while the refresh writes")

    with patch.object(gi, "complete_with_fallback", _never):
        async with app_session(tenant) as db:
            await refresh_statuses(db, tenant_id=tenant, agent_id=agent_id, proposals={})
    assert (await _rows(app_session, tenant))["t1"].check == "pending"


@pytest.mark.asyncio
async def test_the_scheduled_job_interprets_before_it_writes(
    app_session: AppSessionFactory,
) -> None:
    vague = {**TEXT_ONLY, "text": "Sei vernünftig"}
    tenant, agent_id = await _agent(app_session, [vague])
    jobs: list[Any] = []
    with patch.object(st, "_spawn", jobs.append):
        st.schedule_refresh(tenant, agent_id)
    [job] = jobs
    with patch.object(gi, "complete_with_fallback", _model_answer(None)):
        await job()
    assert (await _rows(app_session, tenant))["t1"].detail == {"reason": "not_understood"}


@pytest.mark.parametrize("reason", ["recipients_scope_unsupported", "recipients_undeclared"])
def test_the_recipients_reasons_have_words(reason: str) -> None:
    from oc8.copilot.guardrail_words import reason_words

    said = reason_words({"reason": reason})
    assert said is not None and said["de"] and said["en"]


def test_the_how_names_each_declared_field_once_in_plain_words() -> None:
    """A nested path reads as its recipient-named segment; a list of
    paths ending in the same field names it once."""
    declared = {
        "mail_send": (
            "message.toRecipients.emailAddress.address",
            "message.ccRecipients.emailAddress.address",
            "attendees",
            "attendees.email",
        )
    }
    found = check_rule(_domain_rule({"connection": "mail", "tool": "mail_send"}), _mail(declared))
    assert "gelesen aus: toRecipients, ccRecipients, attendees, email." in found.detail["how"]
    assert "read from: toRecipients, ccRecipients, attendees, email." in found.detail["how_en"]


@pytest.mark.parametrize(
    ("declared", "tool"),
    [
        pytest.param(DECLARED, "mail_search", id="capa-read-undeclared"),
        pytest.param(None, "mail_read", id="generic-read"),
    ],
)
@pytest.mark.parametrize(("then", "state"), [("never", "auto"), ("auto", None)])
def test_a_domain_rule_on_an_undeclared_read_is_not_offered(
    declared: dict[str, tuple[str, ...]] | None, tool: str, then: str, state: str | None
) -> None:
    """An undeclared read never has a recipients condition apply (R1c): it
    holds nothing, so "every call is held" would be false."""
    rule = _domain_rule({"connection": "mail", "tool": tool}, then, state)
    found = check_rule(rule, _mail(declared))
    assert (found.check, found.detail["reason"]) == ("uncheckable", "field_not_offered")


@pytest.mark.parametrize("state", ["auto", "approval", "never"])
def test_a_rule_on_an_action_that_is_not_of_its_kind_never_applies(state: str) -> None:
    def found(kind: str) -> RuleStatus:
        scope = {"connection": "email", "tool": "mail_send", "kind": kind}
        return check_rule(_rule(scope=scope, state=state), _catalog("mail"))

    assert found("outward").check == "checkable"
    for other in ("read", "delete"):
        status = found(other)
        assert (status.check, status.detail["reason"]) == ("uncheckable", "kind_not_of_tool")


# -- an action whose calls have more than one tier ------------------------------------


def _shipped(tool: str = "post_message") -> ConnectionActions:
    """The shipped pack's catalogue: its `post_message` goes outward, but a
    note (`outward_skip_spec`) is only a write."""
    from pathlib import Path
    from types import SimpleNamespace

    from oc8.capas.discovery import find_plugin
    from oc8.capas.manifest import parse_manifest
    from oc8.guardrails.catalog import build_connection_actions

    found = find_plugin("odoo_mcp", [str(Path(__file__).resolve().parents[3] / "capas")])
    assert found is not None and found.manifest is not None
    pack = parse_manifest(found.manifest).tool_pack
    assert pack is not None
    declared = next(c for c in pack.connections if c.key == "primary")
    schema = {"type": "object", "properties": {"subtype": {"type": "string"}}}
    return build_connection_actions(
        "odoo",
        label="Odoo",
        scopes=declared.scopes,
        config=declared.config,
        tool_labels=declared.tool_labels,
        guardrail_attributes=declared.guardrail_attributes,
        value_spec=False,
        listing=[SimpleNamespace(name=tool, parameters=schema, annotations=None)],
        capa=True,
    )


def _on_message(kind: str, state: str = "auto", **raw: Any) -> GuardrailRule:
    scope = {"connection": "odoo", "tool": "post_message", "kind": kind}
    return _rule(scope=scope, state=state, **raw)


@pytest.mark.parametrize("kind", ["write", "outward", "change"])
def test_a_rule_on_one_tier_of_an_action_with_two_is_checkable(kind: str) -> None:
    assert check_rule(_on_message(kind), [_shipped()]).check == "checkable"


@pytest.mark.parametrize("kind", ["read", "delete"])
def test_a_rule_on_a_kind_no_call_of_the_action_has_never_applies(kind: str) -> None:
    found = check_rule(_on_message(kind), [_shipped()])
    assert (found.check, found.detail["reason"]) == ("uncheckable", "kind_not_of_tool")


def test_a_condition_on_the_second_tier_of_an_action_is_offered_its_fields() -> None:
    cond = _cond({"source": "arg", "path": "subtype"}, "eq", "note", "auto", "text")
    rule = _on_message("write", "approval", conditions=[cond])
    assert check_rule(rule, [_shipped()]).check == "checkable"


def test_always_allow_notes_lets_the_note_through_and_holds_the_message() -> None:
    """The learned rule, with the shipped pack's own tiers for both calls."""
    rule = _on_message("write")
    gs = GuardrailSet(basic="vorsichtig", rules=[rule])
    found = check_rule(rule, [_shipped()])

    def state(tier: Any) -> str:
        facts = CallFacts("odoo", "post_message", tier, "modify", {})
        return evaluate_rules(gs, {"r1": found}, facts, today=dt.date(2026, 7, 1)).state

    action = next(a for a in _shipped().actions if a.tool == "post_message")
    assert (action.tier, action.skipped_tier) == ("outward", "write")
    assert state("write") == "auto"
    assert state("outward") == "approval"


def test_a_rule_on_one_tier_of_an_action_names_its_kind() -> None:
    from oc8.guardrails.instant import understood_as

    de, en = understood_as(_on_message("write"), [_shipped()])
    assert "nur was schreibt" in de and "only what writes" in en
    # Every call of the action changes something: nothing to add.
    assert "nur" not in understood_as(_on_message("change"), [_shipped()])[0]


def test_a_whole_action_is_wider_than_one_of_its_kinds() -> None:
    """A reading of the person's words stays within the kind they picked."""
    from oc8.copilot.guardrail_interpret import _within
    from oc8.guardrails.model import RuleScope

    whole = RuleScope(connection="odoo", tool="post_message")
    assert not _within(whole, RuleScope(connection="odoo", kind="outward"), [_shipped()])
    assert _within(whole, RuleScope(connection="odoo", kind="change"), [_shipped()])


def test_a_limit_on_a_kind_does_not_count_an_action_that_has_it_only_at_times() -> None:
    from oc8.guardrails.instant import _limit_scope
    from oc8.guardrails.model import RuleScope

    found = _limit_scope("", [_shipped()], RuleScope(connection="odoo", kind="write"))
    assert found is not None and found[1] is not None
    assert "create_record" in found[1] and "post_message" not in found[1]
