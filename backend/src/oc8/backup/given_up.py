"""A restore does not bring back what a person has ended since the backup: the link of a phone
they lost, an account they disconnected, a yes they gave once and for all. Where the archive
has one of a member who is in the organisation today and today has none of it, it stays out.
How somebody who is here signs in stays as it is today as well: a password changed because
another knew it must not work again. Whoever is not here, or only as another member with the
same address, comes back as they were then: an address does not prove who somebody is. On a new
installation nobody is there yet, and everything comes along as it was."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.authz.scope import subject_uuid_for
from oc8.authz.sign_in import ended_row
from oc8.backup.tables import table_by_name
from oc8.connections.revoke import delete_credential_with_secrets, revoke_oauth_connection
from oc8.credentials.service import delete_unshared_secrets, owns_ref
from oc8.events.sources import LoginTarget, disable_triggers_on_login

LINKS: Final = "approval_channel_binding"
_LOGINS: Final = ("credential", "oauth_connection")
_FACTORS: Final = ("totp_credential", "second_factor")
#: What gives access and is no `STANDING` permission, but looked after here.
ELSEWHERE: Final = frozenset({LINKS, *_LOGINS, *_FACTORS, "org_member"})
#: Held for every department, by a member or a login of the organisation.
_EVERYWHERE: Final = ("org_member", "credential")
#: Columns that say how far a key reaches or what opens it: of a row that is still there,
#: those of today.
_OF_TODAY: Final[Mapping[str, tuple[str, ...]]] = {
    "api_key": ("expires_at", "allowed_origins"),
    "trigger": ("webhook_token",),
}
#: How a member signs in. The name too: a session of today names them by it.
_SIGN_IN: Final = ("subject", "subject_uuid", "email", "password_hash")

_Row = Mapping[str, Any]
_Rows = Mapping[str, Iterable[_Row]]


@dataclass(frozen=True)
class _Standing:
    """A permission that holds until somebody takes it back, and what tells it from others:
    given again since, it has another id."""

    #: Whose it is, by column and the tables it may name. One of them there today is enough
    #: to know that it was taken back and not lost with everything else.
    of: Mapping[str, tuple[str, ...]]
    what: tuple[str, ...]
    holds: Callable[[_Row], bool] = lambda _row: True
    #: Who has it, where a grant goes with whoever is deleted for good: they have to be there
    #: as well, or nobody took it back.
    to: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def key(self, row: _Row) -> tuple[str | None, ...]:
        return tuple(_text(row[column]) for column in (*self.of, *self.what))


def _not_over(row: _Row) -> bool:
    end = _when(row["expires_at"])
    return end is None or end > dt.datetime.now(dt.UTC)


_GRANTEE: Final = ("department", "agent")
STANDING: Final[Mapping[str, _Standing]] = {
    "tool_allow_rule": _Standing(
        {"member_id": ("org_member",), "agent_id": ("agent",)},
        ("connection_id", "tool_key", "scope"),
        lambda row: row["revoked_at"] is None,
    ),
    "direct_access_grant": _Standing(
        {"member_id": ("org_member",)},
        ("chat_session_id", "tool_key"),
        lambda row: row["revoked_at"] is None and _not_over(row),
    ),
    "api_key": _Standing(
        {"member_id": ("org_member",)},
        ("token_hash",),
        lambda row: bool(row["enabled"]) and _not_over(row),
    ),
    "data_board_share": _Standing({"board_id": ("data_board",)}, ("member_id", "department_id")),
    "data_area_release": _Standing({"department_id": ("department",)}, ("tool_key", "area")),
    "agent_data_release": _Standing(
        {"agent_id": ("agent",)}, ("tool_key", "area", "audience", "department_id")
    ),
    "knowledge_grant": _Standing(
        {"kb_id": ("knowledge_base",)},
        ("grantee_type", "grantee_id"),
        to={"grantee_id": _GRANTEE},
    ),
    "component_grant": _Standing({"grantee_id": _GRANTEE}, ("grantee_type", "component_key")),
    "credential_department": _Standing(
        {"credential_id": ("credential",)},
        ("department_id",),
        to={"department_id": ("department",)},
    ),
    "credential_agent": _Standing(
        {"credential_id": ("credential",)}, ("agent_id",), to={"agent_id": ("agent",)}
    ),
    # A sentence out of somebody's own mail or appointment.
    "world_note": _Standing(
        {"member_id": ("org_member",)},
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
    #: Second factors of members who are here: they have those of today.
    factors: Set[str]
    #: By table and id, the columns that are written as they are today.
    changes: Mapping[str, Mapping[str, Mapping[str, Any]]]
    #: Rows that come along with less than they had: members and logins no longer good for
    #: every department, triggers that no longer act for who made them.
    narrowed: int
    #: Who is in the organisation again and was not before, by id: they do come back, as one
    #: removed by mistake is a reason to restore. Nobody on a new installation.
    back: Mapping[str, str]
    #: Rows of today by table: links whose account the archive gives to somebody else, and
    #: second factors. And for addresses a token of today must not name any more, a removed
    #: member's (`_ended_sign_ins`).
    kept: Mapping[str, Iterable[dict[str, Any]]]
    #: Those of the latter that this restore ends, by id (`end_sign_ins`).
    ended_now: Set[uuid.UUID]
    #: Names of secrets that only those logins and factors have.
    secrets: Set[str]
    #: Those of today's own logins that go with the restore.
    orphans: Set[str]

    @property
    def logins_left_out(self) -> int:
        return len(self.logins - self.replaced)

    @property
    def permissions_left_out(self) -> int:
        return sum(map(len, self.permissions.values())) + self.narrowed

    def leaves_out(self, table: str, row: _Row) -> bool:
        """Whether this row of the archive is not to be written. The logins are, and go
        afterwards (`remove_logins`)."""
        if table == LINKS:
            return str(row["id"]) in self.links or str(row["id"]) in self.codes
        if table in _FACTORS:
            return str(row["id"]) in self.factors
        return str(row["id"]) in self.permissions.get(table, ())

    def of_today(self, table: str, row: _Row) -> Mapping[str, Any]:
        return self.changes.get(table, {}).get(str(row["id"]), {})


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
    of_archive = list(archive.get("org_member", ()))
    here = _here(members.values(), of_archive)
    factors = await _factors(db, tenant_id, archive, here)
    secrets |= factors.secrets
    still_named |= factors.still_named
    orphans |= factors.orphans
    back = (
        {
            str(row["id"]): row["display_name"] or row["subject"]
            for row in of_archive
            if row["deleted_at"] is None and str(row["id"]) not in here
        }
        if members.keys() & in_archive
        else {}
    )
    changes: dict[str, dict[str, dict[str, Any]]] = {
        "org_member": _sign_in(here, back, of_archive),
    }
    narrowed = 0
    for name in _EVERYWHERE:
        now_there: Mapping[str, _Row] = (
            here
            if name == "org_member"
            else {str(row["id"]): row for row in await _today(db, tenant_id, name)}
        )
        for row in archive.get(name, ()):
            one = now_there.get(str(row["id"]))
            if row["all_departments"] and one is not None and not one["all_departments"]:
                changes.setdefault(name, {}).setdefault(str(row["id"]), {})["all_departments"] = (
                    False
                )
                narrowed += 1
    for name, columns in _OF_TODAY.items():
        come = {str(row["id"]) for row in archive.get(name, ())}
        changes[name] = {
            str(row["id"]): {column: row[column] for column in columns}
            for row in await _today(db, tenant_id, name)
            if str(row["id"]) in come
        }
    triggers = {str(row["id"]): row for row in await _today(db, tenant_id, "trigger")}
    for row in archive.get("trigger", ()):
        if (one := triggers.get(str(row["id"]))) is None:
            continue
        written = changes["trigger"][str(row["id"])]
        # What it starts then answers to somebody outside, and may do less.
        written["carries_messages"] = row["carries_messages"] or one["carries_messages"]
        if row["acts_for_creator"] and not (
            one["acts_for_creator"]
            and _text(one["created_by_member_id"]) == _text(row["created_by_member_id"])
        ):
            written["acts_for_creator"] = False
            narrowed += 1
    began = dt.datetime.now(dt.UTC)
    sign_ins = _ended_sign_ins(
        tenant_id, members.values(), of_archive, changes["org_member"], began
    )
    return GivenUp(
        links=out,
        codes=codes,
        logins=logins,
        replaced=replaced,
        kept_logins=tuple(kept_logins),
        permissions=await _taken_back(db, tenant_id, archive),
        factors=factors.out,
        changes=changes,
        narrowed=narrowed,
        back=back,
        kept={
            LINKS: kept,
            **factors.kept,
            "org_member": sign_ins,
        },
        ended_now=frozenset(row["id"] for row in sign_ins if row["deleted_at"] == began),
        secrets=secrets - still_named,
        orphans=orphans - still_named,
    )


@dataclass
class _Factors:
    out: set[str]
    kept: dict[str, list[dict[str, Any]]]
    #: Names of secrets, as in `GivenUp`; of the archive's, those that come along.
    secrets: set[str]
    still_named: set[str]
    orphans: set[str]


async def _factors(
    db: AsyncSession, tenant_id: uuid.UUID, archive: _Rows, here: Mapping[str, _Row]
) -> _Factors:
    found = _Factors(set(), {}, set(), set(), set())
    for name in _FACTORS:
        kept: list[dict[str, Any]] = []
        found.kept[name] = kept
        for row in await _today(db, tenant_id, name):
            if str(row["member_id"]) in here:
                kept.append(row)
                found.secrets |= _secrets_of(row)
            else:
                found.orphans |= _secrets_of(row)
        for then in archive.get(name, ()):
            if str(then["member_id"]) in here:
                found.out.add(str(then["id"]))
                found.secrets |= _secrets_of(then)
            else:
                found.still_named |= _secrets_of(then)
    return found


def _here(today: Iterable[_Row], archive: Iterable[_Row]) -> dict[str, _Row]:
    """The members of the archive who are in the organisation today, as they are today. By the
    id alone: whoever has the address of one today may be somebody else."""
    live = {str(row["id"]): row for row in today if row["deleted_at"] is None}
    return {
        str(row["id"]): live[str(row["id"])]
        for row in archive
        if row["deleted_at"] is None and str(row["id"]) in live
    }


def _sign_in(
    here: Mapping[str, _Row], back: Iterable[str], archive: Iterable[_Row]
) -> dict[str, dict[str, Any]]:
    then = {str(row["id"]): row for row in archive if row["deleted_at"] is None}
    # A session names its member by the address, which may be another's until now.
    ended = {"sessions_revoked_at": dt.datetime.now(dt.UTC)}
    out: dict[str, dict[str, Any]] = {key: dict(ended) for key in back}
    for key, now in here.items():
        ends = [now["sessions_revoked_at"], _when(then[key]["sessions_revoked_at"])]
        out[key] = {
            **{column: now[column] for column in _SIGN_IN},
            "sessions_revoked_at": max((one for one in ends if one is not None), default=None),
            # Whoever is an administrator again owes a second factor as they did then.
            "totp_grace_started_at": now["totp_grace_started_at"]
            or _when(then[key]["totp_grace_started_at"]),
        }
    # Two cannot have one name. Whoever comes back has theirs, so whoever took it since has
    # their old one again, which another may have taken in turn.
    taken = {row["subject"] for key, row in then.items() if key not in here}
    clash = True
    while clash:
        clash = False
        for key, columns in out.items():
            if "subject" in columns and columns["subject"] in taken:
                for column in ("subject", "subject_uuid", "email"):
                    del columns[column]
                columns.update(ended)
                taken.add(then[key]["subject"])
                clash = True
    return out


def _ended_sign_ins(
    tenant_id: uuid.UUID,
    today: Iterable[_Row],
    archive: Iterable[_Row],
    changes: Mapping[str, Mapping[str, Any]],
    restored: dt.datetime,
) -> list[dict[str, Any]]:
    """A removed member's row for every address that no longer names who it did: a token
    that is still good names its member by it (`authz.sign_in`)."""
    now: dict[str, str] = {}
    removed: dict[str, dt.datetime] = {}
    for row in today:
        if row["deleted_at"] is None:
            now[row["subject"]] = str(row["id"])
        else:
            last = removed.get(row["subject"])
            removed[row["subject"]] = max(last or row["deleted_at"], row["deleted_at"])
    if not now and not removed:
        return []
    then: dict[str, str] = {}
    known: set[tuple[str, dt.datetime | None]] = set()
    for row in archive:
        if row["deleted_at"] is None:
            changed = changes.get(str(row["id"]), {})
            then[str(changed.get("subject", row["subject"]))] = str(row["id"])
        else:
            known.add((row["subject"], _when(row["deleted_at"])))
    ends = {subject: at for subject, at in removed.items() if (subject, at) not in known}
    ends |= {
        subject: restored
        for subject in now.keys() | then.keys()
        if now.get(subject) != then.get(subject)
    }
    return [
        ended_row(tenant_id, subject, subject_uuid_for(subject), at) for subject, at in ends.items()
    ]


async def end_sign_ins(db: AsyncSession, given: GivenUp) -> None:
    """Dates the end of the sign-ins this restore ends to now, by the clock that dates a
    sign-in. For its last statement: whoever signed in while it ran was still told by the
    address who they were before."""
    if given.ended_now:
        now = dt.datetime.now(dt.UTC)
        await db.execute(
            update(m.OrgMember)
            .where(m.OrgMember.id.in_(given.ended_now))
            .values(deleted_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )


async def _taken_back(
    db: AsyncSession, tenant_id: uuid.UUID, archive: _Rows
) -> dict[str, set[str]]:
    there: dict[str, set[str]] = {}
    # An archived one as well: it keeps its grants, so one it lacks was taken back.
    grantees = {
        table: {str(row["id"]) for row in await _today(db, tenant_id, table)} for table in _GRANTEE
    }
    out: dict[str, set[str]] = {}
    for name, standing in STANDING.items():
        for table in {one for tables in standing.of.values() for one in tables} - there.keys():
            there[table] = {
                str(row["id"])
                for row in await _today(db, tenant_id, table)
                if table != "knowledge_base" or row["deleted_at"] is None
            }
        today = {
            standing.key(row) for row in await _today(db, tenant_id, name) if standing.holds(row)
        }
        out[name] = {
            str(row["id"])
            for row in archive.get(name, ())
            if standing.holds(row)
            and standing.key(row) not in today
            and any(
                _text(row[column]) in there[table]
                for column, tables in standing.of.items()
                for table in tables
            )
            and all(
                any(_text(row[column]) in grantees[table] for table in tables)
                for column, tables in standing.to.items()
            )
        }
    return out


async def _today(db: AsyncSession, tenant_id: uuid.UUID, name: str) -> list[dict[str, Any]]:
    table = table_by_name(name)
    rows = await db.execute(select(table).where(table.c.tenant_id == tenant_id))
    return [dict(row) for row in rows.mappings()]


def _text(value: Any) -> str | None:
    """An id is text in the archive."""
    return None if value is None else str(value)


def _when(value: Any) -> dt.datetime | None:
    """A time is text in the archive."""
    return dt.datetime.fromisoformat(value) if isinstance(value, str) else value


def _account(link: _Row) -> tuple[str, str]:
    return str(link["channel"]), str(link["external_id"])


def _login(row: _Row) -> tuple[str, ...]:
    """Whose, and to which account. An entered login has no other mark of it than its name."""
    if "provider" in row:
        return str(row["owner_member_id"]), row["provider"], row["account_label"]
    return str(row["owner_member_id"]), row["credential_type"], row["name"]


def _secrets_of(login: _Row) -> set[str]:
    named = [login.get(f"{kind}secret_ref") for kind in ("access_", "refresh_", "")]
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
