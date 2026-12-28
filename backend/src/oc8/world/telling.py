"""How what the map holds is put to a model, whichever way it gets there: a tool, what a
run was started from, or the overview given along with a record."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final

from oc8.runtime.fencing import one_line

#: For what is hidden, what is not there and what does not hang together.
NOTHING: Final = "I can't find anything about this that you may see."
_SHARED_OUT_OF: Final[Mapping[str, str]] = {
    "appointment": "an appointment of their own",
    "mail": "a mail of their own",
    "chat": "a chat of their own",
}


def filled(**fields: Any) -> dict[str, Any]:
    """Without what is empty: False and 0 say something."""
    return {name: value for name, value in fields.items() if value not in (None, "", [], {})}


def clean(value: Any, most: int = 200) -> Any:
    """A value of a system or a person, each text of it on one line."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, list | tuple):
        return [clean(one, most) for one in value[:20]]
    if isinstance(value, Mapping):
        some = list(value.items())[:20]
        return {one_line(str(name), 60): clean(one, most) for name, one in some}
    return one_line(str(value), most)


def shared_out_of(kind: str | None) -> str | None:
    """Of a note: said in words, or a model takes the note for what the mail says."""
    return _SHARED_OUT_OF.get(kind) if kind is not None else None


def as_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


__all__ = ["NOTHING", "as_json", "clean", "filled", "shared_out_of"]
