"""oc8's own blocks, kept out of what a model answers.

A replayed answer carries what its run did (`chat.replay`) and an unanswered request what
became of it (`chat.requests`), each under a header of oc8's. A model that reads them may
write them itself, and what follows then is its copy of tool output: no part of an answer.
`answer_only` cuts a finished answer there, `AnswerGate` one that is still being written.
Only what models write goes through either; the words of people never do.
"""

from __future__ import annotations

import re
from typing import Final, Literal

from oc8.runtime.fencing import FENCE_INTRO

#: Opens the digest block under an answer's text.
WORK_DONE_HEADER: Final = "[Work done in this turn]"
#: Opens the note under a message that is not answered where it stands.
REQUEST_STATE_HEADER: Final = "[State of this request]"
#: Opens the same for the messages a summary covers.
SUMMARISED_STATE_HEADER: Final = "[State of requests from the conversation so far]"

#: Internal when a line begins so, whatever follows on it: a header, or the fence of a
#: digest. In the middle of a line they are the answer's own words.
_STARTS: Final = tuple(
    start.lower()
    for start in (
        WORK_DONE_HEADER,
        REQUEST_STATE_HEADER,
        SUMMARISED_STATE_HEADER,
        FENCE_INTRO,
        '<tool_output nonce="',
    )
)
#: How a model may dress up the beginning of such a line: quoted, as a heading, in a list,
#: bold, as code.
_TAGS: Final = "(?:b|strong|i|em|u|p|li|ul|ol|div|span|code|blockquote|h[1-6])"
_DRESS: Final = re.compile(rf"(?:[\s>*_#`:+•-]|\d{{1,3}}[.)]|</?{_TAGS}\s*>)*")
#: What may still become a part of the dress.
_HALF: Final = re.compile(r"\d{1,3}|</?[a-z0-9]{0,10}\s*")


def _judge(line: str) -> Literal["cut", "open", "keep"]:
    """What a line, or its beginning, is. "open": what follows on it decides."""
    said = line.lower()
    dress = _DRESS.match(said)
    said = said[dress.end() :] if dress is not None else said
    if said.startswith(_STARTS):
        return "cut"
    if any(start.startswith(said) for start in _STARTS) or _HALF.fullmatch(said):
        return "open"
    return "keep"


class AnswerGate:
    """Lets the text of an answer through as it arrives, up to the first internal line. The
    beginning of a line that may still become one is held back until that is known."""

    def __init__(self) -> None:
        self._held = ""
        #: Whether part of the line at hand is out already: then it is not internal.
        self._inside = False
        self.closed = False

    def feed(self, text: str) -> str:
        """The part of `text` that may be shown now, with what was held before it."""
        if self.closed:
            return ""
        out: list[str] = []
        lines = (self._held + text).split("\n")
        self._held = ""
        for index, line in enumerate(lines):
            ended = index < len(lines) - 1
            verdict = "keep" if self._inside or not line else _judge(line)
            if verdict == "cut":
                self.closed = True
                break
            if not ended:
                if verdict == "keep":
                    out.append(line)
                    self._inside = self._inside or bool(line)
                else:
                    self._held = line
                break
            out.append(f"{line}\n")
            self._inside = False
        return "".join(out)

    def finish(self) -> str:
        """What is still held when nothing more comes."""
        held, self._held = self._held, ""
        return held


def answer_only(text: str) -> str:
    """`text` up to the first internal line; unchanged when it has none."""
    gate = AnswerGate()
    shown = gate.feed(text) + gate.finish()
    return shown.rstrip() if gate.closed else text
