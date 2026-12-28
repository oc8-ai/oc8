"""Where the next page of a list goes on, as a browser holds it.

It names the last record or event the person was shown. Sealed, as an id and a time may
say more than the page did, and for one person and one question: a cursor that was
changed, or that is another's, is none. It opens nothing either: every page is filtered
by what the person may see now.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import struct
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCMSIV

from oc8.config import get_settings

_EPOCH: Final = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_MICROSECOND: Final = dt.timedelta(microseconds=1)
#: Always as long, whatever is in it.
_FORM: Final = struct.Struct(">?q16s")
#: The same place gives the same cursor: an answer is equal to the one before it unless
#: something in it changed. Safe with this cipher, which needs no nonce of its own.
_NONCE: Final = bytes(12)


@dataclass(frozen=True)
class Place:
    """The last that was shown. `is_open`: only for lists that have open ones first."""

    at: dt.datetime
    id: uuid.UUID
    is_open: bool = False


def sealed(place: Place, question: Sequence[object]) -> str:
    """`question`: whose it is, and everything the list was asked for with."""
    plain = _FORM.pack(place.is_open, (place.at - _EPOCH) // _MICROSECOND, place.id.bytes)
    return sealed_bytes(plain, question)


def sealed_bytes(plain: bytes, question: Sequence[object]) -> str:
    """For a list that goes on by something else than a time."""
    found = _cipher().encrypt(_NONCE, plain, _about(question))
    return base64.urlsafe_b64encode(found).rstrip(b"=").decode()


def unsealed(cursor: str, question: Sequence[object]) -> Place:
    """Raises ValueError for one that was not made for this question."""
    is_open, at, id_ = _FORM.unpack(unsealed_bytes(cursor, question))
    return Place(_EPOCH + at * _MICROSECOND, uuid.UUID(bytes=id_), is_open)


def unsealed_bytes(cursor: str, question: Sequence[object]) -> bytes:
    """Raises ValueError as `unsealed` does."""
    try:
        found = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        return _cipher().decrypt(_NONCE, found, _about(question))
    except (InvalidTag, binascii.Error, ValueError):
        raise ValueError("no cursor of this list") from None


def _cipher() -> AESGCMSIV:
    key = hashlib.sha256(b"oc8-world-page\0" + get_settings().jwt_secret.encode()).digest()
    return AESGCMSIV(key)


def _about(question: Sequence[object]) -> bytes:
    return "\0".join(str(part) for part in question).encode()


__all__ = ["Place", "sealed", "sealed_bytes", "unsealed", "unsealed_bytes"]
