"""The settings of an organisation are one value. Two that change them at the same moment
both stay: above all what an administrator blocked."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text

from oc8 import models as m
from oc8.api.v1 import speech_settings
from oc8.auth import get_identity_provider
from oc8.connections.blocked import BLOCKED_SYSTEMS_SETTING, set_blocked_systems
from oc8.directory.hiding import one_at_a_time
from oc8.main import create_app
from oc8.tenants.settings import change_settings
from oc8.world.touches import BACKFILLED_KEY, forget_backfill
from tests.api.test_copilot_skills_settings import _skill
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_JEV = {"provider": "jev", "model": "jev-latest", "locality": "cloud", "capability": "decision"}
#: Every route that writes them: what it is sent, and what it leaves there.
ROUTES: dict[str, tuple[str, str, dict[str, Any], str]] = {
    "organisation": (
        "PUT",
        "/settings/organization",
        {"name": "Acme", "region": "eu", "active_smtp_credential_id": None},
        "active_smtp_credential_id",
    ),
    "two factor": (
        "PUT",
        "/settings/organization/two-factor",
        {"requirement": "off", "methods": ["totp"], "graceDays": 3},
        "two_factor",
    ),
    "hire": ("PUT", "/settings/hire-approval", {"enabled": True}, "require_hire_approval"),
    "learning": ("PUT", "/settings/learning", {"enabled": False}, "learn_from_outcomes"),
    "copilot": (
        "PUT",
        "/settings/copilot",
        {"maxActiveFollowups": 5, "personalSkillChoice": "all"},
        "copilot_personal_skill_choice",
    ),
    "skill": (
        "PUT",
        "/settings/copilot/skills/{skill}/release",
        {"released": True},
        "copilot_personal_skill_ids",
    ),
    "web search": ("PUT", "/settings/web-search", {"provider": "off"}, "web_search"),
    "speech": ("PUT", "/settings/speech", {"dailyTranscriptionMinutes": 7}, "speech"),
    "local whisper": ("POST", "/settings/speech/local-whisper", {}, "speech"),
    "previews": ("PUT", "/settings/previews", {"runScripts": False}, "preview_scripts"),
    "thresholds": (
        "PUT",
        "/settings/decision-thresholds",
        {"thresholds": {}},
        "decision_thresholds",
    ),
    "decision model": (
        "POST",
        "/models",
        {**_JEV, "usedForDecisions": True},
        "decision_model_id",
    ),
    "personal departments": (
        "PUT",
        "/settings/personal-departments",
        {"enabled": False},
        "personal_departments_enabled",
    ),
    "personal budget": (
        "PUT",
        "/personal-departments/default-budget",
        {"softLimitTokens": 5, "hardLimitTokens": 9},
        "personal_budget",
    ),
    "directory": ("PUT", "/directory/settings", {"enabled": True}, "directory"),
}


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _organisation(app_session: AppSessionFactory) -> tuple[uuid.UUID, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        known = {"zz_unknown_key": {"kept": 1}}
        named = {"slug": f"t{tenant.hex[:6]}", "name": "T", "tier": "standard", "region": "eu"}
        db.add(m.Organization(id=tenant, settings=known, **named))
        await db.flush()
        return tenant, (await _skill(db, tenant, "Quotes")).id


async def _settings(app_session: AppSessionFactory, tenant: uuid.UUID) -> dict[str, Any]:
    async with app_session(tenant) as db:
        return dict((await db.get_one(m.Organization, tenant)).settings)


def _ask(client: AsyncClient, tenant: uuid.UUID, skill: uuid.UUID, name: str, **other: Any) -> Any:
    method, path, body, _ = ROUTES[name]
    token = get_identity_provider().mint(tenant_id=tenant, subject="op", role="org_admin")
    return client.request(
        method,
        f"/api/v1{path.format(skill=skill)}",
        json=body | other,
        headers={"Authorization": f"Bearer {token}"},
    )


async def _until_it_waits(app_session: AppSessionFactory, asked: asyncio.Task[Any]) -> None:
    """The other one has read what it wants to and stands before the row, or is through."""
    waiting = text("SELECT count(*) FROM pg_locks WHERE NOT granted")
    for _ in range(200):
        async with app_session(uuid.uuid4()) as db:
            if asked.done() or await db.scalar(waiting):
                return
        await asyncio.sleep(0.05)
    raise AssertionError("it neither waits nor ends")


@pytest.mark.parametrize("name", ROUTES)
async def test_the_block_list_and_another_setting_written_at_once_both_stay(
    app_session: AppSessionFactory,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    async def offered(*_: Any) -> bool:
        return True

    monkeypatch.setattr(speech_settings, "_local_whisper_offered", offered)
    tenant, skill = await _organisation(app_session)
    async with app_session(tenant) as mine:
        await set_blocked_systems(mine, tenant_id=tenant, tool_keys=["zz_unknown"])
        asked: asyncio.Task[Response] = asyncio.ensure_future(_ask(client, tenant, skill, name))
        await _until_it_waits(app_session, asked)
        assert not asked.done()
        await mine.commit()
    answer = await asyncio.wait_for(asked, 20)
    assert answer.status_code < 300, answer.text
    stored = await _settings(app_session, tenant)
    assert stored[BLOCKED_SYSTEMS_SETTING] == ["zz_unknown"]
    assert stored["zz_unknown_key"] == {"kept": 1}
    assert ROUTES[name][3] in stored


@pytest.mark.parametrize("wins", ["block", "other"])
async def test_whoever_comes_second_builds_on_the_first(
    app_session: AppSessionFactory, wins: str
) -> None:
    """Also for one that read the organisation long before."""
    tenant, _ = await _organisation(app_session)

    async def _block(db: Any) -> None:
        await set_blocked_systems(db, tenant_id=tenant, tool_keys=["zz_unknown"])

    async def _other(db: Any) -> None:
        assert await change_settings(db, tenant, {"zz_other": 1}) is not None

    first, second = (_block, _other) if wins == "block" else (_other, _block)
    async with app_session(tenant) as late:
        await late.get_one(m.Organization, tenant)
        async with app_session(tenant) as early:
            await first(early)
            waits = asyncio.ensure_future(second(late))
            await _until_it_waits(app_session, waits)
            assert not waits.done()
            await early.commit()
        await asyncio.wait_for(waits, 20)
    assert await _settings(app_session, tenant) == {
        "zz_unknown_key": {"kept": 1},
        "zz_other": 1,
        BLOCKED_SYSTEMS_SETTING: ["zz_unknown"],
    }


async def test_the_change_is_made_to_what_is_there_now(app_session: AppSessionFactory) -> None:
    tenant, _ = await _organisation(app_session)
    async with app_session(tenant) as db:
        organisation = await db.get_one(m.Organization, tenant)
        organisation.name = "Not written yet"
        assert await change_settings(db, tenant, {"a": 1, BACKFILLED_KEY: "x"}) is organisation
        # What the caller changed besides is written, not read over.
        assert organisation.name == "Not written yet"
        await forget_backfill(db, tenant)
        await change_settings(db, tenant, {"b": None}, without=["a", "never there"])
        assert organisation.settings == {"zz_unknown_key": {"kept": 1}, "b": None}
        assert await change_settings(db, uuid.uuid4(), {"a": 1}) is None
    assert await _settings(app_session, tenant) == {"zz_unknown_key": {"kept": 1}, "b": None}


async def test_nobody_but_another_writer_waits(app_session: AppSessionFactory) -> None:
    """Rows of the organisation are written meanwhile, and its settings read."""
    tenant, _ = await _organisation(app_session)

    async def _others() -> None:
        async with app_session(tenant) as db:
            assert (await db.get_one(m.Organization, tenant)).settings
            db.add(m.Skill(tenant_id=tenant, name="Else", description="d", category="general"))

    others: Awaitable[None] = _others()
    async with app_session(tenant) as db:
        await change_settings(db, tenant, {"a": 1})
        await asyncio.wait_for(others, 10)


async def test_the_directory_is_switched_off_beside_a_restore(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    """A restore holds the directory first and the organisation after it, so the switch
    takes them in that order too, or each would wait for the other."""
    tenant, skill = await _organisation(app_session)
    assert (await _ask(client, tenant, skill, "directory")).status_code == 200
    async with app_session(tenant) as restore:
        await one_at_a_time(restore, tenant)
        off = asyncio.ensure_future(_ask(client, tenant, skill, "directory", enabled=False))
        await _until_it_waits(app_session, off)
        assert not off.done()
        await asyncio.wait_for(forget_backfill(restore, tenant), 10)
        await restore.commit()
    assert (await asyncio.wait_for(off, 20)).status_code == 200
    assert (await _settings(app_session, tenant))["directory"] is False
