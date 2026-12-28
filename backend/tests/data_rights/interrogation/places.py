"""Every place where a word may have come to on its way through oc8."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from redis.asyncio.connection import AbstractConnection
from sqlalchemy import text

from oc8.db.base import Base
from oc8.db.session import bind_member
from tests.data_rights.interrogation.world import Org, unpacked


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

    async def every_row(self) -> str:
        return await _every_row(self.world)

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
