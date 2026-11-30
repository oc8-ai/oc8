"""The default-Auto seam (`oc8.modelrouter.auto_defaults`).

A deployment that hosts the models (a hosted offering) registers a provider
that says which models make up a new organisation's Auto tiers; core creates
the rows. Community registers none, and nothing happens.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.config import get_settings
from oc8.modelrouter import auto_defaults
from oc8.modelrouter.auto_defaults import (
    AutoTierDefaults,
    DefaultTierModel,
    ensure_default_auto,
    get_default_auto_tiers,
    set_default_auto_tiers,
)
from oc8.modelrouter.auto_router import AUTO_MODEL, AUTO_PROVIDER, is_auto_config, tier_map
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_DEFAULTS = AutoTierDefaults(
    tiers={
        "fast": DefaultTierModel(provider="openai", model="gpt-fast", display_name="Fast"),
        "balanced": DefaultTierModel(
            provider="openai", model="gpt-balanced", context_window=128_000
        ),
        "strong": DefaultTierModel(
            provider="anthropic",
            model="claude-strong",
            display_name="Strong",
            supports_vision=True,
            supports_reasoning=True,
        ),
    },
    use_for_copilot=True,
)


@pytest.fixture(autouse=True)
def _no_provider_left_behind() -> Iterator[None]:
    yield
    set_default_auto_tiers(None)


@pytest.fixture(autouse=True)
def _platform_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cloud tiers can be called (a platform key), as on a deployment
    that hosts the models."""
    settings = get_settings()
    monkeypatch.setattr(settings, "anthropic_api_key", "sk-test", raising=False)
    monkeypatch.setattr(settings, "openai_api_key", "sk-test", raising=False)


def _register(defaults: AutoTierDefaults | None) -> list[uuid.UUID]:
    asked: list[uuid.UUID] = []

    async def provider(tenant_id: uuid.UUID) -> AutoTierDefaults | None:
        asked.append(tenant_id)
        return defaults

    set_default_auto_tiers(provider)
    return asked


async def _models(db: Any, tenant: uuid.UUID) -> list[m.ModelConfig]:
    rows = await db.execute(select(m.ModelConfig).where(m.ModelConfig.tenant_id == tenant))
    return list(rows.scalars().all())


async def test_without_a_provider_nothing_happens(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    assert get_default_auto_tiers() is None
    async with app_session(tenant) as db:
        assert await ensure_default_auto(db, tenant) is None
        assert await _models(db, tenant) == []


async def test_it_creates_the_tier_models_and_one_auto_config(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    asked = _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None and is_auto_config(auto)
        assert asked == [tenant]
        assert (auto.provider, auto.model, auto.display_name) == (
            AUTO_PROVIDER,
            AUTO_MODEL,
            "Auto",
        )
        assert auto.used_by_copilot is True

        by_id = {cfg.id: cfg for cfg in await _models(db, tenant)}
        assert len(by_id) == 4
        tiers = {name: by_id[cfg_id] for name, cfg_id in tier_map(auto).items()}
        assert set(tiers) == {"fast", "balanced", "strong"}

        fast, balanced, strong = tiers["fast"], tiers["balanced"], tiers["strong"]
        assert (fast.provider, fast.model, fast.display_name) == ("openai", "gpt-fast", "Fast")
        assert fast.locality == "cloud" and fast.params == {}
        assert fast.used_by_copilot is False and fast.chat_enabled is True
        assert balanced.params == {"context_window": 128_000}
        assert strong.params == {"supports_vision": True}
        assert strong.supports_reasoning is True
        assert strong.provider == "anthropic"


async def test_a_second_call_changes_nothing(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    asked = _register(_DEFAULTS)
    async with app_session(tenant) as db:
        first = await ensure_default_auto(db, tenant)
        assert first is not None
        before = {cfg.id for cfg in await _models(db, tenant)}
        assert await ensure_default_auto(db, tenant) is None
        assert {cfg.id for cfg in await _models(db, tenant)} == before
    # An organisation that has an Auto model is not even asked about.
    assert asked == [tenant]


async def test_an_auto_config_an_admin_set_up_is_left_alone(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        own = m.ModelConfig(
            tenant_id=tenant, provider="ollama", model="mine", locality="local", params={}
        )
        db.add(own)
        await db.flush()
        admins = m.ModelConfig(
            tenant_id=tenant,
            provider=AUTO_PROVIDER,
            model=AUTO_MODEL,
            locality="cloud",
            display_name="Our Auto",
            params={"tiers": {"fast": str(own.id)}, "cascade_verify": True},
        )
        db.add(admins)
        await db.flush()

        assert await ensure_default_auto(db, tenant) is None
        rows = await _models(db, tenant)
        assert {cfg.id for cfg in rows} == {own.id, admins.id}
        assert admins.params == {"tiers": {"fast": str(own.id)}, "cascade_verify": True}
        assert admins.display_name == "Our Auto"


async def test_a_model_the_tenant_already_has_is_reused_as_it_is(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        existing = m.ModelConfig(
            tenant_id=tenant,
            provider="openai",
            model="gpt-fast",
            locality="cloud",
            display_name="Our own name",
            params={"effort": "low"},
            used_by_copilot=True,
        )
        db.add(existing)
        await db.flush()

        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        assert tier_map(auto)["fast"] == existing.id
        assert existing.display_name == "Our own name"
        assert existing.params == {"effort": "low"}
        assert len(await _models(db, tenant)) == 4
        # The Copilot's model was somebody's choice: it stays.
        assert existing.used_by_copilot is True
        assert auto.used_by_copilot is False


async def test_the_copilot_flag_is_only_set_when_asked_for(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(AutoTierDefaults(tiers=_DEFAULTS.tiers, use_for_copilot=False))
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        assert not any(cfg.used_by_copilot for cfg in await _models(db, tenant))


async def test_a_provider_that_knows_nothing_for_the_tenant(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(None)
    async with app_session(tenant) as db:
        assert await ensure_default_auto(db, tenant) is None
        assert await _models(db, tenant) == []


async def test_a_failing_provider_is_logged_and_swallowed(
    app_session: AppSessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    tenant = uuid.uuid4()

    async def broken(tenant_id: uuid.UUID) -> AutoTierDefaults | None:
        raise RuntimeError("secret payload sk-123")

    set_default_auto_tiers(broken)
    async with app_session(tenant) as db:
        with caplog.at_level(logging.WARNING, logger="oc8.modelrouter.auto_defaults"):
            assert await ensure_default_auto(db, tenant) is None
        assert await _models(db, tenant) == []
    assert str(tenant) in caplog.text
    assert "RuntimeError" in caplog.text
    # The provider's message may carry its payload.
    assert "sk-123" not in caplog.text


async def test_a_slow_provider_is_given_up_on(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant = uuid.uuid4()
    assert auto_defaults.DEFAULT_AUTO_TIMEOUT_S == 3.0
    monkeypatch.setattr(auto_defaults, "DEFAULT_AUTO_TIMEOUT_S", 0.05)

    async def slow(tenant_id: uuid.UUID) -> AutoTierDefaults | None:
        await asyncio.sleep(1.0)
        return _DEFAULTS

    set_default_auto_tiers(slow)
    async with app_session(tenant) as db:
        with caplog.at_level(logging.WARNING, logger="oc8.modelrouter.auto_defaults"):
            assert await ensure_default_auto(db, tenant) is None
        assert await _models(db, tenant) == []
    assert str(tenant) in caplog.text and "timed out" in caplog.text


@pytest.mark.parametrize(
    ("tiers", "why"),
    [
        ({}, "at least one"),
        ({"turbo": DefaultTierModel(provider="openai", model="x")}, "unknown auto tier"),
        (
            {
                "fast": DefaultTierModel(provider="openai", model="ok"),
                "strong": DefaultTierModel(provider="no_such_provider", model="x"),
            },
            "unknown provider",
        ),
        ({"fast": DefaultTierModel(provider="auto", model="router")}, "another auto model"),
        ({"fast": DefaultTierModel(provider="openai", model="  ")}, "model"),
        (
            {"fast": DefaultTierModel(provider="openai", model="x", locality="moon")},
            "locality",
        ),
        (
            {"fast": DefaultTierModel(provider="openai", model="x", context_window=512)},
            "context window",
        ),
    ],
)
async def test_defaults_the_api_would_refuse_create_nothing(
    app_session: AppSessionFactory,
    caplog: pytest.LogCaptureFixture,
    tiers: dict[str, DefaultTierModel],
    why: str,
) -> None:
    """All or nothing: one bad tier and the tenant gets no half-built Auto."""
    tenant = uuid.uuid4()
    _register(AutoTierDefaults(tiers=tiers))
    async with app_session(tenant) as db:
        with caplog.at_level(logging.WARNING, logger="oc8.modelrouter.auto_defaults"):
            assert await ensure_default_auto(db, tenant) is None
        assert await _models(db, tenant) == []
    assert str(tenant) in caplog.text
    assert why in caplog.text


async def test_a_speech_model_is_never_a_tier(
    app_session: AppSessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """The tenant's own row for the same provider and model is a speech model:
    the API refuses it as a tier, so does this."""
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        speech = m.ModelConfig(
            tenant_id=tenant,
            provider="openai",
            model="gpt-fast",
            locality="cloud",
            params={"capability": "speech_to_text"},
            chat_enabled=False,
        )
        db.add(speech)
        await db.flush()
        with caplog.at_level(logging.WARNING, logger="oc8.modelrouter.auto_defaults"):
            auto = await ensure_default_auto(db, tenant)
        # A chat model of the same name is created next to it instead.
        assert auto is not None
        assert tier_map(auto)["fast"] != speech.id


async def test_an_auto_model_nobody_can_call_does_not_become_the_copilots(
    app_session: AppSessionFactory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The models are created -- an admin only has to add the key -- but the
    Copilot is not pointed at a model that cannot answer."""
    settings = get_settings()
    monkeypatch.setattr(settings, "anthropic_api_key", "", raising=False)
    monkeypatch.setattr(settings, "openai_api_key", "", raising=False)
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        with caplog.at_level(logging.INFO, logger="oc8.modelrouter.auto_defaults"):
            auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        assert len(await _models(db, tenant)) == 4
        assert not any(cfg.used_by_copilot for cfg in await _models(db, tenant))
    assert str(tenant) in caplog.text and "none of its tiers is connected" in caplog.text


async def test_it_takes_a_tenant_lock_before_it_looks_for_an_auto_model(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two calls for one tenant at once (creation and a backfill) must not
    both find "no Auto model yet" and create one each."""
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        seen: list[str] = []
        real = db.execute

        async def spy(statement: Any, *args: Any, **kw: Any) -> Any:
            seen.append(str(statement))
            return await real(statement, *args, **kw)

        monkeypatch.setattr(db, "execute", spy)
        assert await ensure_default_auto(db, tenant) is not None
    lock = next(i for i, sql in enumerate(seen) if "pg_advisory_xact_lock" in sql)
    first_look = next(i for i, sql in enumerate(seen) if "model_config" in sql)
    assert lock < first_look
