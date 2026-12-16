"""A pushed message that belongs to a conversation (`PolledEvent.conversation`):
core logs it before anything is dispatched, in a commit of its own, and the
runs of one conversation fold onto one queued run instead of one per
message."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.conversations.log import ConversationRef
from oc8.events import sources, webhooks
from oc8.events.sources import LoginTarget, PolledEvent
from oc8.runtime.queue import RunQueue
from tests.conftest import AppSessionFactory
from tests.events.polled import use_kek
from tests.events.test_webhook_sources import (
    FakeSource,
    Pushed,
    _body,
    _http,
    _post,
    _runs,
    _setup,
    _trigger,
    _url,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    use_kek(monkeypatch)


@pytest.fixture(autouse=True)
def _queue(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)


@pytest.fixture(autouse=True)
def _behind_a_trusted_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1/32")
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)


@pytest.fixture(autouse=True)
def _own_sources() -> Iterator[None]:
    saved_sources = dict(webhooks._SOURCES)
    saved_pollers = dict(sources._POLLERS)
    yield
    webhooks._SOURCES.clear()
    webhooks._SOURCES.update(saved_sources)
    sources._POLLERS.clear()
    sources._POLLERS.update(saved_pollers)


class ChatSource(FakeSource):
    """An item with a `from` is a message of the conversation with that
    sender; one without is a plain event."""

    def parse(self, body: bytes, credential: dict[str, str]) -> list[PolledEvent]:
        self.parsed_with.append(dict(credential))
        return [
            PolledEvent(
                delivery_id=item["id"],
                payload=item,
                summary=item.get("text", ""),
                conversation=(
                    ConversationRef(
                        key=item["from"], text=item.get("text", ""), external_id=item["id"]
                    )
                    if "from" in item
                    else None
                ),
            )
            for item in json.loads(body)
        ]


async def _logged(app_session: AppSessionFactory, pushed: Pushed) -> list[m.ConversationMessage]:
    async with app_session(pushed.tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.ConversationMessage).order_by(m.ConversationMessage.created_at)
                )
            )
            .scalars()
            .all()
        )


async def test_inbound_message_logged_before_dispatch(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed, _fake = await _setup(app_session, fake=ChatSource())
    await _trigger(app_session, pushed)
    real = webhooks._dispatch
    seen_at_dispatch: list[int] = []

    async def spy(*args: Any, **kwargs: Any) -> int:
        seen_at_dispatch.append(len(await _logged(app_session, pushed)))
        return await real(*args, **kwargs)

    monkeypatch.setattr(webhooks, "_dispatch", spy)
    async with _http() as http:
        got = await _post(
            http, _url(pushed), _body({"id": "wamid.1", "from": "4915112345678", "text": "Hallo"})
        )

    assert got.status_code == 200
    # Committed in a session of its own: another session sees it at dispatch.
    assert seen_at_dispatch == [1]
    (row,) = await _logged(app_session, pushed)
    assert row.source == pushed.source
    assert row.login_id == pushed.credential_id
    assert row.conversation_key == "4915112345678"
    assert row.direction == "in"
    assert row.text == "Hallo"
    assert row.external_id == "wamid.1"
    assert row.run_id is None
    (run,) = await _runs(app_session, pushed)
    assert run.context["conversation"] == {
        "source": pushed.source,
        "login_id": str(pushed.credential_id),
        "key": "4915112345678",
    }


async def test_logged_row_kept_when_dispatch_fails_and_retry_does_not_duplicate(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed, _fake = await _setup(app_session, fake=ChatSource())
    await _trigger(app_session, pushed)
    real = webhooks._dispatch

    async def broken(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("database went away")

    body = _body({"id": "wamid.1", "from": "4915112345678", "text": "Hallo"})
    async with _http() as http:
        monkeypatch.setattr(webhooks, "_dispatch", broken)
        failed = await _post(http, _url(pushed), body)
        assert len(await _logged(app_session, pushed)) == 1
        assert await _runs(app_session, pushed) == []
        monkeypatch.setattr(webhooks, "_dispatch", real)
        retried = await _post(http, _url(pushed), body)

    assert failed.status_code == 500
    assert retried.status_code == 200
    assert len(await _logged(app_session, pushed)) == 1
    assert len(await _runs(app_session, pushed)) == 1


async def test_burst_of_three_coalesces_onto_one_queued_run(
    app_session: AppSessionFactory,
) -> None:
    pushed, _fake = await _setup(app_session, fake=ChatSource())
    trigger_id = await _trigger(app_session, pushed)

    async with _http() as http:
        for n in range(3):
            got = await _post(
                http,
                _url(pushed),
                _body({"id": f"wamid.{n}", "from": "4915112345678", "text": f"msg {n}"}),
            )
            assert got.status_code == 200
        # Another customer of the same login is a conversation of its own.
        await _post(
            http, _url(pushed), _body({"id": "wamid.x", "from": "4917700000000", "text": "hi"})
        )

    assert [r.text for r in await _logged(app_session, pushed)] == [
        "msg 0",
        "msg 1",
        "msg 2",
        "hi",
    ]
    runs = await _runs(app_session, pushed)
    assert len(runs) == 2
    first, other = runs
    assert first.state == "queued"
    assert first.coalesced_count == 2
    assert first.idempotency_key is None
    assert first.coalesce_key == f"conversation:{trigger_id}:{pushed.credential_id}:4915112345678"
    assert other.coalesce_key == f"conversation:{trigger_id}:{pushed.credential_id}:4917700000000"
    assert other.coalesced_count == 0


async def test_event_without_conversation_keeps_idempotency_key_behaviour(
    app_session: AppSessionFactory,
) -> None:
    pushed, _fake = await _setup(app_session, fake=ChatSource())
    trigger_id = await _trigger(app_session, pushed)

    async with _http() as http:
        await _post(http, _url(pushed), _body({"id": "a-1", "text": "one"}))
        await _post(http, _url(pushed), _body({"id": "a-2", "text": "two"}))

    assert await _logged(app_session, pushed) == []
    runs = await _runs(app_session, pushed)
    assert len(runs) == 2
    for run, delivery in zip(runs, ("a-1", "a-2"), strict=True):
        assert run.idempotency_key == webhooks.pushed_event_key(
            pushed.source,
            delivery,
            pushed.agent_id,
            LoginTarget("credential", pushed.credential_id),
        )
        assert run.coalesce_key == f"trigger:{trigger_id}"
        assert "conversation" not in run.context
