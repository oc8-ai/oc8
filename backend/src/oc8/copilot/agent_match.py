"""Copilot: existing agent first -- the agents that fit a person's request.

Before the Copilot does a tool task itself it offers an agent that already
does it. Three filters, in this order, and nothing is offered that fails one:

1. the agent has the tool -- assigned to it by its PUBLISHED version and not
   set to `never` outright by its rules or its admin
   (`oc8.guardrails.runtime.reachable`);
2. the person may run it -- exactly what `POST /agents/{id}/run` would decide
   for them (`run_reach` + `agent_runnable_in`), resolved off-request from the
   stored member, and never what the Copilot itself may reach: the Copilot
   crosses departments, the person it acts for may not;
3. its published name, role title and mission are close to the request
   (embedding cosine >= `MATCH_THRESHOLD`), best first, at most `MATCH_LIMIT`.

No embeddings, no matches: the Copilot falls through to its direct offer
rather than guess an unranked agent.
"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.repo import RunReach, agent_runnable_in, start_reach
from oc8.agents.versioning import resolve_version
from oc8.authz.authority import authority_for_member
from oc8.authz.scope import scope_for_member
from oc8.config import get_settings
from oc8.guardrails.runtime import reachable_of
from oc8.knowledge.embedding_policy import (
    LOCAL_AGENT_REASON,
    RESTRICTED_RUN_REASON,
    agent_runs_locally,
)
from oc8.knowledge.retrieval import cosine_similarity
from oc8.modelrouter import EmbeddingUnavailable, get_model_router
from oc8.modelrouter.router import embedding_local_tag
from oc8.runtime.fencing import one_line

logger = logging.getLogger(__name__)

#: The lowest cosine similarity at which an agent counts as fitting.
MATCH_THRESHOLD: float = 0.6
#: How many fitting agents are offered at most.
MATCH_LIMIT: int = 3

#: How many texts are embedded at the same time (`ModelRouter.embed_many`).
EMBED_CONCURRENCY: int = 8

_CACHE_SIZE = 512
#: Longest agent or department name put into a turn (they are person-typed).
_NAME_LIMIT = 120


@dataclass(frozen=True)
class AgentMatch:
    agent_id: uuid.UUID
    name: str
    department_id: uuid.UUID
    department_name: str
    score: float


class _VectorCache:
    """Process-local LRU of agent-text vectors, keyed by (model, sha256(text)).

    Agent texts change only on a publish or a rename, and then hash
    differently; the request text is never cached."""

    def __init__(self, size: int) -> None:
        self._size = size
        self._rows: OrderedDict[tuple[str, str], list[float]] = OrderedDict()

    @staticmethod
    def key(model: str, text: str) -> tuple[str, str]:
        return model, hashlib.sha256(text.encode("utf-8")).hexdigest()

    def get(self, key: tuple[str, str]) -> list[float] | None:
        vector = self._rows.get(key)
        if vector is not None:
            self._rows.move_to_end(key)
        return vector

    def put(self, key: tuple[str, str], vector: list[float]) -> None:
        self._rows[key] = vector
        self._rows.move_to_end(key)
        while len(self._rows) > self._size:
            self._rows.popitem(last=False)

    def clear(self) -> None:
        self._rows.clear()


_vectors = _VectorCache(_CACHE_SIZE)


def clear_embedding_cache() -> None:
    """Empty the agent-text vector cache (tests)."""
    _vectors.clear()


# ------------------------------------------------------------------ may run


def _paused(agent: m.Agent) -> bool:
    return agent.status == "paused" or agent.pause_reason is not None


async def member_run_reach(
    db: AsyncSession, *, member_id: uuid.UUID, tenant_id: uuid.UUID, token_role: str | None
) -> RunReach | None:
    """The person's `run:start` reach, built from the stored member alone --
    the same authority and scope `POST /agents/{id}/run` reads off a request.
    None for no such (live) person in this tenant."""
    member = await db.get(m.OrgMember, member_id)
    if member is None or member.deleted_at is not None or member.tenant_id != tenant_id:
        return None
    authority = await authority_for_member(db, member, token_role=token_role)
    scope = await scope_for_member(db, member, token_role=token_role)
    return await start_reach(db, authority=authority, scope=scope)


def runnable_with(reach: RunReach | None, agent: m.Agent) -> bool:
    """`member_may_run_agent` for a caller that already holds the person's
    reach (`member_run_reach`) -- one lookup for a whole roster."""
    if reach is None or agent.is_tenant_assistant or _paused(agent):
        return False
    return agent_runnable_in(reach, agent)


async def member_may_run_agent(
    db: AsyncSession, *, member_id: uuid.UUID, agent: m.Agent, token_role: str | None = None
) -> bool:
    """Whether this person may start `agent` now: never a deleted, paused,
    hire-pending or tenant-assistant agent; otherwise `run:start` must reach
    the agent's department for them.

    `token_role` is the role claim of the token behind the chat, when the
    caller has one (a member with no assigned role is authorised by it);
    without it the stored row decides alone, which fails closed."""
    if agent.deleted_at is not None or agent.is_tenant_assistant or _paused(agent):
        return False
    reach = await member_run_reach(
        db, member_id=member_id, tenant_id=agent.tenant_id, token_role=token_role
    )
    return runnable_with(reach, agent)


# ------------------------------------------------------------------ has tool


async def _frame(db: AsyncSession, agent: m.Agent) -> m.Department | None:
    return await db.get(m.Department, agent.department_id)


def _tool_enabled(
    department: m.Department | None, published: Mapping[str, Any], tool_key: str
) -> bool:
    frame = (department.frame or {}) if department is not None else {}
    return tool_key in reachable_of(published, frame)


async def agent_has_tool(db: AsyncSession, agent: m.Agent, tool_key: str) -> bool:
    """Whether `agent` can reach `tool_key`: assigned by its PUBLISHED version
    (a draft grants nothing) and not set to `never` outright."""
    published = await resolve_version(db, None, agent)
    return _tool_enabled(await _frame(db, agent), published, tool_key)


# ------------------------------------------------------------------ embedding


@dataclass(frozen=True)
class _Embedding:
    """Which model embeds for this Copilot, decided once per ranking: the
    deployment's default embedding model -- or the local fallback when a cloud
    default is refused for this tenant, and only a local model when the
    Copilot runs on one or the request may hold restricted content
    (`memory/router._embed_memory`)."""

    model: str
    require_local: str | None


async def _embedding(db: AsyncSession, copilot: m.Agent, *, restricted: bool = False) -> _Embedding:
    """Raises `EmbeddingUnavailable` when the refusal cannot be decided."""
    settings = get_settings()
    require_local = RESTRICTED_RUN_REASON if restricted else None
    if await agent_runs_locally(db, copilot, None):
        require_local = LOCAL_AGENT_REASON
    model = settings.default_embedding_model
    if embedding_local_tag(model) is None:
        refusal = await get_model_router().cloud_embedding_refusal(
            model, tenant_id=copilot.tenant_id, db=db, require_local=require_local
        )
        if refusal is not None:
            model = settings.local_embedding_model
    return _Embedding(model=model, require_local=require_local)


async def _vectors_of(
    db: AsyncSession,
    *,
    request: str,
    texts: list[tuple[str, str]],
    copilot: m.Agent,
    time_limit: float | None = None,
    restricted: bool = False,
) -> tuple[list[float], list[list[float]]] | None:
    """The vectors of `request` and of each `(cache_tag, text)`, in order.

    The embedding model is decided once; cached texts are not embedded again
    and the rest are embedded together with the request in one
    `embed_many` call (at most `EMBED_CONCURRENCY` at a time). Each text is
    cached under its tag (`cache_tag` joins the key -- e.g. the version a
    template text was read from -- and is never embedded); the request never
    is. None when no embedding can be had or `time_limit` passes first."""
    started = time.monotonic()
    try:
        embedding = await _embedding(db, copilot, restricted=restricted)
        keys = [
            _VectorCache.key(embedding.model, f"{tag}\x00{text}" if tag else text)
            for tag, text in texts
        ]
        found: list[list[float] | None] = [_vectors.get(key) for key in keys]
        missing = [i for i, vector in enumerate(found) if vector is None]
        left = None if time_limit is None else time_limit - (time.monotonic() - started)
        if left is not None and left <= 0:
            raise EmbeddingUnavailable(f"no time left of {time_limit}s to embed")

        def keep(index: int, vector: list[float]) -> None:
            # Cached as each text finishes: past the time limit the next call
            # embeds only what is left (the request, index 0, never is).
            if index > 0:
                _vectors.put(keys[missing[index - 1]], vector)

        fresh = await get_model_router().embed_many(
            [request, *(texts[i][1] for i in missing)],
            model=embedding.model,
            tenant_id=copilot.tenant_id,
            db=db,
            require_local=embedding.require_local,
            concurrency=EMBED_CONCURRENCY,
            time_limit=left,
            on_done=keep,
        )
    except EmbeddingUnavailable as exc:
        logger.info("no agent match: embeddings are unavailable (%s)", exc)
        return None
    for i, vector in zip(missing, fresh[1:], strict=True):
        _vectors.put(keys[i], vector)
        found[i] = vector
    return fresh[0], [vector for vector in found if vector is not None]


# ------------------------------------------------------------------ match


async def matching_agents(
    db: AsyncSession,
    *,
    member_id: uuid.UUID,
    tool_key: str | None,
    request: str,
    copilot: m.Agent,
    token_role: str | None = None,
    restricted: bool = False,
) -> list[AgentMatch]:
    """The agents of the Copilot's tenant that have `tool_key` (any agent
    when `tool_key` is None), that this person may run, and whose published
    name, role title and mission fit `request` -- best first, at most `MATCH_LIMIT`, each at least
    `MATCH_THRESHOLD`. Empty when embeddings are unavailable. `restricted`:
    the request may hold restricted content and reaches a local model only."""
    agents = (
        (
            await db.execute(
                select(m.Agent)
                .where(
                    m.Agent.tenant_id == copilot.tenant_id,
                    m.Agent.deleted_at.is_(None),
                    m.Agent.is_tenant_assistant.is_(False),
                    m.Agent.id != copilot.id,
                )
                .order_by(m.Agent.name, m.Agent.id)
            )
        )
        .scalars()
        .all()
    )
    reach = await member_run_reach(
        db, member_id=member_id, tenant_id=copilot.tenant_id, token_role=token_role
    )
    if reach is None:
        return []

    candidates: list[tuple[m.Agent, m.Department | None, str]] = []
    for agent in agents:
        published = await resolve_version(db, None, agent)
        department = await _frame(db, agent)
        if tool_key is not None and not _tool_enabled(department, published, tool_key):
            continue
        if not runnable_with(reach, agent):
            continue
        role_title = published.get("role_title") or ""
        mission = published.get("mission") or ""
        text = f"{agent.name}\n{role_title}\n{mission}"
        candidates.append((agent, department, text))
    if not candidates:
        return []

    vectors = await _vectors_of(
        db,
        request=request,
        texts=[("", text) for _, _, text in candidates],
        copilot=copilot,
        restricted=restricted,
    )
    if vectors is None:
        return []
    wanted, candidate_vectors = vectors
    matches: list[AgentMatch] = []
    for (agent, department, _text), vector in zip(candidates, candidate_vectors, strict=True):
        score = cosine_similarity(wanted, vector)
        if score < MATCH_THRESHOLD:
            continue
        matches.append(
            AgentMatch(
                agent_id=agent.id,
                name=agent.name,
                department_id=agent.department_id,
                department_name=department.name if department is not None else "",
                score=score,
            )
        )
    matches.sort(key=lambda match: match.score, reverse=True)
    return matches[:MATCH_LIMIT]


async def rank_texts(
    db: AsyncSession,
    *,
    request: str,
    texts: list[tuple[str, str]],
    copilot: m.Agent,
    time_limit: float | None = None,
    restricted: bool = False,
) -> list[float] | None:
    """The cosine of `request` to each `(cache_tag, text)`, in order -- for
    candidates that have no stored vector (the Copilot's template catalog, capa
    templates not installed). Each text is cached under its tag; the request
    never is. None when embeddings are unavailable or `time_limit` (seconds)
    passes first: rank nothing, guess nothing. `restricted`: as in
    `matching_agents`."""
    if not texts:
        return []
    vectors = await _vectors_of(
        db,
        request=request,
        texts=texts,
        copilot=copilot,
        time_limit=time_limit,
        restricted=restricted,
    )
    if vectors is None:
        return None
    wanted, text_vectors = vectors
    return [cosine_similarity(wanted, vector) for vector in text_vectors]


def agent_fit_text(matches: list[AgentMatch]) -> str:
    """The block a user turn carries: the agents that fit it, best first.
    Empty without matches. The heading is what the Copilot's mission keys on."""
    if not matches:
        return ""
    lines = [
        f"- {one_line(match.name, _NAME_LIMIT)} "
        f"({one_line(match.department_name, _NAME_LIMIT)}) — fit {match.score:.2f}"
        for match in matches
    ]
    return (
        "\n\nAgents that fit this request and that this person may run (best first):\n"
        + "\n".join(lines)
    )
