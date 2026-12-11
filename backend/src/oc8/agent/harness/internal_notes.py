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

# The notes are always appended last, after a blank line, so everything from
# the first one to the end goes.
_NOTE = re.compile(
    r"\s*\[Note: (?:this run ended with |\d+ change\(s\) were not re-verified)[\s\S]*\Z"
)


def strip_internal_notes(text: str) -> str:
    """`text` without the harness's trailing notes (unchanged when it has none)."""
    match = _NOTE.search(text)
    return text if match is None else text[: match.start()]
