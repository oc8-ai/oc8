"""What a source's access lists come to, for the data source page.

For a source that follows access (`DataSource.follow_source_access`) and whose
connector carries access lists (`carries_access`):

* `with_access` -- documents with a complete stored list, read from
  `kb_document_access` (a document fed into two bases counts once);
* `org_wide` -- of those, the ones nobody in particular may open: their list
  shares a principal with what the source's own resolver hands a viewer
  without a member (`visible_principals(TENANT_ONLY)`). Core therefore never
  learns which principal spelling means "the whole organisation"; it asks the
  same resolver retrieval asks, so the count is exactly what a run without a
  person sees;
* `hidden_total` -- documents nobody may open now, from the database: the
  source's live documents without a complete stored list (an incomplete
  list, or none yet). It holds after an incremental sync that read nothing;
* `hidden` -- why, as the newest finished run says: a content sync or an
  access sweep, whichever finished last (`reasons_from`, `reasons_at`). The
  connector's own `access_gaps` counts (`stats["access_gaps"]`), and the
  documents handed over without any list (a sync's `access_missing`, a
  sweep's `hidden_missing`). A run only counts what it read, so the reasons
  may cover fewer documents than `hidden_total`.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.knowledge.access import TENANT_ONLY, visible_principals

#: The reason `hidden` gives documents a sync stored without any list.
ACCESS_MISSING = "access_missing"


def carries_access(connector: object) -> bool:
    """Whether a connector hands over access lists, so its sources may follow them."""
    return getattr(connector, "carries_access", False) is True


@dataclass(frozen=True)
class AccessReport:
    with_access: int
    org_wide: int
    hidden_total: int
    hidden: list[tuple[str, int]]
    #: Which run the reasons come from (`sync` | `sweep`) and when it finished.
    reasons_from: str | None = None
    reasons_at: dt.datetime | None = None


@dataclass(frozen=True)
class FinishedRun:
    """The newest finished run of a source the reasons are read from."""

    kind: str  # "sync" | "sweep"
    finished_at: dt.datetime
    stats: Mapping[str, Any]


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def hidden_reasons(stats: Mapping[str, Any] | None) -> list[tuple[str, int]]:
    """(reason, documents) a run's stats say it left hidden, largest first;
    reasons with no document are left out. A sync's `access_missing` and a
    sweep's `hidden_missing` (no list at all) both read as `access_missing`."""
    stats = stats or {}
    counts: dict[str, int] = {}
    gaps = stats.get("access_gaps")
    if isinstance(gaps, Mapping):
        for reason, count in gaps.items():
            if _count(count):
                counts[str(reason)] = _count(count)
    missing = _count(stats.get(ACCESS_MISSING)) + _count(stats.get("hidden_missing"))
    if missing:
        counts[ACCESS_MISSING] = counts.get(ACCESS_MISSING, 0) + missing
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def _documents(tenant_id: uuid.UUID) -> Any:
    access = m.KbDocumentAccess
    return select(access.data_source_id, func.count(func.distinct(access.source_uri))).where(
        access.tenant_id == tenant_id, access.complete.is_(True)
    )


async def access_reports(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    sources: Iterable[m.DataSource],
    carrying: Iterable[uuid.UUID],
    last_runs: Mapping[uuid.UUID, FinishedRun],
) -> dict[uuid.UUID, AccessReport]:
    """The report of each live source in `sources` that follows access and
    whose id is in `carrying`; the others get none."""
    carrying = set(carrying)
    reported = [
        ds
        for ds in sources
        if ds.id in carrying and ds.follow_source_access and ds.deleted_at is None
    ]
    if not reported:
        return {}
    access = m.KbDocumentAccess
    ids = sorted(ds.id for ds in reported)
    with_access = dict(
        (
            await db.execute(
                _documents(tenant_id)
                .where(access.data_source_id.in_(ids))
                .group_by(access.data_source_id)
            )
        )
        .tuples()
        .all()
    )
    # Hidden from everyone: a live document of the source that no base holds
    # with a complete list.
    chunk = m.KbChunk
    covered = exists().where(
        access.tenant_id == chunk.tenant_id,
        access.kb_id == chunk.kb_id,
        access.data_source_id == chunk.data_source_id,
        access.source_uri == chunk.source_uri,
        access.complete.is_(True),
    )
    hidden_total = dict(
        (
            await db.execute(
                select(chunk.data_source_id, func.count(func.distinct(chunk.source_uri)))
                .where(
                    and_(
                        chunk.tenant_id == tenant_id,
                        chunk.data_source_id.in_(ids),
                        chunk.deleted_at.is_(None),
                        ~covered,
                    )
                )
                .group_by(chunk.data_source_id)
            )
        )
        .tuples()
        .all()
    )
    out: dict[uuid.UUID, AccessReport] = {}
    for ds in reported:
        org_wide = 0
        if with_access.get(ds.id):
            tenant_wide = await visible_principals(db, viewer=TENANT_ONLY, data_source=ds)
            if tenant_wide:
                row = (
                    await db.execute(
                        _documents(tenant_id)
                        .where(
                            access.data_source_id == ds.id,
                            access.principals.overlap(sorted(tenant_wide)),
                        )
                        .group_by(access.data_source_id)
                    )
                ).first()
                org_wide = int(row[1]) if row is not None else 0
        run = last_runs.get(ds.id)
        out[ds.id] = AccessReport(
            with_access=int(with_access.get(ds.id, 0)),
            org_wide=org_wide,
            hidden_total=int(hidden_total.get(ds.id, 0)),
            hidden=hidden_reasons(run.stats if run else None),
            reasons_from=run.kind if run else None,
            reasons_at=run.finished_at if run else None,
        )
    return out
