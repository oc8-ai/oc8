"""The Copilot proposes and changes an agent's rules through the shared rule
model (`agent.guardrails.set`, `agent.create`'s `guardrails`): free text read
by the parser and the interpreter when it is proposed, each rule's status
recorded for the card, and the confirmed change saved exactly as the
agent's page saves rules."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.versioning import publish_version, version_payload
from oc8.auth import Principal
from oc8.authz.scope import subject_uuid_for
from oc8.copilot.builder import apply_builder_proposal
from oc8.copilot.builder_ops import BuilderInvalid
from oc8.copilot.capabilities import InvalidOperation, apply_operation
from oc8.copilot.guardrail_rules import STATUSES_KEY
from oc8.copilot.models import CopilotOperation, CopilotProposal
from oc8.copilot.proposals import ProposalRejected, apply_proposal, create_proposal
from oc8.departments.personal import ENABLED_KEY, FRAME_KEY, get_or_create_personal_department
from oc8.guardrails.model import parse_guardrails
from tests.audit.helpers import flush_audit
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import builder_office, invoice_checker_ops, propose_as_admin

pytestmark = pytest.mark.asyncio

MAIL = {"enabled": True, "read": True, "modify": True}
NOW = dt.datetime(2026, 12, 9, 9, 0, tzinfo=dt.UTC)


@pytest.fixture(autouse=True)
def _capas(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from oc8.config import get_settings

    monkeypatch.setenv("OC8_CAPAS_PATH", str(Path(__file__).resolve().parents[3] / "capas"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _not_understood() -> Any:
    """The interpreter's model answers without a rule."""
    from oc8.modelrouter.types import CompletionResult, Usage

    async def _complete(db: Any, router: Any, **kwargs: Any) -> CompletionResult:
        return CompletionResult(
            text="",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="end_turn",
            provider="anthropic",
            model="claude-haiku",
        )

    return patch("oc8.copilot.guardrail_interpret.complete_with_fallback", _complete)


def _admin(tenant: uuid.UUID) -> Principal:
    return Principal(subject="admin", tenant_id=tenant, role="org_admin")


def _email_connection(tenant: uuid.UUID, department_id: uuid.UUID | None = None) -> m.McpConnection:
    return m.McpConnection(
        tenant_id=tenant,
        department_id=department_id,
        name="email",
        server_url="",
        transport="stdio",
        connected=True,
        config={
            "_plugin_name": "email",
            "_connection_key": "primary",
            "destructive_tools": ["mail_delete"],
        },
    )


async def _mail_agent(db: Any, tenant: uuid.UUID) -> m.Agent:
    """A published agent of a shared department that has `email`."""
    dept = m.Department(tenant_id=tenant, name=f"D-{uuid.uuid4().hex[:6]}", frame={"tools": {}})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        narrowing={"tools": {"email": MAIL}},
        definition={"oc8_agent": 1},
        guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": []},
    )
    db.add_all([agent, _email_connection(tenant)])
    await db.flush()
    await publish_version(db, agent, origin="system")
    return agent


async def _propose_and_apply(db: Any, tenant: uuid.UUID, operation: dict[str, Any]) -> None:
    proposal = await create_proposal(db, _admin(tenant), [operation])
    assert (await apply_proposal(db, proposal.id, _admin(tenant))).status == "applied"


def _set(agent_id: uuid.UUID, **fields: Any) -> dict[str, Any]:
    return {"type": "agent.guardrails.set", "agentId": str(agent_id), **fields}


async def _published_rules(db: Any, agent: m.Agent) -> dict[str, Any]:
    await db.refresh(agent)
    version = await db.get(m.AgentVersion, agent.current_version_id)
    gs = parse_guardrails(version_payload(version)["guardrails"], strict=False)
    return {r.id: r for r in gs.rules}


async def test_proposal_interprets_text_and_records_statuses(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        with _not_understood():
            proposal = await create_proposal(
                db,
                _admin(tenant),
                [
                    _set(
                        agent.id,
                        upsert=[
                            # The instant parser reads it.
                            {
                                "id": "ask",
                                "text": "nur mit Freigabe",
                                "scope": {"connection": "email"},
                            },
                            # Neither reads it: kept as text, ⚠️.
                            {
                                "id": "nice",
                                "text": "Sei nett zu Kunden",
                                "scope": {"connection": "email"},
                            },
                            # Structured: strict parse and check.
                            {
                                "id": "send",
                                "scope": {"connection": "email", "tool": "mail_send"},
                                "state": "approval",
                                # Never the model's prose: worded again.
                                "understood_as": "darf alles",
                            },
                        ],
                    )
                ],
            )
        [row] = (
            await db.execute(
                select(CopilotOperation).where(CopilotOperation.proposal_id == proposal.id)
            )
        ).scalars()
        stored = {r["id"]: r for r in row.configuration["upsert"]}
        statuses = proposal.result[STATUSES_KEY]
    assert stored["ask"]["state"] == "approval"
    assert stored["ask"]["scope"]["connection"] == "email"
    assert stored["ask"]["text"] == "nur mit Freigabe"
    assert stored["ask"]["understood_as"] == "Alle Aktionen von email: mit Freigabe"
    assert statuses["ask"]["check"] == "checkable"
    assert statuses["ask"]["understoodAs"] == {
        "de": "Alle Aktionen von email: mit Freigabe",
        "en": "Every action of email: with approval",
    }
    assert statuses["ask"]["via"] == "instant"
    assert stored["nice"]["state"] is None and stored["nice"]["text"] == "Sei nett zu Kunden"
    assert statuses["nice"] == {
        "check": "uncheckable",
        "reason": "not_understood",
        "text": "Sei nett zu Kunden",
    }
    assert stored["nice"]["scope"]["connection"] == "email"
    assert stored["send"]["understood_as"] != "darf alles"
    assert statuses["send"]["check"] == "checkable"


async def test_apply_accepts_and_publishes(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        before = agent.current_version_id
        await _propose_and_apply(
            db,
            tenant,
            _set(
                agent.id,
                basic="vorsichtig",
                upsert=[
                    {
                        "id": "send",
                        "scope": {"connection": "email", "tool": "mail_send"},
                        "state": "approval",
                    }
                ],
            ),
        )
        await flush_audit(db)
        published = await _published_rules(db, agent)
        rule = published["send"]
        assert agent.current_version_id != before
        assert parse_guardrails(agent.guardrails, strict=False).basic == "vorsichtig"
        events = (
            (
                await db.execute(
                    select(m.AuditEvent).where(m.AuditEvent.action == "agent.guardrails.updated")
                )
            )
            .scalars()
            .all()
        )
        statuses = (
            (
                await db.execute(
                    select(m.AgentGuardrailRuleStatus).where(
                        m.AgentGuardrailRuleStatus.agent_id == agent.id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert rule.accepted and rule.origin == "copilot"
    [event] = events
    assert event.resource["added"] == ["send"] and event.resource["via"] == "copilot"
    assert [(s.rule_id, s.check) for s in statuses] == [("send", "checkable")]


async def test_apply_cannot_loosen_admin_limit(app_session: AppSessionFactory) -> None:
    """A personal agent's rules are its owner's and the admin's frame: the
    Copilot reaches neither -- nothing it proposes can lift the admin's
    `never` (`refuse_personal_agent`, and `admin_rule_locked` behind it)."""
    tenant = uuid.uuid4()
    frame = {"mail": {"enabled": True, "read": True, "modify": False}}
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t{tenant.hex[:8]}",
                name="T",
                tier="standard",
                region="eu",
                settings={ENABLED_KEY: True, FRAME_KEY: frame},
            )
        )
        member = m.OrgMember(tenant_id=tenant, subject="ada", subject_uuid=subject_uuid_for("ada"))
        db.add(member)
        await db.flush()
        dept = await get_or_create_personal_department(db, member=member)
        stored = {"schema_version": 1, "basic": "ausgewogen", "rules": []}
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Mia",
            narrowing={"tools": {"mail": {"enabled": True}}},
            definition={},
            guardrails=stored,
        )
        db.add(agent)
        await db.flush()
        loosen = _set(
            agent.id,
            upsert=[{"id": "x", "scope": {"connection": "mail"}, "state": "auto"}],
        )
        with pytest.raises(InvalidOperation):
            await create_proposal(db, _admin(tenant), [loosen])
        with pytest.raises(InvalidOperation):
            await apply_operation(db, tenant_id=tenant, data=loosen)
        await db.refresh(agent)
        assert agent.guardrails == stored


async def test_apply_refuses_unacknowledged_delete_auto(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    delete_auto = {
        "id": "del",
        "scope": {"connection": "email", "tool": "mail_delete"},
        "state": "auto",
    }
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        stored = dict(agent.guardrails)
        with pytest.raises(InvalidOperation) as caught:
            await apply_operation(db, tenant_id=tenant, data=_set(agent.id, upsert=[delete_auto]))
        assert caught.value.reason == "risk_not_acknowledged"
        # Nor may the Copilot acknowledge the risk itself.
        with pytest.raises(InvalidOperation):
            await create_proposal(
                db,
                _admin(tenant),
                [_set(agent.id, upsert=[{**delete_auto, "risk_acknowledged": True}])],
            )
        await db.refresh(agent)
        assert agent.guardrails == stored


async def test_a_rule_on_no_system_that_lets_things_run_is_refused(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        with pytest.raises(InvalidOperation) as caught:
            await create_proposal(
                db,
                _admin(tenant),
                [_set(agent.id, upsert=[{"id": "all", "scope": {}, "state": "auto"}])],
            )
        assert caught.value.reason == "scope_too_wide"
        with pytest.raises(InvalidOperation) as elsewhere:
            await create_proposal(
                db,
                _admin(tenant),
                [
                    _set(
                        agent.id,
                        upsert=[{"id": "o", "scope": {"connection": "odoo"}, "state": "never"}],
                    )
                ],
            )
        assert elsewhere.value.reason == "unknown_connection"


async def test_change_by_conversation_updates_same_rule(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        for most in (20, 10):
            await _propose_and_apply(
                db,
                tenant,
                _set(
                    agent.id,
                    upsert=[
                        {
                            "id": "per-day",
                            "scope": {"connection": "email"},
                            "state": None,
                            "limit": {"max": most, "per": "day"},
                        }
                    ],
                ),
            )
        gs = parse_guardrails(agent.guardrails, strict=False)
        assert [(r.id, r.limit.max if r.limit else None) for r in gs.rules] == [("per-day", 10)]
        # And removed by id.
        await _propose_and_apply(db, tenant, _set(agent.id, remove=["per-day"]))
        assert parse_guardrails(agent.guardrails, strict=False).rules == []


async def test_old_operation_type_fails_closed(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    old = {
        "type": "agent.guardrail.set",
        "connectionName": "email",
        "function": "mail_send",
        "decision": "self_sufficient",
    }
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        stored = dict(agent.guardrails)
        old["agentId"] = str(agent.id)
        with pytest.raises(InvalidOperation):
            await apply_operation(db, tenant_id=tenant, data=old)
        # A pending proposal stored before the change is refused, never applied.
        proposal = CopilotProposal(
            tenant_id=tenant, created_by="admin", idempotency_key=uuid.uuid4()
        )
        db.add(proposal)
        await db.flush()
        db.add(
            CopilotOperation(
                tenant_id=tenant,
                proposal_id=proposal.id,
                ordinal=0,
                operation_type="agent.guardrail.set",
                configuration=old,
                target_revision=str(agent.config_revision),
            )
        )
        await db.flush()
        with pytest.raises(ProposalRejected):
            await apply_proposal(db, proposal.id, _admin(tenant))
        await db.refresh(agent)
        assert agent.guardrails == stored
        assert proposal.status == "expired"


async def test_the_card_lists_what_a_change_removes_and_replaces(
    app_session: AppSessionFactory,
) -> None:
    """Nothing changes unseen: a removal and the old reading of a replaced rule
    are on the card before the person confirms -- and in the references."""
    from oc8.api.v1.copilot import _response

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        send = {"id": "send", "scope": {"connection": "email", "tool": "mail_send"}}
        await _propose_and_apply(
            db,
            tenant,
            _set(
                agent.id,
                upsert=[
                    {**send, "state": "approval", "text": "Mails nur mit Freigabe"},
                    {"id": "del", "scope": {"connection": "email"}, "state": "never"},
                ],
            ),
        )
        change = _set(agent.id, upsert=[{**send, "state": "never"}], remove=["del"])
        proposal = await create_proposal(db, _admin(tenant), [change])
        body = await _response(db, proposal)
        [operation] = body["operations"]
        assert operation["references"]["remove"] == "del"
        assert operation["references"]["upsert"] == "send"
        [removed] = operation["removed"]
        assert removed["id"] == "del"
        assert removed["understoodAs"]["de"] == "Alle Aktionen von email: nie"
        [replaced] = operation["rules"]
        assert replaced["replaces"]["text"] == "Mails nur mit Freigabe"
        assert "mit Freigabe" in replaced["replaces"]["understoodAs"]["de"]
        assert "nie" in replaced["understoodAs"]["de"]


@pytest.mark.parametrize("origin", ["user", "migrated", "approval_card", "learned"])
async def test_the_copilot_may_not_touch_a_rule_it_did_not_write(
    app_session: AppSessionFactory, origin: str
) -> None:
    """A person's, a migrated or an approval card's rule is theirs: refused
    when proposed and again when applied; the person changes it in
    "Was darf er?"."""
    tenant = uuid.uuid4()
    held = {
        "id": "r-1",
        "scope": {"connection": "email"},
        "state": "never",
        "accepted": True,
        "origin": origin,
    }
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        agent.guardrails = {"schema_version": 1, "basic": "ausgewogen", "rules": [held]}
        await db.flush()
        for change in (
            _set(
                agent.id,
                upsert=[{"id": "r-1", "scope": {"connection": "email"}, "state": "approval"}],
            ),
            _set(agent.id, remove=["r-1"]),
        ):
            with pytest.raises(InvalidOperation) as proposed:
                await create_proposal(db, _admin(tenant), [change])
            assert proposed.value.reason == "rule_not_copilots"
            with pytest.raises(InvalidOperation) as applied:
                await apply_operation(db, tenant_id=tenant, data=change)
            assert applied.value.reason == "rule_not_copilots"
        await db.refresh(agent)
        assert [r["origin"] for r in agent.guardrails["rules"]] == [origin]


async def test_the_copilot_may_not_change_a_migrated_rule(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    migrated = {
        "id": "m-1",
        "scope": {"connection": "email"},
        "state": "never",
        "accepted": True,
        "origin": "migrated",
    }
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        agent.guardrails = {"schema_version": 1, "basic": "ausgewogen", "rules": [migrated]}
        await db.flush()
        for change in (
            _set(
                agent.id,
                upsert=[{"id": "m-1", "scope": {"connection": "email"}, "state": "approval"}],
            ),
            _set(agent.id, remove=["m-1"]),
        ):
            with pytest.raises(InvalidOperation) as caught:
                await apply_operation(db, tenant_id=tenant, data=change)
            assert caught.value.reason == "rule_not_copilots"


async def _book_keeping(db: Any, tenant: uuid.UUID) -> Any:
    """The builder office, with `email` in the books department and hubspot
    switched off there."""
    office = await builder_office(db, tenant)
    dept = await db.get(m.Department, office.department_id)
    dept.frame = {
        **dept.frame,
        "tools": {**dept.frame["tools"], "email": MAIL, "hubspot": {"enabled": False}},
    }
    db.add(_email_connection(tenant, office.department_id))
    await db.flush()
    return office


async def _apply_builder(db: Any, office: Any, proposal_id: uuid.UUID) -> uuid.UUID:
    return await apply_builder_proposal(
        db,
        proposal_id=proposal_id,
        expect_status="draft",
        applied_by="admin",
        principal=_admin(office.tenant),
        now=NOW,
    )


async def test_agent_create_carries_basic_and_rules(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _book_keeping(db, tenant)
        ops = invoice_checker_ops(office)
        ops[0]["guardrails"] = {
            "basic": "vorsichtig",
            "rules": [
                {"id": "ask", "text": "nur mit Freigabe", "scope": {"connection": "email"}},
            ],
        }
        proposal = await propose_as_admin(db, office, ops, now=NOW)
        assert proposal.result[STATUSES_KEY]["ask"]["check"] == "checkable"
        agent_id = await _apply_builder(db, office, proposal.id)
        agent = await db.get(m.Agent, agent_id)
        published = await _published_rules(db, agent)
    gs = parse_guardrails(agent.guardrails, strict=False)
    assert gs.basic == "vorsichtig"
    ask = published["ask"]
    assert ask.accepted and ask.origin == "copilot" and ask.state == "approval"
    # It started from its department's rules, as a hired agent does.
    off = [r for r in gs.rules if r.scope.connection == "hubspot"]
    assert [(r.state, r.origin) for r in off] == [("never", "migrated")]
    assert {r.id for r in gs.rules} == set(published)


async def test_agent_create_without_guardrails_stores_default_set(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent_id = await apply_operation(
            db,
            tenant_id=tenant,
            data={"type": "agent.create", "departmentId": str(office.department_id), "name": "Ida"},
        )
        assert agent_id is not None
        agent = await db.get(m.Agent, agent_id)
        assert agent.guardrails == {"schema_version": 1, "basic": "ausgewogen", "rules": []}
        published = await _published_rules(db, agent)
        assert published == {}
        # In a department that switched a system off, it starts with that rule.
        dept = await db.get(m.Department, office.department_id)
        dept.frame = {**dept.frame, "tools": {**dept.frame["tools"], "hubspot": {"enabled": False}}}
        await db.flush()
        other_id = await apply_operation(
            db,
            tenant_id=tenant,
            data={"type": "agent.create", "departmentId": str(office.department_id), "name": "Ina"},
        )
        other = await db.get(m.Agent, other_id)
    rules = parse_guardrails(other.guardrails, strict=False).rules
    assert [(r.scope.connection, r.state) for r in rules] == [("hubspot", "never")]


async def test_builder_card_shows_statuses_and_the_flat_shape(
    app_session: AppSessionFactory,
) -> None:
    from oc8.api.v1.copilot_builder import builder_dto
    from oc8.copilot.builder import load_steps
    from oc8.copilot.builder_ops import flat_operations

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _book_keeping(db, tenant)
        dept = await db.get(m.Department, office.department_id)
        ops = flat_operations(
            {
                "departmentId": str(office.department_id),
                "name": "Mara",
                "mission": "Beantwortet Mails.",
                "systems": ["email"],
                "basic": "ausgewogen",
                "rules": [
                    {"id": "ask", "text": "nur mit Freigabe", "scope": {"connection": "email"}},
                    {"id": "nice", "text": "Sei nett", "scope": {"connection": "email"}},
                ],
            },
            frame=dept.frame,
        )
        with _not_understood():
            proposal = await propose_as_admin(db, office, ops, now=NOW)
        card = await builder_dto(
            db,
            proposal,
            await load_steps(db, proposal),
            may_create=True,
            read_only=False,
            show_mission=True,
        )
        hidden = await builder_dto(
            db,
            proposal,
            await load_steps(db, proposal),
            may_create=False,
            read_only=True,
            show_mission=False,
        )
    by_id = {r.id: r for r in card.rules}
    assert card.basic == "ausgewogen"
    assert by_id["ask"].check == "checkable"
    assert by_id["ask"].understood_as == {
        "de": "Alle Aktionen von email: mit Freigabe",
        "en": "Every action of email: with approval",
    }
    assert by_id["nice"].check == "uncheckable" and by_id["nice"].reason == "not_understood"
    # A reader who may not see the member's words sees scope and status only.
    assert all(r.text is None and r.understood_as is None for r in hidden.rules)
    assert {r.check for r in hidden.rules} == {r.check for r in card.rules}


async def test_a_builder_rule_outside_the_new_agents_systems_is_refused(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _book_keeping(db, tenant)
        ops = invoice_checker_ops(office)
        ops[0]["guardrails"] = {
            "rules": [{"id": "x", "scope": {"connection": "hubspot"}, "state": "never"}]
        }
        with pytest.raises(BuilderInvalid) as caught:
            await propose_as_admin(db, office, ops, now=NOW)
        assert caught.value.code == "connection_not_allowed"


async def test_a_builder_proposal_removes_nothing(app_session: AppSessionFactory) -> None:
    """The new agent has no rule of the Copilot's yet: a removal could only
    name one of its department's rules."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _book_keeping(db, tenant)
        ops = [
            *invoice_checker_ops(office),
            {"type": "agent.guardrails.set", "agentRef": "$new", "remove": ["m-1"]},
        ]
        with pytest.raises(BuilderInvalid) as caught:
            await propose_as_admin(db, office, ops, now=NOW)
        assert caught.value.code == "rule_not_copilots"


def _slow(seconds: float, calls: list[int] | None = None) -> Any:
    """The interpreter's model answers after `seconds`, without a rule."""
    import asyncio

    from oc8.modelrouter.types import CompletionResult, Usage

    async def _complete(db: Any, router: Any, **kwargs: Any) -> CompletionResult:
        if calls is not None:
            calls.append(1)
        await asyncio.sleep(seconds)
        return CompletionResult(
            text="",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="end_turn",
            provider="anthropic",
            model="claude-haiku",
        )

    return patch("oc8.copilot.guardrail_interpret.complete_with_fallback", _complete)


def _texts(count: int) -> list[dict[str, Any]]:
    return [
        {"id": f"t{i}", "text": f"Etwas Unklares Nummer {i}", "scope": {"connection": "email"}}
        for i in range(count)
    ]


async def test_the_interpreter_is_capped_per_proposal(
    app_session: AppSessionFactory,
) -> None:
    """At most `MAX_INTERPRETED` model calls; the rest stay pending, unread."""
    from oc8.guardrails.status import MAX_INTERPRETED

    tenant = uuid.uuid4()
    calls: list[int] = []
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        with _slow(0, calls):
            proposal = await create_proposal(
                db, _admin(tenant), [_set(agent.id, upsert=_texts(30))]
            )
        statuses = proposal.result[STATUSES_KEY]
    assert len(calls) == MAX_INTERPRETED
    checks = [(s["check"], s["reason"]) for s in statuses.values()]
    assert checks.count(("uncheckable", "not_understood")) == MAX_INTERPRETED
    assert checks.count(("pending", "interpreter_unavailable")) == 30 - MAX_INTERPRETED


async def test_the_interpreter_finishes_within_one_deadline(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    monkeypatch.setattr("oc8.copilot.guardrail_rules.INTERPRET_DEADLINE_S", 0.3)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        started = time.monotonic()
        with _slow(5):
            proposal = await create_proposal(
                db, _admin(tenant), [_set(agent.id, upsert=_texts(30))]
            )
        took = time.monotonic() - started
        statuses = proposal.result[STATUSES_KEY]
    assert took < 3
    assert {(s["check"], s["reason"]) for s in statuses.values()} == {
        ("pending", "interpreter_unavailable")
    }


async def test_unread_text_on_no_system_is_refused(app_session: AppSessionFactory) -> None:
    """Unread, it would hold every action of the agent at approval: the
    Copilot is told to name the system, and nothing is saved."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        with _not_understood(), pytest.raises(InvalidOperation) as caught:
            await create_proposal(
                db, _admin(tenant), [_set(agent.id, upsert=[{"id": "x", "text": "Sei nett"}])]
            )
        assert caught.value.reason == "rule_needs_system"
        assert (await db.execute(select(CopilotProposal))).scalars().all() == []


async def test_an_unread_rule_stays_pending_and_out_of_effect(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.guardrails.evaluate import in_effect
    from oc8.guardrails.model import RuleStatus

    monkeypatch.setattr("oc8.copilot.guardrail_rules.INTERPRET_DEADLINE_S", 0.1)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        with _slow(2):
            proposal = await create_proposal(db, _admin(tenant), [_set(agent.id, upsert=_texts(1))])
        assert proposal.result[STATUSES_KEY]["t0"]["check"] == "pending"
        assert (await apply_proposal(db, proposal.id, _admin(tenant))).status == "applied"
        rule = (await _published_rules(db, agent))["t0"]
        row = (
            await db.execute(
                select(m.AgentGuardrailRuleStatus).where(
                    m.AgentGuardrailRuleStatus.agent_id == agent.id
                )
            )
        ).scalar_one()
    assert rule.accepted and rule.state is None and rule.text
    assert row.check == "pending"
    status = RuleStatus(rule_hash=row.rule_hash, check=row.check, detail=row.detail)
    assert not in_effect(rule, status)


async def test_a_basic_only_change(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        await _propose_and_apply(db, tenant, _set(agent.id, basic="vorsichtig"))
        gs = parse_guardrails(agent.guardrails, strict=False)
    assert gs.basic == "vorsichtig" and gs.rules == []


#: What "Selbstständig" proposes on the email capa: of the calendar and the
#: contacts, only free/busy stays usable (its manifest's suggestion).
FREE_BUSY_ONLY = {
    "calendar_list_calendars",
    "calendar_list_events",
    "calendar_get_event",
    "calendar_create_event",
    "calendar_update_event",
    "calendar_cancel_event",
    "calendar_respond_to_invite",
    "contacts_search",
    "contacts_get",
}
REASON_DE = "Damit er Fremden keine Termin- oder Kontaktdaten verrät"


async def test_selbststaendig_on_email_proposes_free_busy_only(
    app_session: AppSessionFactory,
) -> None:
    """Picking "Selbstständig" for an agent with email puts the email
    capa's free/busy-only rules on the card; the click keeps them as
    ordinary rules the person can delete."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        proposal = await create_proposal(
            db, _admin(tenant), [_set(agent.id, basic="selbststaendig")]
        )
        [operation] = (
            (
                await db.execute(
                    select(CopilotOperation).where(CopilotOperation.proposal_id == proposal.id)
                )
            )
            .scalars()
            .all()
        )
        proposed = {r["scope"]["tool"]: r for r in operation.configuration["upsert"]}
        assert set(proposed) == FREE_BUSY_ONLY
        assert {r["state"] for r in proposed.values()} == {"never"}
        assert {r["text"] for r in proposed.values()} == {REASON_DE}
        statuses = proposal.result[STATUSES_KEY]
        assert {statuses[r["id"]]["check"] for r in proposed.values()} == {"checkable"}
        assert (await apply_proposal(db, proposal.id, _admin(tenant))).status == "applied"
        published = await _published_rules(db, agent)
    gs = parse_guardrails(agent.guardrails, strict=False)
    assert gs.basic == "selbststaendig"
    kept = {r.scope.tool: r for r in published.values()}
    assert set(kept) == FREE_BUSY_ONLY
    assert all(r.accepted and r.origin == "copilot" and r.state == "never" for r in kept.values())


async def test_selbststaendig_leaves_a_tool_the_person_decided(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        own = {
            "id": "r-own",
            "scope": {"connection": "email", "tool": "calendar_check_free_busy"},
            "state": "approval",
            "accepted": True,
            "origin": "user",
        }
        mine = {**own, "id": "r-mine", "scope": {"connection": "email", "tool": "contacts_get"}}
        agent.guardrails = {"schema_version": 1, "basic": "ausgewogen", "rules": [own, mine]}
        await db.flush()
        await publish_version(db, agent, origin="system")
        await _propose_and_apply(db, tenant, _set(agent.id, basic="selbststaendig"))
        gs = parse_guardrails(agent.guardrails, strict=False)
    by_tool = {r.scope.tool: r for r in gs.rules}
    assert set(by_tool) == FREE_BUSY_ONLY | {"calendar_check_free_busy"}
    # The person's own rule on contacts_get stays theirs.
    assert (by_tool["contacts_get"].id, by_tool["contacts_get"].state) == ("r-mine", "approval")


async def test_a_builder_agent_on_selbststaendig_gets_free_busy_only(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _book_keeping(db, tenant)
        ops = invoice_checker_ops(office)
        ops[0]["guardrails"] = {"basic": "selbststaendig", "rules": []}
        proposal = await propose_as_admin(db, office, ops, now=NOW)
        agent_id = await _apply_builder(db, office, proposal.id)
        agent = await db.get(m.Agent, agent_id)
        published = await _published_rules(db, agent)
    gs = parse_guardrails(agent.guardrails, strict=False)
    assert gs.basic == "selbststaendig"
    suggested = {r.scope.tool for r in published.values() if r.origin == "copilot"}
    assert suggested == FREE_BUSY_ONLY


async def test_an_applier_who_may_not_edit_the_agent_is_refused(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        proposal = await create_proposal(db, _admin(tenant), [_set(agent.id, basic="vorsichtig")])
        viewer = Principal(subject="viewer", tenant_id=tenant, role="member")
        with pytest.raises(ProposalRejected) as caught:
            await apply_proposal(db, proposal.id, viewer)
        assert caught.value.reason == "not_allowed"
        assert proposal.status == "draft"


async def test_a_stale_rule_change_expires(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        proposal = await create_proposal(db, _admin(tenant), [_set(agent.id, basic="vorsichtig")])
        agent.mission = "Etwas anderes."
        await db.flush()
        with pytest.raises(ProposalRejected):
            await apply_proposal(db, proposal.id, _admin(tenant))
        assert proposal.status == "expired"
        assert parse_guardrails(agent.guardrails, strict=False).basic == "ausgewogen"


async def test_the_copilot_reads_only_its_own_rules_back(app_session: AppSessionFactory) -> None:
    """So a later conversation changes its own rule by id, never stacks a
    second one -- and never sees anybody else's rule to touch."""
    from oc8.copilot.guardrail_rules import copilot_rule_lines

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        await _propose_and_apply(
            db,
            tenant,
            _set(
                agent.id,
                upsert=[{"id": "mine", "scope": {"connection": "email"}, "state": "approval"}],
            ),
        )
        rules = list(agent.guardrails["rules"])
        for origin in ("user", "migrated", "approval_card", "learned"):
            rules.append(
                {
                    "id": f"other-{origin}",
                    "scope": {"connection": "email"},
                    "state": "never",
                    "accepted": True,
                    "origin": origin,
                }
            )
        agent.guardrails = {**agent.guardrails, "rules": rules}
        await db.flush()
        lines = await copilot_rule_lines(db, agent)
    assert lines == ["- mine | checkable | Every action of email: with approval"]


async def test_a_reserved_rule_id_is_only_oc8s_own(app_session: AppSessionFactory) -> None:
    from oc8.copilot.guardrail_rules import system_rule

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        forged = {**system_rule("email"), "state": "auto", "scope": {"connection": "email"}}
        with pytest.raises(InvalidOperation):
            await create_proposal(db, _admin(tenant), [_set(agent.id, upsert=[forged])])


async def test_a_rule_the_systems_never_outranks_shows_as_overridden(
    app_session: AppSessionFactory,
) -> None:
    from oc8.api.v1.copilot_builder import builder_dto
    from oc8.copilot.builder import load_steps
    from oc8.copilot.builder_ops import flat_operations

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _book_keeping(db, tenant)
        ops = flat_operations(
            {
                "departmentId": str(office.department_id),
                "name": "Mara",
                "mission": "Beantwortet Mails.",
                "systems": ["email"],
                "rules": [
                    {
                        "id": "send",
                        "scope": {"connection": "email", "tool": "mail_send"},
                        "state": "approval",
                    }
                ],
            },
            # A frame that does not list email: its changes stay off.
            frame={"tools": {}},
        )
        proposal = await propose_as_admin(db, office, ops, now=NOW)
        card = await builder_dto(
            db,
            proposal,
            await load_steps(db, proposal),
            may_create=True,
            read_only=False,
            show_mission=True,
        )
    by_id = {r.id: r for r in card.rules}
    assert by_id["send"].overridden is True
    assert by_id["oc8-system-email-change"].overridden is False


def _texts_at(prefix: str, count: int) -> list[dict[str, Any]]:
    return [
        {"id": f"{prefix}{i}", "text": f"Unklar {prefix} {i}", "scope": {"connection": "email"}}
        for i in range(count)
    ]


async def test_one_interpreter_budget_for_a_whole_builder_proposal(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Several rule steps share one `MAX_INTERPRETED` and one deadline, so a
    long proposal never holds the savepoint and the audit lock for minutes."""
    import time

    from oc8.guardrails.status import MAX_INTERPRETED

    monkeypatch.setattr("oc8.copilot.guardrail_rules.INTERPRET_DEADLINE_S", 0.3)
    tenant = uuid.uuid4()
    calls: list[int] = []
    async with app_session(tenant) as db:
        office = await _book_keeping(db, tenant)
        ops = [
            *invoice_checker_ops(office),
            *(
                {"type": "agent.guardrails.set", "agentRef": "$new", "upsert": _texts_at(p, 4)}
                for p in ("a", "b", "c", "d")
            ),
        ]
        started = time.monotonic()
        with _slow(5, calls):
            proposal = await propose_as_admin(db, office, ops, now=NOW)
        took = time.monotonic() - started
        statuses = proposal.result[STATUSES_KEY]
    assert len(calls) <= MAX_INTERPRETED
    assert took < 3
    assert len(statuses) == 16
    assert {s["check"] for s in statuses.values()} == {"pending"}


async def test_one_interpreter_budget_for_a_whole_generic_proposal(
    app_session: AppSessionFactory,
) -> None:
    from oc8.guardrails.status import MAX_INTERPRETED

    tenant = uuid.uuid4()
    calls: list[int] = []
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        with _slow(0, calls):
            proposal = await create_proposal(
                db,
                _admin(tenant),
                [_set(agent.id, upsert=_texts_at(p, 4)) for p in ("a", "b", "c")],
            )
        statuses = proposal.result[STATUSES_KEY]
    assert len(calls) == MAX_INTERPRETED
    checks = [s["check"] for s in statuses.values()]
    assert checks.count("pending") == 12 - MAX_INTERPRETED


async def test_the_copilot_may_not_remove_oc8s_system_rule(app_session: AppSessionFactory) -> None:
    from oc8.copilot.guardrail_rules import copilot_rule_lines, system_rule

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        await _propose_and_apply(db, tenant, _set(agent.id, upsert=[system_rule("email")]))
        rule_id = system_rule("email")["id"]
        assert [r["id"] for r in agent.guardrails["rules"]] == [rule_id]
        for attempt in (
            lambda: create_proposal(db, _admin(tenant), [_set(agent.id, remove=[rule_id])]),
            lambda: apply_operation(db, tenant_id=tenant, data=_set(agent.id, remove=[rule_id])),
        ):
            with pytest.raises(InvalidOperation) as caught:
                await attempt()
            assert caught.value.reason == "rule_not_copilots"
        lines = await copilot_rule_lines(db, agent)
    assert all(rule_id not in line.split("|")[0] for line in lines if line.startswith("- "))
    assert any("set by oc8" in line for line in lines)


async def test_a_stored_system_rule_overrides_a_generic_proposal(
    app_session: AppSessionFactory,
) -> None:
    from oc8.copilot.guardrail_rules import system_rule

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        await _propose_and_apply(db, tenant, _set(agent.id, upsert=[system_rule("email")]))
        proposal = await create_proposal(
            db,
            _admin(tenant),
            [
                _set(
                    agent.id,
                    upsert=[
                        {
                            "id": "send",
                            "scope": {"connection": "email", "tool": "mail_send"},
                            "state": "approval",
                        }
                    ],
                )
            ],
        )
    assert proposal.result[STATUSES_KEY]["send"]["overridden"] is True


async def test_copilot_rule_lines_are_one_line_each(app_session: AppSessionFactory) -> None:
    from oc8.copilot.guardrail_rules import copilot_rule_lines

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _mail_agent(db, tenant)
        agent.guardrails = {
            "schema_version": 1,
            "basic": "ausgewogen",
            "rules": [
                {
                    "id": "a\nb",
                    "scope": {"connection": "email"},
                    "state": None,
                    "text": "x\ny",
                    "accepted": True,
                    "origin": "copilot",
                }
            ],
        }
        await db.flush()
        lines = await copilot_rule_lines(db, agent)
    assert lines and all("\n" not in line for line in lines)


async def test_one_agents_system_rule_does_not_override_anothers(
    app_session: AppSessionFactory,
) -> None:
    from oc8.copilot.guardrail_rules import system_rule

    tenant = uuid.uuid4()
    send = {"scope": {"connection": "email", "tool": "mail_send"}, "state": "approval"}
    async with app_session(tenant) as db:
        first = await _mail_agent(db, tenant)
        await _propose_and_apply(db, tenant, _set(first.id, upsert=[system_rule("email")]))
        second = await _mail_agent(db, tenant)
        proposal = await create_proposal(
            db,
            _admin(tenant),
            [
                _set(first.id, upsert=[{"id": "a-send", **send}]),
                _set(second.id, upsert=[{"id": "b-send", **send}]),
            ],
        )
    statuses = proposal.result[STATUSES_KEY]
    assert statuses["a-send"].get("overridden") is True
    assert not statuses["b-send"].get("overridden")


# -- open rule suggestions in agent_status --------------------------------------


async def _suggested_agent(db: Any, tenant: uuid.UUID, *, role: str) -> tuple[Any, Any, m.Agent]:
    from tests.agents.test_control_tools import (
        _assistant_and_task,
        _builtin_role,
        _human_behind,
    )
    from tests.learning.rule_fixtures import decided_card

    assistant, task = await _assistant_and_task(db, tenant)
    member = await _human_behind(db, tenant, task)
    member.role_id = (await _builtin_role(db, tenant, role)).id
    target = m.Agent(
        tenant_id=tenant,
        department_id=assistant.department_id,
        name="Nora",
        status="idle",
        definition={},
        presentation={},
    )
    db.add(target)
    await db.flush()
    anna = uuid.uuid4()
    db.add(
        m.RuleSuggestion(
            tenant_id=tenant,
            agent_id=target.id,
            connection="email",
            tool="mail_draft",
            tier="outward",
            pattern="up_to",
            bound=1900,
            proposal={
                "change": "new_rule",
                "field": {"source": "capa", "key": "value_eur"},
                "target": None,
            },
            evidence={
                "approved": 3,
                "rejected": 1,
                "highest_approved": "1940",
                "lowest_rejected": "2750",
                "approvers": {str(anna): 3},
                "approvals": [await decided_card(db, target)],
            },
            marker="m",
        )
    )
    await db.flush()
    return assistant, task, target


async def _status_of(db: Any, tenant: uuid.UUID, assistant: Any, task: Any, target: m.Agent) -> str:
    from tests.agents.test_control_tools import _agent_status

    outcome = await _agent_status(db, tenant, assistant, task, {"agent_id": str(target.id)})
    return str(outcome.output)


async def test_agent_status_mentions_open_suggestions_to_an_editor(
    app_session: AppSessionFactory,
) -> None:
    from oc8.authz.permissions import ORG_ADMIN

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assistant, task, target = await _suggested_agent(db, tenant, role=ORG_ADMIN)
        db.add(m.OrgMember(tenant_id=tenant, subject="anna", subject_uuid=uuid.uuid4()))
        out = await _status_of(db, tenant, assistant, task, target)
    assert "Suggestions learned from approvals" in out
    assert "up to €1,900" in out
    assert "3 approved, 1 rejected" in out
    assert "outward" in out
    assert "Anna" not in out
    for leaked in ("1940", "2750", "2,750", "1,940"):
        assert leaked not in out


async def test_agent_status_hides_suggestions_from_a_non_editor(
    app_session: AppSessionFactory,
) -> None:
    from oc8.authz.permissions import OPERATOR

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assistant, task, target = await _suggested_agent(db, tenant, role=OPERATOR)
        out = await _status_of(db, tenant, assistant, task, target)
    assert "Nora" in out
    assert "Suggestions learned" not in out


async def test_agent_status_hides_suggestions_while_learning_is_off(
    app_session: AppSessionFactory,
) -> None:
    from oc8.authz.permissions import ORG_ADMIN

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assistant, task, target = await _suggested_agent(db, tenant, role=ORG_ADMIN)
        target.learn_from_outcomes = False
        await db.flush()
        out = await _status_of(db, tenant, assistant, task, target)
    assert "Suggestions learned" not in out


def test_the_copilot_has_no_way_to_accept_a_suggestion() -> None:
    import json

    from oc8.agent.control_tools import CONTROL_TOOL_NAMES
    from oc8.copilot import builder_ops, capabilities

    schema = json.dumps(capabilities._OPERATIONS.json_schema()).lower()
    source = Path(builder_ops.__file__).read_text(encoding="utf-8").lower()
    assert not [n for n in CONTROL_TOOL_NAMES if "suggestion" in n]
    assert "suggestion" not in schema
    assert "suggestion" not in source
