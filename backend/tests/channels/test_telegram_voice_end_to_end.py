"""A Telegram voice note from a linked member, end to end: the real
telegram_approvals channel parses a recorded update, core queues it
(`process_inbound`), the voice job fetches it through the channel's
`fetch_audio` (getFile + download, mocked HTTP), a fake Whisper server
transcribes it, the sender gets the echo and the words become the turn.

Also a one-word message: it parses as a link code, and from a linked member
it is still a sentence for the Assistant.
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from oc8.channels.binding import issue_code, resolve
from tests.channels.test_channel_voice import (  # noqa: F401  (fixtures)
    _OGG,
    _WORDS,
    _bound_member,
    _inbound,
    _kek,
    _redis,
    _run_jobs,
    _runs,
    _speech_tenant,
    _user_messages,
    channel_of,
)
from tests.conftest import AppSessionFactory
from tests.modelrouter.test_speech import _FakeAudioServer

pytestmark = pytest.mark.asyncio

PLUGIN_ROOT = Path(__file__).resolve().parents[3] / "capas" / "telegram_approvals"
TOKEN = "123456:SECRET-bot-token"
FIXTURES = PLUGIN_ROOT / "tests" / "fixtures"
SENDER = "123456789"


def _load_channel_module() -> Any:
    """The plugin's `channel/channel.py` under a name of its own: `channel` is
    a package name several plugins share (see test_telegram.py)."""
    spec = importlib.util.spec_from_file_location(
        "telegram_approvals_channel_e2e", PLUGIN_ROOT / "channel" / "channel.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeTelegram:
    """The Bot API for these tests (recorded getFile answer, the download,
    sendMessage); everything else goes on to Whisper."""

    def __init__(self, to_whisper: Any) -> None:
        self.requests: list[httpx.Request] = []
        self.said: list[str] = []
        self._to_whisper = to_whisper
        self._get_file = json.loads((FIXTURES / "get_file_response.json").read_text())

    async def send(self, client: Any, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.url.host != "api.telegram.org":
            return await self._to_whisper(client, request, **kwargs)
        path = request.url.path
        if path == f"/bot{TOKEN}/sendMessage":
            self.said.append(json.loads(request.content)["text"])
            return httpx.Response(200, json={"ok": True, "result": {}}, request=request)
        self.requests.append(request)
        if path == f"/bot{TOKEN}/getFile":
            return httpx.Response(200, json=self._get_file, request=request)
        if path == f"/file/bot{TOKEN}/{self._get_file['result']['file_path']}":
            return httpx.Response(200, content=_OGG, request=request)
        return httpx.Response(404, request=request)


@pytest.fixture
def telegram(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeTelegram, _FakeAudioServer]:
    whisper = _FakeAudioServer(transcript={"text": _WORDS, "duration": 4.0}).install(monkeypatch)
    fake = _FakeTelegram(httpx.AsyncClient.send)

    async def send(client: Any, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return await fake.send(client, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return fake, whisper


@pytest.fixture
def channel(channel_of: Any) -> Any:  # noqa: F811  (the imported fixture)
    impl = _load_channel_module().build(
        {"bot_token": TOKEN, "max_classification": "internal", "webhook_secret": "s"}
    )
    channel_of(impl)
    return impl


def _text(text: str, *, sender: str = SENDER) -> dict[str, Any]:
    return {
        "message": {
            "message_id": 1,
            "from": {"id": int(sender)},
            "chat": {"id": int(sender), "type": "private"},
            "text": text,
        }
    }


async def test_a_linked_members_voice_note_becomes_a_turn_with_the_echo(
    app_session: AppSessionFactory,
    telegram: tuple[_FakeTelegram, _FakeAudioServer],
    channel: Any,
) -> None:
    fake, whisper = telegram
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant, sender=SENDER)
    update = json.loads((FIXTURES / "voice_update.json").read_text())

    await _inbound(app_session, tenant, channel, update)
    assert fake.requests == [], "the webhook path downloads nothing"
    assert await _run_jobs() == 1

    assert [r.url.path for r in fake.requests] == [
        f"/bot{TOKEN}/getFile",
        f"/file/bot{TOKEN}/voice/file_42.oga",
    ]
    assert len(whisper.requests) == 1
    assert fake.said[0] == f"🎤 {_WORDS}"
    assert await _user_messages(app_session, tenant) == [_WORDS]
    (run,) = await _runs(app_session, tenant)
    assert run.context["chat_channel"] == "telegram"
    assert run.context["chat_channel_external_id"] == SENDER


async def test_a_linked_members_one_word_reaches_the_assistant(
    app_session: AppSessionFactory,
    telegram: tuple[_FakeTelegram, _FakeAudioServer],
    channel: Any,
) -> None:
    fake, _whisper = telegram
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant, sender=SENDER)

    await _inbound(app_session, tenant, channel, _text("Danke"))

    assert await _user_messages(app_session, tenant) == ["Danke"]
    assert "This code is not valid." not in fake.said


async def test_a_strangers_one_word_is_still_an_invalid_code(
    app_session: AppSessionFactory,
    telegram: tuple[_FakeTelegram, _FakeAudioServer],
    channel: Any,
) -> None:
    fake, _whisper = telegram
    tenant = await _speech_tenant(app_session)

    await _inbound(app_session, tenant, channel, _text("Danke", sender="555"))

    assert fake.said == ["This code is not valid."]
    assert await _runs(app_session, tenant) == []


@pytest.mark.parametrize("already_linked", [False, True])
async def test_a_valid_code_still_links(
    app_session: AppSessionFactory,
    telegram: tuple[_FakeTelegram, _FakeAudioServer],
    channel: Any,
    already_linked: bool,
) -> None:
    """Already linked: the same person links this chat again (a fresh code
    from their own profile), which today replaces their binding."""
    fake, _whisper = telegram
    tenant = await _speech_tenant(app_session)
    user_id = uuid.uuid4()
    if already_linked:
        await _bound_member(app_session, tenant, sender=SENDER)
        async with app_session(tenant) as db:
            bound = await resolve(db, tenant_id=tenant, channel="telegram", external_id=SENDER)
            assert bound is not None
            user_id = bound.user_id
    async with app_session(tenant) as db:
        row = await issue_code(db, tenant_id=tenant, user_id=user_id, channel="telegram")
        code = str(row.code)
        await db.commit()

    await _inbound(app_session, tenant, channel, _text(f"/start {code}"))

    assert fake.said == ["Connected. Approvals will arrive here from now on."]
    assert await _runs(app_session, tenant) == []
