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
each cut to what the setting can store, and an answer is reused for
`OPTIONS_TTL_SECONDS` per login. A source that fails, takes too long or
answers nonsense gives no choices and `available = False`; the editor then
takes a typed value, which the save checks like any other. Nothing a source
says is trusted as more than a suggestion: the value saved is validated
against the declaration, never against this list.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.capas.manifest import (
    TRIGGER_CONFIG_VALUE_MAX,
    TRIGGER_LIST_ITEM_MAX,
    TRIGGER_OPTIONS_MAX,
)

logger = logging.getLogger(__name__)

#: Seconds one option source call may take.
OPTIONS_TIMEOUT_SECONDS: float = 15.0
#: Seconds an answer is reused for the same login and source.
OPTIONS_TTL_SECONDS: float = 60.0
_LABEL_MAX = 200
_CACHE_MAX = 500

#: `async (login_fields) -> [{"value": str, "label": str}, ...]`.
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
    """The choices of the setting `key` of the polled event, read through the
    login the agent is fixed to for the event capa's tools (the organisation's,
    or `creator`'s own as `fixed_login` allows). None when the event or the
    setting does not exist or takes no options from the connection."""
    from oc8.events.sources import _login_fields, fixed_login, polled_event_spec

    spec = await polled_event_spec(db, event_source, event_type)
    if spec is None or spec.tool_key is None:
        return None
    declared = next((item for item in spec.config if item.key == key), None)
    if declared is None or not declared.options_from:
        return None
    source = _option_source(event_source, declared.options_from)
    target = await fixed_login(db, agent_id, spec.tool_key, creator=creator)
    if source is None or target is None:
        return SettingOptions(available=False)
    cache_key = (tenant_id, target.kind, target.id, event_source, declared.options_from, key)
    now = time.monotonic()
    cached = _cache.get(cache_key)
    if cached is not None and now - cached[0] < OPTIONS_TTL_SECONDS:
        return cached[1]
    value_max = TRIGGER_LIST_ITEM_MAX if declared.kind == "list" else TRIGGER_CONFIG_VALUE_MAX
    try:
        login, _secrets = await _login_fields(db, tenant_id, target, spec, {}, owner=creator)
        raw = await asyncio.wait_for(source(login), timeout=OPTIONS_TIMEOUT_SECONDS)
        result = bounded(raw, value_max=value_max)
    except Exception as exc:  # the editor falls back to a typed value
        # The class only: a source's own words may quote the login.
        logger.warning(
            "option source %s/%s failed (%s)",
            event_source,
            declared.options_from,
            type(exc).__name__,
        )
        return SettingOptions(available=False)
    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[cache_key] = (now, result)
    return result
