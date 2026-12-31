"""Restoring a company from an archive (design doc §5).

The order of operations IS the design, and it runs in one caller-owned
transaction (see `restore_from_archive`'s docstring): validate, decrypt any
secrets BEFORE anything is deleted, delete every in-scope table's rows for
the target tenant in reverse dependency order, insert the archive's rows in
forward dependency order with `tenant_id` rewritten, update the
organization's display fields, re-store the decrypted secrets, and append
one audit event.

Never commits: the Postgres RLS GUC (`app.tenant_id`) is transaction-local,
so a mid-service commit would unbind it for every statement after -- in the
one function that deletes whole tables. This module only `execute`s and
`flush`es, matching the rule already stated in `oc8.secrets.service`; the
caller (the API endpoint) owns the transaction boundary.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from operator import itemgetter
from typing import Any

from sqlalchemy import delete, func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.auth.principal import Principal
from oc8.backup.archive import current_alembic_revision, excluded_for_manifest
from oc8.backup.at_rest import AtRest
from oc8.backup.directory import ADDED_TO, as_kept, was_fetched
from oc8.backup.errors import BackupError
from oc8.backup.given_up import given_up, remove_logins
from oc8.backup.oscar import OSCAR_CHATS
from oc8.backup.reader import parse_archive
from oc8.backup.secrets_envelope import decrypt_secrets
from oc8.backup.serialization import deserialize_row
from oc8.backup.tables import dependency_order, exported_tables, table_by_name
from oc8.connections.blocked import GONE_SETTING, after_restore, before_restore
from oc8.departments.personal import announce_departure_after_commit
from oc8.directory.hiding import one_at_a_time, settle
from oc8.directory.source import fetched_people, forget, note_change_over
from oc8.secrets.service import store_secret
from oc8.world.touches import forget_backfill


@dataclass
class RestorePreview:
    manifest: dict[str, Any]
    table_counts: dict[str, dict[str, int]]
    has_secrets: bool
    problems: list[str]
    #: Messenger links, own logins and standing permissions ended since (`backup.given_up`).
    links_left_out: int
    logins_left_out: int
    permissions_left_out: int


async def preview_restore(
    db: AsyncSession, *, tenant_id: uuid.UUID, archive_bytes: bytes
) -> RestorePreview:
    """Read-only look at what a restore would do: per-table archive vs.
    current row counts, whether the archive carries secrets, and every
    problem `parse_archive` can report without raising (`strict=False`).
    Writes nothing."""
    current_revision = await current_alembic_revision(db)
    parsed, problems = parse_archive(archive_bytes, current_revision=current_revision, strict=False)
    counts: dict[str, dict[str, int]] = {}
    for name in exported_tables():
        if name == ADDED_TO:
            continue
        table = table_by_name(name)
        current = (
            await db.execute(
                select(func.count()).select_from(table).where(table.c.tenant_id == tenant_id)
            )
        ).scalar_one()
        archive_count = len(parsed.tables.get(name, []))
        if archive_count or current:
            counts[name] = {"archive": archive_count, "current": current}
    # The archive says how many rows it has of each table.
    told = {name: of for name, of in parsed.manifest.get("tables", {}).items() if name != ADDED_TO}
    # Where a server led is told to nobody.
    shown = {key: value for key, value in parsed.manifest.items() if key != GONE_SETTING}
    # One that cannot be restored may lack what is asked of its rows.
    ended = await given_up(db, tenant_id, {} if problems else parsed.tables)
    return RestorePreview(
        manifest={**shown, "tables": told},
        table_counts=counts,
        has_secrets=parsed.secrets_ciphertext is not None,
        problems=problems,
        links_left_out=len(ended.links),
        logins_left_out=ended.logins_left_out,
        permissions_left_out=ended.permissions_left_out,
    )


@dataclass
class RestoreResult:
    tables: dict[str, int]
    secrets_restored: int
    excluded: list[str]
    #: Entries typed into the directory whose name nobody could be told by.
    directory_left_out: int
    #: Messenger links, own logins and standing permissions ended since (`backup.given_up`).
    links_left_out: int
    logins_left_out: int
    permissions_left_out: int
    #: Names of those who are in the organisation again and were not before.
    members_back: list[str]
    #: What was under way and came back as ended (`backup.at_rest`).
    requests_expired: int
    runs_ended: int


async def _members(db: AsyncSession, tenant_id: uuid.UUID) -> set[uuid.UUID]:
    member = m.OrgMember
    here = (member.tenant_id == tenant_id, member.deleted_at.is_(None))
    return set(await db.scalars(select(member.id).where(*here)))


async def restore_from_archive(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    archive_bytes: bytes,
    passphrase: str | None,
    actor_type: str,
    actor_id: uuid.UUID | None,
    principal: Principal | None = None,
) -> RestoreResult:
    """Replace `tenant_id`'s data with the archive's, in one transaction.
    Never commits -- see the module docstring. Raises `BackupError` (or a
    subclass, e.g. `WrongPassphrase`) on any problem, and raises before any
    row has been touched wherever that is possible (validation, passphrase)."""
    current_revision = await current_alembic_revision(db)
    parsed, _ = parse_archive(archive_bytes, current_revision=current_revision, strict=True)

    # Decrypt BEFORE any delete (design doc §8): a typo'd passphrase must
    # fail loudly with the company still completely intact, not after it has
    # already been erased.
    decrypted_secrets: dict[str, str] = {}
    if parsed.secrets_ciphertext is not None:
        if not passphrase:
            raise BackupError("archive contains secrets.json but no passphrase was given")
        decrypted_secrets = decrypt_secrets(
            parsed.secrets_ciphertext, passphrase, parsed.manifest["secrets"]
        )

    tables = exported_tables()
    order = await dependency_order(db, tables)

    # DELETE every in-scope table's rows for this tenant, parents last (reverse
    # dependency order): a child row referencing a not-yet-deleted parent is
    # fine, but the delete must never leave a dangling FK the other way round.
    # No table needs skipping here: everything migration 0001 marks immutable
    # is already out of `exported_tables()` (see EXCLUDED_TABLES), because a
    # table the app may not DELETE cannot be replaced, only merged into.
    await one_at_a_time(db, tenant_id)
    systems_before = await before_restore(db, tenant_id)
    fetched_before = await fetched_people(db, tenant_id)
    ended = await given_up(db, tenant_id, parsed.tables)
    members_before = await _members(db, tenant_id)
    at_rest = AtRest.of(parsed.tables)
    for name in reversed(order):
        if name == ADDED_TO:
            continue
        table = table_by_name(name)
        await db.execute(delete(table).where(table.c.tenant_id == tenant_id))

    # INSERT the archive's rows, parents first (forward dependency order),
    # with tenant_id rewritten to the target and every id carried over
    # verbatim -- see the module docstring: every id is a UUID, so an archive
    # from elsewhere cannot collide, and the delete above means an archive of
    # THIS company cannot collide with its own older rows either.
    rows_written: dict[str, int] = {}
    directory_left_out = 0
    for name in order:
        table = table_by_name(name)
        payload = []
        for raw in parsed.tables.get(name, []):
            row = deserialize_row(table, raw)
            row["tenant_id"] = tenant_id
            if name == "agent_run":
                # A restored run's evidence folder does not exist on this
                # instance (design doc §2.3: evidence is a blob, never a
                # row) -- force the bookkeeping to match reality rather than
                # carrying over a stale 'present'/'archived'/'reduced'.
                row["evidence_state"] = "none"
            elif name == "agent":
                # Only the upgrade gives agents a review, never an archive: a
                # date from it would lift the data rights here.
                row["data_rights_review_until"] = None
            elif name == "directory_person":
                if was_fetched(row):
                    continue
                kept = as_kept(row)
                if kept is None:
                    directory_left_out += 1
                    continue
                row = kept
            elif ended.leaves_out(name, row):
                continue
            row.update(ended.of_today(name, row))
            at_rest.end(name, row)
            payload.append(row)
        payload.extend(ended.kept.get(name, ()))
        # A number the database gives out (`run_input.seq`) cannot be set: the
        # rows get new ones, in the order of their old ones.
        for column in (c.name for c in table.columns if c.identity is not None):
            payload.sort(key=itemgetter(column))
            for row in payload:
                del row[column]
        if payload and name == ADDED_TO:
            known = pg_insert(table).on_conflict_do_nothing(constraint="uq_directory_hidden_key")
            await db.execute(known, payload)
        elif payload:
            await db.execute(insert(table), payload)
        if name != ADDED_TO:
            rows_written[name] = len(payload)

    await db.flush()
    # As when a member is removed: what they have open gets nothing more.
    for gone in members_before - await _members(db, tenant_id):
        announce_departure_after_commit(db, tenant_id, gone)
    await remove_logins(db, tenant_id, ended)
    await at_rest.after(db, tenant_id)
    await settle(db, tenant_id)
    # Whoever was fetched went, and a reading that is under way must not write.
    await forget(db, tenant_id)
    await note_change_over(db, tenant_id, known_before=fetched_before)

    # This instance's own identity and licensing are not the archive's to
    # set -- only the display fields move.
    organization = await db.get(m.Organization, tenant_id)
    if organization is None:
        raise BackupError(f"no organization found for tenant {tenant_id}")
    organization.name = parsed.manifest["source"]["name"]
    organization.region = parsed.manifest["source"]["region"]

    await db.flush()
    came_back = await after_restore(db, tenant_id, systems_before, parsed.manifest)

    # They went with the connections, and are made from the restored runs again.
    await forget_backfill(db, tenant_id)

    # Re-encrypt each decrypted secret under the TARGET tenant's own DEK.
    # An archive with no secrets leaves this loop empty, and `secret`/
    # `tenant_dek` were never touched by the deletes above (they are not in
    # `exported_tables()`) -- so the target's existing secrets survive
    # untouched exactly when the archive carries none.
    secrets_restored = 0
    for name, value in decrypted_secrets.items():
        if name in ended.secrets:
            continue
        await store_secret(db, tenant_id=tenant_id, name=name, value=value)
        secrets_restored += 1

    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type=actor_type,
        actor_id=actor_id,
        category="backup",
        action="restore",
        # Without this, `resolve_responsible` cannot see a human here and
        # files the event under the tenant -- so the audit log for the single
        # most destructive action in the product would not name who did it.
        principal=principal,
        resource={
            "source_tenant_id": parsed.manifest["source"]["tenant_id"],
            "source_slug": parsed.manifest["source"]["slug"],
            "source_created_at": parsed.manifest["created_at"],
            "tables": rows_written,
            "secrets_restored": secrets_restored,
            "links_left_out": len(ended.links),
            "logins_left_out": ended.logins_left_out,
            "permissions_left_out": ended.permissions_left_out,
            "members_back": sorted(ended.back),
            "requests_expired": at_rest.requests,
            "runs_ended": at_rest.runs,
            # Those the archive blocks and the list of today did not.
            "blocked_systems": sorted(came_back),
        },
    )

    # Same archive-aware list the manifest itself carries (design doc §2.2,
    # §2.3, §9's "the restore must be honest about what it did not restore"):
    # `secret`/`tenant_dek` drop out of it exactly when THIS archive carried
    # `secrets.json` -- reaching this line with `parsed.secrets_ciphertext is
    # not None` means `decrypt_secrets` above already succeeded (a bad
    # passphrase raises before any of this runs), so the credentials really
    # did travel and it would be self-contradictory to report them as "not
    # restored" beside a `secrets_restored` count above zero.
    # An archive from before the chats with Oscar stayed out does not say so,
    # and brought them back.
    excluded = excluded_for_manifest(
        secrets_included=parsed.secrets_ciphertext is not None,
        oscar_chats_included=OSCAR_CHATS not in parsed.manifest.get("excluded", ()),
    )
    return RestoreResult(
        tables=rows_written,
        secrets_restored=secrets_restored,
        excluded=excluded,
        directory_left_out=directory_left_out,
        links_left_out=len(ended.links),
        logins_left_out=ended.logins_left_out,
        permissions_left_out=ended.permissions_left_out,
        members_back=sorted(ended.back.values(), key=str.casefold),
        requests_expired=at_rest.requests,
        runs_ended=at_rest.runs,
    )
