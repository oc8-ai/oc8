"""Shared fixtures for the slack capa: a fake Slack Web API behind an
`httpx.MockTransport`, and the capa's own modules. No test reaches the
network: every request the capa makes is answered here, and one made
without the fake installed fails the test.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TOKEN = "xoxb-1234-s3cr3t-bot-token"
BOT_USER = "U0BOT0001"
BOT_ID = "B0BOT0001"
SUPPORT = "C0SUPPORT"
SALES = "C0SALES01"
OUTSIDE = "C0OUTSIDE"
DM_ANN = "D0ANN0001"
ANN = "U0ANN0001"
BOB = "U0BOB0001"
START = 1_700_000_000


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
def slack_api() -> ModuleType:
    return _CAPA["api"]


@pytest.fixture
def slack_core_api() -> ModuleType:
    """`mcp_bridge/api.py` as the poller and the connection test see it."""
    return _CAPA["core_api"]


@pytest.fixture
def slack_tools() -> ModuleType:
    return _CAPA["tools"]


@pytest.fixture
def slack_bridge() -> ModuleType:
    return _CAPA["bridge"]


@pytest.fixture
def slack_source() -> ModuleType:
    return _CAPA["source"]


@pytest.fixture
def slack_credential() -> ModuleType:
    return _CAPA["credential"]


class FakeSlack:
    """Just enough of Slack's Web API: one bot in one workspace, a member of
    two channels and of a direct-message conversation, not of a third."""

    def __init__(self) -> None:
        self.token = TOKEN
        self.now = float(START)
        self.conversations: dict[str, dict[str, Any]] = {
            SUPPORT: {"id": SUPPORT, "name": "support", "is_private": False},
            SALES: {"id": SALES, "name": "sales", "is_private": True},
            DM_ANN: {"id": DM_ANN, "is_im": True, "user": ANN},
        }
        self.messages: dict[str, list[dict[str, Any]]] = {
            SUPPORT: [],
            SALES: [],
            DM_ANN: [],
            OUTSIDE: [],
        }
        self.users = {
            ANN: {"id": ANN, "name": "ann", "profile": {"display_name": "Ann"}},
            BOB: {"id": BOB, "name": "bob", "profile": {"real_name": "Bob Builder"}},
        }
        self.dm_of = {ANN: DM_ANN}
        self.files: dict[str, dict[str, Any]] = {}
        self.file_bytes: dict[str, bytes] = {}
        self.reactions: list[tuple[str, str, str]] = []
        self.uploaded: dict[str, bytes] = {}
        self.shared: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.calls: list[tuple[str, dict[str, str]]] = []
        #: Answers handed out before the real one, per method name.
        self.scripted: list[tuple[str, httpx.Response]] = []
        self.page_size: int | None = None

    # --- test set-up ------------------------------------------------------

    def post(self, channel: str, user: str, text: str, *, thread: str = "", **extra: Any) -> str:
        """A message written `now`; returns its `ts`. The clock moves on."""
        self.now += 1
        ts = f"{int(self.now)}.000100"
        message: dict[str, Any] = {"type": "message", "user": user, "text": text, "ts": ts}
        if thread:
            message["thread_ts"] = thread
            parent = next(m for m in self.messages[channel] if m["ts"] == thread)
            parent["thread_ts"] = thread
            parent["reply_count"] = parent.get("reply_count", 0) + 1
        message.update(extra)
        self.messages[channel].append(message)
        return ts

    def script(self, method: str, response: httpx.Response) -> None:
        self.scripted.append((method, response))

    def called(self, method: str) -> list[dict[str, str]]:
        return [params for name, params in self.calls if name == method]

    # --- the API ----------------------------------------------------------

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "files.slack.com":
            if path.startswith("/upload/"):
                self.uploaded[path] = request.content
                return httpx.Response(200, text="OK")
            if request.headers.get("Authorization") != f"Bearer {self.token}":
                return httpx.Response(
                    200, text="<html>login</html>", headers={"content-type": "text/html"}
                )
            data = self.file_bytes.get(path)
            return httpx.Response(200, content=data) if data is not None else httpx.Response(404)
        assert host == "slack.com" and path.startswith("/api/"), f"unexpected {request.url}"
        method = path.removeprefix("/api/")
        params = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.calls.append((method, params))
        for index, (name, response) in enumerate(self.scripted):
            if name == method:
                del self.scripted[index]
                return response
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return _fail("invalid_auth")
        handler = getattr(self, "_" + method.replace(".", "_"), None)
        if handler is None:
            raise AssertionError(f"unexpected Slack call {method}")
        result: httpx.Response = handler(params)
        return result

    def _auth_test(self, _p: dict[str, str]) -> httpx.Response:
        return _ok(user="helper", user_id=BOT_USER, bot_id=BOT_ID, team="Acme", team_id="T1")

    def _users_conversations(self, p: dict[str, str]) -> httpx.Response:
        types = p.get("types", "public_channel").split(",")
        listed = [
            c for c in self.conversations.values() if ("im" in types if c.get("is_im") else True)
        ]
        size = self.page_size or len(listed) or 1
        start = int(p.get("cursor") or 0)
        page = listed[start : start + size]
        more = start + size < len(listed)
        return _ok(
            channels=page, response_metadata={"next_cursor": str(start + size) if more else ""}
        )

    def _users_info(self, p: dict[str, str]) -> httpx.Response:
        user = self.users.get(p["user"])
        return _ok(user=user) if user else _fail("user_not_found")

    def _conversations_open(self, p: dict[str, str]) -> httpx.Response:
        channel = self.dm_of.get(p["users"])
        return _ok(channel={"id": channel}) if channel else _fail("user_not_found")

    def _member(self, channel: str) -> bool:
        return channel in self.conversations

    def _conversations_history(self, p: dict[str, str]) -> httpx.Response:
        channel = p["channel"]
        if channel not in self.messages:
            return _fail("channel_not_found")
        if not self._member(channel):
            return _fail("not_in_channel")
        inclusive = p.get("inclusive") == "true"
        top = [m for m in self.messages[channel] if m.get("thread_ts") in (None, m["ts"])]
        found = [m for m in top if _within(m["ts"], p, inclusive)]
        found.sort(key=lambda m: float(m["ts"]), reverse=True)
        limit = int(p.get("limit", "100"))
        start = int(p.get("cursor") or 0)
        page = found[start : start + limit]
        more = start + limit < len(found)
        return _ok(
            messages=page,
            has_more=more,
            response_metadata={"next_cursor": str(start + limit) if more else ""},
        )

    def _conversations_replies(self, p: dict[str, str]) -> httpx.Response:
        channel = p["channel"]
        if not self._member(channel):
            return _fail("channel_not_found")
        stored = self.messages[channel]
        anchor = next((m for m in stored if m["ts"] == p["ts"]), None)
        if anchor is None:
            return _fail("thread_not_found")
        root = anchor.get("thread_ts") or anchor["ts"]
        thread = [m for m in stored if m["ts"] == root or m.get("thread_ts") == root]
        inclusive = p.get("inclusive") == "true"
        # The parent comes first whatever the range.
        found = [m for m in thread if m["ts"] == root or _within(m["ts"], p, inclusive)]
        found.sort(key=lambda m: float(m["ts"]))
        return _ok(messages=found[: int(p.get("limit", "1000"))], has_more=False)

    def _chat_postMessage(self, p: dict[str, str]) -> httpx.Response:
        channel = p["channel"]
        if not self._member(channel):
            return _fail("not_in_channel")
        # As Slack does: a thread_ts that names nothing is not refused.
        thread = p.get("thread_ts", "")
        known = any(m["ts"] == thread for m in self.messages[channel])
        ts = self.post(
            channel, BOT_USER, p.get("text", ""), thread=thread if known else "", bot_id=BOT_ID
        )
        return _ok(channel=channel, ts=ts)

    def _find(self, p: dict[str, str]) -> dict[str, Any] | None:
        stored = self.messages.get(p["channel"], [])
        return next((m for m in stored if m["ts"] == p.get("ts", p.get("timestamp"))), None)

    def _chat_update(self, p: dict[str, str]) -> httpx.Response:
        message = self._find(p)
        if message is None:
            return _fail("message_not_found")
        message["text"] = p["text"]
        message["edited"] = {"user": BOT_USER, "ts": "1.0"}
        return _ok(ts=p["ts"])

    def _chat_delete(self, p: dict[str, str]) -> httpx.Response:
        message = self._find(p)
        if message is None:
            return _fail("message_not_found")
        self.messages[p["channel"]].remove(message)
        return _ok(ts=p["ts"])

    def _reactions_add(self, p: dict[str, str]) -> httpx.Response:
        if self._find(p) is None:
            return _fail("message_not_found")
        self.reactions.append((p["channel"], p["timestamp"], p["name"]))
        return _ok()

    def _files_info(self, p: dict[str, str]) -> httpx.Response:
        found = self.files.get(p["file"])
        return _ok(file=found) if found else _fail("file_not_found")

    def _files_getUploadURLExternal(self, p: dict[str, str]) -> httpx.Response:
        file_id = f"F0UP{len(self.uploaded) + len(self.shared):05d}"
        return _ok(upload_url=f"https://files.slack.com/upload/v1/{file_id}", file_id=file_id)

    def _files_completeUploadExternal(self, p: dict[str, str]) -> httpx.Response:
        (entry,) = json.loads(p["files"])
        self.shared.append(
            {
                "file_id": entry["id"],
                "title": entry["title"],
                "channel": p.get("channel_id"),
                "thread_ts": p.get("thread_ts", ""),
                "comment": p.get("initial_comment", ""),
                "data": self.uploaded.get(f"/upload/v1/{entry['id']}"),
            }
        )
        return _ok(files=[entry])


def _ok(**body: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, **body})


def _fail(error: str, **body: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": False, "error": error, **body})


def _within(ts: str, p: dict[str, str], inclusive: bool) -> bool:
    value = float(ts)
    oldest = float(p["oldest"]) if p.get("oldest") else None
    latest = float(p["latest"]) if p.get("latest") else None
    if oldest is not None and (value < oldest or (value == oldest and not inclusive)):
        return False
    if latest is not None and (value > latest or (value == latest and not inclusive)):
        return False
    return True


@pytest.fixture(autouse=True)
def _slack_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both copies of the API module refuse to talk unless a test installs
    the fake: a test that forgets it fails instead of reaching Slack."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a test reached for the network: {request.method} {request.url}")

    for module in (_CAPA["api"], _CAPA["core_api"]):
        monkeypatch.setattr(module, "transport", httpx.MockTransport(refuse))


@pytest.fixture
def slack(
    slack_api: ModuleType, slack_core_api: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Iterator[FakeSlack]:
    """The fake API behind the capa's HTTP client -- the bridge's copy and
    the core process's. Rate-limit waits are recorded on `waits`, never
    slept, and "now" is the fake's own clock."""
    fake = FakeSlack()
    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    fake.waits = waits  # type: ignore[attr-defined]
    for module in (slack_api, slack_core_api):
        monkeypatch.setattr(module, "transport", httpx.MockTransport(fake))
        monkeypatch.setattr(module, "sleep", no_sleep)
        monkeypatch.setattr(module, "clock", lambda: fake.now + 0.5)
    monkeypatch.setenv(slack_api.TOKEN_ENV, TOKEN)
    yield fake


@pytest.fixture
def slack_call(slack_tools: ModuleType) -> Callable[..., Any]:
    async def run(name: str, **args: Any) -> Any:
        return await slack_tools.CALL_HANDLERS[name](args)

    return run
