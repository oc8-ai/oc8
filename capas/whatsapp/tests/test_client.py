"""The Cloud API client against a fake Meta: error codes, the token, uploads,
media downloads and the template list."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import ModuleType

import httpx
import pytest

from .conftest import GRAPH, PHONE_NUMBER_ID, TOKEN, WABA_ID, FakeMeta

META_TEXT = "Message failed: Re-engagement message (secret meta wording)"


def test_graph_version_is_one_constant(wa_client: ModuleType) -> None:
    assert wa_client.GRAPH_VERSION == "v21.0"
    assert wa_client.API == "https://graph.facebook.com/v21.0"


def test_every_code_has_one_fixed_message(wa_client: ModuleType) -> None:
    assert set(wa_client.MESSAGES) == {
        "window_closed",
        "auth",
        "not_found",
        "rate_limited",
        "bad_request",
        "unreachable",
        "too_large",
    }
    assert wa_client.MESSAGES["window_closed"] == (
        "The 24-hour window with this customer is closed. Send an approved template "
        "instead (whatsapp_send_template)."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("meta_code", "status", "code"),
    [
        (131047, 400, "window_closed"),
        (190, 401, "auth"),
        (10, 403, "auth"),
        (200, 403, "auth"),
        (4, 400, "rate_limited"),
        (80007, 400, "rate_limited"),
        (130429, 400, "rate_limited"),
        (100, 400, "bad_request"),
        (131009, 400, "bad_request"),
        (131026, 400, "bad_request"),
    ],
)
async def test_meta_error_codes_map_to_fixed_codes(
    wa_client: ModuleType, meta: FakeMeta, meta_code: int, status: int, code: str
) -> None:
    meta.on(
        "POST",
        "/messages$",
        {"error": {"code": meta_code, "message": META_TEXT, "error_user_msg": META_TEXT}},
        status=status,
    )
    client = wa_client.Client()
    with pytest.raises(wa_client.WhatsAppError) as caught:
        await client.post_message({"to": "4917012345678"})
    await client.aclose()
    assert caught.value.code == code
    assert str(caught.value) == wa_client.MESSAGES[code]
    assert "meta wording" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "auth"),
        (403, "auth"),
        (404, "not_found"),
        (413, "too_large"),
        (429, "rate_limited"),
        (500, "unreachable"),
        (302, "unreachable"),
        (422, "bad_request"),
    ],
)
async def test_http_status_without_known_meta_code(
    wa_client: ModuleType, meta: FakeMeta, status: int, code: str
) -> None:
    meta.on(
        "GET",
        "/message_templates",
        lambda r: httpx.Response(
            status,
            json={"error": {"message": META_TEXT}},
            headers={"location": "https://x.example"},
        ),
    )
    client = wa_client.Client()
    with pytest.raises(wa_client.WhatsAppError) as caught:
        await client.templates()
    await client.aclose()
    assert caught.value.code == code
    assert "meta wording" not in str(caught.value)
    assert "x.example" not in str(caught.value)


@pytest.mark.asyncio
async def test_unreachable_never_names_the_token(wa_client: ModuleType, meta: FakeMeta) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with {request.headers['authorization']}")

    meta.on("POST", "/messages$", boom)
    client = wa_client.Client()
    with pytest.raises(wa_client.WhatsAppError) as caught:
        await client.post_message({})
    await client.aclose()
    assert caught.value.code == "unreachable"
    assert TOKEN not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.asyncio
async def test_missing_login_is_refused_without_a_call(
    wa_client: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(wa_client.ACCESS_TOKEN_ENV)
    client = wa_client.Client()
    with pytest.raises(wa_client.WhatsAppError) as caught:
        await client.post_message({})
    await client.aclose()
    assert caught.value.code == "auth"


@pytest.mark.asyncio
async def test_post_message_sends_bearer_to_the_phone_number(
    wa_client: ModuleType, meta: FakeMeta
) -> None:
    meta.accept_messages()
    client = wa_client.Client()
    answer = await client.post_message({"messaging_product": "whatsapp"})
    await client.aclose()
    assert answer["messages"][0]["id"] == "wamid.1"
    seen = meta.calls("POST")[0]
    assert seen.path == f"{GRAPH}/{PHONE_NUMBER_ID}/messages"
    assert seen.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.asyncio
async def test_upload_media_is_multipart_with_messaging_product(
    wa_client: ModuleType, meta: FakeMeta
) -> None:
    meta.accept_uploads()
    client = wa_client.Client()
    media_id = await client.upload_media(b"%PDF-1.4 data", "application/pdf", "offer.pdf")
    await client.aclose()
    assert media_id == "media-1"
    seen = meta.calls("POST", "/media")[0]
    assert seen.headers["content-type"].startswith("multipart/form-data")
    assert b'name="messaging_product"' in seen.raw
    assert b"whatsapp" in seen.raw
    assert b'filename="offer.pdf"' in seen.raw
    assert b"%PDF-1.4 data" in seen.raw


@pytest.mark.asyncio
async def test_upload_over_25_mib_refused_without_a_call(
    wa_client: ModuleType, meta: FakeMeta
) -> None:
    client = wa_client.Client()
    with pytest.raises(wa_client.WhatsAppError) as caught:
        await client.upload_media(b"x" * (25 * 1024 * 1024 + 1), "video/mp4", "v.mp4")
    await client.aclose()
    assert caught.value.code == "too_large"
    assert meta.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://lookaside.fbsbx.com/x",
        "https://evil.example/x",
        "https://fbsbx.com.evil.example/x",
        "https://lookaside.fbsbx.com@evil.example/x",
    ],
)
async def test_download_refuses_non_meta_hosts(
    wa_client: ModuleType, meta: FakeMeta, url: str
) -> None:
    client = wa_client.Client()
    with pytest.raises(wa_client.WhatsAppError):
        await client.download(url)
    await client.aclose()
    assert meta.seen == []


class _Streamed(httpx.AsyncByteStream):
    """A body httpx has not read yet, as on the real network: `MockTransport`
    hands it over unread, unlike `httpx.Response(content=...)`."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


_MiB = 1024 * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"content-length": "10"}])
async def test_download_caps_at_25_mib_while_reading(
    wa_client: ModuleType, meta: FakeMeta, headers: dict[str, str]
) -> None:
    """No stated length, or a lying small one: only the byte counter stops it."""
    served: list[int] = []

    class Counting(_Streamed):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(30):
                served.append(_MiB)
                yield b"x" * _MiB

    meta.on(
        "GET",
        "lookaside.fbsbx.com",
        lambda r: httpx.Response(200, headers=headers, stream=Counting([])),
    )
    client = wa_client.Client()
    with pytest.raises(wa_client.WhatsAppError) as caught:
        await client.download("https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1")
    await client.aclose()
    assert caught.value.code == "too_large"
    # It stopped reading at the cap, not after the whole body.
    assert len(served) == 26


@pytest.mark.asyncio
async def test_download_refuses_a_stated_length_over_25_mib_before_reading(
    wa_client: ModuleType, meta: FakeMeta
) -> None:
    served: list[bytes] = []

    class Tracking(_Streamed):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            served.append(b"x")
            yield b"x"

    meta.on(
        "GET",
        "lookaside.fbsbx.com",
        lambda r: httpx.Response(
            200, headers={"content-length": str(26 * _MiB)}, stream=Tracking([])
        ),
    )
    client = wa_client.Client()
    with pytest.raises(wa_client.WhatsAppError) as caught:
        await client.download("https://lookaside.fbsbx.com/x")
    await client.aclose()
    assert caught.value.code == "too_large"
    assert served == []


@pytest.mark.asyncio
async def test_download_returns_a_streamed_body(wa_client: ModuleType, meta: FakeMeta) -> None:
    meta.on(
        "GET",
        "lookaside.fbsbx.com",
        lambda r: httpx.Response(200, stream=_Streamed([b"ab", b"cd"])),
    )
    client = wa_client.Client()
    assert await client.download("https://lookaside.fbsbx.com/x") == b"abcd"
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "not_found"), (401, "auth"), (403, "auth"), (302, "unreachable"), (500, "unreachable")],
)
async def test_download_error_answer_maps_by_status_on_an_unread_stream(
    wa_client: ModuleType, meta: FakeMeta, status: int, code: str
) -> None:
    body = b'{"error": {"code": 131047, "message": "secret meta wording"}}'
    meta.on(
        "GET",
        "lookaside.fbsbx.com",
        lambda r: httpx.Response(
            status, headers={"location": "https://evil.example/steal"}, stream=_Streamed([body])
        ),
    )
    client = wa_client.Client()
    with pytest.raises(wa_client.WhatsAppError) as caught:
        await client.download("https://lookaside.fbsbx.com/x")
    await client.aclose()
    assert caught.value.code == code
    assert "evil.example" not in str(caught.value)
    assert "meta wording" not in str(caught.value)
    assert len(meta.seen) == 1


@pytest.mark.asyncio
async def test_token_goes_only_with_graph_and_media_requests(
    wa_client: ModuleType, meta: FakeMeta
) -> None:
    meta.accept_messages()
    meta.on("GET", "lookaside.fbsbx.com", b"data")
    client = wa_client.Client()
    await client.post_message({})
    await client.download("https://lookaside.fbsbx.com/x")
    http = client._http
    assert http is not None
    assert "authorization" not in http.headers
    await client.aclose()
    assert [s.headers["authorization"] for s in meta.seen] == [f"Bearer {TOKEN}"] * 2


@pytest.mark.asyncio
async def test_download_does_not_follow_redirects(wa_client: ModuleType, meta: FakeMeta) -> None:
    meta.on(
        "GET",
        "lookaside.fbsbx.com",
        lambda r: httpx.Response(302, headers={"location": "https://evil.example/steal"}),
    )
    client = wa_client.Client()
    with pytest.raises(wa_client.WhatsAppError) as caught:
        await client.download("https://lookaside.fbsbx.com/x")
    await client.aclose()
    assert "evil.example" not in str(caught.value)
    assert len(meta.seen) == 1


@pytest.mark.asyncio
async def test_media_info_refuses_odd_ids(wa_client: ModuleType, meta: FakeMeta) -> None:
    client = wa_client.Client()
    for bad in ("../me", "1/2", "", "x" * 200):
        with pytest.raises(wa_client.WhatsAppError):
            await client.media_info(bad)
    await client.aclose()
    assert meta.seen == []


@pytest.mark.asyncio
async def test_templates_reads_every_page(wa_client: ModuleType, meta: FakeMeta) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("after") == "c1":
            return httpx.Response(200, json={"data": [{"name": "b"}]})
        return httpx.Response(
            200,
            json={
                "data": [{"name": "a"}],
                "paging": {"cursors": {"after": "c1"}, "next": "https://evil.example/next"},
            },
        )

    meta.on("GET", f"/{WABA_ID}/message_templates", respond)
    client = wa_client.Client()
    found = await client.templates()
    await client.aclose()
    assert [t["name"] for t in found] == ["a", "b"]
    assert all("graph.facebook.com" in s.url for s in meta.seen)


@pytest.mark.asyncio
async def test_aclose_closes_the_http_client(wa_client: ModuleType, meta: FakeMeta) -> None:
    meta.accept_messages()
    client = wa_client.Client()
    await client.post_message({})
    http = client._http
    assert http is not None
    await client.aclose()
    assert http.is_closed
