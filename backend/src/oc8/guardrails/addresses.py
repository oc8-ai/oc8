"""Mail addresses as the mailer delivers them, for rule comparisons.

Pure and strict. An address compares in the bytes the mailer sends to:
trimmed, ASCII-lowercased, a trailing dot of the domain dropped. No Unicode
case folding, NFKC or IDNA -- those can make two different mailboxes look
equal (a fullwidth at sign, a Cyrillic letter a). Anything that is not a
plain ASCII address with one `@`, a dot-atom local part and a dotted domain
of LDH labels does not parse, and the comparison treats it as doubt.

`base_address` drops a `+tag` subaddress: the mailer delivers
`ceo+x@firma.de` to `ceo@firma.de`.
"""

from __future__ import annotations

import re
import unicodedata
from email.utils import getaddresses

#: LDH labels of 1-63 characters, no leading or trailing hyphen, at least
#: two labels, no empty label.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")
#: A dot-atom local part (RFC 5322 atext): no quotes, no backslash, no empty,
#: leading, trailing or double dots.
_ATOM = r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+"
_LOCAL = re.compile(rf"{_ATOM}(?:\.{_ATOM})*")
_UPPER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def has_at_lookalike(text: str) -> bool:
    """Whether `text` holds a character other than `@` that normalises to
    one (fullwidth or small at sign): such text must not compare as text."""
    return any(
        c != "@" and not c.isascii() and "@" in unicodedata.normalize("NFKC", c) for c in text
    )


def looks_like_address(text: str) -> bool:
    return "@" in text or has_at_lookalike(text)


def ascii_lower(text: str) -> str:
    """Lowercase A-Z only; every other character stays as it is."""
    return text.translate(_UPPER)


def normalised_address(raw: str) -> str | None:
    """One address, comparably, or None when it is not a plain ASCII
    address with one `@`, a dot-atom local part and a dotted domain of LDH
    labels (one trailing dot is dropped)."""
    text = raw.strip()
    if not text or not text.isascii() or any(c.isspace() for c in text):
        return None
    address = ascii_lower(text)
    if address.count("@") != 1:
        return None
    local, _, domain = address.partition("@")
    domain = domain.removesuffix(".")
    if not _LOCAL.fullmatch(local) or not _DOMAIN.fullmatch(domain):
        return None
    return f"{local}@{domain}"


def base_address(address: str) -> str:
    """A normalised address without its `+tag` subaddress: the mailbox the
    mailer delivers it to. An address without a tag is returned as is."""
    local, _, domain = address.partition("@")
    base = local.partition("+")[0]
    return f"{base or local}@{domain}"


def parse_addresses(text: str) -> list[str] | None:
    """Every address a header-like string names (display names dropped,
    comma- or semicolon-separated), or None when any part does not parse.
    A display name may be anything; only the addresses must be plain."""
    found: list[str] = []
    for part in text.split(";"):
        pairs = getaddresses([part])
        if not pairs:
            return None
        for _name, address in pairs:
            normalised = normalised_address(address)
            if normalised is None:
                return None
            found.append(normalised)
    return found or None


#: Public mail providers: a member's address there says nothing about who is
#: internal, so "nur interne Empfänger" never allows them.
_FREE_MAIL_EXACT: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "live.com",
        "web.de",
        "t-online.de",
        "icloud.com",
        "me.com",
        "proton.me",
        "protonmail.com",
    }
)
#: Providers with a domain per country (`hotmail.de`, `yahoo.co.uk`, `gmx.net`).
_FREE_MAIL_PREFIXES: tuple[str, ...] = ("hotmail.", "yahoo.", "gmx.")


def is_free_mail(domain: str) -> bool:
    """Whether `domain` belongs to a public mail provider."""
    d = ascii_lower(domain.strip()).removeprefix("@").removesuffix(".")
    return d in _FREE_MAIL_EXACT or d.startswith(_FREE_MAIL_PREFIXES)
