"""Fencing text a person or a model wrote, before a model reads it.

Shared by every place that hands such text to a model as DATA: a message
someone sent into a running run and the answers to its questions
(`run_inputs`), the turn a chat run answers (`chat.turn_context`), what a
member pinned to a chat (`chat.context.manifest`: the manifest, pages,
knowledge-base names), and what an edition tool returned
(`agent.control_tools._execute_edition_tool`), and the context a decision
question is asked about (`decide.llm`).

The fence is unforgeable by construction, not by escaping: every block is
opened and closed with a fresh random nonce (`<tag nonce="…">` …
`</tag nonce="…">`), and the line before it says the block ends only at the
closing tag carrying that nonce. The content was written before the nonce
existed, so it cannot close the block -- whatever spelling or lookalike of a
close tag it uses. Two belts on top, both changing only what they match: a
literal occurrence of the nonce in the content is replaced (a negligible
chance, 64 random bits), and an ASCII `</` before one of oc8's own fence names
is escaped. Everything else reaches the model exactly as written -- HTML,
code, superscripts, fullwidth text.
"""

from __future__ import annotations

import re
import secrets
from typing import Final

from oc8.runtime.person_mark import FENCE_INTRO as FENCE_INTRO
from oc8.runtime.person_mark import SEALED_TAGS, sealed_nonce

_CONTROL_CHARS: Final = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")

#: Every fence tag oc8 wraps text in.
FENCE_TAGS: Final = (
    *SEALED_TAGS,
    "colleagues_message",
    "pinned_context",
    "tool_output",
    "asked_question",
    "board_spec",
    "decision_context",
)
_ASCII_CLOSE: Final = re.compile(
    r"</(?=\s*(?:" + "|".join(FENCE_TAGS) + r"))", re.IGNORECASE | re.ASCII
)
_NONCE_GONE: Final = "[nonce removed]"


def new_nonce() -> str:
    """A fresh nonce for one fenced block."""
    return secrets.token_hex(8)


def _belt(text: str, nonce: str | None = None) -> str:
    out = _ASCII_CLOSE.sub("<\\\\/", str(text))
    if nonce:
        out = re.sub(re.escape(nonce), _NONCE_GONE, out, flags=re.IGNORECASE)
    return out


def fence(text: str, *, tag: str) -> str:
    """`text` inside a `<tag>` block only oc8 can close, preceded by the line
    that names the block's nonce. One that says whose words it holds is sealed
    (`person_mark`), so that nobody else can open one either."""
    if tag in SEALED_TAGS:
        body = _belt(text)
        nonce = sealed_nonce(tag, body)
    else:
        nonce = new_nonce()
        body = _belt(text, nonce)
    return f'{FENCE_INTRO}{nonce}.)\n<{tag} nonce="{nonce}">\n{body}\n</{tag} nonce="{nonce}">'


def one_line(text: str, limit: int) -> str:
    """`text` on one line (control and line-separator characters become
    spaces, runs of whitespace one space), at most `limit` characters. For
    names placed on oc8's own lines; it does not fence."""
    flat = " ".join(_CONTROL_CHARS.sub(" ", _belt(text)).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def profile_line(text: str, limit: int) -> str:
    """`one_line` for text a member wrote about themselves (a display name),
    placed inside an `<external>` fence (`agent.provenance.fence`). That fence
    carries no nonce, so angle brackets -- which could close it early -- become
    spaces, and so does every other non-printable character (zero-width and
    bidi controls included), not only the line breaks `one_line` folds."""
    printable = "".join(" " if not ch.isprintable() or ch in "<>" else ch for ch in str(text))
    return one_line(printable, limit)
