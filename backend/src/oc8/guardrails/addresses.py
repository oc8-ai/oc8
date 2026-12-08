"""Mail addresses as the mailer delivers them, for rule comparisons.

Pure and strict. An address compares in the bytes the mailer sends to:
trimmed, ASCII-lowercased, a trailing dot of the domain dropped. No Unicode
case folding, NFKC or IDNA -- those can make two different mailboxes look
equal (a fullwidth at sign, a Cyrillic letter a). Anything that is not a
plain ASCII address with one `@` and a `[a-z0-9.-]` domain does not parse,
and the comparison treats it as doubt.
"""

from __future__ import annotations

import re
import unicodedata
from email.utils import getaddresses

_DOMAIN = re.compile(r"[a-z0-9.-]+")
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
    address with one `@`, a dot-atom local part and a dotted `[a-z0-9.-]`
    domain."""
    text = raw.strip()
    if not text or not text.isascii() or any(c.isspace() for c in text):
        return None
    address = ascii_lower(text)
    if address.count("@") != 1:
        return None
    local, _, domain = address.partition("@")
    domain = domain.rstrip(".")
    if not _LOCAL.fullmatch(local):
        return None
    if not domain or "." not in domain or not _DOMAIN.fullmatch(domain):
        return None
    return f"{local}@{domain}"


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
