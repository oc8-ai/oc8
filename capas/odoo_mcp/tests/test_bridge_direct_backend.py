"""The bridge's own way to Odoo, without the "MCP Server" module, over real
sockets against `odoo_direct_server`.

The first part runs every recorded call of the contract over the module and
over both direct protocols, on the same data, through the server's own
construction of the backend.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from mcp.shared.exceptions import MCPError

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS = str(Path(__file__).resolve().parent)
CONTRACT = Path(__file__).resolve().parent / "fixtures" / "bridge_contract"


def _evict() -> None:
    """`mcp_bridge` is a package name several capas share, and sys.modules is
    keyed by name: drop any cached copy before and after the import below."""
    for _stale in [n for n in sys.modules if n == "mcp_bridge" or n.startswith("mcp_bridge.")]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, TESTS)

# What Odoo answers in the recorded cases is written down next to their tests.
# Each of these imports takes `mcp_bridge` out of sys.modules again.
import test_bridge_reads as read_cases  # noqa: E402
import test_bridge_server as file_cases  # noqa: E402
import test_bridge_writes as write_cases  # noqa: E402

_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

from mcp_bridge import base_backend, config, direct_backend, outbound, server  # noqa: E402
from mcp_bridge.errors import (  # noqa: E402
    AddressRefused,
    OdooAccessDenied,
    OdooAnswerTooLarge,
    OdooError,
    OdooLoginRefused,
    OdooMethodMissing,
    OdooNotConfigured,
    OdooRateLimited,
    OdooRefused,
    OdooUnreachable,
    WriteOutcomeUnknown,
)
from odoo_direct_server import (  # noqa: E402
    DB,
    KEY,
    LOGIN,
    PASSWORD,
    UID,
    Call,
    DirectOdoo,
    Raised,
)
from odoo_module_server import (  # noqa: E402
    Drop,
    FakeOdoo,
    Reply,
    Request,
    fault,
    ok,
    refused,
    rpc,
)

sys.path.remove(str(PLUGIN_ROOT))
_evict()
sys.path.remove(TESTS)
_evict()

PARTNER = "res.partner"
UNCLEAR = WriteOutcomeUnknown.default_message


class Open:
    """A `Policy`; every model is open unless `levels` says otherwise."""

    def __init__(self, **levels: str | None) -> None:
        self.levels: dict[str, Any] = {k.replace("_", "."): v for k, v in levels.items()}

    def level(self, model: str) -> Any:
        return self.levels.get(model, "delete")

    def models(self) -> list[str]:
        return ["res.country", PARTNER]

    def note(self) -> str | None:
        return None

    def reason(self, model: str) -> str:
        return f"'{model}' is closed"


def _env(url: str, **changes: str) -> dict[str, str]:
    return {
        "ODOO_URL": url,
        "ODOO_DB": DB,
        "ODOO_USER": LOGIN,
        "ODOO_PASSWORD": KEY,
        "ODOO_API_KEY": KEY,
        "ODOO_ACCESS": "direct",
        outbound.ALLOWED_ENV: "127.0.0.1",
        **changes,
    }


def _secret(value: str) -> dict[str, str]:
    return {"ODOO_PASSWORD": value, "ODOO_API_KEY": value}


@asynccontextmanager
async def _connected(odoo: DirectOdoo, **changes: str) -> AsyncIterator[Any]:
    settings = config.from_env(_env(odoo.url, **changes))
    backend = direct_backend.DirectBackend(settings, Open())
    try:
        yield backend
    finally:
        await backend.aclose()


@asynccontextmanager
async def _running(odoo: Any) -> AsyncIterator[Any]:
    await odoo.start()
    try:
        yield odoo
    finally:
        await odoo.stop()


@pytest_asyncio.fixture(params=[19, 17], ids=["json2", "jsonrpc"])
async def odoo(request: pytest.FixtureRequest) -> AsyncIterator[DirectOdoo]:
    async with _running(DirectOdoo(request.param)) as fake:
        yield fake


@pytest_asyncio.fixture
async def odoo19() -> AsyncIterator[DirectOdoo]:
    async with _running(DirectOdoo(19)) as fake:
        yield fake


@pytest_asyncio.fixture
async def odoo17() -> AsyncIterator[DirectOdoo]:
    async with _running(DirectOdoo(17)) as fake:
        yield fake


@pytest_asyncio.fixture
async def backend(odoo: DirectOdoo) -> AsyncIterator[Any]:
    async with _connected(odoo) as made:
        yield made


async def _read(backend: Any) -> Any:
    return await backend.call(PARTNER, "read", [[1], ["name"]], {}, write=False)


async def _write(backend: Any) -> Any:
    return await backend.call(PARTNER, "write", [[1], {"name": "x"}], {}, write=True)


# ---- the recorded contract, over every way -----------------------------------

ALL = frozenset({"read", "write", "create", "unlink"})
#: What only the direct way adds to a refused operation.
HINT = "<where it is set>"


class Source:
    """The data and rights of one recorded case, whoever asks for them."""

    def __init__(self, name: str) -> None:
        self.case: dict[str, Any] = json.loads((CONTRACT / f"{name}.json").read_text("utf-8"))
        self.expected: Any = self.case["result"]
        self.listed: list[dict[str, Any]] = []
        tool = name.split("__")[0]
        self.files: Any = None
        if tool in write_cases.TOOLS:
            self.case = write_cases._case(name)
            self.data: Any = write_cases.FakeBackend()
            made = write_cases._created_ids(self.case)
            self.data.answers = {"create": made, "message_post": made}
            self.data.answers |= write_cases.ANSWERS.get(name, {})
            if isinstance(self.expected, str):
                self.expected = re.sub(r", User: \d+", "", self.expected)
            if name in write_cases.OWN_TEST:
                self.expected = None
            self.rights = dict(self.data.access)
        elif name.startswith(file_cases.OWN_PREFIXES):
            self.files = self.data = file_cases.Odoo()
            self.rights = dict(self.data.allowed)
            self.data.off = {file_cases.CLOSED}
            self._prepare_files(name)
        else:
            self.data = read_cases.FakeOdoo()
            self.data.answers = read_cases.CASES.get(name, {})
            self.rights = {
                model: frozenset(o for o, yes in allowed.items() if yes)
                for model, allowed in self.data.enabled.items()
            }
            if name in read_cases.OWN_TEST:
                self.expected = None
            if tool == "list_models":
                self.listed = [
                    {"model": m, "name": f"Name of {m}"} for m in ("res.country", PARTNER)
                ]

    def _prepare_files(self, name: str) -> None:
        arguments = self.case["arguments"]
        if str(arguments.get("data", "")).startswith("<100001"):
            arguments["data"] = base64.b64encode(b"x" * 100_001).decode()
        if name in ("read_attachment__binary_field", "resource_field__image"):
            image = base64.b64encode(file_cases.PNG).decode()
            self.data.rows[PARTNER][900001]["image_1920"] = image
        if self.case["tool"] == "upload_attachment" and not self.case["is_error"]:
            self.data.next_id = self.case["result"]["attachment_id"] - 1
        if name in file_cases.OWN_TEST:
            self.expected = None

    def run(self, call: Call) -> Any:
        model, method, args, kwargs = call.model, call.method, call.args, call.kwargs
        if model == "ir.model":
            if method == "search":
                return list(range(1, len(self.listed) + 1))
            return [{"id": n, **row} for n, row in enumerate(self.listed, 1)]
        if self.files:
            return getattr(self.files, f"do_{method}")(model, *args, **kwargs)
        answer = self.data.answers.get(method, getattr(self.data, f"_{method}", True))
        answer = answer(model, args, kwargs) if callable(answer) else answer
        if isinstance(answer, Exception):
            missing = type(answer).__name__ == "OdooMethodMissing"
            name = "werkzeug.exceptions.NotFound" if missing else "odoo.exceptions.UserError"
            raise Raised(name, str(answer).removeprefix("Odoo error: "))
        return answer

    # a `Policy`

    def level(self, model: str) -> str | None:
        rights = self.rights.get(model, frozenset())
        if model in self.data.off or "read" not in rights:
            return None
        return "delete" if "unlink" in rights else "write" if "write" in rights else "read"

    def models(self) -> list[str]:
        return [row["model"] for row in self.listed]

    def note(self) -> str | None:
        return None

    def reason(self, model: str) -> str:
        if self.level(model):
            return HINT
        if model in self.data.off:
            return f"Access denied: Model '{model}' is not enabled for MCP access."
        return f"Model '{model}' not found in Odoo instance."

    def module_server(self) -> FakeOdoo:
        """The same behind the module, which knows only these levels here."""
        levels = {
            None: frozenset(),
            "read": {"read"},
            "write": ALL - {"unlink"},
            "delete": ALL,
        }

        def execute(request: Request) -> Reply:
            try:
                return rpc(self.run(Call(*request.rpc[3:])))
            except Raised as exc:
                return fault(500, f"Internal Server Error in X: {exc.message}")

        def access(request: Request) -> Reply:
            model = request.path.split("/")[3]
            if self.level(model) is None and model not in self.data.off:
                return refused(404, self.reason(model))
            allowed = levels[self.level(model)]
            operations = {o: o in allowed for o in ALL}
            return ok({"model": model, "enabled": bool(allowed), "operations": operations})

        fake = FakeOdoo()
        fake.execute, fake.access = execute, access
        fake.routes["/mcp/models"] = fake._rest(lambda r: ok({"models": self.listed}))
        return fake


async def _outcome(source: Source, fake: Any, access: str) -> Any:
    """Everything the caller gets to see of this case."""
    async with _running(fake):
        bridge = server.Bridge(_env(fake.url, ODOO_ACCESS=access))
        try:
            if source.case["tool"] == "resources/read":
                try:
                    found = await bridge.read_resource(source.case["arguments"]["uri"])
                    seen: Any = [found.text, found.blob, found.mimetype]
                except MCPError as exc:
                    seen = {"code": exc.error.code, "message": exc.error.message}
                    seen["data"] = exc.error.data
            else:
                answer = await bridge.call_tool(source.case["tool"], source.case["arguments"])
                seen = answer.model_dump(by_alias=True, mode="json", exclude_none=True)
        finally:
            await bridge.aclose()
        text = json.dumps(seen).replace(fake.url, "https://odoo.example.com")
        text = text.replace(f". {HINT}", "")
        return json.loads(text.replace("x" * 100_000, "xxx"))


#: The recorded cases that tell of a field that may hold a password or key.
WITH_A_KEY = (
    "get_fields__default_contact",
    "get_record__all_fields_contact",
    "get_record__default_fields_contact",
)
_WITHHELD = (
    "Credential-like field(s) withheld: ocn_token — request explicitly by name to include (use "
    "the 'fields' parameter)."
)
_NEVER_READ = (
    " Not shown, because they may hold a password or key and are never read on a direct "
    "connection: ocn_token."
)


def _without_the_key(answer: dict[str, Any]) -> dict[str, Any]:
    """The answer of the module as the direct way gives it, which has no such
    field and does not say how to get it."""
    found = json.loads(json.dumps(answer["structuredContent"]))
    if "fields" in found:
        found["fields"] = [row for row in found["fields"] if row["name"] != "ocn_token"]
        found["total"] -= 1
        found["note"] = found["note"].replace("22 of 26", "21 of 25") + _NEVER_READ
    else:
        note = found["metadata"]["note"]
        assert note.endswith(_WITHHELD)
        found["metadata"]["note"] = note.removesuffix(_WITHHELD).rstrip()
        found["metadata"]["total_fields_available"] -= 1
        if not found["metadata"]["note"]:
            found["metadata"] = None
    return found


@pytest.mark.asyncio
@pytest.mark.parametrize("name", file_cases.ALL_CASES)
async def test_every_way_gives_the_recorded_result(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Source(name)
    module = await _outcome(source, source.module_server(), "module")
    for version in (19, 18):
        source = Source(name)
        monkeypatch.setattr(server, "_policy", lambda _, source=source: source)
        fake = DirectOdoo(version)
        fake.run = source.run
        direct = await _outcome(source, fake, "direct")
        if name in WITH_A_KEY:
            assert direct["structuredContent"] == _without_the_key(module), version
        else:
            assert direct == module, version
        used = {r.path for r in fake.requests if r.path.startswith("/json/2")}
        assert bool(used) == (version == 19 and bool(fake.requests))
        assert not any(r.path.startswith("/mcp") for r in fake.requests)

    if source.expected is None:
        return
    if source.case["tool"] != "resources/read":
        assert module["isError"] is source.case["is_error"]
        shown = module["content"][0]["text"] if module["isError"] else module["structuredContent"]
        assert shown == source.expected
    elif source.case["is_error"]:
        assert module == source.expected
    else:
        (recorded,) = source.expected
        assert module == [recorded.get("text"), recorded.get("blob"), recorded["mimeType"]]


# ---- what is sent ------------------------------------------------------------

CONTEXT = {"context": {"lang": "de_DE"}}
MAPPED: list[tuple[str, list[Any], dict[str, Any], dict[str, Any]]] = [
    ("fields_get", [], {"attributes": ["type"]}, {"attributes": ["type"]}),
    ("search", [[["a", "=", 1]]], {"limit": 5}, {"domain": [["a", "=", 1]], "limit": 5}),
    ("search_count", [[]], CONTEXT, {"domain": [], **CONTEXT}),
    ("formatted_read_group", [[]], {"groupby": ["a"]}, {"domain": [], "groupby": ["a"]}),
    ("read_group", [[]], {"lazy": False}, {"domain": [], "lazy": False}),
    ("read", [[1], ["name"]], CONTEXT, {"ids": [1], "fields": ["name"], **CONTEXT}),
    ("create", [{"name": "x"}], {}, {"vals_list": [{"name": "x"}]}),
    ("create", [[{"name": "x"}, {}]], {}, {"vals_list": [{"name": "x"}, {}]}),
    ("write", [[1], {"n": 2**40}], {}, {"ids": [1], "vals": {"n": 2**40}}),
    ("unlink", [[1]], {}, {"ids": [1]}),
    ("message_post", [5], {"body": "x"}, {"ids": [5], "body": "x"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "args", "kwargs", "body"), MAPPED)
async def test_json2_gets_named_arguments_and_jsonrpc_the_same_as_given(
    odoo19: DirectOdoo,
    odoo17: DirectOdoo,
    method: str,
    args: list[Any],
    kwargs: dict[str, Any],
    body: dict[str, Any],
) -> None:
    async with _connected(odoo19) as backend:
        await backend.call(PARTNER, method, args, kwargs, write=False)
    request = odoo19.requests[-1]
    assert (request.method, request.path) == ("POST", f"/json/2/res.partner/{method}")
    assert request.headers["authorization"] == f"bearer {KEY}"
    assert request.headers["x-odoo-database"] == DB
    assert json.loads(request.body) == body

    async with _connected(odoo17) as backend:
        await backend.call(PARTNER, method, args, kwargs, write=False)
    params = json.loads(odoo17.requests[-1].body)["params"]
    assert params == {
        "service": "object",
        "method": "execute_kw",
        "args": [DB, UID, KEY, PARTNER, method, args, kwargs],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "method", "args", "kwargs"),
    [
        (PARTNER, "search_read", [[]], {}),
        (PARTNER, "action_archive", [[1]], {}),
        (PARTNER, "_write", [[1], {}], {}),
        (PARTNER, "read/../unlink", [[1]], {}),
        (PARTNER, "fields_get", [["name"]], {}),
        (PARTNER, "search", [[], 0], {}),
        (PARTNER, "read", [[1], ["name"], "_classic_read"], {}),
        (PARTNER, "read", [[1]], {"ids": [2]}),
        ("res.partner/../res.users", "read", [[1]], {}),
        (PARTNER, "write", [[1], {"a": "x\x00"}], {}),
        (PARTNER, "write", [[1], {"a": float("nan")}], {}),
        (PARTNER, "write", [[1], {"a": 2**60}], {}),
        (PARTNER, "write", [[1], {"a": object()}], {}),
        (PARTNER, "write", [[1], {1: "x"}], {}),
    ],
)
async def test_what_cannot_be_sent_is_refused_before_any_request(
    odoo: DirectOdoo, backend: Any, model: str, method: str, args: Any, kwargs: Any
) -> None:
    with pytest.raises(OdooRefused):
        await backend.call(model, method, args, kwargs, write=True)
    assert odoo.requests == []


@pytest.mark.asyncio
async def test_check_sendable_agrees_with_the_call(odoo: DirectOdoo, backend: Any) -> None:
    await backend.check_sendable([{"a": 1, "b": None, "c": "ü", "d": 2**40}])
    with pytest.raises(OdooRefused, match="control characters"):
        await backend.check_sendable([{"a": "x\x00"}])
    with pytest.raises(OdooRefused, match="cannot be sent"):
        await backend.check_sendable([{"a": float("inf")}])
    assert odoo.requests == []


@pytest.mark.asyncio
async def test_a_model_that_is_not_open_is_never_asked(odoo: DirectOdoo) -> None:
    """Nobody else checks on this way, so `call` does it as well."""
    policy = Open(res_users="read", res_bank=None)
    backend = direct_backend.DirectBackend(config.from_env(_env(odoo.url)), policy)
    for method, args in (("read", [[1]]), ("fields_get", []), ("message_post", [1])):
        with pytest.raises(OdooAccessDenied, match=r"'res\.bank' is closed"):
            await backend.call("res.bank", method, args, {}, write=True)
    changes = [("write", [[1], {}]), ("create", [{}]), ("unlink", [[1]]), ("message_post", [1])]
    for method, args in changes:
        with pytest.raises(OdooAccessDenied, match=r"not allowed on model 'res\.users'"):
            await backend.call("res.users", method, args, {}, write=True)
    with pytest.raises(OdooAccessDenied, match="Operation 'write' not allowed"):
        await backend.check_access("res.users", "write")
    with pytest.raises(OdooAccessDenied, match="closed"):
        await backend.check_access("res.bank", "read")
    await backend.check_access("res.users", "read")
    assert await backend.operations("res.users") == {
        "read": True,
        "write": False,
        "create": False,
        "unlink": False,
    }
    assert not any((await backend.operations("res.bank")).values())
    assert odoo.requests == []
    await backend.aclose()


@pytest.mark.asyncio
async def test_models_are_the_open_ones_that_are_installed(odoo: DirectOdoo, backend: Any) -> None:
    rows = [{"id": 2, "model": PARTNER, "name": "Contact"}]
    odoo.run = lambda call: [2] if call.method == "search" else rows
    assert await backend.models() == [{"model": PARTNER, "name": "Contact"}]
    assert [c.model for c in odoo.calls] == ["ir.model", "ir.model"]
    assert odoo.calls[0].args == [[["model", "in", ["res.country", PARTNER]]]]

    def closed(call: Call) -> Any:
        raise Raised("odoo.exceptions.AccessError", "Not for you")

    odoo.run = closed
    assert await backend.models() == [
        {"model": "res.country", "name": "res.country", "unconfirmed": True},
        {"model": PARTNER, "name": PARTNER, "unconfirmed": True},
    ]


# ---- login and protocol ------------------------------------------------------


@pytest.mark.asyncio
async def test_eight_calls_at_once_log_in_once(odoo: DirectOdoo, backend: Any) -> None:
    await asyncio.gather(*(_read(backend) for _ in range(8)))
    services = odoo.services()
    assert services.count("version") == services.count("authenticate") == 1
    assert services.count("/json/2/res.users/context_get") == (odoo.version == 19)
    assert len(odoo.calls) == 8
    assert await backend.user_id() == UID


@pytest.mark.asyncio
async def test_a_password_on_19_uses_jsonrpc(odoo19: DirectOdoo) -> None:
    async with _connected(odoo19, **_secret(PASSWORD)) as backend:
        assert await _read(backend) is True
    # It cannot travel in a header, so it is not even tried there.
    assert odoo19.services() == ["version", "authenticate", "execute_kw"]

    odoo19.requests.clear()
    odoo19.password = "hunter2"
    async with _connected(odoo19, **_secret("hunter2")) as backend:
        assert await _read(backend) is True
    probe = "/json/2/res.users/context_get"
    assert odoo19.services() == ["version", probe, "authenticate", "execute_kw"]


@pytest.mark.asyncio
async def test_a_password_without_jsonrpc_asks_for_a_key(odoo19: DirectOdoo) -> None:
    del odoo19.routes["/jsonrpc"]
    async with _connected(odoo19, **_secret("hunter2")) as backend:
        with pytest.raises(OdooLoginRefused, match="API key"):
            await _read(backend)
    assert odoo19.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("jsonrpc_says", ["false", "another uid"])
async def test_a_key_of_another_user_is_refused_and_held_back(
    odoo19: DirectOdoo, monkeypatch: pytest.MonkeyPatch, jsonrpc_says: str
) -> None:
    now = 1000.0
    monkeypatch.setattr(base_backend, "_now", lambda: now)
    odoo19.key_uid = UID + 1
    if jsonrpc_says == "another uid":
        monkeypatch.setattr(odoo19, "_common_authenticate", lambda *_: UID)
    async with _connected(odoo19) as backend:
        for _ in range(3):
            with pytest.raises(OdooLoginRefused, match="belongs to another user"):
                await _write(backend)
        assert odoo19.calls == []
        assert len(odoo19.requests) == 3  # version, context_get, authenticate
        now += 61
        odoo19.key_uid = UID
        monkeypatch.undo()
        monkeypatch.setattr(base_backend, "_now", lambda: now)
        assert await _write(backend) is True


@pytest.mark.asyncio
async def test_a_missing_user_name_is_said(odoo: DirectOdoo) -> None:
    async with _connected(odoo, ODOO_USER=" ") as backend:
        with pytest.raises(OdooLoginRefused, match="user name is missing"):
            await _read(backend)
    assert odoo.requests == []


@pytest.mark.asyncio
async def test_without_jsonrpc_before_19_nobody_is_asked_for_a_key(odoo17: DirectOdoo) -> None:
    del odoo17.routes["/jsonrpc"]
    async with _connected(odoo17) as backend:
        with pytest.raises(OdooUnreachable, match="/jsonrpc") as caught:
            await _read(backend)
    assert "API key" not in str(caught.value)


CHECKED_OVER_JSON2 = [
    "/jsonrpc",
    "/web/webclient/version_info",
    "/json/2/res.users/context_get",
    "/json/2/res.users/read",
]


def _jsonrpc_once_gone(odoo: DirectOdoo) -> None:
    """Only the first request to it gets a 404, as from a proxy that restarts."""
    real = odoo.routes["/jsonrpc"]

    def gone(request: Request) -> Reply:
        odoo.routes["/jsonrpc"] = real
        return Reply(404, b"<html>Not found</html>")

    odoo.routes["/jsonrpc"] = gone


@pytest.mark.asyncio
async def test_without_jsonrpc_the_user_is_checked_over_json2(odoo19: DirectOdoo) -> None:
    _jsonrpc_once_gone(odoo19)
    odoo19.own_login = lambda: [{"id": UID, "login": f" {LOGIN} "}]
    async with _connected(odoo19) as backend:
        # The policy does not open res.users; the login step needs no leave.
        backend._policy = Open(res_users=None)
        assert await _read(backend) is True
        assert backend.record_url(PARTNER, 5) == f"{odoo19.url}/odoo/res.partner/5"
    assert [r.path for r in odoo19.requests] == [*CHECKED_OVER_JSON2, "/json/2/res.partner/read"]


@pytest.mark.asyncio
async def test_without_jsonrpc_a_key_of_another_user_is_refused(odoo19: DirectOdoo) -> None:
    _jsonrpc_once_gone(odoo19)
    odoo19.key_uid = UID + 1
    async with _connected(odoo19) as backend:
        for _ in range(3):
            with pytest.raises(OdooLoginRefused, match="belongs to another user"):
                await _write(backend)
    assert [r.path for r in odoo19.requests] == CHECKED_OVER_JSON2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        [],
        [{"id": UID}],
        [{"id": UID, "login": False}],
        [{"id": UID + 1, "login": LOGIN}],
        {"login": LOGIN},
        Reply(
            403, json.dumps(Raised("odoo.exceptions.AccessError", "secret words").body()).encode()
        ),
    ],
)
async def test_a_user_name_that_cannot_be_read_stops_the_login(
    odoo19: DirectOdoo, answer: Any
) -> None:
    del odoo19.routes["/jsonrpc"]
    odoo19.own_login = lambda: answer
    async with _connected(odoo19) as backend:
        with pytest.raises(OdooLoginRefused, match="could not check which user") as caught:
            await _write(backend)
    assert "secret words" not in str(caught.value)
    assert [r.path for r in odoo19.requests] == CHECKED_OVER_JSON2


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", [" ", "\n"])
async def test_a_blank_after_the_secret_does_no_harm(odoo: DirectOdoo, blank: str) -> None:
    async with _connected(odoo, **_secret(KEY + blank)) as backend:
        assert await _read(backend) is True
    assert odoo.services().count("authenticate") == (1 if odoo.version == 19 else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(("secret", "tried"), [("wrong ", ["wrong ", "wrong"]), ("no", ["no"])])
async def test_a_refused_secret_is_tried_once_more_only_without_blanks(
    odoo: DirectOdoo, secret: str, tried: list[str]
) -> None:
    async with _connected(odoo, **_secret(secret)) as backend:
        for _ in range(3):
            with pytest.raises(OdooLoginRefused, match="refused the login"):
                await _read(backend)
    sent = [json.loads(r.body)["params"] for r in odoo.requests if r.path == "/jsonrpc"]
    assert [p["args"][2] for p in sent if p["method"] == "authenticate"] == tried


@pytest.mark.asyncio
async def test_a_password_that_ends_in_a_blank_is_used_as_it_is(odoo: DirectOdoo) -> None:
    odoo.password = "hunter2 "
    async with _connected(odoo, **_secret("hunter2 ")) as backend:
        assert await _read(backend) is True
    assert odoo.services().count("authenticate") == 1


@pytest.mark.asyncio
async def test_a_wrong_secret_is_not_hammered(
    odoo: DirectOdoo, backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    monkeypatch.setattr(base_backend, "_now", lambda: now)
    odoo.key = "another"
    for _ in range(5):
        with pytest.raises(OdooLoginRefused, match="refused the login"):
            await _read(backend)
    assert odoo.services().count("authenticate") == 1
    now += 61
    odoo.key = KEY
    assert await _read(backend) is True


@pytest.mark.asyncio
async def test_a_revoked_key_is_not_hammered_and_a_write_does_not_change_ways(
    odoo: DirectOdoo, backend: Any
) -> None:
    await _read(backend)
    before = len(odoo.requests)
    odoo.key = "another"
    for _ in range(3):
        with pytest.raises(OdooLoginRefused, match="refused the login"):
            await _write(backend)
    assert len(odoo.requests) == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["version", "authenticate"])
async def test_a_network_failure_during_the_login_is_not_held_back(
    odoo: DirectOdoo, backend: Any, step: str
) -> None:
    real, failed = odoo.routes["/jsonrpc"], []

    def once(request: Request) -> Any:
        if step in str(request.body) and len(failed) < 2:
            failed.append(step)
            raise Drop
        return real(request)

    odoo.routes["/jsonrpc"] = once
    with pytest.raises(OdooUnreachable):
        await _read(backend)
    failed += [step]
    assert await _read(backend) is True


@pytest.mark.asyncio
async def test_a_wrong_database_is_said_without_odoos_words(odoo17: DirectOdoo) -> None:
    async with _connected(odoo17, ODOO_DB="other-db") as backend:
        with pytest.raises(OdooUnreachable, match="database name") as caught:
            await _read(backend)
    assert "db-host-7" not in str(caught.value)
    assert "other-db" not in str(caught.value)


@pytest.mark.asyncio
async def test_a_server_that_is_no_odoo_is_said_plainly(odoo: DirectOdoo, backend: Any) -> None:
    odoo.routes.clear()
    with pytest.raises(OdooUnreachable, match="No Odoo answers"):
        await _read(backend)
    odoo.routes["/jsonrpc"] = lambda r: Reply(200, b"<html>parked</html>")
    with pytest.raises(OdooUnreachable):
        await _read(backend)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "address"),
    [
        (19, "/odoo/res.partner/5"),
        (18, "/odoo/res.partner/5"),
        ("saas~18", "/odoo/res.partner/5"),
        ("saas~17", "/web#id=5&model=res.partner&view_type=form"),
        (17, "/web#id=5&model=res.partner&view_type=form"),
    ],
)
async def test_the_address_of_a_record_depends_on_the_version(
    version: int | str, address: str
) -> None:
    async with _running(DirectOdoo(version)) as odoo, _connected(odoo) as backend:
        await _read(backend)
        assert backend.record_url(PARTNER, 5) == f"{odoo.url}{address}"
        assert backend.download_url("5") == f"{odoo.url}/web/content/5?download=true"


@pytest.mark.asyncio
async def test_odoo_17_groups_with_the_old_method(
    odoo17: DirectOdoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(call: Call) -> Any:
        if call.method == "fields_get":
            return {"name": {"type": "char", "string": "Name", "store": True}}
        if call.method == "formatted_read_group":
            name = "builtins.AttributeError"
            raise Raised(name, "'res.partner' object has no attribute 'formatted_read_group'")
        return [{"name": "A", "__count": 2, "__domain": [["name", "=", "A"]]}]

    odoo17.run = run
    monkeypatch.setattr(server, "_policy", lambda _: Open())
    bridge = server.Bridge(_env(odoo17.url))
    answer = await bridge.call_tool("aggregate_records", {"model": PARTNER, "groupby": ["name"]})
    await bridge.aclose()
    assert not answer.is_error, answer
    assert answer.structured_content["groups"][0]["__count"] == 2
    assert [c.method for c in odoo17.calls][-2:] == ["formatted_read_group", "read_group"]


# ---- a write is sent once ----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [True, False])
async def test_a_write_without_an_answer_is_unknown_and_not_repeated(
    odoo: DirectOdoo, backend: Any, warm: bool
) -> None:
    await backend.user_id()
    if not warm:
        odoo.drop_all()
        await asyncio.sleep(0.05)

    def drop(call: Call) -> Any:
        raise Drop

    odoo.run = drop
    with pytest.raises(WriteOutcomeUnknown):
        await _write(backend)
    await asyncio.sleep(0.05)  # a repeat would arrive now
    assert len(odoo.calls) == 1


@pytest.mark.asyncio
async def test_a_read_on_a_dead_connection_is_repeated_once(odoo: DirectOdoo, backend: Any) -> None:
    await backend.user_id()

    def drop_first(call: Call) -> Any:
        if len(odoo.calls) == 1:
            raise Drop
        return "second"

    odoo.run = drop_first
    assert await _read(backend) == "second"
    assert len(odoo.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "write_error"),
    [
        (Reply(502, b"<html>bad gateway</html>"), WriteOutcomeUnknown),
        (Reply(500, b'{"message": "no name"}'), WriteOutcomeUnknown),
        (Reply(504, b""), WriteOutcomeUnknown),
        (Reply(408, b""), WriteOutcomeUnknown),
        (Reply(204, b""), WriteOutcomeUnknown),
        (Reply(200, b"<html>hello</html>"), WriteOutcomeUnknown),
        (Reply(200, b""), WriteOutcomeUnknown),
        (Reply(200, b"\xff\xfe"), WriteOutcomeUnknown),
        (Reply(303, b"", {"Location": "https://elsewhere.test/"}), OdooUnreachable),
        (Reply(403, b"<html>firewall</html>"), OdooUnreachable),
        (Reply(404, b"<html>gone</html>"), OdooUnreachable),
    ],
)
async def test_an_answer_that_is_not_odoos(
    odoo: DirectOdoo, backend: Any, reply: Reply, write_error: type[OdooError]
) -> None:
    odoo.run = lambda call: reply
    with pytest.raises(write_error):
        await _write(backend)
    with pytest.raises(OdooUnreachable):
        await _read(backend)
    assert len(odoo.calls) == 2


@pytest.mark.asyncio
async def test_429_is_rate_limited(odoo: DirectOdoo, backend: Any) -> None:
    odoo.run = lambda call: Reply(429, b'{"name": "x.Y", "message": "z"}', {"Retry-After": "7"})
    for call in (_read, _write):
        with pytest.raises(OdooRateLimited, match="rate limit") as caught:
            await call(backend)
        assert caught.value.retry_after == 7


REFUSALS = [
    (Raised("odoo.exceptions.ValidationError", "Not so"), OdooRefused, "Odoo error: Not so"),
    (
        Raised("builtins.ValueError", "Invalid field 'nme' in 'res.partner'"),
        OdooRefused,
        "Odoo error: Invalid field 'nme' in 'res.partner'",
    ),
    (Raised("odoo.exceptions.AccessError", "Not yours"), OdooAccessDenied, "Not yours"),
    (
        Raised("werkzeug.exceptions.NotFound", "The method 'res.partner.write' does not exist"),
        OdooMethodMissing,
        "Odoo error: The method 'res.partner.write' does not exist",
    ),
    (
        Raised(
            "werkzeug.exceptions.NotFound", "404 Not Found: the method 'x.y.write' does not exist"
        ),
        OdooMethodMissing,
        "Odoo error: 404 Not Found: the method 'x.y.write' does not exist",
    ),
    (
        Raised("werkzeug.exceptions.NotFound", "the model 'res.partner' does not exist"),
        OdooRefused,
        "Model 'res.partner' not found in Odoo instance.",
    ),
    (
        Raised("builtins.KeyError", "'res.partner'"),
        OdooRefused,
        "Model 'res.partner' not found in Odoo instance.",
    ),
    (Raised("builtins.ValueError", ""), OdooRefused, OdooRefused.default_message),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("raised", "kind", "text"), REFUSALS)
async def test_a_named_error_is_a_refusal_and_changed_nothing(
    odoo: DirectOdoo, raised: Raised, kind: type[OdooError], text: str
) -> None:
    def run(call: Call) -> Any:
        raise raised

    odoo.run = run
    async with _connected(odoo) as backend:
        with pytest.raises(OdooError) as caught:
            await _write(backend)
        assert (type(caught.value), str(caught.value)) == (kind, text)
        # A missing right or a wrong value leaves the login alone.
        before = len(odoo.requests)
        with pytest.raises(kind):
            await _write(backend)
        assert len(odoo.requests) == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "on_json2", "on_jsonrpc"),
    [
        ("odoo.exceptions.ConcurrencyError", OdooRefused, OdooRefused),
        # The database has undone these itself. JSON-2 answers them like any
        # failure of the server, and only two families of names are trusted.
        ("psycopg2.errors.SerializationFailure", WriteOutcomeUnknown, OdooRefused),
        ("psycopg2.errors.NumericValueOutOfRange", WriteOutcomeUnknown, OdooRefused),
        # The connection to the database can break while it confirms.
        ("psycopg2.OperationalError", WriteOutcomeUnknown, WriteOutcomeUnknown),
        ("psycopg2.InterfaceError", WriteOutcomeUnknown, WriteOutcomeUnknown),
        ("psycopg2.errors.AdminShutdown", WriteOutcomeUnknown, WriteOutcomeUnknown),
        ("builtinsX.ValueError", WriteOutcomeUnknown, OdooRefused),
        ("", WriteOutcomeUnknown, WriteOutcomeUnknown),
    ],
)
async def test_which_errors_leave_a_write_open(
    odoo: DirectOdoo, backend: Any, name: str, on_json2: Any, on_jsonrpc: Any
) -> None:
    def run(call: Call) -> Any:
        raise Raised(name, "reason", 500)

    odoo.run = run
    with pytest.raises(OdooError) as caught:
        await _write(backend)
    assert type(caught.value) is (on_json2 if odoo.version == 19 else on_jsonrpc)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "Object of type Foo is not JSON serializable",
        "keys must be str, int, float, bool or None, not tuple",
        "Circular reference detected",
    ],
)
async def test_a_result_odoo_could_not_send_leaves_a_write_open(
    odoo: DirectOdoo, backend: Any, text: str
) -> None:
    """`/jsonrpc` stores the change before it puts the answer into words."""

    def run(call: Call) -> Any:
        raise Raised("builtins.TypeError", text)

    odoo.run = run
    with pytest.raises(WriteOutcomeUnknown):
        await _write(backend)
    with pytest.raises(OdooRefused):
        await _read(backend)


DATABASE_WORDS = (
    'connection to server at "pg-internal.lan" (10.0.0.5), port 5432 failed: FATAL: role of '
    'user "odoo_prod" cannot marshal'
)
LOST = [
    "psycopg2.OperationalError",
    "psycopg2.InterfaceError",
    "psycopg2.errors.AdminShutdown",
    "psycopg2.errors.TooManyConnections",
    "psycopg2.pool.PoolError",
    "psycopg.OperationalError",
    "asyncpg.exceptions.SomethingError",
]


def _without_database_words(error: BaseException) -> None:
    for part in ("pg-internal", "10.0.0.5", "5432", "odoo_prod", "FATAL", "role", "marshal"):
        assert part not in f"{error} {error!r} {error.__cause__} {error.__context__}"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 422])
@pytest.mark.parametrize("name", LOST)
async def test_a_lost_database_is_an_outage_and_not_quoted(
    odoo: DirectOdoo, backend: Any, name: str, status: int
) -> None:
    def run(call: Call) -> Any:
        raise Raised(name, DATABASE_WORDS, status)

    odoo.run = run
    for call, kind in (
        (_read(backend), OdooUnreachable),
        (_write(backend), WriteOutcomeUnknown),
        (backend.models(), OdooUnreachable),
    ):
        with pytest.raises(kind) as caught:
            await call
        _without_database_words(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["psycopg2.errors.NumericValueOutOfRange", "psycopg2.errors.QueryCanceled"]
)
async def test_no_words_of_the_database_are_passed_on(
    odoo: DirectOdoo, backend: Any, name: str
) -> None:
    def run(call: Call) -> Any:
        raise Raised(name, DATABASE_WORDS, 500)

    odoo.run = run
    for call in (_read(backend), _write(backend), backend.models()):
        with pytest.raises(OdooError) as caught:
            await call
        assert "atabase" in str(caught.value) or type(caught.value) is WriteOutcomeUnknown
        _without_database_words(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "builtins.ConnectionRefusedError",
        "builtins.TimeoutError",
        "builtins.OSError",
        "builtins.Exception",
        "builtins.UnicodeDecodeError",
    ],
)
async def test_words_of_a_failure_inside_odoo_are_not_passed_on(
    odoo: DirectOdoo, backend: Any, name: str
) -> None:
    """Such as a mail server's address. What it means for a write stays."""

    def run(call: Call) -> Any:
        raise Raised(name, DATABASE_WORDS, 500)

    odoo.run = run
    for request in (_read, _write):
        with pytest.raises(OdooError) as caught:
            await request(backend)
        assert type(caught.value) is OdooRefused
        assert str(caught.value).startswith("Odoo error: Something failed inside Odoo")
        _without_database_words(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 422, 403])
@pytest.mark.parametrize(
    "name",
    [
        "requests.exceptions.ConnectionError",
        "socket.gaierror",
        "smtplib.SMTPAuthenticationError",
        "werkzeug.exceptions.BadGateway",
        "odoo.addons.mail.MailDeliveryException",
        "odoo.exceptionsX.UserError",
        "ValueError",
        "",
    ],
)
async def test_only_known_errors_are_quoted(
    odoo: DirectOdoo, backend: Any, name: str, status: int
) -> None:
    """How each counts is as for any name that is not known."""

    def run(call: Call) -> Any:
        raise Raised(name, DATABASE_WORDS, status)

    odoo.run = run
    on_json2 = odoo.version == 19
    if name:
        kind: type[OdooError] = OdooAccessDenied if on_json2 and status == 403 else OdooRefused
        on_write = WriteOutcomeUnknown if on_json2 and status == 500 else kind
    else:
        kind = OdooUnreachable
        if not on_json2 or status == 500:
            on_write = WriteOutcomeUnknown
        else:
            on_write = OdooUnreachable
    for request, expected in ((_read, kind), (_write, on_write)):
        with pytest.raises(OdooError) as caught:
            await request(backend)
        assert type(caught.value) is expected
        _without_database_words(caught.value)
        # A bare 4xx is not taken for Odoo's own answer on JSON-2.
        if expected is not WriteOutcomeUnknown and (name or not on_json2 or status == 500):
            assert "Something failed inside Odoo" in str(caught.value)
        # Only a missing right would be told again.
        assert caught.value.refused is (expected is OdooAccessDenied)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["ValueError", "TypeError", "KeyError"])
async def test_words_about_the_request_are_passed_on(
    odoo: DirectOdoo, backend: Any, name: str
) -> None:
    def run(call: Call) -> Any:
        raise Raised(f"builtins.{name}", "Invalid field 'nme'")

    odoo.run = run
    with pytest.raises(OdooRefused, match=r"^Odoo error: Invalid field 'nme'$"):
        await _read(backend)


@pytest.mark.asyncio
async def test_a_missing_method_is_recognised_in_an_attribute_error(
    odoo: DirectOdoo, backend: Any
) -> None:
    def run(call: Call) -> Any:
        raise Raised("builtins.AttributeError", "'res.partner' object has no attribute 'read'")

    odoo.run = run
    with pytest.raises(OdooMethodMissing):
        await _read(backend)


@pytest.mark.asyncio
async def test_values_are_put_into_json_once(
    odoo: DirectOdoo, backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    encoded: list[str] = []

    def dumps(value: Any, **options: Any) -> str:
        encoded.append(json.dumps(value, **options))
        return encoded[-1]

    monkeypatch.setattr(direct_backend, "json", SimpleNamespace(dumps=dumps))
    await backend.call(PARTNER, "write", [[1], {"name": "a-marker"}], {}, write=True)
    assert sum("a-marker" in text for text in encoded) == 1


@pytest.mark.asyncio
async def test_nothing_changed_is_reported_for_both_backends(
    odoo: DirectOdoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    fields = {"name": {"type": "char", "string": "Name", "store": True}}
    monkeypatch.setattr(server, "_policy", lambda _: Open())
    bridge = server.Bridge(_env(odoo.url))
    failure: Any = None

    def run(call: Call) -> Any:
        if call.method == "fields_get":
            return fields
        if isinstance(failure, Exception):
            raise failure
        return failure

    odoo.run = run
    given = {"model": PARTNER, "values": {"name": "x"}}
    failure = Raised("builtins.ValueError", "no", 500)
    answer = await bridge.call_tool("create_record", given)
    assert answer.meta[server.NOTHING_CHANGED] is True
    assert answer.content[0].text == "Error executing tool create_record: Odoo error: no"
    for unclear in (Reply(502, b"<html></html>"), Drop()):
        failure = unclear
        answer = await bridge.call_tool("create_record", given)
        assert answer.is_error
        assert not answer.meta
        assert answer.content[0].text.endswith(UNCLEAR)
    await bridge.aclose()


@pytest.mark.asyncio
async def test_a_large_answer_is_refused(odoo: DirectOdoo, backend: Any) -> None:
    await backend.user_id()
    odoo.run = lambda call: "x" * (17 * 1024 * 1024)
    with pytest.raises(OdooAnswerTooLarge):
        await _read(backend)
    with pytest.raises(WriteOutcomeUnknown):
        await _write(backend)


# ---- what nobody may see -----------------------------------------------------


@pytest.mark.asyncio
async def test_no_error_or_log_names_the_connection(
    odoo: DirectOdoo, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    errors: list[BaseException] = []

    async def fail(call: Awaitable[Any]) -> None:
        with pytest.raises(OdooError) as caught:
            await call
        errors.append(caught.value)

    def raising(error: Exception) -> Callable[[Call], Any]:
        def run(call: Call) -> Any:
            raise error

        return run

    host = odoo.url.removeprefix("http://")
    said = f"no {odoo.url}/web {DB} {LOGIN} {KEY} (Record: a.b(5,), User: {UID})"
    async with _connected(odoo) as backend:
        for name in ("odoo.exceptions.UserError", "odoo.exceptions.AccessError", "x.Y", ""):
            odoo.run = raising(Raised(name, said))
            await fail(_read(backend))
            await fail(_write(backend))
        assert any("(Record: a.b(5,))" in str(e) for e in errors)
        trace = f"Traceback (most recent call last):\n  File x\nValueError: {said}"
        odoo.run = raising(Raised("builtins.ValueError", trace))
        await fail(_write(backend))
        odoo.run = raising(Drop())
        await fail(_write(backend))
        texts = [repr(backend), repr(backend._config), repr(backend._login)]
        odoo.key = "another"
        await fail(_read(backend))
    for changes in (_secret("wrong"), {"ODOO_USER": "nobody"}, {"ODOO_DB": "other-db"}):
        async with _connected(odoo, **changes) as backend:
            await fail(_read(backend))
    async with _connected(odoo) as backend:
        await odoo.stop()
        await fail(_read(backend))

    texts += [f"{r.name} {r.getMessage()} {r.exc_text}" for r in caplog.records]
    for error in errors:
        seen: BaseException | None = error
        while seen is not None:
            texts.append(f"{seen!r} {seen}")
            seen = seen.__cause__ or seen.__context__
    for text in texts:
        for hidden in (host, "127.0.0.1", DB, LOGIN, KEY, "debug-only", "Traceback", "other-db"):
            assert hidden not in text
        assert "User: " not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("secret", ["line\r\nX-Evil: 1", "schlüssel", "пароль", "a b"])
async def test_a_secret_no_header_can_carry_is_not_put_into_one(
    odoo19: DirectOdoo, secret: str
) -> None:
    odoo19.password = secret
    async with _connected(odoo19, **_secret(secret)) as backend:
        assert await _read(backend) is True
    assert not any("authorization" in r.headers for r in odoo19.requests)
    assert not any("x-evil" in r.headers for r in odoo19.requests)


# ---- how the server makes it -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", ["", "10.0.0.0/8", None])
async def test_the_server_checks_the_address_of_a_direct_connection(
    odoo: DirectOdoo, allowed: str | None
) -> None:
    env = _env(odoo.url)
    del env[outbound.ALLOWED_ENV]
    if allowed is not None:
        env[outbound.ALLOWED_ENV] = allowed
    bridge = server.Bridge(env)
    answer = await bridge.call_tool("get_current_context", {})
    assert answer.content[0].text.endswith(AddressRefused.default_message)
    assert odoo.connections == 0
    await bridge.aclose()

    bridge = server.Bridge(_env(odoo.url, **{outbound.ALLOWED_ENV: "127.0.0.0/8"}))
    answer = await bridge.call_tool("get_current_context", {})
    assert not answer.is_error
    assert odoo.services().count("authenticate") == 1
    await bridge.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("access", [None, "", " ", "module"])
async def test_without_the_switch_the_module_is_used(access: str | None) -> None:
    async with _running(FakeOdoo()) as fake:
        env = _env(fake.url, ODOO_ACCESS=access or "")
        if access is None:
            del env["ODOO_ACCESS"]
        fake.execute = lambda r: rpc([])
        del env[outbound.ALLOWED_ENV]  # it reaches private addresses as before
        bridge = server.Bridge(env)
        assert not (await bridge.call_tool("get_current_context", {})).is_error
        assert {r.path.split("/")[1] for r in fake.requests} == {"mcp"}
        await bridge.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("access", ["Direct", "json2", "directly", "module,direct"])
async def test_an_unknown_way_stops_every_call(odoo: DirectOdoo, access: str) -> None:
    with pytest.raises(OdooNotConfigured) as caught:
        config.from_env(_env(odoo.url, ODOO_ACCESS=access))
    assert access not in str(caught.value)
    bridge = server.Bridge(_env(odoo.url, ODOO_ACCESS=access))
    answer = await bridge.call_tool("list_models", {})
    assert answer.is_error
    assert "how oc8 reaches this Odoo" in answer.content[0].text
    assert odoo.requests == []


def test_the_settings_carry_the_choice() -> None:
    settings = config.from_env(_env("https://odoo.example.com", ODOO_MODELS='{"a":"read"}'))
    assert (settings.access, settings.models) == ("direct", '{"a":"read"}')
    assert "read" not in repr(settings)
