"""The value of an `access_list` field: which entries a login may use, each
with one level. Stored as a JSON object in text (`{"<entry>":"<level>"}`), so
it travels like any other plain field value; empty means no entry at all."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from oc8.credentials.errors import InvalidAccessList

if TYPE_CHECKING:
    from oc8.capas.manifest import SetupFieldSpec

#: Most entries one list may name.
MAX_ENTRIES = 200
#: Longest name of an entry.
MAX_ENTRY_LENGTH = 128
#: An entry a person adds by its technical name, next to the declared ones.
_OTHER_ENTRY = re.compile(r"[a-z0-9_]+(\.[a-z0-9_]+)*")


def parse_access_list(field: SetupFieldSpec, raw: Any) -> dict[str, str]:
    """`{entry: level}`, sorted by entry. Raises `InvalidAccessList` for
    anything that is not a list of this field."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    if not isinstance(raw, str):
        raise InvalidAccessList(field.key)
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise InvalidAccessList(field.key) from exc
    if not isinstance(value, dict) or len(value) > MAX_ENTRIES:
        raise InvalidAccessList(field.key)
    levels = {level.key for level in field.levels}
    declared = {entry.key for entry in field.entries}
    for entry, level in value.items():
        if len(entry) > MAX_ENTRY_LENGTH:
            raise InvalidAccessList(field.key)
        if entry not in declared and not _OTHER_ENTRY.fullmatch(entry):
            raise InvalidAccessList(field.key)
        if not isinstance(level, str) or level not in levels:
            raise InvalidAccessList(field.key)
    return dict(sorted(value.items()))


def canonical_access_list(field: SetupFieldSpec, raw: Any) -> str:
    """`raw` as it is stored: keys sorted, no blanks, "" for no entry."""
    value = parse_access_list(field, raw)
    return json.dumps(value, separators=(",", ":")) if value else ""
