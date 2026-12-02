"""An admin switches the organisation's skills on and off for the Copilot.

The Copilot loads assigned skills like any agent, but it appears in no agent
list, so nobody could give it one.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.auth import get_identity_provider
from oc8.main import create_app
from oc8.skills.runtime import load_assigned_skills
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _headers(tenant: uuid.UUID, role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="op", role=role)
    return {"Authorization": f"Bearer {token}"}


async def _org(db: Any, tenant: uuid.UUID) -> None:
    db.add(
        m.Organization(
            id=tenant,
            slug=f"t{tenant.hex[:6]}",
            name="T",
            tier="standard",
            region="eu",
            settings={},
        )
    )
    await db.flush()


async def _skill(
    db: Any, tenant: uuid.UUID, name: str, *, semver: str = "1.0.0", tools: list[Any] | None = None
) -> m.Skill:
    skill = m.Skill(
        id=uuid.uuid4(), tenant_id=tenant, name=name, description=f"{name}.", author="t"
    )
    db.add(skill)
    await db.flush()
    await _version(db, skill, semver, tools=tools)
    return skill


async def _version(
    db: Any, skill: m.Skill, semver: str, *, tools: list[Any] | None = None
) -> m.SkillVersion:
    version = m.SkillVersion(
        id=uuid.uuid4(),
        tenant_id=skill.tenant_id,
        skill_id=skill.id,
        semver=semver,
        definition={
            "oc8_skill": 1,
            "id": f"sk-{skill.name.lower()}",
            "version": semver,
            "instruction": f"{skill.name} procedure {semver}.",
            "requires": {"tools": tools or [], "kbs": []},
            "guardrails": [],
        },
        artifact_hash=uuid.uuid4().bytes * 2,
    )
    db.add(version)
    await db.flush()
    skill.current_version_id = version.id
    await db.flush()
    return version


async def _loaded(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[tuple[str, str]]:
    """What a Copilot run would load: (skill name, instruction)."""
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        skills = await load_assigned_skills(db, agent=assistant, tenant_id=tenant)
        return [(s.name, s.definition.instruction) for s in skills]


async def test_a_skill_switched_on_is_what_the_copilot_loads_and_off_takes_it_away(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        refunds = await _skill(db, tenant, "Refunds")
        await _skill(db, tenant, "Onboarding")
        await db.commit()

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            listed = await c.get("/api/v1/settings/copilot/skills", headers=_headers(tenant))
            assert listed.status_code == 200
            assert [(s["name"], s["enabled"]) for s in listed.json()] == [
                ("Onboarding", False),
                ("Refunds", False),
            ]
            assert await _loaded(app_session, tenant) == []

            url = f"/api/v1/settings/copilot/skills/{refunds.id}"
            on = await c.put(url, json={"enabled": True}, headers=_headers(tenant))
            assert on.status_code == 200 and on.json()["enabled"] is True
            # Twice is once: one assignment, not two tools of the same skill.
            await c.put(url, json={"enabled": True}, headers=_headers(tenant))
            assert await _loaded(app_session, tenant) == [("Refunds", "Refunds procedure 1.0.0.")]

            off = await c.put(url, json={"enabled": False}, headers=_headers(tenant))
            assert off.status_code == 200 and off.json()["enabled"] is False
            assert await _loaded(app_session, tenant) == []

    async with app_session(tenant) as db:
        actions = (
            (
                await db.execute(
                    select(m.AuditEvent.action)
                    .where(m.AuditEvent.action.like("copilot.skill.%"))
                    .order_by(m.AuditEvent.ts)
                )
            )
            .scalars()
            .all()
        )
    assert actions == ["copilot.skill.enabled", "copilot.skill.enabled", "copilot.skill.disabled"]


async def test_a_skill_that_names_systems_is_offered_and_says_which(
    app_session: AppSessionFactory,
) -> None:
    """Another agent's department must enable a skill's systems first. The
    Copilot has none of its own: it reaches one for a person who may use it,
    call by call, so the skill is not refused -- the admin is told what it
    needs."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        skill = await _skill(
            db, tenant, "Quotes", tools=[{"tool": "odoo", "rights": ["read", "modify"]}, "hubspot"]
        )
        await db.commit()

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            on = await c.put(
                f"/api/v1/settings/copilot/skills/{skill.id}",
                json={"enabled": True},
                headers=_headers(tenant),
            )
    assert on.status_code == 200
    assert on.json()["systems"] == ["odoo", "hubspot"]
    assert [name for name, _ in await _loaded(app_session, tenant)] == ["Quotes"]


async def test_a_newer_version_is_shown_and_switching_on_again_moves_to_it(
    app_session: AppSessionFactory,
) -> None:
    """Publishing a version does not move assignments by itself: the Copilot
    keeps the one it was given until someone moves it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        skill = await _skill(db, tenant, "Refunds")
        await db.commit()

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            url = f"/api/v1/settings/copilot/skills/{skill.id}"
            await c.put(url, json={"enabled": True}, headers=_headers(tenant))
            async with app_session(tenant) as db:
                await _version(db, await db.get(m.Skill, skill.id), "1.1.0")
                await db.commit()

            (row,) = (
                await c.get("/api/v1/settings/copilot/skills", headers=_headers(tenant))
            ).json()
            assert (row["enabled"], row["semver"], row["pinnedSemver"]) == (True, "1.1.0", "1.0.0")
            assert await _loaded(app_session, tenant) == [("Refunds", "Refunds procedure 1.0.0.")]

            moved = await c.put(url, json={"enabled": True}, headers=_headers(tenant))
            assert moved.json()["pinnedSemver"] is None
            assert await _loaded(app_session, tenant) == [("Refunds", "Refunds procedure 1.1.0.")]


async def test_only_who_manages_settings_switches_and_only_the_organisation_s_own_skills(
    app_session: AppSessionFactory,
) -> None:
    tenant, other = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        mine = await _skill(db, tenant, "Refunds")
        await db.commit()
    async with app_session(other) as db:
        await _org(db, other)
        theirs = await _skill(db, other, "Secret")
        await db.commit()

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            forbidden = await c.put(
                f"/api/v1/settings/copilot/skills/{mine.id}",
                json={"enabled": True},
                headers=_headers(tenant, "operator"),
            )
            assert forbidden.status_code == 403
            foreign = await c.put(
                f"/api/v1/settings/copilot/skills/{theirs.id}",
                json={"enabled": True},
                headers=_headers(tenant),
            )
            assert foreign.status_code == 404
            names = [
                s["name"]
                for s in (
                    await c.get("/api/v1/settings/copilot/skills", headers=_headers(tenant))
                ).json()
            ]
    assert names == ["Refunds"]
    assert await _loaded(app_session, tenant) == []


async def test_publishing_with_move_assignments_takes_the_copilot_along(
    app_session: AppSessionFactory,
) -> None:
    """The move judges each assignment like a fresh one. For any other agent a
    version that names a system its department has not enabled stays behind;
    the Copilot's has no department frame to fail."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        skill = await _skill(db, tenant, "Refunds")
        await db.commit()

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            await c.put(
                f"/api/v1/settings/copilot/skills/{skill.id}",
                json={"enabled": True},
                headers=_headers(tenant),
            )
            published = await c.post(
                f"/api/v1/skills/{skill.id}/versions",
                json={
                    "instructions": "Check the invoice in Odoo first.",
                    "tools": ["odoo"],
                    "updateAssignments": True,
                },
                headers=_headers(tenant),
            )
            assert published.status_code == 201, published.text
            body = published.json()
            assert (body["assignmentsUpdated"], body["assignmentsSkipped"]) == (1, 0)
    assert await _loaded(app_session, tenant) == [("Refunds", "Check the invoice in Odoo first.")]


async def test_all_skills_are_switched_at_once_or_only_the_ones_named(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        a = await _skill(db, tenant, "Alpha")
        b = await _skill(db, tenant, "Beta")
        await _skill(db, tenant, "Gamma")
        await db.commit()

    app = create_app()
    url = "/api/v1/settings/copilot/skills"
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            forbidden = await c.put(
                url, json={"enabled": True}, headers=_headers(tenant, "operator")
            )
            assert forbidden.status_code == 403

            # Alpha is on already, on 1.0.0, and a newer version is published.
            await c.put(f"{url}/{a.id}", json={"enabled": True}, headers=_headers(tenant))
            async with app_session(tenant) as db:
                await _version(db, await db.get(m.Skill, a.id), "1.1.0")
                await db.commit()

            everything = await c.put(url, json={"enabled": True}, headers=_headers(tenant))
            assert everything.status_code == 200
            rows = {s["name"]: s for s in everything.json()}
            assert [s["enabled"] for s in rows.values()] == [True, True, True]
            # Sweeping all on does not move a version: that is asked for per skill.
            assert rows["Alpha"]["pinnedSemver"] == "1.0.0"
            assert sorted(n for n, _ in await _loaded(app_session, tenant)) == [
                "Alpha",
                "Beta",
                "Gamma",
            ]

            some = await c.put(
                url,
                json={"enabled": False, "skillIds": [str(a.id), str(b.id), str(uuid.uuid4())]},
                headers=_headers(tenant),
            )
            assert [(s["name"], s["enabled"]) for s in some.json()] == [
                ("Alpha", False),
                ("Beta", False),
                ("Gamma", True),
            ]
            assert [n for n, _ in await _loaded(app_session, tenant)] == ["Gamma"]

            # Nothing left to change: no audit entry for a switch that did nothing.
            await c.put(url, json={"enabled": True, "skillIds": []}, headers=_headers(tenant))

    async with app_session(tenant) as db:
        swept = (
            (
                await db.execute(
                    select(m.AuditEvent.action, m.AuditEvent.resource)
                    .where(m.AuditEvent.action.like("copilot.skills.%"))
                    .order_by(m.AuditEvent.ts)
                )
            )
            .tuples()
            .all()
        )
    assert [(action, resource["skills"]) for action, resource in swept] == [
        ("copilot.skills.enabled", 2),
        ("copilot.skills.disabled", 2),
    ]


async def test_an_admin_releases_a_skill_for_personal_choice_and_takes_it_back(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        skill = await _skill(db, tenant, "Quotes")
        await db.commit()

    app = create_app()
    url = f"/api/v1/settings/copilot/skills/{skill.id}/release"
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            forbidden = await c.put(
                url, json={"released": True}, headers=_headers(tenant, "operator")
            )
            assert forbidden.status_code == 403
            missing = await c.put(
                f"/api/v1/settings/copilot/skills/{uuid.uuid4()}/release",
                json={"released": True},
                headers=_headers(tenant),
            )
            assert missing.status_code == 404

            on = await c.put(url, json={"released": True}, headers=_headers(tenant))
            assert on.status_code == 200 and on.json()["released"] is True
            # Released for people is not on for everyone.
            assert on.json()["enabled"] is False
            (row,) = (
                await c.get("/api/v1/settings/copilot/skills", headers=_headers(tenant))
            ).json()
            assert row["released"] is True
            off = await c.put(url, json={"released": False}, headers=_headers(tenant))
            assert off.json()["released"] is False
    assert await _loaded(app_session, tenant) == []
