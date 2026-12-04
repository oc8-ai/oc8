"""Who is asking, and which of a source's principals they hold.

A data source that follows source access (`DataSource.follow_source_access`)
stores each document's access list in `kb_document_access`: opaque principal
strings the connector produced. Retrieval shows such a document only to a
viewer holding one of them. This module answers the two questions that
needs:

* `viewer_for_run` -- the person a run's answer goes back to, if any. Only a
  live chat or Copilot turn, or a delegation traced back to one
  (`live_member_for`). Scheduled, triggered, manual, handoff and flow runs
  answer channels other people read, so they view as nobody.
* `visible_principals` -- the principals a viewer holds for one source,
  from the `PrincipalResolver` the capa that contributes the source's
  connector registered for that connector type. Nobody (`member_id=None`)
  still holds the tenant-wide principals.

Everything fails closed: no resolver, a resolver from a plugin that does not
contribute the connector, a plugin this tenant may not use, or a resolver
that errors -- all give the empty set, so nothing of that source is visible.

* `live_denied` -- the stored lists lag a revoke by up to one permission
  sweep. Right before answering a person, the `AccessVerifier` of the same
  plugin asks the source, with that person's own login, whether they can
  still read the top documents. It only narrows: a document the source says
  is no longer readable is dropped; anything it cannot say keeps the stored
  decision, which is already fail closed.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.capas.contributions import (
    access_verifier_for,
    connectors_for,
    principal_resolver_for,
)
from oc8.connections.acting import resolve_acting_person
from oc8.connections.login import live_member_for
from oc8.knowledge.connectors.registry import (
    connector_types,
    knowledge_plugin_gate,
    load_contributing_plugin,
)

logger = logging.getLogger(__name__)

#: At most this many distinct documents, the top-ranked ones, are checked
#: live per answer; the rest keep their stored decision.
LIVE_CHECK_MAX_DOCUMENTS = 10
#: Seconds the whole live check may take, every source together.
LIVE_CHECK_BUDGET = 2.0


class PrincipalResolver(Protocol):
    """Contributed by a capa (`PluginContributions.add_principal_resolver`).

    `family` is the connector type id whose sources it serves. For a person it
    returns their principals plus the tenant-wide ones; for `member_id=None`
    the tenant-wide principals only. A person it cannot map gets the
    tenant-wide principals only, never a guess."""

    family: str

    async def principals_for(
        self,
        db: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID | None,
        data_source: m.DataSource,
    ) -> frozenset[str]: ...


class AccessVerifier(Protocol):
    """Contributed by a capa (`PluginContributions.add_access_verifier`).

    `family` is the connector type id whose sources it serves. `verify` asks
    the source, with `member_id`'s OWN login there (never a shared or app
    login, never another member's), whether that person can still read each
    of `source_uris`. Per URI: True -- readable; False -- no longer readable
    (the hit is dropped); missing -- could not tell (the stored decision
    stands). `None` means the person has no usable own login at the source,
    so nothing can be checked.

    A read-time filter only: core never writes what it learns here back to
    `kb_document_access`; the permission sweep owns the stored lists. Core
    may cancel `verify` when the budget runs out, so a verifier does its
    database work (finding the login, its token) first and its network calls
    last, and does not retry."""

    family: str

    async def verify(
        self,
        db: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID,
        data_source: m.DataSource,
        source_uris: list[str],
    ) -> Mapping[str, bool] | None: ...


@dataclass(frozen=True)
class Viewer:
    """The person retrieval answers to; `member_id=None` is nobody in
    particular, who sees only what the whole organisation may see."""

    member_id: uuid.UUID | None


#: Nobody in particular: what a retrieval without a viewer means.
TENANT_ONLY = Viewer(member_id=None)


async def viewer_for_run(db: AsyncSession, run: m.AgentRun | None) -> Viewer:
    """The run's viewer: the person `live_member_for` finds, else nobody.

    `resolve_acting_person` only feeds `live_member_for` the run's carried
    person; whether that person is the viewer is `live_member_for`'s call
    alone. A run acting for someone it does not answer to live (a trigger
    acting for its creator, a handoff) views as nobody."""
    if run is None:
        return TENANT_ONLY
    member_id = await live_member_for(db, run, await resolve_acting_person(db, run))
    return Viewer(member_id=member_id)


async def _owning_plugin(db: AsyncSession, data_source: m.DataSource) -> str | None:
    """The plugin that owns this source's connector type, chosen exactly as
    `resolve_connector` chooses the connector: a core connector has no plugin
    (None), and among this tenant's usable plugins contributing the type the
    last one wins."""
    family = data_source.connector_type
    if family in connector_types():
        return None
    owner: str | None = None
    usable, _pending = await knowledge_plugin_gate(db, data_source.tenant_id)
    for name in usable:
        if load_contributing_plugin(name) and family in connectors_for(name):
            owner = name
    return owner


async def _resolver_for(db: AsyncSession, data_source: m.DataSource) -> PrincipalResolver | None:
    """The resolver of the plugin that owns this source's connector type
    (`_owning_plugin`). A resolver any other plugin registers for the same
    type is never used: it does not speak for that connector's people."""
    owner = await _owning_plugin(db, data_source)
    return principal_resolver_for(owner, data_source.connector_type) if owner else None


async def _verifier_for(db: AsyncSession, data_source: m.DataSource) -> AccessVerifier | None:
    """The verifier of the plugin that owns this source's connector type,
    for the same reason as `_resolver_for`."""
    owner = await _owning_plugin(db, data_source)
    return access_verifier_for(owner, data_source.connector_type) if owner else None


async def visible_principals(
    db: AsyncSession, *, viewer: Viewer, data_source: m.DataSource
) -> frozenset[str]:
    """The principals `viewer` holds for `data_source`'s access lists. Empty
    when no usable resolver serves the source's connector, or it fails."""
    resolver = await _resolver_for(db, data_source)
    if resolver is None:
        return frozenset()
    try:
        # A savepoint: a resolver whose SQL fails rolls back only its own
        # work, and the search goes on without this source.
        async with db.begin_nested():
            principals = await resolver.principals_for(
                db,
                tenant_id=data_source.tenant_id,
                member_id=viewer.member_id,
                data_source=data_source,
            )
    except Exception:
        logger.exception(
            "principal resolver for %s failed; source %s shows nothing",
            data_source.connector_type,
            data_source.id,
        )
        return frozenset()
    return frozenset(p for p in principals if isinstance(p, str) and p)


async def principals_by_source(
    db: AsyncSession, *, viewer: Viewer, data_sources: Iterable[m.DataSource]
) -> dict[uuid.UUID, frozenset[str]]:
    """`visible_principals` for each source, once each: different sources may
    belong to different directories, so a viewer's principals are per source."""
    return {
        ds.id: await visible_principals(db, viewer=viewer, data_source=ds) for ds in data_sources
    }


async def _denied_by_source(
    db: AsyncSession, *, member_id: uuid.UUID, data_source: m.DataSource, uris: list[str]
) -> set[str]:
    """Which of `uris` the source says `member_id` can no longer read. Empty
    when it has no verifier, the person has no own login there, or the
    verifier fails: the stored decision stands."""
    verifier = await _verifier_for(db, data_source)
    if verifier is None:
        return set()
    try:
        # A savepoint, like the resolver: a verifier whose SQL fails rolls
        # back only its own work.
        async with db.begin_nested():
            answer = await verifier.verify(
                db,
                tenant_id=data_source.tenant_id,
                member_id=member_id,
                data_source=data_source,
                source_uris=list(uris),
            )
    except Exception:
        logger.warning(
            "live access check for source %s failed; its documents keep their stored access",
            data_source.id,
            exc_info=True,
        )
        return set()
    if not isinstance(answer, Mapping):
        return set()
    # Only what was asked, and only an explicit "no": the check never adds.
    return {uri for uri in uris if answer.get(uri) is False}


async def live_denied(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    viewer: Viewer,
    documents: Iterable[tuple[uuid.UUID | None, str]],
) -> frozenset[tuple[uuid.UUID, str]]:
    """The `(data_source_id, source_uri)` documents of `documents` the source
    says `viewer` can no longer read; the caller drops their hits.

    `documents` comes best-ranked first. Only a viewer with a member is
    checked, only documents of this tenant's live sources that follow access,
    and only the first `LIVE_CHECK_MAX_DOCUMENTS` distinct ones. Sources are
    asked one after another on this session, all within `LIVE_CHECK_BUDGET`
    seconds: what is not answered by then keeps its stored decision, and so
    does every document the verifier cannot judge, has no login for, or
    fails on. Pure read-time filtering -- nothing is written to
    `kb_document_access`, and nothing is ever added."""
    if viewer.member_id is None:
        return frozenset()
    ordered = list(dict.fromkeys((ds_id, uri) for ds_id, uri in documents if ds_id is not None))
    if not ordered:
        return frozenset()
    sources = {
        ds.id: ds
        for ds in (
            await db.execute(
                select(m.DataSource).where(
                    m.DataSource.tenant_id == tenant_id,
                    m.DataSource.id.in_(sorted({ds_id for ds_id, _ in ordered})),
                    m.DataSource.follow_source_access.is_(True),
                    m.DataSource.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    }
    checked = [(ds_id, uri) for ds_id, uri in ordered if ds_id in sources]
    checked = checked[:LIVE_CHECK_MAX_DOCUMENTS]
    if not checked:
        return frozenset()
    by_source: dict[uuid.UUID, list[str]] = {}
    for ds_id, uri in checked:
        by_source.setdefault(ds_id, []).append(uri)

    denied: set[tuple[uuid.UUID, str]] = set()
    try:
        async with asyncio.timeout(LIVE_CHECK_BUDGET):
            for ds_id, uris in by_source.items():
                gone = await _denied_by_source(
                    db, member_id=viewer.member_id, data_source=sources[ds_id], uris=uris
                )
                denied |= {(ds_id, uri) for uri in gone}
    except TimeoutError:
        logger.warning(
            "live access check for member %s ran past %ss; unanswered documents keep "
            "their stored access",
            viewer.member_id,
            LIVE_CHECK_BUDGET,
        )
    if denied:
        # Counts only: a document's name or path never goes to the log.
        logger.info(
            "live access check dropped %d of %d checked documents for member %s",
            len(denied),
            len(checked),
            viewer.member_id,
        )
    return frozenset(denied)
