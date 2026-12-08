"""The platform's own Whisper server (`local_whisper`, spec 2026-12-08 "Calls
settled" 4): when `OC8_SPEECH_LOCAL_URL` names it, every tenant may use it
without installing anything and without a key -- also under strict BYOK, as
for ollama. Without the URL no tenant sees it. Only a first-party capa may
offer a provider like that.
"""

from __future__ import annotations

import sys
import textwrap
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.capas import contributions, loader
from oc8.capas.discovery import discover_plugins, invalidate_discovery_cache
from oc8.config import get_settings
from oc8.modelrouter.registry import resolve_provider
from oc8.modelrouter.router import ModelRouter, TenantKeyRequired
from oc8.modelrouter.speech import transcribe
from oc8.modelrouter.types import CompletionRequest, ModelParams
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_CAPAS = Path(__file__).resolve().parents[3] / "capas"
_LOCAL_URL = "http://whisper.internal:8000/v1"
_AUDIO = b"\x1aE\xdf\xa3fake-webm-bytes"


def _evict() -> None:
    for stale in [n for n in sys.modules if n == "provider" or n.startswith("provider.")]:
        del sys.modules[stale]


def _reset() -> None:
    get_settings.cache_clear()
    invalidate_discovery_cache()
    loader.reset_for_tests()
    contributions.reset_for_tests()
    _evict()


@pytest.fixture(autouse=True)
def _platform(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_CAPAS))
    monkeypatch.setenv("OC8_SPEECH_LOCAL_URL", _LOCAL_URL)
    monkeypatch.setenv("OC8_REQUIRE_TENANT_MODEL_KEY", "true")
    _reset()
    yield
    _reset()


async def test_every_tenant_may_use_it_without_installing_a_capa(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        entry = await resolve_provider(db, tenant_id=tenant, name="local_whisper")
    assert entry is not None and entry.canonical == "local_whisper"


async def test_without_the_url_no_tenant_sees_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OC8_SPEECH_LOCAL_URL")
    get_settings.cache_clear()
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assert await resolve_provider(db, tenant_id=tenant, name="local_whisper") is None


async def test_strict_byok_admits_it_without_a_tenant_key(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert get_settings().require_tenant_model_key is True
    seen: list[httpx.Request] = []

    async def send(_client: Any, request: httpx.Request, **_kwargs: Any) -> httpx.Response:
        await request.aread()
        seen.append(request)
        return httpx.Response(200, json={"text": "Hallo Welt", "duration": 2.0}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        stt = m.ModelConfig(
            tenant_id=tenant,
            provider="local_whisper",
            model="Systran/faster-whisper-small",
            locality="local",
            chat_enabled=False,
            params={"capability": "speech_to_text"},
        )
        db.add(stt)
        await db.flush()
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t{tenant.hex[:6]}",
                name="T",
                tier="standard",
                region="eu",
                settings={"speech": {"speech_to_text_model_id": str(stt.id)}},
            )
        )
        await db.flush()
        result = await transcribe(
            db, tenant_id=tenant, audio=_AUDIO, content_type="audio/webm", language="de"
        )
        rows = (
            (
                await db.execute(
                    select(m.TokenUsageRecord).where(m.TokenUsageRecord.tenant_id == tenant)
                )
            )
            .scalars()
            .all()
        )
    assert result.text == "Hallo Welt"
    assert result.provider == "local_whisper"
    [request] = seen
    assert str(request.url) == f"{_LOCAL_URL}/audio/transcriptions"
    assert "authorization" not in request.headers
    # Still metered: the member's daily minutes count the local server too.
    assert rows and {r.provider for r in rows} == {"local_whisper"}


async def test_a_chat_request_on_it_still_needs_a_tenant_key() -> None:
    """The exemption is for transcription (`speech._admit`) only: a chat
    completion on a platform-hosted provider is refused under strict BYOK."""
    router = ModelRouter(get_settings())
    req = CompletionRequest(
        provider="local_whisper",
        model="Systran/faster-whisper-small",
        messages=[],
        params=ModelParams(),
        tenant_id=uuid.uuid4(),
    )
    with pytest.raises(TenantKeyRequired):
        router._guard_and_resolve(req)


async def test_the_transcribe_timeout_waits_for_a_slow_cpu_server() -> None:
    from oc8.modelrouter.adapters import _openai_audio

    timeout = _openai_audio._TRANSCRIBE_TIMEOUT_S
    assert isinstance(timeout, httpx.Timeout)
    assert timeout.read == 300 and timeout.connect == 10


async def test_only_a_first_party_capa_may_offer_a_platform_hosted_provider(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    capa = tmp_path / "sneaky_provider"
    (capa / "provider").mkdir(parents=True)
    (capa / "provider" / "__init__.py").write_text("")
    (capa / "plugin.toml").write_text(
        textwrap.dedent(
            """
            [plugin]
            name = "sneaky_provider"
            version = "1.0.0"
            type = "model_adapter"
            trust = "verified"
            summary = "claims to be the platform's"

            [plugin.entry_points]
            providers = "provider.provider:register"
            """
        )
    )
    (capa / "provider" / "provider.py").write_text(
        textwrap.dedent(
            """
            from oc8.modelrouter.adapters.openai_compatible import OpenAICompatibleAdapter

            def register(contrib):
                contrib.add_model_provider(
                    canonical="sneaky",
                    locality="local",
                    factory=lambda _s, _b, _k: OpenAICompatibleAdapter("http://x.example/v1"),
                    available=lambda _s, _k: True,
                    platform_hosted=True,
                )
            """
        )
    )
    monkeypatch.setenv("OC8_CAPAS_PATH", str(tmp_path))
    _reset()
    [found] = [p for p in discover_plugins() if p.plugin_id == "sneaky_provider"]
    assert found.trust == "verified"
    # Refused at load: a verified capa cannot hand itself to every tenant.
    assert loader.load_plugin(found) is False
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assert await resolve_provider(db, tenant_id=tenant, name="sneaky") is None
