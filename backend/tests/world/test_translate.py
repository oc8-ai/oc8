"""What a fetched record becomes, by the shipped declaration."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest

from oc8.world.contract import EntityDecl
from oc8.world.sources import mapped
from oc8.world.translate import LinkTo, Unreadable, as_id, translate
from tests.data_rights.rights import odoo
from tests.world.source import MARKER

AT = "2026-03-04T05:06:07+00:00"


@pytest.fixture
def decls(shipped_capas: None) -> dict[str, EntityDecl]:
    found = mapped(odoo(uuid.uuid4()))
    assert found is not None
    return found[1].entities


def of(decl: EntityDecl, **fields: Any) -> dict[str, Any]:
    empty = dict.fromkeys(decl.fields, False)
    return {**empty, "id": 7, "name": "Solar21", decl.changed: AT, decl.created: AT, **fields}


def test_a_company(decls: dict[str, EntityDecl]) -> None:
    decl = decls["res.partner"]
    t = translate(
        decl,
        of(
            decl,
            is_company=True,
            active=True,
            vat="de 811.234.565",
            email="Info@Solar21.DE",
            website="https://www.Solar21.de/kontakt",
            country_id=[57, "Germany"],
            city="Bonn",
        ),
    )
    assert (t.ref["record_id"], t.ref["kind"], t.ref["name"]) == ("7", "company", "Solar21")
    assert t.ref["changed_there"] == dt.datetime(2026, 3, 4, 5, 6, 7, tzinfo=dt.UTC)
    assert t.ref["archived"] is False
    assert t.ref["facts"] == {"function": None, "city": "Bonn", "country_id": "Germany"}
    assert t.keys == {"vat": "DE811234565", "mail": "info@solar21.de", "domain": "solar21.de"}
    assert not t.waits


def test_an_address_is_only_part_of_its_company(decls: dict[str, EntityDecl]) -> None:
    decl = decls["res.partner"]
    t = translate(
        decl,
        of(
            decl,
            type="invoice",
            parent_id=[3, MARKER],
            display_name="Solar21, Rechnung",
            email="rechnung@solar21.de",
        ),
    )
    assert (t.ref["kind"], t.ref["name"]) == ("address", "Solar21, Rechnung")
    assert t.links == {LinkTo("part_of", "res.partner", "3")}
    assert set(t.keys.values()) == {None}
    assert not t.waits
    assert MARKER not in repr(t)


def test_a_person_waits_unless_it_belongs_to_a_company(decls: dict[str, EntityDecl]) -> None:
    decl = decls["res.partner"]
    assert translate(decl, of(decl)).waits
    works = translate(decl, of(decl, parent_id=[3, "x"], type="contact"))
    assert not works.waits
    assert works.links == {LinkTo("works_at", "res.partner", "3")}


def test_an_employee_has_no_vat_id_of_its_own(decls: dict[str, EntityDecl]) -> None:
    decl = decls["res.partner"]
    who = {"vat": "DE811234565", "email": "anna@solar21.de", "type": "contact"}
    assert translate(decl, of(decl, **who)).keys["vat"] == "DE811234565"
    works = translate(decl, of(decl, **who, parent_id=[3, "x"]))
    assert works.keys == {"vat": None, "mail": "anna@solar21.de", "domain": None}
    # A daughter company does.
    daughter = translate(decl, of(decl, **who, is_company=True, parent_id=[3, "x"]))
    assert daughter.keys["vat"] == "DE811234565"


def test_what_was_not_asked_for_is_not_known(decls: dict[str, EntityDecl]) -> None:
    decl = decls["project.task"]
    record = of(decl, active=True, state="1_done")
    assert translate(decl, record).ref["is_open"] is False
    del record["state"]
    t = translate(decl, record)
    assert "is_open" not in t.ref
    assert "state" not in t.ref["facts"]
    assert {w.what for w in t.events} == {"created", "status_changed"}


def test_roles_open_due_and_long_names(decls: dict[str, EntityDecl]) -> None:
    decl = decls["account.move"]
    t = translate(
        decl,
        of(
            decl,
            display_name="R" * 900,
            move_type="out_invoice",
            state="posted",
            payment_state="partial",
            invoice_date_due="2026-04-01",
            partner_id=[9, "x"],
        ),
    )
    assert len(t.ref["name"]) == 500
    assert (t.ref["roles"], t.ref["is_open"]) == (["customer"], True)
    assert t.ref["due_on"] == dt.date(2026, 4, 1)


def test_what_the_database_cannot_store_is_left_out(decls: dict[str, EntityDecl]) -> None:
    decl = decls["res.partner"]
    name = translate(decl, of(decl, name="a\x00b\ud800")).ref["name"]
    assert name.encode() and "\x00" not in name


def test_an_unreadable_change_time_is_not_guessed(decls: dict[str, EntityDecl]) -> None:
    decl = decls["res.partner"]
    with pytest.raises(Unreadable) as caught:
        translate(decl, of(decl, write_date=MARKER))
    assert MARKER not in str(caught.value)


def test_ids_keep_their_type() -> None:
    assert as_id("12") == 12
    assert as_id("007") == "007"
    assert as_id("INV-1") == "INV-1"
