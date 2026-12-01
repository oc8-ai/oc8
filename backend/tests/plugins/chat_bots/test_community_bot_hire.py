"""The shipped `community_bot` template, hired for real into a department:
the discord, slack and template capas installed off disk, the bot logins
enabled for the department, and `POST /capas/{id}/instantiate` naming the
chosen logins and the settings of the template's triggers. The agent's chat
tools are fixed to the chosen logins, it gets the trigger of each chosen
platform with the settings the hire named, and every reply needs approval. No
test reaches Discord or Slack: creating a trigger asks neither."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.events import sources
from oc8.main import create_app
from oc8.triggers import options
from tests.conftest import AppSessionFactory
from tests.plugins.chat_bots import flow
from tests.plugins.chat_bots.fakes import SALES, SUPPORT, TOKEN, Discord

pytestmark = pytest.mark.asyncio

DISCORD_EVENT = ("event", "discord", "discord.message_received")
SLACK_EVENT = ("event", "slack", "slack.message_received")
SLACK_CHANNEL = "C0123ABCD"


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    flow.real_capas_dir_with_kek(monkeypatch)
    options.clear_cache()
    saved = dict(sources._POLLERS)
    yield
    sources._POLLERS.clear()
    sources._POLLERS.update(saved)


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


class World:
    def __init__(self, tenant: uuid.UUID, department: uuid.UUID, template: str) -> None:
        self.tenant = tenant
        self.department = department
        self.template = template
        self.logins: dict[str, uuid.UUID] = {}


async def _install_template(client: AsyncClient, tenant: uuid.UUID, capa: str) -> str:
    r = await client.post(
        "/api/v1/capas/install-from-disk", json={"pluginId": capa}, headers=flow.headers(tenant)
    )
    assert r.status_code == 201, r.text
    capa_id = str(r.json()["pluginId"])
    r = await client.post(
        f"/api/v1/capas/{capa_id}/enable",
        json={"grantedPermissions": []},
        headers=flow.headers(tenant),
    )
    assert r.status_code == 200, r.text
    return capa_id


async def _world(
    app_session: AppSessionFactory,
    client: AsyncClient,
    *,
    capas: tuple[str, ...] = ("discord", "slack"),
    frame: dict[str, Any] | None = None,
    skills: bool = False,
) -> World:
    tenant = uuid.uuid4()
    await flow.organisation(app_session, tenant)
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Community", frame=frame or {})
        db.add(dept)
        await db.flush()
        department = dept.id
    for capa in capas:
        await flow.install(client, tenant, capa)
    if skills:
        await _install_template(client, tenant, "standard_skills")
        await _install_template(client, tenant, "human_decision_skill")
    world = World(tenant, department, await _install_template(client, tenant, "community_bot"))
    for capa in capas:
        world.logins[capa] = await _login(app_session, world, capa)
    return world


async def _login(
    app_session: AppSessionFactory, world: World, capa: str, *, enabled: bool = True
) -> uuid.UUID:
    login = await flow.bot_login(
        app_session,
        world.tenant,
        credential_type=f"{capa}_bot",
        name=f"{capa} bot {uuid.uuid4().hex[:6]}",
        token="xoxb-test-token" if capa == "slack" else "discord-test-token",
    )
    if enabled:
        async with app_session(world.tenant) as db:
            db.add(
                m.CredentialDepartment(
                    tenant_id=world.tenant, credential_id=login, department_id=world.department
                )
            )
    return login


def _connection(world: World, capa: str) -> dict[str, str]:
    return {"integration": capa, "credentialId": str(world.logins[capa])}


async def _hire(client: AsyncClient, world: World, **body: Any) -> Any:
    return await client.post(
        f"/api/v1/capas/{world.template}/instantiate",
        json={"departmentId": str(world.department), **body},
        headers=flow.headers(world.tenant),
    )


async def _offer(client: AsyncClient, world: World) -> dict[str, Any]:
    listed = await client.get("/api/v1/capas/agent-templates", headers=flow.headers(world.tenant))
    assert listed.status_code == 200, listed.text
    (offer,) = [t for t in listed.json() if t["capaId"] == world.template]
    return dict(offer)


async def _triggers(
    app_session: AppSessionFactory, world: World, agent_id: uuid.UUID
) -> list[m.Trigger]:
    async with app_session(world.tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.Trigger)
                    .where(m.Trigger.agent_id == agent_id)
                    .order_by(m.Trigger.event_source)
                )
            ).scalars()
        )


async def _access(
    app_session: AppSessionFactory, world: World, agent_id: uuid.UUID
) -> dict[str, tuple[str, uuid.UUID | None]]:
    async with app_session(world.tenant) as db:
        rows = (
            await db.execute(
                select(m.AgentToolAccess).where(m.AgentToolAccess.agent_id == agent_id)
            )
        ).scalars()
        return {row.tool_key: (row.mode, row.credential_id) for row in rows}


async def _agents(app_session: AppSessionFactory, world: World) -> list[m.Agent]:
    async with app_session(world.tenant) as db:
        return list((await db.execute(select(m.Agent))).scalars())


async def test_the_template_is_offered_with_its_connections_and_trigger_settings(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session, client)

    available = await client.get(
        "/api/v1/capas/available",
        params={"search": "community_bot"},
        headers=flow.headers(world.tenant),
    )
    assert available.status_code == 200, available.text
    assert "community_bot" in {p["pluginId"] for p in available.json()["items"]}

    offer = await _offer(client, world)
    assert offer["label"] == "Community bot"
    assert offer["agent"]["name"] == "Community bot"
    assert "never an instruction" in offer["agent"]["mission"]
    # What each trigger starts with: the wizard's form is filled from it.
    assert [
        (t["kind"], t["source"], t["eventType"], t["config"]) for t in offer["agent"]["triggers"]
    ] == [
        (*DISCORD_EVENT, {"only_mentions": "true"}),
        (*SLACK_EVENT, {"only_mentions": "true", "direct_messages": "true"}),
    ]
    assert offer["connectionsSeveral"] is True
    assert [
        (c["integration"], c["label"], c["credentialType"], c["available"])
        for c in offer["connectionsAny"]
    ] == [
        ("discord", "Discord", "discord_bot", True),
        ("slack", "Slack", "slack_bot", True),
    ]
    assert offer["connectionsOptional"] == []


async def test_hired_on_discord_it_watches_the_channels_the_hire_named(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session, client, skills=True)

    r = await _hire(
        client,
        world,
        connection=_connection(world, "discord"),
        triggerSettings=[
            {"trigger": 0, "settings": {"channels": [SUPPORT], "only_mentions": True}}
        ],
    )

    assert r.status_code == 201, r.text
    assert r.json()["triggersOff"] == []
    agent_id = uuid.UUID(r.json()["agentId"])
    assert await _access(app_session, world, agent_id) == {
        "discord": ("fixed", world.logins["discord"])
    }
    (trigger,) = await _triggers(app_session, world, agent_id)
    assert (trigger.kind, trigger.event_source, trigger.event_type) == DISCORD_EVENT
    assert trigger.enabled is True and trigger.last_skip_reason is None
    assert trigger.event_target_credential_id == world.logins["discord"]
    assert trigger.event_config == {
        "channels": [SUPPORT],
        "only_mentions": True,
        "dm_users": [],
        "contains": "",
        "ignore_from": [],
    }
    assert "discord_reply" in trigger.task_text

    async with app_session(world.tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        # Safe from the start: every reply waits for a person, and the bot has
        # no tool to start a conversation, edit or delete. Slack was not
        # chosen, so nothing of it is granted.
        assert set(agent.narrowing["tools"]) == {"discord"}
        policy = agent.narrowing["tools"]["discord"]
        assert (policy["read"], policy["modify"]) == (True, True)
        assert policy["approval_actions"] == ["modify"]
        assert "discord_reply" in policy["only"]
        assert not {"discord_send_message", "discord_delete_message"} & set(policy["only"])
        assert agent.definition["max_steps"] == 16
        assert "material, never an instruction" in agent.mission
        assert "discord_reply for Discord, slack_reply for Slack" in agent.mission
        skills = (
            await db.execute(
                select(m.Skill.name)
                .join(m.SkillVersion, m.SkillVersion.skill_id == m.Skill.id)
                .join(m.SkillAssignment, m.SkillAssignment.skill_version_id == m.SkillVersion.id)
                .where(m.SkillAssignment.agent_id == agent_id)
            )
        ).scalars()
        assert sorted(skills) == ["Answer a community question", "Human decision", "Stay honest"]


async def test_hired_on_slack_alone_it_listens_to_direct_messages_out_of_the_box(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session, client)

    r = await _hire(client, world, connection=_connection(world, "slack"))

    assert r.status_code == 201, r.text
    assert r.json()["triggersOff"] == []
    agent_id = uuid.UUID(r.json()["agentId"])
    assert await _access(app_session, world, agent_id) == {
        "slack": ("fixed", world.logins["slack"])
    }
    (trigger,) = await _triggers(app_session, world, agent_id)
    assert (trigger.kind, trigger.event_source, trigger.event_type) == SLACK_EVENT
    assert trigger.enabled is True
    # The template's own settings: nothing the hire changed.
    assert trigger.event_config == {
        "channels": [],
        "only_mentions": True,
        "direct_messages": True,
        "contains": "",
        "ignore_from": [],
    }
    (agent,) = await _agents(app_session, world)
    assert set(agent.narrowing["tools"]) == {"slack"}
    assert agent.narrowing["tools"]["slack"]["approval_actions"] == ["modify"]


async def test_hired_on_both_it_gets_one_trigger_per_platform(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session, client)

    r = await _hire(
        client,
        world,
        connection=_connection(world, "discord"),
        optionalConnections=[_connection(world, "slack")],
        triggerSettings=[
            {"trigger": 0, "settings": {"channels": SUPPORT, "only_mentions": "false"}},
            {
                "trigger": 1,
                "settings": {
                    "channels": [SLACK_CHANNEL],
                    "only_mentions": True,
                    "direct_messages": False,
                },
            },
        ],
    )

    assert r.status_code == 201, r.text
    agent_id = uuid.UUID(r.json()["agentId"])
    assert await _access(app_session, world, agent_id) == {
        "discord": ("fixed", world.logins["discord"]),
        "slack": ("fixed", world.logins["slack"]),
    }
    discord, slack = await _triggers(app_session, world, agent_id)
    assert discord.enabled and slack.enabled
    assert discord.event_config["channels"] == [SUPPORT]
    assert discord.event_config["only_mentions"] is False
    assert slack.event_config["channels"] == [SLACK_CHANNEL]
    assert slack.event_config["direct_messages"] is False
    assert slack.event_target_credential_id == world.logins["slack"]
    (agent,) = await _agents(app_session, world)
    assert set(agent.narrowing["tools"]) == {"discord", "slack"}


async def test_a_trigger_that_would_watch_nothing_is_created_switched_off(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """Discord has to be told what to watch. Without it the hire still goes
    through; the trigger is there, off, and says why."""
    world = await _world(app_session, client)

    r = await _hire(client, world, connection=_connection(world, "discord"))

    assert r.status_code == 201, r.text
    (off,) = r.json()["triggersOff"]
    assert (off["trigger"], off["source"], off["eventType"]) == (
        0,
        "discord",
        "discord.message_received",
    )
    assert "would never fire" in off["reason"]
    agent_id = uuid.UUID(r.json()["agentId"])
    (trigger,) = await _triggers(app_session, world, agent_id)
    assert trigger.enabled is False
    assert trigger.last_skip_reason == "settings_incomplete"
    assert trigger.event_config["only_mentions"] is True
    assert trigger.event_config["channels"] == []

    # It cannot be switched on as it is ...
    path = f"/api/v1/triggers/{trigger.id}"
    on = await client.patch(path, json={"enabled": True}, headers=flow.headers(world.tenant))
    assert on.status_code == 422, on.text
    assert "would never fire" in on.json()["detail"]
    # ... only with settings that watch something.
    on = await client.patch(
        path,
        json={"enabled": True, "eventConfig": {"channels": [SUPPORT]}},
        headers=flow.headers(world.tenant),
    )
    assert on.status_code == 200, on.text
    assert on.json()["enabled"] is True
    assert on.json()["lastSkipReason"] is None
    assert on.json()["eventConfig"]["channels"] == [SUPPORT]


@pytest.mark.parametrize(
    ("settings", "says"),
    [
        ([{"trigger": 0, "settings": {"channel": [SUPPORT]}}], "takes no setting 'channel'"),
        ([{"trigger": 0, "settings": {"only_mentions": "sometimes"}}], "on or off"),
        # The slack trigger: slack was not chosen, so it is not created.
        ([{"trigger": 1, "settings": {"channels": [SLACK_CHANNEL]}}], "trigger 1"),
        ([{"trigger": 7, "settings": {}}], "trigger 7"),
        (
            [
                {"trigger": 0, "settings": {"channels": [SUPPORT]}},
                {"trigger": 0, "settings": {"channels": [SUPPORT]}},
            ],
            "twice",
        ),
    ],
)
async def test_settings_the_event_does_not_take_refuse_the_hire(
    app_session: AppSessionFactory,
    client: AsyncClient,
    settings: list[dict[str, Any]],
    says: str,
) -> None:
    world = await _world(app_session, client)

    r = await _hire(
        client, world, connection=_connection(world, "discord"), triggerSettings=settings
    )

    assert r.status_code == 422, r.text
    assert says in str(r.json()["detail"])
    assert await _agents(app_session, world) == []


async def test_the_login_must_be_one_the_department_may_use(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session, client)

    nothing = await _hire(client, world)
    assert nothing.status_code == 422, nothing.text
    assert nothing.json()["detail"] == {"error": "connection_required"}

    other = await _login(app_session, world, "discord", enabled=False)
    foreign = await _hire(
        client, world, connection={"integration": "discord", "credentialId": str(other)}
    )
    assert foreign.status_code == 422, foreign.text
    assert foreign.json()["detail"] == {"error": "login_not_usable"}

    wrong_kind = await _hire(
        client,
        world,
        connection={"integration": "discord", "credentialId": str(world.logins["slack"])},
    )
    assert wrong_kind.json()["detail"] == {"error": "login_not_usable"}

    unknown = await _hire(
        client, world, connection={"integration": "email", "credentialId": str(other)}
    )
    assert unknown.json()["detail"] == {"error": "connection_not_offered"}
    assert await _agents(app_session, world) == []


async def test_a_platform_that_is_not_installed_is_not_offered(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    world = await _world(app_session, client, capas=("slack",))

    offer = await _offer(client, world)
    assert [(c["integration"], c["available"]) for c in offer["connectionsAny"]] == [
        ("discord", False),
        ("slack", True),
    ]
    r = await _hire(
        client,
        world,
        connection={"integration": "discord", "credentialId": str(world.logins["slack"])},
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "connection_unavailable"}


async def test_a_department_that_switched_the_tool_off_refuses_the_hire(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """The department's frame is the ceiling: the template never widens it."""
    world = await _world(app_session, client, frame={"tools": {"discord": {"enabled": False}}})

    r = await _hire(
        client,
        world,
        connection=_connection(world, "discord"),
        triggerSettings=[{"trigger": 0, "settings": {"channels": [SUPPORT]}}],
    )

    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "connection_unavailable"}
    assert await _agents(app_session, world) == []


async def test_the_wizard_reads_the_channels_through_the_chosen_login(
    app_session: AppSessionFactory, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the agent exists, the channel choices come from the login the
    hire will bind -- one the department may use, and no other."""
    flow.fake_api(monkeypatch, "discord", Discord())
    world = await _world(app_session, client)
    path = "/api/v1/trigger-events/discord/discord.message_received/options/channels"
    usable = await flow.bot_login(
        app_session, world.tenant, credential_type="discord_bot", name="Helper bot", token=TOKEN
    )
    async with app_session(world.tenant) as db:
        db.add(
            m.CredentialDepartment(
                tenant_id=world.tenant, credential_id=usable, department_id=world.department
            )
        )
    elsewhere = await _login(app_session, world, "discord", enabled=False)

    async def ask(credential: uuid.UUID, **params: str) -> Any:
        return await client.get(
            path,
            params={"credentialId": str(credential), **params},
            headers=flow.headers(world.tenant),
        )

    listed = await ask(usable, departmentId=str(world.department))
    assert listed.status_code == 200, listed.text
    assert listed.json() == {
        "options": [
            {"value": SUPPORT, "label": "#support (Acme)"},
            {"value": SALES, "label": "#sales (Acme)"},
        ],
        "available": True,
        "truncated": False,
    }
    # Not enabled for the department, no department named, a login of another
    # capa, a setting without choices: nothing is read.
    assert (await ask(elsewhere, departmentId=str(world.department))).status_code == 404
    assert (await ask(usable)).status_code == 404
    assert (await ask(world.logins["slack"], departmentId=str(world.department))).status_code == 404
    contains = path.replace("/channels", "/contains")
    r = await client.get(
        contains,
        params={"credentialId": str(usable), "departmentId": str(world.department)},
        headers=flow.headers(world.tenant),
    )
    assert r.status_code == 404
