"""Shared pieces of the learning tests: a stubbed model and a background
runner (`oc8.learning.background._spawn`)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from oc8 import models as m
from oc8.modelrouter.types import CompletionResult, Usage
from tests.conftest import AppSessionFactory


def answer(text: str, *, tokens_in: int = 30, tokens_out: int = 2) -> CompletionResult:
    return CompletionResult(
        text=text,
        tool_calls=[],
        usage=Usage(tokens_in=tokens_in, tokens_out=tokens_out),
        stop_reason="stop",
        provider="openai",
        model="gpt-mini",
    )


class FakeComplete:
    """Stands in for `complete_with_fallback`: answers in order (the last one
    repeats), records every call's keyword arguments."""

    def __init__(self, *answers: CompletionResult | Exception) -> None:
        self._answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _db: Any, _router: Any, **kwargs: Any) -> CompletionResult:
        self.calls.append(kwargs)
        reply = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


class Jobs:
    """Collects background jobs instead of starting them."""

    def __init__(self) -> None:
        self.jobs: list[Callable[[], Awaitable[None]]] = []

    def __call__(self, job: Callable[[], Awaitable[None]]) -> None:
        self.jobs.append(job)

    async def run_all(self) -> None:
        jobs, self.jobs = self.jobs, []
        for job in jobs:
            await job()


async def agent_with_run(
    app_session: AppSessionFactory,
    *,
    source: str = "chat",
    state: str = "done",
    context: dict[str, Any] | None = None,
    presentation: dict[str, Any] | None = None,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """(tenant, agent, run): one agent in its own department and one run."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        department = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
        db.add(department)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=department.id,
            name="Nora",
            role_title="Sales",
            presentation=presentation or {},
        )
        db.add(agent)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state=state,
            source=source,
            context=context if context is not None else {"task": "Angebot", "output": "Brutto"},
        )
        db.add(run)
        await db.flush()
        return tenant, agent.id, run.id


class WordEmbedRouter:
    """Bag-of-words stand-in for the embedder (`oc8.memory.router`): one
    bucket per word, so texts sharing words are similar and texts sharing
    none are orthogonal."""

    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        import zlib

        from oc8.models.knowledge import EMBED_DIM

        vec = [0.0] * EMBED_DIM
        for word in text.lower().split():
            vec[zlib.crc32(word.strip(".,?!").encode()) % EMBED_DIM] += 1.0
        if not any(vec):
            vec[0] = 1.0
        return vec

    async def cloud_embedding_refusal(self, *_: object, **__: object) -> None:
        return None
