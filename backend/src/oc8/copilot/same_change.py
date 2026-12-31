"""Whether two calls ask for the same change, written a little differently.

A model that is asked for one thing twice seldom writes it twice the same: `7` or `"7"`,
`Monday` or `<p>Monday</p>`, a field left out or sent as null. Only to tell whether a card
for it is open already: what is shown and carried out is never this form of it. When unsure
two calls are different, as a person can still refuse the second card but not a wrong "you
have asked for that".
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

#: Tags that say nothing but how text looks, without attributes: an address may stand in
#: one. Not those that change what is meant (struck out, raised).
_INLINE: Final = re.compile(r"</?(?:b|strong|i|em|u|span)\s*/?>", re.IGNORECASE)
_BLOCK: Final = re.compile(r"</?(?:p|div|br|ul|ol|li|h[1-6]|blockquote)\s*/?>", re.IGNORECASE)
_EMPTY: Final[tuple[Any, ...]] = (None, "", [], {})


def same_change(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Whether the arguments differ in form alone."""
    left_out: tuple[set[str], set[str]] = (set(), set())
    if _plain(one, "", left_out[0]) != _plain(other, "", left_out[1]):
        return False
    # Emptying one field is another change than emptying another: at most one of the two
    # says more than the other.
    return left_out[0] <= left_out[1] or left_out[1] <= left_out[0]


def _plain(value: Any, at: str, left_out: set[str]) -> Any:
    """`value` for the comparison; where an empty entry was left out goes into `left_out`."""
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, str):
        return " ".join(_BLOCK.sub(" ", _INLINE.sub("", value)).split())
    if isinstance(value, Mapping):
        entries = [(str(key), entry) for key, entry in value.items()]
    elif isinstance(value, list | tuple):
        entries = [(str(index), entry) for index, entry in enumerate(value)]
    else:
        return value
    kept: dict[str, Any] = {}
    for key, entry in entries:
        path = f"{at}/{key}"
        plain = _plain(entry, path, left_out)
        if plain in _EMPTY:
            left_out.add(path)
        else:
            kept[key] = plain
    return kept if isinstance(value, Mapping) else list(kept.values())
