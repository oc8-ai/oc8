"""`GET /agent-templates/catalog` and `POST /agents/{id}/hire-copy`.

The catalog lists what a person may start a new agent from: the capa agent
templates they may hire today, the agents they can see, and the agents others
shared as templates -- of those, only catalog fields, never the agent itself.
A hire copy starts a new agent from one of them, under the same department
rules as `POST /agents`. Every test mints its own tenant."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.auth import get_identity_provider
from oc8.capas.lifecycle import enable_plugin
from oc8.capas.service import install_plugin
from oc8.departments.personal import ENABLED_KEY
from oc8.main import create_app
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_CATALOG = "/api/v1/agent-templates/catalog"


def _h(tenant: uuid.UUID, subject: str, role: str = "member") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


@dataclass
class World:
    tenant: uuid.UUID
    ada_dept: uuid.UUID
    ada_agent: uuid.UUID
    bob_dept: uuid.UUID
    shared: uuid.UUID
    unshared: uuid.UUID
    assistant: uuid.UUID
    sales: uuid.UUID


async def _agent(
    db: Any, tenant: uuid.UUID, dept: uuid.UUID, name: str, **fields: Any
) -> uuid.UUID:
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept,
        name=name,
        role_title=fields.pop("role_title", f"{name} role"),
        mission=fields.pop("mission", f"{name} keeps things in order."),
        **fields,
    )
    db.add(agent)
    await db.flush()
    db.add(m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=agent.id))
    await publish_version(db, agent, origin="system")
    return agent.id


async def _world(app_session: AppSessionFactory) -> World:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t{tenant.hex[:8]}",
                name="T",
                tier="standard",
                region="eu",
                settings={ENABLED_KEY: True},
            )
        )
        await db.flush()
    # Each member's first request mints them; this one opens their personal
    # department too.
    async with _http() as c:
        for subject in ("ada", "bob"):
            r = await c.post("/api/v1/personal-department", headers=_h(tenant, subject))
            assert r.status_code == 200, r.text
    async with app_session(tenant) as db:
        depts = {
            d.owner_member_id: d
            for d in (
                await db.execute(
                    select(m.Department).where(m.Department.kind == DEPARTMENT_KIND_PERSONAL)
                )
            ).scalars()
        }
        members = {mem.subject: mem for mem in (await db.execute(select(m.OrgMember))).scalars()}
        members["bob"].display_name = "Bob Builder"
        ada_dept = depts[members["ada"].id].id
        bob_dept = depts[members["bob"].id].id
        sales = m.Department(tenant_id=tenant, name="Sales", frame={})
        db.add(sales)
        await db.flush()
        world = World(
            tenant=tenant,
            ada_dept=ada_dept,
            ada_agent=await _agent(db, tenant, ada_dept, "Ada's helper"),
            bob_dept=bob_dept,
            shared=await _agent(
                db,
                tenant,
                bob_dept,
                "Bob's planner",
                shared_as_template=True,
                mission="Plans the week. " + "word " * 60,
            ),
            unshared=await _agent(db, tenant, bob_dept, "Bob's diary"),
            assistant=await _agent(db, tenant, sales.id, "Assistant", is_tenant_assistant=True),
            sales=sales.id,
        )
    return world


async def _catalog(
    c: AsyncClient, tenant: uuid.UUID, subject: str, view: str, role: str = "member"
) -> list[dict[str, Any]]:
    r = await c.get(_CATALOG, params={"view": view}, headers=_h(tenant, subject, role))
    assert r.status_code == 200, r.text
    items: list[dict[str, Any]] = r.json()
    return items


async def test_agents_view_lists_visible_and_shared(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    async with _http() as c:
        items = await _catalog(c, w.tenant, "ada", "agents")
    by_id = {i["id"]: i for i in items}
    assert by_id[str(w.ada_agent)]["kind"] == "agent"
    assert by_id[str(w.ada_agent)]["scope"] == "personal"
    shared = by_id[str(w.shared)]
    assert shared["kind"] == "agent_shared"
    assert shared["sharedBy"] == "Bob Builder"
    assert shared["departmentName"] is None
    assert shared["label"] == "Bob's planner"
    assert shared["roleTitle"] == "Bob's planner role"
    assert shared["avatarSeed"] == str(w.shared)
    assert len(shared["summary"]) <= 160
    assert shared["summary"].startswith("Plans the week.")
    assert not shared["summary"].endswith(" ")
    assert shared["systems"] == []
    assert shared["hasTriggers"] is False
    assert (shared["knowledgeDropped"], shared["skillsDropped"]) == (0, 0)
    assert str(w.unshared) not in by_id
    assert str(w.assistant) not in by_id
    # Nothing but catalog fields: never the agent's configuration.
    assert not {"mission", "definition", "narrowing", "departmentId"} & set(shared)


async def test_agents_view_skips_what_cannot_be_copied(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        shared = await db.get(m.Agent, w.shared)
        assert shared is not None
        shared.status = "pending_approval"
    async with _http() as c:
        ids = {i["id"] for i in await _catalog(c, w.tenant, "ada", "agents")}
    assert str(w.shared) not in ids


async def test_shared_exposes_only_catalog_fields(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    async with _http() as c:
        items = await _catalog(c, w.tenant, "ada", "agents")
        assert str(w.shared) in {i["id"] for i in items}
        r = await c.get(f"/api/v1/agents/{w.shared}", headers=_h(w.tenant, "ada"))
        assert r.status_code == 404, r.text


def _template(name: str, scope: str) -> dict[str, Any]:
    return {
        "name": name,
        "version": "1.0.0",
        "type": "agent_template",
        "trust": "first_party",
        "summary": f"{name} summary",
        "agent_template": {"name": "Mia", "mission": "Keep the day in order.", "scope": scope},
    }


async def test_capas_view_matches_existing_lists(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        for name, scope in (("tpl-personal", "personal"), ("tpl-dept", "department")):
            version = await install_plugin(
                db, tenant_id=w.tenant, manifest_data=_template(name, scope)
            )
            await enable_plugin(
                db, tenant_id=w.tenant, capa_id=version.capa_id, granted_permissions=[]
            )
    async with _http() as c:
        for subject, role in (("root", "org_admin"), ("ada", "member")):
            headers = _h(w.tenant, subject, role)
            expected: set[str] = set()
            dept = await c.get("/api/v1/capas/agent-templates", headers=headers)
            if dept.status_code == 200:
                expected |= {t["capaId"] for t in dept.json()}
            personal = await c.get("/api/v1/personal-department/templates", headers=headers)
            if personal.status_code == 200:
                expected |= {t["capaId"] for t in personal.json()}
            items = await _catalog(c, w.tenant, subject, "capas", role)
            assert {i["id"] for i in items} == expected, subject
            assert {i["kind"] for i in items} <= {"capa_installed"}
            assert expected, subject
        # The member sees only the personal one; the admin both.
        ada = await _catalog(c, w.tenant, "ada", "capas")
        assert [i["scope"] for i in ada] == ["personal"]


async def test_hire_copy_shared_into_own_personal_department(
    app_session: AppSessionFactory,
) -> None:
    w = await _world(app_session)
    async with _http() as c:
        r = await c.post(
            f"/api/v1/agents/{w.shared}/hire-copy",
            json={"departmentId": str(w.ada_dept), "name": "My planner"},
            headers=_h(w.tenant, "ada"),
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["dropped"] == {"knowledge": 0, "skills": 0, "rules": 0}
        assert body["triggersOff"] == []
        mine = await c.get(f"/api/v1/agents/{body['agentId']}", headers=_h(w.tenant, "ada"))
        assert mine.status_code == 200, mine.text
    async with app_session(w.tenant) as db:
        copy = await db.get(m.Agent, uuid.UUID(body["agentId"]))
        assert copy is not None
        assert copy.department_id == w.ada_dept
        assert copy.name == "My planner"
        assert copy.mission.startswith("Plans the week.")
        assert copy.shared_as_template is False
        events = (
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == "agent.created")))
            .scalars()
            .all()
        )
        hired = [e for e in events if e.resource.get("agent_id") == body["agentId"]]
        assert len(hired) == 1
        assert hired[0].resource["source"] == {"kind": "agent", "agent_id": str(w.shared)}


async def test_hire_copy_after_unshare_404(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        shared = await db.get(m.Agent, w.shared)
        assert shared is not None
        shared.shared_as_template = False
    async with _http() as c:
        r = await c.post(
            f"/api/v1/agents/{w.shared}/hire-copy",
            json={"departmentId": str(w.ada_dept)},
            headers=_h(w.tenant, "ada"),
        )
    assert r.status_code == 404, r.text
    async with app_session(w.tenant) as db:
        count = len(
            (await db.execute(select(m.Agent).where(m.Agent.department_id == w.ada_dept))).all()
        )
    assert count == 1  # only Ada's own helper


async def test_hire_copy_refuses_department_without_hire_right(
    app_session: AppSessionFactory,
) -> None:
    w = await _world(app_session)
    async with _http() as c:
        for target in (w.sales, w.bob_dept):
            copy = await c.post(
                f"/api/v1/agents/{w.shared}/hire-copy",
                json={"departmentId": str(target)},
                headers=_h(w.tenant, "ada"),
            )
            create = await c.post(
                "/api/v1/agents",
                json={
                    "departmentId": str(target),
                    "name": "X",
                    "roleTitle": "X",
                    "mission": "X",
                },
                headers=_h(w.tenant, "ada"),
            )
            assert copy.status_code in (400, 403, 404), copy.text
            assert copy.status_code == create.status_code, (copy.text, create.text)
            assert copy.json() == create.json()


async def test_not_copyable_source_409(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        own = await db.get(m.Agent, w.ada_agent)
        assert own is not None
        own.status = "paused"
        own.deleted_at = own.created_at  # archived
    async with _http() as c:
        r = await c.post(
            f"/api/v1/agents/{w.ada_agent}/hire-copy",
            json={"departmentId": str(w.ada_dept)},
            headers=_h(w.tenant, "ada"),
        )
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == {"error": "source_not_copyable"}


async def test_hire_copy_unseen_source_404(app_session: AppSessionFactory) -> None:
    """Another member's unshared personal agent: refused as if it did not
    exist, and archived or not makes no difference."""
    w = await _world(app_session)
    async with _http() as c:
        r = await c.post(
            f"/api/v1/agents/{w.unshared}/hire-copy",
            json={"departmentId": str(w.ada_dept)},
            headers=_h(w.tenant, "ada"),
        )
    assert r.status_code == 404, r.text


async def test_hire_copy_trigger_settings_need_current_token(
    app_session: AppSessionFactory,
) -> None:
    """Trigger settings name the source's triggers by position: a hire that
    names them must say which trigger list it was shown, and a source changed
    since answers 409 instead of applying settings to the wrong trigger."""
    w = await _world(app_session)
    async with _http() as c:
        r = await c.post(
            f"/api/v1/agents/{w.shared}/hire-copy",
            json={
                "departmentId": str(w.ada_dept),
                "triggerSettings": [{"trigger": 0, "settings": {"a": "b"}}],
                "triggerToken": "stale",
            },
            headers=_h(w.tenant, "ada"),
        )
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == {"error": "source_changed"}


async def test_hire_copy_with_triggers_uses_the_catalog_token(
    app_session: AppSessionFactory,
) -> None:
    from oc8.triggers.service import create_trigger

    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        await create_trigger(
            db,
            tenant_id=w.tenant,
            agent_id=w.shared,
            kind="cron",
            task_text="plan the week",
            cron_expression="0 9 * * 1",
        )
    async with _http() as c:
        items = await _catalog(c, w.tenant, "ada", "agents")
        shared = next(i for i in items if i["id"] == str(w.shared))
        assert shared["hasTriggers"] is True
        assert shared["triggerToken"]
        r = await c.post(
            f"/api/v1/agents/{w.shared}/hire-copy",
            json={"departmentId": str(w.ada_dept), "triggerToken": shared["triggerToken"]},
            headers=_h(w.tenant, "ada"),
        )
        assert r.status_code == 201, r.text
    async with app_session(w.tenant) as db:
        rows = (
            (
                await db.execute(
                    select(m.Trigger).where(m.Trigger.agent_id == uuid.UUID(r.json()["agentId"]))
                )
            )
            .scalars()
            .all()
        )
        assert [(t.kind, t.cron_expression) for t in rows] == [("cron", "0 9 * * 1")]


async def test_all_view_offers_uninstalled_capas_only_with_plugin_view(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.api.v1 import capas as capas_api
    from oc8.capas.discovery import DiscoveredPlugin

    on_disk = DiscoveredPlugin(
        plugin_id="tpl-on-disk",
        path="/nowhere",
        manifest=_template("tpl-on-disk", "department"),
        name="tpl-on-disk",
        version="1.0.0",
        type="agent_template",
        trust="first_party",
        summary="A template nobody installed",
        valid=True,
        error=None,
    )
    monkeypatch.setattr(capas_api, "discover_plugins", lambda: [on_disk])
    w = await _world(app_session)
    async with _http() as c:
        member = await _catalog(c, w.tenant, "ada", "all")
        admin = await _catalog(c, w.tenant, "root", "all", "org_admin")
        dialog = await _catalog(c, w.tenant, "root", "capas", "org_admin")
    assert "capa_available" not in {i["kind"] for i in member}
    assert "capa_available" not in {i["kind"] for i in dialog}
    available = [i for i in admin if i["kind"] == "capa_available"]
    assert [(i["id"], i["requiresInstall"], i["canInstall"]) for i in available] == [
        ("tpl-on-disk", True, True)
    ]
    # The shared agent is in the Copilot's view too; the dialog's capas view
    # holds no agents.
    assert str(w.shared) in {i["id"] for i in member}
    assert not {"agent", "agent_shared"} & {i["kind"] for i in dialog}


async def test_catalog_query_filters(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    async with _http() as c:
        r = await c.get(
            _CATALOG, params={"view": "agents", "q": "PLANNER"}, headers=_h(w.tenant, "ada")
        )
    assert r.status_code == 200, r.text
    assert [i["id"] for i in r.json()] == [str(w.shared)]


# ------------------------------------------------------------- Task 3b: preview

_EVENT_TYPE = "github.issues.opened.test-template-catalog"


def _preview_url(source: uuid.UUID, dept: uuid.UUID) -> str:
    return f"/api/v1/agents/{source}/hire-copy/preview?departmentId={dept}"


async def _with_triggers(app_session: AppSessionFactory, w: World) -> None:
    from oc8.triggers.service import create_trigger

    async with app_session(w.tenant) as db:
        await create_trigger(
            db,
            tenant_id=w.tenant,
            agent_id=w.shared,
            kind="cron",
            task_text="plan the week",
            cron_expression="0 9 * * 1",
        )
        event = await create_trigger(
            db,
            tenant_id=w.tenant,
            agent_id=w.shared,
            kind="event",
            task_text="on issue",
            event_source="github",
            event_type=_EVENT_TYPE,
        )
        # A condition as a polled event's trigger carries it (the route only
        # admits one there); the copy shows it as it is.
        event.precondition = "only bugs"
        await db.flush()


async def test_preview_shows_published_mission_and_triggers(
    app_session: AppSessionFactory,
) -> None:
    w = await _world(app_session)
    await _with_triggers(app_session, w)
    async with app_session(w.tenant) as db:
        shared = await db.get(m.Agent, w.shared)
        assert shared is not None
        published = shared.mission
        shared.mission = "An unpublished draft"
    async with _http() as c:
        r = await c.get(_preview_url(w.shared, w.ada_dept), headers=_h(w.tenant, "ada"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {
        "name",
        "roleTitle",
        "mission",
        "triggers",
        "triggerToken",
        "connectionsOptional",
        "dropped",
        "modelConfigId",
        "modelName",
    }
    assert body["name"] == "Bob's planner"
    assert body["roleTitle"] == "Bob's planner role"
    assert body["mission"] == published  # in full, and never the draft
    assert len(body["mission"]) > 160
    assert [(t["kind"], t["taskText"]) for t in body["triggers"]] == [
        ("cron", "plan the week"),
        ("event", "on issue"),
    ]
    assert body["triggers"][0]["cronExpression"] == "0 9 * * 1"
    assert body["triggers"][1]["source"] == "github"
    assert body["triggers"][1]["eventType"] == _EVENT_TYPE
    assert body["triggers"][1]["precondition"] == "only bugs"
    assert body["triggers"][0]["precondition"] is None
    assert body["dropped"] == {"knowledge": 0, "skills": 0, "rules": 0}


async def test_preview_names_the_model_the_copy_runs_on(
    app_session: AppSessionFactory,
) -> None:
    """The source's published model when it can run an agent; the tenant
    default (None) for one that cannot -- as the hire decides it."""
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        chat = m.ModelConfig(
            tenant_id=w.tenant, provider="openai", model="gpt-test", display_name="GPT Test"
        )
        speech = m.ModelConfig(
            tenant_id=w.tenant,
            provider="openai",
            model="whisper",
            params={"capability": "speech_to_text"},
        )
        db.add_all([chat, speech])
        await db.flush()
        chat_id, speech_id = chat.id, speech.id
        shared = await db.get(m.Agent, w.shared)
        assert shared is not None
        shared.model_config_id = chat_id
        await publish_version(db, shared, origin="system")
        # A draft change is not what the copy gets.
        shared.model_config_id = speech_id
    async with _http() as c:
        r = await c.get(_preview_url(w.shared, w.ada_dept), headers=_h(w.tenant, "ada"))
        assert r.status_code == 200, r.text
        assert (r.json()["modelConfigId"], r.json()["modelName"]) == (str(chat_id), "GPT Test")
        hire = await c.post(
            f"/api/v1/agents/{w.shared}/hire-copy",
            json={"departmentId": str(w.ada_dept), "triggerToken": r.json()["triggerToken"]},
            headers=_h(w.tenant, "ada"),
        )
        assert hire.status_code == 201, hire.text
    async with app_session(w.tenant) as db:
        copy = await db.get(m.Agent, uuid.UUID(hire.json()["agentId"]))
        assert copy is not None and copy.model_config_id == chat_id
        shared = await db.get(m.Agent, w.shared)
        assert shared is not None
        await publish_version(db, shared, origin="system")  # now the speech model
    async with _http() as c:
        r = await c.get(_preview_url(w.shared, w.ada_dept), headers=_h(w.tenant, "ada"))
    assert r.status_code == 200, r.text
    assert (r.json()["modelConfigId"], r.json()["modelName"]) == (None, None)


async def test_preview_after_unshare_404(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        shared = await db.get(m.Agent, w.shared)
        assert shared is not None
        shared.shared_as_template = False
    async with _http() as c:
        r = await c.get(_preview_url(w.shared, w.ada_dept), headers=_h(w.tenant, "ada"))
        hire = await c.post(
            f"/api/v1/agents/{w.shared}/hire-copy",
            json={"departmentId": str(w.ada_dept)},
            headers=_h(w.tenant, "ada"),
        )
    assert r.status_code == 404, r.text
    assert r.json() == hire.json()


async def test_event_trigger_source_is_an_offered_login(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    await _with_triggers(app_session, w)
    async with _http() as c:
        preview = await c.get(_preview_url(w.shared, w.ada_dept), headers=_h(w.tenant, "ada"))
        items = await _catalog(c, w.tenant, "ada", "agents")
    assert preview.status_code == 200, preview.text
    connections = preview.json()["connectionsOptional"]
    assert [c["integration"] for c in connections] == ["github"]
    # Not installed in this tenant: shown, and not available.
    assert connections[0]["available"] is False
    shared = next(i for i in items if i["id"] == str(w.shared))
    assert shared["systems"] == ["github"]


async def test_preview_token_is_the_one_the_hire_checks(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    await _with_triggers(app_session, w)
    async with _http() as c:
        preview = await c.get(_preview_url(w.shared, w.ada_dept), headers=_h(w.tenant, "ada"))
        token = preview.json()["triggerToken"]
        items = await _catalog(c, w.tenant, "ada", "agents")
        assert next(i for i in items if i["id"] == str(w.shared))["triggerToken"] == token
        r = await c.post(
            f"/api/v1/agents/{w.shared}/hire-copy",
            json={"departmentId": str(w.ada_dept), "triggerToken": token},
            headers=_h(w.tenant, "ada"),
        )
    assert r.status_code == 201, r.text


async def test_hire_copy_requires_token_when_source_has_triggers(
    app_session: AppSessionFactory,
) -> None:
    w = await _world(app_session)
    async with _http() as c:
        preview = await c.get(_preview_url(w.shared, w.ada_dept), headers=_h(w.tenant, "ada"))
        stale = preview.json()["triggerToken"]  # shown before the source had triggers
    await _with_triggers(app_session, w)
    async with _http() as c:
        for extra in ({}, {"triggerToken": stale}):
            r = await c.post(
                f"/api/v1/agents/{w.shared}/hire-copy",
                json={"departmentId": str(w.ada_dept), **extra},
                headers=_h(w.tenant, "ada"),
            )
            assert r.status_code == 409, r.text
            assert r.json()["detail"] == {"error": "source_changed"}
    async with app_session(w.tenant) as db:
        count = len(
            (await db.execute(select(m.Agent).where(m.Agent.department_id == w.ada_dept))).all()
        )
    assert count == 1  # nothing was hired


async def test_preview_refuses_department_like_the_hire(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    async with _http() as c:
        for target in (w.sales, w.bob_dept, uuid.uuid4()):
            preview = await c.get(_preview_url(w.shared, target), headers=_h(w.tenant, "ada"))
            hire = await c.post(
                f"/api/v1/agents/{w.shared}/hire-copy",
                json={"departmentId": str(target)},
                headers=_h(w.tenant, "ada"),
            )
            assert preview.status_code in (400, 403, 404), preview.text
            assert preview.status_code == hire.status_code, (preview.text, hire.text)
            assert preview.json() == hire.json()


async def test_preview_and_hire_count_the_source_rules_left_out(
    app_session: AppSessionFactory,
) -> None:
    """A rule on a connection the copy does not have is left out: the preview
    says so before the hire, and the hire says the same."""
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        shared = await db.get(m.Agent, w.shared)
        assert shared is not None
        shared.guardrails = {
            "schema_version": 1,
            "basic": "vorsichtig",
            "rules": [
                {
                    "id": "u-elsewhere",
                    "scope": {"connection": "nowhere_mcp"},
                    "state": "approval",
                    "accepted": True,
                },
                {"id": "u-outward", "scope": {"kind": "outward"}, "state": "approval"},
            ],
        }
        await db.flush()
        await publish_version(db, shared, origin="system")
    async with _http() as c:
        preview = await c.get(_preview_url(w.shared, w.ada_dept), headers=_h(w.tenant, "ada"))
        assert preview.status_code == 200, preview.text
        assert preview.json()["dropped"]["rules"] == 1
        r = await c.post(
            f"/api/v1/agents/{w.shared}/hire-copy",
            json={"departmentId": str(w.ada_dept)},
            headers=_h(w.tenant, "ada"),
        )
        assert r.status_code == 201, r.text
        assert r.json()["dropped"]["rules"] == 1
    async with app_session(w.tenant) as db:
        copy = await db.get(m.Agent, uuid.UUID(r.json()["agentId"]))
        assert copy is not None
        ids = {rule["id"] for rule in copy.guardrails["rules"]}
        assert "u-outward" in ids and "u-elsewhere" not in ids
        assert copy.guardrails["basic"] == "vorsichtig"
