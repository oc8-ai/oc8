"""What switching a system on would read and who could see it now: numbers, field
names and departments, never a record. Stores nothing."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Final

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.releases import shares_name
from oc8.data_rights.touched import system_key
from oc8.models.core import DEPARTMENT_KIND_STANDARD
from oc8.world.fetch import (
    Incomplete,
    LoginCheck,
    LoginRefused,
    SourceUnavailable,
    fetch_page,
    lacks_optional,
)
from oc8.world.problems import Problem
from oc8.world.sight import departments_shown
from oc8.world.sources import Login, SourceRefused, mapped, place_of

#: The most a preview may take for all kinds together: somebody waits for it.
PREVIEW_TIMEOUT_S: Final = 60.0


@dataclass(frozen=True)
class KindPreview:
    entity: str
    kind: str
    fields: list[str]
    #: How many the login can read; some of them come only once another record
    #: names them. None: see `problem`, which is of this kind alone.
    count: int | None
    problem: Problem | None = None


@dataclass(frozen=True)
class AreaPreview:
    area: str
    kinds: list[KindPreview]
    departments: list[m.Department]


@dataclass(frozen=True)
class Preview:
    areas: list[AreaPreview]
    #: Another system has the name as well, so no release under it applies.
    name_shared: bool
    #: `change_login` would remove what the map holds of the system.
    elsewhere: bool


async def preview(db: AsyncSession, *, conn: m.McpConnection, login: Login) -> Preview:
    """Raises `SourceUnavailable` or `LoginRefused` for what stops every kind. A
    kind without an answer in time is named so, and the others are shown."""
    found = mapped(conn)
    if found is None:
        raise SourceRefused("no_map")
    declared, world = found
    # Never stored: only what `fetch_page` needs to know.
    source = m.WorldSource(
        tenant_id=conn.tenant_id,
        connection_id=conn.id,
        system_key=system_key(conn),
        target=place_of(conn, login),
        without_optional={},
    )
    check, deadline = LoginCheck(), time.monotonic() + PREVIEW_TIMEOUT_S
    kinds: dict[str, list[KindPreview]] = {}
    for entity, decl in world.entities.items():
        count: int | None = None
        problem: Problem | None = None
        try:
            page = await fetch_page(
                db,
                source,
                entity,
                login=login,
                where=[],
                order=f"{decl.changed},id",
                offset=0,
                limit=1,
                check=check,
                deadline=deadline,
            )
            count = page.total
        except Incomplete as exc:
            problem = exc.code
        except (LoginRefused, SourceUnavailable) as exc:
            if exc.code not in ("kind_not_readable", "no_answer"):
                raise
            problem = exc.code
        fields = decl.required_fields if lacks_optional(source, entity) else decl.fields
        kinds.setdefault(declared.data_areas[entity], []).append(
            KindPreview(entity, decl.kind, fields, count, problem)
        )
    seen_by = await _seen_by(db, conn, login)
    return Preview(
        [AreaPreview(area, kinds[area], seen_by.get(area, [])) for area in sorted(kinds)],
        await shares_name(db, conn),
        await _elsewhere(db, conn, source.target),
    )


async def _elsewhere(db: AsyncSession, conn: m.McpConnection, target: str) -> bool:
    held = await db.scalar(
        select(m.WorldSource.id)
        .where(
            m.WorldSource.tenant_id == conn.tenant_id,
            m.WorldSource.connection_id == conn.id,
            m.WorldSource.target != target,
            exists().where(m.WorldRef.source_id == m.WorldSource.id),
        )
        .limit(1)
    )
    return held is not None


async def _seen_by(
    db: AsyncSession, conn: m.McpConnection, login: Login
) -> dict[str, list[m.Department]]:
    departments = (
        await db.scalars(
            select(m.Department)
            .where(
                m.Department.tenant_id == conn.tenant_id,
                m.Department.kind == DEPARTMENT_KIND_STANDARD,
                m.Department.deleted_at.is_(None),
            )
            .order_by(m.Department.name, m.Department.id)
        )
    ).all()
    shown = await departments_shown(db, conn, login, [row.id for row in departments])
    return {area: [row for row in departments if row.id in ids] for area, ids in shown.items()}
