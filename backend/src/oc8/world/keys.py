"""What two records of different systems may be told to be the same by: a VAT id, a
mail address, a web address.

People write other things into those fields too. What is not surely one of them is
no key: a join it costs can be made by hand, a wrong one shows a customer's matters
under another.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from typing import Final
from urllib.parse import urlsplit

from oc8.guardrails.addresses import base_address, is_free_mail, normalised_address

#: The strongest first.
RULES: Final = ("vat", "mail", "domain")


def normalise(rule: str, value: str) -> str | None:
    """One spelling for the same value; None for one that tells nobody apart."""
    if rule == "vat":
        return _vat(value)
    if rule == "mail":
        address = normalised_address(value)
        return None if address is None or _is_placeholder(address) else address
    if rule == "domain":
        value = value.strip().lower()
        try:
            host = urlsplit(value if "://" in value else f"//{value}").hostname or ""
        except ValueError:
            return None
        host = host.removeprefix("www.").rstrip(".")
        nobody = "." not in host or is_free_mail(host) or _is_nowhere(host)
        return None if nobody else host
    return None


# ---------------------------------------------------------------------- VAT ids


def _weighted(digits: str, weights: Iterable[int]) -> int:
    return sum(int(digit) * weight for digit, weight in zip(digits, weights, strict=True))


def _iso_7064(digits: str) -> bool:
    product = 10
    for digit in digits[:-1]:
        product = 2 * ((int(digit) + product) % 10 or 10) % 11
    return int(digits[-1]) == (11 - product) % 10


def _luhn(digits: str) -> int:
    odd, even = digits[-1::-2], digits[-2::-2]
    doubled = sum(sum(divmod(2 * int(digit), 10)) for digit in even)
    return (sum(map(int, odd)) + doubled) % 10


def _modulo_11(digits: str, weights: Iterable[int]) -> bool:
    return int(digits[-1]) == -_weighted(digits[:-1], weights) % 11


#: The form of a number after its country, and the check digit where its rule is
#: simple. `EL` is Greece, `XI` Northern Ireland.
_VAT: Final[dict[str, tuple[str, Callable[[str], bool] | None]]] = {
    "AT": (r"U\d{8}", lambda n: (_luhn(n[1:8]) + int(n[8])) % 10 == 6),
    "BE": (r"[01]\d{9}", lambda n: 97 - int(n[:8]) % 97 == int(n[8:])),
    "BG": (r"\d{9,10}", None),
    "CHE": (r"\d{9}", lambda n: _modulo_11(n, (5, 4, 3, 2, 7, 6, 5, 4))),
    "CY": (r"\d{8}[A-Z]", None),
    "CZ": (r"\d{8,10}", None),
    "DE": (r"[1-9]\d{8}", _iso_7064),
    "DK": (r"\d{8}", None),
    "EE": (r"\d{9}", None),
    "EL": (r"\d{9}", None),
    "ES": (r"[A-Z]\d{7}[A-Z\d]|\d{8}[A-Z]", None),
    "FI": (r"\d{8}", None),
    "FR": (r"[A-HJ-NP-Z\d]{2}\d{9}", None),
    "GB": (r"\d{9}|\d{12}|GD[0-4]\d\d|HA[5-9]\d\d", None),
    "HR": (r"\d{11}", _iso_7064),
    "HU": (r"\d{8}", None),
    "IE": (r"\d{7}[A-W][A-I]?|\d[A-Z]\d{5}[A-W]", None),
    "IT": (r"\d{11}", lambda n: _luhn(n) == 0),
    "LT": (r"\d{9}|\d{12}", None),
    "LU": (r"\d{8}", lambda n: int(n[:6]) % 89 == int(n[6:])),
    "LV": (r"\d{11}", None),
    "MT": (r"\d{8}", None),
    "NL": (r"\d{9}B\d\d", None),
    "NO": (r"\d{9}", lambda n: _modulo_11(n, (3, 2, 7, 6, 5, 4, 3, 2))),
    "PL": (r"\d{10}", lambda n: _weighted(n[:9], (6, 5, 7, 2, 3, 4, 5, 6, 7)) % 11 == int(n[9])),
    "PT": (r"\d{9}", None),
    # As short as two digits: only the check digit tells it from a house number.
    "RO": (
        r"[1-9]\d{3,9}",
        lambda n: (
            _weighted(n[:-1].zfill(9), (7, 5, 3, 2, 1, 7, 5, 3, 2)) * 10 % 11 % 10 == int(n[-1])
        ),
    ),
    "SE": (r"\d{10}01", lambda n: _luhn(n[:10]) == 0),
    "SI": (r"\d{8}", None),
    "SK": (r"\d{10}", lambda n: int(n) % 11 == 0),
    "XI": (r"\d{9}|\d{12}|GD[0-4]\d\d|HA[5-9]\d\d", None),
}
_VAT_ID: Final = re.compile("(CHE|[A-Z]{2})([A-Z0-9]+)")
#: What Swiss and Norwegian numbers are written with.
_VAT_WORD: Final = re.compile("(CHE.*?|NO.*?)(?:MWST|TVA|IVA|VAT|MVA)")


def _vat(value: str) -> str | None:
    """None for all that is not the VAT id of a country, with it: also a number
    alone, which may be another company's elsewhere."""
    written = re.sub(r"[\W_]", "", value).upper()
    if with_word := _VAT_WORD.fullmatch(written):
        written = with_word[1]
    found = _VAT_ID.fullmatch(written)
    if found is None:
        return None
    country, number = found.groups()
    country = "EL" if country == "GR" else country
    form, checked = _VAT.get(country, (None, None))
    if form is None or not re.fullmatch(form, number, re.ASCII) or _is_sample(number):
        return None
    return f"{country}{number}" if checked is None or checked(number) else None


def _is_sample(number: str) -> bool:
    """`DE123456789`, `DE999999999`: written where a number had to be."""
    digits = re.sub(r"\D", "", number)
    return len(digits) > 5 and (
        len(set(digits)) == 1 or digits.lstrip("0").startswith("1234567") or "7654321" in digits
    )


# --------------------------------------------------------------- mail addresses

#: Names of a domain that is nobody's, reserved (RFC 2606) or only sounding so.
_NOWHERE: Final = frozenset(
    """
    beispiel dummy example fake invalid keine keinemail localhost noemail nomail noreply
    test tests unbekannt unknown
    """.split()
)
#: Written where an address had to be, or an address nobody reads.
_NO_MAILBOX: Final = frozenset(
    """
    beispiel donotreply dummy example fake invalid kein keine keineadresse keineangabe keineemail
    keinemail niemand nobody noemail nomail none noreply ohne ohneemail ohnemail platzhalter
    test tester testing testmail testuser unbekannt undefined unknown
    """.split()
)


def _is_nowhere(domain: str) -> bool:
    *_, name, ending = domain.split(".")
    return name in _NOWHERE or ending in _NOWHERE


def _words(local: str) -> list[str]:
    return [word for word in re.split(r"[^a-z]+", local) if word]


def _is_placeholder(address: str) -> bool:
    local, _, domain = base_address(address).partition("@")
    words = _words(local)
    return _is_nowhere(domain) or not _NO_MAILBOX.isdisjoint([*words, "".join(words)])


#: Words of a mailbox that several people read. Rather one too many: it costs a
#: join, not a wrong one.
_SHARED: Final = frozenset(
    """
    abuse accounting accounts admin administration aktuell alle anfrage anfragen angebot
    angebote annahme ap apotheke ar archiv assistant assistenz auftrag auftraege ausbildung
    backoffice bauhof bauleitung bestellung bestellungen betrieb betriebsrat bewerbung billing
    booking buchhaltung buchung buergerbuero buergermeister buergermeisterin buero career careers
    ceo cfo chef company contact cto customerservice datenschutz debitoren desk direktion
    dispatch dispo edv einkauf empfang enquiries enquiry eingang event events export faktura
    feedback filiale finance finanzen firma frontdesk gemeinde geschaeftsfuehrung
    geschaeftsleitung geschaeftsstelle gf gl hallo haustechnik hello help helpdesk hilfe
    hostmaster hotel hr import info information inquiry invoice invoices it jobs kanzlei karriere
    kasse kita kontakt kreditoren kunden kundendienst kundenservice labor lager legal leitung
    lohn logistik mail mailbox management manager marketing media montage newsletter
    office operations order orders ordination payable payables payroll personal personalabteilung
    planung post postmaster praesident praxis presse press privacy procurement produktion projekt
    projekte projektleitung purchasing qm qs rathaus rechnung rechnungen rechnungseingang
    reception redaktion reklamation reply reservierung restaurant rezeption root sales schule
    security sekretariat service shop social stadt standort steuer studio support team technik
    treasury verein verkauf versand vertrieb verwaltung vorsitz vorstand vorzimmer web webmaster
    welcome werk werkstatt zentrale

    aachen augsburg basel berlin bern bielefeld bochum bonn bremen dortmund dresden duesseldorf
    duisburg essen frankfurt freiburg genf graz hamburg hannover heidelberg innsbruck karlsruhe
    kassel kiel koeln leipzig linz luzern mainz mannheim muenchen munich muenster nuernberg
    osnabrueck potsdam regensburg rostock saarbruecken salzburg stuttgart ulm wien wiesbaden
    wuerzburg zuerich zurich
    """.split()
)
#: The same, written in one word with a place or another one: `infobonn`.
_SHARED_IN: Final = re.compile(
    "^(info|office|kontakt|service|sales|filiale|projekt|team)|account|buchhaltung|rechnung"
    "|bestellung|vertrieb|verkauf|einkauf|verwaltung|sekretariat|werkstatt|support|abteilung"
    "|geschae?ft|bewerbung|assistenz|empfang|invoice|payable"
)


def is_shared(address: str) -> bool:
    words = _words(base_address(address).partition("@")[0])
    return any(word in _SHARED or _SHARED_IN.search(word) for word in words)


def may_be_the_company(address: str) -> bool:
    """`meier@meier.example`: the firm, or the one of that name."""
    local, _, domain = base_address(address).partition("@")
    return local == domain.partition(".")[0]


# ----------------------------------------------------------------------- names

_LETTERS: Final = str.maketrans({"ß": "ss", "ø": "o", "æ": "ae", "œ": "oe", "ł": "l", "đ": "d"})
#: `Müller`, `Mueller` and `Muller` are one.
_UMLAUT: Final = re.compile("(?<=[aou])e")


def _words_of(name: str) -> set[str]:
    """In one spelling, which is to compare and not to read."""
    # Accents come apart from their letters and are dropped.
    plain = unicodedata.normalize("NFKD", name.lower().translate(_LETTERS))
    plain = "".join(char for char in plain if not unicodedata.combining(char))
    return {_UMLAUT.sub("", word) for word in re.split(r"[\W\d_]+", plain) if len(word) > 1}


#: Words of a name that many people have, or that name no person.
_NOT_OWN: Final = _words_of(
    """
    herr herrn frau fraulein familie fam firma mr mrs ms miss sir madam mme dr drs prof professor
    dipl ing med dent jur rer nat phil mag magister bsc msc ba ma mba phd llm sen sr jun jr
    von vom van zu zum zur der den de del della di da do dos du la le und and the an im in am
    gmbh mbh ag kg kgaa ohg gbr ug ek ev eg co se sa sarl srl bv nv ltd limited llc inc corp

    ansprechpartner ansprechpartnerin ansprechperson kontaktperson kunde kundin neu neuer neue
    neukunde interessent interessentin lieferant privat privatkunde privatperson mitarbeiter
    mitarbeiterin sachbearbeiter sachbearbeiterin einkäufer einkäuferin verkäufer verkäuferin
    buchhalter buchhalterin assistentin sekretärin geschäftsführer geschäftsführerin inhaber
    inhaberin leiter leiterin abteilung gruppe name vorname nachname adresse telefon hausmeister
    person customer client new user employee owner director buyer seller accountant secretary
    supplier vendor private department dept division group staff head assistant contacts central
    headquarters hq first last phone main general
    """
) | _words_of(" ".join(_SHARED | _NO_MAILBOX))


def _own_words(name: str) -> set[str]:
    if "@" in name:
        return set()
    return {word for word in _words_of(name) - _NOT_OWN if not _SHARED_IN.search(word)}


def share_a_word(name: str, other: str, firms: str = "") -> bool:
    """Whether two at one address may be one person by their names. `firms`: the names
    of those they work at, which others there are written with too."""
    return not (_own_words(name) & _own_words(other)).issubset(_words_of(firms))


__all__ = ["RULES", "is_shared", "may_be_the_company", "normalise", "share_a_word"]
