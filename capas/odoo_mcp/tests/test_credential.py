"""validate_odoo_login is the odoo_login credential type's real
validate_entry_point (§ credential.py's own docstring): a live-observed bug
had it entirely unwired, so the Credentials page's "Test" button reported
success unconditionally without ever asking Odoo. A second live-observed
bug had it call `/web/session/authenticate`, which Odoo refuses for an API
key by design -- so it reported "Access Denied" for credentials that work
fine in real use. These tests exercise the function directly against a
fake httpx transport -- no real Odoo needed."""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from oc8 import config
from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import CredentialTypeSpec, SetupFieldSpec, parse_manifest
from oc8.credentials.errors import CredentialCheckFailed

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS = str(Path(__file__).resolve().parent)


def _evict() -> None:
    for _stale in [n for n in sys.modules if n.partition(".")[0] in ("credential", "mcp_bridge")]:
        del sys.modules[_stale]


_evict()
sys.path[:0] = [str(PLUGIN_ROOT), TESTS]

import credential  # noqa: E402
from credential import opens_something, validate_odoo_login  # noqa: E402
from mcp_bridge import policy  # noqa: E402
from mcp_bridge.policy import AREAS, Policy  # noqa: E402
from odoo_direct_server import DB, KEY, LOGIN, PASSWORD, DirectOdoo, Raised  # noqa: E402
from odoo_module_server import Reply, Request  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
sys.path.remove(TESTS)
_evict()

pytestmark = pytest.mark.asyncio

_VALUES = {
    "url": "https://odoo.acme.test",
    "database": "oc8",
    "username": "admin",
    "password": "sk-odoo-test",
}


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Names resolve to a public address; IP literals and localhost stay put."""
    import ipaddress

    def resolve(host: str) -> list[str]:
        if host == "localhost":
            return ["127.0.0.1"]
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return ["93.184.216.34"]
        return [host]

    monkeypatch.setattr("oc8.net.outbound.resolve_ips", resolve)


def _patch_post(monkeypatch: pytest.MonkeyPatch, json_body: dict[str, object]) -> None:
    async def fake_post(
        self: httpx.AsyncClient, url: str, json: dict[str, object] | None = None, **kw: object
    ) -> httpx.Response:
        return httpx.Response(200, json=json_body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)


async def test_a_truthy_uid_result_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_post(monkeypatch, {"jsonrpc": "2.0", "id": None, "result": 2})
    assert await validate_odoo_login(_VALUES) == _VALUES["username"]


async def test_an_access_denied_error_body_is_rejected_with_the_real_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A JSON-RPC `error` envelope (rare for common.authenticate, but the
    transport can still surface one, e.g. a malformed db name)."""
    _patch_post(
        monkeypatch,
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {
                "code": 0,
                "message": "Odoo Server Error",
                "data": {"name": "odoo.exceptions.AccessDenied", "message": "Access Denied"},
            },
        },
    )
    with pytest.raises(ValueError, match="Access Denied"):
        await validate_odoo_login(_VALUES)


async def test_a_false_result_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """The live-observed shape for bad credentials: HTTP 200, no error
    envelope, `result` is the bare literal `false` -- common.authenticate's
    documented failure return, not an exception."""
    _patch_post(monkeypatch, {"jsonrpc": "2.0", "id": None, "result": False})
    with pytest.raises(ValueError, match="invalid username, password, or API key"):
        await validate_odoo_login(_VALUES)


async def test_unreachable_host_raises_a_clean_value_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(self: httpx.AsyncClient, *a: object, **kw: object) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx.AsyncClient, "post", boom)
    with pytest.raises(ValueError, match=r"^could not reach the Odoo server$"):
        await validate_odoo_login(_VALUES)


@pytest.mark.parametrize("missing", ["url", "database", "username", "password"])
async def test_each_required_field_is_checked_before_any_network_call(missing: str) -> None:
    values = dict(_VALUES)
    values[missing] = ""
    with pytest.raises(ValueError, match=missing):
        await validate_odoo_login(values)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8069",
        "http://10.0.0.5",
        "http://169.254.169.254",
        "http://[::1]",
        "ftp://x.test",
    ],
)
async def test_internal_addresses_are_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    async def boom(self: httpx.AsyncClient, *a: object, **kw: object) -> httpx.Response:
        raise AssertionError("no request may be made")

    monkeypatch.setattr(httpx.AsyncClient, "post", boom)
    with pytest.raises(ValueError, match="not reachable"):
        await validate_odoo_login({**_VALUES, "url": url})


@pytest.mark.parametrize("answer", [["10.1.1.1"], []], ids=["internal", "unknown"])
async def test_the_direct_way_names_the_operators_setting_in_one_wording(
    monkeypatch: pytest.MonkeyPatch, answer: list[str]
) -> None:
    monkeypatch.setattr("oc8.net.outbound.resolve_ips", lambda host: answer)
    direct = {**_VALUES, "access": "direct"}
    said = []
    for asked in (False, True):  # its own guard, and the core's before it
        with pytest.raises(CredentialCheckFailed) as failed:
            await validate_odoo_login(direct, address_refused=asked)
        assert failed.value.reason == "address_refused"
        said.append(str(failed.value))
    assert said[0] == said[1] and "OC8_OUTBOUND_ALLOWED_PRIVATE" in said[0]
    assert "cannot be found, or it is internal" in said[0] and "odoo.acme" not in said[0]


async def test_a_name_resolving_to_a_private_address_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("oc8.net.outbound.resolve_ips", lambda host: ["93.184.216.34", "10.1.1.1"])
    with pytest.raises(ValueError, match="not reachable"):
        await validate_odoo_login(_VALUES)


async def test_the_request_is_pinned_to_the_checked_address_and_follows_no_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.net.outbound import PinnedTransport

    seen: dict[str, object] = {}
    _patch_post(monkeypatch, {"jsonrpc": "2.0", "id": None, "result": 2})
    real = httpx.AsyncClient

    def factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        seen.update(kwargs)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    await validate_odoo_login(_VALUES)
    assert seen["follow_redirects"] is False
    transport = seen["transport"]
    assert isinstance(transport, PinnedTransport)
    assert transport._ip == "93.184.216.34"


async def test_a_redirect_answer_is_an_error_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_post(self: httpx.AsyncClient, url: str, **kw: object) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"location": "http://169.254.169.254/latest"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    with pytest.raises(ValueError, match=r"^Odoo answered with HTTP 302$"):
        await validate_odoo_login(_VALUES)


async def test_http_and_parse_errors_are_neutral(monkeypatch: pytest.MonkeyPatch) -> None:
    async def server_error(self: httpx.AsyncClient, url: str, **kw: object) -> httpx.Response:
        return httpx.Response(
            500, text="secret sk-live-1 http://10.0.0.9", request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", server_error)
    with pytest.raises(ValueError) as err:
        await validate_odoo_login(_VALUES)
    assert str(err.value) == "Odoo answered with HTTP 500"

    async def not_json(self: httpx.AsyncClient, url: str, **kw: object) -> httpx.Response:
        return httpx.Response(
            200, text="<html>sk-live-1 http://10.0.0.9</html>", request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", not_json)
    with pytest.raises(ValueError) as err2:
        await validate_odoo_login(_VALUES)
    assert "sk-live-1" not in str(err2.value) and "10.0.0.9" not in str(err2.value)


@pytest.mark.parametrize("access", ["", "direct"])
@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(502, text="<html>Bad Gateway</html>"),
        httpx.Response(503, text="<html>Service Unavailable</html>"),
        httpx.Response(200, text="<html>Maintenance</html>"),
        httpx.Response(302, headers={"location": "https://odoo.acme.test/web"}),
        httpx.Response(
            200,
            json={
                "error": {
                    "message": "Odoo Server Error",
                    "data": {"name": "psycopg2.OperationalError", "message": "is starting up"},
                }
            },
        ),
    ],
    ids=["502", "503", "page", "redirect", "database"],
)
async def test_an_odoo_that_is_down_is_no_refused_login(
    monkeypatch: pytest.MonkeyPatch, answer: httpx.Response, access: str
) -> None:
    async def down(self: httpx.AsyncClient, url: str, **kw: object) -> httpx.Response:
        answer.request = httpx.Request("POST", url)
        return answer

    monkeypatch.setattr(httpx.AsyncClient, "post", down)
    with pytest.raises(CredentialCheckFailed) as failed:
        await validate_odoo_login({**_VALUES, "access": access})
    assert failed.value.reason == "invalid"


async def test_an_upstream_error_message_is_not_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_post(
        monkeypatch,
        {
            "error": {
                "message": "boom",
                "data": {"message": "db at http://10.0.0.9 token sk-live-1"},
            }
        },
    )
    with pytest.raises(ValueError) as err:
        await validate_odoo_login(_VALUES)
    assert "sk-live-1" not in str(err.value) and "10.0.0.9" not in str(err.value)


# ---- the direct way, against a server that knows Odoo's own names ----------

_AREAS = '{"area_contacts":"read"}'


@pytest_asyncio.fixture(params=[19, 17], ids=["json2", "jsonrpc"])
async def odoo(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[DirectOdoo]:
    monkeypatch.setattr(config.get_settings(), "outbound_allowed_private", "127.0.0.1")
    fake = DirectOdoo(request.param)
    await fake.start()
    yield fake
    await fake.stop()


def _direct(odoo: DirectOdoo, **changes: str) -> dict[str, str]:
    values = {"url": odoo.url, "database": DB, "username": LOGIN, "password": KEY}
    return {**values, "access": "direct", "models": _AREAS, **changes}


async def _refused(values: dict[str, str]) -> CredentialCheckFailed:
    with pytest.raises(CredentialCheckFailed) as err:
        await validate_odoo_login(values)
    for private in (values["url"], DB, LOGIN, KEY, PASSWORD, "db-host-7", "debug-only"):
        assert private not in str(err.value)
    return err.value


@pytest.mark.parametrize("secret", [KEY, PASSWORD, f" {KEY}\n", f"{PASSWORD}\n"])
async def test_a_direct_login_passes_with_a_key_or_a_password(
    odoo: DirectOdoo, secret: str
) -> None:
    assert await validate_odoo_login(_direct(odoo, password=secret)) == LOGIN


async def test_a_key_of_another_user_is_refused(odoo: DirectOdoo) -> None:
    odoo.key_uid = 9
    failed = await _refused(_direct(odoo))
    assert failed.reason == "auth"
    if odoo.version == 19:
        assert "belongs to another user" in str(failed)


async def test_a_key_of_another_user_is_refused_without_jsonrpc(odoo: DirectOdoo) -> None:
    if odoo.version != 19:
        pytest.skip("only JSON-2 says whose key it is")
    del odoo.routes["/jsonrpc"]
    assert await validate_odoo_login(_direct(odoo)) == LOGIN
    odoo.key_uid = 9
    assert "belongs to another user" in str(await _refused(_direct(odoo)))
    odoo.own_login = lambda: Reply(403, b"{}")
    assert "could not check which user" in str(await _refused(_direct(odoo)))
    # A password has no way in here.
    assert "API key" in str(await _refused(_direct(odoo, password=PASSWORD)))


async def test_an_old_odoo_without_jsonrpc_is_named(odoo: DirectOdoo) -> None:
    if odoo.version != 17:
        pytest.skip("JSON-2 is there from 19 on")
    del odoo.routes["/jsonrpc"]
    failed = await _refused(_direct(odoo))
    assert "/jsonrpc" in str(failed) and failed.reason == "unreachable"


@pytest.mark.parametrize("change", [{"password": "wrong"}, {"username": "nobody"}])
async def test_a_wrong_direct_login_is_refused(odoo: DirectOdoo, change: dict[str, str]) -> None:
    assert (await _refused(_direct(odoo, **change))).reason == "auth"


async def test_a_wrong_database_does_not_repeat_odoos_words(odoo: DirectOdoo) -> None:
    failed = await _refused(_direct(odoo, database="other"))
    assert "database name" in str(failed)


async def test_a_failure_inside_odoo_is_not_repeated(odoo: DirectOdoo) -> None:
    def fail() -> None:
        raise Raised("builtins.OSError", "at db-host-7")

    odoo._common_version = fail  # type: ignore[assignment, method-assign]
    await _refused(_direct(odoo))


@pytest.mark.parametrize("chosen", ["", "{}", '{"res.groups":"read","ir.cron":"write"}'])
async def test_a_direct_login_without_an_area_says_so(odoo: DirectOdoo, chosen: str) -> None:
    failed = await _refused(_direct(odoo, models=chosen))
    assert "no area is chosen" in str(failed) and failed.reason == "nothing_allowed"
    # Not before the login itself is known to work.
    assert "no area" not in str(await _refused(_direct(odoo, models=chosen, password="wrong")))


_NAMES = (
    *("res.partner", "x_custom", "sale.order", "a.b_c", "area_unknown", "area_", "irrigation.plan"),
    *("ir.model", "ir.attachment", "ir.cron", "ir.model.fields", "ir", "base", "base.import"),
    *("base_import.mapping", "res.users", "res.users.apikeys", "res.groups", "res.config.settings"),
    *("res.company", "auth_totp.device", "authority.x", "ai.agent", "iap.account", "mcp.server"),
    *("payment.provider", "fetchmail.server", "bus.bus", "business.x", "Sale Order", "a..b"),
    *("certificate.key", "google.calendar.credentials", "mail.ice.server", "mail.mail"),
)


@pytest.mark.parametrize("name", [*AREAS, *_NAMES])
@pytest.mark.parametrize("level", ["read", "write", "delete", "admin"])
async def test_what_counts_as_chosen_is_what_the_bridge_opens(name: str, level: str) -> None:
    for chosen in ({name: level}, {"res.groups": "read", name: level}):
        raw = json.dumps(chosen)
        assert opens_something(raw) is bool(Policy.parse(raw).models()), raw


async def test_the_rule_for_what_is_never_open_is_the_bridges_own() -> None:
    """The names above cannot show a kind of model the bridge closes later."""
    assert credential._NEVER.pattern == policy._NEVER.pattern
    assert credential._NOT_NEVER == policy._NOT_NEVER
    assert credential._MODEL_NAME.pattern == policy.MODEL_NAME.pattern
    assert set(AREAS) == credential._AREAS


@pytest.mark.parametrize("raw", ["", " ", "{}", "[]", "null", "{broken", '{"area_crm":1}'])
async def test_a_list_that_cannot_be_read_opens_nothing(raw: str) -> None:
    assert opens_something(raw) is False
    assert Policy.parse(raw).models() == []


@pytest.mark.parametrize("access", ["direct", "module"])
@pytest.mark.parametrize("status", [401, 403])
async def test_a_firewall_in_front_of_odoo_is_not_a_wrong_password(
    odoo: DirectOdoo, status: int, access: str
) -> None:
    odoo.routes["/jsonrpc"] = lambda request: Reply(status, b"<html>blocked</html>")
    failed = await _refused(_direct(odoo, access=access))
    assert failed.reason == "unreachable" and "firewall or proxy" in str(failed)


async def test_every_direct_request_names_the_database_and_brings_no_cookie_back(
    odoo: DirectOdoo,
) -> None:
    jsonrpc = odoo.routes["/jsonrpc"]

    async def with_cookie(request: Request) -> Reply:
        answer = await jsonrpc(request)
        return Reply(answer.status, answer.body, {"Set-Cookie": "session_id=someone; Path=/"})

    odoo.routes["/jsonrpc"] = with_cookie
    await validate_odoo_login(_direct(odoo))
    assert len(odoo.requests) > 1
    for request in odoo.requests:
        assert request.headers["x-odoo-database"] == DB
        assert "cookie" not in request.headers


async def test_the_module_way_asks_what_it_always_asked(odoo: DirectOdoo) -> None:
    values = _direct(odoo, access="module", models="")
    assert await validate_odoo_login(values) == LOGIN
    del values["access"]
    assert await validate_odoo_login(values) == LOGIN
    assert odoo.services() == ["authenticate", "authenticate"]


async def test_the_direct_check_stays_behind_the_cores_guard(
    odoo: DirectOdoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.get_settings(), "outbound_allowed_private", "")
    assert (await _refused(_direct(odoo))).reason == "address_refused"
    assert odoo.requests == []


async def test_a_redirect_is_not_followed_on_the_direct_way(odoo: DirectOdoo) -> None:
    there = {"Location": f"{odoo.url}/elsewhere"}
    odoo.routes["/jsonrpc"] = lambda request: Reply(302, b"", there)
    await _refused(_direct(odoo))
    assert {request.path for request in odoo.requests} == {"/jsonrpc"}


# ---- what the login form offers --------------------------------------------


def _login_type() -> CredentialTypeSpec:
    found = find_plugin("odoo_mcp", [str(PLUGIN_ROOT.parent)])
    assert found is not None and found.manifest is not None, found and found.error
    (login,) = parse_manifest(found.manifest).credential_types
    return login


def _field(key: str) -> SetupFieldSpec:
    return next(f for f in _login_type().fields if f.key == key)


async def test_the_areas_offered_are_the_areas_the_bridge_knows() -> None:
    field = _field("models")
    assert {entry.key for entry in field.entries} == set(AREAS)
    assert [level.key for level in field.levels] == ["read", "write", "delete"]


async def test_a_new_login_starts_directly_with_nothing_to_delete() -> None:
    switch, areas = _field("access"), _field("models")
    assert (switch.default, switch.preselect) == ("module", "direct")
    assert not switch.names_account and not areas.names_account and not areas.required
    chosen = json.loads(areas.preselect)
    assert chosen == {**dict.fromkeys(AREAS, "write"), "area_products": "read"}
    suggested = Policy.parse(areas.preselect)
    assert suggested.note() is None
    assert "delete" not in {suggested.level(model) for model in suggested.models()}


async def test_every_text_of_the_login_and_its_setup_is_there_in_german() -> None:
    found = find_plugin("odoo_mcp", [str(PLUGIN_ROOT.parent)])
    assert found is not None and found.manifest is not None
    setup = parse_manifest(found.manifest).setup
    assert setup is not None
    texts = {setup.title, setup.description, setup.submit_label}
    for field in [*_login_type().fields, *setup.fields]:
        texts |= {field.label, field.help, *field.option_labels.values()}
        texts |= {level.label for level in field.levels}
        texts |= {text for entry in field.entries for text in (entry.label, entry.help)}
    assert not {text for text in texts if text} - set(found.i18n["de"])


async def test_only_the_way_through_the_add_on_needs_the_add_on() -> None:
    found = find_plugin("odoo_mcp", [str(PLUGIN_ROOT.parent)])
    assert found is not None and found.manifest is not None
    setup = parse_manifest(found.manifest).setup
    assert setup is not None
    assert "must already be installed" not in setup.description
    assert "directly" in setup.description
    # The login's form asks for the switch, the setup does not ask again.
    assert [field.kind for field in setup.fields] == ["department", "credential"]
