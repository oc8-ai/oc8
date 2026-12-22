"""Arguments that several tools take, checked the same way everywhere."""

from __future__ import annotations

from typing import Any

from mcp_bridge.errors import OdooRefused

MAX_RECORD_ID = 2**31 - 1
CONTEXT_KEYS = ("lang", "tz", "active_test", "allowed_company_ids")


def is_record_id(value: Any) -> bool:
    is_number = isinstance(value, int) and not isinstance(value, bool)
    return is_number and 1 <= value <= MAX_RECORD_ID


def check_record_id(value: Any) -> None:
    if not is_record_id(value):
        raise OdooRefused(f"Invalid record ID {value}: must be between 1 and {MAX_RECORD_ID}")


def with_context(context: dict[str, Any] | None) -> dict[str, Any]:
    """The keyword argument for Odoo; nothing when there is no context."""
    unknown = [str(key) for key in context or {} if key not in CONTEXT_KEYS]
    if unknown:
        raise OdooRefused(
            f"Unknown context key(s): {', '.join(unknown)}. "
            f"Allowed keys: {', '.join(CONTEXT_KEYS)}."
        )
    return {"context": dict(context)} if context else {}
