"""The choices of a trigger setting that come from the connection
(`TriggerConfigField.options_from`): the folders of a mailbox, the channels a
bot can see.

A capa registers an option source by name from its `event_sources` entry
point (`contrib.add_trigger_options(name, source)`); core and tests can
register one directly with `register_option_source`. While a person edits a
trigger, the editor asks for a setting's choices and core calls the source
with the login the agent is fixed to for the capa's tools -- the same login,
resolved the same way, as the poller gets.

Core keeps the answer small and cheap: one call may take
`OPTIONS_TIMEOUT_SECONDS`, at most `TRIGGER_OPTIONS_MAX` choices are kept,
each cut to what the setting can store, an answer is reused for
`OPTIONS_TTL_SECONDS` per login (a failure for `FAILURE_TTL_SECONDS`), and
no database session is held while the far system is asked (`prepare`, then
`ask`). A source that fails, takes too long or
answers nonsense gives no choices and `available = False`; the editor then
takes a typed value, which the save checks like any other. Nothing a source
says is trusted as more than a suggestion: the value saved is validated
against the declaration, never against this list.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.capas.manifest import (
    TRIGGER_CONFIG_VALUE_MAX,
    TRIGGER_LIST_ITEM_MAX,
    TRIGGER_OPTIONS_MAX,
    TriggerConfigField,
)

if TYPE_CHECKING:
    from oc8.events.sources import LoginTarget, PolledEventSpec

logger = logging.getLogger(__name__)

#: Seconds one option source call may take.
OPTIONS_TIMEOUT_SECONDS: float = 15.0
#: Seconds an answer is reused for the same login and source.
OPTIONS_TTL_SECONDS: float = 60.0
#: Seconds a failure is remembered.
FAILURE_TTL_SECONDS: float = 30.0
_LABEL_MAX = 200
_CACHE_MAX = 500

#: `async (login_fields) -> [{"value": str, "label": str}, ...]`. A source
#: that declares a `tenant_id` keyword is also told the organisation asking.
OptionSource = Callable[[dict[str, str]], Awaitable[Any]]


@dataclass(frozen=True)
class SettingOptions:
    #: `(value, label)`, in the source's order.
    options: list[tuple[str, str]] = field(default_factory=list)
    #: False when the source could not be asked or failed: type the value.
    available: bool = True
    #: True when the source offered more than was kept.
    truncated: bool = False


_SOURCES: dict[tuple[str, str], OptionSource] = {}
_cache: dict[tuple[Any, ...], tuple[float, SettingOptions]] = {}


def register_option_source(source: str, name: str, fn: OptionSource) -> None:
    if not source or not name or not callable(fn):
        raise ValueError("an option source needs a capa, a name and a callable")
    _SOURCES[(source, name)] = fn


def clear_cache() -> None:
    _cache.clear()


def _option_source(source: str, name: str) -> OptionSource | None:
    found = _SOURCES.get((source, name))
    if found is not None:
        return found
    from oc8.capas.contributions import trigger_options_for
    from oc8.capas.discovery import find_plugin
    from oc8.capas.loader import load_plugin

    discovered = find_plugin(source)
    if discovered is None or not load_plugin(discovered):
        return None
    contributed = trigger_options_for(source).get(name)
    return contributed  # type: ignore[return-value]


def _one_line(text: str, limit: int) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:limit]


def bounded(raw: Any, *, value_max: int) -> SettingOptions:
    """What a source answered, as choices a setting can store: a list of
    `{"value", "label"}` with a non-empty string value no longer than
    `value_max`; anything else is left out, repeats too. Raises `ValueError`
    when the answer is no list at all."""
    if not isinstance(raw, list):
        raise ValueError("an option source answers with a list")
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    truncated = False
    for item in raw:
        if not isinstance(item, dict):
            continue
        value = item.get("value")
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > value_max:
            continue
        value = value.strip()
        if value in seen:
            continue
        if len(out) >= TRIGGER_OPTIONS_MAX:
            truncated = True
            break
        seen.add(value)
        label = item.get("label")
        out.append((value, _one_line(label, _LABEL_MAX) if isinstance(label, str) else ""))
    return SettingOptions(options=out, truncated=truncated)


@dataclass(frozen=True)
class Question:
    """A source to ask, with everything read from the database already:
    asking it needs no session (`ask`)."""

    source: OptionSource
    login: dict[str, str]
    cache_key: tuple[Any, ...]
    value_max: int
    name: str
    #: The organisation asking; handed to a source that declares a
    #: `tenant_id` keyword (its own state, kept per organisation).
    tenant_id: uuid.UUID | None = None


def _takes_tenant(fn: Callable[..., Any]) -> bool:
    try:
        return "tenant_id" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


async def prepare(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    event_source: str,
    event_type: str,
    key: str,
    creator: uuid.UUID | None = None,
) -> Question | SettingOptions | None:
    """Everything the database knows for the choices of the setting `key` of
    the polled event, read through the login the agent is fixed to for the
    event capa's tools (the organisation's, or `creator`'s own as
    `fixed_login` allows): a `Question` for `ask`, the answer itself when it
    is known already (cached, or nobody to ask), or None when the event or
    the setting does not exist or takes no options from the connection."""
    from oc8.events.sources import fixed_login, polled_event_spec

    spec = await polled_event_spec(db, event_source, event_type)
    if spec is None or spec.tool_key is None:
        return None
    declared = next((item for item in spec.config if item.key == key), None)
    if declared is None or not declared.options_from:
        return None
    target = await fixed_login(db, agent_id, spec.tool_key, creator=creator)
    return await _question(db, tenant_id, spec, declared, key, target, creator)


async def prepare_for_login(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    target: LoginTarget,
    event_source: str,
    event_type: str,
    key: str,
    owner: uuid.UUID | None = None,
) -> Question | SettingOptions | None:
    """`prepare` for a login named directly instead of through an agent: the
    hire wizard, where the agent does not exist yet but the login it will be
    fixed to is chosen. The caller has checked that the asker may use
    `target` (the organisation's for the department hired into, or `owner`'s
    own)."""
    from oc8.events.sources import polled_event_spec

    spec = await polled_event_spec(db, event_source, event_type)
    if spec is None or spec.tool_key is None:
        return None
    declared = next((item for item in spec.config if item.key == key), None)
    if declared is None or not declared.options_from:
        return None
    return await _question(db, tenant_id, spec, declared, key, target, owner)


async def _question(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    spec: PolledEventSpec,
    declared: TriggerConfigField,
    key: str,
    target: LoginTarget | None,
    owner: uuid.UUID | None,
) -> Question | SettingOptions:
    from oc8.events.sources import _login_fields

    source = _option_source(spec.source, declared.options_from)
    if source is None or target is None:
        return SettingOptions(available=False)
    cache_key = (tenant_id, target.kind, target.id, spec.source, declared.options_from, key)
    cached = _cache.get(cache_key)
    if cached is not None and time.monotonic() < cached[0]:
        return cached[1]
    try:
        login, _secrets = await _login_fields(db, tenant_id, target, spec, {}, owner=owner)
    except Exception as exc:  # the login cannot be used right now
        logger.warning("option source %s: no login (%s)", spec.source, type(exc).__name__)
        return SettingOptions(available=False)
    return Question(
        source=source,
        login=login,
        cache_key=cache_key,
        value_max=TRIGGER_LIST_ITEM_MAX if declared.kind == "list" else TRIGGER_CONFIG_VALUE_MAX,
        name=f"{spec.source}/{declared.options_from}",
        tenant_id=tenant_id,
    )


async def ask(question: Question) -> SettingOptions:
    """Ask the source. Holds no database session: the caller ends its
    transaction first, so a slow far system never keeps a connection busy.
    A failure is an answer too (`available = False`), remembered for
    `FAILURE_TTL_SECONDS` so an editor opened again does not hammer a source
    that is down."""
    try:
        asked = (
            question.source(question.login, tenant_id=question.tenant_id)  # type: ignore[call-arg]
            if question.tenant_id is not None and _takes_tenant(question.source)
            else question.source(question.login)
        )
        raw = await asyncio.wait_for(asked, timeout=OPTIONS_TIMEOUT_SECONDS)
        result = bounded(raw, value_max=question.value_max)
        ttl = OPTIONS_TTL_SECONDS
    except Exception as exc:  # the editor falls back to a typed value
        # The class only: a source's own words may quote the login.
        logger.warning("option source %s failed (%s)", question.name, type(exc).__name__)
        result = SettingOptions(available=False)
        ttl = FAILURE_TTL_SECONDS
    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[question.cache_key] = (time.monotonic() + ttl, result)
    return result


async def setting_options(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    event_source: str,
    event_type: str,
    key: str,
    creator: uuid.UUID | None = None,
) -> SettingOptions | None:
    """`prepare` and `ask` in one, for a caller whose session may stay open
    (a test, a script). The API ends its transaction between the two."""
    prepared = await prepare(
        db,
        tenant_id=tenant_id,
        agent_id=agent_id,
        event_source=event_source,
        event_type=event_type,
        key=key,
        creator=creator,
    )
    return await ask(prepared) if isinstance(prepared, Question) else prepared
