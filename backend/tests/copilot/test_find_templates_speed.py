"""`find_templates` is fast and bounded: the embedding model is decided once
per ranking, cached texts are not embedded again, the rest go to the router
in one `embed_many` call, and a ranking that takes longer than
`RANK_TIMEOUT_S` suggests nothing -- the Copilot continues from scratch."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.control_tools import offered_tools  # noqa: F401 -- import order (a cycle)
from oc8.config import get_settings
from oc8.copilot import agent_match, template_match
from oc8.knowledge.retrieval import cosine_similarity
from oc8.modelrouter.router import ModelRouter
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import builder_office
from tests.copilot.test_find_templates import (
    NEED,
    SCORES,
    _catalogue,
    _find,
    _route,
    _Router,
    _run,
)

CANDIDATES = 60


class _CountingRouter(_Router):
    """`_Router`, counting the policy lookups and the `embed_many` calls."""

    def __init__(self, scores: dict[str, float]) -> None:
        super().__init__(scores)
        self.refusals = 0
        self.batches: list[list[str]] = []

    async def cloud_embedding_refusal(self, model: str, **_: object) -> str | None:
        self.refusals += 1
        return None

    async def embed_many(
        self, texts: list[str], model: str | None = None, **_: object
    ) -> list[list[float]]:
        self.batches.append(list(texts))
        return await super().embed_many(texts, model)


def _texts() -> list[tuple[str, str]]:
    labels = list(SCORES)
    return [
        (f"capa_available:tpl-{i}:1", f"{labels[i % len(labels)]}\nrole {i}\nsummary {i}")
        for i in range(CANDIDATES)
    ]


@pytest.fixture
def cloud_default(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """A cloud default embedding model (so the refusal is checked) and a
    counted locality lookup."""
    monkeypatch.setattr(get_settings(), "default_embedding_model", "openai/text-embedding-3-small")
    lookups: list[int] = []

    async def runs_locally(*_: Any) -> bool:
        lookups.append(1)
        return False

    monkeypatch.setattr(agent_match, "agent_runs_locally", runs_locally)
    return lookups


@pytest.mark.asyncio
async def test_a_ranking_decides_the_embedding_model_once(
    monkeypatch: pytest.MonkeyPatch, cloud_default: list[int]
) -> None:
    router = _CountingRouter(SCORES)
    _route(monkeypatch, router)
    agent_match.clear_embedding_cache()
    copilot = m.Agent(tenant_id=uuid.uuid4())
    texts = _texts()

    scores = await agent_match.rank_texts(None, request=NEED, texts=texts, copilot=copilot)  # type: ignore[arg-type]

    assert scores is not None and len(scores) == CANDIDATES
    assert len(cloud_default) == 1 and router.refusals == 1, "once per call, not per text"
    assert len(router.batches) == 1, "one embed_many call"
    assert router.batches[0] == [NEED, *(text for _, text in texts)]
    # Ranked again: every text is cached, only the request is embedded.
    again = await agent_match.rank_texts(None, request=NEED, texts=texts, copilot=copilot)  # type: ignore[arg-type]
    assert again == scores
    assert router.batches[1] == [NEED]
    assert len(cloud_default) == 2 and router.refusals == 2


@pytest.mark.asyncio
async def test_the_ranking_is_the_one_text_by_text_embedding_gave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _Router(SCORES)
    _route(monkeypatch, router)
    agent_match.clear_embedding_cache()
    texts = _texts()
    wanted = await router.embed(NEED)
    expected = [cosine_similarity(wanted, await router.embed(text)) for _, text in texts]

    async def runs_locally(*_: Any) -> bool:
        return False

    monkeypatch.setattr(agent_match, "agent_runs_locally", runs_locally)
    copilot = m.Agent(tenant_id=uuid.uuid4())
    # Half of them cached first: cached and fresh vectors keep their places.
    half = texts[::2]
    await agent_match.rank_texts(None, request=NEED, texts=half, copilot=copilot)  # type: ignore[arg-type]
    scores = await agent_match.rank_texts(None, request=NEED, texts=texts, copilot=copilot)  # type: ignore[arg-type]
    assert scores == expected


@pytest.mark.asyncio
async def test_a_slow_ranking_suggests_nothing_and_continues_from_scratch(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real router: a local embedding model that does not answer in time."""
    monkeypatch.setattr(get_settings(), "default_embedding_model", "nomic-embed-text")
    monkeypatch.setattr(template_match, "RANK_TIMEOUT_S", 0.2)

    async def stalled(self: ModelRouter, text: str, model: str) -> list[float]:
        await asyncio.sleep(5)
        return [1.0, 0.0]

    monkeypatch.setattr(ModelRouter, "_embed_ollama", stalled)
    agent_match.clear_embedding_cache()
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _catalogue(db, office)
        run, task = await _run(db, office)
        started = time.monotonic()
        outcome = await _find(db, office, run, task)
        assert time.monotonic() - started < 2, "gave up at the timeout"
        assert outcome is not None and "continue from scratch" in outcome.output, outcome.output
        await db.refresh(run)
        assert not run.context.get("template_suggestion")


@pytest.mark.asyncio
async def test_an_unreadable_catalog_suggests_nothing(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _route(monkeypatch, _Router(SCORES))

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("catalog down")

    monkeypatch.setattr(template_match, "catalog_for", broken)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office)
        with caplog.at_level("WARNING", logger="oc8.copilot.template_match"):
            outcome = await _find(db, office, run, task)
        assert outcome is not None and "continue from scratch" in outcome.output
        assert "template catalog could not be read" in caplog.text


@pytest.mark.asyncio
async def test_a_timed_out_ranking_keeps_what_it_embedded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow embedder gets further each time: the texts finished before the
    time limit are cached, and the next ranking embeds only the rest."""
    monkeypatch.setattr(get_settings(), "default_embedding_model", "nomic-embed-text")

    async def runs_locally(*_: Any) -> bool:
        return False

    monkeypatch.setattr(agent_match, "agent_runs_locally", runs_locally)
    embedded: list[str] = []
    slow = {"stuck"}

    async def ollama(self: ModelRouter, text: str, model: str) -> list[float]:
        if text in slow:
            await asyncio.sleep(5)
        embedded.append(text)
        return [1.0, 0.0]

    monkeypatch.setattr(ModelRouter, "_embed_ollama", ollama)
    agent_match.clear_embedding_cache()
    copilot = m.Agent(tenant_id=uuid.uuid4())
    texts = [("t1", "one"), ("t2", "two"), ("t3", "stuck"), ("t4", "four")]

    first = await agent_match.rank_texts(
        None,  # type: ignore[arg-type]
        request=NEED,
        texts=texts,
        copilot=copilot,
        time_limit=0.2,
    )
    assert first is None, "no suggestion from a ranking past its time"
    assert sorted(embedded) == sorted([NEED, "one", "two", "four"])
    embedded.clear()
    slow.clear()
    second = await agent_match.rank_texts(
        None,  # type: ignore[arg-type]
        request=NEED,
        texts=texts,
        copilot=copilot,
        time_limit=1,
    )
    assert second is not None and len(second) == 4
    assert sorted(embedded) == sorted([NEED, "stuck"]), "only what was left"
