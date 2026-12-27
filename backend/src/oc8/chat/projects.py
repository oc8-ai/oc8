"""Pinned context on a chat or a project, and the member's chat projects
(oc8 Chat spec §5.2, §5.5).

A pin is the member's explicit release, so only what the member can see may be
pinned, and every pin is re-checked for whoever looks at it later. Both go
through the context registry's one door (`resolve_ref`).

`ChatProject.owner_member_id` and `ChatSession.project_id` are soft references
(no foreign keys): ownership is checked here on every read, deleting a project
detaches its chats in the same transaction, and an offboarded member's projects
are removed with the rest of what they owned (`delete_member_projects`)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.chat.context.base import Viewer
from oc8.chat.context.registry import resolve_ref
from oc8.chat.context.things import THING, Things, look_up


@dataclass(frozen=True)
class PinView:
    """One stored pin as one viewer sees it. An unavailable pin keeps the label
    stored when it was pinned (the UI shows "Source not available")."""

    kind: str
    id: str
    label: str
    available: bool
    #: A thing that could not be looked up just now, and may be there all the same.
    not_read: bool = False


class PinRefused(Exception):
    """Some refs are not the member's to pin. `refused` names each by the kind
    and id the client sent -- never a label -- and a ref that does not exist
    reads exactly like one the member may not see."""

    def __init__(self, refused: list[dict[str, str]], *, not_read: bool = False) -> None:
        super().__init__("some references are not available to you")
        self.refused = refused
        #: A system did not answer: a thing may be theirs to pin all the same.
        self.not_read = not_read


def _kind_and_id(ref: Mapping[str, Any]) -> tuple[str, str]:
    return str(ref.get("kind") or ""), str(ref.get("id") or "")


async def pinned_refs_for_viewer(
    db: AsyncSession,
    *,
    viewer: Viewer,
    refs: Sequence[Mapping[str, Any]],
    things: Things | None = None,
) -> list[PinView]:
    """`things`: those among `refs`, when the caller looked them up with others."""
    out: list[PinView] = []
    # All in one question, as systems may be asked for it.
    if things is None:
        things = await look_up(db, viewer, [_kind_and_id(ref) for ref in refs])
    for ref in refs:
        kind, ref_id = _kind_and_id(ref)
        if kind == THING:
            name = things.name(ref_id)
            there = name is not None
            not_read = not there and things.not_read
            out.append(PinView(kind, ref_id, name or "", available=there, not_read=not_read))
            continue
        resolved = await resolve_ref(db, viewer=viewer, kind=kind, ref_id=ref_id)
        out.append(
            PinView(
                kind=kind,
                id=resolved[0].id if resolved else ref_id,
                label=resolved[0].label if resolved else str(ref.get("label") or ""),
                available=resolved is not None,
            )
        )
    return out


async def authorise_pins(
    db: AsyncSession,
    *,
    viewer: Viewer,
    refs: Sequence[Mapping[str, Any]],
    already: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, str]]:
    """The refs to store: canonical id and the row's own label, each kept once.
    A ref already in `already` (the chat's or project's stored pins, matched by
    kind and canonical id) is kept as stored without a fresh check: removing
    one pin must never fail because another has since become unavailable, and
    every stored pin is re-checked whenever it is read. Raises `PinRefused`
    when any NEW ref is not the viewer's to see."""
    previous: dict[tuple[str, str], dict[str, str]] = {}
    for ref in already:
        if isinstance(ref, Mapping):
            kind, ref_id = _kind_and_id(ref)
            previous.setdefault(
                (kind, ref_id), {"kind": kind, "id": ref_id, "label": str(ref.get("label") or "")}
            )
    stored: list[dict[str, str]] = []
    kept: set[tuple[str, str]] = set()
    refused: list[dict[str, str]] = []
    new = [named for ref in refs if (named := _kind_and_id(ref)) not in previous]
    things = await look_up(db, viewer, new)
    not_read = False
    for ref in refs:
        kind, ref_id = _kind_and_id(ref)
        known = previous.get((kind, ref_id))
        if known is not None:
            if (kind, ref_id) not in kept:
                kept.add((kind, ref_id))
                stored.append(dict(known))
            continue
        if kind == THING:
            if things.name(ref_id) is None:
                refused.append({"kind": kind, "id": ref_id})
                not_read = not_read or things.not_read
                continue
            # Without its name: that is looked up whenever somebody looks at the pin.
            id_, label = str(uuid.UUID(ref_id)), ""
        else:
            resolved = await resolve_ref(db, viewer=viewer, kind=kind, ref_id=ref_id)
            if resolved is None:
                refused.append({"kind": kind, "id": ref_id})
                continue
            id_, label = resolved[0].id, resolved[0].label
        if (kind, id_) in kept:
            continue
        kept.add((kind, id_))
        stored.append({"kind": kind, "id": id_, "label": label})
    if refused:
        raise PinRefused(refused, not_read=not_read)
    return stored


async def owned_project(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID, project_id: uuid.UUID
) -> m.ChatProject | None:
    """The project, when it is this member's in this tenant; None otherwise --
    missing and someone else's read the same."""
    return (
        await db.execute(
            select(m.ChatProject).where(
                m.ChatProject.id == project_id,
                m.ChatProject.tenant_id == tenant_id,
                m.ChatProject.owner_member_id == member_id,
            )
        )
    ).scalar_one_or_none()


async def list_projects(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> list[m.ChatProject]:
    rows = await db.execute(
        select(m.ChatProject)
        .where(m.ChatProject.tenant_id == tenant_id, m.ChatProject.owner_member_id == member_id)
        .order_by(m.ChatProject.name, m.ChatProject.id)
    )
    return list(rows.scalars())


async def delete_project(db: AsyncSession, *, project: m.ChatProject) -> None:
    """Delete `project` and detach its chats, in the caller's transaction."""
    await db.execute(
        update(m.ChatSession)
        .where(
            m.ChatSession.tenant_id == project.tenant_id,
            m.ChatSession.project_id == project.id,
        )
        .values(project_id=None)
    )
    await db.delete(project)
    await db.flush()


async def delete_member_projects(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> None:
    """Remove every project `member_id` owns and detach the chats filed in
    them. Part of offboarding (`copilot.profile.offboard_member`)."""
    owned = select(m.ChatProject.id).where(
        m.ChatProject.tenant_id == tenant_id, m.ChatProject.owner_member_id == member_id
    )
    await db.execute(
        update(m.ChatSession)
        .where(m.ChatSession.tenant_id == tenant_id, m.ChatSession.project_id.in_(owned))
        .values(project_id=None)
    )
    await db.execute(
        delete(m.ChatProject).where(
            m.ChatProject.tenant_id == tenant_id, m.ChatProject.owner_member_id == member_id
        )
    )
    await db.flush()
