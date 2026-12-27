"""What may stand in a name, department or job title: one line that can be read, and no
address, as everybody sees it."""

from __future__ import annotations

import re
from typing import Final

from oc8.models.directory import DIRECTORY_CHARS

#: Characters nobody sees, spaces included: what a class in brackets holds, the same for
#: Python and Postgres (which knows no NUL).
UNSEEN: Final = (
    r"\s"
    "\u0001-\u0020\u007f-\u00a0\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f"
    "\u2000-\u200f\u2028-\u202f\u205f-\u206f\u2800\u3000\u3164\ufe00-\ufe0f\ufeff\uffa0"
    "\ufff0-\ufffb\U000e0000-\U000e0fff"
)
#: Taken out of what is shown: control characters but for white space, U+200B, and what
#: turns the text around, also that after it. U+200C and U+200D stay, some languages need
#: them.
GONE: Final = (
    "".join(map(chr, (*range(0x01, 0x09), *range(0x0E, 0x20), *range(0x7F, 0xA0))))
    + "\u200b\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)
#: White space that is left then. In what is told each run of it is one space.
SPACES: Final = "".join(one for one in map(chr, range(0x3001)) if one.isspace() and one not in GONE)
ADDRESS: Final = r"[^@\s]@[^@\s]"

_SEEN = re.compile(f"[^{UNSEEN}\0]")
_ADDRESS = re.compile(ADDRESS)
_WITHOUT = str.maketrans("", "", GONE)


def one_line(text: str) -> str | None:
    """None: there is nothing to be read in it."""
    line = " ".join(text.translate(_WITHOUT).split())
    return line if _SEEN.search(line) else None


def has_address(text: str) -> bool:
    return _ADDRESS.search(text) is not None


def fetched(text: str | None) -> str | None:
    """As it is kept of somebody who was fetched. None: nothing that may be shown."""
    # What Postgres does not take: NUL, and half of a surrogate pair.
    line = one_line((text or "").replace("\0", "").encode(errors="ignore").decode())
    if line is None or has_address(line):
        return None
    return one_line(line[:DIRECTORY_CHARS])
