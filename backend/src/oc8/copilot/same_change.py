"""Whether two calls ask for the same change, written a little differently.

A model that is asked for one thing twice seldom writes it twice the same: `7` or `"7"`,
`Monday` or `<p>Monday</p>`, null or `""`. Only to tell whether a card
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
#: What clears a field. Clearing one is a change like any other: these are the same only as
#: each other, at the same place, and never as nothing at all.
_CLEARED: Final = ("cleared",)


def same_change(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Whether the arguments differ in form alone."""
    return bool(_plain(one) == _plain(other))


def _plain(value: Any) -> Any:
    """`value` for the comparison."""
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, str):
        return " ".join(_BLOCK.sub(" ", _INLINE.sub("", value)).split()) or _CLEARED
    if isinstance(value, Mapping):
        return {str(key): _plain(entry) for key, entry in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(entry) for entry in value] or _CLEARED
    return _CLEARED if value is None else value
