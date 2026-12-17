"""The connection test for a `wordpress_site` login: one read of the user the
application password belongs to, a readable reason when it fails, and never
the password in that reason."""

from __future__ import annotations

import base64
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import httpx
import pytest

from oc8.credentials.errors import CredentialCheckFailed

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SITE = "https://blog.example.org"
PUBLIC_IP = "93.184.216.34"
USER = "oc8-editor"
PASSWORD = "abcd EFGH ijkl MNOP qrst UVWX"
TOKEN = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
VALUES = {"url": SITE + "/", "username": USER, "application_password": PASSWORD}

pytestmark = pytest.mark.asyncio


def _evict() -> None:
    for name in [
        n
        for n in sys.modules
        if n in {"mcp_bridge", "credential"} or n.startswith(("mcp_bridge.", "credential."))
    ]:
        del sys.modules[name]


def _import_credential() -> ModuleType:
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    try:
        import credential
    finally:
        sys.path.remove(str(PLUGIN_ROOT))
        _evict()
    return credential


_CREDENTIAL = _import_credential()


@pytest.fixture
def core_client() -> ModuleType:
    """`mcp_bridge/client.py` as the core process loads it, by file path."""
    loaded: ModuleType = _CREDENTIAL._load_client()
    return loaded


@pytest.fixture
def serve(
    core_client: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]]]:
    for name in ("WP_URL", "WP_USERNAME", "WP_APP_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(core_client, "_root", None)

    def install(
        handler: Callable[[httpx.Request], httpx.Response],
    ) -> list[httpx.Request]:
        seen: list[httpx.Request] = []

        def wrapped(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path == "/wp-json/" and not request.url.query:
                return httpx.Response(200, json={"name": "Blog", "namespaces": ["wp/v2"]})
            return handler(request)

        # The check never uses the bridge's module-wide transport: it connects
        # through core's PinnedTransport, whose inner transport this fakes.
        monkeypatch.setattr(_CREDENTIAL, "_inner", httpx.MockTransport(wrapped))
        monkeypatch.setattr(core_client, "transport", httpx.MockTransport(_never))
        return seen

    monkeypatch.setattr(_CREDENTIAL, "_resolve", lambda host: [PUBLIC_IP])
    yield install


def _never(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"the module-wide transport was used for {request.url}")


def _me(request: httpx.Request) -> httpx.Response:
    if request.headers.get("Authorization") != f"Basic {TOKEN}":
        return httpx.Response(
            401,
            json={
                "code": "incorrect_password",
                "message": f"The provided password for {USER} is an invalid application password.",
            },
        )
    return httpx.Response(
        200,
        json={
            "id": 3,
            "name": "Ana Editor",
            "slug": "oc8-editor",
            "roles": ["editor"],
            "capabilities": {"edit_posts": True},
        },
    )


async def test_the_core_copy_of_the_client_has_its_own_module_name(
    core_client: ModuleType,
) -> None:
    assert core_client.__name__ == "oc8_capa_wordpress_client"
    assert "mcp_bridge" not in sys.modules


async def test_a_good_login_names_the_user_and_roles_with_one_read(
    serve: Callable[..., list[httpx.Request]], core_client: ModuleType
) -> None:
    seen = serve(_me)

    label = await _CREDENTIAL.validate_wordpress_site(dict(VALUES))

    assert label == "Ana Editor (editor)"
    api = [r for r in seen if r.url.path != "/wp-json/"]
    assert [(r.method, r.url.path, dict(r.url.params)) for r in api] == [
        ("GET", "/wp-json/wp/v2/users/me", {"context": "edit"})
    ]
    assert all(PASSWORD not in str(r.url) for r in seen)
    # A check never pins the API root for the bridge's own process-wide cache.
    assert core_client._root is None


async def test_a_wrong_password_fails_as_auth_without_the_password(
    serve: Callable[..., list[httpx.Request]],
) -> None:
    serve(_me)
    wrong = "zzzz YYYY xxxx WWWW vvvv UUUU"

    with pytest.raises(CredentialCheckFailed) as failed:
        await _CREDENTIAL.validate_wordpress_site({**VALUES, "application_password": wrong})

    assert failed.value.reason == "auth"
    detail = failed.value.detail or ""
    assert "application password" in detail
    # Fixed wording: WordPress's own message is never echoed.
    assert "invalid application password" not in detail and USER not in detail
    for secret in (wrong, PASSWORD, base64.b64encode(f"{USER}:{wrong}".encode()).decode()):
        assert secret not in detail
        assert secret not in failed.value.internal
        assert secret not in str(failed.value)


async def test_an_unreachable_site_is_not_a_bad_password(
    serve: Callable[..., list[httpx.Request]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"no route for {PASSWORD}")

    serve(_me)
    monkeypatch.setattr(_CREDENTIAL, "_inner", httpx.MockTransport(down))

    with pytest.raises(CredentialCheckFailed) as failed:
        await _CREDENTIAL.validate_wordpress_site(dict(VALUES))

    assert failed.value.reason == "unreachable"
    assert PASSWORD not in str(failed.value)


@pytest.mark.parametrize(
    ("values", "match", "reason"),
    [
        ({**VALUES, "url": "http://blog.example.org"}, "https", "invalid"),
        ({**VALUES, "url": ""}, "site address", "invalid"),
        ({**VALUES, "url": "  "}, "site address", "invalid"),
        ({**VALUES, "username": " "}, "username", "auth"),
        ({**VALUES, "application_password": ""}, "application password", "auth"),
    ],
)
async def test_an_incomplete_login_is_refused_before_any_call(
    serve: Callable[..., list[httpx.Request]], values: dict[str, str], match: str, reason: str
) -> None:
    """A missing or unusable site address is a URL problem, not a bad login."""
    seen = serve(_me)

    with pytest.raises(CredentialCheckFailed, match=match) as failed:
        await _CREDENTIAL.validate_wordpress_site(values)

    assert failed.value.reason == reason
    assert seen == []


async def test_the_check_connects_to_the_address_core_checked(
    serve: Callable[..., list[httpx.Request]],
) -> None:
    seen = serve(_me)

    await _CREDENTIAL.validate_wordpress_site(dict(VALUES))

    assert seen and all(r.url.host == PUBLIC_IP for r in seen)
    assert all(r.headers["Host"] == "blog.example.org" for r in seen)
    assert all(r.extensions.get("sni_hostname") == "blog.example.org" for r in seen)


@pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "fd00::1"])
async def test_an_internal_address_is_refused_before_any_call(
    serve: Callable[..., list[httpx.Request]], monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    seen = serve(_me)
    monkeypatch.setattr(_CREDENTIAL, "_resolve", lambda host: [PUBLIC_IP, address])

    with pytest.raises(CredentialCheckFailed) as failed:
        await _CREDENTIAL.validate_wordpress_site(dict(VALUES))

    assert failed.value.reason == "unreachable"
    assert address not in str(failed.value)
    assert seen == []


async def test_a_local_site_address_is_refused_unless_the_operator_allows_it(
    serve: Callable[..., list[httpx.Request]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`http://localhost` passes the client's own scheme rule; core's outbound
    rule still refuses loopback (OC8_OUTBOUND_ALLOWED_PRIVATE opens it)."""
    seen = serve(_me)
    monkeypatch.setattr(_CREDENTIAL, "_resolve", lambda host: ["127.0.0.1"])

    with pytest.raises(CredentialCheckFailed) as failed:
        await _CREDENTIAL.validate_wordpress_site({**VALUES, "url": "http://localhost:8082"})

    assert failed.value.reason == "unreachable"
    assert seen == []


async def test_a_redirect_is_not_followed_and_its_target_not_shown(
    serve: Callable[..., list[httpx.Request]],
) -> None:
    def redirect(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta"})

    seen = serve(redirect)

    with pytest.raises(CredentialCheckFailed) as failed:
        await _CREDENTIAL.validate_wordpress_site(dict(VALUES))

    text = f"{failed.value} {failed.value.detail} {failed.value.internal}"
    assert "169.254" not in text and "latest" not in text
    assert "Site Address" in (failed.value.detail or "")
    assert [r.url.path for r in seen] == ["/wp-json/", "/wp-json/wp/v2/users/me"]


@pytest.mark.parametrize("status", [400, 403, 404, 500])
async def test_an_upstream_message_is_never_echoed(
    serve: Callable[..., list[httpx.Request]], status: int
) -> None:
    def leaky(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            json={"code": "db_internal_10_1_2_3", "message": "SELECT at db.internal:5432 failed"},
        )

    serve(leaky)

    with pytest.raises(CredentialCheckFailed) as failed:
        await _CREDENTIAL.validate_wordpress_site(dict(VALUES))

    text = f"{failed.value} {failed.value.detail} {failed.value.internal}"
    assert "db.internal" not in text and "db_internal" not in text and "SELECT" not in text


async def test_the_client_refuses_a_login_without_a_guarded_transport(
    core_client: ModuleType,
) -> None:
    login = core_client.Login(url=SITE, username=USER, password=PASSWORD)
    with pytest.raises(core_client.WordPressError) as caught:
        await core_client.check_login(login)
    assert caught.value.code == "unguarded"
