"""Ids read from loose input: JSON settings, a run's context, a model's tool call."""

from __future__ import annotations

import uuid
from typing import Any


def uuid_or_none(raw: Any) -> uuid.UUID | None:
    """`raw` as a UUID, or None when it is not one (absent included)."""
    if isinstance(raw, uuid.UUID):
        return raw
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError):
        return None
