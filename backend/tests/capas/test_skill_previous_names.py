"""A shipped skill renamed in a later capa version keeps its row.

A skill is found again by its name (`oc8.skills.shipped`), so a capa that
renamed one -- the German skills that became English -- would have left the old
row behind with every assignment on it and created a second, unassigned one.
`previous_names` says which row the renamed skill is.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.capas.lifecycle import enable_plugin
from oc8.capas.service import install_plugin
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

OLD: dict[str, Any] = {
    "name": "acme.honest-skill",
    "version": "1.0.0",
    "type": "skill",
    "trust": "first_party",
    "skill_template": {
        "name": "Ehrlich bleiben",
        "description": "Was zu tun ist, wenn die Angaben nicht reichen.",
        "category": "standard",
        "instruction": "Sage, was dir fehlt.",
    },
}


def _renamed(previous: list[str]) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads(json.dumps(OLD))
    manifest["version"] = "1.1.0"
    manifest["skill_template"].update(
        name="Stay honest",
        description="What to do when the facts are not enough.",
        instruction="Say what you are missing.",
        previous_names=previous,
    )
    return manifest


async def _ship(session: AppSessionFactory, tenant: uuid.UUID, manifest: dict[str, Any]) -> None:
    async with session(tenant) as db:
        version = await install_plugin(db, tenant_id=tenant, manifest_data=manifest)
        await enable_plugin(
            db,
            tenant_id=tenant,
            capa_id=version.capa_id,
            granted_permissions=list(version.permissions),
        )


async def _skills(session: AppSessionFactory, tenant: uuid.UUID) -> list[m.Skill]:
    async with session(tenant) as db:
        return list((await db.execute(select(m.Skill))).scalars())


async def test_a_renamed_skill_takes_over_its_old_row(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    await _ship(app_session, tenant, OLD)
    [before] = await _skills(app_session, tenant)

    await _ship(app_session, tenant, _renamed(["Ehrlich bleiben"]))

    [after] = await _skills(app_session, tenant)
    assert after.id == before.id
    assert after.name == "Stay honest"
    assert after.description == "What to do when the facts are not enough."
    async with app_session(tenant) as db:
        current = await db.get(m.SkillVersion, after.current_version_id)
    assert current is not None
    assert current.definition["instruction"] == "Say what you are missing."


async def test_a_customised_skill_keeps_the_admins_name_and_content(
    app_session: AppSessionFactory,
) -> None:
    """Renaming is a shipped update like any other: an admin's edit stays."""
    tenant = uuid.uuid4()
    await _ship(app_session, tenant, OLD)
    async with app_session(tenant) as db:
        skill = (await db.execute(select(m.Skill))).scalar_one()
        skill.customized_at = skill.created_at
        skill.description = "Unsere eigene Fassung."
        await db.flush()

    await _ship(app_session, tenant, _renamed(["Ehrlich bleiben"]))

    [after] = await _skills(app_session, tenant)
    assert after.name == "Ehrlich bleiben"
    assert after.description == "Unsere eigene Fassung."
    assert after.shipped_update_at is not None


async def test_an_admins_own_skill_under_the_old_name_is_not_taken(
    app_session: AppSessionFactory,
) -> None:
    """Only this plugin's own skill is renamed; one an admin wrote is left."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Skill(tenant_id=tenant, name="Ehrlich bleiben", origin="local"))
        await db.flush()

    await _ship(app_session, tenant, _renamed(["Ehrlich bleiben"]))

    names = sorted(s.name for s in await _skills(app_session, tenant))
    assert names == ["Ehrlich bleiben", "Stay honest"]


async def test_the_new_name_already_taken_leaves_both(app_session: AppSessionFactory) -> None:
    """A skill already under the new name wins; the old row is not touched."""
    tenant = uuid.uuid4()
    await _ship(app_session, tenant, OLD)
    async with app_session(tenant) as db:
        db.add(m.Skill(tenant_id=tenant, name="Stay honest", origin="local"))
        await db.flush()

    await _ship(app_session, tenant, _renamed(["Ehrlich bleiben"]))

    names = sorted(s.name for s in await _skills(app_session, tenant))
    assert names == ["Ehrlich bleiben", "Stay honest"]
