"""A personal hire binds the member's own login and creates the template's
triggers as the member's own (plan Rulings 9, 10 and 11).

`POST /personal-department/agents` takes the login the member chose for one of
the template's `connections_any` (and any of its `connections_optional`), with
`confirmShare`. The binding is the owner's own confirmation; the template's
cron triggers, and the event triggers of the bound capa, are created by the
member acting for themselves. A refused hire leaves nothing behind.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.authz.scope import subject_uuid_for
from oc8.capas.lifecycle import enable_plugin
from oc8.capas.service import install_plugin
from oc8.connections.access import unconfirmed_reason
from oc8.connections.confirmation import trigger_confirmed
from oc8.departments.personal import ENABLED_KEY, FRAME_KEY, MAX_AGENTS_KEY
from oc8.events import sources
from oc8.events.sources import poll_tick, register_poller
from oc8.main import create_app
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from tests.conftest import AppSessionFactory
from tests.events.polled import (
    CREDENTIAL_TYPE,
    EVENT_TYPE,
    FakePoller,
    baseline_then,
    install_capa,
    install_oauth_capa,
    login,
    oauth_login,
    use_kek,
)

pytestmark = pytest.mark.asyncio

_SUBJECT = "ada"
_TOOLS = {"enabled": True, "read": True, "modify": True}


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    use_kek(monkeypatch)


@pytest.fixture(autouse=True)
def _own_pollers() -> Iterator[None]:
    saved = dict(sources._POLLERS)
    yield
    sources._POLLERS.clear()
    sources._POLLERS.update(saved)


def _headers(tenant: uuid.UUID, subject: str = _SUBJECT) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role="member")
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
    member_id: uuid.UUID
    #: The polled test capa the template's `connections_any` names.
    source: str
    tool_key: str
    #: The member's own login of that capa's type.
    credential_id: uuid.UUID
    fake: FakePoller


async def _member(app_session: AppSessionFactory, tenant: uuid.UUID, subject: str) -> uuid.UUID:
    async with app_session(tenant) as db:
        row = m.OrgMember(
            tenant_id=tenant,
            subject=subject,
            subject_uuid=subject_uuid_for(subject),
            display_name=subject.title(),
        )
        db.add(row)
        await db.flush()
        return row.id


async def _world(
    app_session: AppSessionFactory,
    *,
    in_frame: bool = True,
    settings: dict[str, Any] | None = None,
) -> World:
    """A tenant with personal departments on, the member, the polled test capa
    (its tools in the personal default frame unless `in_frame` is False), the
    member's own login of it, and a poller that finds nothing."""
    tenant = uuid.uuid4()
    source = f"ev_{uuid.uuid4().hex[:10]}"
    tool_key = f"{source}_tools"
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t-{tenant.hex[:8]}",
                name="T",
                settings={
                    ENABLED_KEY: True,
                    FRAME_KEY: {tool_key: dict(_TOOLS)} if in_frame else {},
                    **(settings or {}),
                },
            )
        )
    member_id = await _member(app_session, tenant, _SUBJECT)
    await install_capa(app_session, tenant, source, tool_key)
    credential_id = await login(app_session, tenant, owner=member_id)
    fake = FakePoller(baseline_then(lambda _c: []))
    register_poller(source, EVENT_TYPE, fake, credential_type=CREDENTIAL_TYPE)
    return World(tenant, member_id, source, tool_key, credential_id, fake)


def _template(name: str, **agent: Any) -> dict[str, Any]:
    return {
        "name": name,
        "version": "1.0.0",
        "type": "agent_template",
        "trust": "first_party",
        "summary": f"{name} summary",
        "agent_template": {
            "name": "Mia",
            "mission": "Keep the owner's day in order.",
            "scope": "personal",
            **agent,
        },
    }


def _cron(task: str = "Plan the day", expression: str = "0 7 * * *") -> dict[str, Any]:
    return {"kind": "cron", "cron_expression": expression, "task_text": task}


def _event(source: str, *, config: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "kind": "event",
        "source": source,
        "event_type": EVENT_TYPE,
        "task_text": "Sort what came in",
        "config": config or {},
    }


async def _capa(app_session: AppSessionFactory, tenant: uuid.UUID, manifest: dict[str, Any]) -> str:
    async with app_session(tenant) as db:
        version = await install_plugin(db, tenant_id=tenant, manifest_data=manifest)
        await enable_plugin(db, tenant_id=tenant, capa_id=version.capa_id, granted_permissions=[])
        return str(version.capa_id)


async def _token(tenant: uuid.UUID, capa_id: str) -> str:
    """The `hireToken` the templates list shows the member for `capa_id`."""
    async with _http() as http:
        listed = await http.get("/api/v1/personal-department/templates", headers=_headers(tenant))
    assert listed.status_code == 200, listed.text
    (token,) = [t["hireToken"] for t in listed.json() if t["capaId"] == capa_id]
    return str(token)


async def _hire(tenant: uuid.UUID, body: dict[str, Any], *, token: bool = True) -> Any:
    """Hire with the token the list shows now, unless `body` names one or
    `token` is False."""
    if token and "hireToken" not in body:
        body = {**body, "hireToken": await _token(tenant, body["capaId"])}
    async with _http() as http:
        return await http.post(
            "/api/v1/personal-department/agents", json=body, headers=_headers(tenant)
        )


def _own(world: World, credential_id: uuid.UUID | None = None) -> dict[str, Any]:
    return {"integration": world.source, "credentialId": str(credential_id or world.credential_id)}


async def _nothing_left(app_session: AppSessionFactory, tenant: uuid.UUID) -> None:
    """A refused hire left no department, agent, binding or trigger."""
    async with app_session(tenant) as db:
        for model in (m.Agent, m.AgentToolAccess, m.Trigger):
            assert (await db.execute(select(model.id))).first() is None, model.__name__
        assert (
            await db.execute(
                select(m.Department.id).where(m.Department.kind == DEPARTMENT_KIND_PERSONAL)
            )
        ).first() is None


async def _triggers(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID
) -> list[m.Trigger]:
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.Trigger).where(m.Trigger.agent_id == agent_id))).scalars()
        )


# --- the hire --------------------------------------------------------------------------


async def test_hire_binds_the_members_own_login_and_creates_their_triggers(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    cid = await _capa(
        app_session,
        world.tenant,
        _template(
            "helper",
            connections_any=[world.source],
            triggers=[_cron(), _event(world.source, config={"folder": "today"})],
        ),
    )

    r = await _hire(world.tenant, {"capaId": cid, "connection": _own(world), "confirmShare": True})

    assert r.status_code == 201, r.text
    agent_id = uuid.UUID(r.json()["agentId"])
    async with app_session(world.tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None and agent.current_version_id is not None
        row = await db.scalar(
            select(m.AgentToolAccess).where(m.AgentToolAccess.agent_id == agent_id)
        )
        assert row is not None
        assert row.tool_key == world.tool_key
        assert row.mode == "fixed"
        assert row.credential_id == world.credential_id
        assert row.oauth_connection_id is None
        assert row.set_by_member_id == world.member_id
        assert row.set_with_manage is False
        assert row.binding_split is not None and row.binding_split["v"] == 1
        assert (
            await unconfirmed_reason(
                db,
                row,
                agent,
                world.tool_key,
                world.credential_id,
                world.member_id,
                version_id=agent.current_version_id,
            )
            is None
        )
        # The binding was the owner's own confirmation.
        assert agent.confirmed_skills is not None
        audit = (
            await db.execute(
                select(m.AuditEvent).where(m.AuditEvent.action == "agent.tool_access.updated")
            )
        ).scalar_one()
        assert audit.resource["consent"] == "owner"
        assert audit.resource["confirm_share"] is True
        triggers = list(
            (await db.execute(select(m.Trigger).where(m.Trigger.agent_id == agent_id))).scalars()
        )
        assert {t.kind for t in triggers} == {"cron", "event"}
        for trigger in triggers:
            assert trigger.created_by_member_id == world.member_id
            assert trigger.acts_for_creator is True
            assert trigger.enabled is True
            assert await trigger_confirmed(db, trigger), trigger.kind
        (event_trigger,) = [t for t in triggers if t.kind == "event"]
        assert event_trigger.event_source == world.source
        assert event_trigger.event_type == EVENT_TYPE
        assert event_trigger.event_target_credential_id == world.credential_id
        assert event_trigger.event_config == {"folder": "today"}

    # It listens on the member's own login from the first tick on.
    await poll_tick()
    assert len(world.fake.calls) == 1
    assert world.fake.calls[0][0]["username"] == "anna"


async def test_re_saving_the_binding_after_hire_keeps_the_owned_trigger_enabled(
    app_session: AppSessionFactory,
) -> None:
    """Ruling F12, at hire level: the member saves the binding the hire wrote
    once more; their event trigger stays on and confirmed."""
    world = await _world(app_session)
    cid = await _capa(
        app_session,
        world.tenant,
        _template("helper", connections_any=[world.source], triggers=[_event(world.source)]),
    )
    r = await _hire(world.tenant, {"capaId": cid, "connection": _own(world), "confirmShare": True})
    assert r.status_code == 201, r.text
    agent_id = r.json()["agentId"]

    async with _http() as http:
        saved = await http.put(
            f"/api/v1/agents/{agent_id}/tool-access/{world.tool_key}",
            json={
                "mode": "fixed",
                "credentialId": str(world.credential_id),
                "confirmShare": True,
            },
            headers=_headers(world.tenant),
        )
    assert saved.status_code == 200, saved.text

    (trigger,) = await _triggers(app_session, world.tenant, uuid.UUID(agent_id))
    assert trigger.enabled is True and trigger.last_skip_reason is None
    async with app_session(world.tenant) as db:
        live = await db.get(m.Trigger, trigger.id)
        assert live is not None and await trigger_confirmed(db, live)


async def test_an_event_trigger_of_another_alternative_is_not_created(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    other = f"ev_{uuid.uuid4().hex[:10]}"
    await install_capa(app_session, world.tenant, other, f"{other}_tools")
    cid = await _capa(
        app_session,
        world.tenant,
        _template(
            "helper",
            connections_any=[world.source, other],
            triggers=[_event(world.source), _event(other), _cron()],
        ),
    )

    r = await _hire(world.tenant, {"capaId": cid, "connection": _own(world), "confirmShare": True})

    assert r.status_code == 201, r.text
    triggers = await _triggers(app_session, world.tenant, uuid.UUID(r.json()["agentId"]))
    assert sorted((t.kind, t.event_source) for t in triggers) == [
        ("cron", None),
        ("event", world.source),
    ]


async def test_an_optional_connection_is_bound_too(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    extra = f"ev_{uuid.uuid4().hex[:10]}"
    extra_tools = f"{extra}_tools"
    await install_capa(app_session, world.tenant, extra, extra_tools)
    async with app_session(world.tenant) as db:
        org = await db.get(m.Organization, world.tenant)
        assert org is not None
        org.settings = {
            **org.settings,
            FRAME_KEY: {world.tool_key: dict(_TOOLS), extra_tools: dict(_TOOLS)},
        }
    second = await login(app_session, world.tenant, owner=world.member_id, username="bob")
    cid = await _capa(
        app_session,
        world.tenant,
        _template("helper", connections_any=[world.source], connections_optional=[extra]),
    )

    r = await _hire(
        world.tenant,
        {
            "capaId": cid,
            "connection": _own(world),
            "optionalConnections": [{"integration": extra, "credentialId": str(second)}],
            "confirmShare": True,
        },
    )

    assert r.status_code == 201, r.text
    async with app_session(world.tenant) as db:
        rows = (
            await db.execute(
                select(m.AgentToolAccess).where(
                    m.AgentToolAccess.agent_id == uuid.UUID(r.json()["agentId"])
                )
            )
        ).scalars()
        assert {(row.tool_key, row.credential_id) for row in rows} == {
            (world.tool_key, world.credential_id),
            (extra_tools, second),
        }


async def test_a_template_without_connections_hires_as_before(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    cid = await _capa(app_session, world.tenant, _template("helper", triggers=[_cron()]))

    r = await _hire(world.tenant, {"capaId": cid})

    assert r.status_code == 201, r.text
    agent_id = uuid.UUID(r.json()["agentId"])
    async with app_session(world.tenant) as db:
        found = await db.execute(
            select(m.AgentToolAccess.id).where(m.AgentToolAccess.agent_id == agent_id)
        )
        assert found.first() is None
    (cron,) = await _triggers(app_session, world.tenant, agent_id)
    assert cron.kind == "cron"
    assert cron.created_by_member_id == world.member_id and cron.acts_for_creator is True


async def test_a_personal_template_hire_stores_its_rules(
    app_session: AppSessionFactory,
) -> None:
    """The personal hire goes through `instantiate_agent`: the agent starts
    from its personal department's rules (`guardrails.save.start_template_rules`),
    never `{}`, so "Was darf er?" shows them and a first save keeps them."""
    world = await _world(app_session)
    cid = await _capa(app_session, world.tenant, _template("helper"))

    r = await _hire(world.tenant, {"capaId": cid})

    assert r.status_code == 201, r.text
    agent_id = uuid.UUID(r.json()["agentId"])
    async with app_session(world.tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert agent.guardrails.get("schema_version") == 1
        assert agent.guardrails.get("basic")


# --- refusals --------------------------------------------------------------------------


async def _offered(
    app_session: AppSessionFactory, world: World, name: str = "helper", **agent: Any
) -> str:
    agent.setdefault("connections_any", [world.source])
    agent.setdefault("triggers", [_event(world.source)])
    return await _capa(app_session, world.tenant, _template(name, **agent))


async def test_a_colleagues_login_is_refused(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    colleague = await _member(app_session, world.tenant, "bea")
    theirs = await login(app_session, world.tenant, owner=colleague, username="bea")
    cid = await _offered(app_session, world)

    r = await _hire(
        world.tenant, {"capaId": cid, "connection": _own(world, theirs), "confirmShare": True}
    )

    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "login_not_usable"}
    await _nothing_left(app_session, world.tenant)


async def test_an_organisation_login_not_enabled_for_the_department_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    shared = await login(app_session, world.tenant, owner=None, username="team")
    cid = await _offered(app_session, world)

    r = await _hire(
        world.tenant, {"capaId": cid, "connection": _own(world, shared), "confirmShare": True}
    )

    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "login_not_usable"}
    await _nothing_left(app_session, world.tenant)


async def test_an_organisation_login_enabled_for_all_departments_is_bound(
    app_session: AppSessionFactory,
) -> None:
    """The organisation's login enabled for every department serves the
    personal department too, as the runtime accepts it there."""
    world = await _world(app_session)
    shared = await login(app_session, world.tenant, owner=None, username="team")
    async with app_session(world.tenant) as db:
        cred = await db.get(m.Credential, shared)
        assert cred is not None
        cred.all_departments = True
    cid = await _offered(app_session, world)

    r = await _hire(
        world.tenant, {"capaId": cid, "connection": _own(world, shared), "confirmShare": True}
    )

    assert r.status_code == 201, r.text
    async with app_session(world.tenant) as db:
        (access,) = (await db.execute(select(m.AgentToolAccess))).scalars()
        assert access.credential_id == shared
        assert access.mode == "fixed"


async def test_a_login_of_another_type_or_none_at_all_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    other_type = await login(
        app_session, world.tenant, owner=world.member_id, credential_type="other_login"
    )
    cid = await _offered(app_session, world)

    for connection in (
        _own(world, other_type),
        _own(world, uuid.uuid4()),
        {"integration": world.source},
    ):
        r = await _hire(
            world.tenant, {"capaId": cid, "connection": connection, "confirmShare": True}
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == {"error": "login_not_usable"}
    await _nothing_left(app_session, world.tenant)


async def test_an_alternative_outside_the_frame_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session, in_frame=False)
    cid = await _offered(app_session, world)

    r = await _hire(world.tenant, {"capaId": cid, "connection": _own(world), "confirmShare": True})

    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "connection_unavailable"}
    await _nothing_left(app_session, world.tenant)


async def test_an_alternative_that_is_not_installed_is_unavailable(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    cid = await _capa(app_session, world.tenant, _template("helper", connections_any=["nowhere"]))

    r = await _hire(
        world.tenant,
        {
            "capaId": cid,
            "connection": {"integration": "nowhere", "credentialId": str(world.credential_id)},
            "confirmShare": True,
        },
    )

    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "connection_unavailable"}
    await _nothing_left(app_session, world.tenant)


async def test_no_choice_for_a_template_with_alternatives_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    cid = await _offered(app_session, world)

    r = await _hire(world.tenant, {"capaId": cid, "confirmShare": True})

    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "connection_required"}
    await _nothing_left(app_session, world.tenant)


async def test_a_choice_the_template_does_not_offer_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    bare = await _capa(app_session, world.tenant, _template("bare"))
    offered = await _offered(app_session, world)

    declared = await _hire(
        world.tenant, {"capaId": bare, "connection": _own(world), "confirmShare": True}
    )
    elsewhere = await _hire(
        world.tenant,
        {
            "capaId": offered,
            "connection": _own(world),
            "optionalConnections": [_own(world)],
            "confirmShare": True,
        },
    )

    assert declared.status_code == 422, declared.text
    assert declared.json()["detail"] == {"error": "connections_not_declared"}
    assert elsewhere.status_code == 422, elsewhere.text
    assert elsewhere.json()["detail"] == {"error": "connection_not_offered"}
    await _nothing_left(app_session, world.tenant)


async def test_binding_needs_confirm_share(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    cid = await _offered(app_session, world)

    r = await _hire(world.tenant, {"capaId": cid, "connection": _own(world)})

    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "confirm_share_required"}
    await _nothing_left(app_session, world.tenant)


@pytest.mark.parametrize(
    ("status", "grant_type", "error"),
    [
        ("needs_reauth", "authorization_code", "login_needs_reauth"),
        ("active", "device_code", "login_not_usable"),
    ],
)
async def test_an_oauth_connection_must_be_usable(
    app_session: AppSessionFactory, status: str, grant_type: str, error: str
) -> None:
    world = await _world(app_session)
    source = f"oa_{uuid.uuid4().hex[:10]}"
    tool_key = f"{source}_tools"
    await install_oauth_capa(app_session, world.tenant, source, tool_key)
    async with app_session(world.tenant) as db:
        org = await db.get(m.Organization, world.tenant)
        assert org is not None
        org.settings = {**org.settings, FRAME_KEY: {tool_key: dict(_TOOLS)}}
    conn = await oauth_login(
        app_session, world.tenant, owner=world.member_id, status=status, grant_type=grant_type
    )
    cid = await _capa(app_session, world.tenant, _template("helper", connections_any=[source]))

    r = await _hire(
        world.tenant,
        {
            "capaId": cid,
            "connection": {"integration": source, "oauthConnectionId": str(conn)},
            "confirmShare": True,
        },
    )

    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": error}
    await _nothing_left(app_session, world.tenant)


async def test_a_failing_trigger_leaves_nothing_and_does_not_use_up_the_cap(
    app_session: AppSessionFactory,
) -> None:
    """The hire is one transaction: a template trigger that is refused after
    the binding was written takes the agent, its binding, its department and
    the cap's slot back with it."""
    world = await _world(app_session, settings={MAX_AGENTS_KEY: 1})
    broken = await _offered(
        app_session,
        world,
        "broken",
        triggers=[_event(world.source), _cron(expression="not a cron")],
    )
    fine = await _offered(app_session, world, "fine")

    refused = await _hire(
        world.tenant, {"capaId": broken, "connection": _own(world), "confirmShare": True}
    )

    assert refused.status_code == 400, refused.text
    await _nothing_left(app_session, world.tenant)
    hired = await _hire(
        world.tenant, {"capaId": fine, "connection": _own(world), "confirmShare": True}
    )
    assert hired.status_code == 201, hired.text


# --- several alternatives, and the settings of the template's triggers ------------------


async def _second_capa(
    app_session: AppSessionFactory,
    world: World,
    *,
    config: list[dict[str, Any]] | None = None,
    check: Any = None,
) -> str:
    """Another polled capa, in the personal frame, taking logins of the same
    type as the world's."""
    other = f"ev_{uuid.uuid4().hex[:10]}"
    await install_capa(app_session, world.tenant, other, f"{other}_tools", config=config)
    async with app_session(world.tenant) as db:
        org = await db.get(m.Organization, world.tenant)
        assert org is not None
        org.settings = {
            **org.settings,
            FRAME_KEY: {**org.settings[FRAME_KEY], f"{other}_tools": dict(_TOOLS)},
        }
    register_poller(
        other,
        EVENT_TYPE,
        FakePoller(baseline_then(lambda _c: [])),
        credential_type=CREDENTIAL_TYPE,
        check=check,
    )
    return other


async def test_several_alternatives_are_bound_only_when_the_template_says_so(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    other = await _second_capa(app_session, world)
    both = {
        "connection": _own(world),
        "optionalConnections": [{"integration": other, "credentialId": str(world.credential_id)}],
        "confirmShare": True,
    }
    connections = {
        "connections_any": [world.source, other],
        "triggers": [_event(world.source), _event(other)],
    }
    one = await _capa(app_session, world.tenant, _template("one", **connections))
    several = await _capa(
        app_session, world.tenant, _template("several", connections_several=True, **connections)
    )

    refused = await _hire(world.tenant, {"capaId": one, **both})
    hired = await _hire(world.tenant, {"capaId": several, **both})

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == {"error": "connection_not_offered"}
    assert hired.status_code == 201, hired.text
    agent_id = uuid.UUID(hired.json()["agentId"])
    triggers = await _triggers(app_session, world.tenant, agent_id)
    assert sorted(str(t.event_source) for t in triggers) == sorted([world.source, other])
    assert all(t.enabled for t in triggers)
    async with app_session(world.tenant) as db:
        rows = (
            await db.execute(
                select(m.AgentToolAccess).where(m.AgentToolAccess.agent_id == agent_id)
            )
        ).scalars()
        assert {row.tool_key for row in rows} == {world.tool_key, f"{other}_tools"}
    async with _http() as http:
        listed = await http.get(
            "/api/v1/personal-department/templates", headers=_headers(world.tenant)
        )
    by_id = {t["capaId"]: t for t in listed.json()}
    assert by_id[several]["connectionsSeveral"] is True
    assert "connectionsSeveral" not in by_id[one]


async def test_the_hire_names_the_settings_of_a_template_trigger(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    cid = await _offered(
        app_session, world, triggers=[_cron(), _event(world.source, config={"folder": "in"})]
    )
    async with _http() as http:
        listed = await http.get(
            "/api/v1/personal-department/templates", headers=_headers(world.tenant)
        )
    (offer,) = listed.json()
    # What the wizard's form for the trigger starts with.
    assert [t.get("config") for t in offer["agent"]["triggers"]] == [None, {"folder": "in"}]

    r = await _hire(
        world.tenant,
        {
            "capaId": cid,
            "connection": _own(world),
            "confirmShare": True,
            "triggerSettings": [{"trigger": 1, "settings": {"folder": "Archive"}}],
        },
    )

    assert r.status_code == 201, r.text
    assert r.json()["triggersOff"] == []
    triggers = await _triggers(app_session, world.tenant, uuid.UUID(r.json()["agentId"]))
    (event,) = [t for t in triggers if t.kind == "event"]
    assert event.event_config == {"folder": "Archive"}
    assert event.enabled is True


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        ([{"key": "watch", "label": "Watch", "kind": "list"}], "Choose what to watch."),
        (
            [{"key": "watch", "label": "Watch", "kind": "list", "required": True}],
            "the setting 'watch' is required",
        ),
    ],
)
async def test_a_trigger_whose_settings_are_not_enough_yet_is_created_switched_off(
    app_session: AppSessionFactory, config: list[dict[str, Any]], reason: str
) -> None:
    """Not a failed hire: the trigger is there, off, and the answer says why.
    With the settings filled in at hire it listens from the start."""
    world = await _world(app_session)
    other = await _second_capa(
        app_session,
        world,
        config=config,
        check=lambda c: None if c.get("watch") else "Choose what to watch.",
    )
    cid = await _capa(
        app_session,
        world.tenant,
        _template("watcher", connections_any=[other], triggers=[_event(other)]),
    )
    body = {
        "capaId": cid,
        "connection": {"integration": other, "credentialId": str(world.credential_id)},
        "confirmShare": True,
    }

    off = await _hire(world.tenant, body)
    on = await _hire(
        world.tenant, {**body, "triggerSettings": [{"trigger": 0, "settings": {"watch": "a, b"}}]}
    )

    assert off.status_code == 201, off.text
    assert off.json()["triggersOff"] == [
        {"trigger": 0, "source": other, "eventType": EVENT_TYPE, "reason": reason}
    ]
    (trigger,) = await _triggers(app_session, world.tenant, uuid.UUID(off.json()["agentId"]))
    assert trigger.enabled is False
    assert trigger.last_skip_reason == "settings_incomplete"
    assert trigger.event_config == {"watch": []}
    assert on.status_code == 201, on.text
    assert on.json()["triggersOff"] == []
    (trigger,) = await _triggers(app_session, world.tenant, uuid.UUID(on.json()["agentId"]))
    assert trigger.enabled is True and trigger.last_skip_reason is None
    assert trigger.event_config == {"watch": ["a", "b"]}


@pytest.mark.parametrize(
    ("settings", "says"),
    [
        ({"trigger": 1, "settings": {"box": "x"}}, "takes no setting 'box'"),
        ({"trigger": 1, "settings": {"folder": 7}}, "must be text"),
        # A schedule takes no settings, nor does a trigger the template lacks.
        ({"trigger": 0, "settings": {"folder": "x"}}, "trigger 0 of the template"),
        ({"trigger": 5, "settings": {}}, "trigger 5 of the template"),
    ],
)
async def test_settings_a_template_trigger_does_not_take_refuse_the_hire(
    app_session: AppSessionFactory, settings: dict[str, Any], says: str
) -> None:
    world = await _world(app_session)
    cid = await _offered(app_session, world, triggers=[_cron(), _event(world.source)])

    r = await _hire(
        world.tenant,
        {
            "capaId": cid,
            "connection": _own(world),
            "confirmShare": True,
            "triggerSettings": [settings],
        },
    )

    assert r.status_code == 422, r.text
    assert says in str(r.json()["detail"])
    await _nothing_left(app_session, world.tenant)


async def test_a_refusal_that_is_not_about_the_settings_is_not_blamed_on_them(
    app_session: AppSessionFactory,
) -> None:
    """The capa has no poller: the template's trigger cannot be created at
    all. That is the template's failure (400), whatever settings were named."""
    world = await _world(app_session)
    other = f"ev_{uuid.uuid4().hex[:10]}"
    await install_capa(app_session, world.tenant, other, f"{other}_tools")
    async with app_session(world.tenant) as db:
        org = await db.get(m.Organization, world.tenant)
        assert org is not None
        org.settings = {
            **org.settings,
            FRAME_KEY: {**org.settings[FRAME_KEY], f"{other}_tools": dict(_TOOLS)},
        }
    cid = await _capa(
        app_session,
        world.tenant,
        _template("deaf", connections_any=[other], triggers=[_event(other)]),
    )

    r = await _hire(
        world.tenant,
        {
            "capaId": cid,
            "connection": {"integration": other, "credentialId": str(world.credential_id)},
            "confirmShare": True,
            "triggerSettings": [{"trigger": 0, "settings": {"folder": "x"}}],
        },
    )

    assert r.status_code == 400, r.text
    assert "invalid trigger in template" in r.json()["detail"]
    await _nothing_left(app_session, world.tenant)


async def test_settings_for_an_event_that_takes_none_refuse_the_hire(
    app_session: AppSessionFactory,
) -> None:
    """A pushed event has no settings: naming some is refused, not dropped."""
    world = await _world(app_session)
    pushed = {**_event(world.source), "event_type": "pushed.thing"}
    cid = await _offered(app_session, world, triggers=[pushed])
    body = {"capaId": cid, "connection": _own(world), "confirmShare": True}

    refused = await _hire(
        world.tenant, {**body, "triggerSettings": [{"trigger": 0, "settings": {"folder": "x"}}]}
    )

    assert refused.status_code == 422, refused.text
    assert "trigger 0 of the template takes no settings" in str(refused.json()["detail"])
    await _nothing_left(app_session, world.tenant)
    hired = await _hire(world.tenant, body)
    assert hired.status_code == 201, hired.text


# --- the templates list ----------------------------------------------------------------


async def test_templates_list_their_alternatives_with_availability(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    off_frame = f"ev_{uuid.uuid4().hex[:10]}"
    await install_capa(app_session, world.tenant, off_frame, f"{off_frame}_tools")
    await _capa(
        app_session,
        world.tenant,
        _template(
            "helper",
            connections_any=[world.source, off_frame],
            connections_optional=["nowhere"],
        ),
    )

    async with _http() as http:
        listed = await http.get(
            "/api/v1/personal-department/templates", headers=_headers(world.tenant)
        )

    assert listed.status_code == 200, listed.text
    (template,) = listed.json()
    assert template["connectionsAny"] == [
        {
            "integration": world.source,
            "label": world.source,
            "kind": "credential",
            "provider": None,
            "credentialType": CREDENTIAL_TYPE,
            "available": True,
            "toolKey": world.tool_key,
            "installed": True,
        },
        {
            "integration": off_frame,
            "label": off_frame,
            "kind": "credential",
            "provider": None,
            "credentialType": CREDENTIAL_TYPE,
            # Installed, only not in the personal frame: an administrator may
            # add it there.
            "available": False,
            "toolKey": f"{off_frame}_tools",
            "installed": True,
        },
    ]
    assert template["grants"] == {"tools": [world.tool_key], "skills": []}
    assert isinstance(template["hireToken"], str) and template["hireToken"]
    (nowhere,) = template["connectionsOptional"]
    assert nowhere["integration"] == "nowhere" and nowhere["available"] is False
    assert nowhere["installed"] is False and nowhere["toolKey"] == ""


async def test_a_login_of_another_organisation_is_refused(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    elsewhere = await _world(app_session)
    cid = await _offered(app_session, world)

    r = await _hire(
        world.tenant,
        {
            "capaId": cid,
            "connection": _own(world, elsewhere.credential_id),
            "confirmShare": True,
        },
    )

    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "login_not_usable"}
    await _nothing_left(app_session, world.tenant)


async def test_a_member_hires_on_their_own_oauth_connection(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    source = f"oa_{uuid.uuid4().hex[:10]}"
    tool_key = f"{source}_tools"
    await install_oauth_capa(app_session, world.tenant, source, tool_key)
    async with app_session(world.tenant) as db:
        org = await db.get(m.Organization, world.tenant)
        assert org is not None
        org.settings = {**org.settings, FRAME_KEY: {tool_key: dict(_TOOLS)}}
    conn = await oauth_login(
        app_session, world.tenant, owner=world.member_id, grant_type="authorization_code"
    )
    cid = await _capa(app_session, world.tenant, _template("helper", connections_any=[source]))

    r = await _hire(
        world.tenant,
        {
            "capaId": cid,
            "connection": {"integration": source, "oauthConnectionId": str(conn)},
            "confirmShare": True,
        },
    )

    assert r.status_code == 201, r.text
    async with app_session(world.tenant) as db:
        row = await db.scalar(
            select(m.AgentToolAccess).where(
                m.AgentToolAccess.agent_id == uuid.UUID(r.json()["agentId"])
            )
        )
        assert row is not None
        assert (row.tool_key, row.mode, row.oauth_connection_id, row.credential_id) == (
            tool_key,
            "fixed",
            conn,
            None,
        )
        assert row.set_by_member_id == world.member_id


# --- the hire is the offer the member was shown (Ruling T8-I1) -------------------------


async def test_a_hire_without_a_token_or_with_an_unknown_field_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    cid = await _offered(app_session, world)
    token = await _token(world.tenant, cid)
    body = {"capaId": cid, "connection": _own(world), "confirmShare": True}

    missing = await _hire(world.tenant, body, token=False)
    unknown = await _hire(world.tenant, {**body, "hireToken": token, "mode": "admin"})
    nested = await _hire(
        world.tenant,
        {**body, "hireToken": token, "connection": {**_own(world), "shared": True}},
    )

    for r in (missing, unknown, nested):
        assert r.status_code == 422, r.text
    await _nothing_left(app_session, world.tenant)


async def test_a_token_from_before_a_new_version_was_enabled_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session, settings={MAX_AGENTS_KEY: 1})
    cid = await _offered(app_session, world)
    stale = await _token(world.tenant, cid)
    await _capa(
        app_session,
        world.tenant,
        {
            **_template(
                "helper",
                connections_any=[world.source],
                triggers=[_event(world.source)],
                mission="Something else entirely.",
            ),
            "version": "2.0.0",
        },
    )
    body = {"capaId": cid, "connection": _own(world), "confirmShare": True}

    r = await _hire(world.tenant, {**body, "hireToken": stale})

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == {"error": "hire_changed"}
    await _nothing_left(app_session, world.tenant)
    fresh = await _hire(world.tenant, body)
    assert fresh.status_code == 201, fresh.text


async def test_a_token_from_before_the_frame_loosened_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session, settings={MAX_AGENTS_KEY: 1})
    cid = await _offered(app_session, world)
    stale = await _token(world.tenant, cid)
    async with app_session(world.tenant) as db:
        org = await db.get(m.Organization, world.tenant)
        assert org is not None
        org.settings = {
            **org.settings,
            FRAME_KEY: {world.tool_key: dict(_TOOLS), "more_tools": dict(_TOOLS)},
        }
    body = {"capaId": cid, "connection": _own(world), "confirmShare": True}

    r = await _hire(world.tenant, {**body, "hireToken": stale})

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == {"error": "hire_changed"}
    await _nothing_left(app_session, world.tenant)
    fresh = await _hire(world.tenant, body)
    assert fresh.status_code == 201, fresh.text


async def test_a_template_that_does_not_parse_is_not_listed(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        capa = m.Capa(tenant_id=world.tenant, name="odd", type="agent_template")
        db.add(capa)
        await db.flush()
        version = m.CapaVersion(
            tenant_id=world.tenant,
            capa_id=capa.id,
            semver="1.0.0",
            manifest={
                "name": "odd",
                "version": "1.0.0",
                "type": "agent_template",
                "agent_template": {"name": "Odd", "scope": "personal", "unknown": True},
            },
            artifact_hash=b"x",
        )
        db.add(version)
        await db.flush()
        capa.current_version_id = version.id
        db.add(
            m.CapaInstallation(
                tenant_id=world.tenant, capa_id=capa.id, version_id=version.id, status="enabled"
            )
        )

    async with _http() as http:
        listed = await http.get(
            "/api/v1/personal-department/templates", headers=_headers(world.tenant)
        )

    assert listed.status_code == 200, listed.text
    assert listed.json() == []


async def _assign_tenant_wide_skill(app_session: AppSessionFactory, tenant: uuid.UUID) -> None:
    """An administrator assigns a new skill to every agent, committed at once."""
    async with app_session(tenant) as db:
        skill = m.Skill(tenant_id=tenant, name=f"late_{uuid.uuid4().hex[:6]}", description="Late")
        db.add(skill)
        await db.flush()
        version = m.SkillVersion(
            tenant_id=tenant, skill_id=skill.id, semver="1.0.0", definition={}, artifact_hash=b"x"
        )
        db.add(version)
        await db.flush()
        skill.current_version_id = version.id
        db.add(m.SkillAssignment(tenant_id=tenant, skill_version_id=version.id))


async def test_a_skill_assigned_while_the_hire_runs_is_refused(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling T8-R1: the hire checks the offer again after the agent, its
    bindings and their stamps exist, so a skill committed after the first
    check is never recorded as confirmed by the member."""
    from oc8.api.v1 import personal_departments as route

    world = await _world(app_session, settings={MAX_AGENTS_KEY: 1})
    cid = await _offered(app_session, world)
    token = await _token(world.tenant, cid)
    from oc8.capas.service import instantiate_agent as original

    async def racing(*args: Any, **kwargs: Any) -> Any:
        await _assign_tenant_wide_skill(app_session, world.tenant)
        return await original(*args, **kwargs)

    monkeypatch.setattr(route, "instantiate_agent", racing)

    r = await _hire(
        world.tenant,
        {"capaId": cid, "connection": _own(world), "confirmShare": True, "hireToken": token},
    )

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == {"error": "hire_changed"}
    await _nothing_left(app_session, world.tenant)
    monkeypatch.setattr(route, "instantiate_agent", original)
    fresh = await _hire(
        world.tenant, {"capaId": cid, "connection": _own(world), "confirmShare": True}
    )
    assert fresh.status_code == 201, fresh.text


async def test_a_token_from_before_the_template_setup_changed_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    cid = await _offered(app_session, world)
    stale = await _token(world.tenant, cid)
    async with app_session(world.tenant) as db:
        installation = await db.scalar(
            select(m.CapaInstallation).where(m.CapaInstallation.capa_id == uuid.UUID(cid))
        )
        assert installation is not None
        installation.config = {**(installation.config or {}), "greeting": "Hello"}

    r = await _hire(
        world.tenant,
        {"capaId": cid, "connection": _own(world), "confirmShare": True, "hireToken": stale},
    )

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == {"error": "hire_changed"}
    await _nothing_left(app_session, world.tenant)
