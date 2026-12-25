"""`GET`/`PUT /agents/{id}/guardrails`, the action catalog and check the
hire wizard uses, and the retired guardrail routes."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.versioning import publish_version, version_payload
from oc8.auth import get_identity_provider
from oc8.authz.permissions import SEAT_VIEWER
from oc8.authz.scope import subject_uuid_for
from oc8.departments.personal import (
    ENABLED_KEY,
    FRAME_KEY,
    get_or_create_personal_department,
)
from oc8.guardrails.model import GuardrailRule, rule_hash
from oc8.main import create_app
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

MAIL = {"enabled": True, "read": True, "modify": True}
DEFAULT_SET = {"schema_version": 1, "basic": "ausgewogen", "rules": []}


@pytest.fixture
def _capas(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from oc8.config import get_settings

    monkeypatch.setenv("OC8_CAPAS_PATH", str(Path(__file__).resolve().parents[3] / "capas"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _h(tenant: uuid.UUID, subject: str = "admin", role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _seed(
    app_session: AppSessionFactory, *, guardrails: dict[str, Any] | None = None
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A tenant with a shared department, an agent that has `email`, the
    email connection and two members' mail domains."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Support", frame={"tools": {"email": MAIL}})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            narrowing={"tools": {"email": MAIL}},
            definition={"oc8_agent": 1},
            guardrails=guardrails or DEFAULT_SET,
        )
        db.add(agent)
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                name="email",
                server_url="",
                transport="stdio",
                config={
                    "_plugin_name": "email",
                    "_connection_key": "primary",
                    "destructive_tools": ["mail_delete"],
                },
            )
        )
        for subject, email in (
            ("a", "a@Firma.de"),
            ("b", "b@firma.de"),
            ("c", "c@tochter.de"),
            # A public provider is never internal.
            ("d", "d@gmail.com"),
            ("e", "e@gmx.net"),
        ):
            db.add(
                m.OrgMember(
                    tenant_id=tenant,
                    subject=subject,
                    subject_uuid=subject_uuid_for(subject),
                    email=email,
                )
            )
        await db.flush()
        await publish_version(db, agent, origin="system")
        return tenant, dept.id, agent.id


def _rule(rule_id: str, scope: dict[str, Any], state: Any = "never", **kw: Any) -> dict[str, Any]:
    return {"id": rule_id, "scope": scope, "state": state, "accepted": True, **kw}


def _set(*rules: dict[str, Any], basic: str = "ausgewogen") -> dict[str, Any]:
    return {"schemaVersion": 1, "basic": basic, "rules": list(rules)}


async def _events(app_session: AppSessionFactory, tenant: uuid.UUID, action: str) -> list[Any]:
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == action)))
            .scalars()
            .all()
        )


# -- read --------------------------------------------------------------------------


async def test_get_returns_basic_rules_actions_admin_rows(
    app_session: AppSessionFactory, _capas: None
) -> None:
    rule = _rule("r1", {"connection": "email", "tool": "mail_send"}, "approval")
    tenant, _dept, agent_id = await _seed(
        app_session, guardrails={"schema_version": 1, "basic": "vorsichtig", "rules": [rule]}
    )
    async with _http() as c:
        r = await c.get(f"/api/v1/agents/{agent_id}/guardrails", headers=_h(tenant))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["basic"] == "vorsichtig"
    assert body["mayEdit"] is True
    assert body["adminRows"] == []
    assert [x["id"] for x in body["rules"]] == ["r1"]
    assert body["rules"][0]["status"]["check"] == "pending"
    assert body["rules"][0]["status"]["inEffect"] is False
    [email] = body["actions"]
    assert email["connection"] == "email"
    by_tool = {a["tool"]: a for a in email["actions"]}
    assert by_tool["mail_send"]["state"] == "approval"
    assert by_tool["mail_delete"]["kind"] == "delete"
    assert by_tool["mail_delete"]["state"] == "approval"
    assert email["schemaKnown"] is False
    assert all(f["ref"]["source"] == "capa" for a in email["actions"] for f in a["fields"])


async def test_a_bulk_tools_row_is_never_milder_than_its_single_tools(
    app_session: AppSessionFactory, _capas: None
) -> None:
    rule = _rule("r1", {"connection": "email", "tool": "mail_send"}, "never")
    tenant, _dept, agent_id = await _seed(
        app_session, guardrails={"schema_version": 1, "basic": "selbststaendig", "rules": [rule]}
    )
    async with app_session(tenant) as db:
        conn = (await db.execute(select(m.McpConnection))).scalars().one()
        conn.config = {
            **conn.config,
            "bulk_tools": {
                "mail_mark_read": {"single": "mail_send", "items": "rows", "item_as": "values"}
            },
        }
    async with _http() as c:
        r = await c.get(f"/api/v1/agents/{agent_id}/guardrails", headers=_h(tenant))
    [email] = r.json()["actions"]
    by_tool = {a["tool"]: a for a in email["actions"]}
    for key in ("state", "stateSource", "ruleCount"):
        assert by_tool["mail_mark_read"][key] == by_tool["mail_send"][key], key
    assert (by_tool["mail_send"]["state"], by_tool["mail_send"]["ruleCount"]) == ("never", 1)
    assert by_tool["mail_move"]["state"] == "auto"


async def test_personal_agent_shows_the_admins_rows_locked(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    frame = {
        "mail": {
            "enabled": True,
            "read": True,
            "modify": True,
            "limits": [{"tools": ["mail_send"], "max": 9, "per": "day"}],
        },
        "odoo": {"enabled": False},
    }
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
        limit = _rule(
            "m-lim",
            {"connection": "mail"},
            None,
            limit={"max": 9, "per": "day", "tools": ["mail_send"]},
            origin="migrated",
        )
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Mia",
            narrowing={"tools": {"mail": MAIL}},
            definition={},
            guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": [limit]},
        )
        db.add(agent)
        await db.flush()
        agent_id = agent.id
    async with _http() as c:
        r = await c.get(
            f"/api/v1/agents/{agent_id}/guardrails", headers=_h(tenant, "ada", "member")
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert {(row["connection"], row["note"]) for row in body["adminRows"]} == {
            ("mail", "limit:9/day"),
            ("odoo", "off"),
        }
        assert body["rules"][0]["locked"] is True
        # The admin's rule cannot be dropped through the agent's rules.
        r = await c.put(
            f"/api/v1/agents/{agent_id}/guardrails",
            json=_set(),
            headers=_h(tenant, "ada", "member"),
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["error"] == "admin_rule_locked"


# -- save --------------------------------------------------------------------------


async def test_put_saves_working_copy_and_audits(
    app_session: AppSessionFactory, _capas: None
) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    rule = _rule("r1", {"connection": "email", "tool": "mail_send"}, "approval")
    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{agent_id}/guardrails",
            json=_set(rule, basic="vorsichtig"),
            headers=_h(tenant),
        )
    assert r.status_code == 200, r.text
    assert r.json()["basic"] == "vorsichtig"
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert agent.guardrails["basic"] == "vorsichtig"
        assert [x["id"] for x in agent.guardrails["rules"]] == ["r1"]
        statuses = (
            (
                await db.execute(
                    select(m.AgentGuardrailRuleStatus).where(
                        m.AgentGuardrailRuleStatus.agent_id == agent_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [(s.rule_id, s.check) for s in statuses] == [("r1", "checkable")]
    [event] = await _events(app_session, tenant, "agent.guardrails.updated")
    assert event.category == "authz"
    assert event.resource["agent_id"] == str(agent_id)
    assert event.resource["basic"] == {"before": "ausgewogen", "after": "vorsichtig"}
    assert event.resource["added"] == ["r1"]
    assert event.resource["removed"] == [] and event.resource["changed"] == []


async def test_put_requires_agent_write(app_session: AppSessionFactory, _capas: None) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    async with app_session(tenant) as db:
        other = m.Department(tenant_id=tenant, name="Other", frame={})
        db.add(other)
        member = m.OrgMember(
            tenant_id=tenant, subject="toggle", subject_uuid=subject_uuid_for("toggle")
        )
        db.add(member)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=other.id,
                seat_role=SEAT_VIEWER,
                agent_manage=True,
            )
        )
    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{agent_id}/guardrails",
            json=_set(),
            headers=_h(tenant, "toggle", "member"),
        )
    assert r.status_code == 404  # foreign department, same as today


async def test_put_refuses_unknown_connection_and_tool(
    app_session: AppSessionFactory, _capas: None
) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    url = f"/api/v1/agents/{agent_id}/guardrails"
    async with _http() as c:
        r = await c.put(url, json=_set(_rule("a", {"connection": "odoo"})), headers=_h(tenant))
        assert r.status_code == 422
        assert r.json()["detail"] == {"error": "unknown_connection", "index": 0, "detail": "odoo"}
        r = await c.put(
            url,
            json=_set(_rule("a", {"connection": "email", "tool": "mail_sned"})),
            headers=_h(tenant),
        )
        assert r.status_code == 422
        assert r.json()["detail"]["error"] == "unknown_tool"


async def test_put_refuses_unacknowledged_delete_auto(
    app_session: AppSessionFactory, _capas: None
) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    delete = {"connection": "email", "tool": "mail_delete"}
    url = f"/api/v1/agents/{agent_id}/guardrails"
    async with _http() as c:
        resp = await c.put(url, json=_set(_rule("a", delete, "auto")), headers=_h(tenant))
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "risk_not_acknowledged"
        ok = _rule("a", delete, "auto", riskAcknowledged=True)
        resp = await c.put(url, json=_set(ok), headers=_h(tenant))
        assert resp.status_code == 200, resp.text


async def test_put_takes_record_rules_and_refuses_bad_own_action_scopes(
    app_session: AppSessionFactory, _capas: None
) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    url = f"/api/v1/agents/{agent_id}/guardrails"
    check_path = {
        "read_tool": "mail_read",
        "from_call": {"id": "message_id"},
        "id_arg": "id",
        "response_id": "id",
        "field": "subject",
    }
    record = _rule(
        "b",
        {"connection": "email"},
        None,
        conditions=[
            {
                "field": {"source": "record", "checkPath": check_path},
                "type": "text",
                "op": "contains",
                "value": "Mahnung",
                "then": "approval",
            }
        ],
    )
    bare_own = _rule("a", {"ownAction": "oa_x"})
    dangling_own = _rule("a", {"connection": "email", "tool": "mail_send", "ownAction": "oa_x"})
    bad_check_path = _rule(
        "c",
        {"connection": "email"},
        None,
        conditions=[
            {
                **record["conditions"][0],
                "field": {"source": "record", "checkPath": {**check_path, "id_arg": "nope"}},
            }
        ],
    )
    async with _http() as c:
        r = await c.put(url, json=_set(record), headers=_h(tenant))
        assert r.status_code == 200, r.text
        for body, error in (
            (_set(bare_own), "invalid_rule"),
            (_set(bad_check_path), "invalid_rule"),
            (_set(dangling_own), "unknown_own_action"),
        ):
            r = await c.put(url, json=body, headers=_h(tenant))
            assert r.status_code == 422, r.text
            assert r.json()["detail"]["error"] == error
            assert r.json()["detail"]["index"] == 0
        r = await c.put(
            url, json=_set({"id": "x", "scope": {}, "state": "maybe"}), headers=_h(tenant)
        )
        assert r.status_code == 422
        assert r.json()["detail"]["error"] == "invalid_rule"
        assert r.json()["detail"]["index"] == 0


async def test_put_takes_effect_only_after_publish(
    app_session: AppSessionFactory, _capas: None
) -> None:
    tenant, dept_id, agent_id = await _seed(app_session)
    rule = _rule("r1", {"connection": "email"}, "never")
    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{agent_id}/guardrails", json=_set(rule), headers=_h(tenant)
        )
        assert r.status_code == 200, r.text

    async def _context() -> Any:
        from oc8.guardrails.runtime import load_guardrail_context

        async with app_session(tenant) as db:
            agent = await db.get(m.Agent, agent_id)
            assert agent is not None
            version = await db.get(m.AgentVersion, agent.current_version_id)
            assert version is not None
            return await load_guardrail_context(
                db,
                tenant_id=tenant,
                agent_id=agent_id,
                payload=version_payload(version),
                frame={"tools": {"email": MAIL}},
                agent_threshold_eur=None,
            )

    # The runtime still runs the published version.
    assert (await _context()).rules.rules == []
    assert await _events(app_session, tenant, "agent.guardrail_rule.took_effect") == []
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await publish_version(db, agent, origin="person")
    ctx = await _context()
    assert [r.id for r in ctx.rules.rules] == ["r1"]
    assert set(ctx.statuses) == {"r1"}
    [event] = await _events(app_session, tenant, "agent.guardrail_rule.took_effect")
    assert event.resource["rule_id"] == "r1"
    del dept_id


async def test_an_unchanged_migrated_condition_does_not_block_a_save(
    app_session: AppSessionFactory, _capas: None
) -> None:
    doubt = _rule(
        "m-doubt",
        {"connection": "email"},
        None,
        conditions=[
            {
                "field": {"source": "capa", "key": "recipients"},
                "type": "number",
                "op": "eq",
                "value": [10],
                "then": "never",
            }
        ],
        origin="migrated",
    )
    tenant, _dept, agent_id = await _seed(
        app_session, guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": [doubt]}
    )
    async with _http() as c:
        got = await c.get(f"/api/v1/agents/{agent_id}/guardrails", headers=_h(tenant))
        assert got.json()["rules"][0]["status"]["needsReconfirm"] is True
        r = await c.put(
            f"/api/v1/agents/{agent_id}/guardrails",
            json=_set(doubt, basic="vorsichtig"),
            headers=_h(tenant),
        )
        assert r.status_code == 200, r.text


# -- hire --------------------------------------------------------------------------


async def _hire(c: AsyncClient, tenant: uuid.UUID, dept_id: uuid.UUID, **extra: Any) -> Any:
    body = {"name": "Mia", "departmentId": str(dept_id), "roleTitle": "x", "mission": "y", **extra}
    return await c.post("/api/v1/agents", json=body, headers=_h(tenant))


async def test_hire_carries_guardrails(app_session: AppSessionFactory, _capas: None) -> None:
    tenant, dept_id, _agent = await _seed(app_session)
    rule = _rule("r1", {"connection": "email", "tool": "mail_send"}, "approval")
    async with _http() as c:
        r = await _hire(
            c,
            tenant,
            dept_id,
            narrowing={"tools": {"email": MAIL}},
            guardrails=_set(rule, basic="selbststaendig"),
        )
        assert r.status_code == 201, r.text
        new_id = r.json()["id"]
        bad = await _hire(c, tenant, dept_id, guardrails=_set(_rule("x", {"connection": "odoo"})))
        assert bad.status_code == 422
        assert bad.json()["detail"]["error"] == "unknown_connection"
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, uuid.UUID(new_id))
        assert agent is not None
        assert agent.guardrails["basic"] == "selbststaendig"
        assert [x["id"] for x in agent.guardrails["rules"]] == ["r1"]
        version = await db.get(m.AgentVersion, agent.current_version_id)
        assert version is not None
        assert version.payload["guardrails"] == agent.guardrails


async def test_hire_without_guardrails_stores_default_set(
    app_session: AppSessionFactory, _capas: None
) -> None:
    tenant, dept_id, _agent = await _seed(app_session)
    narrowing = {"tools": {"email": {**MAIL, "modify": False, "approval_actions": ["mail_send"]}}}
    async with _http() as c:
        plain = await _hire(c, tenant, dept_id)
        assert plain.status_code == 201, plain.text
        narrowed = await _hire(c, tenant, dept_id, name="Max", narrowing=narrowing)
        assert narrowed.status_code == 201, narrowed.text
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, uuid.UUID(plain.json()["id"]))
        assert agent is not None
        assert agent.guardrails == DEFAULT_SET  # never {}
        # A hire narrowing's own guardrail fields become rules; the narrowing
        # keeps the assignment.
        other = await db.get(m.Agent, uuid.UUID(narrowed.json()["id"]))
        assert other is not None
        assert other.narrowing["tools"]["email"] == MAIL
        shapes = {
            (r["scope"].get("kind"), r["scope"].get("tool"), r["state"])
            for r in other.guardrails["rules"]
        }
        assert ("change", None, "never") in shapes
        assert (None, "mail_send", "approval") in shapes


# -- the wizard ----------------------------------------------------------------------


async def test_catalog_and_get_return_internal_domains(
    app_session: AppSessionFactory, _capas: None
) -> None:
    tenant, dept_id, agent_id = await _seed(app_session)
    async with _http() as c:
        cat = await c.post(
            "/api/v1/guardrails/catalog",
            json={"connections": ["email"], "departmentId": str(dept_id)},
            headers=_h(tenant),
        )
        got = await c.get(f"/api/v1/agents/{agent_id}/guardrails", headers=_h(tenant))
    assert cat.status_code == 200, cat.text
    assert cat.json()["internalDomains"] == ["firma.de", "tochter.de"]
    assert got.json()["internalDomains"] == ["firma.de", "tochter.de"]
    [email] = cat.json()["actions"]
    assert {a["stateSource"] for a in email["actions"]} == {"basic"}


async def test_catalog_and_get_carry_the_email_selbststaendig_suggestion(
    app_session: AppSessionFactory, _capas: None
) -> None:
    """The email capa's manifest proposes free/busy-only for "Selbstständig":
    the wizard's catalog and the agent's page both carry it."""
    tenant, dept_id, agent_id = await _seed(app_session)
    async with _http() as c:
        cat = await c.post(
            "/api/v1/guardrails/catalog",
            json={"connections": ["email"], "departmentId": str(dept_id)},
            headers=_h(tenant),
        )
        got = await c.get(f"/api/v1/agents/{agent_id}/guardrails", headers=_h(tenant))
    assert cat.status_code == 200, cat.text
    for body in (cat.json(), got.json()):
        [email] = body["actions"]
        [suggestion] = email["selbststaendigSuggestions"]
        assert suggestion["key"] == "free_busy_only"
        assert suggestion["state"] == "never"
        assert "calendar_check_free_busy" not in suggestion["tools"]
        assert {"calendar_get_event", "contacts_search"} <= set(suggestion["tools"])
        assert suggestion["reasonDe"] == "Damit er Fremden keine Termin- oder Kontaktdaten verrät"
        assert (
            suggestion["reasonEn"] == "So it never tells strangers about appointments or contacts"
        )


async def test_a_rule_on_a_name_two_systems_have_shows_as_approval(
    app_session: AppSessionFactory, _capas: None
) -> None:
    """The page shows what a run would do."""
    rule = _rule("r1", {"connection": "email", "tool": "mail_send"}, "auto")
    tenant, _dept, agent_id = await _seed(
        app_session, guardrails={"schema_version": 1, "basic": "vorsichtig", "rules": [rule]}
    )
    async with app_session(tenant) as db:
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant,
                agent_id=agent_id,
                rule_id="r1",
                rule_hash=rule_hash(GuardrailRule.model_validate(rule)),
                check="checkable",
                detail={},
            )
        )

    async def shown() -> tuple[str, str]:
        async with _http() as c:
            got = await c.get(f"/api/v1/agents/{agent_id}/guardrails", headers=_h(tenant))
        [email] = got.json()["actions"]
        [send] = [a for a in email["actions"] if a["tool"] == "mail_send"]
        return send["state"], send["stateSource"]

    assert await shown() == ("auto", "row")
    async with app_session(tenant) as db:
        db.add(m.McpConnection(tenant_id=tenant, name="email", server_url="", transport="stdio"))
    assert await shown() == ("approval", "shared_name")


async def test_check_is_stateless(app_session: AppSessionFactory, _capas: None) -> None:
    tenant, dept_id, _agent = await _seed(app_session)
    rules = [
        _rule("plain", {"connection": "email"}, "approval"),
        _rule("limit", {"connection": "email"}, None, limit={"max": 3, "per": "day"}),
        {"id": "bad", "scope": {}, "state": "maybe"},
    ]
    async with _http() as c:
        r = await c.post(
            "/api/v1/guardrails/check",
            json={"connections": ["email"], "rules": rules, "departmentId": str(dept_id)},
            headers=_h(tenant),
        )
    assert r.status_code == 200, r.text
    assert [(s["id"], s["check"]) for s in r.json()] == [
        ("plain", "checkable"),
        ("limit", "checkable"),
        ("bad", "uncheckable"),
    ]
    assert r.json()[1]["detail"]["how"] == "Zählt die Aufrufe pro Tag"


async def test_catalog_and_check_are_scoped_to_a_department_the_writer_may_edit(
    app_session: AppSessionFactory, _capas: None
) -> None:
    """Review M6: like every agent write, the wizard's reads name the
    department (or the agent) and are refused outside what the writer may
    edit, as a missing resource. A closed (personal) frame offers only the
    connections it lists."""
    tenant, dept_id, agent_id = await _seed(app_session)
    async with app_session(tenant) as db:
        other = m.Department(tenant_id=tenant, name="Other", frame={})
        db.add(other)
        member = m.OrgMember(
            tenant_id=tenant, subject="toggle", subject_uuid=subject_uuid_for("toggle")
        )
        db.add(member)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=other.id,
                seat_role=SEAT_VIEWER,
                agent_manage=True,
            )
        )
        other_id = other.id
    toggle = _h(tenant, "toggle", "member")
    async with _http() as c:
        for path, extra in (("catalog", {}), ("check", {"rules": []})):
            url = f"/api/v1/guardrails/{path}"
            unscoped = await c.post(url, json={"connections": ["email"], **extra}, headers=toggle)
            assert unscoped.status_code == 422
            for scope in ({"departmentId": str(dept_id)}, {"agentId": str(agent_id)}):
                foreign = await c.post(
                    url, json={"connections": ["email"], **extra, **scope}, headers=toggle
                )
                assert foreign.status_code == 404, foreign.text
            own = await c.post(
                url,
                json={"connections": ["email"], **extra, "departmentId": str(other_id)},
                headers=toggle,
            )
            assert own.status_code == 200, own.text
        by_agent = await c.post(
            "/api/v1/guardrails/catalog",
            json={"connections": ["email", "odoo"], "agentId": str(agent_id)},
            headers=_h(tenant),
        )
    # An agent's catalog offers the connections it has.
    assert [a["connection"] for a in by_agent.json()["actions"]] == ["email"]


async def test_hire_audit_names_the_initial_rules(
    app_session: AppSessionFactory, _capas: None
) -> None:
    """Review M5: the created event says which rules the agent started with."""
    tenant, dept_id, _agent = await _seed(app_session)
    rule = _rule("r1", {"connection": "email", "tool": "mail_get"}, "never")
    async with _http() as c:
        r = await _hire(
            c, tenant, dept_id, narrowing={"tools": {"email": MAIL}}, guardrails=_set(rule)
        )
        assert r.status_code == 201, r.text
    events = await _events(app_session, tenant, "agent.created")
    [event] = [e for e in events if e.resource["agent_id"] == r.json()["id"]]
    assert event.resource["guardrails"] == {"basic": "ausgewogen", "rules": ["r1"]}


# -- retired routes -----------------------------------------------------------------


async def test_autonomy_route_is_gone(app_session: AppSessionFactory) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    async with _http() as c:
        resp = await c.put(
            f"/api/v1/agents/{agent_id}/autonomy",
            json={"autonomy": "autonomous", "grants": ["outward"]},
            headers=_h(tenant),
        )
        assert resp.status_code in (404, 405)
        for path in ("guardrails/interpret", "guardrails/interpret-from-instruction"):
            resp = await c.post(
                f"/api/v1/agents/{agent_id}/{path}",
                json={"connectionName": "email", "function": "x", "definition": "y"},
                headers=_h(tenant),
            )
            assert resp.status_code in (404, 405)
        resp = await c.post(f"/api/v1/agents/{agent_id}/narrowing/email/reset", headers=_h(tenant))
        assert resp.status_code in (404, 405)
        detail = await c.get(f"/api/v1/agents/{agent_id}", headers=_h(tenant))
    assert "autonomy" not in detail.json() and "autonomyGrants" not in detail.json()


async def test_a_new_agent_starts_from_its_departments_settings(
    app_session: AppSessionFactory, _capas: None
) -> None:
    """Migration 0164 copied each department's restrictions into its
    agents' rules; a new agent starts from the same, never looser than its
    colleagues. The person hiring may still change them deliberately."""
    tenant, dept_id, _agent = await _seed(app_session)
    async with app_session(tenant) as db:
        dept = await db.get(m.Department, dept_id)
        assert dept is not None
        dept.frame = {
            "tools": {
                "email": {**MAIL, "approval_actions": ["modify"]},
                "odoo": {"enabled": False, "read": True, "modify": True},
            }
        }
    own = _rule("mine", {"connection": "email", "tool": "mail_get"}, "never")
    async with _http() as c:
        plain = await _hire(c, tenant, dept_id, narrowing={"tools": {"email": MAIL}})
        assert plain.status_code == 201, plain.text
        merged = await _hire(
            c,
            tenant,
            dept_id,
            name="Max",
            narrowing={"tools": {"email": MAIL}},
            guardrails=_set(own),
        )
        assert merged.status_code == 201, merged.text
    async with app_session(tenant) as db:
        for body, extra in ((plain, set()), (merged, {("email", "mail_get", None, "never")})):
            agent = await db.get(m.Agent, uuid.UUID(body.json()["id"]))
            assert agent is not None
            shapes = {
                (
                    r["scope"].get("connection"),
                    r["scope"].get("tool"),
                    r["scope"].get("kind"),
                    r["state"],
                )
                for r in agent.guardrails["rules"]
            }
            assert (
                shapes
                == {
                    ("email", None, "change", "approval"),  # mail: with approval
                    ("odoo", None, None, "never"),  # the department's "off"
                }
                | extra
            )


# -- statuses in the background, and free text -------------------------------------------


@pytest.fixture
def _spawned(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The background refreshes started (`guardrails.status._spawn`)."""
    jobs: list[Any] = []
    monkeypatch.setattr("oc8.guardrails.status._spawn", jobs.append)
    return jobs


async def test_put_returns_at_once_and_checks_in_the_background(
    app_session: AppSessionFactory, _capas: None, _spawned: list[Any]
) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    rule = _rule(
        "r1",
        {"connection": "email"},
        None,
        limit={"max": 3, "per": "day"},
    )
    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{agent_id}/guardrails", json=_set(rule), headers=_h(tenant)
        )
        assert r.status_code == 200, r.text
        assert r.json()["rules"][0]["status"]["check"] == "pending"
        for _ in range(20):
            if _spawned:
                break
            await asyncio.sleep(0.01)
        # Started once the save committed; run it as the background would.
        [job] = _spawned
        await job()
        got = await c.get(f"/api/v1/agents/{agent_id}/guardrails", headers=_h(tenant))
    status_ = got.json()["rules"][0]["status"]
    assert status_["check"] == "checkable"
    assert status_["detail"]["how"] == "Zählt die Aufrufe pro Tag"
    assert status_["inEffect"] is False  # not published yet


async def test_a_refused_put_starts_no_refresh(
    app_session: AppSessionFactory, _capas: None, _spawned: list[Any]
) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{agent_id}/guardrails",
            json=_set(_rule("x", {"connection": "odoo"})),
            headers=_h(tenant),
        )
        assert r.status_code == 422
        await asyncio.sleep(0.05)
    assert _spawned == []


async def test_get_reschedules_a_stale_pending_status(
    app_session: AppSessionFactory, _capas: None, _spawned: list[Any]
) -> None:
    rule = _rule("r1", {"connection": "email"}, None, limit={"max": 3, "per": "day"})
    tenant, _dept, agent_id = await _seed(
        app_session, guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": [rule]}
    )
    async with _http() as c:
        url = f"/api/v1/agents/{agent_id}/guardrails"
        # No status row at all: schedule.
        assert (await c.get(url, headers=_h(tenant))).status_code == 200
        assert len(_spawned) == 1
        await _spawned.pop()()
        # Checked now: nothing to do.
        assert (await c.get(url, headers=_h(tenant))).status_code == 200
        assert _spawned == []
        async with app_session(tenant) as db:
            row = (await db.execute(select(m.AgentGuardrailRuleStatus))).scalar_one()
            row.check = "pending"
            row.updated_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=30)
        assert (await c.get(url, headers=_h(tenant))).status_code == 200
        assert _spawned == []  # pending, but not stale yet
        async with app_session(tenant) as db:
            row = (await db.execute(select(m.AgentGuardrailRuleStatus))).scalar_one()
            row.updated_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=90)
        assert (await c.get(url, headers=_h(tenant))).status_code == 200
        assert len(_spawned) == 1


def _set_rule_answer(arguments: dict[str, Any] | None) -> Any:
    from oc8.modelrouter.types import CompletionResult, ToolCall, Usage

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


async def test_interpret_endpoint_instant_then_model(
    app_session: AppSessionFactory, _capas: None
) -> None:
    from unittest.mock import patch

    tenant, dept_id, agent_id = await _seed(app_session)
    url = "/api/v1/guardrails/interpret"
    body = {"connections": ["email"], "agentId": str(agent_id)}
    answer = {
        "scope": {"connection": "email"},
        "state": "approval",
        "understood_as_de": "x",
        "understood_as_en": "x",
    }
    complete = _set_rule_answer(answer)
    with patch("oc8.copilot.guardrail_interpret.complete_with_fallback", complete):
        async with _http() as c:
            instant = await c.post(
                url,
                json={**body, "text": "nur mit Freigabe", "scopeHint": {"connection": "email"}},
                headers=_h(tenant),
            )
            model = await c.post(
                url,
                json={**body, "text": "Bei E-Mails lieber vorher Bescheid geben"},
                headers=_h(tenant),
            )
            wizard = await c.post(
                url,
                json={
                    "connections": ["email"],
                    "departmentId": str(dept_id),
                    "text": "nie",
                    "scopeHint": {"connection": "email", "tool": "mail_delete"},
                },
                headers=_h(tenant),
            )
            neither = await c.post(
                url, json={"connections": ["email"], "text": "nie"}, headers=_h(tenant)
            )
            elsewhere = await c.post(
                url,
                json={**body, "text": "nie", "scopeHint": {"connection": "odoo"}},
                headers=_h(tenant),
            )
    assert instant.status_code == 200, instant.text
    got = instant.json()
    assert got["via"] == "instant"
    assert got["draft"]["state"] == "approval"
    assert got["draft"]["scope"]["connection"] == "email"
    assert got["draft"]["accepted"] is False
    assert got["draft"]["status"]["check"] == "checkable"
    assert got["understoodAs"] == {
        "de": "Alle Aktionen von email: mit Freigabe",
        "en": "Every action of email: with approval",
    }
    assert model.status_code == 200, model.text
    assert model.json()["via"] == "model"
    assert model.json()["draft"]["accepted"] is False
    assert wizard.status_code == 200, wizard.text
    assert wizard.json()["draft"]["state"] == "never"
    assert neither.status_code == 422
    assert elsewhere.status_code == 422
    assert elsewhere.json()["detail"] == {"error": "invalid_scope"}
    # Nothing is written.
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None and agent.guardrails == DEFAULT_SET


async def test_interpret_endpoint_not_understood(
    app_session: AppSessionFactory, _capas: None
) -> None:
    from unittest.mock import patch

    tenant, _dept, agent_id = await _seed(app_session)
    with patch("oc8.copilot.guardrail_interpret.complete_with_fallback", _set_rule_answer(None)):
        async with _http() as c:
            r = await c.post(
                "/api/v1/guardrails/interpret",
                json={"connections": ["email"], "agentId": str(agent_id), "text": "Sei nett"},
                headers=_h(tenant),
            )
    assert r.status_code == 422
    assert r.json()["detail"] == {"error": "not_understood"}


async def test_interpret_endpoint_drops_a_field_the_catalog_does_not_offer(
    app_session: AppSessionFactory, _capas: None
) -> None:
    from unittest.mock import patch

    tenant, _dept, agent_id = await _seed(app_session)
    answer = {
        "scope": {"connection": "email"},
        "state": "inherit",
        "conditions": [
            {
                "field": {"source": "capa", "key": "value_eur"},
                "type": "number",
                "op": "gt",
                "value": 5,
                "then": "never",
            }
        ],
        "understood_as_de": "x",
        "understood_as_en": "x",
    }
    # The e-mail connection offers no amount: the model's rule is dropped.
    with patch("oc8.copilot.guardrail_interpret.complete_with_fallback", _set_rule_answer(answer)):
        async with _http() as c:
            r = await c.post(
                "/api/v1/guardrails/interpret",
                json={
                    "connections": ["email"],
                    "agentId": str(agent_id),
                    "text": "Teures bitte vermeiden",
                },
                headers=_h(tenant),
            )
    assert r.status_code == 422


async def _hired_statuses(app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: str) -> Any:
    async with app_session(tenant) as db:
        rows = (
            await db.execute(
                select(m.AgentGuardrailRuleStatus).where(
                    m.AgentGuardrailRuleStatus.agent_id == uuid.UUID(agent_id)
                )
            )
        ).scalars()
        return {r.rule_id: r.check for r in rows}


async def test_hire_checks_rules_against_the_agents_catalog(
    app_session: AppSessionFactory, _capas: None
) -> None:
    tenant, dept_id, _agent = await _seed(app_session)
    rule = _rule("r1", {"connection": "email", "tool": "mail_send"}, "never")
    async with _http() as c:
        r = await _hire(
            c, tenant, dept_id, narrowing={"tools": {"email": MAIL}}, guardrails=_set(rule)
        )
        assert r.status_code == 201, r.text
        misspelt = await _hire(
            c,
            tenant,
            dept_id,
            name="Max",
            narrowing={"tools": {"email": MAIL}},
            guardrails=_set(_rule("r2", {"connection": "email", "tool": "mail_sendd"}, "never")),
        )
    assert await _hired_statuses(app_session, tenant, r.json()["id"]) == {"r1": "checkable"}
    # The catalog knows the connection: a misspelt tool is refused outright.
    assert misspelt.status_code == 422
    assert misspelt.json()["detail"]["error"] == "unknown_tool"


async def test_hire_never_checks_a_rule_on_an_unknown_action(
    app_session: AppSessionFactory,
) -> None:
    # Without the capa the catalog lists no actions: nothing to check against.
    tenant, dept_id, _agent = await _seed(app_session)
    rule = _rule("r2", {"connection": "email", "tool": "mail_sendd"}, "never")
    async with _http() as c:
        r = await _hire(
            c, tenant, dept_id, narrowing={"tools": {"email": MAIL}}, guardrails=_set(rule)
        )
    assert r.status_code == 201, r.text
    assert await _hired_statuses(app_session, tenant, r.json()["id"]) == {"r2": "pending"}


async def test_an_unchanged_rule_on_a_switched_off_connection_does_not_block_a_save(
    app_session: AppSessionFactory, _capas: None
) -> None:
    """Hire and 0164 keep a department's "off" as a `never` rule on a
    connection the agent does not have; saving the set unchanged with it
    must not read as naming an unknown connection."""
    off = _rule("m-off", {"connection": "hubspot"}, "never", origin="migrated")
    tenant, _dept, agent_id = await _seed(
        app_session, guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": [off]}
    )
    async with _http() as c:
        url = f"/api/v1/agents/{agent_id}/guardrails"
        kept = await c.put(url, json=_set(off, basic="vorsichtig"), headers=_h(tenant))
        assert kept.status_code == 200, kept.text
        changed = await c.put(
            url, json=_set({**off, "origin": "user", "state": "approval"}), headers=_h(tenant)
        )
    assert changed.status_code == 422
    assert changed.json()["detail"]["error"] == "unknown_connection"
