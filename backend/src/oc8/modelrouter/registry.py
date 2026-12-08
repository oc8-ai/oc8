"""Provider registry — which adapter serves which provider.

Adding a BUILT-IN provider = its adapter file + one ProviderEntry below. A
`model_adapter` PLUGIN contributes one instead, and is resolvable only by a
tenant that installed and enabled that plugin (``resolve_provider``).

The synchronous helpers (`canonical_provider`, `build_adapter`) see plugin
providers too, because the completion path has no db session. That is not a
hole: reaching them requires a ModelConfig row naming the provider, and the
write endpoint validates that name against the tenant-scoped list. The gate is
at configuration time, the same shape as `resolve_runtime` — the tenant check
happens first, then the implementation lookup is a plain map."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict

from sqlalchemy import select

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

from oc8.config import Settings, get_settings
from oc8.decide.types import DecisionAdapter
from oc8.modelrouter.adapters.anthropic import AnthropicAdapter
from oc8.modelrouter.adapters.chatgpt_subscription import ChatGptSubscriptionAdapter
from oc8.modelrouter.adapters.ollama import OllamaAdapter
from oc8.modelrouter.adapters.openai import OpenAIAdapter
from oc8.modelrouter.adapters.openai_compatible import OpenAICompatibleAdapter
from oc8.modelrouter.decision_adapters.compatible import CompatibleDecisionAdapter
from oc8.modelrouter.decision_adapters.typesafe import TYPESAFE_BASE_URL, TypeSafeAdapter
from oc8.modelrouter.reasoning_support import (
    anthropic_thinks,
    ollama_thinks,
    openai_compatible_thinks,
    openai_thinks,
)
from oc8.modelrouter.types import ModelAdapter
from oc8.oauth.openai_chatgpt_params import CHATGPT_BACKEND_BASE_URL


class ProviderInfo(TypedDict):
    canonical: str
    locality: str


@dataclass(frozen=True)
class ProviderEntry:
    canonical: str
    aliases: tuple[str, ...]
    locality: str
    factory: Callable[[Settings, str | None, str | None], ModelAdapter]
    available: Callable[[Settings, str | None], bool]
    #: Always `available` because there is nothing to check up front (a local
    #: server, a per-connection login), so only a tenant key or a model set up
    #: against it means the tenant actually uses it.
    always_available: bool = False
    #: Whether a model of this provider can think, as a bool for the whole
    #: provider or per model name (spec §6). Prefills a new model config's
    #: `supports_reasoning`; the admin can change it.
    supports_reasoning: bool | Callable[[str], bool] = False
    #: A service the platform operator runs for everyone (the bundled Whisper
    #: server): offered to every tenant while `available` without a capa
    #: install, and needing no tenant key even under strict BYOK, like ollama.
    #: Only a first-party capa may declare it (`oc8.capas.loader`).
    platform_hosted: bool = False


_PROVIDERS: tuple[ProviderEntry, ...] = (
    ProviderEntry(
        "anthropic",
        ("claude",),
        "cloud",
        lambda s, _b, key: AnthropicAdapter(
            key or s.anthropic_api_key, prompt_caching=s.anthropic_prompt_caching
        ),
        lambda s, key: bool(key or s.anthropic_api_key),
        supports_reasoning=anthropic_thinks,
    ),
    ProviderEntry(
        "openai",
        ("gpt",),
        "cloud",
        lambda s, _b, key: OpenAIAdapter(key or s.openai_api_key),
        lambda s, key: bool(key or s.openai_api_key),
        supports_reasoning=openai_thinks,
    ),
    ProviderEntry(
        "openai_compatible",
        ("mistral",),
        "cloud",
        lambda s, b, key: OpenAICompatibleAdapter(
            b or s.mistral_base_url, key or s.mistral_api_key
        ),
        lambda s, key: bool(key or s.mistral_api_key),
        supports_reasoning=openai_compatible_thinks,
    ),
    ProviderEntry(
        "openai_chatgpt",
        (),
        "cloud",
        lambda _s, b, key: ChatGptSubscriptionAdapter(
            base_url=b or CHATGPT_BACKEND_BASE_URL, api_key=key or ""
        ),
        # Unlike the other cloud providers there is no environment-wide key to
        # check: this one is authorised per connection by a ChatGPT login, so
        # it is offered to every tenant and the login decides whether it works.
        lambda _s, _key: True,
        always_available=True,
        supports_reasoning=True,
    ),
    ProviderEntry(
        "ollama",
        ("llama", "local"),
        "local",
        lambda s, _b, _key: OllamaAdapter(s.ollama_base_url),
        lambda s, _key: True,
        always_available=True,
        supports_reasoning=ollama_thinks,
    ),
)

_ALIAS_TO_CANONICAL: dict[str, str] = {
    alias: e.canonical for e in _PROVIDERS for alias in (e.canonical, *e.aliases)
}
_BY_CANONICAL: dict[str, ProviderEntry] = {e.canonical: e for e in _PROVIDERS}


def _plugin_entries() -> dict[str, ProviderEntry]:
    """Providers contributed by loaded plugins, keyed by canonical name.

    Process-wide by nature (a module import is). Entitlement is decided by
    `resolve_provider` / `available_provider_entries`, never here.
    """
    from oc8.capas.contributions import providers_for

    out: dict[str, ProviderEntry] = {}
    for plugin_id in _loaded_plugin_ids():
        out.update(providers_for(plugin_id))
    return out


def _loaded_plugin_ids() -> list[str]:
    from oc8.capas.discovery import discover_plugins
    from oc8.capas.loader import load_plugin

    ids: list[str] = []
    for discovered in discover_plugins():
        if discovered.type == "model_adapter" and load_plugin(discovered):
            ids.append(discovered.plugin_id)
    return ids


def canonical_provider(name: str) -> str | None:
    """Alias or canonical name (case-insensitive) -> canonical; None if unknown."""
    canonical = _ALIAS_TO_CANONICAL.get(name.lower())
    if canonical is not None:
        return canonical
    lowered = name.lower()
    for entry in _plugin_entries().values():
        if lowered in {entry.canonical.lower(), *(a.lower() for a in entry.aliases)}:
            return entry.canonical
    return None


def build_adapter(
    canonical: str, settings: Settings, base_url: str | None = None, api_key: str | None = None
) -> ModelAdapter:
    entry = _BY_CANONICAL.get(canonical) or _plugin_entries().get(canonical)
    if entry is None:
        raise KeyError(canonical)
    return entry.factory(settings, base_url, api_key)


@dataclass(frozen=True)
class DecisionProviderEntry:
    """A decision provider: answers typed questions (`oc8.decide`), never chats.

    Kept in its own table, apart from `_PROVIDERS`, so `canonical_provider`
    and `build_adapter` (the chat paths) can never resolve one."""

    canonical: str
    aliases: tuple[str, ...]
    #: Prefill for a new model's locality: always ``cloud``. A model becomes
    #: local only when an admin marks it so, and then, at save time and on
    #: every dispatch, its endpoint must be approved by the platform operator
    #: (OC8_DECISION_LOCAL_ENDPOINTS) and resolve only to private addresses.
    locality_default: str
    factory: Callable[[Settings, str | None, str | None], DecisionAdapter]
    available: Callable[[Settings, str | None], bool]
    #: Context cap in characters; ``decide()`` applies ``min(32000, cap)`` and
    #: flags `DecisionResult.context_truncated`. ``None``: no provider cap.
    max_context_chars: int | None = None
    #: A UI hint ("runs on your own server"). Never feeds the stored locality.
    self_hosted: bool = False
    #: The URL the adapter always calls, whatever base URL is stored. The
    #: locality guard judges this one, not the stored one.
    fixed_base_url: str | None = None


def _compatible_decision(_s: Settings, base_url: str | None, key: str | None) -> DecisionAdapter:
    if not base_url:
        raise ValueError("decision_compatible needs a base URL")
    return CompatibleDecisionAdapter(base_url, key or "")


DECISION_PROVIDERS: tuple[DecisionProviderEntry, ...] = (
    DecisionProviderEntry(
        "typesafe",
        ("jev",),
        "cloud",
        # Always TypeSafe's own URL, whatever base URL is stored, so the key
        # can never be sent anywhere else.
        lambda _s, _b, key: TypeSafeAdapter(key or "", TYPESAFE_BASE_URL),
        # No platform-wide key: a tenant brings its own TypeSafe key.
        lambda _s, key: bool(key),
        fixed_base_url=TYPESAFE_BASE_URL,
    ),
    DecisionProviderEntry(
        # A self-hosted server speaking Jev's API, e.g. Laya (laya-serve).
        "decision_compatible",
        ("laya",),
        "cloud",
        _compatible_decision,
        # Self-hosted servers may run without a key; the base URL is required.
        lambda _s, _key: True,
        # Laya truncates input past 512 tokens (English); 2000 characters
        # stays under that.
        max_context_chars=2000,
        self_hosted=True,
    ),
)

_DECISION_ALIAS_TO_CANONICAL: dict[str, str] = {
    alias: e.canonical for e in DECISION_PROVIDERS for alias in (e.canonical, *e.aliases)
}
_DECISION_BY_CANONICAL: dict[str, DecisionProviderEntry] = {
    e.canonical: e for e in DECISION_PROVIDERS
}


def canonical_decision_provider(name: str) -> str | None:
    """Alias or canonical decision provider name (case-insensitive) -> canonical."""
    return _DECISION_ALIAS_TO_CANONICAL.get(name.lower())


def decision_provider_entry(name: str) -> DecisionProviderEntry | None:
    canonical = canonical_decision_provider(name)
    return _DECISION_BY_CANONICAL.get(canonical) if canonical else None


def build_decision_adapter(
    name: str, settings: Settings, base_url: str | None = None, api_key: str | None = None
) -> DecisionAdapter:
    """Build the adapter for a decision provider (alias or canonical name).

    Raises `KeyError` for a name that is not a decision provider and
    `ValueError` when ``decision_compatible`` has no base URL."""
    entry = decision_provider_entry(name)
    if entry is None:
        raise KeyError(name)
    return entry.factory(settings, base_url, api_key)


def entry_supports_reasoning(entry: ProviderEntry, model: str) -> bool:
    """`entry`'s declaration for `model`. A capa's callable that raises reads
    as "cannot think": a bug in a plugin must not fail a model create or the
    0116 backfill."""
    declared = entry.supports_reasoning
    if isinstance(declared, bool):
        return declared
    try:
        return declared(model) is True
    except Exception:
        return False


def supports_reasoning_for(provider: str, model: str) -> bool:
    """Process-wide: built-ins plus every LOADED plugin, not tenant-scoped.
    Only for callers with no tenant in hand (migration 0116's backfill, the
    seed). A request path reads the model config's `supports_reasoning` instead."""
    canonical = canonical_provider(provider)
    if canonical is None:
        return False
    entry = _BY_CANONICAL.get(canonical) or _plugin_entries().get(canonical)
    return entry is not None and entry_supports_reasoning(entry, model)


def known_providers() -> list[ProviderInfo]:
    return [{"canonical": e.canonical, "locality": e.locality} for e in _PROVIDERS]


class ProviderAvailability(TypedDict):
    canonical: str
    locality: str
    available: bool


def provider_infos(
    settings: Settings,
    tenant_keys: dict[str, str] | None = None,
    entries: list[ProviderEntry] | None = None,
) -> list[ProviderAvailability]:
    """`entries` defaults to the built-ins. Pass a tenant-scoped list from
    `available_provider_entries` to include that tenant's plugin providers."""
    keys = tenant_keys or {}
    source = entries if entries is not None else list(_PROVIDERS)
    return [
        {
            "canonical": e.canonical,
            "locality": e.locality,
            "available": e.available(settings, keys.get(e.canonical)),
        }
        for e in source
    ]


async def _enabled_plugin_names(db: AsyncSession, tenant_id: uuid.UUID) -> set[str]:
    from oc8.models import Capa, CapaInstallation

    rows = (
        await db.execute(
            select(Capa.name)
            .join(CapaInstallation, CapaInstallation.capa_id == Capa.id)
            .where(
                Capa.tenant_id == tenant_id,
                CapaInstallation.tenant_id == tenant_id,
                CapaInstallation.status == "enabled",
            )
        )
    ).scalars()
    return set(rows)


async def available_provider_entries(
    db: AsyncSession, *, tenant_id: uuid.UUID
) -> list[ProviderEntry]:
    """Built-in providers plus those contributed by THIS tenant's enabled
    plugins. The only list a tenant may configure a model against."""
    from oc8.capas.contributions import providers_for
    from oc8.capas.discovery import find_plugin
    from oc8.capas.loader import load_plugin

    out = list(_PROVIDERS)
    for name in await _enabled_plugin_names(db, tenant_id):
        discovered = find_plugin(name)
        if discovered is None or not load_plugin(discovered):
            continue
        out.extend(providers_for(name).values())
    seen = {e.canonical for e in out}
    out.extend(e for e in _platform_hosted_entries() if e.canonical not in seen)
    return out


def _platform_hosted_entries() -> list[ProviderEntry]:
    """The platform's own services, offered to every tenant while available.
    The loader refuses a `platform_hosted` provider from any capa but a
    first-party one, so no tenant's install can widen this list."""
    settings = get_settings()
    return [
        e for e in _plugin_entries().values() if e.platform_hosted and e.available(settings, None)
    ]


def needs_tenant_key(canonical: str) -> bool:
    """Whether strict BYOK asks this provider for a tenant key: not ollama,
    not a platform-hosted service."""
    if canonical == "ollama":
        return False
    entry = _BY_CANONICAL.get(canonical) or _plugin_entries().get(canonical)
    return not (entry is not None and entry.platform_hosted)


#: The smallest context window a model may be recorded with. A chat
#: checkpoints at 40 % / 70 % of the window and replays the turns that fit;
#: below this the system prefix and one turn no longer fit, and every turn of
#: every chat on the model would checkpoint. 0 or None stays "not recorded".
MIN_CONTEXT_WINDOW = 4096


async def resolve_provider(
    db: AsyncSession, *, tenant_id: uuid.UUID, name: str
) -> ProviderEntry | None:
    """Tenant-scoped provider lookup by canonical name or alias. None means the
    tenant may not use it -- unknown and not-entitled are the same answer."""
    lowered = name.lower()
    for entry in await available_provider_entries(db, tenant_id=tenant_id):
        if lowered in {entry.canonical.lower(), *(a.lower() for a in entry.aliases)}:
            return entry
    return None


async def default_supports_reasoning(
    db: AsyncSession, *, tenant_id: uuid.UUID, provider: str, model: str
) -> bool:
    """What a new model config's "Can think" starts as: the declaration of the
    provider THIS tenant may configure (spec 2026-11-11 §6). Unknown or not
    entitled reads as False, the same answer as everywhere else here."""
    entry = await resolve_provider(db, tenant_id=tenant_id, name=provider)
    return entry is not None and entry_supports_reasoning(entry, model)
