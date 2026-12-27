"""Telegram voice messages (spec 2026-12-08 voice input, goal 3).

`parse_inbound` turns a `voice` or `audio` message into a `ChannelFreeText`
with an `audio_ref` and downloads nothing; `fetch_audio` asks `getFile` and
downloads the file under a hard byte cap. The updates are recorded Telegram
payloads (`fixtures/`); every HTTP call is answered by a fake `send`, so no
test reaches Telegram.
"""

from __future__ import annotations

import io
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
TOKEN = "123456:SECRET-bot-token"
MB = 1024 * 1024


def _evict() -> None:
    """`channel/` is a folder name several plugins share and sys.modules is
    keyed by NAME -- mirrors test_free_text_parsing.py's convention."""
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
    from channel.channel import TelegramChannel

    return TelegramChannel(token=TOKEN, max_classification="public", webhook_secret="s")


def _fixture(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((FIXTURES / name).read_text())
    return loaded


class _FakeTelegram:
    """Stands in for `httpx.AsyncClient.send`: Telegram's `getFile` and its
    file download. Remembers every request; the download is served in 64 KB
    chunks, without a Content-Length when `chunked`."""

    def __init__(
        self,
        *,
        file_size: int | None = 17213,
        body: bytes = b"OggS" + b"\0" * 1000,
        chunked: bool = False,
        download_status: int = 200,
        get_file_error: tuple[int, str] | None = None,
    ) -> None:
        self._get_file_error = get_file_error
        self.requests: list[httpx.Request] = []
        self.chunks_served = 0
        self._file_size = file_size
        self._body = body
        self._chunked = chunked
        self._download_status = download_status

    async def _stream(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._body), 64 * 1024):
            self.chunks_served += 1
            yield self._body[start : start + 64 * 1024]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _FakeTelegram:
        async def send(client: Any, request: httpx.Request, **_kwargs: Any) -> httpx.Response:
            self.requests.append(request)
            path = request.url.path
            if path.endswith("/getFile"):
                if self._get_file_error is not None:
                    status, description = self._get_file_error
                    return httpx.Response(
                        status,
                        json={"ok": False, "error_code": status, "description": description},
                        request=request,
                    )
                result: dict[str, Any] = {"file_id": "x", "file_path": "voice/file_42.oga"}
                if self._file_size is not None:
                    result["file_size"] = self._file_size
                return httpx.Response(200, json={"ok": True, "result": result}, request=request)
            if path.startswith("/file/bot"):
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
        return [r for r in self.requests if r.url.path.startswith("/file/bot")]


def _ref(size: int | None = 17213) -> ChannelAudioRef:
    return ChannelAudioRef(file_id="AwACAgIAAxkBAAIBZ2dVb2ljZU5vdGU", mime="audio/ogg", size=size)


_CORE = {"max_bytes": str(25 * MB)}


# ------------------------------------------------------------------ parsing


def test_a_voice_note_is_free_text_with_its_audio_reference() -> None:
    parsed = _channel().parse_inbound(_fixture("voice_update.json"))
    assert isinstance(parsed, ChannelFreeText)
    assert parsed.text == ""
    assert parsed.external_id == "123456789"
    assert parsed.external_message_id == "123456789:4711"
    assert parsed.audio_ref == ChannelAudioRef(
        file_id="AwACAgIAAxkBAAIBZ2dVb2ljZU5vdGU", mime="audio/ogg", duration_s=4, size=17213
    )


def test_a_voice_note_is_ogg_whatever_its_mime_field_says() -> None:
    update = _fixture("voice_update.json")
    del update["message"]["voice"]["mime_type"]
    parsed = _channel().parse_inbound(update)
    assert isinstance(parsed, ChannelFreeText)
    assert parsed.audio_ref is not None and parsed.audio_ref.mime == "audio/ogg"


def test_an_audio_file_keeps_its_own_mime_type() -> None:
    parsed = _channel().parse_inbound(_fixture("audio_update.json"))
    assert isinstance(parsed, ChannelFreeText)
    assert parsed.text == ""
    assert parsed.external_message_id == "123456789:4712"
    assert parsed.audio_ref == ChannelAudioRef(
        file_id="CQACAgIAAxkBAAIBaGdBdWRpb0ZpbGU",
        mime="audio/x-m4a",
        duration_s=183,
        size=2930412,
    )


def test_an_audio_file_without_a_mime_type_is_read_as_mp3() -> None:
    update = _fixture("audio_update.json")
    del update["message"]["audio"]["mime_type"]
    parsed = _channel().parse_inbound(update)
    assert isinstance(parsed, ChannelFreeText)
    assert parsed.audio_ref is not None and parsed.audio_ref.mime == "audio/mpeg"


def test_a_duration_that_is_not_a_number_is_not_passed_on() -> None:
    for odd in (True, "4", None):
        update = _fixture("voice_update.json")
        update["message"]["voice"]["duration"] = odd
        parsed = _channel().parse_inbound(update)
        assert isinstance(parsed, ChannelFreeText)
        assert parsed.audio_ref is not None and parsed.audio_ref.duration_s is None


def test_a_voice_note_without_a_sender_or_file_is_ignored() -> None:
    no_sender = _fixture("voice_update.json")
    del no_sender["message"]["from"]
    no_file = _fixture("voice_update.json")
    del no_file["message"]["voice"]["file_id"]
    assert _channel().parse_inbound(no_sender) is None
    assert _channel().parse_inbound(no_file) is None


def test_text_links_and_buttons_parse_as_before() -> None:
    channel = _channel()
    text = channel.parse_inbound({"message": {"text": "Bitte alle Tickets", "from": {"id": 42}}})
    assert text == ChannelFreeText(text="Bitte alle Tickets", external_id="42", direct=False)
    link = channel.parse_inbound({"message": {"text": "/start abc123", "from": {"id": 42}}})
    assert link == ChannelLink(code="abc123", external_id="42", direct=False)
    approval = uuid.uuid4()
    pressed = channel.parse_inbound(
        {"callback_query": {"id": "cb", "data": f"{approval}:reject", "from": {"id": 42}}}
    )
    assert isinstance(pressed, ChannelDecision)
    assert pressed.approval_id == approval and pressed.verdict == "reject"


# ----------------------------------------------------------------- fetching


def _told(exc: BaseException | None) -> str:
    """Everything an exception and its chain would show in a log line."""
    assert exc is not None
    return f"{exc!r} " + "".join(traceback.format_exception(exc))


async def test_fetch_asks_get_file_then_downloads_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b"OggS" + b"\1" * 5000
    fake = _FakeTelegram(body=body).install(monkeypatch)

    audio = await _channel().fetch_audio(_ref(), config=_CORE)

    assert audio == body
    first, second = fake.requests
    assert first.url.path == f"/bot{TOKEN}/getFile"
    assert json.loads(first.content) == {"file_id": "AwACAgIAAxkBAAIBZ2dVb2ljZU5vdGU"}
    assert str(second.url) == f"https://api.telegram.org/file/bot{TOKEN}/voice/file_42.oga"


@pytest.mark.parametrize(
    ("stated", "reported", "max_bytes"),
    [
        (21 * MB, None, 25 * MB),  # above Telegram's 20 MB, said by the message
        (None, 21 * MB, 25 * MB),  # above Telegram's 20 MB, said by getFile
        (None, 2 * MB, 1 * MB),  # above what core transcribes
    ],
)
async def test_oversize_is_refused_before_any_download(
    monkeypatch: pytest.MonkeyPatch, stated: int | None, reported: int | None, max_bytes: int
) -> None:
    fake = _FakeTelegram(file_size=reported).install(monkeypatch)

    with pytest.raises(ChannelAudioTooLarge):
        await _channel().fetch_audio(_ref(size=stated), config={"max_bytes": str(max_bytes)})

    assert fake.downloads == []


async def test_a_size_stated_by_the_message_skips_get_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telegram itself refuses `getFile` above 20 MB; nothing is asked."""
    fake = _FakeTelegram().install(monkeypatch)
    with pytest.raises(ChannelAudioTooLarge):
        await _channel().fetch_audio(_ref(size=20 * MB + 1), config=_CORE)
    assert fake.requests == []


async def test_the_download_stops_at_the_cap_when_no_size_was_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither the message nor getFile nor the response says how big the file
    is: the stream is cut as soon as it passes the cap."""
    fake = _FakeTelegram(file_size=None, body=b"\0" * (3 * MB), chunked=True).install(monkeypatch)

    with pytest.raises(ChannelAudioTooLarge):
        await _channel().fetch_audio(_ref(size=None), config={"max_bytes": str(1 * MB)})

    assert fake.chunks_served <= 17  # 1 MB is 16 chunks of 64 KB; one more crosses it


async def test_a_response_longer_than_said_is_cut_at_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """getFile said small, the server sends more: the cap still holds."""
    _FakeTelegram(file_size=1000, body=b"\0" * (2 * MB), chunked=True).install(monkeypatch)
    with pytest.raises(ChannelAudioTooLarge):
        await _channel().fetch_audio(_ref(size=1000), config={"max_bytes": str(1 * MB)})


@pytest.mark.parametrize("failure", ["getFile", "download", "network"])
async def test_a_failure_never_names_the_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """Whatever fails, neither the error nor its traceback nor a log line
    shows the bot token (it is part of both URLs)."""
    if failure == "network":

        async def down(client: Any, request: httpx.Request, **_kwargs: Any) -> httpx.Response:
            raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

        monkeypatch.setattr(httpx.AsyncClient, "send", down)
    else:
        _FakeTelegram(
            get_file_error=(401, "Unauthorized") if failure == "getFile" else None,
            download_status=404 if failure == "download" else 200,
        ).install(monkeypatch)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(RuntimeError) as raised:
        await _channel().fetch_audio(_ref(), config=_CORE)

    assert TOKEN not in _told(raised.value)
    assert TOKEN not in caplog.text


async def test_telegrams_own_too_big_is_a_size_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """No size was said anywhere and getFile refuses: the sender hears "too
    large", not "could not fetch"."""
    fake = _FakeTelegram(get_file_error=(400, "Bad Request: file is too big")).install(monkeypatch)
    with pytest.raises(ChannelAudioTooLarge):
        await _channel().fetch_audio(_ref(size=None), config=_CORE)
    assert fake.downloads == []


# ------------------------------------------------------- every API call


@pytest.mark.parametrize("failure", ["status", "network"])
async def test_a_failed_reply_logs_no_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """`say` logs its failure with the traceback; the bot URL (and so the
    token) must not be in it."""

    async def send(client: Any, request: httpx.Request, **_kwargs: Any) -> httpx.Response:
        if failure == "network":
            raise httpx.ConnectError(f"cannot reach {request.url}", request=request)
        return httpx.Response(
            401, json={"ok": False, "description": "Unauthorized"}, request=request
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    caplog.set_level(logging.DEBUG)

    await _channel().say("42", "Hallo")

    assert "could not send a Telegram reply" in caplog.text
    assert "sendMessage" in caplog.text
    assert TOKEN not in caplog.text


async def test_a_failed_poll_names_the_method_not_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`oc8.channels.poll` logs a failed poll with `logger.exception`."""

    async def send(client: Any, request: httpx.Request, **_kwargs: Any) -> httpx.Response:
        return httpx.Response(409, json={"ok": False, "description": "Conflict"}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)

    with pytest.raises(RuntimeError) as raised:
        await _channel().poll(offset=0)

    assert "getUpdates" in str(raised.value) and "409" in str(raised.value)
    assert TOKEN not in _told(raised.value)


# ------------------------------------------------------ the process's own log


@pytest.fixture
def _process_logging() -> Iterator[io.StringIO]:
    """The worker's logging as `oc8 worker` sets it up (`setup_logging` on the
    real root, at INFO), with a stream of our own on root to read. Everything
    it changes is put back afterwards."""
    from oc8.config import Settings
    from oc8.observability.logs import setup_logging

    root = logging.getLogger()
    noisy = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    level = root.level
    stream = io.StringIO()
    ours = logging.StreamHandler(stream)
    ours.setLevel(logging.DEBUG)
    root.addHandler(ours)
    before = {h: list(h.filters) for h in root.handlers}
    setup_logging(Settings(log_level="INFO"))
    try:
        yield stream
    finally:
        root.removeHandler(ours)
        for handler, filters in before.items():
            handler.filters[:] = filters
        root.setLevel(level)
        for name, was in noisy.items():
            logging.getLogger(name).setLevel(was)


def _serve_telegram(monkeypatch: pytest.MonkeyPatch, seen: list[str]) -> None:
    """Answers at the TRANSPORT, below `AsyncClient.send`, so httpx's own
    `HTTP Request: ...` log line is written exactly as in production."""

    async def handle(transport: Any, request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path.endswith("/getFile"):
            result = {"file_id": "x", "file_path": "voice/file_42.oga", "file_size": 1004}
            return httpx.Response(200, json={"ok": True, "result": result})
        if request.url.path.startswith("/file/bot"):
            return httpx.Response(200, content=b"OggS" + b"\0" * 1000)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)


async def test_the_process_log_never_shows_the_token(
    monkeypatch: pytest.MonkeyPatch, _process_logging: io.StringIO
) -> None:
    """httpx logs every request at INFO with its URL -- which holds the bot
    token -- and the worker's root logs INFO: the token went to the process
    log on every voice message (`getFile`, the download) and every reply."""
    seen: list[str] = []
    _serve_telegram(monkeypatch, seen)
    channel = _channel()

    await channel.fetch_audio(_ref(), config=_CORE)
    await channel._post("sendMessage", {"chat_id": "42", "text": "Hallo"})

    assert len(seen) == 3 and all(TOKEN in url for url in seen)
    assert TOKEN not in _process_logging.getvalue()


async def test_a_token_is_masked_even_with_httpx_turned_up(
    monkeypatch: pytest.MonkeyPatch, _process_logging: io.StringIO
) -> None:
    """Defence in depth: an operator who turns httpx back up to debug a
    connection still never sees the token, only `/bot***/`."""
    seen: list[str] = []
    _serve_telegram(monkeypatch, seen)
    logging.getLogger("httpx").setLevel(logging.INFO)
    channel = _channel()

    await channel.fetch_audio(_ref(), config=_CORE)
    await channel._post("sendMessage", {"chat_id": "42", "text": "Hallo"})

    logged = _process_logging.getvalue()
    assert TOKEN not in logged
    assert "/bot***/getFile" in logged and "/file/bot***/voice/file_42.oga" in logged
