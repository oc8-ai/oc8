"""A connected system without a network: the bridge's list tool over records
held here, in the shape the shipped capa's bridge answers."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.mcp_client import McpToolError
from oc8.credentials import service as credentials
from oc8.credentials.errors import CredentialCheckFailed
from oc8.world.fetch import NO_RECORD
from tests.conftest import AppSessionFactory
from tests.connections.helpers import enable_plugin_row
from tests.data_rights.rights import World, odoo

ADMIN = "admin@acme.test"
#: In every name and every error text of the system: it may be in no answer,
#: no log line and no column.
MARKER = "GEHEIM-4711"
PASSWORD = "read-only-key"


@dataclass(frozen=True)
class Call:
    tool: str
    arguments: dict[str, Any]
    env: dict[str, str]
    read: bool
    identity: mcp_pool.SessionIdentity


@dataclass
class Pace:
    """A system on the other side of the internet, as one was measured: a login's first
    call opens its session, and all others wait for that."""

    opens_s: float = 2.0
    call_s: float = 0.2
    at_once: int = 4
    #: Which call, from 0, takes how long instead.
    outliers: dict[int, float] = field(default_factory=dict)
    taken: int = 0
    #: How long it was waited for until now, by its own times alone: what is asked while
    #: something else is under way costs nothing more, what is asked after it does. The
    #: clock would count too what else this computer has to do.
    waited_s: float = 0.0
    is_open: bool = False
    _opening: asyncio.Lock = field(default_factory=asyncio.Lock)
    _calls: asyncio.Semaphore | None = None

    async def open(self) -> bool:
        """Whether it had to be opened."""
        async with self._opening:
            if self.is_open:
                return False
            until = self.waited_s + self.opens_s
            await asyncio.sleep(self.opens_s)
            self.waited_s = max(self.waited_s, until)
            self.is_open = True
            return True

    async def take(self) -> None:
        """One that is cut off takes the session with it, as in the pool."""
        takes_s = self.outliers.get(self.taken, self.call_s)
        self.taken += 1
        await self.open()
        self._calls = self._calls or asyncio.Semaphore(self.at_once)
        async with self._calls:
            until = self.waited_s + takes_s
            try:
                await asyncio.sleep(takes_s)
                self.waited_s = max(self.waited_s, until)
            except asyncio.CancelledError:
                self.is_open = False
                raise


@dataclass
class Bridge:
    """Stands in for `mcp_pool.call` and for the check of a login."""

    #: The records of each kind; a missing kind is one the login may not read.
    records: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: Fields this version of the system does not have.
    unknown_fields: set[str] = field(default_factory=set)
    #: Changes an answer before it is sent; what it returns is sent as it is.
    changes: Callable[[dict[str, Any]], Any] | None = None
    #: Raised instead of an answer.
    fails: BaseException | None = None
    #: Awaited before an answer.
    meanwhile: Callable[[], Awaitable[None]] | None = None
    #: What the check of the login says: None, or why it fails.
    login_problem: str | None = None
    calls: list[Call] = field(default_factory=list)
    checks: int = 0
    check_takes_s: float = 0
    #: Whether it filters, orders and finds only what the login may see, as a real
    #: one does. Off: every record in the order it is listed here.
    searches: bool = False
    #: Runs between finding a page and reading it: a system answers no page at once.
    race: Callable[[Call, list[dict[str, Any]]], None] | None = None
    #: Off: it answers at once, and its session is open.
    pace: Pace | None = None

    async def call(self, connection_id: uuid.UUID, **asked: Any) -> str:
        arguments = asked["arguments"]
        self.calls.append(
            Call(asked["tool"], arguments, asked["env"], asked["read"], asked["identity"])
        )
        if self.pace is not None:
            await self.pace.take()
        if self.meanwhile is not None:
            await self.meanwhile()
        if self.fails is not None:
            raise self.fails
        if self.login_problem is not None:
            raise McpToolError(f"{MARKER}: the login was refused", refused=True)
        kind = arguments["model"]
        if kind not in self.records:
            raise McpToolError(f"{MARKER}: '{kind}' is not open", refused=True)
        named = {*arguments["fields"], *(c[0] for c in arguments["domain"] if isinstance(c, list))}
        if missing := sorted(named & self.unknown_fields):
            raise McpToolError(f"{MARKER}: invalid field {missing}", refused=True)
        found = self.records[kind]
        if self.searches:
            found = [row for row in found if _found(row, arguments["domain"])]
            _sort(found, arguments["order"])
        page = found[arguments["offset"] :][: arguments["limit"]]
        if self.race is not None:
            self.race(self.calls[-1], page)
        answer: dict[str, Any] = {
            "records": [
                {"id": row["id"], **{f: row.get(f, False) for f in arguments["fields"]}}
                for row in page
            ],
            "total": len(found),
            "note": None,
            "skipped_fields": None,
        }
        sent = self.changes(answer) if self.changes is not None else answer
        return sent if isinstance(sent, str) else json.dumps(sent)

    async def warm(self, connection_id: uuid.UUID, **launch: Any) -> bool:
        return self.pace is not None and await self.pace.open()

    def asked(self, entity: str) -> list[list[Any]]:
        """The ids it was asked about, call by call, without what a list is filled up with."""
        calls = [call.arguments for call in self.calls if call.arguments["model"] == entity]
        tests = [[test for test in call["domain"] if test[:2] == ["id", "in"]] for call in calls]
        asked = [dict.fromkeys(found[0][2]) for found in tests if found]
        return [[id_ for id_ in ids if id_ != int(NO_RECORD)] for ids in asked]

    def sent(self) -> list[str]:
        """The calls there were, with the number of the ids in place of these."""
        return sorted(
            re.sub(r"\[[0-9, ]+\]", lambda ids: f"{ids[0].count(',') + 1} ids", one)
            for one in (json.dumps(call.arguments) for call in self.calls)
        )

    async def _validate(self, _: Any) -> None:
        """The login type's own validator."""
        self.checks += 1
        await asyncio.sleep(self.check_takes_s)
        if self.login_problem is not None:
            raise CredentialCheckFailed(MARKER, reason=self.login_problem or None)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Bridge:
        async def secret(*_: Any, **__: Any) -> str:
            return PASSWORD

        monkeypatch.setattr(mcp_pool, "call", self.call)
        monkeypatch.setattr(mcp_pool, "warm", self.warm)

        async def validator(*_: Any, **__: Any) -> Any:
            return self._validate

        monkeypatch.setattr(credentials, "_load_validator", validator)
        monkeypatch.setattr(credentials, "_guard_url_fields", lambda *_: None)
        monkeypatch.setattr(credentials, "resolve_secret", secret)
        monkeypatch.setattr(credentials, "store_secret", secret)
        monkeypatch.setattr("oc8.agent.mcp_env.resolve_secret", secret)
        return self


def _found(row: dict[str, Any], domain: list[Any]) -> bool:
    """Whether a filter of the system holds: joined by "and" where nothing else
    stands, operators before what they join. It compares times as it stores them,
    without a zone."""
    items = iter(domain)

    def holds(item: Any) -> bool:
        if item == "!":
            return not holds(next(items))
        if item in ("&", "|"):
            both = [holds(next(items)), holds(next(items))]
            return all(both) if item == "&" else any(both)
        field_, operator, to = item
        value = row.get(field_, False)
        if operator in ("in", "not in"):
            some = value if isinstance(value, list) else [value]
            return any(one in to for one in some) == (operator == "in")
        if isinstance(value, list):
            value = value[0]
        if operator in ("=", "!="):
            return ((value or False) == to) == (operator == "=")
        if value is False:
            return False
        if operator == "ilike":
            return str(to).lower() in str(value).lower()
        if isinstance(value, str) and "T" in value:
            value = dt.datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M:%S")
        return {"<": value < to, "<=": value <= to, ">": value > to, ">=": value >= to}[operator]

    met = True
    for item in items:
        met = holds(item) and met
    return met


def _sort(rows: list[dict[str, Any]], order: str) -> None:
    for part in reversed(order.split(",")):
        name, _, way = part.strip().partition(" ")
        rows.sort(key=lambda row: row[name], reverse=way == "desc")


def records(count: int, **fields: Any) -> list[dict[str, Any]]:
    return [{"id": n, "name": f"{MARKER} {n}", **fields} for n in range(1, count + 1)]


@dataclass
class Company(World):
    """An organisation with the shipped system connected and one login."""

    conn: m.McpConnection = field(init=False)
    login: uuid.UUID = field(init=False)
    admin: uuid.UUID = field(init=False)

    async def set_up(self) -> Company:
        self.admin = await self.person(ADMIN)
        await enable_plugin_row(self.app_session, self.tenant, "odoo_mcp")
        self.conn = odoo(self.tenant)
        self.conn.connected = True
        await self.system(self.conn)
        self.login = await self.credential()
        return self

    async def credential(self, *, owner: uuid.UUID | None = None, **values: str) -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            row = m.Credential(
                tenant_id=self.tenant,
                # The first is "Reader": a name is taken once.
                name="Reader" if not hasattr(self, "login") else f"Reader {uuid.uuid4().hex}",
                credential_type="odoo_login",
                field_values={
                    "url": "https://odoo.acme.test",
                    "database": "acme",
                    "username": "reader",
                    **values,
                },
                secret_refs={},
                owner_member_id=owner,
            )
            db.add(row)
            await db.flush()
            row.secret_refs = {"password": f"credential/{row.id}/password"}
            return row.id

    async def on(self, **fields: Any) -> uuid.UUID:
        """The system in the map, with one record and one cursor."""
        from oc8.data_rights.touched import system_key
        from oc8.world.sources import place_of

        async with self.app_session(self.tenant) as db:
            conn = await db.get_one(m.McpConnection, self.conn.id)
            login = await db.get_one(m.Credential, self.login)
            stored = {
                "system_key": system_key(conn),
                "target": place_of(conn, login),
                "credential_id": login.id,
                "state": "live",
                **fields,
            }
            source = m.WorldSource(tenant_id=self.tenant, connection_id=conn.id, **stored)
            db.add(source)
            await db.flush()
            await self.fill(source.id, db)
            return source.id

    async def fill(self, source_id: uuid.UUID, db: Any = None) -> None:
        if db is None:
            async with self.app_session(self.tenant) as own:
                return await self.fill(source_id, own)
        db.add(m.WorldCursor(tenant_id=self.tenant, source_id=source_id, entity="res.partner"))
        db.add(
            m.WorldRef(
                tenant_id=self.tenant,
                source_id=source_id,
                entity="res.partner",
                record_id="1",
                kind="company",
                entry="odoo_mcp/default:contacts",
                name="Solar21",
                changed_there=dt.datetime.now(dt.UTC),
            )
        )
        await db.flush()

    async def source(self, source_id: uuid.UUID) -> m.WorldSource | None:
        async with self.app_session(self.tenant) as db:
            return await db.get(m.WorldSource, source_id)

    async def rows(self) -> int:
        """How many records and cursors the map holds."""
        async with self.app_session(self.tenant) as db:
            refs = (await db.scalars(select(m.WorldRef.id))).all()
            return len(refs) + len((await db.scalars(select(m.WorldCursor.id))).all())


async def company(app_session: AppSessionFactory) -> Company:
    return await Company(app_session).set_up()
