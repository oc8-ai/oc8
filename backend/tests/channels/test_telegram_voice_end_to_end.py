"""A Telegram voice note from a linked member, end to end: the real
telegram_approvals channel parses a recorded update, core queues it
(`process_inbound`), the voice job fetches it through the channel's
`fetch_audio` (getFile + download, mocked HTTP), a fake Whisper server
transcribes it, the sender gets the echo and the words become the turn.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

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


async def test_a_linked_members_voice_note_becomes_a_turn_with_the_echo(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    channel_of: Any,  # noqa: F811  (the imported fixture)
) -> None:
    whisper = _FakeAudioServer(transcript={"text": _WORDS, "duration": 4.0}).install(monkeypatch)
    to_whisper = httpx.AsyncClient.send
    telegram: list[httpx.Request] = []
    said: list[str] = []

    async def send(client: Any, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.url.host != "api.telegram.org":
            return await to_whisper(client, request, **kwargs)
        telegram.append(request)
        path = request.url.path
        if path == f"/bot{TOKEN}/getFile":
            result = {"file_id": "x", "file_size": len(_OGG), "file_path": "voice/file_42.oga"}
            return httpx.Response(200, json={"ok": True, "result": result}, request=request)
        if path == f"/file/bot{TOKEN}/voice/file_42.oga":
            return httpx.Response(200, content=_OGG, request=request)
        if path == f"/bot{TOKEN}/sendMessage":
            said.append(json.loads(request.content)["text"])
            return httpx.Response(200, json={"ok": True, "result": {}}, request=request)
        return httpx.Response(404, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)

    channel = _load_channel_module().build(
        {"bot_token": TOKEN, "max_classification": "internal", "webhook_secret": "s"}
    )
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant, sender="123456789")
    channel_of(channel)
    update = json.loads((PLUGIN_ROOT / "tests" / "fixtures" / "voice_update.json").read_text())

    await _inbound(app_session, tenant, channel, update)
    assert telegram == [], "the webhook path downloads nothing"
    assert await _run_jobs() == 1

    assert [r.url.path for r in telegram[:2]] == [
        f"/bot{TOKEN}/getFile",
        f"/file/bot{TOKEN}/voice/file_42.oga",
    ]
    assert len(whisper.requests) == 1
    assert said[0] == f"🎤 {_WORDS}"
    assert await _user_messages(app_session, tenant) == [_WORDS]
    (run,) = await _runs(app_session, tenant)
    assert run.context["chat_channel"] == "telegram"
    assert run.context["chat_channel_external_id"] == "123456789"
