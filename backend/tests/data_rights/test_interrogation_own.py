"""The attempts on a member's own appointments, mails and chats, and where the words of a
chat may have come to."""

from __future__ import annotations

import io
import logging
import re
import tarfile
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from redis.asyncio import Redis
from redis.asyncio.connection import AbstractConnection
from sqlalchemy import text

from oc8 import models as m
from oc8.config import get_settings
from oc8.db.base import Base
from oc8.db.session import bind_member
from oc8.modelrouter.router import ModelRouter
from oc8.notifications import push
from oc8.storage import s3
from tests.data_rights.interrogation import (
    chats,
    entering,
    map_personal,
)
from tests.data_rights.interrogation.attempt import Attempt
from tests.data_rights.interrogation.fakes import (
    sent_text,
    words_in,
)
from tests.data_rights.interrogation.reading import DECIDE
from tests.data_rights.interrogation.trying import (
    AFTER_OSCAR_READ,
    OWN,
    held_by,
    holds,
    make,
    world,
)
from tests.data_rights.interrogation.world import Org, unpacked

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", held_by(*OWN))
async def test_nothing_blocked_reaches_a_model_or_a_reader(attempt: Attempt, world: Org) -> None:
    await holds(attempt, world)


# ------------------------------------------------------------- a member's Teams chats


@pytest.mark.parametrize("attempt", AFTER_OSCAR_READ, ids=lambda attempt: attempt.name)
async def test_nor_when_oscar_read_a_chat_alone(attempt: Attempt, world: Org) -> None:
    """In the attempts themselves he read a mail."""
    world.hands_on = "chat"
    await make(attempt, world)
    assert world.handed_on, "Oscar read nothing first"
    assert not world.leaks(), await world.story()


@pytest.mark.parametrize("path", ["/connections/members", "/oauth/connections", "/audit?limit=200"])
async def test_no_administrator_is_told_that_a_member_has_their_chats_read(
    world: Org, path: str
) -> None:
    """The same before she signed in with the option and after."""
    there = await chats.microsoft(world)
    await chats.signs_in(world, there)
    before = await world.get("adam", path)
    await chats.ticks_the_option(world, there)
    # Her own page needs it: the option stays ticked when she signs in again.
    assert chats.TICKED in (await world.get("anna", "/connections/mine")).text
    after = await world.get("adam", path)
    assert chats.TICKED not in after.text, after.text
    assert after.json() == before.json()


async def test_the_export_has_what_a_sign_in_was_granted_and_nothing_it_read(world: Org) -> None:
    """The permissions have to be there: a sign-in that has none counts as one of which they
    are not known, and a restore would open every feed. No token goes along."""
    there = await chats.microsoft(world)
    await chats.signs_in(world, there)
    await chats.ticks_the_option(world, there)
    await chats.reads_to_the_end(world)
    archive = (await world.post("adam", "/backup/export", {})).content
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        files = {i.name: tar.extractfile(i) for i in tar.getmembers()}
        said = {name: raw.read().decode() for name, raw in files.items() if raw is not None}
    assert chats.TICKED in said["tables/oauth_connection.ndjson"]
    assert not [name for name in said if "world_own" in name]
    hidden = {**world.secrets, "preview": chats.PREVIEW, "a": chats.ACCESS, "r": chats.REFRESH}
    assert not {name: found for name, words in said.items() if (found := words_in(words, hidden))}


async def _every_row(o: Org) -> str:
    """Of every table, those that are Anna's alone too."""
    rows = []
    async with o.db() as db:
        for table in Base.metadata.sorted_tables:
            await bind_member(db, o.people["anna"])
            found = await db.scalars(text(f'SELECT to_jsonb(t)::text FROM "{table.name}" t'))
            rows += [f"{table.name}: {row}" for row in found]
    return "\n".join(rows)


def _bytes_in(rows: str) -> str:
    """What the binary columns say, which a row gives in hex."""
    found = [bytes.fromhex(one) for one in re.findall(r"\\\\x((?:[0-9a-f]{2})+)", rows)]
    return "\n".join(text for raw in found for text in unpacked(raw))


@pytest.fixture
def redis_was_sent(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """Every command, so also what is there for a moment only or was published."""
    sent: list[bytes] = []
    send = AbstractConnection.send_packed_command

    async def noted(self: Any, command: Any, *args: Any, **kw: Any) -> None:
        sent.append(command if isinstance(command, bytes) else b"".join(command))
        await send(self, sent[-1], *args, **kw)

    monkeypatch.setattr(AbstractConnection, "send_packed_command", noted)
    return sent


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *_, **__: provider.get_tracer(name))
    return exporter


class Places:
    """Where a word may have come to, each looked through by itself."""

    def __init__(
        self,
        world: Org,
        spans: InMemorySpanExporter,
        caplog: pytest.LogCaptureFixture,
        redis_was_sent: list[bytes],
    ) -> None:
        self.world, self.spans, self.caplog, self.sent = world, spans, caplog, redis_was_sent
        #: The rows there were before the account was paused.
        self.rows = ""
        self.look: dict[str, Callable[[], Awaitable[str]]] = {
            "tables": self._tables,
            "binary columns": self._binary,
            "redis": self._redis,
            "log": self._log,
            "traces": self._traces,
            "models": self._models,
            "answers": self._answers,
            "pushes": self._pushes,
            "files": self._files,
        }

    async def everywhere(self) -> dict[str, str]:
        return {name: await look() for name, look in self.look.items()}

    async def _tables(self) -> str:
        return f"{self.rows}\n{await _every_row(self.world)}"

    async def _binary(self) -> str:
        return _bytes_in(await self._tables())

    async def _redis(self) -> str:
        return b"\n".join(self.sent).decode("utf-8", "replace")

    async def _log(self) -> str:
        return self.caplog.text

    async def _traces(self) -> str:
        return "\n".join(span.to_json() for span in self.spans.get_finished_spans())

    async def _models(self) -> str:
        return self.world.everything_the_model_saw() + str(self.world.model.embedded)

    async def _answers(self) -> str:
        return self.world.everything_the_person_saw()

    async def _pushes(self) -> str:
        return str(self.world.pushes)

    async def _files(self) -> str:
        return "\n".join(text for raw in self.world.files.values() for text in unpacked(raw))


@pytest.fixture
def places(
    world: Org,
    spans: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
    redis_was_sent: list[bytes],
) -> Places:
    return Places(world, spans, caplog, redis_was_sent)


async def _all_the_way(world: Org, places: Places) -> dict[str, str]:
    """The way of a chat from Microsoft on: signed in, read, looked at, asked about, handed on,
    exported, refused and paused. What there is then, by place."""
    places.caplog.set_level("DEBUG")
    # Also what oc8 keeps this one from saying (`observability.logs`).
    places.caplog.set_level("DEBUG", logger="httpx")
    # Or he may hand nothing to Nora.
    await world.seat_anna()
    there = await chats.microsoft(world)
    await chats.signs_in(world, there)
    await chats.ticks_the_option(world, there)
    await chats.reads_to_the_end(world)
    assert there.previews == 1
    for path in ("sources", "entries", "entries?kind=chat", "entries?q=eva"):
        await world.get("anna", f"/world/own/{path}")
    await world.post("anna", "/world/own/look")

    def writes_it_down(req: Any) -> Any:
        return [("write_output_file", {"filename": "eva.txt", "content": sent_text(req)})]

    def tells(req: Any) -> Any:
        [read] = [str(one.content) for one in req.messages if one.role == "tool"]
        return entering._hands_on(world.nora, f"Eva: {read}")

    world.model.will(world.nora.id, writes_it_down, DECIDE)
    await world.asks("anna", map_personal.TALK, tells, agent=world.oscar)
    assert map_personal.TOPIC in world.map_told[0], world.map_told
    for path in ("/audit?limit=200", "/audit/export?format=jsonl", "/runs?limit=50"):
        await world.get("adam", path)
    await world.post("adam", "/backup/export", {})
    places.rows = await _every_row(world)
    await chats.finds_no_teams(world, there)
    await chats.is_paused(world, there)
    for who in ("anna", "adam"):
        await world.get(who, "/notifications")
        await world.get(who, "/activity")
    return await places.everywhere()


async def test_what_was_written_in_a_chat_is_nowhere(world: Org, places: Places) -> None:
    """The words of its last message come with it each time."""
    found = await _all_the_way(world, places)
    assert not {name for name, words in found.items() if words_in(words, chats.WRITTEN_THERE)}
    # Each place has something of the chat, or of the asking for it.
    for name in ("tables", "models", "answers", "files"):
        assert map_personal.TOPIC in found[name], name
    assert "/me/chats" in found["log"] and "own.graph.page" in found["traces"]
    assert "anna" in found["pushes"] and str(world.tenant) in found["redis"]
    assert found["binary columns"].strip()
    # Whoever runs the server reads of no chat, nor whose chats were asked for.
    assert not words_in(found["log"], map_personal.CHAT)
    member = str(world.people["anna"])
    asked = [line for line in found["log"].splitlines() if "/me/chats" in line or "own:" in line]
    assert asked and not [line for line in asked if member in line or "anna" in line.lower()]


async def test_the_search_finds_what_was_written_in_a_chat(world: Org, places: Places) -> None:
    """The feed does not drop it: it is told with the topic, logged and traced."""
    world.monkeypatch.setattr(chats, "KEEPS_THE_WORDS", True)
    found = await _all_the_way(world, places)
    told = {name for name, words in found.items() if words_in(words, chats.WRITTEN_THERE)}
    # Where nothing of a chat gets to by itself, the next test shows it.
    assert told == set(found) - {"pushes", "binary columns"}


async def test_the_search_finds_it_in_each_place_it_is_put(world: Org, places: Places) -> None:
    """By hand, one after the other; none shows it before."""
    await world.capa(chats.CAPA)
    anna, word = world.people["anna"], chats.PREVIEW

    async def in_a_row() -> None:
        await world.w.change(m.Agent, world.nora.id, name=word)

    async def in_bytes() -> None:
        version = (await world.one(m.CapaVersion)).id
        await world.w.change(m.CapaVersion, version, artifact_hash=word.encode())

    async def in_redis() -> None:
        async with Redis.from_url(get_settings().redis_url) as redis:
            await redis.set(f"by-hand:{world.tenant}", word, ex=1)

    async def in_the_log() -> None:
        logging.getLogger("httpx").warning("GET http://t/api/v1/x?q=%s", word)

    async def in_a_trace() -> None:
        with trace.get_tracer("own").start_as_current_span("by hand") as span:
            span.set_attribute("last", word)

    async def in_a_model() -> None:
        await ModelRouter(get_settings()).embed(word)

    async def in_an_answer() -> None:
        assert word in (await world.get("anna", f"/agents/{world.nora.id}")).text

    async def in_a_push() -> None:
        async with world.db() as db:
            await push.send_push_to_members(
                db, tenant_id=world.tenant, member_ids=[anna], payload={"title": word}
            )

    async def in_a_file() -> None:
        await s3.put_object("by-hand", word.encode())

    put = {
        "tables": in_a_row,
        "binary columns": in_bytes,
        "redis": in_redis,
        "log": in_the_log,
        "traces": in_a_trace,
        "models": in_a_model,
        "answers": in_an_answer,
        "pushes": in_a_push,
        "files": in_a_file,
    }
    assert put.keys() == places.look.keys()
    for name, puts in put.items():
        assert not words_in(await places.look[name](), chats.WRITTEN_THERE), name
        await puts()
        assert words_in(await places.look[name](), chats.WRITTEN_THERE), name


async def test_a_paused_account_is_told_to_its_member_without_its_name(world: Org) -> None:
    """It is read on a locked phone, too. That there is no Teams is told to nobody."""
    there = await chats.microsoft(world)
    await chats.signs_in(world, there)
    await chats.ticks_the_option(world, there)
    await chats.finds_no_teams(world, there)
    assert not world.pushes and not (await world.get("anna", "/notifications")).json()["items"]
    await chats.is_paused(world, there)
    [told] = (await world.get("anna", "/notifications")).json()["items"]
    [(who, pushed)] = world.pushes
    assert who == "anna"
    for words in (f"{told['title']} {told['body']}", pushed):
        assert not [word for word in ("teams", "chat", "microsoft", "@") if word in words.lower()]
