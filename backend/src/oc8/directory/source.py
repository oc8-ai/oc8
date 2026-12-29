"""Where people are fetched from, how far that is, and what an administrator says to it.

`DirectorySource` is there once the first reading has begun, and goes with what was
fetched: when the directory is switched off, or the login is removed or leads to another
company. A reading that is under way finds its claim gone then (`directory.sync`), so all
of it is changed under `one_at_a_time`. Without a row a reading is due."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Final

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.auth.principal import Principal
from oc8.data_rights.systems import member_of
from oc8.directory.contract import RegisteredDirectory
from oc8.directory.hiding import hidden_keys, one_at_a_time
from oc8.directory.read import DIRECTORY_SETTING, switched_on
from oc8.directory.store import HAND, replace_fetched
from oc8.tenants.settings import change_settings, locked_organization

#: How an organisation's app signs in, with no person behind it.
_APP_GRANTS: Final = ("client_credentials", "client_certificate")


@dataclass(frozen=True)
class Status:
    state: str
    read_at: dt.datetime | None
    people: int
    #: Only of one that asks.
    found: int | None


@dataclass(frozen=True)
class Way:
    """What reads the directory, and with which login."""

    key: str
    registered: RegisteredDirectory
    login: m.OAuthConnection


NEVER: Final = Status("waiting", None, 0, None)


async def _registered(db: AsyncSession) -> tuple[str, RegisteredDirectory, str] | None:
    """The first of the capas switched on here, with the provider of the login its own
    setup makes."""
    from oc8.capas.contributions import directory_sources_for
    from oc8.capas.discovery import find_plugin
    from oc8.capas.loader import load_plugin
    from oc8.capas.manifest import ManifestError, parse_manifest

    names = await db.scalars(
        select(m.Capa.name)
        .join(m.CapaInstallation, m.CapaInstallation.capa_id == m.Capa.id)
        .where(m.CapaInstallation.status == "enabled")
        .order_by(m.Capa.name)
    )
    for name in names.all():
        plugin = find_plugin(name)
        if plugin is None or plugin.manifest is None or not load_plugin(plugin):
            continue
        sources = directory_sources_for(name)
        if not sources:
            continue
        try:
            setup = parse_manifest(plugin.manifest).setup
        except ManifestError:
            continue
        if setup is None or setup.oauth_provision is None:
            continue
        asked = {one.credential_type for one in setup.fields if one.credential_type}
        for key, found in sources.items():
            if found.credential_type in asked:
                return key, found, setup.oauth_provision.provider
    return None


async def is_registered(db: AsyncSession) -> bool:
    """Whether a capa that reads a directory is switched on here."""
    return await _registered(db) is not None


async def _has_login(db: AsyncSession, row: m.DirectorySource) -> bool:
    login = await db.get(m.OAuthConnection, row.login_id) if row.login_id else None
    return login is not None and login.status != "revoked"


async def way(db: AsyncSession, tenant_id: uuid.UUID) -> Way | None:
    """The login the people came with, or another of the same company, before any other."""
    registered = await _registered(db)
    if registered is None:
        return None
    key, directory, provider = registered
    login = m.OAuthConnection
    logins = await db.scalars(
        select(login)
        .where(
            login.tenant_id == tenant_id,
            login.provider == provider,
            login.owner_member_id.is_(None),
            login.grant_type.in_(_APP_GRANTS),
            login.status != "revoked",
        )
        .order_by(login.created_at, login.id)
    )
    found = list(logins)
    if not found:
        return None
    row = await state_of(db, tenant_id)
    place = row.place if row is not None else None
    # Of equal ones the first, which is the oldest.
    best = min(found, key=lambda one: (place_of(one) != place, one.status != "active"))
    return Way(key, directory, best)


def place_of(login: m.OAuthConnection) -> str:
    """The company a login leads to."""
    return (login.azure_tenant_id or "").strip().lower()


async def state_of(db: AsyncSession, tenant_id: uuid.UUID) -> m.DirectorySource | None:
    """As stored, whatever this session has seen of it before."""
    row = m.DirectorySource
    found: m.DirectorySource | None = await db.scalar(
        select(row).where(row.tenant_id == tenant_id).execution_options(populate_existing=True)
    )
    return found


async def fetched_people(db: AsyncSession, tenant_id: uuid.UUID) -> int:
    row = m.DirectoryPerson
    count = select(func.count()).where(row.tenant_id == tenant_id, row.source != HAND)
    return await db.scalar(count) or 0


async def status(db: AsyncSession, tenant_id: uuid.UUID, *, now: dt.datetime) -> Status | None:
    """None: there is no login that could read it. `not_enabled`: it was read, and the capa
    that did is switched off. What it read stays as it is."""
    row = await state_of(db, tenant_id)
    if await way(db, tenant_id) is None:
        if row is None or await is_registered(db) or not await _has_login(db, row):
            return None
        return Status("not_enabled", row.read_at, await fetched_people(db, tenant_id), None)
    if row is None or not await switched_on(db, tenant_id):
        return NEVER
    state = "reading" if is_claimed(row, now) else row.state
    return Status(
        state,
        row.read_at,
        await fetched_people(db, tenant_id),
        row.found if state == "asks" else None,
    )


def is_claimed(row: m.DirectorySource, now: dt.datetime) -> bool:
    return row.claimed_until is not None and row.claimed_until > now


# --------------------------------------------------------- what an administrator says


async def switch(db: AsyncSession, principal: Principal, *, on: bool) -> bool:
    """False: there is no such organisation. Off, nothing that was fetched is kept."""
    if not on:
        # Before the organisation, as a restore takes them (`backup.service`).
        await one_at_a_time(db, principal.tenant_id)
    organization = await locked_organization(db, principal.tenant_id)
    if organization is None:
        return False
    before = organization.settings.get(DIRECTORY_SETTING) is True
    if before is on:
        return True
    await change_settings(db, principal.tenant_id, {DIRECTORY_SETTING: on})
    if not on:
        await forget(db, principal.tenant_id)
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=await member_of(db, principal),
        category="admin",
        action="organization.settings.updated",
        resource={
            "organization_id": str(organization.id),
            "by": principal.subject,
            "before": {DIRECTORY_SETTING: before},
            "after": {DIRECTORY_SETTING: on},
        },
        principal=principal,
    )
    return True


async def ask_to_read(db: AsyncSession, tenant_id: uuid.UUID, *, now: dt.datetime) -> bool:
    """False: the directory is off, or nothing could read it. The one that is under way
    does as well."""
    if not await switched_on(db, tenant_id) or await way(db, tenant_id) is None:
        return False
    await one_at_a_time(db, tenant_id)
    row = await state_of(db, tenant_id)
    if row is not None and not is_claimed(row, now):
        row.accepted = None
        _due(row)
        await db.flush()
    return True


async def accept(db: AsyncSession, principal: Principal, *, found: int, now: dt.datetime) -> bool:
    """Take over the next reading if it has at least `found` people, which is what the last
    one had. False: nothing is asked, or something else is."""
    tenant_id = principal.tenant_id
    if not await switched_on(db, tenant_id) or await way(db, tenant_id) is None:
        return False
    await one_at_a_time(db, tenant_id)
    row = await state_of(db, tenant_id)
    if row is None or row.state != "asks" or is_claimed(row, now):
        return False
    if found < 1 or found != row.found:
        return False
    row.accepted = found
    _due(row)
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type="operator",
        actor_id=await member_of(db, principal),
        category="directory",
        action="directory.reading.accepted",
        resource={"found": found},
        principal=principal,
    )
    return True


def _due(row: m.DirectorySource) -> None:
    row.state, row.found, row.next_at, row.failures = "waiting", None, None, 0


# ------------------------------------------------------------------- what empties it


async def note_change_over(db: AsyncSession, tenant_id: uuid.UUID, *, known_before: int) -> None:
    """After each step that may have changed what was fetched. `known_before`:
    `fetched_people` before it. With somebody fetched "Who's who" is another list than
    without (`directory.read`), in which who was hidden as an entry may stand as a member.
    Under `one_at_a_time`. Who is to know is told later (`sync.tell_changed_over`)."""
    if (known_before > 0) is (await fetched_people(db, tenant_id) > 0):
        return
    if not await anybody_hidden(db, tenant_id):
        return
    # Not the time the transaction began: each change has its own.
    noted = insert(m.DirectoryChangedOver).values(
        tenant_id=tenant_id, changed_at=func.clock_timestamp()
    )
    await db.execute(
        noted.on_conflict_do_update(
            index_elements=["tenant_id"], set_={"changed_at": noted.excluded.changed_at}
        )
    )


async def anybody_hidden(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    return bool(await db.scalar(select(hidden_keys(tenant_id).exists())))


async def first_reading_ahead(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    """Whether it is due or under way, or failed and is tried again. Not while it waits
    for somebody's consent."""
    if not await switched_on(db, tenant_id) or await way(db, tenant_id) is None:
        return False
    row = await state_of(db, tenant_id)
    return row is None or (row.read_at is None and row.state != "needs_consent")


async def forget(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """All that was fetched, and that it was. Whoever was hidden stays so. Under
    `one_at_a_time`."""
    known = await fetched_people(db, tenant_id)
    keys = select(m.DirectoryPerson.source).where(
        m.DirectoryPerson.tenant_id == tenant_id, m.DirectoryPerson.source != HAND
    )
    for key in (await db.scalars(keys.distinct())).all():
        await replace_fetched(db, tenant_id, key, [])
    row = m.DirectorySource
    await db.execute(
        delete(row).where(row.tenant_id == tenant_id).execution_options(synchronize_session=False)
    )
    await note_change_over(db, tenant_id, known_before=known)


async def login_removed(db: AsyncSession, login: m.OAuthConnection | m.Credential) -> None:
    """Before a login is deleted, in the same transaction."""
    row = await _read_with(db, login)
    if row is not None:
        await forget(db, login.tenant_id)


async def login_edited(db: AsyncSession, login: m.OAuthConnection | m.Credential) -> None:
    """After its values changed: it may lead to another company, or open now."""
    row = await _read_with(db, login)
    if row is None or not isinstance(login, m.OAuthConnection):
        return
    if place_of(login) != row.place:
        await forget(db, login.tenant_id)
    elif row.state in ("needs_consent", "failed"):
        _due(row)
        await db.flush()


async def _read_with(
    db: AsyncSession, login: m.OAuthConnection | m.Credential
) -> m.DirectorySource | None:
    """Waits for a reading that is being stored, also when it is the first."""
    if (
        not isinstance(login, m.OAuthConnection)
        or login.owner_member_id is not None
        or login.grant_type not in _APP_GRANTS
    ):
        return None
    await one_at_a_time(db, login.tenant_id)
    row = await state_of(db, login.tenant_id)
    return row if row is not None and row.login_id == login.id else None
