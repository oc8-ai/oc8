"""`refresh_default_auto`: re-applying the deployment's default Auto tiers.

Only an Auto model core created and nobody edited since is updated; anything
an admin made or changed is left alone and reported as skipped."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.main import create_app
from oc8.modelrouter import auto_defaults
from oc8.modelrouter.auto_defaults import (
    AutoTierDefaults,
    ensure_default_auto,
    refresh_default_auto,
    set_default_auto_tiers,
)
from oc8.modelrouter.auto_router import AUTO_MODEL, AUTO_PROVIDER, tier_map

# The defaults, the provider double and the fixtures (registered provider
# cleared, tiers callable) of the seam's own tests.
from tests.conftest import AppSessionFactory
from tests.modelrouter.test_auto_defaults import (  # noqa: F401
    _DEFAULTS,
    _no_provider_left_behind,
    _platform_keys,
    _register,
)

_FAST = _DEFAULTS.tiers["fast"]
#: The same defaults with another model on the fast tier.
_CHANGED = AutoTierDefaults(
    tiers={**_DEFAULTS.tiers, "fast": replace(_FAST, model="model-fast-2", display_name=None)},
    use_for_copilot=True,
)


async def _models(db: Any, tenant: uuid.UUID) -> dict[uuid.UUID, m.ModelConfig]:
    rows = await db.execute(select(m.ModelConfig).where(m.ModelConfig.tenant_id == tenant))
    return {cfg.id: cfg for cfg in rows.scalars().all()}


async def _auto(db: Any, tenant: uuid.UUID) -> m.ModelConfig:
    (auto,) = [c for c in (await _models(db, tenant)).values() if c.provider == AUTO_PROVIDER]
    return auto


async def test_without_a_provider_it_is_skipped(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assert await refresh_default_auto(db, tenant) == "skipped"
        assert await _models(db, tenant) == {}


async def test_without_an_auto_model_it_creates_one(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        assert await refresh_default_auto(db, tenant) == "created"
        auto = await _auto(db, tenant)
        assert set(tier_map(auto)) == {"fast", "balanced", "strong"}
        assert auto.used_by_copilot is True
        assert len(await _models(db, tenant)) == 4
        # It is core's own, so the next refresh may update it.
        assert await refresh_default_auto(db, tenant) == "unchanged"


async def test_it_creates_an_unflagged_one_beside_a_copilot_model_an_admin_chose(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        chosen = m.ModelConfig(
            tenant_id=tenant,
            provider=_FAST.provider,
            model="model-chosen",
            locality="cloud",
            params={},
            used_by_copilot=True,
        )
        db.add(chosen)
        await db.flush()
        assert await refresh_default_auto(db, tenant) == "created"
        assert (await _auto(db, tenant)).used_by_copilot is False
        assert chosen.used_by_copilot is True


async def test_an_untouched_default_auto_with_the_same_tiers_is_unchanged(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    asked = _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        params = dict(auto.params)
        before = set(await _models(db, tenant))
        assert await refresh_default_auto(db, tenant) == "unchanged"
        assert auto.params == params
        assert set(await _models(db, tenant)) == before
    assert asked == [tenant, tenant]


async def test_an_untouched_default_auto_gets_the_providers_new_tiers(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        old = tier_map(auto)
        _register(_CHANGED)
        assert await refresh_default_auto(db, tenant) == "updated"

        models = await _models(db, tenant)
        new = tier_map(auto)
        assert new["fast"] != old["fast"]
        assert models[new["fast"]].model == "model-fast-2"
        assert (new["balanced"], new["strong"]) == (old["balanced"], old["strong"])
        # The model the tier no longer points at stays: an agent may use it.
        assert old["fast"] in models and len(models) == 5
        assert auto.used_by_copilot is True
        # Still core's own.
        assert await refresh_default_auto(db, tenant) == "unchanged"
        _register(_DEFAULTS)
        assert await refresh_default_auto(db, tenant) == "updated"
        assert tier_map(auto) == old
        assert len(await _models(db, tenant)) == 5


async def test_a_tier_the_provider_no_longer_names_is_dropped(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        _register(AutoTierDefaults(tiers={"fast": _FAST}))
        assert await refresh_default_auto(db, tenant) == "updated"
        assert set(tier_map(auto)) == {"fast"}
        assert len(await _models(db, tenant)) == 4


async def test_the_other_settings_of_the_auto_model_survive_an_update(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        # Written by the router itself as it learns, not by an admin.
        auto.params = {**auto.params, "preference_learned": [{"tier": "fast"}]}
        await db.flush()
        _register(_CHANGED)
        assert await refresh_default_auto(db, tenant) == "updated"
        assert auto.params["preference_learned"] == [{"tier": "fast"}]
        assert auto.display_name == "Auto"


async def test_an_auto_model_an_admin_made_is_skipped_unasked(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    asked = _register(_CHANGED)
    async with app_session(tenant) as db:
        own = m.ModelConfig(
            tenant_id=tenant, provider=_FAST.provider, model="model-own", locality="cloud"
        )
        db.add(own)
        await db.flush()
        params = {"tiers": {"fast": str(own.id)}}
        admins = m.ModelConfig(
            tenant_id=tenant,
            provider=AUTO_PROVIDER,
            model=AUTO_MODEL,
            locality="cloud",
            display_name="Our Auto",
            params=params,
        )
        db.add(admins)
        await db.flush()
        assert await refresh_default_auto(db, tenant) == "skipped"
        assert admins.params == params
        assert len(await _models(db, tenant)) == 2
    assert asked == []


async def test_a_default_auto_from_before_the_marker_is_skipped(
    app_session: AppSessionFactory,
) -> None:
    """Earlier releases created the default Auto without saying so. Whether
    an admin changed it since cannot be known, so it counts as theirs."""
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        auto.params = {"tiers": auto.params["tiers"]}
        await db.flush()
        _register(_CHANGED)
        assert await refresh_default_auto(db, tenant) == "skipped"
        assert set(auto.params) == {"tiers"}


async def test_tiers_changed_behind_the_marker_are_skipped(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        tiers = dict(auto.params["tiers"])
        tiers["fast"] = tiers["balanced"]
        auto.params = {**auto.params, "tiers": tiers}
        await db.flush()
        _register(_CHANGED)
        assert await refresh_default_auto(db, tenant) == "skipped"
        assert auto.params["tiers"] == tiers


async def test_a_tier_model_an_admin_pointed_elsewhere_is_skipped(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        fast = (await _models(db, tenant))[tier_map(auto)["fast"]]
        fast.model = "model-admin-picked"
        await db.flush()
        _register(_CHANGED)
        assert await refresh_default_auto(db, tenant) == "skipped"
        assert tier_map(auto)["fast"] == fast.id


async def test_a_copilot_model_an_admin_chose_keeps_the_flag_through_an_update(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None and auto.used_by_copilot is True
        strong = (await _models(db, tenant))[tier_map(auto)["strong"]]
        # What the models API does when an admin picks another Copilot model.
        auto.used_by_copilot = False
        strong.used_by_copilot = True
        await db.flush()
        _register(_CHANGED)
        assert await refresh_default_auto(db, tenant) == "updated"
        assert (await _models(db, tenant))[tier_map(auto)["fast"]].model == "model-fast-2"
        assert auto.used_by_copilot is False
        assert strong.used_by_copilot is True


@pytest.mark.parametrize("failure", ["none", "raises", "slow"])
async def test_a_provider_without_an_answer_is_skipped(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        params = dict(auto.params)

        async def provider(_tenant_id: uuid.UUID) -> AutoTierDefaults | None:
            if failure == "raises":
                raise RuntimeError("down")
            if failure == "slow":
                await asyncio.sleep(1)
            return None

        monkeypatch.setattr(auto_defaults, "DEFAULT_AUTO_TIMEOUT_S", 0.05)
        set_default_auto_tiers(provider)
        assert await refresh_default_auto(db, tenant) == "skipped"
        assert auto.params == params
        assert len(await _models(db, tenant)) == 4


async def test_refused_tiers_are_skipped_and_leave_nothing_behind(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        params = dict(auto.params)
        _register(
            AutoTierDefaults(
                tiers={
                    "fast": replace(_FAST, model="model-fast-2"),
                    "strong": replace(_FAST, provider="no-such-provider"),
                }
            )
        )
        assert await refresh_default_auto(db, tenant) == "skipped"
        assert auto.params == params
        assert len(await _models(db, tenant)) == 4


async def test_an_admins_edit_of_the_default_auto_makes_it_theirs(
    app_session: AppSessionFactory,
) -> None:
    """Even an edit that sets what was there already: the admin has taken the
    Auto model over, and it is never overwritten again."""
    tenant = uuid.uuid4()
    _register(_DEFAULTS)
    async with app_session(tenant) as db:
        auto = await ensure_default_auto(db, tenant)
        assert auto is not None
        auto_id = auto.id
        tiers = dict(auto.params["tiers"])
        await db.commit()

    token = get_identity_provider().mint(tenant_id=tenant, subject="u", role="org_admin")
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            r = await client.patch(
                f"/api/v1/models/{auto_id}",
                json={"provider": AUTO_PROVIDER, "model": AUTO_MODEL, "autoTiers": tiers},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text

    _register(_CHANGED)
    async with app_session(tenant) as db:
        assert await refresh_default_auto(db, tenant) == "skipped"
        assert (await _auto(db, tenant)).params["tiers"] == tiers
