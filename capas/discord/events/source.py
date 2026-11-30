"""The `discord.message_received` event: core polls Discord with the bot
login the agent is fixed to and starts the agent for each new message
(`oc8.events.sources`).

Runs in the core process. Everything that knows Discord lives in
`mcp_bridge/api.py`, which is loaded here by its path under a name of its
own (`_load_api`): importing it as `mcp_bridge.api` would leave the generic
name `mcp_bridge` cached in the core process, where another capa's bridge
package of the same name could be handed ours (see `oc8.capas.loader`).

An agent may have several triggers on the event (one per channel, each with
its own rules). Core polls once for all of them: `api.merge` joins their
settings and `api.match` says which trigger a message is for; what a poll
does is described on `api.poll`, what the agent receives on
`api.render_summary`.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from oc8.events.sources import PolledEvent, PollResult

EVENT_TYPE = "discord.message_received"
CREDENTIAL_TYPE = "discord_bot"
_MODULE = "oc8_capa_discord_api"


def _load_api() -> ModuleType:
    loaded = sys.modules.get(_MODULE)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parents[1] / "mcp_bridge" / "api.py"
    spec = importlib.util.spec_from_file_location(_MODULE, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[_MODULE]
        raise
    return module


api = _load_api()


async def poll(
    login_fields: dict[str, str], event_config: dict[str, Any], cursor: dict[str, Any] | None
) -> PollResult:
    """Async HTTP throughout, each call with a timeout well below core's
    poll timeout: nothing here blocks the event loop."""
    # One connection pool for the whole poll, closed when it is done.
    async with api.Client.from_fields(login_fields) as client:
        next_cursor, events, skipped = await api.poll(client, event_config, cursor)
    if cursor is None:
        return PollResult(next_cursor=next_cursor)
    return PollResult(
        next_cursor=next_cursor, events=[PolledEvent(**e) for e in events], skipped=skipped
    )


async def channel_options(login_fields: dict[str, str]) -> list[dict[str, str]]:
    """The channels the bot can see, for the trigger's `channels` setting."""
    async with api.Client.from_fields(login_fields) as client:
        options: list[dict[str, str]] = await api.channel_options(client)
    return options


def register(contrib: Any) -> None:
    contrib.add_poller(
        EVENT_TYPE,
        poll,
        credential_type=CREDENTIAL_TYPE,
        merge=api.merge,
        match=api.match,
        check=api.check,
    )
    contrib.add_trigger_options("channels", channel_options)
