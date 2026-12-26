"""A thing of the company overview as chat context (`oc8.world.given`).

Unlike any other pin its name is not kept, as it comes from a connected system, where the
rights to it may change: whoever looks at the pin is shown it by their own rights of that
moment, their own login asked live, and the run that answers looks it up for itself."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.authz.permissions import VIEW, WORLD, perm
from oc8.chat.context.base import ContextPage, Viewer
from oc8.chat.context.registry import register
from oc8.chat.context.sources import DEFAULT_CLASSIFICATION
from oc8.ids import uuid_or_none
from oc8.world.given import PIN as THING
from oc8.world.given import Named, named


@dataclass(frozen=True)
class Things:
    """The things among some pins, as one viewer may see them now."""

    found: Named = field(default_factory=Named)

    @property
    def not_read(self) -> bool:
        return self.found.not_read

    def name(self, ref_id: str) -> str | None:
        """None: it is not to be seen, or not to be read just now (`not_read`)."""
        id_ = uuid_or_none(ref_id)
        return self.found.names.get(id_) if id_ is not None else None


def _may_open(viewer: Viewer) -> bool:
    return perm(WORLD, VIEW) in viewer.authority.tenant_wide


async def look_up(db: AsyncSession, viewer: Viewer, refs: Iterable[tuple[str, str]]) -> Things:
    """`refs`: kind and id, of which other kinds are left out."""
    ids = {id_ for kind, ref_id in refs if kind == THING and (id_ := uuid_or_none(ref_id))}
    if not ids or viewer.member.deleted_at is not None or not _may_open(viewer):
        return Things()
    return Things(
        await named(db, tenant_id=viewer.member.tenant_id, member_id=viewer.member.id, ref_ids=ids)
    )


def thing_entry(ref: Mapping[str, Any], scope: str) -> dict[str, Any] | None:
    """A pinned thing in the manifest of a turn: which one, and nothing of it. None for one
    attached to a single message, which would keep its name."""
    id_ = uuid_or_none(ref.get("id"))
    if id_ is None or scope == "message":
        return None
    return {
        "ref_id": f"{THING}:{id_}",
        "kind": THING,
        "id": str(id_),
        "label": "",
        "readable": False,
        "size": None,
        "classification": DEFAULT_CLASSIFICATION,
        "scope": scope,
    }


class ThingResolver:
    """For whoever goes through the registry. Pins do not: all of a chat are looked up in
    one question (`look_up`)."""

    kind = THING
    readable = False

    def admits(self, viewer: Viewer) -> bool:
        return _may_open(viewer)

    async def load(self, db: AsyncSession, tenant_id: Any, ref_id: str) -> Any | None:
        return uuid.UUID(ref_id)

    async def authorize(self, db: AsyncSession, viewer: Viewer, obj: Any) -> bool:
        return (await look_up(db, viewer, [(THING, str(obj))])).name(str(obj)) is not None

    def ref_id(self, obj: Any) -> str:
        return str(obj)

    def label(self, obj: Any) -> str:
        return ""

    async def classification(self, db: AsyncSession, obj: Any) -> str:
        return DEFAULT_CLASSIFICATION

    async def summary(self, db: AsyncSession, obj: Any) -> str:
        return ""

    def deep_link(self, obj: Any) -> str | None:
        return f"/overview/{obj}"

    async def read(self, db: AsyncSession, obj: Any, page: int) -> ContextPage | None:
        return None

    async def search(self, db: AsyncSession, viewer: Viewer, query: str, limit: int) -> list[Any]:
        """Things are pinned from their page: the picker asks with every letter, which no
        system should be."""
        return []


register(ThingResolver())

__all__ = ["THING", "Things", "look_up", "thing_entry"]
