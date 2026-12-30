"""The Copilot and Stage 2 of an agent's rules: it proposes own actions and
record checks, the card shows them (the own action with its check, the
record rule waiting for its test with the read tool and the field it
compares), the person's click saves them through the one save path, and
nothing it proposes is accepted, loosened or read past the person."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.auth import Principal
from oc8.copilot.capabilities import InvalidOperation
from oc8.copilot.guardrail_rules import (
    OWN_ACTIONS_KEY,
    RULE_REFUSALS,
    STATUSES_KEY,
    BatchRefused,
    RuleBatch,
    RuleInput,
    copilot_rule_lines,
    own_action_cards,
    prepare_batches,
    record_fields_text,
    rule_cards,
)
from oc8.copilot.guardrail_words import REASON_WORDS, reason_words
from oc8.copilot.proposals import apply_proposal, create_proposal
from oc8.guardrails.evaluate import in_effect
from oc8.guardrails.model import GuardrailRule, OwnAction, parse_guardrails, rule_hash
from oc8.guardrails.status import agent_catalog, check_rule, own_actions_of
from oc8.guardrails.tightening import rules_loosenings, snapshot
from tests.api.test_agent_guardrails_stage2_api import (
    CONFIRM,
    CONFIRM_ID,
    LISTING,
    ODOO,
    SNAKE_CHECK_PATH,
)
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


@pytest.fixture
def _odoo(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The shipped capas, and a live Odoo session listing `LISTING`."""
    from oc8.agent import mcp_pool
    from oc8.config import get_settings

    monkeypatch.setenv("OC8_CAPAS_PATH", str(Path(__file__).resolve().parents[3] / "capas"))
    monkeypatch.setattr(mcp_pool, "warm_tools", lambda *_a, **_k: list(LISTING))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _fresh_budget(redis_url: str) -> Iterator[None]:
    # The budget is kept in Redis (`setup_audit.take_setup_read`): request
    # `redis_url` so it is this session's container, not the compose Redis.
    # Every test seeds its own organisation and agent, so their keys differ.
    from oc8.guardrails import setup_audit

    setup_audit._setup_reads.clear()
    yield
    setup_audit._setup_reads.clear()


def _admin(tenant: uuid.UUID) -> Principal:
    return Principal(subject="admin", tenant_id=tenant, role="org_admin")


async def _odoo_agent(
    db: Any, tenant: uuid.UUID, guardrails: dict[str, Any] | None = None
) -> m.Agent:
    """A published agent whose department and narrowing have Odoo, and the
    Odoo connection the capa created."""
    dept = m.Department(tenant_id=tenant, name=f"D-{uuid.uuid4().hex[:6]}", frame={"tools": {}})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Vera",
        narrowing={"tools": {"odoo": ODOO}},
        definition={"oc8_agent": 1},
        guardrails=guardrails or {"schema_version": 1, "basic": "ausgewogen", "rules": []},
    )
    db.add(agent)
    db.add(
        m.McpConnection(
            tenant_id=tenant,
            name="odoo",
            server_url="",
            transport="stdio",
            config={"_plugin_name": "odoo_mcp", "_connection_key": "primary"},
        )
    )
    await db.flush()
    await publish_version(db, agent, origin="system")
    return agent


def _set(agent_id: uuid.UUID, **fields: Any) -> dict[str, Any]:
    return {"type": "agent.guardrails.set", "agentId": str(agent_id), **fields}


def _own_rule(rule_id: str = "confirm", state: str = "approval") -> dict[str, Any]:
    return {
        "id": rule_id,
        "scope": {"connection": "odoo", "tool": "update_record", "own_action": CONFIRM_ID},
        "state": state,
    }


def _record_rule(rule_id: str = "big", then: str = "approval") -> dict[str, Any]:
    return {
        "id": rule_id,
        "scope": {"connection": "odoo", "tool": "update_record"},
        "state": None,
        "conditions": [
            {
                "field": {"source": "record", "check_path": SNAKE_CHECK_PATH},
                "type": "number",
                "op": "gt",
                "value": 1000,
                "then": then,
            }
        ],
    }


async def _operation(db: Any, proposal_id: uuid.UUID) -> Any:
    from oc8.copilot.models import CopilotOperation

    [row] = (
        await db.execute(
            select(CopilotOperation).where(CopilotOperation.proposal_id == proposal_id)
        )
    ).scalars()
    return row


# -- proposing ------------------------------------------------------------------------


async def test_copilot_proposes_own_action_and_rule(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        before = json.loads(json.dumps(agent.guardrails))
        proposal = await create_proposal(
            db, _admin(tenant), [_set(agent.id, own_actions=[CONFIRM], upsert=[_own_rule()])]
        )
        row = await _operation(db, proposal.id)
        await db.refresh(agent)
        stored_now = agent.guardrails
    own = proposal.result[OWN_ACTIONS_KEY][CONFIRM_ID]
    assert own["check"] == "checkable"
    assert own["label"] == "Angebote bestätigen"
    [card] = own_action_cards(row.configuration["own_actions"], proposal.result[OWN_ACTIONS_KEY])
    assert card["label"] == "Angebote bestätigen"
    assert card["check"] == "checkable"
    assert card["understood_as"]["de"].startswith("Angebote bestätigen: update_record mit ")
    rule = proposal.result[STATUSES_KEY]["confirm"]
    assert rule["check"] == "checkable"
    # Named by the own action, never by the generic tool.
    assert rule["understoodAs"]["de"].startswith("Angebote bestätigen (")
    assert rule["understoodAs"]["en"].startswith("Angebote bestätigen (")
    # Nothing is saved before the person's click.
    assert stored_now == before


async def test_click_saves_own_action_and_accepts_rule(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        proposal = await create_proposal(
            db, _admin(tenant), [_set(agent.id, own_actions=[CONFIRM], upsert=[_own_rule()])]
        )
        assert (await apply_proposal(db, proposal.id, _admin(tenant))).status == "applied"
        await db.refresh(agent)
        gs = parse_guardrails(agent.guardrails, strict=True)
    assert [a.model_dump(mode="json") for a in gs.own_actions] == [CONFIRM]
    [rule] = [r for r in gs.rules if r.id == "confirm"]
    assert rule.accepted is True
    assert rule.origin == "copilot"
    assert rule.scope.own_action == CONFIRM_ID


async def test_a_model_supplied_own_action_id_is_never_trusted(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    tenant = uuid.uuid4()
    forged = {**CONFIRM, "match": {"model": "sale.order", "values.state": "cancel"}}
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        with pytest.raises(InvalidOperation):
            await create_proposal(db, _admin(tenant), [_set(agent.id, own_actions=[forged])])


async def test_copilot_record_rule_is_pending_until_tested(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.guardrails.status._spawn", lambda _job: None)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        proposal = await create_proposal(
            db, _admin(tenant), [_set(agent.id, upsert=[_record_rule()])]
        )
        row = await _operation(db, proposal.id)
        found = proposal.result[STATUSES_KEY]["big"]
        [card] = rule_cards(
            [RuleInput.model_validate(r) for r in row.configuration["upsert"]],
            proposal.result[STATUSES_KEY],
        )
        assert (await apply_proposal(db, proposal.id, _admin(tenant))).status == "applied"
        await db.refresh(agent)
        gs = parse_guardrails(agent.guardrails, strict=True)
        catalog = await agent_catalog(db, agent)
        [rule] = [r for r in gs.rules if r.id == "big"]
        status = check_rule(rule, catalog, own_actions_of(gs))
        row_status = (
            await db.execute(
                select(m.AgentGuardrailRuleStatus).where(
                    m.AgentGuardrailRuleStatus.agent_id == agent.id,
                    m.AgentGuardrailRuleStatus.rule_id == "big",
                    m.AgentGuardrailRuleStatus.rule_hash == rule_hash(rule),
                )
            )
        ).scalar_one()
    assert found["check"] == "pending"
    assert found["reason"] == "test_pending"
    assert card["check"] == "pending"
    assert card["reason_words"]["de"].startswith("Wird getestet")
    # The card shows how oc8 checks it: the read tool and the whole field.
    [path] = card["check_paths"]
    assert path["read_tool"] == "get_record"
    assert path["read_tool_label"]
    assert path["field"] == "record.amount_total"
    assert rule.accepted and rule.origin == "copilot"
    assert status.check == "pending" and status.detail["reason"] == "test_pending"
    assert row_status.check == "pending"
    assert not in_effect(rule, status)


async def test_copilot_cannot_remove_a_persons_own_action(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    person = {**_own_rule("persons"), "accepted": True, "origin": "user"}
    stored = {
        "schema_version": 1,
        "basic": "ausgewogen",
        "rules": [person],
        "own_actions": [CONFIRM],
    }
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant, guardrails=stored)
        catalog = await agent_catalog(db, agent)
        held = parse_guardrails(agent.guardrails, strict=False)
        with pytest.raises(BatchRefused) as removed:
            await prepare_batches(
                [RuleBatch([], catalog, held=held, remove=[CONFIRM_ID])],
                tenant_id=tenant,
                internal=[],
            )
        renamed = OwnAction.model_validate({**CONFIRM, "label": "Etwas anderes"})
        with pytest.raises(BatchRefused) as changed:
            await prepare_batches(
                [RuleBatch([], catalog, own_actions=[renamed], held=held)],
                tenant_id=tenant,
                internal=[],
            )
        with pytest.raises(InvalidOperation) as through_proposal:
            await create_proposal(db, _admin(tenant), [_set(agent.id, remove=[CONFIRM_ID])])
        await db.refresh(agent)
        assert agent.guardrails == stored
    assert removed.value.code == "rule_not_copilots"
    assert changed.value.code == "rule_not_copilots"
    assert through_proposal.value.reason == "rule_not_copilots"


async def test_copilot_removes_its_own_unused_own_action(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        first = await create_proposal(
            db, _admin(tenant), [_set(agent.id, own_actions=[CONFIRM], upsert=[_own_rule()])]
        )
        await apply_proposal(db, first.id, _admin(tenant))
        second = await create_proposal(
            db, _admin(tenant), [_set(agent.id, remove=["confirm", CONFIRM_ID])]
        )
        await apply_proposal(db, second.id, _admin(tenant))
        await db.refresh(agent)
        gs = parse_guardrails(agent.guardrails, strict=True)
    assert gs.own_actions == []
    assert [r.id for r in gs.rules if r.id == "confirm"] == []


def test_copilot_cannot_ack_risk_on_own_action() -> None:
    with pytest.raises(ValidationError):
        RuleInput.model_validate({**_own_rule(state="auto"), "risk_acknowledged": True})


async def test_an_own_action_that_cannot_fire_is_refused(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    from oc8.guardrails.model import own_action_id

    match = {"values": "sale"}  # an object in the schema: never this scalar
    broken = {
        "id": own_action_id("odoo", "update_record", match),
        "label": "Kaputt",
        "connection": "odoo",
        "tool": "update_record",
        "match": match,
    }
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        with pytest.raises(InvalidOperation) as refused:
            await create_proposal(db, _admin(tenant), [_set(agent.id, own_actions=[broken])])
    assert refused.value.reason == "match_not_in_schema"


# -- the confirmation grant -------------------------------------------------------------


async def test_a_loosening_copilot_rule_breaks_the_grant_like_any_other(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Applied on the person's click, a record condition that lets calls run
    on their own, or an own action set to `auto`, is a loosening the
    confirmation grant judges exactly as a person's: it breaks."""
    monkeypatch.setattr("oc8.guardrails.status._spawn", lambda _job: None)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        confirmed = snapshot(parse_guardrails(agent.guardrails, strict=True))
        proposal = await create_proposal(
            db,
            _admin(tenant),
            [
                _set(
                    agent.id,
                    own_actions=[CONFIRM],
                    upsert=[_record_rule(then="auto"), _own_rule(state="auto")],
                )
            ],
        )
        assert (await apply_proposal(db, proposal.id, _admin(tenant))).status == "applied"
        await db.refresh(agent)
        gs = parse_guardrails(agent.guardrails, strict=True)
        only_record = gs.model_copy(update={"rules": [r for r in gs.rules if r.id == "big"]})
        only_own = gs.model_copy(update={"rules": [r for r in gs.rules if r.id == "confirm"]})
    assert rules_loosenings(confirmed, snapshot(only_record)) == ["rules:odoo"]
    assert rules_loosenings(confirmed, snapshot(only_own)) == ["rules:odoo"]


# -- text on an own action ----------------------------------------------------------------


async def test_text_on_an_own_action_is_worded_with_its_label(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    tenant = uuid.uuid4()
    text_rule = {
        "id": "ask",
        "text": "nur mit Freigabe",
        "scope": {"connection": "odoo", "tool": "update_record", "own_action": CONFIRM_ID},
    }
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        proposal = await create_proposal(
            db, _admin(tenant), [_set(agent.id, own_actions=[CONFIRM], upsert=[text_rule])]
        )
        row = await _operation(db, proposal.id)
    [stored] = row.configuration["upsert"]
    found = proposal.result[STATUSES_KEY]["ask"]
    assert stored["scope"]["own_action"] == CONFIRM_ID
    assert stored["state"] == "approval"
    assert found["check"] == "checkable"
    assert found["understoodAs"]["de"] == "Angebote bestätigen (odoo): mit Freigabe"


# -- the read-only operations --------------------------------------------------------------


async def test_record_fields_op_reads_nothing_into_the_rules(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        before = json.loads(json.dumps(agent.guardrails))
        one = await record_fields_text(
            db,
            agent,
            connection="odoo",
            tool="update_record",
            entity="account.move",
            field="amount_total",
        )
        listed = await record_fields_text(
            db, agent, connection="odoo", tool="update_record", entity="account.move", field=None
        )
        await db.refresh(agent)
        after = agent.guardrails
    # The check path a rule on that field would read with: no record data.
    assert "<record_fields" in one
    assert '"read_tool": "get_record"' in one
    assert '"field": "record.amount_total"' in one
    assert '"call_guard": {"model": "account.move"}' in one
    # The Odoo seam lists no fields: the Copilot asks the person instead.
    assert "lists no fields" in listed
    assert after == before


async def test_a_copilot_read_over_budget_names_the_wait(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.guardrails import setup_audit

    async def _wait(**_k: Any) -> int:
        return 23

    monkeypatch.setattr(setup_audit, "take_setup_read", _wait)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        out = await record_fields_text(
            db, agent, connection="odoo", tool="update_record", entity="account.move", field=None
        )
    assert out.startswith("ERROR: too many reads")
    assert "in 23 seconds" in out


# -- wording ------------------------------------------------------------------------------


_NEW_REASONS = (
    "unknown_own_action",
    "match_not_in_schema",
    "read_tool_not_declared",
    "check_path_not_declared",
    "record_path_mismatch",
    "check_path_unguarded",
    "read_tool_not_offered",
    "record_scope_unsupported",
    "test_pending",
    "test_failed",
    "limit_scope_unsupported",
    "kind_not_of_tool",
)


def test_every_new_reason_has_german_and_english_words() -> None:
    for reason in _NEW_REASONS:
        de, en = REASON_WORDS[reason]
        assert de and en and de != en, reason
    for problem in (
        "not_declared",
        "through_list",
        "not_an_object",
        "not_in_enum",
        "wrong_type",
        "overlapping_paths",
    ):
        said = reason_words({"reason": "match_not_in_schema", "problem": problem, "path": "x.y"})
        assert said is not None and "x.y" in said["de"] and "x.y" in said["en"], problem
    from oc8.copilot.guardrail_words import TEST_FAILURE_WORDS
    from oc8.guardrails.status import TEST_FAILURES

    # Every failure a test can end with is worded, and nothing that is not one.
    assert set(TEST_FAILURE_WORDS) == set(TEST_FAILURES)
    for failure in sorted(TEST_FAILURES):
        said = reason_words({"reason": "test_failed", "failure": failure})
        generic = reason_words({"reason": "test_failed"})
        assert said is not None and said != generic, failure
    # The pending reasons the card shows.
    for reason in ("schema_unknown", "catalog_unknown"):
        said = reason_words({"reason": reason})
        assert said is not None and said["de"] and said["en"] and said["de"] != said["en"]


def test_every_new_refusal_is_explained_to_the_copilot() -> None:
    from oc8.copilot.builder_notice import REASONS

    for reason in (
        "unknown_own_action",
        "match_not_in_schema",
        "read_tool_not_declared",
        "check_path_not_declared",
        "record_path_mismatch",
        "check_path_unguarded",
        "read_tool_not_offered",
        "record_scope_unsupported",
        "limit_scope_unsupported",
        "kind_not_of_tool",
    ):
        assert RULE_REFUSALS[reason], reason
        assert REASONS[reason], reason
    # F17: no wording for a refusal nothing raises any more.
    assert "stage_not_available" not in RULE_REFUSALS
    assert "stage_not_available" not in REASONS


async def test_the_copilot_reads_back_status_and_reason_never_evidence(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    rule = {**_record_rule(), "accepted": True, "origin": "copilot"}
    stored = {"schema_version": 1, "basic": "ausgewogen", "rules": [rule]}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant, guardrails=stored)
        parsed = GuardrailRule.model_validate(rule)
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant,
                agent_id=agent.id,
                rule_id="big",
                rule_hash=rule_hash(parsed),
                check="uncheckable",
                detail={"reason": "test_failed", "failure": "id_mismatch"},
                check_path={
                    "conditions": [
                        {"index": 0, "read_tool": "get_record", "example_id": 412, "value": 3240.0}
                    ]
                },
            )
        )
        await db.flush()
        lines = await copilot_rule_lines(db, agent)
    [line] = lines
    assert "| uncheckable (test_failed: id_mismatch) |" in line
    assert "3240" not in line and "412" not in line


# -- the guardrail_setup tool ---------------------------------------------------------------


def _assistant() -> m.Agent:
    return m.Agent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        name="Copilot",
        is_tenant_assistant=True,
        is_team_lead=True,
    )


@pytest.mark.parametrize("door", ["web", "messenger", "followup", None])
def test_guardrail_setup_is_offered_on_the_web_door_only(door: str | None) -> None:
    from oc8.agent.control_tools import offered_tools

    common: dict[str, Any] = {"assigned_skills": [], "active_skills": [], "mcp_tools": []}
    names = {t.name for t in offered_tools(_assistant(), copilot_door=door, **common)}
    assert ("guardrail_setup" in names) is (door == "web")


async def _setup_call(db: Any, office: Any, seat: Any, *, door: str = "web", **args: Any) -> str:
    from oc8.copilot.builder_tools import execute_builder_tool
    from oc8.modelrouter import ToolCall

    run = m.AgentRun(
        tenant_id=office.tenant,
        agent_id=office.assistant_id,
        source="chat",
        state="running",
        task_id=seat.task_id,
        context={
            "chat_session_id": str(seat.session_id),
            "door": door,
            "originating_operator": seat.subject,
            "for_member": str(seat.member_id),
            "operator_role": "org_admin" if seat is office.admin else "member",
            "task": "Regeln für Vera",
        },
    )
    db.add(run)
    await db.flush()
    task = await db.get(m.Task, seat.task_id)
    assistant = await db.get(m.Agent, office.assistant_id)
    outcome = await execute_builder_tool(
        db,
        tenant_id=office.tenant,
        agent=assistant,
        task=task,
        tc=ToolCall(id="t", name="guardrail_setup", arguments=args),
        run_id=run.id,
    )
    assert outcome is not None
    return str(outcome.output)


async def test_guardrail_setup_answers_only_who_may_change_the_agents_rules(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    from tests.copilot.builder_helpers import builder_office

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        conn = (
            await db.execute(select(m.McpConnection).where(m.McpConnection.tenant_id == tenant))
        ).scalar_one()
        # The connection key the Odoo capa's manifest declares its seam under.
        conn.config = {**conn.config, "_connection_key": "primary"}
        vera = m.Agent(
            tenant_id=tenant,
            department_id=office.department_id,
            name="Vera",
            narrowing={"tools": {"odoo": ODOO}},
            definition={"oc8_agent": 1},
            guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": []},
        )
        db.add(vera)
        await db.flush()
        args = {
            "op": "agent.guardrails.record_fields",
            "agent_id": str(vera.id),
            "connection": "odoo",
            "tool": "update_record",
            "entity": "account.move",
            "field": "amount_total",
        }
        admin = await _setup_call(db, office, office.admin, **args)
        viewer = await _setup_call(db, office, office.employee, **args)
        messenger = await _setup_call(db, office, office.admin, door="messenger", **args)
        unknown = await _setup_call(db, office, office.admin, op="agent.guardrails.set")
        await db.refresh(vera)
        assert vera.guardrails == {"schema_version": 1, "basic": "ausgewogen", "rules": []}
    assert '"field": "record.amount_total"' in admin
    assert viewer.startswith("ERROR")
    assert messenger.startswith("ERROR")
    assert unknown.startswith("ERROR")


def test_the_interpreter_never_widens_an_own_action_hint() -> None:
    """The interpreter's model cannot name an own action, so its reading of
    text on one is on the generic tool: wider, never accepted as it is."""
    from oc8.copilot.guardrail_interpret import _within
    from oc8.guardrails.model import RuleScope

    hint = RuleScope(connection="odoo", tool="update_record", own_action=CONFIRM_ID)
    assert not _within(RuleScope(connection="odoo", tool="update_record"), hint, [])
    assert _within(hint, hint, [])


# -- fix round 1 --------------------------------------------------------------------------


def _model_rule(answer: dict[str, Any]) -> Any:
    from unittest.mock import patch

    from oc8.modelrouter.types import CompletionResult, ToolCall, Usage

    async def _complete(db: Any, router: Any, **kwargs: Any) -> CompletionResult:
        return CompletionResult(
            text="",
            tool_calls=[ToolCall(id="c", name="set_rule", arguments=answer)],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="anthropic",
            model="claude-haiku",
        )

    return patch("oc8.copilot.guardrail_interpret.complete_with_fallback", _complete)


@pytest.mark.parametrize(
    ("tool", "limit", "own"),
    [("update_record", None, True), ("create_record", None, False)],
)
async def test_the_background_reading_puts_own_action_text_on_the_own_action(
    app_session: AppSessionFactory, _odoo: None, tool: str, limit: Any, own: bool
) -> None:
    """Text on an own action the parser cannot read goes to the model, which
    knows tools, not own actions: its reading for the own action's tool is
    put back on the own action. Any other reading is not understood."""
    from oc8.guardrails.instant import RuleDraft
    from oc8.guardrails.status import interpret_pending

    text_rule = {
        "id": "t1",
        "scope": {"connection": "odoo", "tool": "update_record", "own_action": CONFIRM_ID},
        "state": None,
        "text": "Nur nach Rücksprache mit Vera",
    }
    stored = {
        "schema_version": 1,
        "basic": "ausgewogen",
        "rules": [text_rule],
        "own_actions": [CONFIRM],
    }
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id = (await _odoo_agent(db, tenant, guardrails=stored)).id
    answer = {
        "scope": {"connection": "odoo", "tool": tool},
        "state": "approval",
        "understood_as_de": "x",
        "understood_as_en": "x",
    }
    with _model_rule(answer):
        found = await interpret_pending(tenant, agent_id)
    [draft] = found.values()
    if not own:
        assert draft == "not_understood"
        return
    assert isinstance(draft, RuleDraft) and draft.via == "model"
    assert draft.rule.id == "t1"
    assert draft.rule.scope.own_action == CONFIRM_ID
    assert draft.understood_as_de.startswith("Angebote bestätigen (")


async def test_guardrail_setup_refuses_a_personal_agent(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    """As `agent.guardrails.set` does (`refuse_personal_agent`): even its
    owner gets no Copilot setup for a personal agent."""
    from oc8.departments.personal import get_or_create_personal_department
    from tests.copilot.builder_helpers import builder_office

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        member = await db.get(m.OrgMember, office.admin.member_id)
        assert member is not None
        dept = await get_or_create_personal_department(db, member=member)
        mine = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Mia",
            narrowing={"tools": {"odoo": ODOO}},
            definition={},
            guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": []},
        )
        db.add(mine)
        await db.flush()
        # The owner may edit their personal agent everywhere else: only the
        # personal-department rule refuses it here.
        from oc8.api.deps import agent_write_allowed
        from oc8.authz.authority import authority_for_member
        from oc8.authz.scope import scope_for_member

        scope = await scope_for_member(db, member, token_role="org_admin")
        authority = await authority_for_member(db, member, token_role="org_admin")
        assert agent_write_allowed(
            kind=dept.kind, department_id=dept.id, scope=scope, authority=authority
        )
        out = await _setup_call(
            db,
            office,
            office.admin,
            op="agent.guardrails.record_fields",
            agent_id=str(mine.id),
            connection="odoo",
            tool="update_record",
            field="amount_total",
        )
    assert out == "ERROR: no agent whose rules this person may change has that id"


async def test_a_copilot_setup_read_is_audited_even_when_refused_and_rolled_back(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    from oc8.guardrails.setup_audit import SETUP_READ_AUDIT
    from tests.api.test_agent_guardrails_stage2_api import _audits

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        agent_id = agent.id
    async with app_session(tenant) as db:
        held = await db.get(m.Agent, agent_id)
        assert held is not None
        agent = held
        common: dict[str, Any] = {"entity": None, "field": None, "operator": "ada"}
        elsewhere = await record_fields_text(
            db, agent, connection="email", tool="mail_send", **common
        )
        no_tool = await record_fields_text(db, agent, connection="odoo", tool="nope", **common)
        await db.rollback()  # the turn failed later: the audit stays
    events = await _audits(app_session, tenant, SETUP_READ_AUDIT)
    assert elsewhere.startswith("ERROR") and no_tool.startswith("ERROR")
    assert [(e.resource["outcome"], e.resource["via"]) for e in events] == [
        ("unknown_connection", "copilot"),
        ("unknown_tool", "copilot"),
    ]
    assert {(e.responsible_type, e.responsible_id) for e in events} == {("operator", "ada")}


async def test_an_unexpected_error_in_a_copilot_setup_read_is_audited(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.guardrails.setup_audit import SETUP_READ_AUDIT
    from tests.api.test_agent_guardrails_stage2_api import _audits

    async def _broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr("oc8.guardrails.record_source.field_options_read", _broken)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id = (await _odoo_agent(db, tenant)).id
    with pytest.raises(RuntimeError):
        async with app_session(tenant) as db:
            agent = await db.get(m.Agent, agent_id)
            assert agent is not None
            await record_fields_text(
                db, agent, connection="odoo", tool="update_record", entity=None, field=None
            )
    [event] = await _audits(app_session, tenant, SETUP_READ_AUDIT)
    assert event.resource["outcome"] == "internal_error"


# -- fix round 2: own-action text while the tool listing is unknown ---------------------------


@pytest.fixture
def _cold_listing(_odoo: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Odoo's actions are known (its manifest), its live tool listing is not."""
    from oc8.agent import mcp_pool

    monkeypatch.setattr(mcp_pool, "warm_tools", lambda *_a, **_k: None)


def _own_text_set(text: str) -> dict[str, Any]:
    rule = {
        "id": "t1",
        "scope": {"connection": "odoo", "tool": "update_record", "own_action": CONFIRM_ID},
        "state": None,
        "text": text,
    }
    return {"schema_version": 1, "basic": "ausgewogen", "rules": [rule], "own_actions": [CONFIRM]}


async def test_own_action_text_waits_for_the_listing_in_the_background(
    app_session: AppSessionFactory, _cold_listing: None
) -> None:
    """Read, but its own action cannot be checked yet: no answer for now
    (the next refresh reads it again), never `not_understood` for good."""
    from oc8.guardrails.status import interpret_pending

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id = (await _odoo_agent(db, tenant, guardrails=_own_text_set("nie"))).id
    answer = {
        "scope": {"connection": "odoo", "tool": "update_record"},
        "state": "never",
        "understood_as_de": "x",
        "understood_as_en": "x",
    }
    # Whichever reads it -- the parser, else the model -- it waits.
    with _model_rule(answer):
        found = await interpret_pending(tenant, agent_id)
    assert list(found.values()) == [None]


async def test_onto_own_action_never_widens_while_the_listing_is_unknown(
    app_session: AppSessionFactory, _cold_listing: None
) -> None:
    from oc8.guardrails.instant import RuleDraft, onto_own_action
    from oc8.guardrails.model import RuleLimit, RuleScope

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _odoo_agent(db, tenant)
        catalog = await agent_catalog(db, agent)
    hint = RuleScope(connection="odoo", tool="update_record", own_action=CONFIRM_ID)
    own = [OwnAction.model_validate(CONFIRM)]

    def _draft(**rule: Any) -> RuleDraft:
        made = GuardrailRule.model_validate({"id": "d", "state": "never", **rule})
        return RuleDraft(
            rule=made, understood_as_de="x", understood_as_en="x", via="instant", hints=()
        )

    on_tool = _draft(scope={"connection": "odoo", "tool": "update_record"})
    moved = onto_own_action(on_tool, hint, catalog, own)
    assert moved is not None and moved.rule.scope == hint
    status = check_rule(moved.rule, catalog, own)
    assert (status.check, status.detail.get("reason")) == ("pending", "schema_unknown")
    wider = _draft(scope={"connection": "odoo"})
    assert onto_own_action(wider, hint, catalog, own) is None
    limited = _draft(
        scope={"connection": "odoo", "tool": "update_record"},
        limit=RuleLimit(max=5, per="day").model_dump(),
    )
    assert onto_own_action(limited, hint, catalog, own) is None


def test_a_rule_read_from_words_on_one_action_carries_no_kind() -> None:
    """Every call of it is of that kind, which says nothing more there."""
    from oc8.copilot.guardrail_rules import RuleInput, _read
    from oc8.guardrails.instant import RuleDraft
    from tests.guardrails.test_instant import _catalog

    def read(kind: str) -> RuleInput:
        scope = {"connection": "email", "tool": "mail_send", "kind": kind}
        item = RuleInput.model_validate(
            {"id": "r1", "scope": {"connection": "email"}, "text": "frag mich", "state": None}
        )
        rule = RuleInput.model_validate({"id": "r1", "scope": scope, "state": "approval"})
        draft = RuleDraft(rule.rule(accepted=False), "de", "en", "model")
        return _read(item, draft, _catalog("mail"), [])[0]

    assert (read("outward").scope.tool, read("outward").scope.kind) == ("mail_send", None)
    assert read("delete").scope.kind == "delete", "never made to apply where it did not"


def test_a_rule_read_from_words_keeps_the_kind_of_an_action_with_several() -> None:
    """Without it, a rule on what goes outward would hold the notes too. The
    card names the kind, so the rule can be sent."""
    from oc8.copilot.builder import _rule_is_shown
    from oc8.copilot.guardrail_rules import RuleInput, _read
    from oc8.guardrails.instant import RuleDraft, understood_as
    from tests.guardrails.test_status import _shipped

    def read(kind: str) -> RuleInput:
        scope = {"connection": "odoo", "tool": "post_message", "kind": kind}
        item = RuleInput.model_validate(
            {"id": "r1", "scope": {"connection": "odoo"}, "text": "frag mich", "state": None}
        )
        rule = RuleInput.model_validate({"id": "r1", "scope": scope, "state": "approval"}).rule(
            accepted=False
        )
        said = understood_as(rule, [_shipped()])
        return _read(item, RuleDraft(rule, *said, "model"), [_shipped()], [])[0]

    outward = read("outward")
    assert outward.scope.kind == "outward"
    assert "nur was nach außen geht" in (outward.understood_as or "")
    assert _rule_is_shown(outward)
    assert read("change").scope.kind is None
