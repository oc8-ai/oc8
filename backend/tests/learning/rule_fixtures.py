"""Shared pieces of the rule-learning tests: an agent with one connection,
its rules published, a run pinned to the published version, and the card
that run's held call raised (adapted from `tests/guardrails/test_card_rule.py`)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.auth.principal import Principal
from oc8.authz.scope import HumanActor, scope_for_principal, subject_uuid_for
from tests.conftest import AppSessionFactory

MAIL = {"enabled": True, "read": True, "modify": True}
#: The compared value of a plain hold: the call's value in euros.
VALUE_EUR = {"source": "capa", "key": "value_eur"}


def warm_listing(
    monkeypatch: pytest.MonkeyPatch, *tools: str, annotations: dict[str, Any] | None = None
) -> None:
    """Every connection's listing warm, holding `tools` (with `annotations`).
    An outward signal, suggestion or accept needs one (`catalog.
    tiers_refuse_suggestion`)."""
    listing = [SimpleNamespace(name=t, parameters={}, annotations=annotations) for t in tools]
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: listing)


def rule_set(*rules: dict[str, Any], basic: str = "vorsichtig") -> dict[str, Any]:
    return {"schema_version": 1, "basic": basic, "rules": list(rules)}


@dataclass
class Office:
    tenant: uuid.UUID
    dept: uuid.UUID
    agent: m.Agent
    connection: m.McpConnection
    editor: uuid.UUID
    approver: uuid.UUID


async def office(
    db: AsyncSession, tenant: uuid.UUID, guardrails: dict[str, Any] | None = None
) -> Office:
    """One agent in its department with the `email` connection, its rules
    published; an editor and a department approver."""
    dept = m.Department(tenant_id=tenant, name="Support", frame={"tools": {"email": MAIL}})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        narrowing={"tools": {"email": MAIL}},
        definition={"oc8_agent": 1},
        guardrails=guardrails if guardrails is not None else rule_set(),
    )
    conn = m.McpConnection(
        tenant_id=tenant,
        name="email",
        server_url="",
        transport="stdio",
        config={"outward_tools": ["mail_send"], "destructive_tools": ["mail_delete"]},
        scopes={"read": ["mail_read"], "modify": ["mail_draft", "mail_send", "mail_delete"]},
    )
    editor = m.OrgMember(tenant_id=tenant, subject="ed", subject_uuid=subject_uuid_for("ed"))
    approver = m.OrgMember(tenant_id=tenant, subject="ap", subject_uuid=subject_uuid_for("ap"))
    db.add_all([agent, conn, editor, approver])
    await db.flush()
    db.add(
        m.OrgMemberDepartment(
            tenant_id=tenant,
            member_id=approver.id,
            department_id=dept.id,
            seat_role="dept_approver",
        )
    )
    await db.flush()
    await publish_version(db, agent, origin="system")
    return Office(tenant, dept.id, agent, conn, editor.id, approver.id)


async def actor(
    db: AsyncSession, office: Office, *, subject: str = "ap", via: str = "inbox"
) -> HumanActor:
    """The approver (a `dept_approver` seat), or the editor as an org admin."""
    role = "member" if subject == "ap" else "org_admin"
    principal = Principal(subject=subject, tenant_id=office.tenant, role=role)
    member, scope = await scope_for_principal(db, principal, upsert=True)
    assert member is not None
    return HumanActor(principal=principal, member=member, scope=scope, via=via)


async def held_run(
    db: AsyncSession,
    office: Office,
    *,
    source: str = "manual",
    context: dict[str, Any] | None = None,
) -> m.AgentRun:
    """A run parked on a held call, pinned to the agent's published version."""
    task = m.Task(
        tenant_id=office.tenant,
        department_id=office.dept,
        assigned_agent_id=office.agent.id,
        title="Angebot",
        state="waiting_for_approval",
    )
    db.add(task)
    await db.flush()
    run = m.AgentRun(
        tenant_id=office.tenant,
        agent_id=office.agent.id,
        agent_version_id=office.agent.current_version_id,
        task_id=task.id,
        source=source,
        state="waiting_for_approval",
        context=context if context is not None else {"task": "Angebot"},
    )
    db.add(run)
    await db.flush()
    return run


async def decided_card(db: AsyncSession, agent: m.Agent) -> str:
    """An approved call of a run of the agent's that read nothing marked, as a
    suggestion's evidence names it (`"approvals"`)."""
    task = m.Task(
        tenant_id=agent.tenant_id,
        department_id=agent.department_id,
        assigned_agent_id=agent.id,
        title="Angebot",
    )
    db.add(task)
    await db.flush()
    run = m.AgentRun(
        tenant_id=agent.tenant_id, agent_id=agent.id, task_id=task.id, state="done", context={}
    )
    db.add(run)
    await db.flush()
    card = m.ApprovalRequest(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        task_id=task.id,
        department_id=agent.department_id,
        action_type="tool_send",
        title="Draft",
        status="approved",
        payload={"run_id": str(run.id)},
    )
    db.add(card)
    await db.flush()
    return str(card.id)


async def held_card(
    db: AsyncSession,
    office: Office,
    run: m.AgentRun,
    *,
    tool: str = "mail_draft",
    tier: str = "write",
    source: str = "basic",
    rule_id: str | None = None,
    compared: dict[str, Any] | None = None,
    own_actions: list[str] | None = None,
    arguments: dict[str, Any] | None = None,
    connection_id: str | None = "office",
    action_type: str = "tool_send",
    status: str = "pending",
    direct_access: dict[str, Any] | None = None,
    recipients: dict[str, Any] | None = None,
) -> m.ApprovalRequest:
    """The card the run's held call of `tool` on `email` raised, as the
    runtimes store it (`card_guardrail`): compared on 1940 € unless told."""
    guardrail: dict[str, Any] = {
        "source": source,
        "rule_id": rule_id,
        "state": "approval",
        "compared": compared
        if compared is not None
        else {"field": dict(VALUE_EUR), "value": 1940.0},
        "connection": "email",
        "tool": tool,
    }
    if own_actions is not None:
        guardrail["own_actions"] = own_actions
    if recipients is not None:
        guardrail["recipients"] = recipients
    payload: dict[str, Any] = {
        "tool": tool,
        "arguments": arguments if arguments is not None else {"to": "x@kunde.de"},
        "run_id": str(run.id),
        "risk_tier": tier,
        "connection_id": str(office.connection.id) if connection_id == "office" else connection_id,
        "guardrail": guardrail,
    }
    if direct_access is not None:
        payload["direct_access"] = direct_access
    row = m.ApprovalRequest(
        tenant_id=office.tenant,
        agent_id=office.agent.id,
        task_id=run.task_id,
        department_id=office.dept,
        action_type=action_type,
        title=f"Nora wants to call {tool}",
        status=status,
        payload=payload,
    )
    db.add(row)
    await db.flush()
    return row


# -- pattern 3: a capa that declares its recipients ------------------------------------

_CAPA = "mailcapa"
SEND_FIELDS = ["to", "cc", "bcc"]


async def configure(app_session: AppSessionFactory, o: Office, **config: Any) -> None:
    """Set the connection's config keys (None removes one)."""
    async with app_session(o.tenant) as db:
        conn = await db.get(m.McpConnection, o.connection.id)
        assert conn is not None
        cfg = dict(conn.config or {})
        for k, v in config.items():
            if v is None:
                cfg.pop(k, None)
            else:
                cfg[k] = v
        conn.config = cfg


async def mail_capa(
    app_session: AppSessionFactory,
    o: Office,
    monkeypatch: pytest.MonkeyPatch,
    *,
    declared: dict[str, list[str]] | None = None,
    tool_labels: dict[str, Any] | None = None,
) -> None:
    """The connection made by a capa that declares the recipient fields of
    `mail_draft` and `mail_send` (`recipient_fields`), and `tool_labels` if
    given."""
    from oc8.capas import discovery

    manifest = SimpleNamespace(
        name="Mail",
        scopes={"read": ["mail_read"], "modify": ["mail_draft", "mail_send", "mail_delete"]},
        config={
            "recipient_fields": declared
            if declared is not None
            else {"mail_draft": SEND_FIELDS, "mail_send": SEND_FIELDS}
        },
        tool_labels=tool_labels or {},
        guardrail_attributes=[],
        selbststaendig_suggestions=(),
    )
    real = discovery.resolve_tool_pack_connection

    def _resolve(plugin: str, key: str) -> Any:
        return manifest if plugin == _CAPA else real(plugin, key)

    monkeypatch.setattr(discovery, "resolve_tool_pack_connection", _resolve)
    await configure(app_session, o, _plugin_name=_CAPA, _connection_key="mail")


def to_domains(*domains: str) -> dict[str, Any]:
    """A `held_card`'s keywords for a call to `domains`, compared on nothing."""
    return {"recipients": {"domains": sorted(domains)}, "compared": {}}
