"""What the harness's own transcript says about a turn: is it over, and was it sent?

The ack in outbound.db is written when a turn's result arrives, BEFORE its message is
(`poll-loop.ts`, `markCompleted` then `dispatchResultText`), and also when the harness is
about to ask for the same answer again because it was not wrapped in `<message>`. So the
ack alone does not say that nothing more is coming; this file does.

Shapes read off the pinned CLI (claude-code 2.1.197, driven with a scripted model):

* one JSON object a line, one line per content block; the harness takes the LAST text
  block of a turn as its result, so that is the one that counts here;
* `stop_reason` is on every assistant line: `tool_use` means the turn goes on;
* a prompt, the harness's reminder included, is a `user` line without a tool result;
* a line may reach the disk a moment AFTER the ack, so one look is not enough to call a
  turn unfinished (see `Leg.open`);
* a turn that ends with no content at all leaves no line. It looks unfinished for ever.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from oc8.sandbox.shared_files import list_files, open_file
from oc8.sandbox.types import SandboxError

from .session_db import ROUTE_NAME

#: Of a longer transcript the end is read: the last turn is what is asked for.
MAX_TRANSCRIPT_BYTES = 8 * 1024 * 1024
#: One line is one block of a turn. Nobody reads an answer that is longer.
MAX_TURN_BYTES = 1024 * 1024

#: How the harness begins the reminder it sends once, when an answer was not wrapped.
_ASKED_AGAIN = "<system>Your response was not delivered"
#: The harness's own tools that write to the operator, as the model sees them.
_SENDS = ("mcp__nanoclaw__send_message", "mcp__nanoclaw__send_card")
_ENVELOPE = re.compile(r'<message\s+to="([^"]+)"\s*>')


@dataclass(frozen=True)
class Leg:
    """The transcript since this container was started."""

    #: The last text of a turn that ended, as written; None if there is none, or if the
    #: model has sent something by tool since.
    answer: str | None = None
    #: The last text of any turn, working notes included.
    last_text: str | None = None
    #: `answer` is the harness's report of a failed model call.
    error: bool = False
    #: The last line belongs to a turn that has not ended -- or ended with no content.
    open: bool = False
    #: A turn ended after `answer` (or without one) and wrote no text.
    silent: bool = False
    prompts: int = 0
    #: The last prompt is the harness's reminder. It reminds once.
    asked_again: bool = False


def _files(session: str) -> dict[str, os.stat_result]:
    return {
        path: info
        for path, info in list_files(session, "claude-home/projects")
        if path.endswith(".jsonl") and os.path.basename(os.path.dirname(path)) != "subagents"
    }


def sizes(session: str) -> dict[str, int]:
    """How far each transcript reaches now. A resumed run goes on in the same file, and
    what an earlier leg said is no answer of this one."""
    try:
        return {path: info.st_size for path, info in _files(session).items()}
    except (OSError, SandboxError):
        return {}


def read_leg(session: str, since: Mapping[str, int] | None = None) -> Leg | None:
    """What was written since `since`; None if there is nothing this file understands.
    Never raises: it is asked on the way out of a run, and must not end one. The container
    can write all of it, so no link is followed and only so much is read."""
    try:
        files = _files(session)
        if not files:
            return None
        newest = max(files, key=lambda path: files[path].st_mtime)
        with os.fdopen(open_file(session, newest), "rb") as fh:
            start = (since or {}).get(newest, 0)
            end = os.fstat(fh.fileno()).st_size
            cut = end - start > MAX_TRANSCRIPT_BYTES
            fh.seek(end - MAX_TRANSCRIPT_BYTES if cut else start)
            lines = fh.read(MAX_TRANSCRIPT_BYTES).split(b"\n")
    except (OSError, SandboxError):
        return None
    return _leg(lines[1:] if cut else lines)


def _leg(lines: list[bytes]) -> Leg | None:
    answer: str | None = None
    last_text: str | None = None
    error = open_ = silent = asked_again = False
    prompts = 0
    known = False
    for line in lines:
        if len(line) > MAX_TURN_BYTES:
            if b'"assistant"' in line or b'"user"' in line:
                known, open_, silent = True, True, False
            if b'"assistant"' in line:
                # Not read, and what was said before it was not the last.
                answer = last_text = None
            continue
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        message = entry.get("message")
        if entry.get("type") not in ("user", "assistant") or not isinstance(message, dict):
            continue
        if entry["type"] == "user":
            known = open_ = True
            silent = False
            prompt = _prompt(entry, message.get("content"))
            if prompt is not None:
                prompts += 1
                asked_again = prompt.startswith(_ASKED_AGAIN)
            continue
        failed_call = bool(entry.get("isApiErrorMessage"))
        if message.get("model") == "<synthetic>" and not failed_call:
            # The CLI's own filler where a torn-down leg is picked up, no word of the model.
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        known = True
        if any(isinstance(p, dict) and p.get("name") in _SENDS for p in content):
            # What it says now goes out by itself, and is later than what it said before.
            answer = None
        texts = [
            part["text"]
            for part in content
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            and part["text"].strip()
        ]
        text = "\n".join(texts) or None
        last_text = text or last_text
        ended = message.get("stop_reason") not in (None, "tool_use")
        open_ = not ended
        silent = ended and text is None
        if ended and text is not None:
            answer, error = text, failed_call
    if not known:
        return None
    return Leg(answer, last_text, error, open_, silent, prompts, asked_again)


def _prompt(entry: dict[str, Any], content: Any) -> str | None:
    """The text of a prompt; None for a tool result and for what the CLI tells itself."""
    if entry.get("isMeta") or entry.get("isCompactSummary"):
        return None
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts = [part for part in content if isinstance(part, dict)]
    if any(part.get("type") == "tool_result" for part in parts):
        return None
    return "\n".join(str(part.get("text") or "") for part in parts)


def same(text: str) -> str:
    """A text as it is compared: the harness trims, oc8 trims, neither says how."""
    return " ".join(text.split())


def without_internal(text: str) -> str:
    """`<internal>` is how a model marks what it does not want sent. One never closed
    withholds the rest. No regular expression here and below: with many marks that are not
    closed it searches to the end for each, and holds every thread of the worker meanwhile."""
    kept, at = [], 0
    while (start := text.find("<internal>", at)) >= 0:
        kept.append(text[at:start])
        end = text.find("</internal>", start)
        if end < 0:
            return "".join(kept)
        at = end + len("</internal>")
    return "".join(kept) + text[at:]


def _envelopes(text: str) -> Iterator[tuple[int, int, str, str]]:
    """Each `<message to="...">...</message>`: where it begins and ends, to whom, what."""
    at = 0
    while head := _ENVELOPE.search(text, at):
        end = text.find("</message>", head.end())
        if end < 0:
            return
        at = end + len("</message>")
        yield head.start(), at, head[1], text[head.end() : end].strip()


def visible(text: str) -> str:
    """What of a text an operator may read: nothing marked internal, no envelope."""
    text = without_internal(text)
    kept, at = [], 0
    for start, end, _, body in _envelopes(text):
        kept += [text[at:start], body]
        at = end
    return ("".join(kept) + text[at:]).strip()


def sent_by_harness(text: str) -> list[str]:
    """The messages the harness delivers out of a turn's text: only what is wrapped, and
    only to the one name it knows here. It does not look at `<internal>`."""
    return [body for _, _, to, body in _envelopes(text) if to == ROUTE_NAME and body]
