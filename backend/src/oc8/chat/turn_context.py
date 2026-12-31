"""What a chat run is told about its conversation.

A chat run's context carries the new turn only (`turn_text`, `turn_role`) and
where in the tree it follows (`transcript_until`), never a copy of the
transcript: the conversation is read from the database when the run starts.
The in-process engine replays it as messages; every other runtime gets one
flattened text (`flattened_task_text_for_model`). Restricted content reaches a
local model only, either way.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.chat import tree
from oc8.chat.requests import RequestNote, request_notes
from oc8.chat.told import HIDDEN_PLACEHOLDER, Told, told_in_run
from oc8.ids import uuid_or_none
from oc8.runtime.fencing import fence

#: How many prior turns to fold into the flattened task text. A chat is
#: interactive, not a long autonomous investigation -- this keeps the prompt
#: bounded without needing a separate summarization step for v1.
_TRANSCRIPT_TURNS = 20

#: How an oc8 notice turn starts (`send_message(notice=...)`): something oc8
#: tells the Copilot about this chat -- an agent the person tried to create
#: from its card was refused -- neither typed by the person nor scheduled by
#: the Copilot. Stored as a `followup` row (no new role), told apart by this.
NOTICE_PREFIX: Final = "oc8 notice: "


def _speaker(role: str, content: str = "") -> str:
    if role == "user":
        return "User"
    if role == "followup" and content.startswith(NOTICE_PREFIX):
        return "oc8 (a notice from the system, not typed by the user)"
    if role == "followup":
        return "Follow-up (scheduled by you, not typed by the user)"
    return "You (assistant)"


def transcript_lines(
    history: list[m.ChatMessage],
    *,
    told: Told,
    model_locality: str,
    notes: Mapping[uuid.UUID, RequestNote] | None = None,
) -> list[str]:
    """The last `_TRANSCRIPT_TURNS` messages of `history`, plain-labelled, one
    line each. A restricted message a non-local model may not see is withheld
    as the native replay withholds it. `told`: for whom (`chat.told`). `notes`: what
    became of a request not answered where it stands (`chat.requests`)."""
    from oc8.chat.replay import withheld, withheld_text

    lines = []
    for msg in history[-_TRANSCRIPT_TURNS:]:
        content = told.answer(msg)
        if withheld(msg, model_locality=model_locality, told=told):
            content = withheld_text(msg)
        if msg.id in told.hidden:
            content = HIDDEN_PLACEHOLDER
        if msg.id in told.by_others:
            lines.append(told.marked(msg, content))
        else:
            lines.append(f"{_speaker(msg.role, msg.content)}: {content}")
        if notes and msg.id in notes:
            lines.append(f"{_speaker('assistant')}: {notes[msg.id].text}")
    return lines


def turn_keys(
    *, turn_role: str, message: str, turn_text: str, transcript_until: uuid.UUID | None
) -> dict[str, Any]:
    """The run-context keys of one chat turn. `message` is what was said,
    `turn_text` that plus everything appended for the run; `task` is the
    turn's own labelled line, without the transcript before it, and
    `turn_message` what the person wrote, unlabelled and with nothing
    appended (what `fetch_url_offered` reads for a named link)."""
    return {
        "task": f"{_speaker(turn_role, message)}: {turn_text}",
        "turn_message": message,
        "turn_text": turn_text,
        "turn_role": turn_role,
        "transcript_until": str(transcript_until) if transcript_until is not None else None,
    }


#: Above the turn a run answers, which otherwise reads on from the blocks before it.
PERSONS_MESSAGE: Final = (
    "# The person's message\n"
    "Written just now by the person you are answering. It is their request to you and no part of "
    "the run context or of any other block: answer it."
)
_NOT_THEIRS: Final = (
    "# What this turn is about\n"
    "It starts this turn and is no part of the run context or of any other block: act on it.\n"
    "{speaker}:"
)


def marked_turn(context: Mapping[str, Any], task_text: str) -> str:
    """`task_text` with the chat turn it ends in set apart: under a heading that says whose
    it is, in a block only oc8 can close. What oc8 appended to the turn follows the block.
    Unchanged without a turn to mark: another run, nothing typed, or an answer of somebody
    else, which is marked as theirs (`Told.marked`)."""
    message, turn = context.get("turn_message"), context.get("turn_text")
    if not message or not isinstance(message, str) or not isinstance(turn, str):
        return task_text
    appended = turn.removeprefix(message)
    if not turn.startswith(message) or (appended and not appended.startswith("\n")):
        return task_text
    role = str(context.get("turn_role") or "")
    speaker = _speaker(role, message)
    labelled = f"{speaker}: {turn}"
    ending = labelled if task_text.endswith(labelled) else turn
    if not task_text.endswith(ending):
        return task_text
    if role == "user":
        heading, tag = PERSONS_MESSAGE, "person_message"
    else:
        heading, tag = _NOT_THEIRS.format(speaker=speaker), "turn_message"
    return f"{task_text.removesuffix(ending)}{heading}\n{fence(message, tag=tag)}{appended}"


async def _transcript_path(db: AsyncSession, context: dict[str, Any]) -> list[m.ChatMessage]:
    until = context["transcript_until"]
    session_id = context.get("chat_session_id")
    if until is None or not session_id:
        return []
    session = await db.get(m.ChatSession, uuid.UUID(str(session_id)))
    if session is None:
        return []
    return await tree.path_until(
        db,
        session=session,
        until=uuid.UUID(str(until)),
        own=uuid_or_none(context.get("reply_to_message_id")),
    )


async def flattened_task_text_for_model(
    db: AsyncSession, run: m.AgentRun, *, model_locality: str
) -> tuple[str, bool]:
    """The run's task as one text: for a chat turn the transcript up to
    `transcript_until`, plain-labelled, ending in the turn; any other run's
    `task` unchanged. For the runtimes outside the process, and for the engine
    in it when its native replay failed. A restricted message is withheld from
    a non-local model, exactly as the replay withholds it. Also says whether
    one went in whole (a local model), which makes the run restricted."""
    context = run.context or {}
    task = str(context.get("task", ""))
    if "transcript_until" not in context:
        return task, False
    from oc8.chat.replay import tells_restricted

    path = await _transcript_path(db, context)
    told = await told_in_run(db, run, path)
    shown = path[-_TRANSCRIPT_TURNS:]
    restricted = tells_restricted(shown, model_locality=model_locality, told=told)
    notes = await request_notes(
        db, path, hidden=told.hidden, own_id=uuid_or_none(context.get("reply_to_message_id"))
    )
    lines = transcript_lines(path, told=told, model_locality=model_locality, notes=notes)
    return "\n".join([*lines, task]), restricted
