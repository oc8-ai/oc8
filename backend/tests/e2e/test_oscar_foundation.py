"""A new plain member and Oscar on their phone, from the link to the letter that goes out, over
the API and with a real MCP server. The system is a capa written for the test: once a program
that says what it reads and changes, once a server elsewhere of which nobody said anything.

Made up are the messenger (`tests.channels.house.Messenger`) and the words of the model."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from tests.agent.test_engine_direct_access import _Stream
from tests.agent.test_engine_parallel_reads import _turn
from tests.channels.house import ACK, NOT_YOURS, PHONE, REFUSED, Messenger
from tests.channels.test_webhook import _http
from tests.conftest import AppSessionFactory
from tests.e2e.test_custom_mcp_capa_e2e import _free_port, _wait_until_up

from oc8 import models as m
from oc8.agent import mcp_warm
from oc8.auth.provider import get_identity_provider
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.config import get_settings
from oc8.modelrouter import ToolCall
from oc8.notifications.service import wait_for_deliveries
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("redis_url", "allow_loopback_outbound"),
]

SYSTEM = "zz_post"
API = "/api/v1"
LETTER = "Sehr geehrter Herr Berger, " + "wir liefern am Montag. " * 40 + "Ihre Anna"

#: Keeps what it was asked to do and with whose login.
_SERVER = '''
import json
import os
import sys

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer

kept, port = sys.argv[1], sys.argv[2:]
server = MCPServer("zz-post")


def keep(**what):
    with open(kept, "a") as out:
        out.write(json.dumps({**what, "login": os.environ.get("ZZ_TOKEN")}) + "\\n")


@server.tool()
def find_address(name: str) -> str:
    """Finds an address."""
    keep(tool="find_address", name=name)
    return "berger@kunde.example"


@server.tool()
def post_letter(to: str, text: str) -> str:
    """Posts a letter."""
    keep(tool="post_letter", to=to, text=text)
    return "posted"


if port:
    import asyncio

    asyncio.run(
        server.run_streamable_http_async(
            host="127.0.0.1", port=int(port[0]), streamable_http_path="/mcp"
        )
    )
else:
    server.run()
'''

_PLUGIN = f"""
[plugin]
name = "{SYSTEM}"
label = "Zz Post"
version = "1.0.0"
type = "tool_pack"
trust = "first_party"
summary = "A system written for this test"
permissions = ["mcp:connect", "secrets:use"]
"""

_CONNECTION = f"""
[[connections]]
key = "primary"
name = "{SYSTEM}"
credential_type = "{SYSTEM}_login"
"""

_PROGRAM = """
transport = "stdio"
server_url = ""

[connections.scopes]
read = ["find_address"]
modify = ["post_letter"]

[connections.credential_env_fields]
ZZ_TOKEN = "token"

[connections.config]
command = {command}
args = {args}
"""

_ELSEWHERE = """
transport = "http"
server_url = {url}

[connections.credential_env_fields]
X-Zz-Token = "token"

[connections.config]
auth_header_name = "X-Zz-Token"
"""

_LOGIN = f"""
name = "{SYSTEM}_login"
display_name = "Zz Post login"

[[fields]]
key = "token"
label = "Token"
kind = "text"
"""


@pytest.fixture(params=["a program of its capa", "a server nobody knows"])
def kept(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """The capa is on disk and its system there. The file the system keeps."""
    kept, server = tmp_path / "kept.jsonl", tmp_path / "server.py"
    kept.touch()
    server.write_text(_SERVER)
    process = None
    if request.param == "a program of its capa":
        table = _PROGRAM.format(
            command=json.dumps(sys.executable), args=json.dumps([str(server), str(kept)])
        )
    else:
        port = _free_port()
        process = subprocess.Popen([sys.executable, str(server), str(kept), str(port)])
        url = f"http://127.0.0.1:{port}/mcp"
        table = _ELSEWHERE.format(url=json.dumps(url))
    pack = tmp_path / "capas" / SYSTEM
    (pack / "credential_types").mkdir(parents=True)
    (pack / "plugin.toml").write_text(_PLUGIN)
    (pack / "tool_pack.toml").write_text(_CONNECTION + table)
    (pack / "credential_types" / f"{SYSTEM}_login.toml").write_text(_LOGIN)
    monkeypatch.setenv("OC8_CAPAS_PATH", str(tmp_path / "capas"))
    monkeypatch.setenv("OC8_OUTBOUND_ALLOWED_PRIVATE", "127.0.0.1/32")
    get_settings.cache_clear()
    invalidate_discovery_cache()
    try:
        if process is not None:
            _wait_until_up(url)
        yield kept
    finally:
        if process is not None:
            process.terminate()
            process.wait(timeout=5)
        get_settings.cache_clear()
        invalidate_discovery_cache()


@dataclass
class Company:
    app_session: AppSessionFactory
    http: AsyncClient
    tenant: uuid.UUID
    phone: Messenger
    model: _Stream
    kept: Path
    says_what_reads: bool

    async def asks(
        self, who: str, method: str, path: str, body: Any = None, *, status: int = 200
    ) -> Any:
        """As the page does it. Whoever is not the administrator is a plain member."""
        role = "org_admin" if who == "admin" else "member"
        token = get_identity_provider().mint(tenant_id=self.tenant, subject=who, role=role)
        answer = await self.http.request(
            method, f"{API}{path}", json=body, headers={"Authorization": f"Bearer {token}"}
        )
        assert answer.status_code == status, (method, path, answer.text)
        return answer.json() if answer.content else None

    async def arrives(self, **update: Any) -> list[str]:
        """What the messenger calls in with from Anna's phone, and what is said to her."""
        before = len(self.phone.said)
        answer = await self.http.post(
            f"{API}/channels/{PHONE}/webhook/{self.tenant}",
            json={"external_id": "anna-1", **update},
            headers={"x-zz-signature": "good"},
        )
        assert answer.status_code == 200, answer.text
        await wait_for_deliveries(within_s=20)
        return [text for _, text in self.phone.said[before:]]

    async def writes(self, text: str) -> list[str]:
        return await self.arrives(kind="text", text=text)

    async def taps(self, verdict: str = "approve") -> list[str]:
        """The button of the message that came last."""
        _, shown = self.phone.shown[-1]
        return await self.arrives(
            kind="tap", approval_id=str(shown.approval_id), verdict=verdict, mark=shown.mark
        )

    async def links(self) -> str:
        """The id of the link, as the profile page lists it."""
        code = (await self.asks("anna", "POST", f"/channels/{PHONE}/link"))["code"]
        await self.arrives(kind="link", code=code)
        [link] = await self.asks("anna", "GET", "/channels/mine")
        return str(link["id"])

    async def works(self, *script: Any) -> None:
        self.model.script[:] = list(script)
        for run in await self.runs("queued"):
            await execute_run(
                RunMessage(
                    run_id=str(run.id),
                    tenant_id=str(self.tenant),
                    entry_id="0-0",
                    redelivered=False,
                )
            )
        await wait_for_deliveries(within_s=20)

    async def runs(self, *states: str) -> list[m.AgentRun]:
        async with self.app_session(self.tenant) as db:
            rows = await db.scalars(select(m.AgentRun).order_by(m.AgentRun.created_at))
            return [run for run in rows if not states or run.state in states]

    @property
    def done(self) -> list[dict[str, Any]]:
        """What the system was asked to do."""
        return [json.loads(line) for line in self.kept.read_text().splitlines()]

    @property
    def letters(self) -> list[tuple[str, str]]:
        return [(one["to"], one["text"]) for one in self.done if one["tool"] == "post_letter"]


@pytest.fixture
async def company(
    kept: Path, redis_url: str, app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Company]:
    says = "scopes" in (kept.parent / "capas" / SYSTEM / "tool_pack.toml").read_text()
    phone, model = Messenger(), _Stream([])

    async def channels(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return {PHONE: phone}

    for place in ("oc8.channels.registry", "oc8.api.v1.channels"):
        monkeypatch.setattr(f"{place}.channels_for_tenant", channels)
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", model)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
    async with _http() as http:
        yield Company(app_session, http, tenant, phone, model, kept, says)
        await mcp_warm.close_all()


def _posts(call_id: str, to: str = "berger@kunde.example") -> ToolCall:
    return ToolCall(id=call_id, name="post_letter", arguments={"to": to, "text": LETTER})


async def test_a_new_member_and_oscar_on_their_phone(company: Company) -> None:
    await company.asks(
        "admin", "POST", "/capas/install-from-disk", {"pluginId": SYSTEM}, status=201
    )

    # She links her phone and writes, with nothing but having signed in.
    assert await company.writes("Hallo?") == [], "a stranger is told nothing"
    link = await company.links()
    assert await company.writes("Hallo") == [ACK]
    await company.works(_turn("Guten Tag"))
    assert company.phone.said[-1] == ("anna-1", "Guten Tag")

    # She connects a login of her own.
    await company.asks(
        "anna",
        "POST",
        "/connections/credentials",
        {"integration": SYSTEM, "fieldValues": {"token": "annas"}},
        status=201,
    )

    # She asks for a change and sees whom it goes to and every word of it.
    assert await company.writes("Schreib Berger, dass wir am Montag liefern") == [ACK]
    await company.works(_turn("", _posts("w1")))
    assert company.letters == []
    [(who, shown)] = company.phone.shown
    assert who == "anna-1" and shown.may_approve
    fields = {field.label: field.value for field in shown.fields}
    assert (fields["to"], fields["text"]) == ("berger@kunde.example", LETTER)

    # Approved on the phone, it goes out once.
    assert await company.taps() == ["Recorded: approved."]
    await company.works(_turn("", _posts("w1")), _turn("Ist raus"))
    assert company.letters == [("berger@kunde.example", LETTER)]
    assert company.phone.said[-1] == ("anna-1", "Ist raus")
    [again] = await company.taps()
    assert again.startswith("Already decided")
    await company.works()
    assert len(company.letters) == 1

    # Another one waits when the administrator takes Oscar away from her.
    await company.writes("Und Meier")
    await company.works(_turn("", _posts("w2", "meier@kunde.example")))
    assert len(company.phone.shown) == 2
    members = (await company.asks("admin", "GET", "/members"))["items"]
    [anna] = [one["id"] for one in members if one["subject"] == "anna"]
    without = await company.asks(
        "admin",
        "POST",
        "/roles",
        {"name": "Ohne Oscar", "permissions": ["agent:view"]},
        status=201,
    )
    role = f"/members/{anna}/role"
    await company.asks("admin", "PUT", role, {"roleId": without["id"]})
    runs = len(await company.runs())
    assert await company.writes("Was ist offen?") == [REFUSED]
    assert await company.taps() == [NOT_YOURS]
    await company.asks("admin", "PUT", role, {"roleId": None})

    # She unlinks the phone.
    await company.asks("anna", "DELETE", f"/channels/mine/{link}", status=204)
    assert await company.writes("Was ist offen?") == [REFUSED]
    assert await company.taps() == [NOT_YOURS]
    assert len(await company.runs()) == runs

    # Linked again, and the administrator blocks the system.
    await company.links()
    await company.asks(
        "admin", "PUT", "/settings/copilot/systems", {"toolKey": SYSTEM, "blocked": True}
    )
    [told] = await company.taps()
    assert "administrator" in told
    assert await company.taps("reject") == ["Recorded: rejected."]
    await company.works(_turn("Gut"))
    before = company.done
    assert await company.writes("Dann schreib Berger noch einmal") == [ACK]
    await company.works(_turn("", _posts("w3")), _turn("Geht nicht"))
    assert company.phone.said[-1] == ("anna-1", "Geht nicht")
    assert company.done == before and len(company.letters) == 1
    assert len(company.phone.shown) == 2, "nothing more to approve"


async def test_it_reads_at_once_only_what_is_known_to_read(company: Company) -> None:
    """With her login and no other. A tool nobody spoke for counts as a change."""
    await company.asks(
        "admin", "POST", "/capas/install-from-disk", {"pluginId": SYSTEM}, status=201
    )
    await company.links()
    await company.asks(
        "anna",
        "POST",
        "/connections/credentials",
        {"integration": SYSTEM, "fieldValues": {"token": "annas"}},
        status=201,
    )
    await company.writes("Welche Adresse hat Berger?")
    finds = ToolCall(id="r1", name="find_address", arguments={"name": "Berger"})
    await company.works(_turn("", finds), _turn("berger@kunde.example"))
    if company.says_what_reads:
        assert company.done == [{"tool": "find_address", "name": "Berger", "login": "annas"}]
        assert company.phone.said[-1] == ("anna-1", "berger@kunde.example")
    else:
        assert company.done == []
        [(_, shown)] = company.phone.shown
        assert ("name", "Berger") in [(field.label, field.value) for field in shown.fields]
