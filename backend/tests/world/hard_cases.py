"""Contacts of several systems that are easily taken for one another: what may be
joined without asking, and what is at most a suggestion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: A record: the system it is of and its id there.
R = tuple[str, int]
Pairs = set[frozenset[R]]


def company(name: str = "Solar21", **fields: Any) -> dict[str, Any]:
    return {"name": name, "is_company": True, **fields}


def person(name: str | bool = "Anna Meier", **fields: Any) -> dict[str, Any]:
    return {"name": name, "is_company": False, **fields}


def under(id_: int) -> dict[str, Any]:
    """The company it works at, or a daughter's parent."""
    return {"parent_id": [id_, "x"]}


def address(id_: int, **fields: Any) -> dict[str, Any]:
    return {"name": False, "type": "invoice", **under(id_), **fields}


def pairs(*given: tuple[R, R]) -> Pairs:
    return {frozenset(pair) for pair in given}


@dataclass(frozen=True)
class Case:
    name: str
    records: dict[R, dict[str, Any]]
    joined: Pairs = field(default_factory=set)
    suggested: Pairs = field(default_factory=set)


def german(number: int) -> str:
    """A German VAT id with the check digit that belongs to it (ISO 7064)."""
    digits, product = f"{number:08d}", 10
    for digit in digits:
        product = 2 * ((int(digit) + product) % 10 or 10) % 11
    return f"DE{digits}{(11 - product) % 10}"


VAT, OTHER_VAT = german(81123456), german(29987654)
A1, A2, A3, B1, B2, C1 = ("a", 1), ("a", 2), ("a", 3), ("b", 1), ("b", 2), ("c", 1)

#: Texts and samples that stand in the field of the VAT id.
NO_VAT_IDS = (
    "Kleinunternehmer § 19 UStG",
    "steuerfrei nach §4 Nr. 11",
    "beantragt 2025",
    "HRB 12345",
    "St.-Nr. 12",
    "not available 1",
    "ID 1001",
    "EU123",
    "DE12",
    "DE123456789",
    "DE123456788",
    "DE111111111",
    "ATU12345678",
    "DE811234567",
    "XX811234565",
    "US811234565",
)
NO_ADDRESSES = (
    "test@example.com",
    "anna@example.org",
    "anna@firma.example",
    "anna@firma.test",
    "anna@mail.invalid",
    "keine@email.de",
    "keine.email@x.de",
    "unbekannt@web.de",
    "noemail@nomail.com",
    "no-reply@x.de",
    "donotreply@x.de",
    "test2@x.de",
)
SHARED = """
    rechnungseingang werkstatt rezeption infobonn filiale12 backoffice assistenz projekte
    muenchen vorstand kreditoren accountspayable buergermeister
""".split()
#: Two names, and whether they may be one person's.
NAMES = (
    ("Anna Meier", "Bernd Schulz", False),
    ("Anna Meier", "A. Meier", True),
    ("Anna Meier", "meier, anna", True),
    ("Anna Meier", "Anna Schulz", True),
    ("Jörg Müller", "J. MUELLER", True),
    ("René Weiß", "Rene Schulz", True),
    ("U. Weiß", "Ulf Weiss", True),
    ("Dr. Anna Meier", "Dr. Bernd Schulz", False),
    ("Frau Meier", "Frau Schulz", False),
    ("Anna von Berg", "Bernd von Thal", False),
    ("A. Meier", "A. Schulz", False),
    ("Buchhaltung Nord", "Buchhaltung Süd", False),
    ("Alpha GmbH", "Beta GmbH", False),
    ("Büro Meier", "Büro Schulz", False),
    ("Buero Meier", "BÜRO SCHULZ", False),
    ("Geschäftsführung Nord", "Geschaeftsfuehrung Süd", False),
    ("Aufträge Nord", "Aufträge Süd", False),
    ("Meier, München", "Schulz, München", False),
    ("Köln Meier", "Koeln Schulz", False),
    ("Rechnungsstelle Meier", "Rechnungsstelle Schulz", False),
    ("Ansprechpartner Meier", "Ansprechpartner Schulz", False),
    ("Contact Person Meier", "Contact Person Schulz", False),
    ("Zentrale Meier", "Zentrale Schulz", False),
    ("Team Meier", "Team Schulz", False),
    ("Einkäufer Meier", "Einkaeufer Schulz", False),
    ("Neuer Kunde", "Neuer Kunde", False),
    ("Unbekannt", "Unbekannt", False),
    ("Büro Meier", "Anna Meier", True),
    (False, "Anna Meier", False),
    (False, False, False),
    ("info@x.de", "info@x.de", False),
)

CASES = [
    # ---------------------------------------------------------- the same for sure
    Case(
        "one VAT id, once in each system",
        {A1: company(vat=VAT), B1: company("Solar 21 GmbH", vat=VAT)},
        joined=pairs((A1, B1)),
    ),
    Case(
        "VAT id with spaces, dots and small letters",
        {A1: company(vat="de 811.234-565 "), B1: company(vat=VAT)},
        joined=pairs((A1, B1)),
    ),
    Case(
        "one VAT id in three systems",
        {A1: company(vat=VAT), B1: company(vat=VAT), C1: company(vat=VAT)},
        joined=pairs((A1, B1), (A1, C1), (B1, C1)),
    ),
    Case(
        "one mail address, once in each system",
        {A1: person(email="Anna@Solar21.de"), B1: person("A. Meier", email="anna@solar21.de ")},
        joined=pairs((A1, B1)),
    ),
    Case(
        "a private address at a common provider",
        {A1: person(email="anna.meier@gmail.com"), B1: person(email="anna.meier@gmail.com")},
        joined=pairs((A1, B1)),
    ),
    Case(
        "employees and addresses with their company's VAT id",
        {
            A1: company(vat=VAT),
            A2: person(vat=VAT, **under(1)),
            A3: address(1, vat=VAT),
            B1: company(vat=VAT),
            B2: person("Bernd", vat=VAT, **under(1)),
        },
        joined=pairs((A1, B1)),
    ),
    Case(
        "a person who changed the company: the person, not the companies",
        {
            A1: company("Solar21", vat=VAT),
            A2: person(email="anna@meier-solar.de", **under(1)),
            B1: company("Windig AG", vat=OTHER_VAT),
            B2: person(email="anna@meier-solar.de", **under(1)),
        },
        joined=pairs((A2, B2)),
    ),
    # --------------------------------------------------------------- never by name
    Case("equal company names", {A1: company(), B1: company()}),
    Case("equal names of people", {A1: person(), B1: person()}),
    Case(
        "equal names and different VAT ids",
        {A1: company(vat=VAT), B1: company(vat=OTHER_VAT)},
    ),
    Case(
        "a father and son with one name at one company",
        {
            A1: company(vat=VAT),
            A2: person(email="h.meier@solar21.de", **under(1)),
            B1: person(email="hans.meier@solar21.de"),
        },
    ),
    # ------------------------------------------------------------ used several times
    Case(
        "parent and daughter with one VAT id",
        {
            A1: company("Solar Holding", vat=VAT),
            A2: company("Solar Nord", vat=VAT, **under(1)),
            B1: company("Solar", vat=VAT),
        },
        suggested=pairs((A1, B1), (A2, B1)),
    ),
    Case(
        "the holding has the VAT id, its daughter none",
        {
            A1: company("Solar Holding", vat=VAT),
            A2: company("Solar Nord", **under(1)),
            B1: company("Solar Nord", vat=VAT),
        },
        suggested=pairs((A1, B1)),
    ),
    Case(
        "the daughter has a VAT id of its own",
        {
            A1: company("Solar Holding", vat=VAT),
            A2: company("Solar Nord", vat=OTHER_VAT, **under(1)),
            B1: company("Solar Holding", vat=VAT),
            B2: company("Solar Nord", vat=OTHER_VAT),
        },
        suggested=pairs((A1, B1), (A2, B2)),
    ),
    Case(
        "a company with an address and an employee has no daughter",
        {A1: company(vat=VAT), A2: person(**under(1)), A3: address(1), B1: company(vat=VAT)},
        joined=pairs((A1, B1)),
    ),
    Case(
        "a company below a person",
        {A1: person(), A2: company(vat=VAT, **under(1)), B1: company(vat=VAT)},
        joined=pairs((A2, B1)),
    ),
    Case(
        "only the daughter has the VAT id",
        {A1: company("Holding"), A2: company("Nord", vat=VAT, **under(1)), B1: company(vat=VAT)},
        suggested=pairs((A2, B1)),
    ),
    Case(
        "a VAT id twice in one system",
        {A1: company(vat=VAT), A2: company("Solar21 alt", vat=VAT), B1: company(vat=VAT)},
        suggested=pairs((A1, A2), (A1, B1), (A2, B1)),
    ),
    Case(
        "a VAT id twice in one system, seen from two others",
        {A1: company(vat=VAT), A2: company(vat=VAT), B1: company(vat=VAT), C1: company(vat=VAT)},
        suggested=pairs((A1, A2), (A1, B1), (A2, B1), (A1, C1), (A2, C1), (B1, C1)),
    ),
    Case(
        "a VAT id twice, one of them archived",
        {A1: company(vat=VAT, active=False), A2: company(vat=VAT), B1: company(vat=VAT)},
        suggested=pairs((A1, A2), (A1, B1), (A2, B1)),
    ),
    Case(
        "a VAT id that a free-lancer and a company have",
        {A1: company(vat=VAT), A2: person(vat=VAT), B1: company(vat=VAT)},
        suggested=pairs((A1, B1)),
    ),
    Case(
        "a mail address used twice",
        {
            A1: person(email="anna@solar21.de"),
            A2: person("Bernd", email="anna@solar21.de"),
            B1: person(email="anna@solar21.de"),
        },
        suggested=pairs((A1, A2), (A1, B1), (A2, B1)),
    ),
    Case(
        "a mail address of a person and of the company",
        {
            A1: company(email="anna@solar21.de"),
            A2: person(email="anna@solar21.de", **under(1)),
            B1: person(email="anna@solar21.de"),
        },
        suggested=pairs((A2, B1)),
    ),
    # --------------------------------------------------------------- shared mailboxes
    Case("info@ of two people", {A1: person(email="info@x.de"), B1: person(email="info@x.de")}),
    Case(
        "kontakt@ with a number, office@ with a tag",
        {
            A1: person(email="kontakt2@x.de"),
            B1: person(email="kontakt2@x.de"),
            A2: person(email="office+shop@x.de"),
            B2: person(email="office+shop@x.de"),
        },
    ),
    Case(
        "sales@ of two companies",
        {A1: company(email="sales@x.de"), B1: company(email="sales@x.de")},
        suggested=pairs((A1, B1)),
    ),
    Case(
        "a mailbox with the company's own name",
        {A1: person(email="solar21@solar21.de"), B1: person("Bernd", email="solar21@solar21.de")},
        suggested=pairs((A1, B1)),
    ),
    Case(
        "a company and a person with one address",
        {A1: company(email="anna@solar21.de"), B1: person(email="anna@solar21.de")},
    ),
    # ----------------------------------------------------------------------- domains
    Case(
        "one web address",
        {A1: company(website="https://www.solar21.de/"), B1: company(website="solar21.de/nord")},
        suggested=pairs((A1, B1)),
    ),
    Case(
        "a common mail provider as web address",
        {A1: company(website="gmx.de"), B1: company(website="www.gmx.de")},
    ),
    Case(
        "addresses at a common provider",
        {A1: person(email="a@web.de", website="web.de"), B1: person(email="b@web.de")},
    ),
    # ------------------------------------------------------------- values that say nothing
    Case("VAT id '/'", {A1: company(vat="/"), B1: company(vat="/")}),
    Case("VAT id 'none'", {A1: company(vat="keine"), B1: company(vat="keine")}),
    Case("VAT id of zeros", {A1: company(vat="DE000000000"), B1: company(vat="DE000000000")}),
    Case("VAT id of nines", {A1: company(vat="DE999999999"), B1: company(vat="DE999999999")}),
    Case(
        "a number without its country",
        {A1: company(vat="811234565"), B1: company(vat="811234565")},
    ),
    Case(
        "what else stands in the field of the VAT id",
        {
            (system, n): company(name, vat=value)
            for system, name in (("a", "Alpha GmbH"), ("b", "Beta AG"))
            for n, value in enumerate(NO_VAT_IDS)
        },
    ),
    Case(
        "what is written where an address had to be",
        {
            (system, 2 * n + is_company): {"name": name, "is_company": is_company, "email": value}
            for system, name in (("a", "Anna Meier"), ("b", "A. Meier"))
            for n, value in enumerate(NO_ADDRESSES)
            for is_company in (False, True)
        },
    ),
    # ------------------------------------------------- one address, but other people
    Case(
        "mailboxes that are no person's",
        {
            (system, n): person(email=f"{local}@x.de")
            for system in "ab"
            for n, local in enumerate(SHARED)
        },
    ),
    Case(
        "one address and two names",
        {
            (system, n): person(names[side], email=f"am{n}@x.de")
            for n, names in enumerate(NAMES)
            for side, system in enumerate("ab")
        },
        joined=pairs(*((("a", n), ("b", n)) for n, (*_, same) in enumerate(NAMES) if same)),
        suggested=pairs(*((("a", n), ("b", n)) for n, (*_, same) in enumerate(NAMES) if not same)),
    ),
    Case(
        "two people who are written with the name of their firm",
        {
            A1: company("Solar21 Müller GmbH"),
            A2: person("Meier (Solar21)", email="am1@x.de", **under(1)),
            A3: person("Bernd Mueller", email="am2@x.de", **under(1)),
            ("a", 4): person("Anna Meier, Solar21", email="am3@x.de", **under(1)),
            B1: person("Schulz (Solar21)", email="am1@x.de"),
            B2: person("Anna Müller", email="am2@x.de"),
            ("b", 3): person("A. Meier", email="am3@x.de"),
        },
        joined=pairs((("a", 4), ("b", 3))),
        suggested=pairs((A2, B1), (A3, B2)),
    ),
    Case(
        "two addresses in one field",
        {A1: person(email="a@x.de, b@x.de"), B1: person(email="a@x.de, b@x.de")},
    ),
    Case("no address", {A1: person(email="-"), B1: person(email="-")}),
]
