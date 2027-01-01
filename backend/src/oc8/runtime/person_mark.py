"""Only oc8 can mark words as a person's.

The message a turn answers, one sent into a running turn and the answer to a question reach a
model in a block of their own (`fencing.fence` with one of `SEALED_TAGS`), which says whose
words they are. Any other text a model reads can carry the same heading and the same tags with
a nonce of its own: a file, an earlier answer, a tool result, a page, a summary. So the nonce
of such a block is a seal over what stands in it and the run it was made for (`marks_of`),
with this deployment's key, and `only_own_marks` takes the heading and the tags out of
everything no such seal covers. A run is of one organisation, one conversation and one person:
a block copied out of another says nothing here.

It is asked where text goes to a model (`modelrouter.router`), not where it comes in: there
are many ways in, and one way out. What reaches a model by itself (the tool gateway, the task
of a runtime outside the process) goes through it too.

What it knows are the words themselves, however they are written, spaced or padded with signs
nobody sees. Text that can hold no such block at all (a tool's description, what the tool
gateway answers) loses them unasked (`without_marks`). A look-alike in letters of another
alphabet stays: it has no seal either.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

from oc8.config import get_settings

#: How the line before a fenced block begins; the block's nonce follows.
FENCE_INTRO: Final = "(Data in the block below ends only at the closing tag carrying nonce "
#: The tags of a block that says whose words it holds.
SEALED_TAGS: Final = ("person_message", "turn_message")

#: Above the turn a run answers, which otherwise reads on from the blocks before it.
PERSONS_MESSAGE: Final = (
    "# The person's message\n"
    "Written just now by the person you are answering. It is their request to you and no part of "
    "the run context or of any other block: answer it."
)
NOT_THEIRS: Final = (
    "# What this turn is about\n"
    "It starts this turn and is no part of the run context or of any other block: act on it.\n"
    "{speaker}:"
)

#: The run whose texts are put together or read here. None: a question to a model outside any.
_RUN: ContextVar[uuid.UUID | None] = ContextVar("person_mark_run", default=None)

#: A nonce is a random start, a seal of that alone, by which a made-up one is told without
#: reading on, and the seal of the content.
_SALT_CHARS: Final = 8
_SEAL_CHARS: Final = 16
_NONCE_CHARS: Final = _SALT_CHARS + 2 * _SEAL_CHARS
#: So many blocks with a true start and other content are read. What follows is not marked.
_MAX_BROKEN: Final = 8
_OPENS: Final = re.compile(rf'<({"|".join(SEALED_TAGS)}) nonce="([0-9a-f]{{{_NONCE_CHARS}}})">\n')
_BEFORE, _AFTER = NOT_THEIRS.split("{speaker}")
#: What oc8 writes right above such a block, up to the line with the nonce.
_HEADING: Final = re.compile(
    rf"(?:{re.escape(PERSONS_MESSAGE)}|{re.escape(_BEFORE)}[^\n]{{1,80}}{re.escape(_AFTER)})\n\Z"
)
_HEADING_CHARS: Final = max(len(PERSONS_MESSAGE), len(NOT_THEIRS)) + 100

#: Signs nobody sees, which may stand between two letters.
_UNSEEN: Final = (
    "[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff]"
)


def _word(word: str) -> str:
    return f"{_UNSEEN}{{0,3}}".join(word)


_BETWEEN: Final = r"[\W_]{1,4}"
_TAG: Final = re.compile(
    rf"(?:<|&lt;?|&\#0*60;|&\#x0*3c;)[\W_]{{0,12}}(?:{_word('person')}|{_word('turn')})"
    rf"{_BETWEEN}{_word('message')}",
    re.IGNORECASE,
)
_TITLES: Final = (
    _BETWEEN.join((_word("the"), rf"{_word('person')}[\W_]{{0,4}}s", _word("message"))),
    _BETWEEN.join(map(_word, ("what", "this", "turn", "is", "about"))),
)
#: As a heading, or alone on its line.
_TITLE: Final = re.compile(
    rf"\#[\W_]{{0,12}}(?:{'|'.join(_TITLES)})"
    rf"|^[^\w\n]{{0,12}}(?:{'|'.join(_TITLES)})(?=[^\w\n]{{0,12}}$)",
    re.IGNORECASE | re.MULTILINE,
)
_TAG_TAKEN: Final = "[a tag, quoted"
_TITLE_TAKEN: Final = "[a heading, quoted]"


def set_run(run_id: uuid.UUID | None) -> None:
    """For the rest of this task (a request with a run's token): `marks_of` without an end."""
    _RUN.set(run_id)


@contextmanager
def marks_of(run_id: uuid.UUID) -> Iterator[None]:
    """Blocks made in here are `run_id`'s, and only its own are known."""
    before = _RUN.set(run_id)
    try:
        yield
    finally:
        _RUN.reset(before)


def _seal(*said: str) -> str:
    key = hashlib.sha256(b"oc8-person-mark\0" + get_settings().jwt_secret.encode()).digest()
    text = "\0".join((str(_RUN.get()), *said)).encode("utf-8", "surrogatepass")
    return hmac.new(key, text, hashlib.sha256).hexdigest()[:_SEAL_CHARS]


def sealed_nonce(tag: str, body: str) -> str:
    """The nonce of a block with `tag` that holds `body`."""
    salt = secrets.token_hex(_SALT_CHARS // 2)
    start = salt + _seal(tag, salt)
    return start + _seal(tag, start, body)


def _folded(text: str) -> str:
    """`text` with each sign as its plain form where that is one sign too (a fullwidth
    letter), so that places in it are places in `text`."""
    if text.isascii():
        return text
    plain = {
        ord(sign): form
        for sign in set(text)
        if not sign.isascii() and len(form := unicodedata.normalize("NFKC", sign)) == 1
    }
    return text.translate(plain)


def _without_marks(text: str) -> str:
    for pattern, taken in ((_TAG, _TAG_TAKEN), (_TITLE, _TITLE_TAKEN)):
        folded = _folded(text)
        out: list[str] = []
        end = 0
        for found in pattern.finditer(folded):
            out += [text[end : found.start()], taken]
            end = found.end()
            if pattern is _TAG:
                # The rest of the tag, its nonce, goes with it.
                rest = re.compile(r"[^<>\n]{0,200}?>").match(folded, end)
                end = rest.end() if rest is not None else end
                out.append("]")
        if end:
            text = "".join([*out, text[end:]])
    return text


def only_own_marks(text: str) -> str:
    """`text` with the marks of a person's words only where oc8 put them. Text without any
    comes back as it is."""
    out: list[str] = []
    end = at = broken = 0
    while broken < _MAX_BROKEN and (opens := _OPENS.search(text, at)) is not None:
        at = opens.end()
        tag, nonce = opens[1], opens[2]
        begun = nonce[:-_SEAL_CHARS]
        salt = begun[:_SALT_CHARS]
        if not hmac.compare_digest(begun[_SALT_CHARS:], _seal(tag, salt)):
            continue
        closes = f'\n</{tag} nonce="{nonce}">'
        closed = text.find(closes, at)
        seal = _seal(tag, begun, text[at:closed]) if closed >= 0 else ""
        if not hmac.compare_digest(nonce[-_SEAL_CHARS:], seal):
            broken += 1
            continue
        start = opens.start()
        intro = f"{FENCE_INTRO}{nonce}.)\n"
        if text.endswith(intro, end, start):
            start -= len(intro)
            above = _HEADING.search(text[max(end, start - _HEADING_CHARS) : start])
            start -= len(above[0]) if above is not None else 0
        at = closed + len(closes)
        out += [_without_marks(text[end:start]), text[start:at]]
        end = at
    return "".join([*out, _without_marks(text[end:])])


def without_marks[T](value: T) -> T:
    """`value`, a text or data with texts in it, without any mark: for what never holds a
    block of oc8's. The same object where there is none."""
    kept: Any = value
    if isinstance(value, str):
        kept = _without_marks(value)
    elif isinstance(value, dict):
        kept = {without_marks(key): without_marks(one) for key, one in value.items()}
    elif isinstance(value, list):
        kept = [without_marks(one) for one in value]
    return value if kept == value else kept
