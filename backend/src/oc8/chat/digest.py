"""A compact record of what a run did, stored on its assistant message.

One line per tool call (`tool args → outcome: preview`), capped, so a later
turn can be replayed to the model with the work behind an earlier answer
without carrying the tool results themselves. A restricted run keeps tool
names and outcomes only: arguments and previews may hold restricted data.

The previews are tool output -- third-party text -- replayed inside an
assistant turn, so the digest sits in the same nonce fence as any tool output
(`runtime.fencing.fence`). The fence is made once, when the digest is built
and stored, so a replayed chat keeps the same bytes turn after turn (its
prompt cache holds); digests stored before the fence existed replay as they
were written.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Final

from oc8.records.sources import without_numbers
from oc8.runtime.fencing import fence, one_line

DIGEST_LIMIT: Final = 1500
ARGS_LIMIT: Final = 200
PREVIEW_LIMIT: Final = 300

_OUTCOME: Final = {
    "done": "ok",
    "denied": "denied",
    "failed": "error",
    "awaiting_approval": "waiting",
}
_SPILLED: Final = re.compile(r'kept as file "([^"]+)"')
_TAG: Final = "tool_output"
#: What the fence adds around the lines (its nonce has a fixed length).
_FENCE_CHARS: Final = len(fence("", tag=_TAG))


def _marker(hidden: int) -> str:
    return f"… (+{hidden} more calls)"


def _line(call: dict[str, Any], *, run_id: uuid.UUID, restricted: bool) -> str:
    outcome = _OUTCOME.get(str(call.get("state")), str(call.get("state") or "unknown"))
    if restricted:
        return f"{call.get('tool')} → {outcome}"
    args = one_line(
        json.dumps(call.get("arguments") or {}, ensure_ascii=False, sort_keys=True, default=str),
        ARGS_LIMIT,
    )
    line = f"{call.get('tool')} {args} → {outcome}"
    # A number is good for its own run only.
    result = without_numbers(str(call.get("result") or ""))
    if outcome not in ("ok", "error") or not result:
        return line
    spilled = _SPILLED.search(result)
    if spilled:
        # Belted like every other piece of tool text, so the fence holds.
        name = one_line(spilled.group(1), PREVIEW_LIMIT)
        preview = f'file "{name}" — read_run_file(filename="{name}", run_id="{run_id}")'
    else:
        preview = one_line(result, PREVIEW_LIMIT)
    return f"{line}: {preview}" if preview else line


def build_work_digest(
    tool_calls: list[dict[str, Any]], *, run_id: uuid.UUID, restricted: bool
) -> str | None:
    """The digest of `tool_calls` in call order, or None when there are none."""
    if not tool_calls:
        return None
    lines = [_line(c, run_id=run_id, restricted=restricted) for c in tool_calls]
    # A restricted digest is oc8's own tool names and outcomes: nothing to fence.
    limit = DIGEST_LIMIT if restricted else DIGEST_LIMIT - _FENCE_CHARS
    kept: list[str] = []
    size = 0
    for index, line in enumerate(lines):
        # Reserve room for the marker, in case this is not the last line.
        reserve = len(_marker(len(lines) - index)) + 1
        if size + len(line) + (1 if kept else 0) > limit - (
            reserve if index < len(lines) - 1 else 0
        ):
            break
        size += len(line) + (1 if kept else 0)
        kept.append(line)
    if len(kept) < len(lines):
        kept.append(_marker(len(lines) - len(kept)))
    body = "\n".join(kept)
    return body if restricted else fence(body, tag=_TAG)
