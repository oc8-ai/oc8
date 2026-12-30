"""How a connection is called. Its name is what rules, releases and blocks know the system by,
so two spellings nobody can tell apart are one name, and every place that sets one passes here."""

from __future__ import annotations

import unicodedata
from typing import Annotated, Any, Final

from pydantic import BeforeValidator, Field

LONGEST_NAME: Final = 200


def plain_name(name: str) -> str:
    """Without outer blanks, and with each letter written in one way (NFC)."""
    return unicodedata.normalize("NFC", name).strip()


def _plain(value: Any) -> Any:
    return plain_name(value) if isinstance(value, str) else value


#: As a stored manifest may have it, whose length `check_manifest_limits` checks when it comes in.
PlainName = Annotated[str, BeforeValidator(_plain)]
#: As somebody types it.
SystemName = Annotated[str, BeforeValidator(_plain), Field(min_length=1, max_length=LONGEST_NAME)]
