"""Shared fixtures for the discord capa: a fake Discord HTTP API behind an
`httpx.MockTransport`, and the capa's own modules. No test reaches the
network: every request the capa makes is answered here, and one to any other
address fails the test.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TOKEN = "MTk4-bot-token.s3cr3t-value"
BOT_ID = "900000000000000001"
GUILD = "800000000000000001"
SUPPORT = "700000000000000001"
SALES = "700000000000000002"
THREAD = "700000000000000050"
DM = "600000000000000001"
ANN = "500000000000000001"
BOB = "500000000000000002"
OTHER_BOT = "500000000000000099"


def _evict() -> None:
    """Drop this capa's generic top-level packages from `sys.modules`, so a
    sibling capa's `mcp_bridge` never answers our import and ours is never
    left behind for theirs."""
    for name in [
        n
        for n in sys.modules
        if n in {"mcp_bridge", "events", "credential"}
        or n.startswith(("mcp_bridge.", "events.", "credential."))
    ]:
        del sys.modules[name]


def _import_capa() -> dict[str, ModuleType]:
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    try:
        import credential
        import events.source as source
        from mcp_bridge import __main__ as bridge
        from mcp_bridge import api, tools
    finally:
        sys.path.remove(str(PLUGIN_ROOT))
        _evict()
    return {
        "api": api,
        "tools": tools,
        "bridge": bridge,
        "source": source,
        "credential": credential,
        # The copy the core-process modules load by file path.
        "core_api": source.api,
    }


_CAPA = _import_capa()


@pytest.fixture
def discord_api() -> ModuleType:
    return _CAPA["api"]


@pytest.fixture
def discord_core_api() -> ModuleType:
    """`mcp_bridge/api.py` as the poller and the connection test see it."""
    return _CAPA["core_api"]


@pytest.fixture
def discord_tools() -> ModuleType:
    return _CAPA["tools"]


@pytest.fixture
def discord_bridge() -> ModuleType:
    return _CAPA["bridge"]


@pytest.fixture
def discord_source() -> ModuleType:
    return _CAPA["source"]


@pytest.fixture
def discord_credential() -> ModuleType:
    return _CAPA["credential"]


def user(user_id: str, name: str, *, bot: bool = False) -> dict[str, Any]:
    return {"id": user_id, "username": name.lower(), "global_name": name, "bot": bot}


class FakeDiscord:
    """Just enough of Discord's HTTP API: one bot on one server with two
    text channels, a thread under the first and a direct-message channel."""

    def __init__(self) -> None:
        self.token = TOKEN
        self.bot = user(BOT_ID, "Helper", bot=True)
        self.users = {
            ANN: user(ANN, "Ann"),
            BOB: user(BOB, "Bob"),
            OTHER_BOT: user(OTHER_BOT, "Feed", bot=True),
            BOT_ID: self.bot,
        }
        self.channels: dict[str, dict[str, Any]] = {
            SUPPORT: {"id": SUPPORT, "type": 0, "name": "support", "guild_id": GUILD},
            SALES: {"id": SALES, "type": 0, "name": "sales", "guild_id": GUILD, "position": 1},
            THREAD: {
                "id": THREAD,
                "type": 11,
                "name": "printer",
                "guild_id": GUILD,
                "parent_id": SUPPORT,
            },
            DM: {"id": DM, "type": 1, "recipients": [self.users[ANN]]},
        }
        self.dm_of = {ANN: DM}
        self.messages: dict[str, list[dict[str, Any]]] = {c: [] for c in self.channels}
        self.files: dict[str, bytes] = {}
        self.reactions: list[tuple[str, str, str]] = []
        self.uploads: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        #: Answers handed out before the real one, per "METHOD path" (regex).
        self.scripted: list[tuple[str, httpx.Response]] = []
        self._next = 1000

    # --- test set-up ------------------------------------------------------

    def post(
        self,
        channel: str,
        author: str,
        text: str,
        *,
        mention_bot: bool = False,
        attachments: list[dict[str, Any]] | None = None,
        **extra: Any,
    ) -> str:
        self._next += 1
        message_id = str(100000000000000000 + self._next)
        self.messages[channel].append(
            {
                "id": message_id,
                "channel_id": channel,
                "type": 0,
                "author": self.users[author],
                "content": text,
                "timestamp": "2026-11-30T10:00:00+00:00",
                "edited_timestamp": None,
                "mentions": [self.bot] if mention_bot else [],
                "attachments": attachments or [],
                **extra,
            }
        )
        return message_id

    def script(self, pattern: str, response: httpx.Response) -> None:
        self.scripted.append((pattern, response))

    def calls(self, pattern: str) -> list[httpx.Request]:
        return [
            r
            for r in self.requests
            if re.fullmatch(pattern, f"{r.method} {r.url.path.removeprefix('/api/v10')}")
        ]

    # --- the API ----------------------------------------------------------

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host in ("cdn.discordapp.com", "media.discordapp.net"):
            data = self.files.get(request.url.path)
            return httpx.Response(200, content=data) if data is not None else httpx.Response(404)
        assert request.url.host == "discord.com", f"unexpected host {request.url.host}"
        path = request.url.path.removeprefix("/api/v10")
        key = f"{request.method} {path}"
        for index, (pattern, response) in enumerate(self.scripted):
            if re.fullmatch(pattern, key):
                del self.scripted[index]
                return response
        if request.headers.get("Authorization") != f"Bot {self.token}":
            return httpx.Response(401, json={"message": "401: Unauthorized", "code": 0})
        return self._route(request, path)

    def _route(self, request: httpx.Request, path: str) -> httpx.Response:
        method = request.method
        if (method, path) == ("GET", "/users/@me"):
            return httpx.Response(200, json=self.bot)
        if (method, path) == ("GET", "/users/@me/guilds"):
            return httpx.Response(200, json=[{"id": GUILD, "name": "Acme"}])
        if (method, path) == ("POST", "/users/@me/channels"):
            recipient = json.loads(request.content)["recipient_id"]
            if recipient not in self.dm_of:
                return httpx.Response(403, json={"message": "Cannot send", "code": 50007})
            return httpx.Response(200, json={"id": self.dm_of[recipient], "type": 1})
        if found := re.fullmatch(r"/users/(\d+)", path):
            known = self.users.get(found.group(1))
            if known is None:
                return httpx.Response(404, json={"message": "Unknown User", "code": 10013})
            return httpx.Response(200, json=known)
        if found := re.fullmatch(r"/guilds/(\d+)/channels", path):
            listed = [c for c in self.channels.values() if c.get("guild_id") == found.group(1)]
            return httpx.Response(200, json=[c for c in listed if c["type"] not in (10, 11, 12)])
        if found := re.fullmatch(r"/guilds/(\d+)/threads/active", path):
            threads = [
                c
                for c in self.channels.values()
                if c.get("guild_id") == found.group(1) and c["type"] in (10, 11, 12)
            ]
            return httpx.Response(200, json={"threads": threads, "members": []})
        if found := re.fullmatch(r"/channels/(\d+)", path):
            channel = self.channels.get(found.group(1))
            if channel is None:
                return httpx.Response(404, json={"message": "Unknown Channel", "code": 10003})
            return httpx.Response(200, json=channel)
        if found := re.fullmatch(r"/channels/(\d+)/messages", path):
            channel_id = found.group(1)
            if channel_id not in self.messages:
                return httpx.Response(403, json={"message": "Missing Access", "code": 50001})
            if method == "GET":
                return self._list(request, channel_id)
            return self._create(request, channel_id)
        if found := re.fullmatch(r"/channels/(\d+)/messages/(\d+)", path):
            channel_id, message_id = found.groups()
            stored = self.messages.get(channel_id, [])
            message = next((m for m in stored if m["id"] == message_id), None)
            if message is None:
                return httpx.Response(404, json={"message": "Unknown Message", "code": 10008})
            if method == "GET":
                return httpx.Response(200, json=message)
            if method == "PATCH":
                message["content"] = json.loads(request.content)["content"]
                message["edited_timestamp"] = "2026-11-30T11:00:00+00:00"
                return httpx.Response(200, json=message)
            if method == "DELETE":
                stored.remove(message)
                return httpx.Response(204)
        if found := re.fullmatch(r"/channels/(\d+)/messages/(\d+)/reactions/([^/]+)/@me", path):
            channel_id, message_id, _emoji = found.groups()
            emoji = request.url.raw_path.decode().split("/reactions/")[1].split("/")[0]
            self.reactions.append((channel_id, message_id, emoji))
            return httpx.Response(204)
        raise AssertionError(f"unexpected Discord call {method} {path}")

    def _list(self, request: httpx.Request, channel_id: str) -> httpx.Response:
        params = request.url.params
        stored = sorted(self.messages[channel_id], key=lambda m: int(m["id"]))
        limit = int(params.get("limit", "50"))
        if "after" in params:
            # The messages right after the id, answered newest first.
            newer = [m for m in stored if int(m["id"]) > int(params["after"])][:limit]
            return httpx.Response(200, json=list(reversed(newer)))
        if "before" in params:
            stored = [m for m in stored if int(m["id"]) < int(params["before"])]
        return httpx.Response(200, json=list(reversed(stored[-limit:])))

    def _create(self, request: httpx.Request, channel_id: str) -> httpx.Response:
        content_type = request.headers.get("content-type", "")
        if content_type.startswith("multipart/form-data"):
            raw = request.content
            body = json.loads(
                re.search(rb'name="payload_json"\r\n\r\n(.*?)\r\n--', raw, re.S).group(1)  # type: ignore[union-attr]
            )
            name = re.search(rb'name="files\[0\]"; filename="([^"]*)"', raw)
            assert name is not None
            data = re.search(rb'name="files\[0\]".*?\r\n\r\n(.*?)\r\n--[0-9a-f]+', raw, re.S)
            assert data is not None
            self.uploads.append(
                {"channel": channel_id, "name": name.group(1).decode(), "data": data.group(1)}
            )
        else:
            body = json.loads(request.content)
        if len(body.get("content", "")) > 2000:
            return httpx.Response(400, json={"message": "Invalid Form Body", "code": 50035})
        message_id = self.post(
            channel_id,
            BOT_ID,
            body.get("content", ""),
            message_reference=body.get("message_reference"),
            allowed_mentions=body.get("allowed_mentions"),
        )
        return httpx.Response(200, json={"id": message_id, "channel_id": channel_id})


@pytest.fixture(autouse=True)
def _discord_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both copies of the API module refuse to talk unless a test installs
    the fake: a test that forgets it fails instead of reaching Discord."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a test reached for the network: {request.method} {request.url}")

    for module in (_CAPA["api"], _CAPA["core_api"]):
        monkeypatch.setattr(module, "transport", httpx.MockTransport(refuse))


@pytest.fixture
def discord(
    discord_api: ModuleType, discord_core_api: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Iterator[FakeDiscord]:
    """The fake API behind the capa's HTTP client -- the bridge's copy and
    the core process's; rate-limit waits are recorded on `waits`, never
    slept."""
    fake = FakeDiscord()
    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    fake.waits = waits  # type: ignore[attr-defined]
    for module in (discord_api, discord_core_api):
        monkeypatch.setattr(module, "transport", httpx.MockTransport(fake))
        monkeypatch.setattr(module, "sleep", no_sleep)
    monkeypatch.setenv(discord_api.TOKEN_ENV, TOKEN)
    yield fake


@pytest.fixture
def discord_call(discord_tools: ModuleType) -> Callable[..., Any]:
    async def run(name: str, **args: Any) -> Any:
        return await discord_tools.CALL_HANDLERS[name](args)

    return run
