"""A map drawn by hand, for the tests of who sees what of it."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.asker import Asker
from oc8.data_rights.touched import AREAS_KEY, system_key
from oc8.world.sight import WorldSight, world_sight
from oc8.world.sources import place_of
from tests.connections.helpers import enable_plugin_row
from tests.data_rights.rights import odoo
from tests.world.source import Bridge, Company

NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)
#: The areas of the entities the tests use.
ENTITIES = {
    "res.partner": ("company", "contacts"),
    "sale.order": ("order", "sales"),
    "account.move": ("invoice", "accounting"),
    "helpdesk.ticket": ("ticket", "support"),
}


def ago(**time: float) -> dt.datetime:
    return NOW - dt.timedelta(**time)


def ship(root: Path, system: str) -> None:
    """A capa on disk like the shipped one, for another system: with a login type of
    its own and the single area `all`."""
    shipped = Path(__file__).resolve().parents[3] / "capas" / "odoo_mcp"
    made = root / f"{system}_mcp"
    (made / "credential_types").mkdir(parents=True)
    login = "credential_types/{}_login.toml"
    # Without its connector, which is code.
    for name, to in (
        ("plugin.toml", "plugin.toml"),
        ("tool_pack.toml", "tool_pack.toml"),
        (login.format("odoo"), login.format(system)),
        ("credential.py", "credential.py"),
    ):
        text = (shipped / name).read_text().partition("[plugin.entry_points]")[0]
        text = text.replace("odoo_mcp", f"{system}_mcp").replace("odoo_login", f"{system}_login")
        text = text.replace('name = "odoo"', f'name = "{system}"')
        text = text.replace("integration:odoo", f"integration:{system}")
        for _, area in ENTITIES.values():
            text = text.replace(f'= "{area}"', '= "all"')
        text = text.replace('= "projects"', '= "all"')
        (made / to).write_text(text)


class Chart:
    """The shipped system "odoo" and any other, with records put in directly."""

    def __init__(self, acme: Company, bridge: Bridge) -> None:
        self.acme, self.bridge = acme, bridge
        self.sources: dict[str, uuid.UUID] = {}
        self.keys: dict[str, str] = {}
        self.names: dict[uuid.UUID, str] = {}
        self.connections: dict[str, uuid.UUID] = {}
        #: The organisation's login of each capa.
        self.logins: dict[str, uuid.UUID] = {}
        #: The one area of a system, where it has only one.
        self.areas: dict[str, str] = {}
        self._last = 100
        bridge.searches = True

    async def on(self, system: str = "odoo", of: str = "", **fields: Any) -> uuid.UUID:
        """The system in the map, read with the organisation's login: "odoo" is the
        shipped one, "desk" and "shop" are like it with the single area `all`. `of`:
        another connection of that one's capa, under the name `system`."""
        acme, capa = self.acme, of or system
        conn = acme.conn
        if system != "odoo":
            await enable_plugin_row(acme.app_session, acme.tenant, f"{capa}_mcp")
            conn = odoo(acme.tenant, f"{capa}_mcp")
            conn.name, conn.connected = system, True
            await acme.system(conn)
        if (login := self.logins.get(capa)) is None:
            login = acme.login
            if capa != "odoo":
                login = await acme.credential()
                await acme.change(m.Credential, login, credential_type=f"{capa}_login")
            self.logins[capa] = login
        async with acme.app_session(acme.tenant) as db:
            conn = await db.get_one(m.McpConnection, conn.id)
            place = place_of(conn, await db.get_one(m.Credential, login))
            stored = {"system_key": system_key(conn), "target": place, "state": "live", **fields}
            source = m.WorldSource(tenant_id=acme.tenant, connection_id=conn.id, **stored)
            db.add(source)
            await db.flush()
            self.sources[system], self.keys[system] = source.id, source.system_key
            self.connections[system] = conn.id
            self.areas[system] = "" if capa == "odoo" else "all"
            return source.id

    async def add(self, *rows: Any) -> None:
        async with self.acme.app_session(self.acme.tenant) as db:
            db.add_all(rows)

    async def ref(
        self, name: str, entity: str = "res.partner", *, system: str = "odoo", **fields: Any
    ) -> uuid.UUID:
        kind, area = ENTITIES[entity]
        self._last += 1
        row = m.WorldRef(
            **{
                "id": uuid.uuid4(),
                "tenant_id": self.acme.tenant,
                "source_id": self.sources[system],
                "entity": entity,
                "record_id": str(self._last),
                "kind": kind,
                "entry": f"{self.keys[system]}:{self.areas[system] or area}",
                "name": name,
                "changed_there": ago(days=1),
                **fields,
            }
        )
        await self.add(row)
        self.names[row.id] = name
        return row.id

    async def link(self, a: uuid.UUID, b: uuid.UUID, kind: str = "belongs_to") -> None:
        async with self.acme.app_session(self.acme.tenant) as db:
            to = await db.get_one(m.WorldRef, b)
            db.add(
                m.WorldLink(
                    tenant_id=self.acme.tenant,
                    from_ref_id=a,
                    kind=kind,
                    to_entity=to.entity,
                    to_record_id=to.record_id,
                    to_ref_id=b,
                )
            )

    async def join(
        self, a: uuid.UUID, b: uuid.UUID, certainty: str = "sure", rule: str = "vat"
    ) -> None:
        a, b = sorted((a, b))
        await self.add(
            m.WorldJoin(
                tenant_id=self.acme.tenant, ref_a_id=a, ref_b_id=b, rule=rule, certainty=certainty
            )
        )

    async def key(self, ref: uuid.UUID, rule: str, value: str) -> None:
        await self.add(m.WorldKey(tenant_id=self.acme.tenant, ref_id=ref, rule=rule, value=value))

    async def event(
        self,
        ref: uuid.UUID,
        what: str,
        at: dt.datetime | None = None,
        *,
        read: Collection[str] = (),
        origin: str = "",
        **fields: Any,
    ) -> None:
        """`read`: the entries its run had read."""
        by_agent = what.startswith("agent_") or "agent_id" in fields.get("params", {})
        async with self.acme.app_session(self.acme.tenant) as db:
            source = (await db.get_one(m.WorldRef, ref)).source_id
        spelled = f"{source}:touch" if by_agent else f"source:{source}"
        await self.add(
            m.WorldEvent(
                tenant_id=self.acme.tenant,
                ref_id=ref,
                what=what,
                happened_at=at or ago(hours=1),
                data_rights={AREAS_KEY: sorted(read)} if read else None,
                origin=f"{spelled}:{origin or uuid.uuid4()}",
                **fields,
            )
        )

    def entry(self, area: str, system: str = "odoo") -> str:
        return f"{self.keys[system]}:{area}"

    async def person(self, name: str, *areas: str, desk: bool = False) -> uuid.UUID:
        """Somebody in a team of their own that has these areas."""
        team = await self.acme.team(f"Team of {name}")
        await self.acme.release(team, "odoo", areas)
        if desk:
            await self.acme.release(team, "desk", {"all"})
        return await self.acme.person(f"{name}@acme.test", team)

    async def opens(self, *refs: uuid.UUID) -> None:
        """What the system shows to a person's own login: these and no others."""
        async with self.acme.app_session(self.acme.tenant) as db:
            rows = [await db.get_one(m.WorldRef, ref) for ref in refs]
        self.bridge.records = {entity: [] for entity in ENTITIES}
        for row in rows:
            self.bridge.records[row.entity].append(
                {
                    "id": int(row.record_id),
                    "write_date": NOW.isoformat(),
                    "partner_share": True,
                    "employee": False,
                    "type": "contact",
                    "move_type": "out_invoice",
                }
            )

    @asynccontextmanager
    async def asks(
        self, who: Asker | uuid.UUID, agent: m.Agent | None = None, *, own_login: bool = True
    ) -> AsyncIterator[tuple[AsyncSession, WorldSight]]:
        asker = who if isinstance(who, Asker) else Asker("person", who)
        async with self.acme.app_session(self.acme.tenant) as db:
            yield db, await world_sight(db, asker=asker, agent=agent, own_login=own_login)
