"""The connection test for a `whatsapp_cloud` login: one read of the phone
number, a readable reason when it fails, and never Meta's own text or the
token in that reason."""

from __future__ import annotations

from collections.abc import Callable
from types import ModuleType

import httpx
import pytest

from oc8.credentials.errors import CredentialCheckFailed

from .conftest import PHONE_NUMBER_ID, WABA_ID

TOKEN = "EAAG-core-check-token-0123456789"
PUBLIC_IP = "157.240.0.35"
VALUES = {
    "phone_number_id": PHONE_NUMBER_ID,
    "waba_id": WABA_ID,
    "access_token": TOKEN,
    "app_secret": "0123456789abcdef",
    "verify_token": "a-long-random-verify-token",
}

pytestmark = pytest.mark.asyncio

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def serve(
    wa_credential: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Handler], list[httpx.Request]]:
    monkeypatch.setattr(wa_credential, "_resolve", lambda host: [PUBLIC_IP])

    def install(handler: Handler) -> list[httpx.Request]:
        seen: list[httpx.Request] = []

        def wrapped(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return handler(request)

        monkeypatch.setattr(wa_credential, "_inner", httpx.MockTransport(wrapped))
        return seen

    return install


def _number(request: httpx.Request) -> httpx.Response:
    if request.headers.get("Authorization") != f"Bearer {TOKEN}":
        return httpx.Response(
            401,
            json={"error": {"code": 190, "message": f"Invalid OAuth access token {TOKEN}."}},
        )
    return httpx.Response(
        200,
        json={
            "display_phone_number": "+49 30 1234567",
            "verified_name": "Acme Shop",
            "quality_rating": "GREEN",
            "id": PHONE_NUMBER_ID,
        },
    )


async def test_a_good_login_reports_the_display_number_and_name(
    serve: Callable[[Handler], list[httpx.Request]], wa_credential: ModuleType
) -> None:
    seen = serve(_number)

    label = await wa_credential.validate_whatsapp_cloud(dict(VALUES))

    assert "+49 30 1234567" in label and "Acme Shop" in label
    assert [(r.method, r.url.path, dict(r.url.params)) for r in seen] == [
        (
            "GET",
            f"/v21.0/{PHONE_NUMBER_ID}",
            {"fields": "display_phone_number,verified_name,quality_rating"},
        )
    ]
    # Connected to the address core checked, under Meta's own name.
    assert all(r.url.host == PUBLIC_IP for r in seen)
    assert all(r.headers["Host"] == "graph.facebook.com" for r in seen)
    assert all(r.extensions.get("sni_hostname") == "graph.facebook.com" for r in seen)
    assert all(TOKEN not in str(r.url) for r in seen)


@pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "fd00::1"])
async def test_a_private_host_is_refused_before_any_call(
    serve: Callable[[Handler], list[httpx.Request]],
    wa_credential: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    address: str,
) -> None:
    seen = serve(_number)
    monkeypatch.setattr(wa_credential, "_resolve", lambda host: [PUBLIC_IP, address])

    with pytest.raises(CredentialCheckFailed) as failed:
        await wa_credential.validate_whatsapp_cloud(dict(VALUES))

    assert failed.value.reason == "unreachable"
    assert address not in str(failed.value)
    assert seen == []


async def test_a_wrong_token_fails_as_auth_without_the_token(
    serve: Callable[[Handler], list[httpx.Request]], wa_credential: ModuleType
) -> None:
    serve(_number)
    wrong = "EAAG-wrong-token-9876543210"

    with pytest.raises(CredentialCheckFailed) as failed:
        await wa_credential.validate_whatsapp_cloud({**VALUES, "access_token": wrong})

    assert failed.value.reason == "auth"
    text = f"{failed.value} {failed.value.detail} {failed.value.internal}"
    assert "Invalid OAuth" not in text
    assert wrong not in text and TOKEN not in text


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
        (400, 100, "invalid"),
        (404, 0, "invalid"),
        (429, 4, "unreachable"),
        (500, 1, "unreachable"),
        (403, 200, "auth"),
    ],
)
async def test_metas_text_is_never_echoed(
    serve: Callable[[Handler], list[httpx.Request]],
    wa_credential: ModuleType,
    status: int,
    code: int,
    reason: str,
) -> None:
    def leaky(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            json={
                "error": {
                    "code": code,
                    "message": "Unsupported get request at internal.meta:8443",
                    "error_user_msg": "Object with ID 'secret-thing' does not exist",
                }
            },
        )

    serve(leaky)

    with pytest.raises(CredentialCheckFailed) as failed:
        await wa_credential.validate_whatsapp_cloud(dict(VALUES))

    assert failed.value.reason == reason
    text = f"{failed.value} {failed.value.detail} {failed.value.internal}"
    assert "internal.meta" not in text and "secret-thing" not in text and TOKEN not in text


async def test_a_redirect_is_not_followed_and_its_target_not_shown(
    serve: Callable[[Handler], list[httpx.Request]], wa_credential: ModuleType
) -> None:
    def redirect(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta"})

    seen = serve(redirect)

    with pytest.raises(CredentialCheckFailed) as failed:
        await wa_credential.validate_whatsapp_cloud(dict(VALUES))

    text = f"{failed.value} {failed.value.detail} {failed.value.internal}"
    assert "169.254" not in text and "latest" not in text
    assert len(seen) == 1


async def test_an_unreachable_api_is_not_a_bad_token(
    serve: Callable[[Handler], list[httpx.Request]], wa_credential: ModuleType
) -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"no route with {TOKEN}")

    serve(down)

    with pytest.raises(CredentialCheckFailed) as failed:
        await wa_credential.validate_whatsapp_cloud(dict(VALUES))

    assert failed.value.reason == "unreachable"
    assert TOKEN not in str(failed.value)


@pytest.mark.parametrize(
    ("values", "match", "reason"),
    [
        ({**VALUES, "phone_number_id": ""}, "phone number ID", "invalid"),
        ({**VALUES, "phone_number_id": "12/../me"}, "phone number ID", "invalid"),
        ({**VALUES, "waba_id": "abc"}, "WhatsApp Business Account ID", "invalid"),
        ({**VALUES, "access_token": " "}, "access token", "auth"),
    ],
)
async def test_an_incomplete_login_is_refused_before_any_call(
    serve: Callable[[Handler], list[httpx.Request]],
    wa_credential: ModuleType,
    values: dict[str, str],
    match: str,
    reason: str,
) -> None:
    seen = serve(_number)

    with pytest.raises(CredentialCheckFailed, match=match) as failed:
        await wa_credential.validate_whatsapp_cloud(values)

    assert failed.value.reason == reason
    assert seen == []
