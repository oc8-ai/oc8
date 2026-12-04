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
* `hidden` -- documents the last finished content sync stored hidden, by
  reason: the connector's own `access_gaps` counts (`stats["access_gaps"]`)
  and documents handed over without any list (`stats["access_missing"]`).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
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
    hidden: list[tuple[str, int]]


def hidden_reasons(stats: Mapping[str, Any] | None) -> list[tuple[str, int]]:
    """(reason, documents) a sync's stats say it stored hidden, largest first;
    reasons with no document are left out."""
    stats = stats or {}
    counts: dict[str, int] = {}
    gaps = stats.get("access_gaps")
    if isinstance(gaps, Mapping):
        for reason, count in gaps.items():
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                counts[str(reason)] = count
    missing = stats.get(ACCESS_MISSING)
    if isinstance(missing, int) and not isinstance(missing, bool) and missing > 0:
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
    last_sync_stats: Mapping[uuid.UUID, Mapping[str, Any]],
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
        out[ds.id] = AccessReport(
            with_access=int(with_access.get(ds.id, 0)),
            org_wide=org_wide,
            hidden=hidden_reasons(last_sync_stats.get(ds.id)),
        )
    return out
