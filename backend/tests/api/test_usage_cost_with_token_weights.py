"""A token weight changes what the limits count, never what a call cost.

Every cost figure (GET /usage, GET /usage/export, the reconciliation's own
side) is price x the provider's token counts; the token figures beside it are
the counted ones, the same number the budget shows."""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8 import models as m
from oc8.api.v1.reconciliation import _oc8_calculated_cost_for_day
from oc8.auth import get_identity_provider
from oc8.main import create_app
from oc8.metering import record_usage, set_model_token_weights
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

# 100 prompt tokens (40 read from the cache, 10 written to it) and 50
# completion tokens at 10 / 30 per million: 50*10 + 40*10*0.1 + 10*10*1.25
# + 50*30 micros.
_COST = round(50 * 10.0 + 40 * 10.0 * 0.1 + 10 * 10.0 * 1.25 + 50 * 30.0)


@pytest.fixture(autouse=True)
def _clear_weights() -> Iterator[None]:
    set_model_token_weights(None)
    yield
    set_model_token_weights(None)


def _headers(tenant: uuid.UUID) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="u", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _book(
    app_session: AppSessionFactory, *, weight: float | None, legacy: bool = False
) -> tuple[uuid.UUID, str]:
    """One priced call for a new organisation. `legacy` writes the row as
    every release before token weights did: no raw columns at all."""
    tenant = uuid.uuid4()
    # The price table is not tenant-scoped; a provider of its own keeps this
    # test's price away from every other test's.
    provider = f"provider-{uuid.uuid4().hex[:8]}"
    if weight is not None:
        set_model_token_weights({"model-a": weight})
    async with app_session(tenant) as db:
        db.add(
            m.ModelPrice(
                provider=provider,
                model_pattern="model-a",
                price_in_usd_per_1m=10.0,
                price_out_usd_per_1m=30.0,
            )
        )
        if legacy:
            db.add(
                m.TokenUsageRecord(
                    tenant_id=tenant,
                    request_id=uuid.uuid4(),
                    model="model-a",
                    provider=provider,
                    tokens_in=100,
                    tokens_out=50,
                    cache_read_tokens=40,
                    cache_write_tokens=10,
                )
            )
        else:
            await record_usage(
                db,
                tenant_id=tenant,
                request_id=uuid.uuid4(),
                model="model-a",
                provider=provider,
                tokens_in=100,
                tokens_out=50,
                cache_read_tokens=40,
                cache_write_tokens=10,
            )
        await db.commit()
    return tenant, provider


async def _usage_row(tenant: uuid.UUID) -> dict[str, int]:
    async with _http() as http:
        resp = await http.get("/api/v1/usage?group_by=department", headers=_headers(tenant))
    assert resp.status_code == 200, resp.text
    (row,) = resp.json()
    return row  # type: ignore[no-any-return]


async def _export_row(tenant: uuid.UUID) -> dict[str, object]:
    async with _http() as http:
        resp = await http.get("/api/v1/usage/export?format=jsonl", headers=_headers(tenant))
    assert resp.status_code == 200, resp.text
    (line,) = resp.text.splitlines()
    return json.loads(line)  # type: ignore[no-any-return]


async def test_usage_costs_the_same_with_a_weight_as_without(
    app_session: AppSessionFactory,
) -> None:
    plain = await _usage_row((await _book(app_session, weight=None))[0])
    weighted = await _usage_row((await _book(app_session, weight=3))[0])
    assert plain["providerCostMicros"] == weighted["providerCostMicros"] == _COST
    # The token figures are the counted ones -- what the budget shows.
    assert (plain["tokensIn"], plain["tokensOut"]) == (100, 50)
    assert (weighted["tokensIn"], weighted["tokensOut"]) == (300, 150)
    assert (weighted["cacheReadTokens"], weighted["cacheWriteTokens"]) == (40, 10)


async def test_a_row_from_before_token_weights_costs_what_it_did(
    app_session: AppSessionFactory,
) -> None:
    tenant, provider = await _book(app_session, weight=None, legacy=True)
    # A weight registered later does not reach back into what was booked.
    set_model_token_weights({"model-a": 3})
    row = await _usage_row(tenant)
    assert row["providerCostMicros"] == _COST
    assert (row["tokensIn"], row["tokensOut"]) == (100, 50)
    exported = await _export_row(tenant)
    assert exported["costMicros"] == _COST
    assert (exported["rawTokensIn"], exported["rawTokensOut"]) == (100, 50)
    async with app_session(tenant) as db:
        today = dt.datetime.now(tz=dt.UTC).date()
        assert (
            await _oc8_calculated_cost_for_day(db, tenant_id=tenant, provider=provider, day=today)
            == _COST
        )


async def test_the_export_lists_counted_and_raw_tokens_and_costs_the_raw_ones(
    app_session: AppSessionFactory,
) -> None:
    tenant, _provider = await _book(app_session, weight=3)
    row = await _export_row(tenant)
    assert (row["tokensIn"], row["tokensOut"]) == (300, 150)
    assert (row["rawTokensIn"], row["rawTokensOut"]) == (100, 50)
    assert row["costMicros"] == _COST

    async with _http() as http:
        resp = await http.get("/api/v1/usage/export?format=csv", headers=_headers(tenant))
    assert resp.status_code == 200, resp.text
    header, values = list(csv.reader(io.StringIO(resp.text)))
    # Next to the counted columns, so a sheet reads them side by side.
    at = header.index("tokensOut")
    assert header[at + 1 : at + 3] == ["rawTokensIn", "rawTokensOut"]
    cells = dict(zip(header, values, strict=True))
    assert (cells["tokensIn"], cells["rawTokensIn"]) == ("300", "100")
    assert (cells["tokensOut"], cells["rawTokensOut"]) == ("150", "50")
    assert cells["costMicros"] == str(_COST)


async def test_an_unweighted_export_row_repeats_its_tokens_as_raw(
    app_session: AppSessionFactory,
) -> None:
    tenant, _provider = await _book(app_session, weight=None)
    row = await _export_row(tenant)
    assert (row["tokensIn"], row["tokensOut"]) == (100, 50)
    assert (row["rawTokensIn"], row["rawTokensOut"]) == (100, 50)


async def test_the_reconciliation_costs_the_same_with_a_weight_as_without(
    app_session: AppSessionFactory,
) -> None:
    today = dt.datetime.now(tz=dt.UTC).date()
    costs = []
    for weight in (None, 3):
        tenant, provider = await _book(app_session, weight=weight)
        async with app_session(tenant) as db:
            costs.append(
                await _oc8_calculated_cost_for_day(
                    db, tenant_id=tenant, provider=provider, day=today
                )
            )
    assert costs == [_COST, _COST]
