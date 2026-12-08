"""Settings -> Speech offers the platform's own Whisper server when it runs
(spec 2026-12-08 "Calls settled" 4). Choosing it creates the tenant's
speech-to-text model for it, once, and picks it for dictation.
"""

from __future__ import annotations

import asyncio
import base64
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.capas import contributions, loader
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.config import get_settings
from tests.api.test_chat_audio import _admin, _organization
from tests.api.test_personal_agent_content import _headers, _http, _world
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_CAPAS = Path(__file__).resolve().parents[3] / "capas"
_PATH = "/api/v1/settings/speech/local-whisper"


def _reset() -> None:
    get_settings.cache_clear()
    invalidate_discovery_cache()
    loader.reset_for_tests()
    contributions.reset_for_tests()
    for stale in [n for n in sys.modules if n == "provider" or n.startswith("provider.")]:
        del sys.modules[stale]


@pytest.fixture(autouse=True)
def _platform(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_CAPAS))
    monkeypatch.setenv("OC8_SPEECH_LOCAL_URL", "http://whisper:8000/v1")
    monkeypatch.setenv("OC8_SPEECH_LOCAL_MODEL", "Systran/faster-whisper-small")
    # The organisation's credential is sealed with it (`_organization`).
    monkeypatch.setenv("OC8_SECRET_KEK", base64.b64encode(bytes(range(32))).decode())
    _reset()
    yield
    _reset()


async def _whisper_models(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.ModelConfig]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.ModelConfig).where(
                        m.ModelConfig.tenant_id == tenant,
                        m.ModelConfig.provider == "local_whisper",
                    )
                )
            )
            .scalars()
            .all()
        )


async def test_choosing_it_creates_one_model_and_picks_it(
    app_session: AppSessionFactory,
) -> None:
    w = await _world(app_session)
    await _organization(app_session, w.tenant)
    async with _http() as http:
        h = _admin(w.tenant)
        r = await http.get(_PATH, headers=h)
        assert r.status_code == 200, r.text
        assert r.json() == {"available": True}

        r = await http.post(_PATH, headers=h)
        assert r.status_code == 200, r.text
        picked = r.json()["speechToTextModelId"]
        [cfg] = await _whisper_models(app_session, w.tenant)
        assert picked == str(cfg.id)
        assert cfg.model == "Systran/faster-whisper-small"
        assert cfg.locality == "local"
        assert cfg.chat_enabled is False
        assert cfg.params == {"capability": "speech_to_text"}

        # Again: the same model, not a second one.
        r = await http.post(_PATH, headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["speechToTextModelId"] == picked
        assert len(await _whisper_models(app_session, w.tenant)) == 1

        r = await http.get("/api/v1/settings/speech", headers=h)
        assert r.json()["speechToTextModelId"] == picked


async def test_a_changed_server_model_updates_the_one_config(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the operator changes OC8_WHISPER_MODEL, choosing local Whisper
    again moves the tenant's one config to the new model, no second one."""
    w = await _world(app_session)
    await _organization(app_session, w.tenant)
    async with _http() as http:
        h = _admin(w.tenant)
        first = (await http.post(_PATH, headers=h)).json()["speechToTextModelId"]
        monkeypatch.setenv("OC8_SPEECH_LOCAL_MODEL", "Systran/faster-whisper-medium")
        get_settings.cache_clear()
        r = await http.post(_PATH, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["speechToTextModelId"] == first
    [cfg] = await _whisper_models(app_session, w.tenant)
    assert cfg.model == "Systran/faster-whisper-medium"


async def test_concurrent_choices_create_one_config(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    await _organization(app_session, w.tenant)
    async with _http() as http:
        h = _admin(w.tenant)
        results = await asyncio.gather(*(http.post(_PATH, headers=h) for _ in range(4)))
    assert all(r.status_code == 200 for r in results), [r.text for r in results]
    assert len(await _whisper_models(app_session, w.tenant)) == 1
    assert len({r.json()["speechToTextModelId"] for r in results}) == 1


async def test_it_keeps_the_other_speech_settings(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    await _organization(app_session, w.tenant)
    async with _http() as http:
        h = _admin(w.tenant)
        r = await http.put(
            "/api/v1/settings/speech",
            json={"dailyTranscriptionMinutes": 15, "dailyReadAloudCharacters": 900},
            headers=h,
        )
        assert r.status_code == 200, r.text
        r = await http.post(_PATH, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["dailyTranscriptionMinutes"] == 15
    assert r.json()["dailyReadAloudCharacters"] == 900


async def test_without_the_server_it_is_not_offered(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OC8_SPEECH_LOCAL_URL")
    get_settings.cache_clear()
    w = await _world(app_session)
    await _organization(app_session, w.tenant)
    async with _http() as http:
        h = _admin(w.tenant)
        assert (await http.get(_PATH, headers=h)).json() == {"available": False}
        r = await http.post(_PATH, headers=h)
    assert r.status_code == 409, r.text
    assert await _whisper_models(app_session, w.tenant) == []


async def test_only_a_settings_manager_may_choose_it(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    await _organization(app_session, w.tenant)
    async with _http() as http:
        r = await http.post(_PATH, headers=_headers(w.tenant, "owner", "member"))
    assert r.status_code == 403
    assert await _whisper_models(app_session, w.tenant) == []
