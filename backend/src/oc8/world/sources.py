"""The systems taken into the map: which login they are read with, and from
which place.

The rows of a source are of one place (`place_of`) under one name, as the rights
to them are: whatever changes either empties the source in the same transaction,
and it fills again. The paths that change a connection come through
`data_rights.systems`, those that change or remove a login call here. A pass
starts with `follow` all the same, and `fetch.fetch_page` compares the place
around every request: nothing depends on every path having been found.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import ColumnElement, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.capas.discovery import resolve_tool_pack_connection
from oc8.connections.tool_connection import RETIRED_KEY
from oc8.data_rights.releases import lock_systems, system_of
from oc8.data_rights.systems import is_shipped, member_of
from oc8.data_rights.touched import system_key
from oc8.directory import source as directory
from oc8.world.joins import hold, remove
from oc8.world.own import gone as own_gone
from oc8.world.problems import Problem, WorldProblem

if TYPE_CHECKING:
    from oc8.auth import Principal
    from oc8.capas.manifest import ToolPackConnection
    from oc8.world.contract import WorldDecl

Login = m.Credential | m.OAuthConnection

#: What editing the login can solve.
_LOGIN_PROBLEMS: Final = frozenset({"kind_not_readable", "login_incomplete", "login_refused"})


class SourceRefused(WorldProblem):
    """What an administrator asked for cannot be done."""


# ------------------------------------------------------------------ what it is


def mapped(conn: m.McpConnection) -> tuple[ToolPackConnection, WorldDecl] | None:
    """What a shipped capa declares of its records. Only from its manifest on
    disk: a custom capa's or a stored one could name any field."""
    config = conn.config if isinstance(conn.config, dict) else {}
    if not is_shipped(conn):
        return None
    declared = resolve_tool_pack_connection(
        str(config.get("_plugin_name") or ""), str(config.get("_connection_key") or "")
    )
    if declared is None or declared.world is None:
        return None
    return declared, declared.world


def place_of(conn: m.McpConnection, login: Login) -> str:
    """Which records an id means: a hash of the system, the address the
    connection has of its own and where the login leads. Any login has one. Not
    how the bridge is started: an update of the capa changes that, and the records
    stay where they are. Another spelling of an address may count as another
    place, which costs a new fill and what people decided about the records."""
    if isinstance(login, m.OAuthConnection):
        # Two accounts at one provider need not see the same records.
        directory = (login.azure_tenant_id or "").strip().lower()
        leads: list[Any] = ["oauth", login.provider, directory, login.account_label]
    else:
        values: Mapping[str, Any] = login.field_values or {}
        found = mapped(conn)
        # Without a declaration nobody can say which fields are the address.
        names = found[1].place if found is not None else sorted(values)
        leads = ["credential", [[name, _address(values.get(name))] for name in names]]
    text = json.dumps([system_of(conn), _address(conn.server_url), leads], default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def leads_to(conn: m.McpConnection, login: Login, source: m.WorldSource) -> bool:
    """Whether the login leads to where the records of the source are from."""
    return (system_key(conn), place_of(conn, login)) == (source.system_key, source.target)


def _address(value: Any) -> Any:
    """An address as every spelling of it reads; anything else as it is."""
    if not isinstance(value, str) or "://" not in value:
        return value or None
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return value
    user, at, host = parts.netloc.rpartition("@")
    return urlunsplit(
        parts._replace(netloc=f"{user}{at}{host.lower()}", path=parts.path.rstrip("/"))
    )


# ----------------------------------------------------- the organisation's rows
#
# A foreign key does not ask whose row it names, so each is read through the
# organisation's session before its id is written.


async def connection_of(
    db: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> m.McpConnection:
    conn = await db.scalar(
        select(m.McpConnection)
        .where(m.McpConnection.id == connection_id, m.McpConnection.tenant_id == tenant_id)
        .execution_options(populate_existing=True)
    )
    # A retired row only waits for the last run that names it.
    if conn is None or RETIRED_KEY in (conn.config or {}):
        raise SourceRefused("unknown_connection")
    return conn


async def organisation_login(
    db: AsyncSession,
    conn: m.McpConnection,
    *,
    credential_id: uuid.UUID | None,
    oauth_connection_id: uuid.UUID | None,
    hold: bool = False,
) -> Login:
    """The login an administrator chose for `conn`. Nobody's own: everything it
    reads is shown by the organisation's rights. `hold`: until the transaction
    ends, so that its address cannot change before the source is stored."""
    from oc8.connections.integrations import integration_of_row

    login = await _login(db, conn.tenant_id, credential_id, oauth_connection_id, hold=hold)
    if login is None:
        raise SourceRefused("unknown_login")
    if login.owner_member_id is not None:
        raise SourceRefused("personal_login")
    integration = integration_of_row(conn)
    if mapped(conn) is None or integration is None:
        raise SourceRefused("no_map")
    if not fits(login, provider=integration.provider, credential_type=integration.credential_type):
        raise SourceRefused("wrong_login")
    return login


def fits(login: Login, *, provider: str | None, credential_type: str | None) -> bool:
    if isinstance(login, m.OAuthConnection):
        return login.provider == provider
    return login.credential_type == credential_type


async def login_of(db: AsyncSession, source: m.WorldSource) -> Login | None:
    """The organisation's login the source is read with, as stored now. None:
    it was removed."""
    login = await _login(db, source.tenant_id, source.credential_id, source.oauth_connection_id)
    return login if login is not None and login.owner_member_id is None else None


async def stored_login(db: AsyncSession, tenant_id: uuid.UUID, login: Login) -> Login | None:
    """`login` read again, into the same object. None: it is gone."""
    if isinstance(login, m.Credential):
        return await _login(db, tenant_id, login.id, None)
    return await _login(db, tenant_id, None, login.id)


async def _login(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    credential_id: uuid.UUID | None,
    oauth_connection_id: uuid.UUID | None,
    *,
    hold: bool = False,
) -> Login | None:
    found: Login | None = None
    if credential_id is not None:
        credential = select(m.Credential).where(
            m.Credential.id == credential_id, m.Credential.tenant_id == tenant_id
        )
        credential = credential.execution_options(populate_existing=True)
        found = await db.scalar(credential.with_for_update(read=True) if hold else credential)
    elif oauth_connection_id is not None:
        signed_in = select(m.OAuthConnection).where(
            m.OAuthConnection.id == oauth_connection_id, m.OAuthConnection.tenant_id == tenant_id
        )
        signed_in = signed_in.execution_options(populate_existing=True)
        found = await db.scalar(signed_in.with_for_update(read=True) if hold else signed_in)
    return found


async def source_of(db: AsyncSession, tenant_id: uuid.UUID, source_id: uuid.UUID) -> m.WorldSource:
    """The source, locked, and the organisation's map with it (`joins.hold`): a pass
    that writes to it is through, or waits."""
    found = await _held(db, m.WorldSource.id == source_id, tenant_id)
    if not found:
        raise SourceRefused("unknown_source")
    return found[0]


async def source_connection(
    db: AsyncSession, tenant_id: uuid.UUID, source_id: uuid.UUID
) -> m.McpConnection:
    connection_id = await db.scalar(
        select(m.WorldSource.connection_id).where(
            m.WorldSource.id == source_id, m.WorldSource.tenant_id == tenant_id
        )
    )
    if connection_id is None:
        raise SourceRefused("unknown_source")
    return await connection_of(db, tenant_id, connection_id)


async def _held(
    db: AsyncSession, which: ColumnElement[bool], tenant_id: uuid.UUID
) -> list[m.WorldSource]:
    # The sessions do not flush by themselves, and a row read again would lose
    # what the caller has changed on it.
    await db.flush()
    here = select(m.WorldSource.id).where(which, m.WorldSource.tenant_id == tenant_id)
    if await db.scalar(here.limit(1)) is None:
        return []
    # What it holds in one source is joined to records of others. Always first,
    # also where one source follows another.
    await hold(db, tenant_id)
    rows = await db.scalars(
        select(m.WorldSource)
        .where(which, m.WorldSource.tenant_id == tenant_id)
        .order_by(m.WorldSource.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(rows)


def never_read(cursor: m.WorldCursor) -> bool:
    """A kind the login does not open, as when its app is not installed: it ends
    nothing but itself."""
    return cursor.last_ok_at is None and refused(cursor)


def refused(cursor: m.WorldCursor) -> bool:
    return bool((cursor.token or {}).get("refused"))


# ------------------------------------------------------------------- switching


async def switch_on(
    db: AsyncSession, *, principal: Principal, conn: m.McpConnection, login: Login
) -> m.WorldSource:
    # The name may not change hands meanwhile: the rights hang on it.
    await lock_systems(db, conn.tenant_id, {conn.name})
    conn = await connection_of(db, conn.tenant_id, conn.id)
    if await _held(db, m.WorldSource.connection_id == conn.id, conn.tenant_id):
        raise SourceRefused("already_on")
    source = m.WorldSource(
        tenant_id=conn.tenant_id,
        connection_id=conn.id,
        system_key=system_key(conn),
        target=place_of(conn, login),
        state="filling",
        without_optional={},
        switched_on_by=await member_of(db, principal),
    )
    _use(source, login)
    db.add(source)
    await db.flush()
    await _record(db, source, "world.source_on", principal)
    return source


async def pause(db: AsyncSession, source: m.WorldSource, *, principal: Principal) -> None:
    source.state = "paused"
    await _record(db, source, "world.source_paused", principal)


async def go_on(db: AsyncSession, source: m.WorldSource, *, principal: Principal) -> None:
    """Also after a problem: an administrator says it is solved."""
    if await login_of(db, source) is None:
        raise SourceRefused("login_missing")
    if source.problem == "many_gone":
        await _list_again(db, source, may_remove=False)
    source.state, source.problem = "filling", None
    await _due_now(db, source)
    await _record(db, source, "world.source_resumed", principal)


async def confirm_gone(db: AsyncSession, source: m.WorldSource, *, principal: Principal) -> None:
    """An administrator says that the many missing records were deleted. Of
    those, what the next listing misses as well is removed. `source`: held."""
    if source.problem != "many_gone":
        raise SourceRefused("already_answered")
    await _list_again(db, source, may_remove=True)
    source.problem = None
    if source.state != "paused":
        source.state = "filling"
    await _due_now(db, source)
    await _record(db, source, "world.source_gone_confirmed", principal)


async def _list_again(db: AsyncSession, source: m.WorldSource, *, may_remove: bool) -> None:
    """The kinds with missing records are listed again at once (`world.sync`):
    to remove them if they still are, or to remove nothing."""
    cursors = await db.scalars(
        select(m.WorldCursor)
        .where(m.WorldCursor.source_id == source.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for cursor in cursors:
        token = dict(cursor.token or {})
        gone = token.pop("gone", None)
        if gone is None:
            continue
        token |= {"gone": {**gone, "sure": True}} if may_remove else {"keep": True}
        cursor.token = {**token, "list": None}
    await db.flush()


async def _due_now(db: AsyncSession, source: m.WorldSource) -> None:
    """Whatever the last pass put off. A pass that runs now ends: its claim is
    this time (`world.sync`)."""
    await db.execute(
        update(m.WorldCursor)
        .where(m.WorldCursor.source_id == source.id)
        .values(next_at=None, failures=0)
        .execution_options(synchronize_session="fetch")
    )


async def stop(db: AsyncSession, source: m.WorldSource, problem: Problem) -> None:
    """A pass found out that it is of no use to go on. The rows stay. `source`:
    held. One that somebody paused stays that."""
    if source.state in ("filling", "live"):
        source.stopped_from, source.state = source.state, "failed"
    source.problem = problem
    await _record(db, source, "world.source_stopped", None)


async def change_login(
    db: AsyncSession,
    source: m.WorldSource,
    *,
    principal: Principal,
    login: Login,
) -> None:
    """The rows stay when the login leads to the same place. `source`: held."""
    # Read now: until the source was held, the connection could still move.
    conn = await connection_of(db, source.tenant_id, source.connection_id)
    place = place_of(conn, login)
    if place != source.target:
        await _empty(db, source)
    _use(source, login)
    source.target = place
    # Another login may see the fields the last one did not.
    source.without_optional = {}
    source.problem = None
    if source.state != "paused":
        source.state = "filling"
    await _due_now(db, source)
    await _record(db, source, "world.source_login_changed", principal)


async def switch_off(db: AsyncSession, source: m.WorldSource, *, principal: Principal) -> None:
    await _record(db, source, "world.source_off", principal)
    await remove(db, source)
    await db.delete(source)
    await db.flush()


async def connection_removed(
    db: AsyncSession, conn: m.McpConnection, *, principal: Principal | None = None
) -> None:
    """Before a connection is deleted or retired: its source goes too, and the
    audit says so."""
    # The connection first, as a rename locks them.
    await db.flush()
    await db.execute(
        select(m.McpConnection.id).where(m.McpConnection.id == conn.id).with_for_update()
    )
    for source in await _held(db, m.WorldSource.connection_id == conn.id, conn.tenant_id):
        await _record(db, source, "world.source_removed", principal)
        await remove(db, source)
        await db.delete(source)
    await db.flush()


def _use(source: m.WorldSource, login: Login) -> None:
    source.credential_id = login.id if isinstance(login, m.Credential) else None
    source.oauth_connection_id = login.id if isinstance(login, m.OAuthConnection) else None


# --------------------------------------------------------------- what empties it


async def follow(
    db: AsyncSession,
    conn: m.McpConnection,
    *,
    principal: Principal | None = None,
    renamed: bool = False,
) -> bool:
    """Empty the connection's source if it has another name or leads elsewhere
    than its rows come from; it fills again. Returns whether it did."""
    if conn.id is None:
        return False
    emptied = False
    for source in await _held(db, m.WorldSource.connection_id == conn.id, conn.tenant_id):
        login = await login_of(db, source)
        key = system_key(conn)
        place = place_of(conn, login) if login is not None else source.target
        if not renamed and (key, place) == (source.system_key, source.target):
            continue
        await _empty(db, source)
        source.system_key, source.target = key, place
        if mapped(conn) is None:
            source.state, source.problem = "failed", "no_map"
        elif login is not None:
            source.problem = None
            if source.state != "paused":
                source.state = "filling"
        await _record(db, source, "world.source_emptied", principal)
        emptied = True
    return emptied


async def login_edited(db: AsyncSession, login: Login) -> None:
    """After a login's values changed: its address may be among them, and it may
    see other fields now. A source that stopped because of it goes on where it
    was; what is still wrong, the next page says."""
    await own_gone.login_edited(db, login)
    await directory.login_edited(db, login)
    for source in await _held(db, _uses(login), login.tenant_id):
        source.without_optional = {}
        if await follow(db, await db.get_one(m.McpConnection, source.connection_id)):
            continue
        # It may open a kind that was closed, or the way to the system.
        await _due_now(db, source)
        if source.state == "failed" and source.problem in _LOGIN_PROBLEMS:
            source.state, source.problem = source.stopped_from or "filling", None
            await _record(db, source, "world.source_resumed", None)


async def login_removed(db: AsyncSession, login: Login) -> None:
    """Before a login is deleted: nothing can say any more whether the rows are
    still true. The source stays, for another login."""
    # The login first, as an edit of it does.
    await db.flush()
    kind = type(login)
    await db.execute(select(kind.id).where(kind.id == login.id).with_for_update())
    await own_gone.forget_login(db, login)
    await directory.login_removed(db, login)
    for source in await _held(db, _uses(login), login.tenant_id):
        await _empty(db, source)
        source.credential_id = source.oauth_connection_id = None
        source.state, source.problem = "failed", "login_missing"
        await _record(db, source, "world.source_emptied", None)


def _uses(login: Login) -> ColumnElement[bool]:
    if isinstance(login, m.Credential):
        return m.WorldSource.credential_id == login.id
    return m.WorldSource.oauth_connection_id == login.id


async def _empty(db: AsyncSession, source: m.WorldSource) -> None:
    await remove(db, source)
    await db.execute(delete(m.WorldCursor).where(m.WorldCursor.source_id == source.id))
    source.without_optional = {}
    # What it was then, it was with the rows that are gone.
    source.stopped_from = None


async def _record(
    db: AsyncSession, source: m.WorldSource, action: str, principal: Principal | None
) -> None:
    """`principal` None: it followed from a change of the connection or login."""
    await db.flush()
    login = source.credential_id or source.oauth_connection_id
    await append_event(
        db,
        tenant_id=source.tenant_id,
        actor_type="system" if principal is None else "operator",
        actor_id=await member_of(db, principal) if principal is not None else None,
        category="world",
        action=action,
        resource={
            "source_id": str(source.id),
            "connection_id": str(source.connection_id),
            "login_id": str(login) if login is not None else None,
            "state": source.state,
            "problem": source.problem,
        },
        principal=principal,
    )
