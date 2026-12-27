"""Taking a new reading for the one before, and what the backup has of the directory."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from oc8 import models as m
from oc8.backup.service import restore_from_archive
from oc8.directory.store import FetchedPerson, replace_fetched
from tests.backup.test_oscar_chats_stay_out import _export, _read
from tests.backup.test_restore_service import _kek  # noqa: F401
from tests.conftest import AppSessionFactory
from tests.directory.rows import Firm, firm

pytestmark = pytest.mark.asyncio

ANNA = "anna@acme.test"
BEN = "ben@acme.test"


async def _read_in(acme: Firm, *persons: FetchedPerson) -> None:
    async with acme.app_session(acme.tenant) as db:
        await replace_fetched(db, acme.tenant, "microsoft", persons)


async def _rows(acme: Firm) -> dict[str, m.DirectoryPerson]:
    async with acme.app_session(acme.tenant) as db:
        return {row.there: row for row in await db.scalars(select(m.DirectoryPerson))}


async def test_a_reading_replaces_the_one_before(
    acme: Firm, app_session: AppSessionFactory
) -> None:
    other = await firm(app_session)
    await other.fetched("Theirs", there="1")
    await acme.entry("Typed", there="1")
    anna = await acme.member("Anna")
    await _read_in(
        acme,
        FetchedPerson("1", "Anna  Klein", "Sales", "Lead", ANNA.upper(), anna),
        FetchedPerson("2", "Ben", "IT"),
        FetchedPerson("3", " "),
    )
    assert await acme.shown() == [
        ("Anna Klein", "Sales", "Lead"),
        ("Ben", "IT", None),
        ("Typed", None, None),
    ]
    await _read_in(acme, FetchedPerson("1", "Anna Maier", "x" * 300))
    names = [(name, len(department or "")) for name, department, _ in await acme.shown()]
    assert names == [("Anna", 0), ("Anna Maier", 200), ("Typed", 0)]
    await _read_in(acme)
    assert await acme.shown() == [("Anna", None, None), ("Typed", None, None)]
    assert await other.shown() == [("Theirs", None, None)]


async def test_who_was_hidden_stays_so(acme: Firm) -> None:
    await acme.member("Anna", ANNA)
    await acme.fetched("Anna Klein", there="1", mail=ANNA, department="Sales", hidden=True)
    again = FetchedPerson("1", "Anna Maier", mail=ANNA)
    await _read_in(acme, again)
    assert await acme.shown() == []
    # Gone from there, but still a member, and back again.
    await _read_in(acme)
    assert await acme.shown() == []
    row = (await _rows(acme))["1"]
    assert (row.name, row.department, row.hidden) == (None, None, True)
    await _read_in(acme, again)
    assert await acme.shown() == []


async def test_what_the_table_takes(acme: Firm) -> None:
    for wrong in (
        {"name": None},
        {"name": None, "hidden": True},
        {"name": None, "source": "microsoft"},
        {"name": "x" * 201},
        {"name": "Anna", "source": "google"},
        {"name": "Anna", "department": ""},
    ):
        with pytest.raises(IntegrityError):
            await acme.entry(wrong.pop("name"), **wrong)  # type: ignore[arg-type]
    await acme.entry("Anna", there="1")
    with pytest.raises(IntegrityError):
        await acme.entry("Anna", there="1")
    await acme.fetched("Anna", there="1")


async def test_a_deleted_member_leaves_the_entry(acme: Firm) -> None:
    anna = await acme.member("Anna")
    await acme.entry("Anna Klein", member_id=anna)
    async with acme.app_session(acme.tenant) as db:
        await db.execute(text("DELETE FROM org_member WHERE id = :id"), {"id": anna})
    assert await acme.shown() == [("Anna Klein", None, None)]


async def test_backed_up_is_what_was_typed_and_who_is_hidden(
    acme: Firm, app_session: AppSessionFactory
) -> None:
    await acme.member("Anna", ANNA)
    await acme.member("Ben", BEN)
    await acme.entry("Carl", there="c", department="Sales", job_title="Lead")
    await acme.entry("Dora", there="d", hidden=True)
    await acme.entry("Benjamin", there="b", mail=BEN)
    await acme.fetched("FETCHED Anna", there="1", mail=ANNA, department="FETCHED", hidden=True)
    await acme.fetched("FETCHED Emil", there="2", mail="FETCHED@acme.test", hidden=True)
    await acme.fetched("FETCHED Ben", there="3", mail=BEN, department="FETCHED")
    assert len(await acme.shown()) == 2

    data = await _export(app_session, acme.tenant)
    _, tables = _read(data)
    kept: list[dict[str, Any]] = tables["directory_person"]
    assert "FETCHED" not in str(tables)
    assert {(row["there"], row["name"], row["hidden"]) for row in kept} == {
        ("c", "Carl", False),
        ("d", "Dora", True),
        ("b", "Benjamin", False),
        ("1", None, True),
        ("2", None, True),
    }

    async with acme.app_session(acme.tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=acme.tenant,
            archive_bytes=data,
            passphrase=None,
            actor_type="operator",
            actor_id=uuid.uuid4(),
        )
    shown = [("Benjamin", None, None), ("Carl", "Sales", "Lead")]
    assert await acme.shown() == shown
    # Fetched again, and nobody who was hidden is back.
    await _read_in(
        acme,
        FetchedPerson("1", "Anna", mail=ANNA),
        FetchedPerson("2", "Emil"),
        FetchedPerson("3", "Ben", "IT", mail=BEN),
    )
    assert await acme.shown() == [("Ben", "IT", None), shown[1]]
