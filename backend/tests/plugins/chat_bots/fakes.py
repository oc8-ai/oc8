"""Minimal fakes of the two chat platforms' HTTP APIs for the core-side
tests: just what a poll reads. The capas' own tests carry the full ones."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs

import httpx

TOKEN = "discord-bot-token.s3cr3t"
BOT = {"id": "900000000000000001", "username": "helper", "global_name": "Helper", "bot": True}
ANN = {"id": "500000000000000001", "username": "ann", "global_name": "Ann"}
GUILD = "800000000000000001"
SUPPORT, SALES = "700000000000000001", "700000000000000002"


class Discord:
    def __init__(self) -> None:
        self.messages: dict[str, list[dict[str, Any]]] = {SUPPORT: [], SALES: []}
        self._next = 100000000000000000

    def post(self, channel: str, text: str, *, mention: bool = False) -> str:
        self._next += 1
        self.messages[channel].append(
            {
                "id": str(self._next),
                "channel_id": channel,
                "type": 0,
                "author": ANN,
                "content": text,
                "timestamp": "2026-11-30T10:00:00+00:00",
                "mentions": [BOT] if mention else [],
                "attachments": [],
            }
        )
        return str(self._next)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "discord.com"
        assert request.headers["Authorization"] == f"Bot {TOKEN}"
        path = request.url.path.removeprefix("/api/v10")
        if path == "/users/@me":
            return httpx.Response(200, json=BOT)
        if path == "/users/@me/guilds":
            return httpx.Response(200, json=[{"id": GUILD, "name": "Acme"}])
        if path == f"/guilds/{GUILD}/channels":
            return httpx.Response(
                200,
                json=[
                    {"id": SUPPORT, "type": 0, "name": "support", "position": 0},
                    {"id": SALES, "type": 0, "name": "sales", "position": 1},
                ],
            )
        if path == f"/guilds/{GUILD}/threads/active":
            return httpx.Response(200, json={"threads": []})
        if found := re.fullmatch(r"/channels/(\d+)", path):
            name = "support" if found.group(1) == SUPPORT else "sales"
            return httpx.Response(
                200, json={"id": found.group(1), "type": 0, "name": name, "guild_id": GUILD}
            )
        if found := re.fullmatch(r"/channels/(\d+)/messages", path):
            stored = self.messages[found.group(1)]
            after = int(request.url.params.get("after", "0"))
            limit = int(request.url.params["limit"])
            newer = [m for m in stored if int(m["id"]) > after]
            page = newer[:limit] if "after" in request.url.params else newer[-limit:]
            return httpx.Response(200, json=list(reversed(page)))
        raise AssertionError(f"unexpected Discord call {request.method} {path}")


SLACK_TOKEN = "xoxb-slack-bot-token-s3cr3t"
SLACK_BOT = "U0BOT0001"
SLACK_ANN = "U0ANN0001"
GENERAL = "C0GENERAL"
SLACK_DM = "D0ANN0001"


class Slack:
    def __init__(self) -> None:
        self.messages: dict[str, list[dict[str, Any]]] = {GENERAL: [], SLACK_DM: []}
        self.now = 1_700_000_000.0
        self.calls: list[tuple[str, dict[str, str]]] = []

    def post(self, channel: str, text: str) -> str:
        self.now += 1
        ts = f"{int(self.now)}.000100"
        self.messages[channel].append(
            {"type": "message", "user": SLACK_ANN, "text": text, "ts": ts}
        )
        return ts

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "slack.com"
        assert request.headers["Authorization"] == f"Bearer {SLACK_TOKEN}"
        method = request.url.path.removeprefix("/api/")
        p = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.calls.append((method, p))
        if method == "auth.test":
            return _ok(user="helper", user_id=SLACK_BOT, bot_id="B0BOT0001", team="Acme")
        if method == "users.conversations":
            listed: list[dict[str, Any]] = [{"id": GENERAL, "name": "general"}]
            if "im" in p["types"].split(","):
                listed.append({"id": SLACK_DM, "is_im": True, "user": SLACK_ANN})
            return _ok(channels=listed, response_metadata={"next_cursor": ""})
        if method == "users.info":
            return _ok(user={"id": p["user"], "name": "ann", "profile": {"display_name": "Ann"}})
        if method == "conversations.history":
            newer = [m for m in self.messages[p["channel"]] if float(m["ts"]) > float(p["oldest"])]
            return _ok(messages=list(reversed(newer)), has_more=False)
        if method == "conversations.replies":
            return _ok(messages=[], has_more=False)
        raise AssertionError(f"unexpected Slack call {method}")


def _ok(**body: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, **body})
