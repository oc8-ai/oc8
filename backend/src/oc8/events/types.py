"""Normalized inbound event shape."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from oc8.data_rights.asker import UNIDENTIFIED, Asker


@dataclass(frozen=True)
class InboundEvent:
    source: str
    type: str
    payload: dict[str, Any]
    delivery_id: str | None = None
    #: Who is behind it: `OUTSIDE` for something a person wrote, `AUTOMATIC`
    #: for a technical event, as its source's parser knows; else nobody known.
    cause: Asker = UNIDENTIFIED
