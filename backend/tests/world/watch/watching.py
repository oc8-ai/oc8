"""Members who watch a map drawn by hand."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, func, insert, select, update
from sqlalchemy.engine import Engine

from oc8 import models as m
from oc8.db.session import bind_member, bind_watch_matcher
from oc8.world.joins import Name
from oc8.world.watch.run import tick
from tests.world.chart import Chart, ago

#: A member's watch or a trigger, and the event.
Hits = set[tuple[uuid.UUID, uuid.UUID]]


@contextmanager
def statements() -> Iterator[list[str]]:
    seen: list[str] = []

    def note(_: Any, __: Any, statement: str, *___: Any) -> None:
        seen.append(statement)

    event.listen(Engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(Engine, "before_cursor_execute", note)


class Watching:
    def __init__(self, chart: Chart) -> None:
        self.chart, self.tenant = chart, chart.acme.tenant

    async def begin(self) -> Watching:
        self.anna = await self.member()
        await self.tick()
        return self

    async def tick(self) -> None:
        await tick(self.tenant)

    async def member(self) -> uuid.UUID:
        row = m.OrgMember(
            id=uuid.uuid4(),
            tenant_id=self.tenant,
            subject=uuid.uuid4().hex,
            subject_uuid=uuid.uuid4(),
        )
        await self.chart.add(row)
        return row.id

    async def name(self, ref_id: uuid.UUID) -> Name:
        async with self.chart.acme.app_session(self.tenant) as db:
            ref = await db.get_one(m.WorldRef, ref_id)
            source = await db.get_one(m.WorldSource, ref.source_id)
            return source.system_key, source.target, ref.entity, ref.record_id

    async def on(
        self,
        what: uuid.UUID | str,
        *events: str,
        member: uuid.UUID | None = None,
        nobodys: bool = False,
        by_agent: bool = False,
        **fields: Any,
    ) -> uuid.UUID:
        """A watch on a record, or on the list of a kind. `nobodys`: one that starts an
        agent, and whose creator is gone."""
        given: dict[str, Any] = {"events": list(events), "since": ago(days=2), **fields}
        if isinstance(what, str):
            given |= {"kind": "list", "list_kind": what}
        else:
            parts = ("system_key", "target", "entity", "record_id")
            given |= {"kind": "thing", **dict(zip(parts, await self.name(what), strict=True))}
        member = member or self.anna
        async with self.chart.acme.app_session(self.tenant) as db:
            if by_agent:
                columns = {"enabled": True} | {
                    name: given.pop(name) for name in ("enabled", "ends_at") if name in given
                }
                row: Any = m.Trigger(
                    id=uuid.uuid4(),
                    tenant_id=self.tenant,
                    agent_id=uuid.uuid4(),
                    kind="event",
                    task_text="Look at it",
                    event_source="core",
                    event_type="world.changed",
                    event_config={**given, "since": given["since"].isoformat()},
                    created_by_member_id=None if nobodys else member,
                    **columns,
                )
            else:
                await bind_member(db, member)
                row = m.WorldWatch(
                    id=uuid.uuid4(), tenant_id=self.tenant, member_id=member, **given
                )
            db.add(row)
        return row.id

    async def happens(self, ref: uuid.UUID, what: str, **fields: Any) -> uuid.UUID:
        origin = fields.pop("origin", str(uuid.uuid4()))
        await self.chart.event(ref, what, origin=origin, **fields)
        event = m.WorldEvent
        async with self.chart.acme.app_session(self.tenant) as db:
            query = select(event.id).where(event.ref_id == ref, event.origin.endswith(origin))
            return (await db.scalars(query)).one()

    async def hits(self) -> Hits:
        hit = m.WorldWatchHit
        async with self.chart.acme.app_session(self.tenant) as db:
            await bind_watch_matcher(db)
            of = func.coalesce(hit.watch_id, hit.trigger_id)
            rows = [(a, b) for a, b in (await db.execute(select(of, hit.event_id))).tuples()]
        assert len(rows) == len(set(rows))
        return set(rows)

    async def told(self) -> Hits:
        """What the next look adds."""
        before = await self.hits()
        await self.tick()
        return await self.hits() - before

    async def change(self, ref: uuid.UUID, **fields: Any) -> None:
        async with self.chart.acme.app_session(self.tenant) as db:
            await db.execute(update(m.WorldRef).where(m.WorldRef.id == ref).values(**fields))

    async def events(self, refs: Collection[uuid.UUID], what: str, **fields: Any) -> None:
        """One for each, in one statement."""
        rows = [
            {
                "id": uuid.uuid4(),
                "tenant_id": self.tenant,
                "ref_id": ref,
                "what": what,
                "happened_at": ago(hours=1),
                "origin": f"source:x:{uuid.uuid4()}",
                **fields,
            }
            for ref in refs
        ]
        async with self.chart.acme.app_session(self.tenant) as db:
            await db.execute(insert(m.WorldEvent), rows)
