"""A restore does not bring back what a person has ended since the backup: the link of a phone
they lost, an account they disconnected. Where the archive has one of a member who is in the
organisation today and today has none of it, it stays out. On a new installation nobody is
there yet, and everything comes along."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.backup.tables import table_by_name
from oc8.connections.revoke import delete_credential_with_secrets, revoke_oauth_connection
from oc8.events.sources import LoginTarget, disable_triggers_on_login

LINKS: Final = "approval_channel_binding"
_LOGINS: Final = ("credential", "oauth_connection")

_Rows = Mapping[str, Iterable[Mapping[str, Any]]]


@dataclass(frozen=True)
class GivenUp:
    """What of one archive stays out. Ids as text, as the archive has them."""

    links: Set[str]
    #: Codes for a link, which are none yet: left out too, and not counted.
    codes: Set[str]
    logins: Set[str]
    #: The links of today whose account the archive gives to somebody else.
    kept_links: tuple[dict[str, Any], ...]
    #: Names of secrets that only those logins have.
    secrets: Set[str]


async def given_up(db: AsyncSession, tenant_id: uuid.UUID, archive: _Rows) -> GivenUp:
    """To be asked before anything of today is deleted."""
    members = {
        str(one)
        for one in await db.scalars(
            select(m.OrgMember.id).where(m.OrgMember.tenant_id == tenant_id)
        )
    }
    links = table_by_name(LINKS)
    today = [
        dict(row)
        for row in (
            await db.execute(
                select(links).where(links.c.tenant_id == tenant_id, links.c.revoked_at.is_(None))
            )
        ).mappings()
    ]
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
    secrets: set[str] = set()
    still_named: set[str] = set()
    for name in _LOGINS:
        table = table_by_name(name)
        there = {
            str(one)
            for one in await db.scalars(select(table.c.id).where(table.c.tenant_id == tenant_id))
        }
        for row in archive.get(name, ()):
            ended = str(row["owner_member_id"]) in members and str(row["id"]) not in there
            if ended:
                logins.add(str(row["id"]))
            (secrets if ended else still_named).update(_secrets_of(row))
    return GivenUp(out, codes, logins, tuple(kept), secrets - still_named)


def _account(link: Mapping[str, Any]) -> tuple[str, str]:
    return str(link["channel"]), str(link["external_id"])


def _secrets_of(login: Mapping[str, Any]) -> set[str]:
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
