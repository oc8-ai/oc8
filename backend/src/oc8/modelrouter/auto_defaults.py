"""The Auto model a deployment gives a new organisation.

An Auto model needs tiers, and tiers need models. Community cannot know which
models an installation has, so a new organisation starts without any and an
admin sets Auto up on the Models page. A deployment that hosts the models (a
hosted offering) does know: it registers a provider at startup, in every
process that creates organisations, and `ensure_default_auto` creates the tier
models and one Auto model from what it returns. `create_tenant` calls it for
every new organisation; a deployment may also call it itself for one that
existed before. With no provider registered nothing happens.

The provider only says WHICH models; core creates the rows, by the rules the
models API applies (a provider the organisation may use, cloud|local, the
smallest context window, what a tier may point at). Defaults that break one
create nothing at all.

What an admin set up is never touched: an organisation that has an Auto model
-- any, also one it changed or made itself -- is skipped before the provider
is even asked, a chat model it already has for a tier's provider and model is
used as it is, and the Copilot's model is only set when none was chosen.

The provider has a 3 s budget (`DEFAULT_AUTO_TIMEOUT_S`). A slower call, one
that raises, or defaults that are refused are logged with the organisation's
id and given up on: creating an organisation never fails for it.

The provider is awaited INSIDE the transaction that creates the organisation,
before it is committed. It must answer from what it is given (the id) and its
own data: looking the organisation up through a session of its own finds
nothing yet, and waits on nothing only because it finds nothing.

Calls for one organisation are serialised by an advisory transaction lock, so
its creation and a backfill running at the same moment create one Auto model,
not two. The Auto model becomes the Copilot's only if at least one of its
tiers can be called right now (a key is there); otherwise the models are
created unflagged and the log says so.

Re-applying the defaults (`refresh_default_auto`). A deployment whose
default tiers change calls it for an organisation it already has. It updates
only an Auto model core created and nobody edited since, which is what the
marker in the Auto model's `params["defaults"]` says:
`{"created_by_defaults": true, "hash": <sha256>}`, the hash over the tiers
core applied (per tier: the tier model's id, provider and model id). The
models API removes the marker on any edit of the Auto model, also one that
sets what was there already, and a tier model an admin pointed at another
provider or model no longer matches the hash. Without a matching marker the
Auto model is the admin's and is skipped unasked -- also a default Auto model
created before the marker existed: whether it was changed since cannot be
known, and nothing is guessed. An update sets the tiers and nothing else: the
Copilot flag stays where it is, the Auto model's other settings stay, and a
model no tier points at any more is kept (an agent may use it). The Auto
model is read again and locked after the provider answered, so an edit saved
in the meantime is kept. An organisation without an Auto model gets one, also
when an admin deleted it on purpose: nothing records that. A skip carries a
reason (`SkipReason`), which `refresh_default_auto_outcome` returns.

Not done here, because the models API does neither: no audit event is written
for the created rows, and model and display names have no length limit.

Modelled on `oc8.licensing.plan.set_plan_info_provider`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.modelrouter.auto_router import (
    AUTO_MODEL,
    AUTO_PROVIDER,
    TIER_ORDER,
    AutoRouterError,
    _tier_connected,
    check_auto_tier_targets,
    tier_map,
)
from oc8.modelrouter.registry import (
    MIN_CONTEXT_WINDOW,
    default_supports_reasoning,
    resolve_provider,
)
from oc8.modelrouter.speech import chat_capable

logger = logging.getLogger(__name__)

#: Seconds `ensure_default_auto` waits for the provider before it gives up.
DEFAULT_AUTO_TIMEOUT_S = 3.0


@dataclass(frozen=True)
class DefaultTierModel:
    """One model a tier points at, as an admin would add it on the Models
    page. `provider` is a provider the organisation may use (built in, or
    from a plugin enabled for it), by canonical name or alias; the key it
    needs is resolved as for any model (the organisation's, else the
    platform's). `supports_reasoning` None takes the provider's own
    declaration for the model; `context_window` None leaves it unrecorded
    (the default window applies)."""

    provider: str
    model: str
    display_name: str | None = None
    locality: str = "cloud"
    supports_vision: bool = False
    supports_reasoning: bool | None = None
    context_window: int | None = None


@dataclass(frozen=True)
class AutoTierDefaults:
    """An organisation's default Auto model: `tiers` maps `fast`, `balanced`
    and/or `strong` (at least one) to a model. `use_for_copilot` makes the
    Auto model the Copilot's -- unless the organisation already chose one."""

    tiers: Mapping[str, DefaultTierModel] = field(default_factory=dict)
    use_for_copilot: bool = True
    display_name: str = "Auto"


type DefaultAutoTiersProvider = Callable[[uuid.UUID], Awaitable[AutoTierDefaults | None]]

_provider: DefaultAutoTiersProvider | None = None


def set_default_auto_tiers(provider: DefaultAutoTiersProvider | None) -> None:
    """Register (or, with None, clear) the provider `ensure_default_auto`
    asks for an organisation's default Auto tiers. It is called with the
    organisation's id and returns None when it has none for it."""
    global _provider
    _provider = provider


def get_default_auto_tiers() -> DefaultAutoTiersProvider | None:
    return _provider


class _Refused(Exception):
    """The defaults break a rule of the models API."""


async def _has_auto(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    row = await db.execute(
        select(m.ModelConfig.id)
        .where(m.ModelConfig.tenant_id == tenant_id, m.ModelConfig.provider == AUTO_PROVIDER)
        .limit(1)
    )
    return row.first() is not None


async def _checked(
    db: AsyncSession, tenant_id: uuid.UUID, defaults: AutoTierDefaults
) -> dict[str, tuple[str, DefaultTierModel]]:
    """tier -> (canonical provider, model), or `_Refused`. Everything is
    checked before the first row is written."""
    out: dict[str, tuple[str, DefaultTierModel]] = {}
    for raw_name, tier in defaults.tiers.items():
        name = str(raw_name).strip().lower()
        if name not in TIER_ORDER:
            raise _Refused(f"unknown auto tier {raw_name!r}; expected one of {TIER_ORDER}")
        if tier.provider.strip().lower() == AUTO_PROVIDER:
            raise _Refused(f"auto tier {name!r} must not point at another auto model")
        entry = await resolve_provider(db, tenant_id=tenant_id, name=tier.provider.strip())
        if entry is None:
            raise _Refused(f"auto tier {name!r}: unknown provider: {tier.provider}")
        if not tier.model.strip():
            raise _Refused(f"auto tier {name!r} names no model")
        if tier.locality not in ("cloud", "local"):
            raise _Refused(f"auto tier {name!r}: locality must be cloud|local")
        if tier.context_window and tier.context_window < MIN_CONTEXT_WINDOW:
            raise _Refused(
                f"auto tier {name!r}: context window must be at least {MIN_CONTEXT_WINDOW} tokens"
            )
        out[name] = (entry.canonical, tier)
    if not out:
        raise _Refused("auto tiers must map at least one of fast|balanced|strong")
    return out


async def _tier_model(
    db: AsyncSession, tenant_id: uuid.UUID, canonical: str, tier: DefaultTierModel
) -> m.ModelConfig:
    """The organisation's chat model for this provider and model: the one it
    has, untouched, else a new one."""
    model = tier.model.strip()
    existing = (
        await db.execute(
            select(m.ModelConfig)
            .where(
                m.ModelConfig.tenant_id == tenant_id,
                m.ModelConfig.provider == canonical,
                m.ModelConfig.model == model,
                chat_capable(),
            )
            .order_by(m.ModelConfig.created_at, m.ModelConfig.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    params: dict[str, object] = {}
    if tier.supports_vision:
        params["supports_vision"] = True
    if tier.context_window:
        params["context_window"] = int(tier.context_window)
    supports = (
        tier.supports_reasoning
        if tier.supports_reasoning is not None
        else await default_supports_reasoning(
            db, tenant_id=tenant_id, provider=canonical, model=model
        )
    )
    cfg = m.ModelConfig(
        tenant_id=tenant_id,
        provider=canonical,
        model=model,
        locality=tier.locality,
        display_name=tier.display_name,
        params=params,
        supports_reasoning=supports,
    )
    db.add(cfg)
    await db.flush()
    return cfg


#: The key in an Auto model's params that says core created it from the
#: deployment's defaults (see the module docstring).
DEFAULTS_MARKER_KEY = "defaults"


async def _tiers_hash(db: AsyncSession, tenant_id: uuid.UUID, tiers: Mapping[str, Any]) -> str:
    """sha256 over what the tiers point at: per tier the tier model's id, its
    provider and its model id, as they are in the database now. A tier whose
    model is gone hashes as such, so it never matches what core applied."""
    spec: dict[str, list[str | None]] = {}
    for name in sorted(str(n) for n in tiers):
        cfg: m.ModelConfig | None = None
        try:
            # Read anew, not from the session: the hash is checked again
            # after the provider was awaited, to see what was saved meanwhile.
            cfg = await db.get(m.ModelConfig, uuid.UUID(str(tiers[name])), populate_existing=True)
        except ValueError:
            pass
        if cfg is not None and cfg.tenant_id != tenant_id:
            cfg = None
        spec[name] = [
            str(tiers[name]),
            cfg.provider if cfg is not None else None,
            cfg.model if cfg is not None else None,
        ]
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


async def _marker(
    db: AsyncSession, tenant_id: uuid.UUID, tiers: Mapping[str, str]
) -> dict[str, Any]:
    return {"created_by_defaults": True, "hash": await _tiers_hash(db, tenant_id, tiers)}


async def _is_untouched_default(db: AsyncSession, auto: m.ModelConfig) -> bool:
    """Whether `auto` is core's own: it carries the marker, and its tiers
    still are what core applied."""
    params = auto.params or {}
    marker = params.get(DEFAULTS_MARKER_KEY)
    if not isinstance(marker, dict) or marker.get("created_by_defaults") is not True:
        return False
    tiers = params.get("tiers")
    if not isinstance(tiers, dict) or not tiers:
        return False
    return bool(marker.get("hash") == await _tiers_hash(db, auto.tenant_id, tiers))


async def _tiers(
    db: AsyncSession, tenant_id: uuid.UUID, defaults: AutoTierDefaults
) -> dict[str, str]:
    """tier -> model config id for `defaults`, creating the tier models the
    organisation does not have yet, or `_Refused`."""
    checked = await _checked(db, tenant_id, defaults)
    tiers: dict[str, str] = {}
    for name in TIER_ORDER:
        if name in checked:
            canonical, tier = checked[name]
            tiers[name] = str((await _tier_model(db, tenant_id, canonical, tier)).id)
    try:
        await check_auto_tier_targets(db, tenant_id, tiers)
    except AutoRouterError as exc:
        raise _Refused(str(exc)) from exc
    return tiers


async def _create(
    db: AsyncSession, tenant_id: uuid.UUID, defaults: AutoTierDefaults
) -> m.ModelConfig:
    tiers = await _tiers(db, tenant_id, defaults)
    auto = m.ModelConfig(
        tenant_id=tenant_id,
        provider=AUTO_PROVIDER,
        model=AUTO_MODEL,
        locality="cloud",
        display_name=defaults.display_name.strip() or "Auto",
        credential_id=None,
        params={"tiers": tiers, DEFAULTS_MARKER_KEY: await _marker(db, tenant_id, tiers)},
    )
    db.add(auto)
    await db.flush()
    if defaults.use_for_copilot:
        chosen = await db.execute(
            select(m.ModelConfig.id)
            .where(m.ModelConfig.tenant_id == tenant_id, m.ModelConfig.used_by_copilot.is_(True))
            .limit(1)
        )
        if chosen.first() is not None:
            return auto
        # The check the router makes before it picks a tier. An Auto model
        # none of whose tiers can be called (no key yet) would leave the
        # Copilot without an answer; the models are there for when it can.
        connected = False
        for cfg_id in tiers.values():
            cfg = await db.get(m.ModelConfig, uuid.UUID(cfg_id))
            if cfg is not None and await _tier_connected(db, cfg, tenant_id=tenant_id):
                connected = True
                break
        if not connected:
            logger.info(
                "default auto model for tenant %s is not the Copilot's: "
                "none of its tiers is connected yet",
                tenant_id,
            )
            return auto
        # Single-select, as the models API keeps it.
        await db.execute(
            update(m.ModelConfig)
            .where(m.ModelConfig.tenant_id == tenant_id, m.ModelConfig.id != auto.id)
            .values(used_by_copilot=False)
        )
        auto.used_by_copilot = True
        await db.flush()
    return auto


async def _lock(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """One at a time per organisation: its creation, a backfill and a refresh
    must not both find "no Auto model yet", nor update the same one. Held to
    the end of the caller's transaction."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"default-auto:{tenant_id}"},
    )


async def _ask(
    provider: DefaultAutoTiersProvider, tenant_id: uuid.UUID
) -> tuple[AutoTierDefaults | None, SkipReason | None]:
    """The provider's defaults for the organisation, or None and why: it has
    none, failed or took longer than `DEFAULT_AUTO_TIMEOUT_S`."""
    try:
        defaults = await asyncio.wait_for(provider(tenant_id), timeout=DEFAULT_AUTO_TIMEOUT_S)
    except TimeoutError:
        logger.warning("default auto tiers provider timed out for tenant %s", tenant_id)
        return None, "provider_timeout"
    except Exception as exc:
        # The type only: the provider's message may carry its payload.
        logger.warning(
            "default auto tiers provider failed for tenant %s: %s", tenant_id, type(exc).__name__
        )
        return None, "provider_error"
    return defaults, None if defaults is not None else "provider_none"


async def ensure_default_auto(db: AsyncSession, tenant_id: uuid.UUID) -> m.ModelConfig | None:
    """Give `tenant_id` the deployment's default Auto model, once.

    Returns the Auto model it created, or None when it created nothing: no
    provider is registered, the organisation already has an Auto model, the
    provider has no defaults for it, failed or took too long, or its defaults
    were refused. Never raises for any of these. add/flush only, inside a
    savepoint -- the caller owns the transaction, and a refusal leaves no
    half-built rows in it.
    """
    provider = _provider
    if provider is None:
        return None
    try:
        async with db.begin_nested():
            await _lock(db, tenant_id)
            if await _has_auto(db, tenant_id):
                return None
            defaults, _why = await _ask(provider, tenant_id)
            if defaults is None:
                return None
            try:
                async with db.begin_nested():
                    auto = await _create(db, tenant_id, defaults)
            except _Refused as exc:
                logger.warning("default auto tiers refused for tenant %s: %s", tenant_id, exc)
                return None
        logger.info("created the default auto model for tenant %s", tenant_id)
        return auto
    except Exception as exc:
        logger.warning(
            "default auto model not created for tenant %s: %s", tenant_id, type(exc).__name__
        )
        return None


type RefreshResult = Literal["created", "updated", "unchanged", "skipped"]

#: Why a refresh was skipped. `provider_error`, `provider_timeout` and
#: `db_error` may pass, so a caller can try again; the others stay as they
#: are until something is changed: a provider is registered or has defaults
#: for the organisation (`provider_missing`, `provider_none`), its defaults
#: are corrected (`refused`), or -- `admin_owned`, `several_autos` -- never,
#: unless an admin removes their Auto model.
type SkipReason = Literal[
    "provider_missing",
    "provider_none",
    "provider_error",
    "provider_timeout",
    "admin_owned",
    "several_autos",
    "refused",
    "db_error",
]


@dataclass(frozen=True)
class RefreshOutcome:
    """What `refresh_default_auto_outcome` did: `result`, with `reason` set
    exactly when it is `"skipped"`, and the Auto model it created or
    updated (None when nothing was written)."""

    result: RefreshResult
    reason: SkipReason | None = None
    auto_id: uuid.UUID | None = None


def _skipped(tenant_id: uuid.UUID, reason: SkipReason) -> RefreshOutcome:
    # The organisation's own Auto model is the expected case, not a fault.
    level = logging.INFO if reason in ("admin_owned", "several_autos") else logging.WARNING
    logger.log(level, "default auto model not refreshed for tenant %s: %s", tenant_id, reason)
    return RefreshOutcome("skipped", reason)


async def _autos(db: AsyncSession, tenant_id: uuid.UUID, *, lock: bool) -> list[m.ModelConfig]:
    """The organisation's Auto models (two at most: more than one is all a
    caller needs to know). `lock` reads them anew and holds them FOR UPDATE
    to the end of the transaction, so the models API cannot save one between
    the check and the write."""
    stmt = (
        select(m.ModelConfig)
        .where(m.ModelConfig.tenant_id == tenant_id, m.ModelConfig.provider == AUTO_PROVIDER)
        .order_by(m.ModelConfig.created_at, m.ModelConfig.id)
        .limit(2)
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return list((await db.execute(stmt)).scalars().all())


async def _ownership(db: AsyncSession, autos: list[m.ModelConfig]) -> SkipReason | None:
    """Why these Auto models must not be touched, or None: there is none, or
    the one there is core's own and untouched."""
    if len(autos) > 1:
        return "several_autos"
    if autos and not await _is_untouched_default(db, autos[0]):
        return "admin_owned"
    return None


async def refresh_default_auto(db: AsyncSession, tenant_id: uuid.UUID) -> RefreshResult:
    """Re-apply the deployment's default Auto tiers to `tenant_id`.

    - `"created"`: the organisation had no Auto model and got the default
      one, exactly as `ensure_default_auto` creates it (unflagged when an
      admin already chose the Copilot's model). This includes an
      organisation whose admin DELETED the Auto model: nothing records that
      it was removed on purpose, so a refresh gives it back.
    - `"updated"`: its Auto model is core's own and untouched, and its tiers
      were set to the provider's. Tier models it lacked were created; none
      was deleted; the Copilot flag was not moved.
    - `"unchanged"`: as above, and the tiers already were the provider's.
    - `"skipped"`: nothing was written. No provider is registered; the Auto
      model is an admin's (made or edited by one, or created before core
      marked its own); the organisation has several Auto models; or the
      provider has no defaults for it, failed, took too long, or its
      defaults were refused. `refresh_default_auto_outcome` says which.

    An edit an admin saves while the provider is being asked wins: the Auto
    model is read again, and locked, after the provider answered.

    Never raises for any of these. add/flush only, inside a savepoint, under
    the same advisory lock as `ensure_default_auto` -- the caller owns the
    transaction and commits it.
    """
    return (await refresh_default_auto_outcome(db, tenant_id)).result


async def refresh_default_auto_outcome(db: AsyncSession, tenant_id: uuid.UUID) -> RefreshOutcome:
    """`refresh_default_auto`, with the reason of a skip (`SkipReason`,
    logged too) and the id of the Auto model that was written."""
    provider = _provider
    if provider is None:
        return _skipped(tenant_id, "provider_missing")
    try:
        async with db.begin_nested():
            await _lock(db, tenant_id)
            # An admin's Auto model is skipped before the provider is asked.
            owned = await _ownership(db, await _autos(db, tenant_id, lock=False))
            if owned is not None:
                return _skipped(tenant_id, owned)
            defaults, why = await _ask(provider, tenant_id)
            if defaults is None:
                return _skipped(tenant_id, why or "provider_none")
            # The provider may have taken seconds, and the advisory lock does
            # not hold the models API back: read again, now locked, and only
            # write to what still is core's own.
            autos = await _autos(db, tenant_id, lock=True)
            owned = await _ownership(db, autos)
            if owned is not None:
                return _skipped(tenant_id, owned)
            try:
                async with db.begin_nested():
                    if not autos:
                        auto = await _create(db, tenant_id, defaults)
                        result: RefreshResult = "created"
                    else:
                        auto = autos[0]
                        result = await _apply(db, auto, defaults)
            except _Refused as exc:
                logger.warning("default auto tiers refused for tenant %s: %s", tenant_id, exc)
                return _skipped(tenant_id, "refused")
        if result == "unchanged":
            return RefreshOutcome(result)
        logger.info("%s the default auto model for tenant %s", result, tenant_id)
        return RefreshOutcome(result, auto_id=auto.id)
    except Exception as exc:
        logger.warning(
            "default auto model not refreshed for tenant %s: %s", tenant_id, type(exc).__name__
        )
        return _skipped(tenant_id, "db_error")


async def _apply(
    db: AsyncSession, auto: m.ModelConfig, defaults: AutoTierDefaults
) -> Literal["updated", "unchanged"]:
    """Point core's own Auto model at `defaults`' tiers. Only the tiers and
    the marker change."""
    tiers = await _tiers(db, auto.tenant_id, defaults)
    if {name: uuid.UUID(cfg_id) for name, cfg_id in tiers.items()} == tier_map(auto):
        return "unchanged"
    # jsonb: replaced whole, or SQLAlchemy never notices the mutation.
    auto.params = {
        **(auto.params or {}),
        "tiers": tiers,
        DEFAULTS_MARKER_KEY: await _marker(db, auto.tenant_id, tiers),
    }
    await db.flush()
    return "updated"
