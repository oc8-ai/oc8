"""Arguments that several tools take, checked the same way everywhere."""

from __future__ import annotations

import re
from typing import Any

from mcp_bridge.errors import OdooRefused

MAX_RECORD_ID = 2**31 - 1
_WHOLE_NUMBER = re.compile(r"\s*-?\d{1,18}\s*", re.ASCII)
CONTEXT_KEYS = ("lang", "tz", "active_test", "allowed_company_ids")


def is_record_id(value: Any) -> bool:
    is_number = isinstance(value, int) and not isinstance(value, bool)
    return is_number and 1 <= value <= MAX_RECORD_ID


def whole_number(value: Any) -> Any:
    """5 for 5.0 and "5", which some models send. Anything else as it is."""
    if isinstance(value, float) and value.is_integer():
        return int(value)  # JSON does not tell 5.0 from 5
    if isinstance(value, str) and _WHOLE_NUMBER.fullmatch(value):
        return int(value)
    return value


def holds_half_characters(value: Any) -> bool:
    """Whether a text in `value` has a lone surrogate. It cannot be encoded,
    neither for Odoo nor for the answer."""
    todo = [value]
    while todo:
        item = todo.pop()
        if isinstance(item, str):
            try:
                item.encode()
            except UnicodeEncodeError:
                return True
        elif isinstance(item, dict):
            todo += [*item.keys(), *item.values()]
        elif isinstance(item, list | tuple):
            todo += item
    return False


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
