"""Concurrency-safe writes to ``agent_run.context``.

Two writers share that JSONB column: the executor records a run's outcome, and
the approvals endpoint records an operator's decision on a run that is still
going. Both used to read it into Python, merge, and write the whole object back
-- a read-modify-write with no lock in between, so whichever committed second
erased the other's key. The decision is the one that matters: the operator sees
"approved" and the action never happens, rarely and unreproducibly.

The fix is to stop reading it into Python at all. Each function here merges
inside ONE statement, so Postgres' own row locking serialises them: under READ
COMMITTED a second UPDATE waits for the first to commit and then re-evaluates
its expression against the NEW row. Neither writer needs to know the other
exists, which is the property an explicit lock would not have given us -- both
sides would have had to remember to take it.

`run_cancellation` and `run_message` avoid the same hazard by being side tables.
This column predates that pattern and is read by too many callers to move now.
"""

from __future__ import annotations

import json
import re
import weakref
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy import Text, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import object_session
from sqlalchemy.orm.attributes import set_committed_value

from oc8.models.run import AgentRun

#: On a session: the transaction that last wrote a run's context here.
_WRITTEN_IN = "oc8.run_context.written_in"

_MERGE = text(
    "UPDATE agent_run SET context = context || :patch WHERE id = :id RETURNING context"
).bindparams(bindparam("patch", type_=JSONB))

#: `coalesce` because the key is absent until the first decision, and `||` on a
#: NULL jsonb yields NULL -- which would wipe the whole column rather than
#: create the list.
_APPEND = text(
    "UPDATE agent_run SET context = jsonb_set("
    "  context, '{resolved_tool_approvals}',"
    "  coalesce(context->'resolved_tool_approvals', '[]'::jsonb) || :entry"
    ") WHERE id = :id RETURNING context"
).bindparams(bindparam("entry", type_=JSONB))

#: Same append-not-overwrite shape as _APPEND above, targeting `toolCalls`
#: instead of `resolved_tool_approvals`. Lets a live run's tool calls become
#: visible (to a page reload, not just an open WS tab) one at a time as the
#: engine's step loop executes them, instead of only once at the very end
#: when executor.py's own merge_context({"toolCalls": result.tool_calls, ...})
#: writes the whole list in one shot. That final write stays authoritative
#: (it also carries "output"/"steps", which this call never touches) -- these
#: incremental appends just mean it's no longer the FIRST time toolCalls ever
#: appears in the row.
_APPEND_TOOL_CALL = text(
    "UPDATE agent_run SET context = jsonb_set("
    "  context, '{toolCalls}',"
    "  coalesce(context->'toolCalls', '[]'::jsonb) || :entry"
    ") WHERE id = :id RETURNING context"
).bindparams(bindparam("entry", type_=JSONB))


#: On a run's context: a model call of it was refused because of restricted content
#: (`modelrouter.router.LOCAL_MODEL_NEEDED`). A container makes its own words of the
#: refusal, so the gateway notes it for whoever answers the chat.
LOCAL_MODEL_NEEDED_KEY: Final = "local_model_needed"


def _adopt(run: AgentRun, context: dict[str, Any]) -> dict[str, Any]:
    """Put the stored value on the instance WITHOUT marking it dirty.

    A plain assignment would queue an ORM flush that writes the whole object
    back -- reintroducing exactly the read-modify-write this module exists to
    remove, just with a shorter window.
    """
    set_committed_value(run, "context", context)
    session = object_session(run)
    transaction = session.get_transaction() if session is not None else None
    if session is not None and transaction is not None:
        session.info[_WRITTEN_IN] = weakref.ref(transaction)
    return context


def holds_run_row(db: AsyncSession) -> bool:
    """Whether the current transaction wrote a run's context here, and so holds
    that run's row until it ends."""
    written_in = db.info.get(_WRITTEN_IN)
    transaction = written_in() if written_in is not None else None
    return transaction is not None and transaction is db.sync_session.get_transaction()


#: Only onto the same event of the same login: the trigger may have been changed
#: since the run was queued. One from before the key existed stays without it.
_APPEND_MESSAGES = text(
    "UPDATE agent_run SET context = jsonb_set("
    "  context, '{event_origin,messages}', (context->'event_origin'->'messages') || :messages"
    ") WHERE id = :id AND (context->'event_origin') - 'messages' = :origin RETURNING context"
).bindparams(bindparam("messages", type_=JSONB), bindparam("origin", type_=JSONB))


async def append_event_messages(db: AsyncSession, run: AgentRun, origin: dict[str, Any]) -> None:
    """A message folded onto the waiting `run` counts as one that started it
    (`data_rights.conversation`): add those of `origin` to the run's own."""
    same = {key: value for key, value in origin.items() if key != "messages"}
    stored = (
        await db.execute(
            _APPEND_MESSAGES, {"messages": origin["messages"], "origin": same, "id": run.id}
        )
    ).scalar_one_or_none()
    if stored is not None:
        _adopt(run, stored)


_APPEND_CARD = text(
    "UPDATE agent_run SET context = jsonb_set(context, '{rendered_components}',"
    "  coalesce(context->'rendered_components', '[]'::jsonb) || jsonb_build_array(:card)"
    ") WHERE id = :id RETURNING context"
).bindparams(bindparam("card", type_=JSONB))


async def append_card(db: AsyncSession, run: AgentRun, card: dict[str, Any]) -> None:
    """Add a card to those `run` shows, in one statement: two calls at once keep both."""
    stored = (await db.execute(_APPEND_CARD, {"card": card, "id": run.id})).scalar_one()
    _adopt(run, stored)


#: The row's own clock stays: a waiting run's is what a stranded one is found by.
_APPEND_TASK = text(
    "UPDATE agent_run SET context = jsonb_set("
    "  context, '{task}', to_jsonb((context->>'task') || E'\\n\\n' || CAST(:more AS text))"
    ") WHERE id = :id RETURNING context"
)


async def append_task_text(db: AsyncSession, run: AgentRun, more: str) -> None:
    """Add what a fire folded onto the waiting `run` brings to its task."""
    stored = (await db.execute(_APPEND_TASK, {"more": more, "id": run.id})).scalar_one()
    _adopt(run, stored)


async def merge_context(db: AsyncSession, run: AgentRun, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge `patch` into the run's context, keeping every key it does not name."""
    stored = (await db.execute(_MERGE, {"patch": patch, "id": run.id})).scalar_one()
    return _adopt(run, stored)


_WRITE_BACK = text(
    "UPDATE agent_run SET context = (context - CAST(:removed AS text[])) || :patch "
    "WHERE id = :id RETURNING context"
).bindparams(bindparam("patch", type_=JSONB), bindparam("removed", type_=ARRAY(Text)))


async def write_back_context(
    db: AsyncSession,
    run: AgentRun,
    *,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> dict[str, Any]:
    """Write back what a request changed in its own copy of the context.

    `before` is the (deep-copied) context the request started from, `after`
    its edited copy. Only the keys it changed or removed are written, in one
    statement, so whatever else wrote the row meanwhile -- a tool's
    `merge_context` during the same request (`suggestions`, `parts`, ...), or
    another writer altogether -- survives. A key both changed is the
    request's: it is the last writer, exactly as before.
    """
    patch = {
        key: value for key, value in after.items() if key not in before or before[key] != value
    }
    removed = [key for key in before if key not in after]
    if not patch and not removed:
        return dict(run.context or {})
    stored = (
        await db.execute(_WRITE_BACK, {"patch": patch, "removed": removed, "id": run.id})
    ).scalar_one()
    return _adopt(run, stored)


_DROP_KEYS = text(
    "UPDATE agent_run SET context = context - CAST(:keys AS text[]) "
    "WHERE id = :id RETURNING context"
).bindparams(bindparam("keys", type_=ARRAY(Text)))


async def drop_context_keys(db: AsyncSession, run: AgentRun, keys: list[str]) -> dict[str, Any]:
    """Remove `keys` from the run's context in one statement, keeping every
    other key whoever wrote it."""
    stored = (await db.execute(_DROP_KEYS, {"keys": keys, "id": run.id})).scalar_one()
    return _adopt(run, stored)


async def append_resolved_approval(
    db: AsyncSession, run: AgentRun, entry: dict[str, Any]
) -> dict[str, Any]:
    """Append one decision to `resolved_tool_approvals`.

    An append, not a whole-list write: two operators deciding two held calls at
    the same moment would otherwise each write a one-element list built from
    their own snapshot, and the run would resume having forgotten one of them.
    """
    stored = (await db.execute(_APPEND, {"entry": [entry], "id": run.id})).scalar_one()
    return _adopt(run, stored)


_APPEND_TEXT_AUTHOR = text(
    "UPDATE agent_run SET context = CASE"
    " WHEN context->'__text_authors' @> :entry THEN context"
    " ELSE jsonb_set(context, '{__text_authors}',"
    "  coalesce(context->'__text_authors', '[]'::jsonb) || :entry) END "
    "WHERE id = :id RETURNING context"
).bindparams(bindparam("entry", type_=JSONB))


async def append_text_author(db: AsyncSession, run: AgentRun, author: str | None) -> dict[str, Any]:
    """Add one author of free text to the run's list, once each
    (`data_rights.asker.record_text_author`). An append, like the above."""
    stored = (await db.execute(_APPEND_TEXT_AUTHOR, {"entry": [author], "id": run.id})).scalar_one()
    return _adopt(run, stored)


def _with_more(key: str, more: str) -> str:
    """The list under `key` and `more` together, each once; NULL when empty."""
    return (
        '(SELECT jsonb_agg(DISTINCT e COLLATE "C" ORDER BY e COLLATE "C")'
        "  FROM jsonb_array_elements_text("
        f"   CASE WHEN jsonb_typeof(context->'{key}') = 'array'"
        f"    THEN context->'{key}' ELSE '[]'::jsonb END || :{more}) AS e)"
    )


_APPEND_DATA_AREAS = text(
    "UPDATE agent_run SET context = context || :unasked || jsonb_strip_nulls(jsonb_build_object("
    f" 'data_areas', {_with_more('data_areas', 'entries')},"
    f" 'data_areas_read_by', {_with_more('data_areas_read_by', 'readers')}"
    ")) WHERE id = :id RETURNING context"
).bindparams(
    bindparam("entries", type_=JSONB),
    bindparam("readers", type_=JSONB),
    bindparam("unasked", type_=JSONB),
)


async def append_data_areas(
    db: AsyncSession, run: AgentRun, entries: list[str], *, readers: list[str], unasked: bool
) -> dict[str, Any]:
    """Add to the entries of what the run read and to who read them, sorted,
    once each, and to the mark that some of it was read for nobody's rights
    (`data_rights.touched`). An append, like the above."""
    stored = (
        await db.execute(
            _APPEND_DATA_AREAS,
            {
                "entries": entries,
                "readers": readers,
                "unasked": {"data_areas_unasked": True} if unasked else {},
                "id": run.id,
            },
        )
    ).scalar_one()
    return _adopt(run, stored)


_APPEND_CONSUMED = text(
    "UPDATE agent_run SET context = jsonb_set("
    "  context, '{consumed_tool_approvals}',"
    "  coalesce(context->'consumed_tool_approvals', '[]'::jsonb) || :entry"
    ") WHERE id = :id RETURNING context"
).bindparams(bindparam("entry", type_=JSONB))


async def append_consumed_approval(
    db: AsyncSession, run: AgentRun, entry: dict[str, Any]
) -> dict[str, Any]:
    """Record that one approval was used up by the call it approved. An
    append, like the writers above: a decision landing concurrently must not
    be lost, nor this mark."""
    stored = (await db.execute(_APPEND_CONSUMED, {"entry": [entry], "id": run.id})).scalar_one()
    return _adopt(run, stored)


_APPEND_ONCE = text(
    "UPDATE agent_run SET context = jsonb_set("
    "  context, ARRAY[CAST(:key AS text)], coalesce(context->:key, '[]'::jsonb) || :entry"
    ") WHERE id = :id AND NOT coalesce(context->:key, '[]'::jsonb) @> :entry RETURNING context"
).bindparams(bindparam("entry", type_=JSONB), bindparam("key", type_=Text))


async def append_once(db: AsyncSession, run: AgentRun, key: str, entry: str) -> bool:
    """Append `entry` to the list under `key`; False if it is in there. An append, like
    the writers above: of two calls at once one finds the other's."""
    params = {"entry": [entry], "key": key, "id": run.id}
    stored = (await db.execute(_APPEND_ONCE, params)).scalar_one_or_none()
    if stored is None:
        return False
    _adopt(run, stored)
    return True


_RESOLVE_DIRECT_ACCESS = text(
    "UPDATE agent_run SET context = jsonb_set("
    "  context || :latest, '{declined_direct_access}',"
    "  coalesce(context->'declined_direct_access', '[]'::jsonb) || :declined"
    ") WHERE id = :id RETURNING context"
).bindparams(bindparam("latest", type_=JSONB), bindparam("declined", type_=JSONB))


_APPEND_WORKSPACE_FILE = text(
    "UPDATE agent_run SET context = jsonb_set("
    "  context, '{workspace_files}',"
    "  coalesce(context->'workspace_files', '[]'::jsonb) || :entry"
    ") WHERE id = :id RETURNING context"
).bindparams(bindparam("entry", type_=JSONB))


async def append_workspace_file(
    db: AsyncSession, run: AgentRun, entry: dict[str, Any]
) -> dict[str, Any]:
    """Record one file the run's shell handed back from its workspace
    (`sha256`, `name`, `file_id`, `size`): what later hand-backs are counted
    against and matched with. An append, like the writers above."""
    stored = (
        await db.execute(_APPEND_WORKSPACE_FILE, {"entry": [entry], "id": run.id})
    ).scalar_one()
    return _adopt(run, stored)


async def record_direct_access_answer(
    db: AsyncSession, run: AgentRun, entry: dict[str, Any]
) -> dict[str, Any]:
    """Record a person's answer to a direct-access offer on the run that asked.

    `resolved_direct_access` is the LATEST answer -- what the resumed run is
    told. A decline is also appended to `declined_direct_access`, so a later
    answer about another connection in the same run cannot overwrite it and
    let the Copilot offer the declined one again. One statement, as above.
    """
    declined = [entry["tool_key"]] if entry.get("decision") == "reject" else []
    stored = (
        await db.execute(
            _RESOLVE_DIRECT_ACCESS,
            {"latest": {"resolved_direct_access": entry}, "declined": declined, "id": run.id},
        )
    ).scalar_one()
    return _adopt(run, stored)


async def append_tool_call(
    db: AsyncSession, run: AgentRun, entry: dict[str, Any]
) -> dict[str, Any]:
    """Append one tool-call trace entry to `toolCalls` as the engine's step
    loop executes it, so it's visible to a fresh page load mid-run -- not
    just the one whole-list write executor.py still makes when the run ends.
    Same shape as `append_resolved_approval` and for the same reason: many
    calls happen across one run, and a read-modify-write in Python would
    lose one under concurrent writers to this row (a live steering message,
    an approval decision) exactly like resolved_tool_approvals's docstring
    describes.
    """
    stored = (await db.execute(_APPEND_TOOL_CALL, {"entry": [entry], "id": run.id})).scalar_one()
    return _adopt(run, stored)


# C0/C1 controls plus line/paragraph separators and bidi overrides/isolates,
# which could visually reorder a chip.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]+")


def _suggestion_text(item: Any) -> str | None:
    """A chip's text. Models that know `ask_user`'s `{key, label}` options
    sometimes hand those here, as objects or as JSON written into the string;
    the person should see the label, never the braces."""
    if isinstance(item, Mapping):
        label = item.get("label")
        return label if isinstance(label, str) else None
    if not isinstance(item, str):
        return None
    stripped = item.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return item
        if isinstance(parsed, Mapping):
            label = parsed.get("label")
            return label if isinstance(label, str) else None
    return item


def clean_suggestions(raw: list[Any]) -> list[str]:
    """Model-written, untrusted: control characters out, trimmed, empties
    dropped, an option object reduced to its label, anything else that is
    not a string skipped, 120 characters each, three at most."""
    out: list[str] = []
    for item in raw:
        text_ = _suggestion_text(item)
        if text_ is None:
            continue
        chip = _CONTROL_CHARS.sub(" ", text_).strip()[:120].strip()
        if chip:
            out.append(chip)
    return out[:3]


_TAKE_DIRECT_ACCESS = text(
    "UPDATE agent_run SET context = context - 'resolved_direct_access' "
    "WHERE id = :id RETURNING context"
)


async def take_direct_access_answer(db: AsyncSession, run: AgentRun) -> dict[str, Any]:
    """Consume the offer answer that woke this leg, in the leg's own
    transaction: a later leg (woken by something else) must not be told it
    again. Declines stay in `declined_direct_access`. One statement, as above."""
    stored = (await db.execute(_TAKE_DIRECT_ACCESS, {"id": run.id})).scalar_one()
    return _adopt(run, stored)
