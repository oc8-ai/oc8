"""Shared fixtures for the whatsapp capa: a fake WhatsApp Cloud API behind an
`httpx.MockTransport`, and the capa's own modules. No test reaches the
network: every request the bridge makes is answered here, and one made
without the fake installed fails the test.
"""

from __future__ import annotations

import base64
import json
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PHONE_NUMBER_ID = "106540352242922"
WABA_ID = "102290129340398"
TOKEN = "EAAG-secret-access-token-0123456789"
GRAPH = "https://graph.facebook.com/v21.0"
CUSTOMER = "4917012345678"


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
        from mcp_bridge import client, tools
    finally:
        sys.path.remove(str(PLUGIN_ROOT))
        _evict()
    return {
        "client": client,
        "tools": tools,
        "bridge": bridge,
        "source": source,
        "credential": credential,
        # The copy the core-process modules load by file path.
        "core_client": source.client,
    }


_CAPA = _import_capa()


@pytest.fixture
def wa_client() -> ModuleType:
    return _CAPA["client"]


@pytest.fixture
def wa_tools() -> ModuleType:
    return _CAPA["tools"]


@pytest.fixture
def wa_bridge() -> ModuleType:
    return _CAPA["bridge"]


@pytest.fixture
def wa_source() -> ModuleType:
    return _CAPA["source"]


@pytest.fixture
def wa_credential() -> ModuleType:
    return _CAPA["credential"]


@pytest.fixture
def wa_core_client() -> ModuleType:
    """`mcp_bridge/client.py` as the event source and the connection test
    load it, by file path under a name of its own."""
    return _CAPA["core_client"]


Responder = Callable[[httpx.Request], httpx.Response]


@dataclass
class Seen:
    method: str
    url: str
    headers: dict[str, str]
    body: Any
    raw: bytes

    @property
    def path(self) -> str:
        return self.url.split("?", 1)[0]


@dataclass
class FakeMeta:
    """Every call is answered by the newest route whose method and URL
    pattern fit, or 404. Sent messages get ids `wamid.1`, `wamid.2`, ..."""

    routes: list[tuple[str, re.Pattern[str], Responder]] = field(default_factory=list)
    seen: list[Seen] = field(default_factory=list)
    sent: int = 0

    def on(self, method: str, pattern: str, answer: Any, status: int = 200) -> None:
        """`answer` is a JSON body, bytes, or a function of the request."""

        def respond(request: httpx.Request) -> httpx.Response:
            if callable(answer):
                result: httpx.Response = answer(request)
                return result
            if isinstance(answer, bytes):
                return httpx.Response(status, content=answer)
            return httpx.Response(status, json=answer)

        self.routes.insert(0, (method, re.compile(pattern), respond))

    def accept_messages(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            self.sent += 1
            return httpx.Response(
                200,
                json={
                    "messaging_product": "whatsapp",
                    "contacts": [{"input": CUSTOMER, "wa_id": CUSTOMER}],
                    "messages": [{"id": f"wamid.{self.sent}"}],
                },
            )

        self.on("POST", rf"/{PHONE_NUMBER_ID}/messages$", respond)

    def accept_uploads(self) -> None:
        count = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal count
            count += 1
            return httpx.Response(200, json={"id": f"media-{count}"})

        self.on("POST", rf"/{PHONE_NUMBER_ID}/media$", respond)

    def calls(self, method: str = "", contains: str = "") -> list[Seen]:
        return [s for s in self.seen if (not method or s.method == method) and contains in s.url]

    def messages(self) -> list[dict[str, Any]]:
        return [s.body for s in self.calls("POST", f"/{PHONE_NUMBER_ID}/messages")]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        raw = request.read()
        body: Any = None
        if raw:
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw
        self.seen.append(Seen(request.method, url, dict(request.headers), body, raw))
        for method, pattern, respond in self.routes:
            if method == request.method and pattern.search(url):
                return respond(request)
        return httpx.Response(404, json={"error": {"code": 100, "message": "no route"}})


def _refuse(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"a test reached for the network: {request.method} {request.url}")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(_CAPA["client"], "transport", httpx.MockTransport(_refuse))
    monkeypatch.setenv(_CAPA["client"].PHONE_NUMBER_ID_ENV, PHONE_NUMBER_ID)
    monkeypatch.setenv(_CAPA["client"].WABA_ID_ENV, WABA_ID)
    monkeypatch.setenv(_CAPA["client"].ACCESS_TOKEN_ENV, TOKEN)
    # A fresh bridge client per test: no pooled connection is carried over.
    _CAPA["tools"]._shared.clear()
    yield
    _CAPA["tools"]._shared.clear()


@pytest.fixture
def meta(monkeypatch: pytest.MonkeyPatch) -> FakeMeta:
    fake = FakeMeta()
    monkeypatch.setattr(_CAPA["client"], "transport", httpx.MockTransport(fake))
    return fake


@pytest.fixture
def call(wa_tools: ModuleType) -> Callable[..., Any]:
    async def run(tool: str, /, **args: Any) -> Any:
        return await wa_tools.CALL_HANDLERS[tool](args)

    return run


def run_file(name: str, data: bytes, mime: str) -> dict[str, Any]:
    """What core puts in place of a run-file id (`x-oc8-file`)."""
    return {
        "file_id": "f-1",
        "name": name,
        "mime_type": mime,
        "size": len(data),
        "content_base64": base64.b64encode(data).decode(),
    }
