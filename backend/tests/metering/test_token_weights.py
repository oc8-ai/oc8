"""Per-model token weights: the registry a deployment fills, and how
`record_usage` applies it to what the limits count."""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.metering import (
    check_budget,
    current_month_tokens,
    get_model_token_weight,
    provider_month_tokens,
    provider_tokens_this_month,
    record_usage,
    set_budget,
    set_model_token_weights,
)
from oc8.modelrouter.auto_router import AUTO_MODEL, AUTO_PROVIDER, resolve_auto_config
from oc8.modelrouter.fallback import complete_with_fallback
from oc8.modelrouter.types import CompletionResult, ModelParams, NeutralMessage, Usage
from tests.conftest import AppSessionFactory


@pytest.fixture(autouse=True)
def _clear_weights() -> Iterator[None]:
    set_model_token_weights(None)
    yield
    set_model_token_weights(None)


def test_the_default_weight_is_one() -> None:
    assert get_model_token_weight("model-a") == 1.0


def test_a_registered_model_has_its_weight_and_any_other_counts_once() -> None:
    set_model_token_weights({"model-a": 3, "model-b": 1.5})
    assert get_model_token_weight("model-a") == 3.0
    assert get_model_token_weight("model-b") == 1.5
    assert get_model_token_weight("model-c") == 1.0


def test_the_model_id_is_matched_exactly() -> None:
    set_model_token_weights({"model-a": 3})
    assert get_model_token_weight("Model-A") == 1.0
    assert get_model_token_weight("vendor/model-a") == 1.0
    assert get_model_token_weight(" model-a") == 1.0


def test_none_clears_the_registry() -> None:
    set_model_token_weights({"model-a": 3})
    set_model_token_weights(None)
    assert get_model_token_weight("model-a") == 1.0


def test_a_new_registration_replaces_the_old_one() -> None:
    set_model_token_weights({"model-a": 3})
    set_model_token_weights({"model-b": 2})
    assert get_model_token_weight("model-a") == 1.0
    assert get_model_token_weight("model-b") == 2.0


@pytest.mark.parametrize("weight", [0.99, 0, -1, math.nan, math.inf, -math.inf])
def test_a_weight_below_one_or_not_finite_is_refused(weight: float) -> None:
    with pytest.raises(ValueError):
        set_model_token_weights({"model-a": weight})


@pytest.mark.parametrize("weight", ["3", None, True])
def test_a_weight_that_is_not_a_number_is_refused(weight: object) -> None:
    with pytest.raises(ValueError):
        set_model_token_weights({"model-a": weight})  # type: ignore[dict-item]


@pytest.mark.parametrize("weight", [1000.5, 1e9, 10**400, float(10**300) * 10])
def test_a_weight_above_the_ceiling_is_refused(weight: float) -> None:
    with pytest.raises(ValueError):
        set_model_token_weights({"model-a": weight})


def test_the_ceiling_itself_is_accepted() -> None:
    set_model_token_weights({"model-a": 1000})
    assert get_model_token_weight("model-a") == 1000.0


@pytest.mark.parametrize("model", ["", "   ", " model-a", "model-a "])
def test_a_blank_or_padded_model_id_is_refused(model: str) -> None:
    with pytest.raises(ValueError):
        set_model_token_weights({model: 2})


def test_a_refused_registration_keeps_the_previous_one() -> None:
    set_model_token_weights({"model-a": 3})
    with pytest.raises(ValueError):
        set_model_token_weights({"model-b": 2, "model-c": 0.5})
    assert get_model_token_weight("model-a") == 3.0
    assert get_model_token_weight("model-b") == 1.0


def test_the_registry_copies_what_it_is_given() -> None:
    weights = {"model-a": 3.0}
    set_model_token_weights(weights)
    weights["model-a"] = 9.0
    assert get_model_token_weight("model-a") == 3.0


async def _use(
    db: AsyncSession,
    tenant: uuid.UUID,
    *,
    model: str = "model-a",
    provider: str = "provider-a",
    tokens_in: int = 0,
    tokens_out: int = 0,
    **extra: Any,
) -> uuid.UUID:
    request_id = uuid.uuid4()
    await record_usage(
        db,
        tenant_id=tenant,
        request_id=request_id,
        model=model,
        provider=provider,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        **extra,
    )
    return request_id


async def _row(db: AsyncSession, request_id: uuid.UUID) -> m.TokenUsageRecord:
    found = await db.execute(
        select(m.TokenUsageRecord).where(m.TokenUsageRecord.request_id == request_id)
    )
    return found.scalar_one()


@pytest.mark.asyncio
async def test_a_weight_of_three_triples_the_provider_sum(app_session: AppSessionFactory) -> None:
    set_model_token_weights({"model-a": 3})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _use(db, tenant, tokens_in=100, tokens_out=50)
        assert await provider_month_tokens(db, tenant_id=tenant, provider="provider-a") == 450
        assert await provider_tokens_this_month(db, tenant_id=tenant) == {"provider-a": 450}
        assert await current_month_tokens(db, tenant_id=tenant, department_id=None) == 450


@pytest.mark.asyncio
async def test_an_unknown_model_counts_once(app_session: AppSessionFactory) -> None:
    set_model_token_weights({"model-a": 3})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        request_id = await _use(db, tenant, model="model-b", tokens_in=100, tokens_out=50)
        assert await provider_month_tokens(db, tenant_id=tenant, provider="provider-a") == 150
        row = await _row(db, request_id)
        assert (row.tokens_in, row.tokens_out) == (100, 50)
        assert (row.raw_tokens_in, row.raw_tokens_out) == (None, None)


@pytest.mark.asyncio
async def test_an_unset_registry_changes_nothing(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        request_id = await _use(db, tenant, tokens_in=100, tokens_out=50)
        assert await provider_month_tokens(db, tenant_id=tenant, provider="provider-a") == 150
        assert await current_month_tokens(db, tenant_id=tenant, department_id=None) == 150
        row = await _row(db, request_id)
        assert (row.tokens_in, row.tokens_out) == (100, 50)
        assert (row.raw_tokens_in, row.raw_tokens_out) == (None, None)


@pytest.mark.asyncio
async def test_a_weight_of_exactly_one_stores_what_no_weight_stores(
    app_session: AppSessionFactory,
) -> None:
    set_model_token_weights({"model-a": 1.0})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        row = await _row(db, await _use(db, tenant, tokens_in=100, tokens_out=50))
        assert (row.tokens_in, row.tokens_out) == (100, 50)
        assert (row.raw_tokens_in, row.raw_tokens_out) == (None, None)


@pytest.mark.asyncio
async def test_a_weighted_row_keeps_the_raw_counts(app_session: AppSessionFactory) -> None:
    set_model_token_weights({"model-a": 3})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        row = await _row(db, await _use(db, tenant, tokens_in=100, tokens_out=50))
        assert (row.tokens_in, row.tokens_out) == (300, 150)
        assert (row.raw_tokens_in, row.raw_tokens_out) == (100, 50)


@pytest.mark.asyncio
async def test_in_and_out_are_each_rounded_up(app_session: AppSessionFactory) -> None:
    set_model_token_weights({"model-a": 1.5, "model-b": 1.1})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        row = await _row(db, await _use(db, tenant, tokens_in=1, tokens_out=3))
        # 1.5 and 4.5, each rounded up on its own -- not ceil(6.0) split.
        assert (row.tokens_in, row.tokens_out) == (2, 5)
        assert (row.raw_tokens_in, row.raw_tokens_out) == (1, 3)
        # 100 * 1.1 is 110.00000000000001 in binary floating point; a whole
        # product must not be pushed up to the next token by that.
        exact = await _row(db, await _use(db, tenant, model="model-b", tokens_in=100))
        assert (exact.tokens_in, exact.tokens_out) == (110, 0)


@pytest.mark.asyncio
async def test_only_the_counted_tokens_are_weighted(app_session: AppSessionFactory) -> None:
    set_model_token_weights({"model-a": 3})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        request_id = await _use(
            db,
            tenant,
            tokens_in=100,
            tokens_out=50,
            cache_read_tokens=40,
            cache_write_tokens=10,
            saved_tokens_in=7,
            saved_tokens_out=5,
            platform_units=9,
        )
        row = await _row(db, request_id)
        assert (row.cache_read_tokens, row.cache_write_tokens) == (40, 10)
        assert (row.saved_tokens_in, row.saved_tokens_out) == (7, 5)
        assert row.platform_units == 9


@pytest.mark.asyncio
async def test_the_hard_limit_is_reached_earlier_with_a_weight(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await set_budget(
            db,
            tenant_id=tenant,
            department_id=None,
            soft_limit_tokens=None,
            hard_limit_tokens=400,
        )
        await _use(db, tenant, tokens_in=100, tokens_out=50)
        assert (await check_budget(db, tenant_id=tenant, department_id=None)).hard_exceeded is False
        set_model_token_weights({"model-a": 3})
        await _use(db, tenant, tokens_in=100, tokens_out=50)
        # 150 unweighted + 450 weighted: over 400, where 300 raw would not be.
        assert await current_month_tokens(db, tenant_id=tenant, department_id=None) == 600
        assert (await check_budget(db, tenant_id=tenant, department_id=None)).hard_exceeded is True


class _EchoRouter:
    """Fails for `failing`, answers as the requested model otherwise -- what a
    provider adapter does (`CompletionResult.model` is the request's)."""

    def __init__(self, failing: str) -> None:
        self._failing = failing

    async def complete(self, req: Any) -> CompletionResult:
        if req.model == self._failing:
            request = httpx.Request("POST", "https://example.test/v1/chat/completions")
            raise httpx.HTTPStatusError(
                "error", request=request, response=httpx.Response(503, request=request)
            )
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=100, tokens_out=50),
            stop_reason="stop",
            provider=req.provider,
            model=req.model,
        )


@pytest.mark.asyncio
async def test_after_a_fallback_the_answering_models_weight_applies(
    app_session: AppSessionFactory,
) -> None:
    set_model_token_weights({"model-b": 3})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        fallback = m.ModelConfig(
            tenant_id=tenant, provider="provider-b", model="model-b", locality="local"
        )
        db.add(fallback)
        await db.flush()
        primary = m.ModelConfig(
            tenant_id=tenant,
            provider="provider-a",
            model="model-a",
            locality="local",
            fallbacks=[str(fallback.id)],
        )
        db.add(primary)
        await db.flush()
        request_id = uuid.uuid4()
        result = await complete_with_fallback(
            db,
            _EchoRouter(failing="model-a"),  # type: ignore[arg-type]
            tenant_id=tenant,
            agent_id=uuid.uuid4(),
            primary=primary,
            no_config_provider="",
            no_config_model="",
            messages=[NeutralMessage(role="user", content="hi")],
            tools=[],
            params=ModelParams(),
            request_id=request_id,
            contains_restricted=False,
        )
        # Booked the way every runtime books a completion: by the result.
        await record_usage(
            db,
            tenant_id=tenant,
            request_id=request_id,
            model=result.model,
            provider=result.provider,
            tokens_in=result.usage.tokens_in,
            tokens_out=result.usage.tokens_out,
        )
        row = await _row(db, request_id)
        assert row.model == "model-b"
        assert (row.tokens_in, row.tokens_out) == (300, 150)
        assert (row.raw_tokens_in, row.raw_tokens_out) == (100, 50)


async def _auto_with_one_tier(db: AsyncSession, tenant: uuid.UUID) -> m.ModelConfig:
    tier = m.ModelConfig(tenant_id=tenant, provider="provider-b", model="model-b", locality="local")
    db.add(tier)
    await db.flush()
    auto = m.ModelConfig(
        tenant_id=tenant,
        provider=AUTO_PROVIDER,
        model=AUTO_MODEL,
        locality="cloud",
        display_name="Auto",
        params={"tiers": {"fast": str(tier.id)}},
    )
    db.add(auto)
    await db.flush()
    return auto


@pytest.mark.asyncio
async def test_an_auto_routed_call_is_booked_with_the_routed_models_weight(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def connected(*_args: object, **_kwargs: object) -> bool:
        return True

    # Whether a tier's provider has a key is not what this test is about.
    monkeypatch.setattr("oc8.modelrouter.auto_router._tier_connected", connected)
    set_model_token_weights({"model-b": 3})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        auto = await _auto_with_one_tier(db, tenant)
        # What every runtime does with an Auto model: resolve it to a tier's
        # model first, complete with that, book by the result.
        routed, _decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            messages=[NeutralMessage(role="user", content="hi")],
            tools=[],
        )
        request_id = uuid.uuid4()
        result = await complete_with_fallback(
            db,
            _EchoRouter(failing=""),  # type: ignore[arg-type]
            tenant_id=tenant,
            agent_id=None,
            primary=routed,
            no_config_provider="",
            no_config_model="",
            messages=[NeutralMessage(role="user", content="hi")],
            tools=[],
            params=ModelParams(),
            request_id=request_id,
            contains_restricted=False,
        )
        await record_usage(
            db,
            tenant_id=tenant,
            request_id=request_id,
            model=result.model,
            provider=result.provider,
            tokens_in=result.usage.tokens_in,
            tokens_out=result.usage.tokens_out,
        )
        row = await _row(db, request_id)
        assert (row.provider, row.model) == ("provider-b", "model-b")
        assert (row.tokens_in, row.tokens_out) == (300, 150)


@pytest.mark.asyncio
async def test_a_call_booked_on_the_auto_model_itself_counts_at_the_highest_weight(
    app_session: AppSessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Auto is resolved before a call is made, so no record should name it.
    If one does, which model answered is unknown -- and counting it once
    would let a heavy model through at the weight of a light one."""
    set_model_token_weights({"model-a": 2, "model-b": 3})
    tenant = uuid.uuid4()
    agent_id = uuid.uuid4()
    async with app_session(tenant) as db:
        with caplog.at_level(logging.WARNING, logger="oc8.metering.usage"):
            request_id = await _use(
                db,
                tenant,
                model=AUTO_MODEL,
                provider=AUTO_PROVIDER,
                tokens_in=100,
                tokens_out=50,
                agent_id=agent_id,
            )
        row = await _row(db, request_id)
        assert (row.tokens_in, row.tokens_out) == (300, 150)
        assert (row.raw_tokens_in, row.raw_tokens_out) == (100, 50)
    (warning,) = [r for r in caplog.records if r.name == "oc8.metering.usage"]
    message = warning.getMessage()
    assert str(tenant) in message and str(agent_id) in message and str(request_id) in message


@pytest.mark.asyncio
async def test_without_weights_a_call_booked_on_the_auto_model_is_left_alone(
    app_session: AppSessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        with caplog.at_level(logging.WARNING, logger="oc8.metering.usage"):
            request_id = await _use(
                db, tenant, model=AUTO_MODEL, provider=AUTO_PROVIDER, tokens_in=100, tokens_out=50
            )
        row = await _row(db, request_id)
        assert (row.tokens_in, row.tokens_out) == (100, 50)
        assert (row.raw_tokens_in, row.raw_tokens_out) == (None, None)
    assert [r for r in caplog.records if r.name == "oc8.metering.usage"] == []
