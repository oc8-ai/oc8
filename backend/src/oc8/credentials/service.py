"""CRUD + test for the `credential` table (design §4). Every secret-kind
field's plaintext is written to the existing `oc8.secrets.service` vault
under a generated name (`credential/{credential.id}/{field_key}`) -- this
module adds no new encryption path, only a named, listable, testable shell
around it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib
import inspect
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from urllib.parse import urlsplit

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.capas.discovery import DiscoveredPlugin
from oc8.capas.loader import TRUSTED, import_entry_point
from oc8.capas.manifest import field_shown, parse_manifest
from oc8.connections.checks import reason_for_exception
from oc8.credentials.access_list import canonical_access_list
from oc8.credentials.errors import CredentialCheckFailed, InvalidAccessList, UnknownOption
from oc8.credentials.registry import (
    CredentialTypeNotFound,
    find_credential_type_owner,
    get_credential_type,
)
from oc8.net.outbound import OutboundBlocked, guard_outbound_host, guard_outbound_url
from oc8.secrets.service import SecretNotFound, delete_secret, resolve_secret, store_secret

logger = logging.getLogger(__name__)

#: Which owner a lookup accepts. "any": internal callers holding an id the
#: system itself stored (a running bridge, the mailer). "organisation": every
#: admin surface -- a personal credential does not exist there. A member id:
#: that member's own rows (the connections API).
OwnerFilter = uuid.UUID | Literal["any", "organisation"]


def _owner_matches(row: m.Credential, owner: OwnerFilter) -> bool:
    if owner == "any":
        return True
    if owner == "organisation":
        return row.owner_member_id is None
    return row.owner_member_id == owner


class CredentialNotFound(Exception):
    """The credential ROW itself does not exist for this tenant (wrong id,
    wrong tenant, or already deleted). Never raised for a field that was
    simply never set on an otherwise-real credential -- see
    `CredentialFieldNotSet` for that case."""


class CredentialFieldNotSet(Exception):
    """The credential row exists, but `field_key` was never given a value on
    it -- e.g. an optional field (`s3_api`'s `endpoint`, "leave empty for
    AWS") left blank at creation. Distinct from `CredentialNotFound` so a
    caller can tell "this credential doesn't exist" apart from "this
    credential exists but is missing one field" and produce an error message
    that says which one actually happened."""

    def __init__(self, credential_name: str, field_key: str) -> None:
        self.credential_name = credential_name
        self.field_key = field_key
        super().__init__(f"credential {credential_name!r} has no value set for field {field_key!r}")


class CredentialInUse(Exception):
    """Refused to delete: something still references this credential.
    `forceable` False: a reference `force` does not override (a data source
    reads the login by id and would be left naming nothing)."""

    def __init__(self, references: list[str], *, forceable: bool = True) -> None:
        self.references = references
        self.forceable = forceable
        if forceable:
            message = f"credential is in use by: {', '.join(references)}"
        else:
            message = (
                f"credential is used by {', '.join(references)} and cannot be deleted, "
                "not even with force: choose another credential there first"
            )
        super().__init__(message)


class IncompleteCredential(ValueError):
    """A required field of the credential's type is empty, or would become
    empty. `missing` names the field keys, in the type's field order."""

    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        super().__init__(f"required fields missing: {', '.join(missing)}")


class DuplicateRoutingValue(ValueError):
    """Another of the organisation's logins of this type already has this
    value in a field a webhook source routes calls by
    (`oc8.events.webhooks.routing_fields_for`): a call could not tell the two
    apart. `field` names the field key."""

    def __init__(self, field: str) -> None:
        self.field = field
        super().__init__(f"another login of this type already uses this {field}")


async def refuse_duplicate_routing(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_type: str,
    values: dict[str, Any],
    owner_member_id: uuid.UUID | None,
    exclude: uuid.UUID | None = None,
) -> None:
    """Raise `DuplicateRoutingValue` when an organisation login would share a
    routing value with another organisation login of its type. A person's
    own login is never routed to, so it is never checked."""
    if owner_member_id is not None:
        return
    from oc8.events.webhooks import routing_fields_for

    for key in sorted(await routing_fields_for(db, tenant_id, credential_type)):
        value = values.get(key)
        if not isinstance(value, str) or not value:
            continue
        stmt = select(m.Credential.id).where(
            m.Credential.credential_type == credential_type,
            m.Credential.owner_member_id.is_(None),
            # Case aside, as the webhook routes (`webhooks._candidates`).
            func.lower(m.Credential.field_values[key].astext) == value.lower(),
        )
        if exclude is not None:
            stmt = stmt.where(m.Credential.id != exclude)
        if await db.scalar(stmt.limit(1)) is not None:
            raise DuplicateRoutingValue(key)


class UrlWithoutScheme(ValueError):
    """An address field's value does not start with https:// or http:// (E2E
    N4: `api.opaas.ai` was saved, and the model check failed later with
    nothing saying why). `fields` names the field keys."""

    def __init__(self, fields: list[str]) -> None:
        self.fields = fields
        super().__init__(f"address needs https://: {', '.join(fields)}")


def refuse_urls_without_scheme(cred_type: Any, values: dict[str, Any]) -> None:
    """Raise `UrlWithoutScheme` (422 `credential_url_scheme`) for each `url`
    field in `values` that is filled but names no http(s) address."""
    bad = []
    for field in cred_type.fields:
        value = values.get(field.key)
        if field.kind != "url" or not isinstance(value, str) or not value.strip():
            continue
        parts = urlsplit(value.strip())
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            bad.append(field.key)
    if bad:
        raise UrlWithoutScheme(bad)


def _canonical_lists(cred_type: Any, values: dict[str, Any]) -> dict[str, Any]:
    """`values` with each `access_list` in its stored form. Raises
    `InvalidAccessList` (422 `credential_access_list`)."""
    lists = {f.key: f for f in cred_type.fields if f.kind == "access_list"}
    return {
        key: canonical_access_list(lists[key], value) if key in lists else value
        for key, value in values.items()
    }


def means_default(field: Any) -> bool:
    """Whether a missing value of `field` says its declared default: a select
    with a `preselect`, whose type tells the two apart. A login saved before
    that field existed lacks nothing. Any other required select still has to
    be stored: what runs with the login may not know its default."""
    return field.kind == "select" and bool(field.default) and bool(field.preselect)


def _without_unsaid(cred_type: Any, stored: dict[str, Any], sent: dict[str, Any]) -> dict[str, Any]:
    """`sent` without what an edit form shows for a value the login does not
    store: a default that a missing value already means, an empty list. Saving
    a rename or a new password must not write a choice nobody made."""
    unsaid = {
        f.key: f.default
        for f in cred_type.fields
        if f.key not in stored and (means_default(f) or f.kind == "access_list")
    }
    return {k: v for k, v in sent.items() if k not in unsaid or v != unsaid[k]}


def _without_blank_choices(cred_type: Any, values: dict[str, Any]) -> dict[str, Any]:
    """`values` without a blank for a select whose missing value means its
    default: a blank is no option, so it counts as not sent."""
    keys = {f.key for f in cred_type.fields if means_default(f)}
    return {k: v for k, v in values.items() if k not in keys or _text(v)}


def refuse_unknown_options(
    cred_type: Any, values: dict[str, Any], stored: dict[str, Any] | None = None
) -> None:
    """Raise `UnknownOption` (422 `credential_select_option`) for a select in
    `values` whose value is not an option. One that is already `stored` is
    not re-judged: its type may have changed since."""
    for field in cred_type.fields:
        value = _text(values.get(field.key))
        if field.kind != "select" or not value or value in field.options:
            continue
        if value != _text((stored or {}).get(field.key)):
            raise UnknownOption(field.key)


def _edit_values(
    cred_type: Any, stored: dict[str, Any], field_values: dict[str, Any], secret_keys: set[str]
) -> dict[str, Any]:
    """The plain values an edit of a login with `stored` changes or repeats,
    in their stored form: the one rule for saving an edit and checking it."""
    sent = keep_origins(cred_type, _plain(field_values, secret_keys))
    sent = _canonical_lists(cred_type, _without_blank_choices(cred_type, sent))
    refuse_unknown_options(cred_type, sent, stored)
    return _without_unsaid(cred_type, stored, sent)


def _account_values(cred_type: Any, values: dict[str, Any]) -> dict[str, Any]:
    """The values that may say which account the login reaches: all but those
    of a field declared `names_account = false`."""
    other = {f.key for f in cred_type.fields if not f.names_account}
    return {k: v for k, v in values.items() if k not in other}


def missing_required(
    cred_type: Any, values: dict[str, Any], secret_refs: dict[str, str]
) -> list[str]:
    """The required field keys of `cred_type` without a value: empty after
    strip in `values`, and (for a secret) no stored ref in `secret_refs`."""
    missing: list[str] = []
    for field in cred_type.fields:
        if not field_shown(field, values, cred_type.fields):
            continue
        if not field.required or secret_refs.get(field.key) or means_default(field):
            continue
        raw = values.get(field.key)
        if raw is None or not str(raw).strip():
            missing.append(field.key)
    return missing


async def require_complete(db: AsyncSession, cred: m.Credential) -> None:
    """Raise `IncompleteCredential` (422 `credential_incomplete`) when the
    login leaves a required field of its type empty -- for a surface that
    chooses an existing login. A type that is gone is not checked here."""
    from oc8.credentials.registry import CredentialTypeNotFound, get_credential_type

    try:
        cred_type = await get_credential_type(
            db, tenant_id=cred.tenant_id, name=cred.credential_type
        )
    except CredentialTypeNotFound:
        return
    missing = missing_required(cred_type, cred.field_values or {}, cred.secret_refs or {})
    if missing:
        raise IncompleteCredential(missing)


def _secret_ref(credential_id: uuid.UUID, field_key: str) -> str:
    return f"credential/{credential_id}/{field_key}"


#: The secret name a credential's own field is stored under.
secret_ref_for = _secret_ref


def _plain(values: dict[str, Any], secret_keys: set[str]) -> dict[str, Any]:
    """The non-secret values, without blanks around them: a host pasted as
    " mail.gmx.net" reached the bridge as is (live 2026-11-30). A secret is
    never touched -- it may really contain one."""
    return {
        k: v.strip() if isinstance(v, str) else v for k, v in values.items() if k not in secret_keys
    }


async def create_credential(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    name: str,
    credential_type: str,
    field_values: dict[str, Any],
    owner_member_id: uuid.UUID | None = None,
) -> m.Credential:
    cred_type = await get_credential_type(db, tenant_id=tenant_id, name=credential_type)
    secret_keys = {f.key for f in cred_type.fields if f.kind == "password"}
    refuse_urls_without_scheme(cred_type, field_values)
    plain_values = _canonical_lists(
        cred_type,
        _without_blank_choices(
            cred_type, keep_origins(cred_type, _plain(field_values, secret_keys))
        ),
    )
    refuse_unknown_options(cred_type, plain_values)
    # Backfill a non-secret field's TOML-declared `default` when the caller's
    # `field_values` omits it entirely. A `CredentialPicker` create-form only
    # ever shows `field.default` as a placeholder -- it never commits that
    # value into what actually gets submitted unless the user retypes it
    # (frontend/src/components/credential-picker.tsx). Without this, a field
    # left untouched (e.g. s3_api's `region`, pre-filled "us-east-1" and easy
    # to mistake for already-set) silently ends up with NO key at all in
    # `field_values`, and `resolve_credential_field` later raises
    # `CredentialNotFound` -- a misleading error that hides the real cause.
    # Only for a brand-new credential: nothing has been set yet, so a
    # declared default can never clobber a real value the user chose.
    for field in cred_type.fields:
        if field.key in secret_keys or field.key in plain_values:
            continue
        if field.default:
            plain_values[field.key] = field.default
    given_secrets = {k: field_values.get(k) for k in secret_keys}
    missing = missing_required(cred_type, {**plain_values, **given_secrets}, {})
    if missing:
        raise IncompleteCredential(missing)
    await refuse_duplicate_routing(
        db,
        tenant_id=tenant_id,
        credential_type=credential_type,
        values=plain_values,
        owner_member_id=owner_member_id,
    )
    cred = m.Credential(
        tenant_id=tenant_id,
        name=name,
        credential_type=credential_type,
        field_values=plain_values,
        secret_refs={},
        owner_member_id=owner_member_id,
    )
    db.add(cred)
    await db.flush()
    secret_refs: dict[str, str] = {}
    for key in secret_keys:
        value = field_values.get(key)
        if not value:
            continue
        ref = _secret_ref(cred.id, key)
        await store_secret(db, tenant_id=tenant_id, name=ref, value=value, kind="credential")
        secret_refs[key] = ref
    cred.secret_refs = secret_refs
    await db.flush()
    if owner_member_id is not None:
        from oc8.world.own.sources import connected

        await connected(db, cred)
    return cred


async def list_credentials(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_type: str | None = None,
    owner: OwnerFilter = "any",
) -> list[m.Credential]:
    stmt = select(m.Credential).where(m.Credential.tenant_id == tenant_id)
    if credential_type is not None:
        stmt = stmt.where(m.Credential.credential_type == credential_type)
    if owner == "organisation":
        stmt = stmt.where(m.Credential.owner_member_id.is_(None))
    elif owner != "any":
        stmt = stmt.where(m.Credential.owner_member_id == owner)
    rows = (await db.execute(stmt.order_by(m.Credential.name))).scalars().all()
    return list(rows)


async def get_credential(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_id: uuid.UUID,
    owner: OwnerFilter = "any",
) -> m.Credential:
    row = await db.get(m.Credential, credential_id)
    if row is None or row.tenant_id != tenant_id or not _owner_matches(row, owner):
        raise CredentialNotFound(str(credential_id))
    return row


async def update_credential(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_id: uuid.UUID,
    name: str | None = None,
    field_values: dict[str, Any] | None = None,
    owner: OwnerFilter = "any",
) -> m.Credential:
    cred = await get_credential(db, tenant_id=tenant_id, credential_id=credential_id, owner=owner)
    if name is not None:
        cred.name = name
    if field_values is not None:
        cred_type = await get_credential_type(db, tenant_id=tenant_id, name=cred.credential_type)
        secret_keys = {f.key for f in cred_type.fields if f.kind == "password"}
        # Only what this edit changes: a stored address is not re-judged.
        refuse_urls_without_scheme(cred_type, field_values)
        plain_updates = _edit_values(cred_type, cred.field_values, field_values, secret_keys)
        merged = {**cred.field_values, **plain_updates}
        # A blank secret leaves the stored one in place, so only a new
        # non-blank value or an existing ref makes a secret present.
        new_secrets = {k: field_values.get(k) for k in secret_keys if field_values.get(k)}
        missing = missing_required(cred_type, {**merged, **new_secrets}, dict(cred.secret_refs))
        if missing:
            raise IncompleteCredential(missing)
        await refuse_duplicate_routing(
            db,
            tenant_id=tenant_id,
            credential_type=cred.credential_type,
            values=merged,
            owner_member_id=cred.owner_member_id,
            exclude=cred.id,
        )
        account_changed = _account_values(cred_type, merged) != _account_values(
            cred_type, cred.field_values
        )
        cred.field_values = merged
        if account_changed:
            # Any non-secret field may name the account (a host, a user, a
            # tenant) unless its type says otherwise: the login may now reach
            # another one, so whatever listens on it starts afresh. A new
            # secret alone does not.
            # Deliberately broad (the safe direction: never a replay, never a
            # missed new id); the cost is that events which arrived since the
            # last poll, at most one poll interval's worth, are taken into
            # the new baseline and do not fire.
            from oc8.events.sources import LoginTarget, reset_cursors_on_login

            await reset_cursors_on_login(db, LoginTarget("credential", cred.id))
            # The same for what the map holds of its owner's own mails.
            # The login's row first, as its removal locks them.
            from oc8.world.own import gone

            await db.flush()
            await gone.account_changed(db, cred)
        secret_refs = dict(cred.secret_refs)
        for key in secret_keys:
            value = field_values.get(key)
            # Omitted or blank means "leave unchanged" -- a PATCH here never
            # requires re-submitting every secret just to rename a credential.
            if not value:
                continue
            # Always under the login's own name: a ref it does not own (one
            # an older setup wrote) is never overwritten.
            ref = _secret_ref(cred.id, key)
            await store_secret(db, tenant_id=tenant_id, name=ref, value=value, kind="credential")
            secret_refs[key] = ref
        cred.secret_refs = secret_refs
    await db.flush()
    if field_values is not None:
        from oc8.world.sources import login_edited

        await login_edited(db, cred)
    return cred


def edit_changes(
    cred_type: Any, before: dict[str, Any], after: dict[str, Any], sent: dict[str, Any]
) -> list[dict[str, str]]:
    """What an edit changed, for the audit trail: `before` and `after` are the
    stored plain values, `sent` the submitted ones. A choice (a select, an
    `access_list`) is told with its old and new value; any other field by its
    key alone, a new secret included."""
    changes: list[dict[str, str]] = []
    declared = set()
    for field in cred_type.fields:
        declared.add(field.key)
        if field.kind == "password":
            if sent.get(field.key):
                changes.append({"field": field.key})
            continue
        if before.get(field.key) == after.get(field.key):
            continue
        if field.kind in ("select", "access_list"):
            old, new = (str(v.get(field.key) or field.default) for v in (before, after))
            changes.append({"field": field.key, "old": old, "new": new})
        else:
            changes.append({"field": field.key})
    changes += [
        {"field": key}
        for key in sorted((before.keys() | after.keys()) - declared)
        if before.get(key) != after.get(key)
    ]
    return changes


def owns_ref(credential_id: uuid.UUID, ref: str) -> bool:
    """Whether `ref` is a secret name this service creates for the credential
    (`credential/{id}/{field}`). Only such a secret may be overwritten or
    deleted through the credential; any other ref belongs to someone else."""
    return ref.startswith(f"credential/{credential_id}/")


async def delete_credential(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_id: uuid.UUID,
    owner: OwnerFilter = "any",
    force: bool = False,
) -> None:
    """Delete the credential and the secrets only it refers to. Refused with
    `CredentialInUse` while something references it, unless `force`: then an
    agent's fixed choice of it is left naming nothing (the runtime refuses
    rather than picking another login). A data source naming it is never
    overridden, not even with `force` (`CredentialInUse.forceable` False)."""
    cred = await get_credential(db, tenant_id=tenant_id, credential_id=credential_id, owner=owner)
    sources = await data_sources_using(db, tenant_id=tenant_id, credential_id=credential_id)
    if sources:
        raise CredentialInUse([f"data source {name!r}" for name in sources], forceable=False)
    references = await _find_references(db, tenant_id=tenant_id, credential_id=credential_id)
    if references and not force:
        raise CredentialInUse(references)
    if references:
        await db.execute(
            update(m.AgentToolAccess)
            .where(
                m.AgentToolAccess.tenant_id == tenant_id,
                m.AgentToolAccess.credential_id == credential_id,
            )
            .values(credential_id=None)
        )
    # A trigger polling this login stops; its target goes with the row
    # (ON DELETE SET NULL) and nothing would poll it again.
    from oc8.events.sources import LoginTarget, disable_triggers_on_login

    await disable_triggers_on_login(db, tenant_id, LoginTarget("credential", credential_id))
    from oc8.world.sources import login_removed

    await login_removed(db, cred)
    refs = [ref for ref in dict(cred.secret_refs or {}).values() if owns_ref(cred.id, ref)]
    from oc8.connections.revoke import close_sessions_after_commit

    # The pooled bridge sessions started with it, and its owner's, hold its
    # secret: closed once the delete commits.
    close_sessions_after_commit(db, login_id=cred.id, member_id=cred.owner_member_id)
    await db.delete(cred)
    await db.flush()
    await delete_unshared_secrets(db, tenant_id=tenant_id, refs=refs)


async def delete_unshared_secrets(db: AsyncSession, *, tenant_id: uuid.UUID, refs: Any) -> None:
    """Delete the secrets behind `refs` that no remaining credential of the
    tenant still refers to; a secret already gone is fine. Call after the
    referring credential row is gone, with only the refs it owned
    (`owns_ref`)."""
    wanted = set(refs)
    if not wanted:
        return
    still_used: set[str] = set()
    for row_refs in (
        await db.execute(
            select(m.Credential.secret_refs).where(m.Credential.tenant_id == tenant_id)
        )
    ).scalars():
        still_used.update((row_refs or {}).values())
    for ref in sorted(wanted - still_used):
        try:
            await delete_secret(db, tenant_id=tenant_id, ref=ref)
        except SecretNotFound:
            continue


async def data_sources_using(
    db: AsyncSession, *, tenant_id: uuid.UUID, credential_id: uuid.UUID
) -> list[str]:
    """The names of the live data sources whose config names the credential."""
    sources = (
        (
            await db.execute(
                select(m.DataSource).where(
                    m.DataSource.tenant_id == tenant_id, m.DataSource.deleted_at.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )
    wanted = str(credential_id)
    return [s.name for s in sources if (s.config or {}).get("credential") == wanted]


async def _find_references(
    db: AsyncSession, *, tenant_id: uuid.UUID, credential_id: uuid.UUID
) -> list[str]:
    """Named references to a credential, checked before allowing deletion.

    Task 12 adds the first check here: a DataSource whose config names this
    credential (the unified credentials framework's `s3_source` migration,
    `capas/s3_source/connector/connector.py`). Also counted: an agent's
    fixed choice (`AgentToolAccess.credential_id`), a login connection
    (`McpConnection.credential_id`) and the departments it is enabled for.

    Task 13 (telegram_approvals) investigated adding a CapaInstallation check
    here and concluded none is needed for THIS migration's shape: a setup
    field of kind="credential" is resolved-and-copied by configure_plugin
    (Task 7) at submit time -- the resolved plaintext lands under the
    plugin's own fixed `secret_ref` in the secret store, and the
    CapaInstallation row itself never stores the raw credential id anywhere.
    There is therefore nothing to look up here for a plugin shaped like
    telegram_approvals. A future credential_type consumed by a field that
    DOES persist the raw credential id (rather than resolving it
    immediately) would need a real check added here, following the same
    pattern as the DataSource check above -- this function remains the
    single place to extend when that happens.
    """
    references: list[str] = [
        f"data source {name!r}"
        for name in await data_sources_using(db, tenant_id=tenant_id, credential_id=credential_id)
    ]
    agents = await db.scalar(
        select(func.count())
        .select_from(m.AgentToolAccess)
        .where(
            m.AgentToolAccess.tenant_id == tenant_id,
            m.AgentToolAccess.credential_id == credential_id,
        )
    )
    if agents:
        references.append(f"{agents} agent(s)")
    connections = (
        await db.execute(
            select(m.McpConnection.name).where(
                m.McpConnection.tenant_id == tenant_id,
                m.McpConnection.credential_id == credential_id,
            )
        )
    ).scalars()
    references.extend(f"connection {name!r}" for name in connections)
    departments = await db.scalar(
        select(func.count())
        .select_from(m.CredentialDepartment)
        .where(
            m.CredentialDepartment.tenant_id == tenant_id,
            m.CredentialDepartment.credential_id == credential_id,
        )
    )
    if departments:
        references.append(f"{departments} department(s)")
    return references


async def resolve_credential_field(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_id: uuid.UUID,
    field_key: str,
    owner: OwnerFilter = "any",
) -> str:
    """Raises `CredentialNotFound` when the credential ROW itself does not
    exist for this tenant, or `CredentialFieldNotSet` when it exists but
    `field_key` was never given a value (e.g. an optional field left blank)
    -- two different failure modes a caller needs to tell apart to report an
    accurate error (design note from Task 4's review, confirmed live by
    Task 15's E2E pass: a blank optional `endpoint` on an otherwise-valid S3
    credential must not be reported as "credential not found")."""
    cred = await get_credential(db, tenant_id=tenant_id, credential_id=credential_id, owner=owner)
    ref = cred.secret_refs.get(field_key)
    if ref is not None:
        return await resolve_secret(db, tenant_id=tenant_id, ref=ref)
    value = cred.field_values.get(field_key)
    if value is None:
        raise CredentialFieldNotSet(cred.name, field_key)
    return str(value)


def _origin(url: str) -> str:
    """`scheme://host[:port]` of `url`; a value that is no absolute URL is
    left as it is for the URL check to refuse."""
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return url
    return f"{parts.scheme}://{parts.netloc}"


def keep_origins(cred_type: Any, values: dict[str, Any]) -> dict[str, Any]:
    """`values` with each `origin_only` field cut down to its origin."""
    fields = {f.key for f in cred_type.fields if f.kind == "url" and f.origin_only}
    return {
        key: _origin(value.strip()) if key in fields and isinstance(value, str) else value
        for key, value in values.items()
    }


def _guard_url_fields(cred_type: Any, values: dict[str, str]) -> None:
    """Refuse an address field that points at an internal or non-http target,
    before any validator makes a connection with it: `url` fields as URLs, a
    field named `host` (database, SMTP) as a bare host."""
    for field in cred_type.fields:
        value = values.get(field.key)
        if not value or not field_shown(field, values, cred_type.fields):
            continue
        try:
            if field.kind == "url":
                guard_outbound_url(value)
            elif field.key == "host":
                guard_outbound_host(value)
        except OutboundBlocked as exc:
            raise CredentialCheckFailed(
                None, reason="unreachable", internal=f"unreachable: {exc}"
            ) from exc


async def _load_validator(
    db: AsyncSession, *, tenant_id: uuid.UUID, credential_type: str, cred_type: Any
) -> Any:
    """The type's own `validate_entry_point`. A core-owned type resolves it
    via a plain dotted import; a Capa-owned type's entry point names a module
    path relative to the owning plugin's folder, found through
    `find_credential_type_owner` (matching the DECLARED type name)."""
    discovered = await find_credential_type_owner(
        db, tenant_id=tenant_id, credential_type=credential_type
    )
    if discovered is not None and discovered.trust in TRUSTED:
        return import_entry_point(discovered.path, cred_type.validate_entry_point)
    module_path, _, attr = cred_type.validate_entry_point.partition(":")
    return getattr(importlib.import_module(module_path), attr)


async def _load_owner_validator(owner: DiscoveredPlugin, cred_type: Any) -> Any:
    """The type's `validate_entry_point`, from a plugin found on disk that need
    not be installed (`check_system_values`). Only a trusted plugin's code is
    imported; the entry point names a module relative to the plugin's folder."""
    if owner.trust not in TRUSTED:
        raise PermissionError(f"{owner.name} is not a trusted plugin")
    return import_entry_point(owner.path, cred_type.validate_entry_point)


#: Longest label a validator may answer with.
CHECK_LABEL_MAX = 80


def check_label(answer: Any) -> str | None:
    """What a validator answered, as the short label shown with a passed
    check ("signed in as ..."): a string, on one line, without characters
    that do not print, cut at `CHECK_LABEL_MAX`. Anything else is no label.
    It is the far system's word for the login -- shown, never trusted."""
    if not isinstance(answer, str):
        return None
    text = " ".join("".join(c if c.isprintable() else " " for c in answer).split())
    return text[:CHECK_LABEL_MAX] or None


async def _refusal_of(
    load: Callable[[], Awaitable[Any]], values: dict[str, str], refused: CredentialCheckFailed
) -> CredentialCheckFailed:
    """What to say about an address the guard refused: the validator's words,
    when it declares an `address_refused` keyword, else `refused` as it is. It
    is called with `address_refused=True` to raise them and must not connect
    to anything; whatever else it does, the address stays refused. It is not
    told why: that a name does not exist, or leads inside, is not to be told
    apart by whoever typed it in."""
    try:
        validate = await load()
        if "address_refused" in inspect.signature(validate).parameters:
            await validate(values, address_refused=True)
    except CredentialCheckFailed as worded:
        return worded
    except Exception as exc:
        logger.warning("no words for a refused address: %s", type(exc).__name__)
    return refused


async def _loaded(load: Callable[[], Awaitable[Any]]) -> Callable[[], Awaitable[Any]]:
    """`load` done now, with its result or its error for later."""
    found: Any = None
    failed: Exception | None = None
    try:
        found = await load()
    except Exception as exc:
        failed = exc

    async def again() -> Any:
        if failed is not None:
            raise failed
        return found

    return again


async def _run_validate(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_type: str,
    cred_type: Any,
    values: dict[str, str],
    owner: DiscoveredPlugin | None = None,
    log_text: bool = True,
    within_s: float | None = None,
    ends_session: bool = False,
) -> str | None:
    """Run the type's validator (`owner`: the plugin on disk that declares the
    type, when it is not installed). Raises CredentialCheckFailed only. A
    validator may return a short label for the login it checked (the
    account's or bot's name, `check_label`); most return nothing. A
    validator that declares a `tenant_id` keyword is told whose login it
    checks, so it can compare it with the organisation's other logins. One
    that declares `address_refused` words that refusal (`_refusal_of`).
    `log_text` False: an unexpected error is logged by its type alone.
    `within_s`: the most the far side may take; then TimeoutError, which says
    nothing about the login. `ends_session`: see `test_credential`."""
    if not cred_type.validate_entry_point:
        return None

    until = None if within_s is None else asyncio.get_running_loop().time() + within_s

    async def load() -> Any:
        if owner is not None:
            return await _load_owner_validator(owner, cred_type)
        return await _load_validator(
            db, tenant_id=tenant_id, credential_type=credential_type, cred_type=cred_type
        )

    loading: Callable[[], Awaitable[Any]] = load
    if ends_session:
        loading = await _loaded(load)
        await db.commit()
    try:
        async with asyncio.timeout_at(until):
            await asyncio.to_thread(_guard_url_fields, cred_type, values)
    except CredentialCheckFailed as refused:
        worded = await _refusal_of(loading, values, refused)
        if worded is refused:
            raise
        raise worded from refused
    limit = asyncio.timeout_at(until)
    try:
        validate = await loading()
        whose = (
            {"tenant_id": tenant_id}
            if "tenant_id" in inspect.signature(validate).parameters
            else {}
        )
        async with limit:
            return check_label(await validate(values, **whose))
    except CredentialCheckFailed:
        raise
    except Exception as exc:
        if limit.expired():
            raise
        # Anything the validator did not word itself (a plain ValueError
        # included) can carry upstream text or an internal address: log it,
        # show nothing but the class of failure.
        said = repr(exc) if log_text else type(exc).__name__
        logger.warning("credential check %s failed: %s", credential_type, said)
        raise CredentialCheckFailed(
            None, reason=reason_for_exception(exc), internal=f"{type(exc).__name__}: {exc}"
        ) from exc


async def check_credential_values(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_type: str,
    field_values: dict[str, Any],
    credential_id: uuid.UUID | None = None,
) -> str | None:
    """Validate values that are not stored ("Verbindung prüfen"). Raises
    CredentialCheckFailed; stores nothing. Returns the validator's label for
    the login, when it gave one.

    `credential_id`: the values are an edit of that stored login (the caller
    has checked the person may use it). As saving the edit would, a field
    the form does not send keeps its stored value and a blank secret keeps
    the stored secret -- the edit form never holds it. An address without
    https:// is refused here as saving refuses it (`UrlWithoutScheme`)."""
    cred_type = await get_credential_type(db, tenant_id=tenant_id, name=credential_type)
    refuse_urls_without_scheme(cred_type, field_values)
    if credential_id is not None:
        field_values = await _edited_values(
            db,
            tenant_id=tenant_id,
            credential_id=credential_id,
            cred_type=cred_type,
            field_values=field_values,
        )
    else:
        refuse_unknown_options(cred_type, field_values)
    values = collect_required_values(cred_type, field_values)
    return await _run_validate(
        db, tenant_id=tenant_id, credential_type=credential_type, cred_type=cred_type, values=values
    )


async def check_system_values(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_type: str,
    field_values: dict[str, Any],
    owner: DiscoveredPlugin | None,
) -> str | None:
    """`check_credential_values` for a system that may not be installed yet.
    With `owner` -- the plugin on disk -- the type's spec comes from its
    manifest and its validator from its folder, so nothing needs to be
    installed or enabled; without, it is `check_credential_values`. Never takes
    a stored login: nothing but the given values is sent anywhere."""
    if owner is None:
        return await check_credential_values(
            db, tenant_id=tenant_id, credential_type=credential_type, field_values=field_values
        )
    manifest = parse_manifest(owner.manifest or {})
    cred_type = next((t for t in manifest.credential_types if t.name == credential_type), None)
    if cred_type is None:
        raise CredentialTypeNotFound(credential_type)
    refuse_urls_without_scheme(cred_type, field_values)
    refuse_unknown_options(cred_type, field_values)
    values = collect_required_values(cred_type, field_values)
    return await _run_validate(
        db,
        tenant_id=tenant_id,
        credential_type=credential_type,
        cred_type=cred_type,
        values=values,
        owner=owner,
    )


class StoredSecretNeedsSameAccount(ValueError):
    """A check of an edited login left a secret blank (use the stored one)
    while it changed a non-secret value -- an address, a database, a user.
    The stored secret is only ever sent where the login already sends it:
    otherwise a person could point the check at a server of their own and
    read the secret off it. `fields` names the secret keys to type again."""

    def __init__(self, fields: list[str]) -> None:
        self.fields = fields
        super().__init__(f"enter again to check changed values: {', '.join(fields)}")


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


async def _edited_values(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_id: uuid.UUID,
    cred_type: Any,
    field_values: dict[str, Any],
) -> dict[str, Any]:
    """`field_values` over the stored login, by `update_credential`'s rules:
    a field not sent keeps its stored value, a blank secret the stored one --
    the latter only while every non-secret value that may name the account is
    the stored one (`StoredSecretNeedsSameAccount` otherwise)."""
    cred = await get_credential(db, tenant_id=tenant_id, credential_id=credential_id)
    secret_keys = {f.key for f in cred_type.fields if f.kind == "password"}
    stored = dict(cred.field_values or {})
    sent = _edit_values(cred_type, stored, field_values, secret_keys)
    changed = [
        key
        for key, value in _account_values(cred_type, sent).items()
        if key not in secret_keys and _text(value) != _text(stored.get(key))
    ]
    merged: dict[str, Any] = {**stored, **sent}
    kept = sorted(
        key for key in secret_keys if not _text(field_values.get(key)) and key in cred.secret_refs
    )
    if kept and changed:
        raise StoredSecretNeedsSameAccount(kept)
    for key in secret_keys:
        if _text(field_values.get(key)):
            merged[key] = field_values[key]
        elif key in kept:
            merged[key] = await resolve_credential_field(
                db, tenant_id=tenant_id, credential_id=credential_id, field_key=key
            )
    return merged


def collect_required_values(cred_type: Any, field_values: dict[str, Any]) -> dict[str, str]:
    """Trimmed values with declared defaults filled in; a required field left
    empty raises CredentialCheckFailed (reason "invalid")."""
    values: dict[str, str] = {}
    for field in cred_type.fields:
        if not field_shown(field, values, cred_type.fields):
            continue
        raw = field_values.get(field.key)
        value = str(raw).strip() if raw is not None else ""
        if not value and field.default:
            value = field.default
        if value:
            values[field.key] = value
        elif field.required:
            raise CredentialCheckFailed(f"{field.label} is required", reason="invalid")
    return _canonical_lists(cred_type, keep_origins(cred_type, values))


async def test_credential(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    credential_id: uuid.UUID,
    owner: OwnerFilter = "any",
    log_text: bool = True,
    within_s: float | None = None,
    record: bool = True,
    ends_session: bool = False,
) -> str | None:
    """Raises on failure; on success, records last_tested_at/last_test_ok
    and returns the validator's label for the login, when it gave one.
    `log_text`, `within_s`: see `_run_validate`; a check that took too long is
    not recorded, nor any when `record` is False: writing it locks the row until
    the caller's transaction ends. `ends_session`: commit before the far side is
    asked, so that nothing is held meanwhile; for a session that is the check's own,
    and only without `record`."""
    if ends_session and record:
        raise ValueError("a check that ends the session cannot record its result")

    async def note(ok: bool) -> None:
        if record:
            cred.last_tested_at = dt.datetime.now(tz=dt.UTC)
            cred.last_test_ok = ok
            if ok:
                cred.refused_at = None
            await db.flush()

    cred = await get_credential(db, tenant_id=tenant_id, credential_id=credential_id, owner=owner)
    cred_type = await get_credential_type(db, tenant_id=tenant_id, name=cred.credential_type)
    if not cred_type.validate_entry_point:
        await note(True)
        return None
    values: dict[str, str] = {}
    for field in cred_type.fields:
        if not field_shown(field, values, cred_type.fields):
            continue
        try:
            values[field.key] = await resolve_credential_field(
                db, tenant_id=tenant_id, credential_id=credential_id, field_key=field.key
            )
        except CredentialFieldNotSet:
            if means_default(field):
                values[field.key] = field.default
                continue
            if field.required:
                raise
            # An optional field left blank (e.g. s3_api's `endpoint`, "leave
            # empty for AWS") is a complete, valid credential -- just omit it
            # from `values` so the entry point's own `values.get(key,
            # default)` convention (see capas/s3_source/credential.py's
            # `validate_s3`) applies, the same way the connector itself
            # already tolerates it not being in `config`.
            continue
        if means_default(field) and not values[field.key].strip():
            values[field.key] = field.default
    try:
        try:
            values = _canonical_lists(cred_type, values)
        except InvalidAccessList as exc:
            # Stored before the type changed: a failed test, not a refused one.
            raise CredentialCheckFailed(str(exc), reason="invalid") from exc
        label = await _run_validate(
            db,
            tenant_id=tenant_id,
            credential_type=cred.credential_type,
            cred_type=cred_type,
            values=values,
            log_text=log_text,
            within_s=within_s,
            ends_session=ends_session,
        )
    except CredentialCheckFailed:
        await note(False)
        raise
    await note(True)
    return label
