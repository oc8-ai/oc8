"""WhatsApp free chat with text and voice (spec 2026-12-08 voice input, goal 4).

A text that is not a link code and an `audio` message become free text for
Oscar; link codes and button replies parse exactly as before.
`fetch_audio` follows the Cloud API's media flow (`GET /{media-id}`, then the
returned URL with the access token) under a hard byte cap. The webhooks are
recorded Cloud API payloads (`fixtures/`); every HTTP call is answered by a
fake `send`, so no test reaches Meta.
"""

from __future__ import annotations

import json
import logging
import sys
import traceback
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from oc8.channels.notice import (
    ChannelAudioRef,
    ChannelAudioTooLarge,
    ChannelDecision,
    ChannelFreeText,
    ChannelLink,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
TOKEN = "EAAG-SECRET-access-token"
MEDIA_ID = "1210381390447129"
MB = 1024 * 1024


def _evict() -> None:
    """`channel/` is a folder name several plugins share and sys.modules is
    keyed by NAME -- mirrors telegram_approvals' tests."""
    for stale in [n for n in sys.modules if n == "channel" or n.startswith("channel.")]:
        del sys.modules[stale]


@pytest.fixture(autouse=True)
def _plugin_path() -> Iterator[None]:
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    yield
    sys.path.remove(str(PLUGIN_ROOT))
    _evict()


def _channel() -> Any:
    from channel.channel import WhatsAppChannel

    return WhatsAppChannel(token=TOKEN, phone_number_id="106540352242922", app_secret="s")


def _fixture(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((FIXTURES / name).read_text())
    return loaded


def _message(**content: object) -> dict[str, object]:
    value = {
        "metadata": {"phone_number_id": "106540352242922"},
        "messages": [{"from": "4915100", "id": "wamid.1", **content}],
    }
    return {"entry": [{"changes": [{"value": value}]}]}


def _told(exc: BaseException) -> str:
    """Everything an exception would show in a log line, traceback included."""
    return f"{exc!r} " + "".join(traceback.format_exception(exc))


class _FakeMeta:
    """Stands in for `httpx.AsyncClient.send`: the Graph API's media lookup
    and the media download. The download is served in 64 KB chunks, without
    a Content-Length when `chunked`."""

    def __init__(
        self,
        *,
        file_size: int | str | None = 9617,
        body: bytes = b"OggS" + b"\0" * 1000,
        chunked: bool = False,
        lookup_status: int = 200,
        download_status: int = 200,
        url: str | None = None,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.chunks_served = 0
        self._media = _fixture("media_response.json")
        if file_size is None:
            del self._media["file_size"]
        else:
            self._media["file_size"] = file_size
        if url is not None:
            self._media["url"] = url
        self._body = body
        self._chunked = chunked
        self._lookup_status = lookup_status
        self._download_status = download_status

    async def _stream(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._body), 64 * 1024):
            self.chunks_served += 1
            yield self._body[start : start + 64 * 1024]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _FakeMeta:
        async def send(client: Any, request: httpx.Request, **_kwargs: Any) -> httpx.Response:
            self.requests.append(request)
            if request.url.host == "graph.facebook.com":
                if self._lookup_status != 200:
                    return httpx.Response(
                        self._lookup_status, json={"error": {"code": 100}}, request=request
                    )
                return httpx.Response(200, json=self._media, request=request)
            if request.url.host == "lookaside.fbsbx.com":
                if self._download_status != 200:
                    return httpx.Response(self._download_status, request=request)
                if self._chunked:
                    return httpx.Response(200, content=self._stream(), request=request)
                return httpx.Response(200, content=self._body, request=request)
            return httpx.Response(404, request=request)

        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        return self

    @property
    def downloads(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == "lookaside.fbsbx.com"]


def _ref(size: int | None = None) -> ChannelAudioRef:
    return ChannelAudioRef(file_id=MEDIA_ID, mime="audio/ogg; codecs=opus", size=size)


_CORE = {"max_bytes": str(25 * MB)}


# ------------------------------------------------------------------ parsing


def test_a_sentence_is_free_text_for_the_assistant() -> None:
    parsed = _channel().parse_inbound(_fixture("text_webhook.json"))
    assert parsed == ChannelFreeText(
        text="Wie viele offene Tickets haben wir?",
        direct=True,
        external_id="4915112345678",
        external_message_id="wamid.HBgNNDkxNTExMjM0NTY3OBUCABIYFjNFQjBDMEE2RjQ5QkRBQjVGNjk2AA==",
    )


def test_a_voice_note_is_free_text_with_its_audio_reference() -> None:
    parsed = _channel().parse_inbound(_fixture("audio_webhook.json"))
    assert parsed == ChannelFreeText(
        text="",
        direct=True,
        external_id="4915112345678",
        external_message_id="wamid.HBgNNDkxNTExMjM0NTY3OBUCABIYFjNFQjBDMEE2RjQ5QkRBQjVGNjk3AA==",
        audio_ref=ChannelAudioRef(file_id=MEDIA_ID, mime="audio/ogg; codecs=opus"),
    )


def test_the_sender_is_the_same_id_a_link_code_binds() -> None:
    """Core finds the member by the binding's external id: a free text has to
    carry the very id the link code was redeemed with (`from`)."""
    channel = _channel()
    link = channel.parse_inbound(_message(type="text", text={"body": "abc123"}))
    chat = channel.parse_inbound(_message(type="text", text={"body": "hallo wie geht es"}))
    voice = channel.parse_inbound(_message(type="audio", audio={"id": "77", "mime_type": "x"}))
    assert isinstance(link, ChannelLink)
    assert isinstance(chat, ChannelFreeText) and isinstance(voice, ChannelFreeText)
    assert link.external_id == chat.external_id == voice.external_id == "4915100"


def test_link_codes_and_button_replies_parse_as_before() -> None:
    channel = _channel()
    assert channel.parse_inbound(_message(text={"body": " abc123 "})) == ChannelLink(
        code="abc123", external_id="4915100", direct=True
    )
    approval = uuid.uuid4()
    pressed = channel.parse_inbound(
        _message(
            type="interactive",
            interactive={
                "type": "button_reply",
                "button_reply": {"id": f"{approval}:approve:full", "title": "Voll erstatten"},
            },
        )
    )
    assert pressed == ChannelDecision(
        approval_id=approval,
        verdict="approve",
        option_key="full",
        external_id="4915100",
        direct=True,
    )


def test_receipts_empty_texts_and_other_media_are_not_ours() -> None:
    channel = _channel()
    receipt = {"entry": [{"changes": [{"value": {"statuses": [{"status": "read"}]}}]}]}
    assert channel.parse_inbound(receipt) is None
    assert channel.parse_inbound({}) is None
    assert channel.parse_inbound(_message(text={"body": "   "})) is None
    assert channel.parse_inbound(_message(type="image", image={"id": "5"})) is None
    assert channel.parse_inbound(_message(type="audio", audio={"mime_type": "audio/ogg"})) is None
    no_sender = _fixture("audio_webhook.json")
    del no_sender["entry"][0]["changes"][0]["value"]["messages"][0]["from"]
    assert channel.parse_inbound(no_sender) is None


def test_an_audio_without_a_mime_type_is_read_as_ogg() -> None:
    parsed = _channel().parse_inbound(_message(type="audio", audio={"id": "77"}))
    assert isinstance(parsed, ChannelFreeText)
    assert parsed.audio_ref == ChannelAudioRef(file_id="77", mime="audio/ogg")


# ----------------------------------------------------------------- fetching


async def test_fetch_looks_the_media_up_then_downloads_it_with_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b"OggS" + b"\1" * 5000
    fake = _FakeMeta(body=body).install(monkeypatch)

    audio = await _channel().fetch_audio(_ref(), config=_CORE)

    assert audio == body
    lookup, download = fake.requests
    assert str(lookup.url) == f"https://graph.facebook.com/v21.0/{MEDIA_ID}"
    assert lookup.method == "GET" and download.method == "GET"
    assert str(download.url) == _fixture("media_response.json")["url"]
    for request in (lookup, download):
        assert request.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    ("reported", "max_bytes"),
    [
        (16 * MB + 1, 25 * MB),  # above WhatsApp's 16 MB for audio
        (2 * MB, 1 * MB),  # above what core transcribes
        (str(2 * MB), 1 * MB),  # the same, stated as a string
    ],
)
async def test_oversize_is_refused_before_any_download(
    monkeypatch: pytest.MonkeyPatch, reported: int | str, max_bytes: int
) -> None:
    fake = _FakeMeta(file_size=reported).install(monkeypatch)

    with pytest.raises(ChannelAudioTooLarge):
        await _channel().fetch_audio(_ref(), config={"max_bytes": str(max_bytes)})

    assert fake.downloads == []


async def test_the_download_stops_at_the_cap_when_no_size_was_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeMeta(file_size=None, body=b"\0" * (3 * MB), chunked=True).install(monkeypatch)

    with pytest.raises(ChannelAudioTooLarge):
        await _channel().fetch_audio(_ref(), config={"max_bytes": str(1 * MB)})

    assert fake.chunks_served <= 17  # 1 MB is 16 chunks of 64 KB; one more crosses it


async def test_a_response_longer_than_said_is_cut_at_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeMeta(file_size=1000, body=b"\0" * (2 * MB), chunked=True).install(monkeypatch)
    with pytest.raises(ChannelAudioTooLarge):
        await _channel().fetch_audio(_ref(), config={"max_bytes": str(1 * MB)})


@pytest.mark.parametrize("media_id", ["../106540352242922/messages", "12?fields=x", ""])
async def test_a_media_id_that_is_not_an_id_is_never_asked_for(
    monkeypatch: pytest.MonkeyPatch, media_id: str
) -> None:
    fake = _FakeMeta().install(monkeypatch)
    with pytest.raises(RuntimeError):
        await _channel().fetch_audio(
            ChannelAudioRef(file_id=media_id, mime="audio/ogg"), config=_CORE
        )
    assert fake.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "https://attacker.example/whatsapp_business/attachments/?mid=1",
        "https://fbsbx.com.attacker.example/attachments/?mid=1",
        "https://evilfbsbx.com/attachments/?mid=1",
    ],
)
async def test_the_token_is_only_sent_to_meta(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """The download carries the access token: a URL outside Meta's media
    hosts is refused before any request goes there."""
    fake = _FakeMeta(url=url).install(monkeypatch)
    with pytest.raises(RuntimeError):
        await _channel().fetch_audio(_ref(), config=_CORE)
    assert [r.url.host for r in fake.requests] == ["graph.facebook.com"]


@pytest.mark.parametrize(
    "host", ["lookaside.fbsbx.com", "scontent.xx.fbcdn.net", "mmg.whatsapp.net"]
)
async def test_metas_media_hosts_are_downloaded_without_redirects(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    seen: list[Any] = []
    meta_send = _FakeMeta(url=f"https://{host}/m?mid=1").install(monkeypatch)

    original = httpx.AsyncClient.send

    async def send(client: Any, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.url.host == host:
            seen.append(kwargs.get("follow_redirects"))
            return httpx.Response(200, content=b"OggS", request=request)
        return await original(client, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    assert await _channel().fetch_audio(_ref(), config=_CORE) == b"OggS"
    assert seen == [False]
    assert meta_send.requests[0].url.host == "graph.facebook.com"


async def test_the_token_is_only_sent_over_https(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeMeta(url="http://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1").install(
        monkeypatch
    )
    with pytest.raises(RuntimeError):
        await _channel().fetch_audio(_ref(), config=_CORE)
    assert fake.downloads == []


@pytest.mark.parametrize("failure", ["lookup", "download", "network"])
async def test_a_failure_never_names_the_token_or_the_url(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    _FakeMeta(
        lookup_status=401 if failure == "lookup" else 200,
        download_status=404 if failure == "download" else 200,
    ).install(monkeypatch)
    if failure == "network":
        meta = httpx.AsyncClient.send

        async def down(client: Any, request: httpx.Request, **kwargs: Any) -> httpx.Response:
            if request.url.host == "lookaside.fbsbx.com":
                # The worst a transport error could say: the URL and the header.
                raise httpx.ConnectError(
                    f"cannot reach {request.url} with {request.headers['authorization']}"
                )
            return await meta(client, request, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "send", down)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(RuntimeError) as raised:
        await _channel().fetch_audio(_ref(), config=_CORE)

    told = _told(raised.value) + caplog.text
    assert TOKEN not in told
    assert "lookaside" not in told
