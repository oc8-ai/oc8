"""Shared fixtures for the teams capa: a fake Microsoft (sign-in, Bot
Framework Connector, Graph and SharePoint) behind an `httpx.MockTransport`,
fake Bot Framework signing keys, an in-memory store for conversation
references, and the capa's own modules. No test reaches the network: every
request the capa makes is answered here, and one made without the fake
installed fails the test.
"""

from __future__ import annotations

import json
import re
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from oc8.net import signed_bearer

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
APP_ID = "11111111-2222-3333-4444-555555555555"
BOT = f"28:{APP_ID}"
TENANT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SECRET = "s3cr3t~client~secret"
SERVICE_URL = "https://smba.trafficmanager.net/teams/"
CONNECTOR = "https://smba.trafficmanager.net/teams/v3"
GRAPH = "https://graph.microsoft.com/v1.0"
TEAM_THREAD = "19:teamgeneral@thread.tacv2"
GROUP = "99999999-8888-7777-6666-555555555555"
CHANNEL = "19:support@thread.tacv2"
CHAT = "19:groupchat@thread.v2"
PERSONAL = "a:1personalconversation"
ANN = "29:1ann"
ANN_OBJECT = "0a0a0a0a-0000-0000-0000-00000000000a"
BOB = "29:1bob"
FIELDS = {"app_id": APP_ID, "app_password": SECRET, "tenant_id": TENANT}
#: The oc8 organisation core names to `parse` and `channel_options`.
ORG = uuid.UUID("0c0c0c0c-0000-4000-8000-00000000000c")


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
        from mcp_bridge import __main__ as bridge
        from mcp_bridge import api, tools

        from events import source
    finally:
        sys.path.remove(str(PLUGIN_ROOT))
        _evict()
    return {
        "api": api,
        "tools": tools,
        "bridge": bridge,
        "source": source,
        "credential": credential,
        "core_api": source.api,
    }


_CAPA = _import_capa()


@pytest.fixture
def teams_api() -> ModuleType:
    return _CAPA["api"]


@pytest.fixture
def teams_core_api() -> ModuleType:
    """`mcp_bridge/api.py` as the webhook source and the connection test see it."""
    return _CAPA["core_api"]


@pytest.fixture
def teams_tools() -> ModuleType:
    return _CAPA["tools"]


@pytest.fixture
def teams_bridge() -> ModuleType:
    return _CAPA["bridge"]


@pytest.fixture
def teams_source() -> ModuleType:
    return _CAPA["source"]


@pytest.fixture
def teams_credential() -> ModuleType:
    return _CAPA["credential"]


# --- the fake Microsoft ---------------------------------------------------------

Responder = Callable[[httpx.Request], httpx.Response]


@dataclass
class Seen:
    method: str
    url: str
    headers: dict[str, str]
    body: Any

    @property
    def path(self) -> str:
        return self.url.split("?", 1)[0]


@dataclass
class FakeMicrosoft:
    """Sign-in always works (unless `refuse_sign_in`); every other call is
    answered by the first route whose method and URL pattern fit, or 404."""

    routes: list[tuple[str, re.Pattern[str], Responder]] = field(default_factory=list)
    seen: list[Seen] = field(default_factory=list)
    scopes: list[str] = field(default_factory=list)
    refuse_sign_in: bool = False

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

    def calls(self, method: str = "", contains: str = "") -> list[Seen]:
        return [
            s
            for s in self.seen
            if "login.microsoftonline.com" not in s.url
            and (not method or s.method == method)
            and contains in s.url
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body: Any = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = request.content
        self.seen.append(Seen(request.method, url, dict(request.headers), body))
        if request.url.host == "login.microsoftonline.com":
            form = parse_qs(request.content.decode())
            if self.refuse_sign_in or form.get("client_secret") != [SECRET]:
                return httpx.Response(401, json={"error": "invalid_client"})
            scope = form["scope"][0]
            self.scopes.append(scope)
            token = "bot-token" if "botframework" in scope else "graph-token"
            return httpx.Response(200, json={"access_token": token, "expires_in": 3600})
        for method, pattern, respond in self.routes:
            if method == request.method and pattern.search(url):
                return respond(request)
        return httpx.Response(404, json={"error": {"code": "NotFound"}})


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a test reached for the network: {request.method} {request.url}")

    for module in (_CAPA["api"], _CAPA["core_api"]):
        monkeypatch.setattr(module, "transport", httpx.MockTransport(refuse))


@pytest.fixture
def microsoft(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeMicrosoft]:
    fake = FakeMicrosoft()
    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    for module in (_CAPA["api"], _CAPA["core_api"]):
        monkeypatch.setattr(module, "transport", httpx.MockTransport(fake))
        monkeypatch.setattr(module, "sleep", no_sleep)
    monkeypatch.setenv(_CAPA["api"].APP_ID_ENV, APP_ID)
    monkeypatch.setenv(_CAPA["api"].APP_PASSWORD_ENV, SECRET)
    monkeypatch.setenv(_CAPA["api"].TENANT_ENV, TENANT)
    # A fresh bridge client per test: what it posted is not carried over.
    _CAPA["tools"]._shared.clear()
    yield fake
    _CAPA["tools"]._shared.clear()


@pytest.fixture
def call(teams_tools: ModuleType) -> Callable[..., Any]:
    async def run(name: str, **args: Any) -> Any:
        return await teams_tools.CALL_HANDLERS[name](args)

    return run


# --- conversation references --------------------------------------------------------


class MemoryReferences:
    def __init__(self) -> None:
        self.held: dict[str, dict[str, dict[str, Any]]] = {}

    async def update(
        self, login: str, keep: Sequence[dict[str, Any]], forget: Sequence[str]
    ) -> None:
        refs = self.held.setdefault(login, {})
        for key in forget:
            refs.pop(key, None)
        for ref in keep:
            refs[f"{ref['kind']}:{ref['id']}"] = dict(ref)

    async def load(self, login: str) -> list[dict[str, Any]]:
        return list(self.held.get(login, {}).values())


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch, teams_source: ModuleType) -> MemoryReferences:
    store = MemoryReferences()
    monkeypatch.setattr(teams_source, "references", store)
    return store


# --- Bot Framework signing ------------------------------------------------------------


@dataclass
class Signer:
    key: rsa.RSAPrivateKey
    kid: str = "k1"

    def jwks(self) -> dict[str, Any]:
        jwk: dict[str, Any] = json.loads(RSAAlgorithm.to_jwk(self.key.public_key()))
        jwk.update(kid=self.kid, use="sig", alg="RS256")
        return {"keys": [jwk]}

    def token(
        self,
        *,
        audience: str = APP_ID,
        issuer: str = "https://api.botframework.com",
        service_url: str | None = SERVICE_URL,
        expires_in: int = 3600,
        key: rsa.RSAPrivateKey | None = None,
    ) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "aud": audience,
            "iss": issuer,
            "iat": now,
            "exp": now + expires_in,
        }
        if service_url is not None:
            claims["serviceurl"] = service_url
        return jwt.encode(claims, key or self.key, algorithm="RS256", headers={"kid": self.kid})

    def headers(self, **kwargs: Any) -> dict[str, str]:
        return {"authorization": f"Bearer {self.token(**kwargs)}"}


@pytest.fixture(scope="session")
def _rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def signer(_rsa_key: rsa.RSAPrivateKey, monkeypatch: pytest.MonkeyPatch) -> Iterator[Signer]:
    """Core's verifier fetches these keys instead of login.botframework.com's."""
    found = Signer(_rsa_key)
    signed_bearer.clear_key_cache()

    async def fake_fetch(url: str, *, timeout_s: float) -> dict[str, Any]:
        assert url == "https://login.botframework.com/v1/.well-known/keys"
        return found.jwks()

    monkeypatch.setattr(signed_bearer, "_fetch_json", fake_fetch)
    yield found
    signed_bearer.clear_key_cache()


# --- activities ---------------------------------------------------------------------


def activity(kind: str = "channel", text: str = "hello", **overrides: Any) -> dict[str, Any]:
    """A Teams message activity as the Bot Framework delivers it."""
    base: dict[str, Any] = {
        "type": "message",
        "id": "1700000000123",
        "serviceUrl": SERVICE_URL,
        "channelId": "msteams",
        "from": {"id": ANN, "name": "Ann", "aadObjectId": ANN_OBJECT},
        "recipient": {"id": BOT, "name": "Helper"},
        "text": text,
        "textFormat": "plain",
        "channelData": {"tenant": {"id": TENANT}},
        "conversation": {"tenantId": TENANT},
    }
    if kind == "channel":
        base["conversation"].update(
            id=f"{CHANNEL};messageid=1700000000123", conversationType="channel"
        )
        base["channelData"].update(
            team={"id": TEAM_THREAD, "name": "Support team", "aadGroupId": GROUP},
            channel={"id": CHANNEL, "name": "Support"},
        )
    elif kind == "groupChat":
        base["conversation"].update(id=CHAT, conversationType="groupChat", name="Project")
    else:
        base["conversation"].update(id=PERSONAL, conversationType="personal")
    base.update(overrides)
    return base


def mention(text: str = "<at>Helper</at> can you help?") -> dict[str, Any]:
    return {
        "text": text,
        "entities": [
            {
                "type": "mention",
                "text": "<at>Helper</at>",
                "mentioned": {"id": BOT, "name": "Helper"},
            }
        ],
    }


def body(value: dict[str, Any]) -> bytes:
    return json.dumps(value).encode()
