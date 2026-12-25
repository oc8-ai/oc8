"""What switching a system on would read and who could see it now: numbers, field
names and departments, never a record. Stores nothing."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.releases import areas_by_department, shares_name
from oc8.data_rights.touched import system_key
from oc8.models.core import DEPARTMENT_KIND_STANDARD
from oc8.world.fetch import Incomplete, LoginRefused, fetch_page
from oc8.world.problems import Problem
from oc8.world.sources import Login, SourceRefused, mapped, place_of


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


async def preview(db: AsyncSession, *, conn: m.McpConnection, login: Login) -> Preview:
    """Raises `SourceUnavailable` or `LoginRefused` for what stops every kind."""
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
        without_optional=[],
    )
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
            )
            count = page.total
        except Incomplete as exc:
            problem = exc.code
        except LoginRefused as exc:
            if exc.code != "kind_not_readable":
                raise
            problem = exc.code
        fields = decl.required_fields if entity in source.without_optional else decl.fields
        kinds.setdefault(declared.data_areas[entity], []).append(
            KindPreview(entity, decl.kind, fields, count, problem)
        )
    shared = await shares_name(db, conn)
    seen_by = {} if shared else await _released(db, conn)
    return Preview(
        [AreaPreview(area, kinds[area], seen_by.get(area, [])) for area in sorted(kinds)], shared
    )


async def _released(db: AsyncSession, conn: m.McpConnection) -> dict[str, list[m.Department]]:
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
    released = await areas_by_department(
        db,
        tenant_id=conn.tenant_id,
        department_ids=[department.id for department in departments],
        tool_key=conn.name,
    )
    found: dict[str, list[m.Department]] = {}
    for department in departments:
        for area in released.get((department.id, conn.name), ()):
            found.setdefault(area, []).append(department)
    return found
