"""Copilot: start from what exists -- the templates that fit a new agent.

In Agent mode, once the person's need is clear and before it proposes an
agent from scratch, the Copilot calls `find_templates`. The candidates are the
person's own template catalog (`agents.template_catalog.catalog_for`, view
`all`): agents they can see, agents others shared as templates, the capa
templates they may hire today and -- with `plugin:view` -- the ones not
installed yet. The catalog decides who sees what; nothing here widens it.

Ranked in two steps, because capa templates on disk have no stored vector and
the catalog may be hundreds long: a cheap word-overlap prefilter keeps the
best `PREFILTER_SIZE` capa templates, and only those are embedded
(`agent_match.rank_texts`, cached per text and per version). The prefilter
reads the need together with its English key terms (`keywords`): a German
need shares no words with an English capa text. Agents (the person's own
and shared ones) never compete in the prefilter: up to
`AGENT_SHORTLIST_SIZE` of them are always ranked. At most `TEMPLATE_MATCH_LIMIT`, each at
least `TEMPLATE_MATCH_THRESHOLD`, best first. No embeddings, no candidates,
no catalog or no ranking within `RANK_TIMEOUT_S`: the Copilot continues from
scratch rather than push an unranked template.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any

from pydantic.alias_generators import to_camel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.template_catalog import CatalogItem, catalog_for
from oc8.copilot.agent_match import MATCH_THRESHOLD, rank_texts

if TYPE_CHECKING:
    from oc8.auth import Principal

__all__ = [
    "AGENT_SHORTLIST_SIZE",
    "PREFILTER_SIZE",
    "RANK_TIMEOUT_S",
    "TEMPLATE_MATCH_LIMIT",
    "TEMPLATE_MATCH_THRESHOLD",
    "TemplateMatch",
    "candidate_dict",
    "matching_templates",
]

#: How many templates are suggested at most.
TEMPLATE_MATCH_LIMIT = 3
#: The lowest cosine similarity at which a template counts as fitting -- the
#: same bar as an existing agent for a request.
TEMPLATE_MATCH_THRESHOLD: float = MATCH_THRESHOLD
#: How many capa templates the word prefilter hands to the embeddings.
PREFILTER_SIZE = 40
#: How many agents (`agent`, `agent_shared`) are ranked at most, beside the
#: prefiltered capa templates; past it, the prefilter picks among them too.
AGENT_SHORTLIST_SIZE = 20
#: How long the embeddings may take to rank the shortlist, in seconds. Past
#: it nothing is suggested and the Copilot continues from scratch: a template
#: saves the person a few answers, not worth a stalled turn.
RANK_TIMEOUT_S: float = 4.0

logger = logging.getLogger(__name__)

_AGENT_KINDS = frozenset({"agent", "agent_shared"})

_WORD = re.compile(r"\w{3,}", re.UNICODE)


@dataclass(frozen=True)
class TemplateMatch:
    item: CatalogItem
    score: float


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)}


def _text(item: CatalogItem) -> str:
    return f"{item.label}\n{item.role_title}\n{item.summary}"


def _best(items: list[CatalogItem], wanted: set[str], size: int) -> list[CatalogItem]:
    """The `size` items sharing the most words with `wanted`; ties keep the
    catalog's order (`sorted` is stable)."""
    if len(items) <= size:
        return items
    return sorted(items, key=lambda item: -len(wanted & _words(_text(item))))[:size]


def _shortlist(items: list[CatalogItem], need: str, keywords: str = "") -> list[CatalogItem]:
    """What the embeddings rank: up to `AGENT_SHORTLIST_SIZE` agents and the
    `PREFILTER_SIZE` capa templates sharing the most words with the need and
    its keywords; agents first. A short list of either is kept whole, in
    the catalog's order."""
    wanted = _words(need) | _words(keywords)
    agents = _best([i for i in items if i.kind in _AGENT_KINDS], wanted, AGENT_SHORTLIST_SIZE)
    capas = _best([i for i in items if i.kind not in _AGENT_KINDS], wanted, PREFILTER_SIZE)
    return [*agents, *capas]


async def _installed_versions(db: AsyncSession, items: list[CatalogItem]) -> dict[str, str]:
    """Each installed capa's current version, by capa id, in one statement."""
    ids = [item.id for item in items if item.kind == "capa_installed"]
    if not ids:
        return {}
    rows = await db.execute(select(m.Capa.id, m.Capa.current_version_id).where(m.Capa.id.in_(ids)))
    return {str(capa_id): str(version_id) for capa_id, version_id in rows.tuples()}


def _cache_tag(item: CatalogItem, installed: dict[str, str]) -> str:
    version = installed.get(str(item.id)) if item.kind == "capa_installed" else item.version
    return f"{item.kind}:{item.id}:{version or ''}"


async def matching_templates(
    db: AsyncSession,
    *,
    principal: Principal,
    member: m.OrgMember,
    need: str,
    copilot: m.Agent,
    keywords: str = "",
    restricted: bool = False,
) -> list[TemplateMatch]:
    """The person's catalog items that fit `need`, best first, at most
    `TEMPLATE_MATCH_LIMIT`, each at least `TEMPLATE_MATCH_THRESHOLD`. Empty
    when nothing fits or embeddings are unavailable. `keywords` (the need's
    English key terms) widen only the word prefilter; the embeddings rank
    against the need and its keywords together. `restricted`: the need may
    hold restricted content and is embedded on a local model only."""
    if not need.strip():
        return []
    try:
        # In a SAVEPOINT: a failed read must not abort the turn's transaction.
        async with db.begin_nested():
            items = await catalog_for(
                db, principal=principal, member=member, view="all", query=None
            )
    except Exception:
        # No catalog, no suggestion: the Copilot continues from scratch.
        logger.warning("find_templates: the template catalog could not be read", exc_info=True)
        return []
    shortlist = _shortlist(items, need, keywords)
    if not shortlist:
        return []
    installed = await _installed_versions(db, shortlist)
    scores = await rank_texts(
        db,
        request=f"{need}\n{keywords}" if keywords.strip() else need,
        texts=[(_cache_tag(item, installed), _text(item)) for item in shortlist],
        copilot=copilot,
        time_limit=RANK_TIMEOUT_S,
        restricted=restricted,
    )
    if scores is None:
        return []
    matches = [
        TemplateMatch(item=item, score=score)
        for item, score in zip(shortlist, scores, strict=True)
        if score >= TEMPLATE_MATCH_THRESHOLD
    ]
    matches.sort(key=lambda match: match.score, reverse=True)
    return matches[:TEMPLATE_MATCH_LIMIT]


#: Catalog fields the card never needs.
_INTERNAL = frozenset({"version"})


def candidate_dict(match: TemplateMatch) -> dict[str, Any]:
    """A candidate as the card reads it: the catalog DTO's camelCase fields
    (`GET /agent-templates/catalog`) plus `score`. JSON-ready."""
    out: dict[str, Any] = {}
    for field in fields(match.item):
        if field.name in _INTERNAL:
            continue
        value = getattr(match.item, field.name)
        if isinstance(value, uuid.UUID):
            value = str(value)
        elif isinstance(value, list):
            value = list(value)
        out[to_camel(field.name)] = value
    out["score"] = round(match.score, 4)
    return out
