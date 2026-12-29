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
* what the CLI says itself, in the model's place, has the model `<synthetic>`: a failed
  call (`isApiErrorMessage`), or a filler where a torn-down leg is picked up;
* a line may reach the disk a moment AFTER the ack (seen: over a second), so one look is
  not enough to call a turn unfinished (see `Leg.open`);
* a turn that ends with no content at all leaves no line. It looks unfinished for ever.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any

from oc8.sandbox.shared_files import list_files, open_file
from oc8.sandbox.types import SandboxError

from .messages import text_of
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

    #: The last text for the operator that a turn ended with, as written. A later turn that
    #: has nothing for them, or fails, does not take it back. None if there is none, or if
    #: the model has sent something by tool since, and the tool took it.
    answer: str | None = None
    #: What the last turn that ended wrote last, whoever it is for; None if nothing.
    closing: str | None = None
    #: `closing` is not the model's: it is the CLI's report of a failed call.
    failed: bool = False
    #: The last text of the model in any turn, working notes included.
    last_text: str | None = None
    #: What the model sent by tool, as the operator got it.
    by_tool: tuple[str, ...] = ()
    #: The last line belongs to a turn that has not ended -- or ended with no content.
    open: bool = False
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
    leg = _leg(lines[1:] if cut else lines)
    if leg is not None and cut:
        # What it began with is not among the lines. The next prompt is not its first.
        return replace(leg, prompts=leg.prompts + 1)
    return leg


def _leg(lines: list[bytes]) -> Leg | None:
    answer: str | None = None
    #: The answer before the model sent something by tool, and the calls it did that with.
    before: str | None = None
    sends: set[str | None] = set()
    closing: str | None = None
    last_text: str | None = None
    by_tool: list[str] = []
    failed = open_ = asked_again = known = False
    prompts = 0
    for line in lines:
        if b'"assistant"' not in line and b'"user"' not in line:
            continue
        if len(line) > MAX_TURN_BYTES:
            known = open_ = True
            if b'"assistant"' in line:
                # Not read, and what was said before it was not the last.
                answer = before = last_text = None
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
            sends -= _refused(message.get("content"))
            if answer is None and not sends:
                answer = before
            prompt = _prompt(entry, message.get("content"))
            if prompt is not None:
                prompts += 1
                asked_again = prompt.startswith(_ASKED_AGAIN)
            continue
        failed_call = bool(entry.get("isApiErrorMessage"))
        if message.get("model") == "<synthetic>" and not failed_call:
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        known = True
        for part in content:
            if isinstance(part, dict) and part.get("name") in _SENDS:
                # It goes out by itself, and is later than what the model said before.
                if answer is not None:
                    before, sends = answer, set()
                answer = None
                sends.add(part["id"] if isinstance(part.get("id"), str) else None)
                if isinstance(part.get("input"), dict):
                    by_tool.append(text_of(part["input"]))
        texts = [
            part["text"]
            for part in content
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            and part["text"].strip()
        ]
        text = "\n".join(texts) or None
        if not failed_call:
            last_text = text or last_text
        open_ = message.get("stop_reason") in (None, "tool_use")
        if not open_:
            closing, failed = text, failed_call and text is not None
            if text is not None and not failed_call and visible(text):
                answer = text
    if not known:
        return None
    return Leg(answer, closing, failed, last_text, tuple(by_tool), open_, prompts, asked_again)


def _refused(content: Any) -> set[str]:
    """The calls that came back as an error."""
    if not isinstance(content, list):
        return set()
    return {
        part["tool_use_id"]
        for part in content
        if isinstance(part, dict)
        and part.get("is_error") is True
        and isinstance(part.get("tool_use_id"), str)
    }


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


def without_internal(text: str, *, unclosed: bool = False) -> str:
    """`<internal>` is how a model marks what it does not want sent. One never closed
    withholds the rest; the harness lets it stay, as `unclosed` does. No regular expression
    here and below: with many marks that are not closed it searches to the end for each, and
    holds every thread of the worker meanwhile."""
    kept, at = [], 0
    while (start := text.find("<internal>", at)) >= 0:
        end = text.find("</internal>", start)
        if end < 0 and unclosed:
            break
        kept.append(text[at:start])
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


def reminds(text: str) -> bool:
    """Whether the harness asks again after a turn that ended with this text: there is some,
    by its own rule, and no envelope for the operator, not even an empty one."""
    if any(to == ROUTE_NAME for _, _, to, _ in _envelopes(text)):
        return False
    return bool(without_internal(text, unclosed=True).strip())
