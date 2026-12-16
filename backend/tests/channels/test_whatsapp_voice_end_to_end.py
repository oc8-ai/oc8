"""A WhatsApp voice note from a linked member, end to end: the real
whatsapp_approvals channel parses a recorded Cloud API webhook, core queues
it (`process_inbound`), the voice job fetches it through the channel's
`fetch_audio` (media lookup + download, mocked HTTP), a fake Whisper server
transcribes it, the sender gets the echo and the words become the turn.

Also a typed sentence: before this, WhatsApp knew only link codes and
buttons, so a linked member could not talk to the Assistant at all.
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from oc8 import models as m
from oc8.channels.binding import issue_code, redeem_code
from oc8.channels.dispatch import process_inbound
from tests.channels.test_channel_voice import (  # noqa: F401  (fixtures)
    _OGG,
    _WORDS,
    _kek,
    _redis,
    _run_jobs,
    _runs,
    _speech_tenant,
    _user_messages,
)
from tests.channels.test_free_text_end_to_end import _grant_copilot_manage
from tests.conftest import AppSessionFactory
from tests.modelrouter.test_speech import _FakeAudioServer

pytestmark = pytest.mark.asyncio

PLUGIN_ROOT = Path(__file__).resolve().parents[3] / "capas" / "whatsapp_approvals"
CHANNEL = "whatsapp"
TOKEN = "EAAG-SECRET-access-token"
SENDER = "4915112345678"
MEDIA_URL = "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1210381390447129"


def _load_channel_module() -> Any:
    """The plugin's `channel/channel.py` under a name of its own: `channel` is
    a package name several plugins share (see test_whatsapp.py)."""
    spec = importlib.util.spec_from_file_location(
        "whatsapp_approvals_channel_e2e", PLUGIN_ROOT / "channel" / "channel.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _webhook(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((PLUGIN_ROOT / "tests" / "fixtures" / name).read_text())
    return loaded


async def _linked_member(app_session: AppSessionFactory, tenant: uuid.UUID) -> None:
    """A member who linked this WhatsApp number with a code and may talk to
    the Assistant."""
    async with app_session(tenant) as db:
        member = m.OrgMember(
            tenant_id=tenant, subject="wa-member", all_departments=True, subject_uuid=uuid.uuid4()
        )
        db.add(member)
        await db.flush()
        row = await issue_code(
            db, tenant_id=tenant, user_id=uuid.uuid4(), channel=CHANNEL, member_id=member.id
        )
        code = str(row.code)
        await _grant_copilot_manage(db, tenant_id=tenant, member=member)
        await db.commit()
    async with app_session(tenant) as db:
        await redeem_code(db, tenant_id=tenant, channel=CHANNEL, code=code, external_id=SENDER)
        await db.commit()


class _FakeMeta:
    """The Cloud API for this test: the media lookup, the download and the
    messages endpoint (`say`). Everything else goes on to Whisper."""

    def __init__(self, to_whisper: Any) -> None:
        self.requests: list[httpx.Request] = []
        self.said: list[str] = []
        self._to_whisper = to_whisper

    async def send(self, client: Any, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host not in ("graph.facebook.com", "lookaside.fbsbx.com"):
            return await self._to_whisper(client, request, **kwargs)
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, request=request)
        if host == "graph.facebook.com" and path.endswith("/messages"):
            self.said.append(json.loads(request.content)["text"]["body"])
            return httpx.Response(200, json={"messages": [{"id": "wamid.out"}]}, request=request)
        if host == "graph.facebook.com" and path == "/v21.0/1210381390447129":
            media = {
                "url": MEDIA_URL,
                "mime_type": "audio/ogg; codecs=opus",
                "file_size": len(_OGG),
            }
            return httpx.Response(200, json=media, request=request)
        if host == "lookaside.fbsbx.com":
            return httpx.Response(200, content=_OGG, request=request)
        return httpx.Response(404, request=request)


@pytest.fixture
def meta(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeMeta, _FakeAudioServer]:
    whisper = _FakeAudioServer(transcript={"text": _WORDS, "duration": 4.0}).install(monkeypatch)
    fake = _FakeMeta(httpx.AsyncClient.send)

    async def send(client: Any, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return await fake.send(client, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return fake, whisper


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch) -> Any:
    impl = _load_channel_module().build(
        {
            "bot_token": TOKEN,
            "phone_number_id": "106540352242922",
            "app_secret": "s",
            "max_classification": "internal",
        }
    )

    async def channels(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return {CHANNEL: impl}

    monkeypatch.setattr("oc8.channels.voice_job.channels_for_tenant", channels)
    return impl


async def _inbound(app_session: AppSessionFactory, tenant: uuid.UUID, impl: Any, update: dict):
    async with app_session(tenant) as db:
        await process_inbound(db, impl, tenant_id=tenant, channel=CHANNEL, update=update)


async def test_a_linked_members_voice_note_becomes_a_turn_with_the_echo(
    app_session: AppSessionFactory, meta: tuple[_FakeMeta, _FakeAudioServer], channel: Any
) -> None:
    fake, whisper = meta
    tenant = await _speech_tenant(app_session)
    await _linked_member(app_session, tenant)

    await _inbound(app_session, tenant, channel, _webhook("audio_webhook.json"))
    assert fake.requests == [], "the webhook path downloads nothing"
    assert await _run_jobs() == 1

    assert [str(r.url) for r in fake.requests[:2]] == [
        "https://graph.facebook.com/v21.0/1210381390447129",
        MEDIA_URL,
    ]
    assert len(whisper.requests) == 1
    assert fake.said[0] == f"🎤 {_WORDS}"
    assert await _user_messages(app_session, tenant) == [_WORDS]
    (run,) = await _runs(app_session, tenant)
    assert run.context["chat_channel"] == CHANNEL
    assert run.context["chat_channel_external_id"] == SENDER


async def test_a_linked_members_sentence_reaches_the_assistant(
    app_session: AppSessionFactory, meta: tuple[_FakeMeta, _FakeAudioServer], channel: Any
) -> None:
    fake, whisper = meta
    tenant = await _speech_tenant(app_session)
    await _linked_member(app_session, tenant)

    await _inbound(app_session, tenant, channel, _webhook("text_webhook.json"))

    assert whisper.requests == []
    assert await _user_messages(app_session, tenant) == ["Wie viele offene Tickets haben wir?"]
    (run,) = await _runs(app_session, tenant)
    assert run.context["chat_channel_external_id"] == SENDER
    assert fake.said == ["Bin dran, melde mich gleich."]


async def test_a_strangers_voice_note_is_never_fetched(
    app_session: AppSessionFactory, meta: tuple[_FakeMeta, _FakeAudioServer], channel: Any
) -> None:
    fake, whisper = meta
    tenant = await _speech_tenant(app_session)

    await _inbound(app_session, tenant, channel, _webhook("audio_webhook.json"))
    await _inbound(app_session, tenant, channel, _webhook("text_webhook.json"))

    assert await _run_jobs() == 0
    assert fake.requests == [] and whisper.requests == []
    assert await _runs(app_session, tenant) == []


def _text(body: str, *, sender: str = SENDER) -> dict[str, Any]:
    message = {"from": sender, "id": "wamid.t", "type": "text", "text": {"body": body}}
    value = {"metadata": {"phone_number_id": "106540352242922"}, "messages": [message]}
    return {"entry": [{"changes": [{"value": value}]}]}


async def test_a_linked_members_one_word_reaches_the_assistant(
    app_session: AppSessionFactory, meta: tuple[_FakeMeta, _FakeAudioServer], channel: Any
) -> None:
    """A single word parses as a link code; from a linked member it is a
    sentence, not "This code is not valid."."""
    fake, _whisper = meta
    tenant = await _speech_tenant(app_session)
    await _linked_member(app_session, tenant)

    await _inbound(app_session, tenant, channel, _text("Danke"))

    assert await _user_messages(app_session, tenant) == ["Danke"]
    assert "This code is not valid." not in fake.said


async def test_a_strangers_one_word_is_still_an_invalid_code(
    app_session: AppSessionFactory, meta: tuple[_FakeMeta, _FakeAudioServer], channel: Any
) -> None:
    fake, _whisper = meta
    tenant = await _speech_tenant(app_session)

    await _inbound(app_session, tenant, channel, _text("Danke", sender="4917000000000"))

    assert fake.said == ["This code is not valid."]
    assert await _runs(app_session, tenant) == []


async def test_a_valid_code_still_links(
    app_session: AppSessionFactory, meta: tuple[_FakeMeta, _FakeAudioServer], channel: Any
) -> None:
    fake, _whisper = meta
    tenant = await _speech_tenant(app_session)
    async with app_session(tenant) as db:
        row = await issue_code(db, tenant_id=tenant, user_id=uuid.uuid4(), channel=CHANNEL)
        code = str(row.code)
        await db.commit()

    await _inbound(app_session, tenant, channel, _text(code))

    assert fake.said == ["Connected. Approvals will arrive here from now on."]
    assert await _runs(app_session, tenant) == []
