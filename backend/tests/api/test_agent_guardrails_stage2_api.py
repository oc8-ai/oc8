"""Stage 2 of an agent's rules on the wire: check paths (camelCase, stored
snake_case), own actions (rows of their own, counted on their own row only,
resolved in every check), the test evidence on a rule's status, and the
setup endpoints -- record fields, the record sample (field names and types,
never a value), the chosen field's value, the own action read from words
(a draft, never saved) and the retest."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.authz.scope import subject_uuid_for
from oc8.guardrails.model import own_action_id
from oc8.guardrails.setup_read import SetupReadRefused
from tests.api.test_agent_guardrails_api import _h, _http
from tests.conftest import AppSessionFactory
from tests.connections.helpers import credential_row, enable_plugin_row
from tests.data_rights.rights import release_agent

pytestmark = pytest.mark.asyncio

ODOO = {"enabled": True, "read": True, "modify": True}

_OBJECT: dict[str, Any] = {"type": "object", "properties": {}}
_RECORD_ARGS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "model": {"type": "string"},
        "record_id": {"type": "integer"},
        "fields": {"type": "array", "items": {"type": "string"}},
    },
}
_UPDATE_ARGS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "model": {"type": "string"},
        "record_id": {"type": "integer"},
        "values": {"type": "object"},
    },
}
_READ = {"readOnlyHint": True}
#: The warm tool listing of the Odoo bridge, as a live session lists it.
LISTING: list[dict[str, Any]] = [
    {"name": "get_record", "parameters": _RECORD_ARGS, "annotations": _READ},
    {"name": "search_records", "parameters": _OBJECT, "annotations": _READ},
    {"name": "aggregate_records", "parameters": _OBJECT, "annotations": _READ},
    {"name": "list_models", "parameters": _OBJECT, "annotations": _READ},
    {"name": "list_resource_templates", "parameters": _OBJECT, "annotations": _READ},
    {"name": "create_record", "parameters": _UPDATE_ARGS, "annotations": {}},
    {"name": "update_record", "parameters": _UPDATE_ARGS, "annotations": {}},
    {"name": "delete_record", "parameters": _UPDATE_ARGS, "annotations": {}},
    {"name": "post_message", "parameters": _OBJECT, "annotations": {}},
]

CONFIRM_MATCH: dict[str, Any] = {"model": "sale.order", "values.state": "sale"}
CONFIRM_ID = own_action_id("odoo", "update_record", CONFIRM_MATCH)
CONFIRM: dict[str, Any] = {
    "id": CONFIRM_ID,
    "label": "Angebote bestätigen",
    "connection": "odoo",
    "tool": "update_record",
    "match": CONFIRM_MATCH,
}

#: A check path as the browser sends it.
CAMEL_CHECK_PATH: dict[str, Any] = {
    "readTool": "get_record",
    "fromCall": {"record_id": "record_id"},
    "idArg": "record_id",
    "fixed": {"model": "account.move", "fields": ["amount_total"]},
    "callGuard": {"model": "account.move"},
    "responseId": "record.id",
    "field": "record.amount_total",
}
#: The same, as it is stored.
SNAKE_CHECK_PATH: dict[str, Any] = {
    "read_tool": "get_record",
    "from_call": {"record_id": "record_id"},
    "id_arg": "record_id",
    "fixed": {"model": "account.move", "fields": ["amount_total"]},
    "call_guard": {"model": "account.move"},
    "response_id": "record.id",
    "field": "record.amount_total",
}

SECRET_RECORD = {
    "record": {
        "id": 412,
        "amount_total": 3240.0,
        "partner_id": [9, "SECRET-PARTNER"],
        "ref": "INTERN-77",
    }
}


def _record_rule(rule_id: str = "rec", check_path: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": rule_id,
        "scope": {"connection": "odoo", "tool": "update_record"},
        "state": None,
        "accepted": True,
        "conditions": [
            {
                "field": {"source": "record", "checkPath": check_path or CAMEL_CHECK_PATH},
                "type": "number",
                "op": "gt",
                "value": 1000,
                "then": "approval",
            }
        ],
    }


def _own_rule(rule_id: str = "own", state: str = "approval") -> dict[str, Any]:
    scope = {"connection": "odoo", "tool": "update_record", "ownAction": CONFIRM_ID}
    return {"id": rule_id, "scope": scope, "state": state, "accepted": True}


def _snake(rule: dict[str, Any]) -> dict[str, Any]:
    """A rule as the browser sends it, as it is stored."""
    out: dict[str, Any] = json.loads(json.dumps(rule))
    if "ownAction" in out["scope"]:
        out["scope"]["own_action"] = out["scope"].pop("ownAction")
    for cond in out.get("conditions", []):
        if "checkPath" in cond["field"]:
            cond["field"]["check_path"] = SNAKE_CHECK_PATH
            del cond["field"]["checkPath"]
    return out


def _stored(*rules: dict[str, Any], own_actions: bool = True) -> dict[str, Any]:
    """A set as `agent.guardrails` stores it (snake_case)."""
    out: dict[str, Any] = {
        "schema_version": 1,
        "basic": "ausgewogen",
        "rules": [_snake(r) for r in rules],
    }
    if own_actions:
        out["own_actions"] = [CONFIRM]
    return out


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


async def _budget_keys(tenant: uuid.UUID) -> list[str]:
    import redis.asyncio as redis

    from oc8.config import get_settings

    client = redis.from_url(get_settings().redis_url, decode_responses=True)
    try:
        return [k async for k in client.scan_iter(match=f"oc8:setup_reads:{tenant}:*")]
    finally:
        await client.aclose()


@pytest.fixture
def _spawned(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    jobs: list[Any] = []
    monkeypatch.setattr("oc8.guardrails.status._spawn", jobs.append)
    return jobs


class _Reads:
    """A fake `setup_read`: one answer for every read; records each call."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(
        self,
        db: Any,
        agent: Any,
        *,
        member_id: uuid.UUID,
        connection: str,
        tool: str,
        arguments: dict[str, Any],
    ) -> str:
        self.calls.append((tool, dict(arguments)))
        if isinstance(self.answer, Exception):
            raise self.answer
        return json.dumps(self.answer)


def _reads(monkeypatch: pytest.MonkeyPatch, answer: Any = SECRET_RECORD) -> _Reads:
    fake = _Reads(answer)
    monkeypatch.setattr("oc8.guardrails.record_source.setup_read", fake)
    return fake


async def _seed(
    app_session: AppSessionFactory, *, guardrails: dict[str, Any] | None = None
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A tenant with a department and an agent that both have Odoo, and the
    Odoo connection the capa created."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Vertrieb", frame={"tools": {"odoo": ODOO}})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Vera",
            narrowing={"tools": {"odoo": ODOO}},
            definition={"oc8_agent": 1},
            guardrails=guardrails or _stored(own_actions=False),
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
        return tenant, dept.id, agent.id


def _base(agent_id: uuid.UUID) -> str:
    return f"/api/v1/agents/{agent_id}/guardrails"


def _read_body(**check_path: Any) -> dict[str, Any]:
    return {
        "connection": "odoo",
        "checkPath": {**CAMEL_CHECK_PATH, **check_path},
        "exampleId": 412,
    }


async def _row_count(app_session: AppSessionFactory, tenant: uuid.UUID, model: Any) -> int:
    async with app_session(tenant) as db:
        return int((await db.execute(select(func.count()).select_from(model))).scalar_one())


# -- PUT / GET -----------------------------------------------------------------------


async def test_put_accepts_record_rule_and_own_action(
    app_session: AppSessionFactory,
    _odoo: None,
    _spawned: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_answer(*_a: Any, **_k: Any) -> None:
        return None  # the far system did not answer: try again later

    monkeypatch.setattr("oc8.guardrails.status._tester", _no_answer)
    tenant, _dept, agent_id = await _seed(app_session)
    body = {
        "schemaVersion": 1,
        "basic": "ausgewogen",
        "rules": [_record_rule(), _own_rule()],
        "ownActions": [CONFIRM],
    }
    async with _http() as c:
        r = await c.put(_base(agent_id), json=body, headers=_h(tenant))
        assert r.status_code == 200, r.text
        assert r.json()["ownActions"] == [CONFIRM]
        for _ in range(20):
            if _spawned:
                break
            await asyncio.sleep(0.01)
        [job] = _spawned
        await job()
        got = await c.get(_base(agent_id), headers=_h(tenant))
    assert got.status_code == 200, got.text
    assert got.json()["ownActions"] == [CONFIRM]
    statuses = {x["id"]: x["status"] for x in got.json()["rules"]}
    assert statuses["rec"]["check"] == "pending"
    assert statuses["rec"]["detail"]["reason"] == "test_pending"
    assert statuses["rec"]["checkPath"] is None
    assert statuses["own"]["check"] == "checkable"


async def test_put_refuses_dangling_own_action(app_session: AppSessionFactory, _odoo: None) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    body = {"schemaVersion": 1, "basic": "ausgewogen", "rules": [_own_rule()]}
    async with _http() as c:
        r = await c.put(_base(agent_id), json=body, headers=_h(tenant))
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "unknown_own_action"
    assert r.json()["detail"]["index"] == 0


async def test_put_roundtrips_camel_check_path(app_session: AppSessionFactory, _odoo: None) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    body = {"schemaVersion": 1, "basic": "ausgewogen", "rules": [_record_rule()]}
    async with _http() as c:
        r = await c.put(_base(agent_id), json=body, headers=_h(tenant))
        assert r.status_code == 200, r.text
        got = await c.get(_base(agent_id), headers=_h(tenant))
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        stored = agent.guardrails["rules"][0]["conditions"][0]["field"]["check_path"]
    # Stored snake_case; argument names inside stay as they are.
    assert stored == SNAKE_CHECK_PATH
    sent = got.json()["rules"][0]["conditions"][0]["field"]["checkPath"]
    assert sent == CAMEL_CHECK_PATH
    assert r.json()["rules"][0]["conditions"][0]["field"]["checkPath"] == CAMEL_CHECK_PATH


async def test_get_lists_own_action_rows(app_session: AppSessionFactory, _odoo: None) -> None:
    tenant, _dept, agent_id = await _seed(app_session, guardrails=_stored(_own_rule()))
    async with _http() as c:
        r = await c.get(_base(agent_id), headers=_h(tenant))
    assert r.status_code == 200, r.text
    [odoo] = [x for x in r.json()["actions"] if x["connection"] == "odoo"]
    [own] = [a for a in odoo["actions"] if a.get("ownActionId")]
    assert own["ownActionId"] == CONFIRM_ID
    assert own["label"] == "Angebote bestätigen"
    assert own["tool"] == "update_record"
    assert own["ruleCount"] == 1
    # The own action's rule counts on its own row, never on the generic tool.
    [generic] = [
        a for a in odoo["actions"] if a["tool"] == "update_record" and not a["ownActionId"]
    ]
    assert generic["ruleCount"] == 0
    assert generic["tier"] == own["tier"] and generic["right"] == own["right"]


EVIDENCE = {
    "conditions": [
        {
            "index": 0,
            "read_tool": "get_record",
            "example_id": 412,
            "value": 3240.0,
            "tested_at": "2026-12-11T10:00:00+00:00",
        }
    ]
}


async def _tested(app_session: AppSessionFactory) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """An agent whose record rule passed its test (the row holds evidence)."""
    from oc8.guardrails.model import GuardrailRule, rule_hash

    rule = _snake(_record_rule())
    tenant, dept_id, agent_id = await _seed(
        app_session, guardrails=_stored(rule, own_actions=False)
    )
    async with app_session(tenant) as db:
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant,
                agent_id=agent_id,
                rule_id="rec",
                rule_hash=rule_hash(GuardrailRule.model_validate(rule)),
                check="checkable",
                detail={"how": "x", "how_en": "x"},
                check_path=EVIDENCE,
            )
        )
    return tenant, dept_id, agent_id


async def _may_see_invoices(
    app_session: AppSessionFactory, tenant: uuid.UUID, dept_id: uuid.UUID
) -> None:
    """The editor (`_h`) sits in the agent's team, which may see accounting,
    and the agent reaches its Odoo: the capa is on and has a login."""
    await enable_plugin_row(app_session, tenant, "odoo_mcp")
    await credential_row(app_session, tenant, owner=None)
    async with app_session(tenant) as db:
        editor = m.OrgMember(
            tenant_id=tenant, subject="admin", subject_uuid=subject_uuid_for("admin")
        )
        db.add(editor)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=editor.id,
                department_id=dept_id,
                seat_role="dept_viewer",
            )
        )
        db.add(
            m.DataAreaRelease(
                tenant_id=tenant, department_id=dept_id, tool_key="odoo", area="accounting"
            )
        )


async def test_get_carries_the_test_evidence_typed_for_editors(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    """F5: the evidence is the row's, on `RuleDTO.status.checkPath`, typed
    and camelCase."""
    tenant, dept_id, agent_id = await _tested(app_session)
    await _may_see_invoices(app_session, tenant, dept_id)
    async with _http() as c:
        r = await c.get(_base(agent_id), headers=_h(tenant))
    assert r.status_code == 200, r.text
    assert r.json()["rules"][0]["status"]["checkPath"] == [
        {
            "index": 0,
            "readTool": "get_record",
            "exampleId": 412,
            "entity": None,
            "value": 3240.0,
            "testedAt": "2026-12-11T10:00:00+00:00",
        }
    ]


async def test_evidence_is_shown_to_editors_only(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    """The compared value is the record's: a viewer sees the status, never
    the evidence."""
    from oc8.authz.permissions import SEAT_VIEWER

    tenant, dept_id, agent_id = await _tested(app_session)
    await _may_see_invoices(app_session, tenant, dept_id)
    async with app_session(tenant) as db:
        member = m.OrgMember(tenant_id=tenant, subject="vic", subject_uuid=subject_uuid_for("vic"))
        db.add(member)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=dept_id,
                seat_role=SEAT_VIEWER,
                agent_manage=False,
            )
        )
    async with _http() as c:
        viewer = await c.get(_base(agent_id), headers=_h(tenant, "vic", "member"))
        editor = await c.get(_base(agent_id), headers=_h(tenant))
    assert viewer.status_code == 200, viewer.text
    assert viewer.json()["mayEdit"] is False
    assert viewer.json()["rules"][0]["status"]["check"] == "checkable"
    assert viewer.json()["rules"][0]["status"]["checkPath"] is None
    assert "3240" not in viewer.text
    assert editor.json()["mayEdit"] is True
    assert editor.json()["rules"][0]["status"]["checkPath"][0]["value"] == 3240.0


# -- the checks resolve own actions ---------------------------------------------------


async def test_check_resolves_the_agents_and_the_requests_own_actions(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    tenant, dept_id, agent_id = await _seed(app_session, guardrails=_stored(_own_rule()))
    url = "/api/v1/guardrails/check"
    rules = [_own_rule()]
    async with _http() as c:
        stored = await c.post(
            url,
            json={"connections": ["odoo"], "agentId": str(agent_id), "rules": rules},
            headers=_h(tenant),
        )
        sent = await c.post(
            url,
            json={
                "connections": ["odoo"],
                "departmentId": str(dept_id),
                "rules": rules,
                "ownActions": [CONFIRM],
            },
            headers=_h(tenant),
        )
        neither = await c.post(
            url,
            json={"connections": ["odoo"], "departmentId": str(dept_id), "rules": rules},
            headers=_h(tenant),
        )
    assert stored.status_code == 200, stored.text
    assert stored.json()[0]["check"] == "checkable"
    assert sent.json()[0]["check"] == "checkable"
    assert neither.json()[0]["check"] == "uncheckable"
    assert neither.json()[0]["detail"]["reason"] == "unknown_own_action"


async def test_check_takes_the_requests_own_actions_alone_when_it_sends_some(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    """The person deleted the own action in the editor: the stored one must
    not make the rule on it look fine."""
    tenant, _dept, agent_id = await _seed(app_session, guardrails=_stored(_own_rule()))
    body = {"connections": ["odoo"], "agentId": str(agent_id), "rules": [_own_rule()]}
    async with _http() as c:
        deleted = await c.post(
            "/api/v1/guardrails/check", json={**body, "ownActions": []}, headers=_h(tenant)
        )
        unsent = await c.post("/api/v1/guardrails/check", json=body, headers=_h(tenant))
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()[0]["check"] == "uncheckable"
    assert deleted.json()[0]["detail"]["reason"] == "unknown_own_action"
    assert unsent.json()[0]["check"] == "checkable"


async def test_interpret_accepts_an_own_action_hint(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    tenant, _dept, agent_id = await _seed(app_session, guardrails=_stored())
    hint = {"connection": "odoo", "tool": "update_record", "ownAction": CONFIRM_ID}
    url = "/api/v1/guardrails/interpret"
    base = {"connections": ["odoo"], "agentId": str(agent_id)}
    async with _http() as c:
        r = await c.post(url, json={**base, "text": "nie", "scopeHint": hint}, headers=_h(tenant))
        unknown = await c.post(
            url,
            json={**base, "text": "nie", "scopeHint": {**hint, "ownAction": "oa_nope"}},
            headers=_h(tenant),
        )
    assert r.status_code == 200, r.text
    draft = r.json()["draft"]
    assert draft["scope"]["ownAction"] == CONFIRM_ID
    assert draft["state"] == "never"
    assert draft["status"]["check"] == "checkable"
    # "Verstanden als …" names the own action, never the generic tool.
    assert r.json()["understoodAs"]["de"].startswith("Angebote bestätigen (")
    assert r.json()["understoodAs"]["en"].startswith("Angebote bestätigen (")
    assert draft["understoodAs"].startswith("Angebote bestätigen (")
    assert unknown.status_code == 422
    assert unknown.json()["detail"] == {"error": "invalid_scope"}


async def test_interpret_on_an_own_action_waits_for_the_listing(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tool listing is not known in this process: the draft on the own
    action comes back pending (`schema_unknown`), never `not_understood`."""
    from oc8.agent import mcp_pool

    monkeypatch.setattr(mcp_pool, "warm_tools", lambda *_a, **_k: None)
    tenant, _dept, agent_id = await _seed(app_session, guardrails=_stored())
    hint = {"connection": "odoo", "tool": "update_record", "ownAction": CONFIRM_ID}
    body = {"connections": ["odoo"], "agentId": str(agent_id), "text": "nie", "scopeHint": hint}
    async with _http() as c:
        r = await c.post("/api/v1/guardrails/interpret", json=body, headers=_h(tenant))
    assert r.status_code == 200, r.text
    draft = r.json()["draft"]
    assert draft["scope"]["ownAction"] == CONFIRM_ID
    assert draft["status"]["check"] == "pending"
    assert draft["status"]["detail"]["reason"] == "schema_unknown"


# -- the setup endpoints --------------------------------------------------------------


async def test_record_fields_needs_edit_right(app_session: AppSessionFactory, _odoo: None) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    async with app_session(tenant) as db:
        db.add(m.OrgMember(tenant_id=tenant, subject="vic", subject_uuid=subject_uuid_for("vic")))
    async with _http() as c:
        r = await c.post(
            f"{_base(agent_id)}/record-fields",
            json={"connection": "odoo", "tool": "update_record"},
            headers=_h(tenant, "vic", "member"),
        )
    assert r.status_code == 403, r.text


async def test_record_fields_lists_none_without_a_schema_resource(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    """The Odoo seam has no schema resource: the picker reads a sample."""
    tenant, _dept, agent_id = await _seed(app_session)
    async with _http() as c:
        r = await c.post(
            f"{_base(agent_id)}/record-fields",
            json={"connection": "odoo", "tool": "update_record", "entity": "account.move"},
            headers=_h(tenant),
        )
    assert r.status_code == 200, r.text
    assert r.json() == []


async def test_record_sample_returns_keys_and_stores_nothing(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = _reads(monkeypatch)
    tenant, _dept, agent_id = await _seed(app_session)
    statuses = await _row_count(app_session, tenant, m.AgentGuardrailRuleStatus)
    events = await _row_count(app_session, tenant, m.AuditEvent)
    async with _http() as c:
        r = await c.post(
            f"{_base(agent_id)}/record-sample", json=_read_body(field=""), headers=_h(tenant)
        )
    assert r.status_code == 200, r.text
    assert {"path": "record.amount_total", "type": "number"} in r.json()
    assert {"path": "record.ref", "type": "text"} in r.json()
    # Read without the seam's field list: the system's default fields.
    assert reads.calls == [("get_record", {"model": "account.move", "record_id": 412})]
    assert await _row_count(app_session, tenant, m.AgentGuardrailRuleStatus) == statuses
    # Only the read's own audit event, which holds no value.
    assert await _row_count(app_session, tenant, m.AuditEvent) == events + 1


async def test_record_sample_response_carries_no_values(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reads(monkeypatch)
    tenant, _dept, agent_id = await _seed(app_session)
    async with _http() as c:
        r = await c.post(f"{_base(agent_id)}/record-sample", json=_read_body(), headers=_h(tenant))
    assert r.status_code == 200, r.text
    body = r.text
    assert all(s not in body for s in ("3240", "SECRET-PARTNER", "INTERN-77", "412"))
    assert all(set(item) == {"path", "type"} for item in r.json())


async def test_record_value_response_carries_only_the_chosen_value(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = _reads(monkeypatch)
    tenant, _dept, agent_id = await _seed(app_session)
    async with _http() as c:
        r = await c.post(
            f"{_base(agent_id)}/record-value",
            json=_read_body(field="record.amount_total"),
            headers=_h(tenant),
        )
    assert r.status_code == 200, r.text
    assert r.json() == {"path": "record.amount_total", "type": "number", "value": 3240.0}
    assert "SECRET-PARTNER" not in r.text and "INTERN-77" not in r.text
    # The chosen field only is asked for.
    assert reads.calls[0][1]["fields"] == ["amount_total"]


async def test_record_value_needs_a_field(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = _reads(monkeypatch)
    tenant, _dept, agent_id = await _seed(app_session)
    async with _http() as c:
        for field in ("", "  ", None):
            r = await c.post(
                f"{_base(agent_id)}/record-value",
                json=_read_body(field=field),
                headers=_h(tenant),
            )
            assert r.status_code == 422, r.text
            assert r.json()["detail"] == {"error": "invalid_check_path"}
    assert reads.calls == []


async def test_record_sample_refuses_write_tool(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = _reads(monkeypatch)
    tenant, _dept, agent_id = await _seed(app_session)
    async with _http() as c:
        write = await c.post(
            f"{_base(agent_id)}/record-sample",
            json=_read_body(readTool="update_record"),
            headers=_h(tenant),
        )
        elsewhere = await c.post(
            f"{_base(agent_id)}/record-sample",
            json={**_read_body(), "connection": "email"},
            headers=_h(tenant),
        )
    assert write.status_code == 422, write.text
    assert write.json()["detail"] == {"error": "read_not_allowed"}
    assert elsewhere.status_code == 422, elsewhere.text
    assert elsewhere.json()["detail"] == {"error": "unknown_connection"}
    assert reads.calls == []


async def test_record_reads_answer_refused_and_failed_reads(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.guardrails.setup_read import SetupReadFailed

    tenant, _dept, agent_id = await _seed(app_session)
    url = f"{_base(agent_id)}/record-value"
    async with _http() as c:
        _reads(monkeypatch, SetupReadRefused("get_record"))
        refused = await c.post(url, json=_read_body(), headers=_h(tenant))
        _reads(monkeypatch, SetupReadRefused("odoo", reason="personal_login"))
        personal = await c.post(url, json=_read_body(), headers=_h(tenant))
        _reads(monkeypatch, SetupReadFailed("timeout"))
        failed = await c.post(url, json=_read_body(), headers=_h(tenant))
        _reads(monkeypatch, {"record": {"id": 999, "amount_total": 1.0}})
        other = await c.post(
            f"{_base(agent_id)}/record-sample", json=_read_body(), headers=_h(tenant)
        )
    assert refused.status_code == 422
    assert refused.json()["detail"] == {"error": "read_not_allowed"}
    # Each person's own login: no one identity to read with.
    assert personal.status_code == 422
    assert personal.json()["detail"] == {"error": "personal_login"}
    assert failed.status_code == 502
    assert failed.json()["detail"] == {"error": "read_failed"}
    assert other.status_code == 422
    assert other.json()["detail"] == {"error": "record_unusable", "reason": "id_mismatch"}


async def test_setup_reads_are_rate_limited_per_agent(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.guardrails import setup_audit

    monkeypatch.setattr(setup_audit, "SETUP_READS_PER_WINDOW", 2)
    reads = _reads(monkeypatch)
    tenant, _dept, agent_id = await _seed(app_session)
    _other_tenant, _d, other_agent = await _seed(app_session)
    url = f"{_base(agent_id)}/record-sample"
    async with _http() as c:
        first = [await c.post(url, json=_read_body(), headers=_h(tenant)) for _ in range(2)]
        third = await c.post(url, json=_read_body(), headers=_h(tenant))
        value = await c.post(
            f"{_base(agent_id)}/record-value", json=_read_body(), headers=_h(tenant)
        )
        elsewhere = await c.post(
            f"{_base(other_agent)}/record-sample", json=_read_body(), headers=_h(_other_tenant)
        )
    assert [r.status_code for r in first] == [200, 200]
    assert third.status_code == 429
    assert third.json()["detail"] == {"error": "too_many_reads"}
    assert int(third.headers["Retry-After"]) >= 1
    assert value.status_code == 429  # one budget for every setup read
    assert elsewhere.status_code == 200  # per agent
    assert len(reads.calls) == 3


async def test_own_action_endpoint_returns_a_draft_not_saved(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    from unittest.mock import patch

    from oc8.modelrouter.types import CompletionResult, ToolCall, Usage

    answer = {
        "connection": "odoo",
        "tool": "update_record",
        "match": CONFIRM_MATCH,
        "label": "Angebote bestätigen",
    }

    async def _complete(db: Any, router: Any, **kwargs: Any) -> CompletionResult:
        return CompletionResult(
            text="",
            tool_calls=[ToolCall(id="c", name="set_own_action", arguments=answer)],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="anthropic",
            model="claude-haiku",
        )

    tenant, _dept, agent_id = await _seed(app_session)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        before = dict(agent.guardrails)
    with patch("oc8.copilot.guardrail_interpret.complete_with_fallback", _complete):
        async with _http() as c:
            r = await c.post(
                f"{_base(agent_id)}/own-action",
                json={"text": "Angebote bestätigen", "connection": "odoo"},
                headers=_h(tenant),
            )
            elsewhere = await c.post(
                f"{_base(agent_id)}/own-action",
                json={"text": "Angebote bestätigen", "connection": "email"},
                headers=_h(tenant),
            )
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["action"] == CONFIRM
    assert got["understoodAs"]["de"].startswith("Angebote bestätigen: update_record mit ")
    assert got["check"]["check"] == "checkable"
    assert elsewhere.status_code == 422
    assert elsewhere.json()["detail"] == {"error": "unknown_connection"}
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None and agent.guardrails == before


async def test_own_action_endpoint_not_understood(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    from unittest.mock import patch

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

    tenant, _dept, agent_id = await _seed(app_session)
    with patch("oc8.copilot.guardrail_interpret.complete_with_fallback", _complete):
        async with _http() as c:
            r = await c.post(
                f"{_base(agent_id)}/own-action", json={"text": "Sei nett"}, headers=_h(tenant)
            )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "not_understood"}


async def test_retest_resets_status(
    app_session: AppSessionFactory, _odoo: None, _spawned: list[Any]
) -> None:
    from oc8.guardrails.model import GuardrailRule, rule_hash

    rule = _snake(_record_rule())
    tenant, dept_id, agent_id = await _seed(
        app_session, guardrails=_stored(rule, own_actions=False)
    )
    await _may_see_invoices(app_session, tenant, dept_id)
    async with app_session(tenant) as db:
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant,
                agent_id=agent_id,
                rule_id="rec",
                rule_hash=rule_hash(GuardrailRule.model_validate(rule)),
                check="uncheckable",
                detail={"reason": "test_failed", "failure": "no_example"},
            )
        )
    url = f"{_base(agent_id)}/rules/rec/retest"
    async with _http() as c:
        r = await c.post(url, json={"exampleId": "INV-7"}, headers=_h(tenant))
        assert r.status_code == 204, r.text
        got = await c.get(_base(agent_id), headers=_h(tenant))
        missing = await c.post(f"{_base(agent_id)}/rules/nope/retest", headers=_h(tenant))
        bad = await c.post(url, json={"exampleId": "x" * 65}, headers=_h(tenant))
        flag = await c.post(url, json={"exampleId": True}, headers=_h(tenant))
    status_ = got.json()["rules"][0]["status"]
    assert status_["check"] == "pending"
    assert status_["detail"] == {"reason": "test_pending", "example_id": "INV-7"}
    assert status_["checkPath"] is None
    assert _spawned  # a refresh tests it
    assert missing.status_code == 404
    assert bad.status_code == 422
    assert bad.json()["detail"] == {"error": "invalid_example_id"}
    assert flag.status_code == 422
    assert flag.json()["detail"] == {"error": "invalid_example_id"}


async def test_retest_refuses_a_rule_without_record_condition(
    app_session: AppSessionFactory, _odoo: None, _spawned: list[Any]
) -> None:
    plain = {"id": "p", "scope": {"connection": "odoo"}, "state": "approval", "accepted": True}
    tenant, _dept, agent_id = await _seed(app_session, guardrails=_stored(plain, own_actions=False))
    async with _http() as c:
        r = await c.post(f"{_base(agent_id)}/rules/p/retest", headers=_h(tenant))
    assert r.status_code == 422
    assert r.json()["detail"] == {"error": "no_record_condition"}


async def test_setup_endpoints_hide_an_agent_of_another_tenant(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reads(monkeypatch)
    _tenant, _dept, agent_id = await _seed(app_session)
    other, _d, _a = await _seed(app_session)
    async with _http() as c:
        sample = await c.post(
            f"{_base(agent_id)}/record-sample", json=_read_body(), headers=_h(other)
        )
        retest = await c.post(f"{_base(agent_id)}/rules/rec/retest", headers=_h(other))
    assert sample.status_code == 404
    assert retest.status_code == 404


# -- fix round 1 ----------------------------------------------------------------------


async def _audits(app_session: AppSessionFactory, tenant: uuid.UUID, action: str) -> list[Any]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AuditEvent)
                    .where(m.AuditEvent.action == action)
                    .order_by(m.AuditEvent.seq)
                )
            )
            .scalars()
            .all()
        )


SETUP_READ_KEYS = {
    "agent_id",
    "endpoint",
    "connection",
    "tool",
    "read_tool",
    "entity",
    "field",
    "outcome",
}


async def test_setup_reads_are_audited_without_record_values(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.guardrails.setup_read import SetupReadFailed

    _reads(monkeypatch)
    tenant, _dept, agent_id = await _seed(app_session)
    async with _http() as c:
        fields = await c.post(
            f"{_base(agent_id)}/record-fields",
            json={"connection": "odoo", "tool": "update_record", "entity": "account.move"},
            headers=_h(tenant),
        )
        sample = await c.post(
            f"{_base(agent_id)}/record-sample", json=_read_body(), headers=_h(tenant)
        )
        value = await c.post(
            f"{_base(agent_id)}/record-value", json=_read_body(), headers=_h(tenant)
        )
        _reads(monkeypatch, SetupReadFailed("timeout"))
        failed = await c.post(
            f"{_base(agent_id)}/record-value", json=_read_body(), headers=_h(tenant)
        )
    assert [r.status_code for r in (fields, sample, value, failed)] == [200, 200, 200, 502]
    events = await _audits(app_session, tenant, "agent.guardrail_setup_read")
    assert [e.resource["endpoint"] for e in events] == [
        "record_fields",
        "record_sample",
        "record_value",
        "record_value",
    ]
    for event in events:
        assert set(event.resource) == SETUP_READ_KEYS
        assert event.actor_type == "operator" and event.actor_id is not None
        assert event.resource["agent_id"] == str(agent_id)
        assert event.resource["connection"] == "odoo"
        text = json.dumps(event.resource)
        assert all(s not in text for s in ("3240", "SECRET-PARTNER", "INTERN-77"))
    _fields, got_sample, got_value, got_failed = (e.resource for e in events)
    assert _fields["tool"] == "update_record" and _fields["entity"] == "account.move"
    # The Odoo seam lists no schema resource: nothing was read, and it says so.
    assert _fields["outcome"] == "no_schema_resource" and _fields["read_tool"] is None
    assert got_sample["read_tool"] == "get_record"
    assert got_sample["entity"] == "account.move"
    assert got_sample["field"] is None  # the sample reads every field name
    assert got_sample["outcome"] == "ok"
    assert got_value["field"] == "record.amount_total"
    assert got_failed["outcome"] == "read_failed"


async def test_retest_is_audited(
    app_session: AppSessionFactory, _odoo: None, _spawned: list[Any]
) -> None:
    rule = _snake(_record_rule())
    tenant, _dept, agent_id = await _seed(app_session, guardrails=_stored(rule, own_actions=False))
    async with _http() as c:
        ok = await c.post(
            f"{_base(agent_id)}/rules/rec/retest",
            json={"exampleId": "y" * 64},
            headers=_h(tenant),
        )
        missing = await c.post(f"{_base(agent_id)}/rules/nope/retest", headers=_h(tenant))
    assert (ok.status_code, missing.status_code) == (204, 404)
    events = await _audits(app_session, tenant, "agent.guardrail_rule.retested")
    assert [e.resource["outcome"] for e in events] == ["ok", "not_found"]
    first = events[0].resource
    assert set(first) == {
        "agent_id",
        "rule_id",
        "connection",
        "read_tools",
        "entity",
        "outcome",
    }
    assert first["entity"] is None
    assert first["rule_id"] == "rec"
    assert first["connection"] == "odoo"
    assert first["read_tools"] == ["get_record"]
    assert events[0].actor_id is not None


async def test_retest_takes_from_the_read_budget(
    app_session: AppSessionFactory,
    _odoo: None,
    _spawned: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.guardrails import setup_audit

    monkeypatch.setattr(setup_audit, "SETUP_READS_PER_WINDOW", 1)
    _reads(monkeypatch)
    rule = _snake(_record_rule())
    tenant, _dept, agent_id = await _seed(app_session, guardrails=_stored(rule, own_actions=False))
    async with _http() as c:
        retested = await c.post(f"{_base(agent_id)}/rules/rec/retest", headers=_h(tenant))
        sample = await c.post(
            f"{_base(agent_id)}/record-sample", json=_read_body(), headers=_h(tenant)
        )
        again = await c.post(f"{_base(agent_id)}/rules/rec/retest", headers=_h(tenant))
    assert retested.status_code == 204
    assert sample.status_code == 429
    assert again.status_code == 429


async def test_record_value_reads_a_boolean_and_types_doubt_as_none(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reads(monkeypatch, {"record": {"id": 412, "is_paid": False}})
    tenant, _dept, agent_id = await _seed(app_session)
    body = _read_body(field="record.is_paid")
    async with _http() as c:
        flag = await c.post(
            f"{_base(agent_id)}/record-value", json={**body, "boolean": True}, headers=_h(tenant)
        )
        plain = await c.post(f"{_base(agent_id)}/record-value", json=body, headers=_h(tenant))
    assert flag.status_code == 200, flag.text
    assert flag.json() == {"path": "record.is_paid", "type": "boolean", "value": False}
    # An empty Odoo field read as a value is doubt: no value, no type.
    assert plain.json() == {"path": "record.is_paid", "type": None, "value": None}


async def test_record_value_answers_an_id_mismatch_like_the_sample(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reads(monkeypatch, {"record": {"id": 999, "amount_total": 1.0}})
    tenant, _dept, agent_id = await _seed(app_session)
    async with _http() as c:
        value = await c.post(
            f"{_base(agent_id)}/record-value", json=_read_body(), headers=_h(tenant)
        )
        sample = await c.post(
            f"{_base(agent_id)}/record-sample", json=_read_body(), headers=_h(tenant)
        )
    assert value.status_code == sample.status_code == 422
    assert value.json() == sample.json()
    assert value.json()["detail"] == {"error": "record_unusable", "reason": "id_mismatch"}


async def test_a_personal_agent_is_refused_to_anybody_but_its_owner(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.departments.personal import (
        ENABLED_KEY,
        FRAME_KEY,
        get_or_create_personal_department,
    )

    reads = _reads(monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t{tenant.hex[:8]}",
                name="T",
                tier="standard",
                region="eu",
                settings={ENABLED_KEY: True, FRAME_KEY: {"odoo": ODOO}},
            )
        )
        owner = m.OrgMember(tenant_id=tenant, subject="ada", subject_uuid=subject_uuid_for("ada"))
        db.add(owner)
        await db.flush()
        dept = await get_or_create_personal_department(db, member=owner)
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Mia",
            narrowing={"tools": {"odoo": ODOO}},
            definition={},
            guardrails=_stored(_snake(_record_rule()), own_actions=False),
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
        agent_id = agent.id
    admin = _h(tenant)  # an org admin, not the owner
    async with _http() as c:
        answers = [
            await c.post(
                f"{_base(agent_id)}/record-fields",
                json={"connection": "odoo", "tool": "update_record"},
                headers=admin,
            ),
            await c.post(f"{_base(agent_id)}/record-sample", json=_read_body(), headers=admin),
            await c.post(f"{_base(agent_id)}/record-value", json=_read_body(), headers=admin),
            await c.post(f"{_base(agent_id)}/rules/rec/retest", headers=admin),
            await c.post(f"{_base(agent_id)}/own-action", json={"text": "Angebote"}, headers=admin),
        ]
    assert [r.status_code for r in answers] == [404] * 5
    assert reads.calls == []


async def test_put_caps_the_own_actions(app_session: AppSessionFactory, _odoo: None) -> None:
    tenant, _dept, agent_id = await _seed(app_session)

    def own(n: int) -> dict[str, Any]:
        match = {"model": f"x.model{n}", "values.state": "sale"}
        oid = own_action_id("odoo", "update_record", match)
        return {**CONFIRM, "id": oid, "label": f"A{n}", "match": match}

    def body(count: int) -> dict[str, Any]:
        actions = [own(n) for n in range(count)]
        return {"schemaVersion": 1, "basic": "ausgewogen", "rules": [], "ownActions": actions}

    async with _http() as c:
        full = await c.put(_base(agent_id), json=body(100), headers=_h(tenant))
        over = await c.put(_base(agent_id), json=body(101), headers=_h(tenant))
    assert full.status_code == 200, full.text
    assert over.status_code == 422, over.text


# -- fix round 2 ----------------------------------------------------------------------


async def test_early_refusals_are_audited(
    app_session: AppSessionFactory,
    _odoo: None,
    _spawned: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal before the read is audited too, one row each, no value."""
    from oc8.guardrails import setup_audit

    reads = _reads(monkeypatch)
    rule = _snake(_record_rule())
    tenant, _dept, agent_id = await _seed(app_session, guardrails=_stored(rule, own_actions=False))
    base = _base(agent_id)
    async with _http() as c:
        elsewhere = await c.post(
            f"{base}/record-sample",
            json={**_read_body(), "connection": "email"},
            headers=_h(tenant),
        )
        broken = await c.post(
            f"{base}/record-sample", json=_read_body(idArg="nope"), headers=_h(tenant)
        )
        no_field = await c.post(
            f"{base}/record-value", json=_read_body(field=""), headers=_h(tenant)
        )
        monkeypatch.setattr(setup_audit, "SETUP_READS_PER_WINDOW", 0)
        limited = [
            await c.post(
                f"{base}/record-fields",
                json={"connection": "odoo", "tool": "update_record"},
                headers=_h(tenant),
            ),
            await c.post(f"{base}/record-sample", json=_read_body(), headers=_h(tenant)),
            await c.post(f"{base}/record-value", json=_read_body(), headers=_h(tenant)),
            await c.post(f"{base}/rules/rec/retest", headers=_h(tenant)),
        ]
    assert [r.status_code for r in (elsewhere, broken, no_field)] == [422, 422, 422]
    assert no_field.json()["detail"] == {"error": "invalid_check_path"}
    assert [r.status_code for r in limited] == [429] * 4
    assert reads.calls == []
    reads_audit = await _audits(app_session, tenant, "agent.guardrail_setup_read")
    assert [(e.resource["endpoint"], e.resource["outcome"]) for e in reads_audit] == [
        ("record_sample", "unknown_connection"),
        ("record_sample", "invalid_check_path"),
        ("record_value", "field_required"),
        ("record_fields", "too_many_reads"),
        ("record_sample", "too_many_reads"),
        ("record_value", "too_many_reads"),
    ]
    retests = await _audits(app_session, tenant, "agent.guardrail_rule.retested")
    assert [e.resource["outcome"] for e in retests] == ["too_many_reads"]
    for event in [*reads_audit, *retests]:
        text = json.dumps(event.resource)
        assert all(v not in text for v in ("3240", "SECRET-PARTNER", "INTERN-77"))
        assert event.resource["agent_id"] == str(agent_id)


async def test_a_failed_entity_lookup_masks_nothing(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit's entity lookup failing neither hides the read's answer nor
    skips the audit."""
    from oc8.api.v1 import agent_guardrails

    _reads(monkeypatch, {"record": {"id": 999}})
    tenant, _dept, agent_id = await _seed(app_session)

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("catalog down")

    monkeypatch.setattr(agent_guardrails, "action_catalog", broken)
    async with _http() as c:
        r = await c.post(f"{_base(agent_id)}/record-sample", json=_read_body(), headers=_h(tenant))
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "record_unusable", "reason": "id_mismatch"}
    [event] = await _audits(app_session, tenant, "agent.guardrail_setup_read")
    assert event.resource["outcome"] == "id_mismatch"
    assert event.resource["entity"] is None


async def test_viewers_do_not_see_the_retest_example_id(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    from oc8.authz.permissions import SEAT_VIEWER
    from oc8.guardrails.model import GuardrailRule, rule_hash

    rule = _snake(_record_rule())
    tenant, dept_id, agent_id = await _seed(
        app_session, guardrails=_stored(rule, own_actions=False)
    )
    await _may_see_invoices(app_session, tenant, dept_id)
    async with app_session(tenant) as db:
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant,
                agent_id=agent_id,
                rule_id="rec",
                rule_hash=rule_hash(GuardrailRule.model_validate(rule)),
                check="pending",
                detail={"reason": "test_pending", "example_id": "INV-7"},
            )
        )
        member = m.OrgMember(tenant_id=tenant, subject="vic", subject_uuid=subject_uuid_for("vic"))
        db.add(member)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=dept_id,
                seat_role=SEAT_VIEWER,
                agent_manage=False,
            )
        )
    async with _http() as c:
        viewer = await c.get(_base(agent_id), headers=_h(tenant, "vic", "member"))
        editor = await c.get(_base(agent_id), headers=_h(tenant))
    assert viewer.json()["rules"][0]["status"]["detail"] == {"reason": "test_pending"}
    assert "INV-7" not in viewer.text
    assert editor.json()["rules"][0]["status"]["detail"]["example_id"] == "INV-7"


# -- the base check path the picker reads with ----------------------------------------


async def _check_path(
    agent_id: uuid.UUID, tenant: uuid.UUID, headers: dict[str, str] | None = None, **body: Any
) -> Any:
    async with _http() as c:
        return await c.post(
            f"{_base(agent_id)}/record-check-path",
            json={"connection": "odoo", "tool": "update_record", **body},
            headers=headers or _h(tenant),
        )


async def test_record_check_path_fixes_the_entity_and_reads_nothing(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.guardrails.model import CheckPath
    from oc8.guardrails.record_source import seam_problem
    from oc8.guardrails.status import agent_catalog

    reads = _reads(monkeypatch)
    tenant, _dept, agent_id = await _seed(app_session)
    r = await _check_path(agent_id, tenant, entity="account.move")
    assert r.status_code == 200, r.text
    assert r.json() == {
        "readTool": "get_record",
        "fromCall": {"record_id": "record_id"},
        "idArg": "record_id",
        "fixed": {"model": "account.move"},
        "callGuard": {"model": "account.move"},
        "responseId": "record.id",
        "field": "record",
    }
    chosen = await _check_path(agent_id, tenant, entity="account.move", field="record.amount_total")
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["fixed"] == {"model": "account.move", "fields": ["amount_total"]}
    assert chosen.json()["field"] == "record.amount_total"
    assert reads.calls == []
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        conn = next(c for c in await agent_catalog(db, agent) if c.connection == "odoo")
    for got in (r.json(), chosen.json()):
        cp = CheckPath.model_validate(
            {
                "read_tool": got["readTool"],
                "from_call": got["fromCall"],
                "id_arg": got["idArg"],
                "fixed": got["fixed"],
                "call_guard": got["callGuard"],
                "response_id": got["responseId"],
                "field": got["field"],
            }
        )
        assert seam_problem(conn, cp) is None


async def test_record_check_path_needs_the_entity_the_call_names(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    """Odoo's update_record takes its model from the call: the sample can
    only be read for a model the person names."""
    tenant, _dept, agent_id = await _seed(app_session)
    without = await _check_path(agent_id, tenant)
    assert without.status_code == 422, without.text
    assert without.json()["detail"] == {"error": "entity_required"}
    bad = await _check_path(agent_id, tenant, entity="account.move; drop")
    assert bad.status_code == 422
    outside = await _check_path(agent_id, tenant, entity="account.move", field="other.x")
    assert outside.status_code == 422
    assert outside.json()["detail"] == {"error": "invalid_check_path"}


async def test_record_check_path_refuses_a_connection_without_a_seam(
    app_session: AppSessionFactory, _odoo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.guardrails.record_source.lookup_spec", lambda _config: None)
    tenant, _dept, agent_id = await _seed(app_session)
    r = await _check_path(agent_id, tenant, entity="account.move")
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "no_record_lookup"}
    events = await _audits(app_session, tenant, "agent.guardrail_setup_read")
    assert events[-1].resource["endpoint"] == "record_check_path"
    assert events[-1].resource["outcome"] == "no_record_lookup"


async def test_record_check_path_is_for_editors_and_audited_without_values(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    from oc8.authz.permissions import SEAT_VIEWER
    from oc8.guardrails import setup_audit

    tenant, dept_id, agent_id = await _seed(app_session)
    async with app_session(tenant) as db:
        member = m.OrgMember(tenant_id=tenant, subject="vic", subject_uuid=subject_uuid_for("vic"))
        db.add(member)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=dept_id,
                seat_role=SEAT_VIEWER,
                agent_manage=False,
            )
        )
    viewer = await _check_path(
        agent_id, tenant, headers=_h(tenant, "vic", "member"), entity="account.move"
    )
    assert viewer.status_code in (403, 404), viewer.text
    editor = await _check_path(agent_id, tenant, entity="account.move", field="record.ref")
    assert editor.status_code == 200, editor.text
    # Nothing was read, so nothing was counted against the read budget.
    assert not setup_audit._setup_reads.get(agent_id)
    assert not await _budget_keys(tenant)
    events = await _audits(app_session, tenant, "agent.guardrail_setup_read")
    got = events[-1].resource
    assert set(got) == SETUP_READ_KEYS
    assert got["endpoint"] == "record_check_path"
    assert got["outcome"] == "check_path_only"
    assert got["read_tool"] == "get_record" and got["entity"] == "account.move"
    assert got["field"] == "record.ref"
    assert all(s not in json.dumps(got) for s in ("3240", "SECRET-PARTNER", "INTERN-77"))


async def test_catalog_says_which_connection_a_capa_created(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    tenant, _dept, agent_id = await _seed(app_session)
    async with _http() as c:
        r = await c.get(_base(agent_id), headers=_h(tenant))
    assert r.status_code == 200, r.text
    assert [a["capa"] for a in r.json()["actions"]] == [True]


# -- a retest on the person's entity (a check path whose entity is the call's) -------

#: A check path whose entity comes from each call (`update_record`'s `model`).
SNAKE_FROM_CALL: dict[str, Any] = {
    **SNAKE_CHECK_PATH,
    "from_call": {"record_id": "record_id", "model": "model"},
    "fixed": {"fields": ["amount_total"]},
    "call_guard": {},
}


def _from_call_rule() -> dict[str, Any]:
    rule = _snake(_record_rule())
    rule["conditions"][0]["field"]["check_path"] = dict(SNAKE_FROM_CALL)
    return rule


async def _from_call_agent(
    app_session: AppSessionFactory,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    raw = _from_call_rule()
    stored = _stored(own_actions=False)
    stored["rules"] = [raw]
    return await _seed(app_session, guardrails=stored)


async def test_a_retest_on_the_persons_entity_tests_an_entity_from_the_call(
    app_session: AppSessionFactory,
    _odoo: None,
    _spawned: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.guardrails import status as st

    tenant, dept_id, agent_id = await _from_call_agent(app_session)
    await _may_see_invoices(app_session, tenant, dept_id)
    url = f"{_base(agent_id)}/rules/rec/retest"
    async with _http() as c:
        before = await c.get(_base(agent_id), headers=_h(tenant))
        r = await c.post(url, json={"exampleId": 412, "entity": "account.move"}, headers=_h(tenant))
        assert r.status_code == 204, r.text
        got = await c.get(_base(agent_id), headers=_h(tenant))
    assert before.json()["rules"][0]["status"]["entityFromCall"] is True
    assert got.json()["rules"][0]["status"]["detail"] == {
        "reason": "test_pending",
        "example_id": 412,
        "entity": "account.move",
    }
    reads = _reads(monkeypatch)
    tests = await st.pending_probe(tenant, agent_id)
    [test] = tests.values()
    assert test is not None and test.ok, test
    assert reads.calls == [
        ("get_record", {"fields": ["amount_total"], "record_id": 412, "model": "account.move"})
    ]
    [event] = await _audits(app_session, tenant, "agent.guardrail_rule.retested")
    assert event.resource["entity"] == "account.move"
    assert event.resource["outcome"] == "ok"


async def test_a_retest_without_an_entity_stays_entity_from_call(
    app_session: AppSessionFactory,
    _odoo: None,
    _spawned: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.guardrails import status as st

    tenant, _dept, agent_id = await _from_call_agent(app_session)
    async with _http() as c:
        r = await c.post(
            f"{_base(agent_id)}/rules/rec/retest", json={"exampleId": 412}, headers=_h(tenant)
        )
    assert r.status_code == 204, r.text
    reads = _reads(monkeypatch)
    [test] = (await st.pending_probe(tenant, agent_id)).values()
    assert test is not None and (test.ok, test.reason) == (False, "entity_from_call")
    assert reads.calls == []


async def test_a_fixed_entity_is_not_entity_from_call(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    rule = _snake(_record_rule())
    tenant, _dept, agent_id = await _seed(app_session, guardrails=_stored(rule, own_actions=False))
    async with _http() as c:
        got = await c.get(_base(agent_id), headers=_h(tenant))
    assert got.json()["rules"][0]["status"]["entityFromCall"] is False


async def test_a_retest_refuses_an_unusable_entity(
    app_session: AppSessionFactory, _odoo: None, _spawned: list[Any]
) -> None:
    tenant, _dept, agent_id = await _from_call_agent(app_session)
    url = f"{_base(agent_id)}/rules/rec/retest"
    async with _http() as c:
        bad = [
            await c.post(url, json={"entity": e}, headers=_h(tenant))
            for e in ("1move", "account move", "a" * 65, 7)
        ]
    for r in bad:
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == {"error": "invalid_entity"}
    events = await _audits(app_session, tenant, "agent.guardrail_rule.retested")
    assert [e.resource["outcome"] for e in events] == ["invalid_entity"] * 4
    assert events[2].resource["entity"] == "a" * 64
    assert events[3].resource["entity"] is None


async def test_viewers_do_not_see_the_retest_entity(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    from oc8.authz.permissions import SEAT_VIEWER
    from oc8.guardrails.model import GuardrailRule, rule_hash

    rule = _from_call_rule()
    stored = _stored(own_actions=False)
    stored["rules"] = [rule]
    tenant, dept_id, agent_id = await _seed(app_session, guardrails=stored)
    await _may_see_invoices(app_session, tenant, dept_id)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        # A payslip is of no area: only an agent released for everything shows it.
        await release_agent(db, agent, dept_id, "odoo")
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant,
                agent_id=agent_id,
                rule_id="rec",
                rule_hash=rule_hash(GuardrailRule.model_validate(rule)),
                check="pending",
                detail={"reason": "test_pending", "example_id": 7, "entity": "hr.payslip"},
            )
        )
        member = m.OrgMember(tenant_id=tenant, subject="vic", subject_uuid=subject_uuid_for("vic"))
        db.add(member)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=dept_id,
                seat_role=SEAT_VIEWER,
                agent_manage=False,
            )
        )
    async with _http() as c:
        viewer = await c.get(_base(agent_id), headers=_h(tenant, "vic", "member"))
        editor = await c.get(_base(agent_id), headers=_h(tenant))
    assert viewer.json()["rules"][0]["status"]["detail"] == {"reason": "test_pending"}
    assert "hr.payslip" not in viewer.text
    assert editor.json()["rules"][0]["status"]["detail"]["entity"] == "hr.payslip"


async def test_the_tested_entities_scope_the_how_for_editors_only(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    from oc8.authz.permissions import SEAT_VIEWER
    from oc8.guardrails.model import GuardrailRule, rule_hash

    rule = _from_call_rule()
    stored = _stored(own_actions=False)
    stored["rules"] = [rule]
    tenant, dept_id, agent_id = await _seed(app_session, guardrails=stored)
    async with app_session(tenant) as db:
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant,
                agent_id=agent_id,
                rule_id="rec",
                rule_hash=rule_hash(GuardrailRule.model_validate(rule)),
                check="checkable",
                detail={
                    "how": "Feld 'amount_total' aus dem Datensatz",
                    "how_en": "Field 'amount_total' of the record",
                    "tested_entities": ["account.move", "hr.payslip"],
                },
                check_path={
                    "conditions": [
                        {
                            "index": 0,
                            "read_tool": "get_record",
                            "example_id": 412,
                            "entity": "hr.payslip",
                            "value": 1.0,
                        }
                    ]
                },
            )
        )
        member = m.OrgMember(tenant_id=tenant, subject="vic", subject_uuid=subject_uuid_for("vic"))
        db.add(member)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=dept_id,
                seat_role=SEAT_VIEWER,
                agent_manage=False,
            )
        )
    async with _http() as c:
        viewer = await c.get(_base(agent_id), headers=_h(tenant, "vic", "member"))
        editor = await c.get(_base(agent_id), headers=_h(tenant))
    assert "hr.payslip" not in viewer.text
    assert "tested_entities" not in viewer.json()["rules"][0]["status"]["detail"]
    got = editor.json()["rules"][0]["status"]
    assert got["detail"]["tested_entities"] == ["account.move", "hr.payslip"]
    assert got["detail"]["how"] == (
        "Feld 'amount_total' aus dem Datensatz; gilt nur für die getesteten "
        "Datensatz-Arten: account.move, hr.payslip"
    )
    assert got["detail"]["how_en"] == (
        "Field 'amount_total' of the record; applies only to the kinds of record "
        "tested: account.move, hr.payslip"
    )
    assert got["checkPath"][0]["entity"] == "hr.payslip"


async def test_entity_from_call_follows_the_seams_entity_argument(
    app_session: AppSessionFactory, _odoo: None
) -> None:
    """Only the seam's entity argument makes a check path take its entity
    from the call: any other extra argument (which the seam would refuse)
    gives no field that could not work."""
    rule = _from_call_rule()
    rule["conditions"][0]["field"]["check_path"]["from_call"] = {
        "record_id": "record_id",
        "other": "other",
    }
    stored = _stored(own_actions=False)
    stored["rules"] = [rule]
    tenant, _dept, agent_id = await _seed(app_session, guardrails=stored)
    async with _http() as c:
        got = await c.get(_base(agent_id), headers=_h(tenant))
    assert got.json()["rules"][0]["status"]["entityFromCall"] is False


async def test_a_retest_entity_on_a_fixed_entity_is_not_kept(
    app_session: AppSessionFactory, _odoo: None, _spawned: list[Any]
) -> None:
    rule = _snake(_record_rule())
    tenant, dept_id, agent_id = await _seed(
        app_session, guardrails=_stored(rule, own_actions=False)
    )
    await _may_see_invoices(app_session, tenant, dept_id)
    async with _http() as c:
        r = await c.post(
            f"{_base(agent_id)}/rules/rec/retest",
            json={"exampleId": 412, "entity": "sale.order"},
            headers=_h(tenant),
        )
        got = await c.get(_base(agent_id), headers=_h(tenant))
    assert r.status_code == 204, r.text
    assert got.json()["rules"][0]["status"]["detail"] == {
        "reason": "test_pending",
        "example_id": 412,
    }


async def test_the_browser_may_read_retry_after_across_origins(
    app_session: AppSessionFactory,
) -> None:
    """The rule editor runs on another origin than the API in development
    (8080 -> 8099): a refusal's `Retry-After` reaches it only when CORS
    exposes it, so the 429 can name the wait."""
    from oc8.config import get_settings

    origin = get_settings().cors_origin_list[0]
    async with _http() as c:
        r = await c.get("/health", headers={"Origin": origin})
    exposed = r.headers.get("access-control-expose-headers", "").lower()
    assert "retry-after" in [h.strip() for h in exposed.split(",")]
