# backend/tests/agents/test_oscar_identity.py
"""The tenant Assistant is called Oscar: a new one is born with the name, an
existing one still called "oc8 Assistant" takes it on, and neither an admin's
own name nor an admin's own mission is ever overwritten."""

from __future__ import annotations

import hashlib
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.assistant import (
    _LEGACY_MISSION_A9578A0,
    _LEGACY_MISSIONS,
    _MISSION,
    ASSISTANT_DEPARTMENT_NAME,
    ASSISTANT_NAME,
    OSCAR_NAME,
    get_or_create_assistant,
)
from tests.conftest import AppSessionFactory

_OLD_NAME = "oc8 Assistant"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def _department(db: AsyncSession, agent: m.Agent) -> m.Department:
    dept = await db.get(m.Department, agent.department_id)
    assert dept is not None
    return dept


async def _version_count(db: AsyncSession, agent: m.Agent) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(m.AgentVersion)
            .where(m.AgentVersion.agent_id == agent.id)
        )
        or 0
    )


async def _make_old_assistant(
    db: AsyncSession,
    tenant: uuid.UUID,
    *,
    mission: str,
    definition: dict[str, str],
    name: str = _OLD_NAME,
) -> m.Agent:
    """An Assistant as an earlier release left it: old names, old mission."""
    agent = await get_or_create_assistant(db, tenant_id=tenant)
    dept = await _department(db, agent)
    agent.name = name
    dept.name = _OLD_NAME
    agent.mission = mission
    agent.definition = definition
    await db.flush()
    return agent


def test_the_names_are_oscar() -> None:
    assert ASSISTANT_NAME == ASSISTANT_DEPARTMENT_NAME == OSCAR_NAME == "Oscar"


def test_the_mission_introduces_oscar() -> None:
    assert _MISSION.startswith("You are Oscar, the oc8 octopus --")
    assert "oc8 Assistant" not in _MISSION
    assert "copilot" not in _MISSION.lower()


def test_the_previous_mission_is_a_legacy_fingerprint() -> None:
    assert _LEGACY_MISSION_A9578A0.startswith("You are the oc8 Assistant -- ")
    assert _LEGACY_MISSION_A9578A0 in _LEGACY_MISSIONS
    assert _MISSION not in _LEGACY_MISSIONS


@pytest.mark.asyncio
async def test_new_assistant_is_called_oscar(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await get_or_create_assistant(db, tenant_id=tenant)
        assert agent.name == "Oscar"
        assert (await _department(db, agent)).name == "Oscar"
        assert "You are Oscar" in agent.mission


@pytest.mark.asyncio
async def test_existing_assistant_is_renamed_to_oscar(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        old = await _make_old_assistant(
            db,
            tenant,
            mission=_LEGACY_MISSION_A9578A0,
            definition={"builtin_mission_sha": _sha(_LEGACY_MISSION_A9578A0)},
        )
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.id == old.id
        assert again.name == "Oscar"
        assert (await _department(db, again)).name == "Oscar"
        assert again.mission == _MISSION
        # Runs execute the published version. The name is not part of a
        # version (identity, not behaviour -- versioning._VERSIONED_COLUMNS):
        # runs read it off the row, which now says Oscar. The mission is, and
        # the version runs execute carries the Oscar mission.
        version = await db.get(m.AgentVersion, again.current_version_id)
        assert version is not None
        assert "name" not in version.payload
        assert version.payload["mission"] == _MISSION


@pytest.mark.asyncio
async def test_rename_alone_publishes_no_version(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await get_or_create_assistant(db, tenant_id=tenant)
        agent.name = _OLD_NAME
        (await _department(db, agent)).name = _OLD_NAME
        await db.flush()
        before = await _version_count(db, agent)
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.name == "Oscar"
        assert await _version_count(db, again) == before


@pytest.mark.asyncio
async def test_hand_edited_mission_survives(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _make_old_assistant(
            db,
            tenant,
            mission="Admin-edited mission",
            definition={"builtin_mission_sha": _sha(_LEGACY_MISSION_A9578A0)},
        )
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.mission == "Admin-edited mission"
        assert again.name == "Oscar"


@pytest.mark.asyncio
async def test_legacy_assistant_without_sha_follows(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _make_old_assistant(db, tenant, mission=_LEGACY_MISSION_A9578A0, definition={})
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.mission == _MISSION
        assert again.name == "Oscar"


@pytest.mark.asyncio
async def test_an_admins_own_name_is_kept(app_session: AppSessionFactory) -> None:
    # PATCH /agents/{id}/name does not refuse the Assistant: a name an admin
    # chose is theirs, only the shipped "oc8 Assistant" becomes Oscar.
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _make_old_assistant(db, tenant, mission=_MISSION, definition={}, name="Our helper")
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.name == "Our helper"
