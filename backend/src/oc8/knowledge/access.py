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
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.capas.contributions import connectors_for, principal_resolver_for
from oc8.connections.acting import resolve_acting_person
from oc8.connections.login import live_member_for
from oc8.knowledge.connectors.registry import (
    connector_types,
    knowledge_plugin_gate,
    load_contributing_plugin,
)

logger = logging.getLogger(__name__)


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


async def _resolver_for(db: AsyncSession, data_source: m.DataSource) -> PrincipalResolver | None:
    """The resolver of the plugin that owns this source's connector type,
    chosen exactly as `resolve_connector` chooses the connector: a core
    connector has no plugin (None), and among this tenant's usable plugins
    contributing the type the last one wins. A resolver any other plugin
    registers for the same type is never used: it does not speak for that
    connector's people."""
    family = data_source.connector_type
    if family in connector_types():
        return None
    owner: str | None = None
    usable, _pending = await knowledge_plugin_gate(db, data_source.tenant_id)
    for name in usable:
        if load_contributing_plugin(name) and family in connectors_for(name):
            owner = name
    return principal_resolver_for(owner, family) if owner is not None else None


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
