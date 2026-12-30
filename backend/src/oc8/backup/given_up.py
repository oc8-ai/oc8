"""A restore does not bring back what a person has ended since the backup: the link of a phone
they lost, an account they disconnected, a yes they gave once and for all. Where the archive
has one of a member who is in the organisation today and today has none of it, it stays out.
On a new installation nobody is there yet, and everything comes along."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.backup.tables import table_by_name
from oc8.connections.revoke import delete_credential_with_secrets, revoke_oauth_connection
from oc8.credentials.service import delete_unshared_secrets, owns_ref
from oc8.events.sources import LoginTarget, disable_triggers_on_login

LINKS: Final = "approval_channel_binding"
_LOGINS: Final = ("credential", "oauth_connection")

_Row = Mapping[str, Any]
_Rows = Mapping[str, Iterable[_Row]]


@dataclass(frozen=True)
class _Standing:
    """A permission that holds until somebody takes it back, and what tells it from others:
    given again since, it has another id."""

    #: Whose it is, by column and table. One of them there today is enough to know that it
    #: was taken back and not lost with everything else.
    of: Mapping[str, str]
    what: tuple[str, ...]
    holds: Callable[[_Row], bool] = lambda _row: True

    def key(self, row: _Row) -> tuple[str | None, ...]:
        return tuple(_text(row[column]) for column in (*self.of, *self.what))


_STANDING: Final[Mapping[str, _Standing]] = {
    "tool_allow_rule": _Standing(
        {"member_id": "org_member", "agent_id": "agent"},
        ("connection_id", "tool_key", "scope"),
        lambda row: row["revoked_at"] is None,
    ),
    "direct_access_grant": _Standing(
        {"member_id": "org_member"},
        ("chat_session_id", "tool_key"),
        lambda row: row["revoked_at"] is None,
    ),
    "api_key": _Standing(
        {"member_id": "org_member"}, ("token_hash",), lambda row: bool(row["enabled"])
    ),
    "data_board_share": _Standing({"board_id": "data_board"}, ("member_id", "department_id")),
    "data_area_release": _Standing({"department_id": "department"}, ("tool_key", "area")),
    "agent_data_release": _Standing(
        {"agent_id": "agent"}, ("tool_key", "area", "audience", "department_id")
    ),
    # A sentence out of somebody's own mail or appointment.
    "world_note": _Standing(
        {"member_id": "org_member"},
        ("system_key", "target", "entity", "record_id", "text"),
        lambda row: row["shared_from"] is not None,
    ),
}


@dataclass(frozen=True)
class GivenUp:
    """What of one archive stays out. Ids as text, as the archive has them."""

    links: Set[str]
    #: Codes for a link, which are none yet: left out too, and not counted.
    codes: Set[str]
    logins: Set[str]
    #: Of those, the ones whose account its member has connected again: today's login stays.
    replaced: Set[str]
    kept_logins: tuple[tuple[str, dict[str, Any]], ...]
    #: By table.
    permissions: Mapping[str, Set[str]]
    #: Members who may no longer decide in every department.
    marks: Set[str]
    #: Who is in the organisation again and was not before, by id: they do come back, as one
    #: removed by mistake is a reason to restore. Nobody on a new installation.
    back: Mapping[str, str]
    #: The links of today whose account the archive gives to somebody else.
    kept_links: tuple[dict[str, Any], ...]
    #: Names of secrets that only those logins have.
    secrets: Set[str]
    #: Those of today's own logins that go with the restore.
    orphans: Set[str]

    @property
    def logins_left_out(self) -> int:
        return len(self.logins - self.replaced)

    @property
    def permissions_left_out(self) -> int:
        return sum(map(len, self.permissions.values())) + len(self.marks)

    def leaves_out(self, table: str, row: _Row) -> bool:
        """Whether this row of the archive is not to be written. The logins are, and go
        afterwards (`remove_logins`)."""
        if table == LINKS:
            return str(row["id"]) in self.links or str(row["id"]) in self.codes
        return str(row["id"]) in self.permissions.get(table, ())


async def given_up(db: AsyncSession, tenant_id: uuid.UUID, archive: _Rows) -> GivenUp:
    """To be asked before anything of today is deleted."""
    members = {str(row["id"]): row for row in await _today(db, tenant_id, "org_member")}
    today = [row for row in await _today(db, tenant_id, LINKS) if row["revoked_at"] is None]
    holder = {_account(row): row for row in today if row["external_id"] is not None}
    open_codes = {str(row["id"]) for row in today if row["external_id"] is None}
    out: set[str] = set()
    codes: set[str] = set()
    kept: list[dict[str, Any]] = []
    in_archive = {str(row["id"]) for row in archive.get("org_member", ())}
    for row in archive.get(LINKS, ()):
        if row["revoked_at"] is not None:
            continue
        if row["external_id"] is None:
            if str(row["member_id"]) in members and str(row["id"]) not in open_codes:
                codes.add(str(row["id"]))
            continue
        now = holder.get(_account(row))
        if now is None:
            if str(row["member_id"]) in members:
                out.add(str(row["id"]))
        elif str(now["member_id"]) != str(row["member_id"]):
            out.add(str(row["id"]))
            if str(now["member_id"]) in in_archive:
                kept.append(now)
    logins: set[str] = set()
    replaced: set[str] = set()
    kept_logins: list[tuple[str, dict[str, Any]]] = []
    secrets: set[str] = set()
    still_named: set[str] = set()
    orphans: set[str] = set()
    for name in _LOGINS:
        there = {str(row["id"]): row for row in await _today(db, tenant_id, name)}
        come = {str(row["id"]) for row in archive.get(name, ())}
        # Own ones that the restore would take away.
        newer = {
            _login(row): row
            for key, row in there.items()
            if row["owner_member_id"] is not None and key not in come
        }
        for row in archive.get(name, ()):
            ended = str(row["owner_member_id"]) in members and str(row["id"]) not in there
            if ended:
                logins.add(str(row["id"]))
                if (again := newer.pop(_login(row), None)) is not None:
                    replaced.add(str(row["id"]))
                    kept_logins.append((name, again))
            (secrets if ended else still_named).update(_secrets_of(row))
        for row in newer.values():
            orphans |= {
                ref
                for ref in _secrets_of(row)
                if name == "oauth_connection" or owns_ref(row["id"], ref)
            }
    return GivenUp(
        links=out,
        codes=codes,
        logins=logins,
        replaced=replaced,
        kept_logins=tuple(kept_logins),
        permissions=await _taken_back(db, tenant_id, archive),
        marks={
            str(row["id"])
            for row in archive.get("org_member", ())
            if row["all_departments"]
            and (now := members.get(str(row["id"]))) is not None
            and not now["all_departments"]
        },
        back=_back(members.values(), archive.get("org_member", ())),
        kept_links=tuple(kept),
        secrets=secrets - still_named,
        orphans=orphans - still_named,
    )


def _back(today: Iterable[_Row], archive: Iterable[_Row]) -> dict[str, str]:
    today, archive = list(today), list(archive)
    if not {str(row["id"]) for row in today} & {str(row["id"]) for row in archive}:
        return {}
    # By sign-in name: whoever was removed and invited again has another row.
    here = {row["subject"] for row in today if row["deleted_at"] is None}
    return {
        str(row["id"]): row["display_name"] or row["subject"]
        for row in archive
        if row["deleted_at"] is None and row["subject"] not in here
    }


async def _taken_back(
    db: AsyncSession, tenant_id: uuid.UUID, archive: _Rows
) -> dict[str, set[str]]:
    there: dict[str, set[str]] = {}
    out: dict[str, set[str]] = {}
    for name, standing in _STANDING.items():
        for table in standing.of.values():
            if table not in there:
                ids = table_by_name(table).c
                found = await db.scalars(select(ids.id).where(ids.tenant_id == tenant_id))
                there[table] = set(map(str, found))
        today = {
            standing.key(row) for row in await _today(db, tenant_id, name) if standing.holds(row)
        }
        out[name] = {
            str(row["id"])
            for row in archive.get(name, ())
            if standing.holds(row)
            and standing.key(row) not in today
            and any(_text(row[column]) in there[table] for column, table in standing.of.items())
        }
    return out


async def _today(db: AsyncSession, tenant_id: uuid.UUID, name: str) -> list[dict[str, Any]]:
    table = table_by_name(name)
    rows = await db.execute(select(table).where(table.c.tenant_id == tenant_id))
    return [dict(row) for row in rows.mappings()]


def _text(value: Any) -> str | None:
    """An id is text in the archive."""
    return None if value is None else str(value)


def _account(link: _Row) -> tuple[str, str]:
    return str(link["channel"]), str(link["external_id"])


def _login(row: _Row) -> tuple[str, ...]:
    """Whose, and to which account. An entered login has no other mark of it than its name."""
    if "provider" in row:
        return str(row["owner_member_id"]), row["provider"], row["account_label"]
    return str(row["owner_member_id"]), row["credential_type"], row["name"]


def _secrets_of(login: _Row) -> set[str]:
    named = [login.get("access_secret_ref"), login.get("refresh_secret_ref")]
    named += (login.get("secret_refs") or {}).values()
    return {str(one) for one in named if one}


async def remove_logins(db: AsyncSession, tenant_id: uuid.UUID, ended: GivenUp) -> None:
    """Take the restored logins that were ended away again, as whoever ended them did: what
    names one, an agent's choice or a trigger, is then in the state it was in after that.
    Before the archive's secrets are stored, so nothing is told to a provider."""
    for login_id in map(uuid.UUID, sorted(ended.logins)):
        if (oauth := await db.get(m.OAuthConnection, login_id)) is not None:
            await revoke_oauth_connection(db, oauth)
        elif (credential := await db.get(m.Credential, login_id)) is not None:
            await disable_triggers_on_login(db, tenant_id, LoginTarget("credential", login_id))
            await delete_credential_with_secrets(db, credential)
    # Only now: the archive's may have the same name.
    for name, row in ended.kept_logins:
        await db.execute(insert(table_by_name(name)), row)
    await delete_unshared_secrets(db, tenant_id=tenant_id, refs=ended.orphans)
