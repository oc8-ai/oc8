"""Copilot: start from what exists -- the templates that fit a new agent.

In Agent mode, once the person's need is clear and before it proposes an
agent from scratch, the Copilot calls `find_templates`. The candidates are the
person's own template catalog (`agents.template_catalog.catalog_for`, view
`all`): agents they can see, agents others shared as templates, the capa
templates they may hire today and -- with `plugin:view` -- the ones not
installed yet. The catalog decides who sees what; nothing here widens it.

Ranked in two steps, because capa templates on disk have no stored vector and
the catalog may be hundreds long: a cheap word-overlap prefilter keeps the
best `PREFILTER_SIZE`, and only those are embedded (`agent_match.rank_texts`,
cached per text and per version). At most `TEMPLATE_MATCH_LIMIT`, each at
least `TEMPLATE_MATCH_THRESHOLD`, best first. No embeddings, no candidates:
the Copilot continues from scratch rather than push an unranked template.
"""

from __future__ import annotations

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
    "PREFILTER_SIZE",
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
#: How many catalog items the word prefilter hands to the embeddings.
PREFILTER_SIZE = 40

_WORD = re.compile(r"\w{3,}", re.UNICODE)


@dataclass(frozen=True)
class TemplateMatch:
    item: CatalogItem
    score: float


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)}


def _text(item: CatalogItem) -> str:
    return f"{item.label}\n{item.role_title}\n{item.summary}"


def _shortlist(items: list[CatalogItem], need: str) -> list[CatalogItem]:
    """The `PREFILTER_SIZE` items sharing the most words with `need`; ties
    keep the catalog's order (`sorted` is stable)."""
    if len(items) <= PREFILTER_SIZE:
        return items
    wanted = _words(need)
    return sorted(items, key=lambda item: -len(wanted & _words(_text(item))))[:PREFILTER_SIZE]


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
) -> list[TemplateMatch]:
    """The person's catalog items that fit `need`, best first, at most
    `TEMPLATE_MATCH_LIMIT`, each at least `TEMPLATE_MATCH_THRESHOLD`. Empty
    when nothing fits or embeddings are unavailable."""
    if not need.strip():
        return []
    items = await catalog_for(db, principal=principal, member=member, view="all", query=None)
    shortlist = _shortlist(items, need)
    if not shortlist:
        return []
    installed = await _installed_versions(db, shortlist)
    scores = await rank_texts(
        db,
        request=need,
        texts=[(_cache_tag(item, installed), _text(item)) for item in shortlist],
        copilot=copilot,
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
