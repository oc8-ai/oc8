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
  connector registered for that connector type. Nobody (`member_id=None`) holds
  the tenant-wide principals only when the source shows its
  organisation-wide documents without a sign-in
  (`DataSource.org_wide_without_sign_in`); otherwise only a person the source
  itself confirms as a member does (`verified_only`).

Everything fails closed: no resolver, a resolver from a plugin that does not
contribute the connector, a plugin this tenant may not use, or a resolver
that errors -- all give the empty set, so nothing of that source is visible.

* `live_check` -- the stored lists lag a revoke by up to one permission
  sweep. Right before answering a person, the `AccessVerifier` of the same
  plugin asks the source, with that person's own login, whether they can
  still read the top documents. It only narrows. A person without their own
  login there is not checked, and the stored decision stands. Once the check
  runs, only a confirmed "readable" keeps a hit: a revoke, an answer that
  says nothing, an error or the time running out drops it.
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
    tenant-wide principals only, never a guess.

    `verified_only` (core decides it, from `DataSource.org_wide_without_sign_in`):
    grant the tenant-wide principals only to a person the source itself
    confirms as a member of the organisation. Then `member_id=None` and a
    person it cannot map get the empty set; a mapped person keeps exactly what
    the source says they hold.

    Optionally it also answers `connect_hint(db, *, tenant_id, member_id,
    data_source) -> str | None`, resolved by `getattr` (`source_access_hint`):
    the provider id of the login the person would have to connect to be mapped
    beyond the tenant-wide principals, or None when they already have it."""

    family: str

    async def principals_for(
        self,
        db: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID | None,
        data_source: m.DataSource,
        verified_only: bool,
    ) -> frozenset[str]: ...


class LiveCheck(Protocol):
    """One person's prepared check against one source (`AccessVerifier.prepare`).

    `readable` only talks to the source; it holds no database session, so
    core may cancel it at any point when the budget runs out. Per URI: True --
    the person can read it (the hit is kept); False -- they no longer can;
    missing -- the source said nothing usable. Anything but True drops the
    hit."""

    async def readable(self, source_uris: list[str]) -> Mapping[str, bool]: ...


class AccessVerifier(Protocol):
    """Contributed by a capa (`PluginContributions.add_access_verifier`).

    `family` is the connector type id whose sources it serves. `prepare`
    does all the database work for `member_id` -- finding their OWN login at
    the source (never a shared or app login, never another member's) and its
    token -- and returns the `LiveCheck` to run, or None when the person has
    no own login there, so nothing is checked and the stored decision stands.
    Raising means a login exists but cannot be used: the check failed, and
    every hit it was to confirm is dropped. Core runs `prepare` outside the
    time budget, so it is never cancelled mid-write; it relies on the token
    store's own HTTP timeout.

    A read-time filter only: core never writes what it learns here back to
    `kb_document_access`; the permission sweep owns the stored lists."""

    family: str

    async def prepare(
        self,
        db: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID,
        data_source: m.DataSource,
    ) -> LiveCheck | None: ...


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
    db: AsyncSession,
    *,
    viewer: Viewer,
    data_source: m.DataSource,
    verified_only: bool | None = None,
) -> frozenset[str]:
    """The principals `viewer` holds for `data_source`'s access lists. Empty
    when no usable resolver serves the source's connector, or it fails.

    `verified_only` is passed to the resolver; None (every reader of documents)
    means the source's own setting: tenant-wide principals only for a confirmed
    member unless the source shows organisation-wide documents without a
    sign-in. Only a question about the documents rather than a person (the
    access report's organisation-wide count) passes False."""
    if verified_only is None:
        verified_only = not data_source.org_wide_without_sign_in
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
                verified_only=verified_only,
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


@dataclass(frozen=True)
class SourceAccessHint:
    """The viewer sees only the tenant-wide documents of a source because they
    have not connected their own login there: `connect_provider` is the
    provider of that login, `plugin` the plugin whose source asks for it."""

    plugin: str
    connect_provider: str


async def source_access_hint(
    db: AsyncSession, *, viewer: Viewer, data_sources: Iterable[m.DataSource]
) -> SourceAccessHint | None:
    """The first of `data_sources` (following access) whose resolver says the
    viewer lacks their own login there, or None. Nobody in particular is never
    told to connect anything. A resolver without `connect_hint`, or one that
    fails, gives no hint: the hint only explains, it never grants."""
    if viewer.member_id is None:
        return None
    for ds in data_sources:
        if not ds.follow_source_access or ds.deleted_at is not None:
            continue
        owner = await _owning_plugin(db, ds)
        resolver = principal_resolver_for(owner, ds.connector_type) if owner else None
        hint = getattr(resolver, "connect_hint", None)
        if owner is None or not callable(hint):
            continue
        try:
            async with db.begin_nested():
                provider = await hint(
                    db, tenant_id=ds.tenant_id, member_id=viewer.member_id, data_source=ds
                )
        except Exception:
            logger.warning("connect hint for source %s failed; no hint shown", ds.id, exc_info=True)
            continue
        if isinstance(provider, str) and provider:
            return SourceAccessHint(plugin=owner, connect_provider=provider)
    return None


#: Added to an answer whose hits were left out because the source could not
#: confirm them (`LiveCheckResult.unconfirmed`).
UNCONFIRMED_NOTE = "Some documents could not be confirmed with the source and were left out."


@dataclass(frozen=True)
class LiveCheckResult:
    """What the live check takes away: every `(data_source_id, source_uri)`
    in `dropped` goes. `unconfirmed` is true when any of them went because
    the source could not confirm it, rather than because it said no."""

    dropped: frozenset[tuple[uuid.UUID, str]] = frozenset()
    unconfirmed: bool = False


#: Nothing checked, nothing dropped.
NOTHING_DROPPED = LiveCheckResult()


async def _prepare(
    db: AsyncSession, *, member_id: uuid.UUID, data_source: m.DataSource
) -> LiveCheck | Exception | None:
    """The source's prepared check for this person; None when it has no
    verifier or the person no own login there; the exception when a login
    exists but could not be used."""
    verifier = await _verifier_for(db, data_source)
    if verifier is None:
        return None
    try:
        # A savepoint, like the resolver: a verifier whose SQL fails rolls
        # back only its own work.
        async with db.begin_nested():
            return await verifier.prepare(
                db, tenant_id=data_source.tenant_id, member_id=member_id, data_source=data_source
            )
    except Exception as exc:
        logger.warning(
            "live access check for source %s could not start; its checked documents are left out",
            data_source.id,
            exc_info=True,
        )
        return exc


async def _confirmed(check: LiveCheck, uris: list[str]) -> tuple[set[str], set[str]]:
    """(confirmed readable, said no) among `uris`; everything else is unconfirmed."""
    answer = await check.readable(list(uris))
    if not isinstance(answer, Mapping):
        return set(), set()
    return (
        {uri for uri in uris if answer.get(uri) is True},
        {uri for uri in uris if answer.get(uri) is False},
    )


async def live_check(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    viewer: Viewer,
    documents: Iterable[tuple[uuid.UUID | None, str]],
) -> LiveCheckResult:
    """Which of `documents` to drop because the source, asked now with the
    viewer's own login, does not confirm the viewer can read them.

    `documents` comes best-ranked first. Only a viewer with a member is
    checked, only documents of this tenant's live sources that follow access,
    and only the first `LIVE_CHECK_MAX_DOCUMENTS` distinct ones of sources
    that can be checked. A source whose verifier finds no own login for the
    person is not checked and takes no slot; its documents keep the stored
    decision. Otherwise only a confirmed "readable"
    keeps a document: a "no", no answer, an error, or the sources not all
    answering within `LIVE_CHECK_BUDGET` seconds drops it.

    The database work (`AccessVerifier.prepare`) runs first, one source after
    another on this session and outside the budget; only the calls to the
    sources, in parallel, are timed. Pure read-time filtering -- nothing is
    written to `kb_document_access`, and nothing is ever added."""
    if viewer.member_id is None:
        return NOTHING_DROPPED
    ordered = list(dict.fromkeys((ds_id, uri) for ds_id, uri in documents if ds_id is not None))
    if not ordered:
        return NOTHING_DROPPED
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
    # Sources are prepared in rank order as their first document comes up,
    # and only documents of a checkable source fill the slots.
    checks: dict[uuid.UUID, LiveCheck] = {}
    failed: set[uuid.UUID] = set()
    skipped: set[uuid.UUID] = set()
    checked: list[tuple[uuid.UUID, str]] = []
    by_source: dict[uuid.UUID, list[str]] = {}
    for ds_id, uri in ordered:
        if len(checked) >= LIVE_CHECK_MAX_DOCUMENTS:
            break
        if ds_id not in sources or ds_id in skipped:
            continue
        if ds_id not in checks and ds_id not in failed:
            prepared = await _prepare(db, member_id=viewer.member_id, data_source=sources[ds_id])
            if isinstance(prepared, Exception):
                failed.add(ds_id)
            elif prepared is None:
                skipped.add(ds_id)
                continue
            else:
                checks[ds_id] = prepared
        checked.append((ds_id, uri))
        by_source.setdefault(ds_id, []).append(uri)
    if not checked:
        return NOTHING_DROPPED

    confirmed: set[tuple[uuid.UUID, str]] = set()
    said_no: set[tuple[uuid.UUID, str]] = set()
    order = list(checks)
    try:
        async with asyncio.timeout(LIVE_CHECK_BUDGET):
            answers = await asyncio.gather(
                *(_confirmed(checks[ds_id], by_source[ds_id]) for ds_id in order),
                return_exceptions=True,
            )
    except TimeoutError:
        logger.warning(
            "live access check for member %s ran past %ss; its unconfirmed documents are left out",
            viewer.member_id,
            LIVE_CHECK_BUDGET,
        )
    else:
        for ds_id, answer in zip(order, answers, strict=True):
            if isinstance(answer, BaseException):
                logger.warning(
                    "live access check for source %s failed; its checked documents are left out",
                    ds_id,
                    exc_info=answer,
                )
                continue
            yes, no = answer
            confirmed |= {(ds_id, uri) for uri in yes}
            said_no |= {(ds_id, uri) for uri in no - yes}

    dropped = frozenset(doc for doc in checked if doc not in confirmed)
    unconfirmed = any(doc not in said_no for doc in dropped)
    if dropped:
        # Counts only: a document's name or path never goes to the log.
        logger.info(
            "live access check dropped %d of %d checked documents for member %s "
            "(%d revoked, %d unconfirmed)",
            len(dropped),
            len(checked),
            viewer.member_id,
            len(dropped & said_no),
            len(dropped - said_no),
        )
    return LiveCheckResult(dropped=dropped, unconfirmed=unconfirmed)
