"""The harness's notes about how a run ended, kept out of the chat.

When a run finishes with its own todo items, required procedure steps or
re-verifications still open, the D stages append a note to the run's output
(`todo_continuation_exhausted_note`, `procedure_exhausted_note`,
`verify_exhausted_note`): "[Note: this run ended with 1 todo item(s) still
open after 3 continuation attempt(s): ...]". It stays there -- on the run
record, in the activity log's warning status, for an agent that reads a
delegated run's result -- but it is not part of the answer a person reads
(agent-control spec §6). `strip_internal_notes` is the one place a chat answer
drops it; the frontend mirrors it for older answers
(components/conversation/internal-notes.ts).
"""

from __future__ import annotations

import re

# Each note exactly as the harness writes it: a header, then for the two
# "ended with" notes one "- " line per open item, closed by "]" at the end of
# its last line. Item text may hold brackets of its own, so a note is matched
# by its shape, never by bracket counting.
_ITEMS = r"(?:\n- [^\n]*)*\]"
_ONE_NOTE = (
    r"\[Note: (?:"
    r"this run ended with \d+ todo item\(s\) still open after "
    rf"\d+ continuation attempt\(s\):{_ITEMS}"
    r"|this run ended with required procedure steps still open after "
    rf"\d+ continuation attempt\(s\):{_ITEMS}"
    r"|\d+ change\(s\) were not re-verified: [^\n]*\]"
    r")"
)
# Only notes that END the text go -- one or several, each on its own after a
# blank line (or the whole text). A note quoted mid-answer, or text that only
# starts like one, is the answer's and stays.
_TRAILING_NOTES = re.compile(rf"(?:(?:\A|\s+){_ONE_NOTE})+\s*\Z")


def strip_internal_notes(text: str) -> str:
    """`text` without the harness's trailing notes (unchanged when it has none)."""
    match = _TRAILING_NOTES.search(text)
    return text if match is None else text[: match.start()]
