"""What became of the messages of a chat that are not answered where they stand.

A person may write on while an earlier message of theirs is still at work, or waits
for days on an approval card: the new one gets a turn of its own beside it. That turn
is told the conversation, and in it the earlier message, for which nothing says that
it is taken care of. A model reads that as something to do and does it a second time.

So the state of its run is read anew for every turn and said right after it
(`request_notes`), and for one a summary covers beside the summary (`still_open_block`).
It is the state alone: never what the run did or asks for, which whoever wrote the turn,
or its model, may not be allowed to see.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.touched import ASKED_BY_RUN
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.runtime.fencing import one_line
from oc8.runtime.internal_text import REQUEST_STATE_HEADER, SUMMARISED_STATE_HEADER
from oc8.runtime.states import TERMINAL, RunState

_NOT_AGAIN: Final = "Do not do it again in this turn; answer what is written after it."
#: Once it has ended, the person may want the same again, and only they say so.
_UNLESS_ANEW: Final = (
    "Do not do it again unless the person asks for it anew; answer what is written after it."
)
_OPEN: Final = {
    RunState.WAITING_FOR_APPROVAL: (
        "Not answered yet: it has a run of its own, which waits for the decision on an "
        "approval card. What the card asks for has not been carried out. It is decided on "
        "the card alone, never by a message."
    ),
    RunState.WAITING_FOR_INPUT: (
        "Not answered yet: it has a run of its own, which waits for the answer to a question "
        "it asked and then goes on with it."
    ),
    RunState.QUEUED: "Not answered yet: it has a run of its own, which will answer it.",
    RunState.RUNNING: "Not answered yet: it has a run of its own, which will answer it.",
}
_ANSWERED_LATER: Final = "Its own run has finished; the answer stands further on."
_FINISHED: Final = "Its own run has finished meanwhile; the answer is not shown here."
_BROKE_OFF: Final = (
    "Its own run ended without finishing it ({state}). Whether a part was carried out is not "
    "known here. Do not do it again unless the person asks for it anew."
)
#: Whoever wrote the turn may not see the message: not its state either.
_HIDDEN: Final = "It has a run of its own and is not for this turn."
#: In a text that is kept, for a run that has not ended.
_LASTING: Final = (
    "It has a run of its own, and what became of it is said anew for every turn. Do not "
    "write down that it is open, waits or is to be done."
)
#: How many messages a summary covers are named with their state, and how much of each.
_NAMED: Final = 10
_WORDS: Final = 120


@dataclass(frozen=True)
class RequestNote:
    #: As it is now.
    text: str
    #: What may be kept of it.
    lasting: str
    #: Its run has not ended.
    unfinished: bool = False
    #: The answer further on in the conversation.
    answer_id: uuid.UUID | None = None
    hidden: bool = False


def _note(state: str, *, hidden: bool, answer_id: uuid.UUID | None) -> RequestNote:
    run_state = RunState(state)
    unfinished = run_state not in TERMINAL
    if hidden:
        said = _HIDDEN
    elif unfinished:
        said = f"{_OPEN[run_state]} {_NOT_AGAIN}"
    elif answer_id is not None:
        said = f"{_ANSWERED_LATER} {_UNLESS_ANEW}"
    elif run_state is RunState.DONE:
        said = f"{_FINISHED} {_UNLESS_ANEW}"
    else:
        said = _BROKE_OFF.format(state=state)
    return RequestNote(
        text=f"{REQUEST_STATE_HEADER}\n{said}",
        lasting=f"{REQUEST_STATE_HEADER}\n{_LASTING if unfinished and not hidden else said}",
        unfinished=unfinished,
        answer_id=answer_id,
        hidden=hidden,
    )


def _run_named(message: m.ChatMessage) -> uuid.UUID | None:
    """The run a message names itself: the one a follow-up started, or the one whose
    question the person answered. A person's other messages name none."""
    if message.run_id is not None:
        return message.run_id
    for part in message.parts or []:
        if isinstance(part, dict) and part.get(ASKED_BY_RUN):
            return uuid_or_none(part[ASKED_BY_RUN])
    return None


def _answered_by(message: m.ChatMessage, answer: m.ChatMessage) -> bool:
    if answer.role != "assistant":
        return False
    named = _run_named(message)
    return answer.reply_to_id == message.id or (named is not None and answer.run_id == named)


async def request_notes(
    db: AsyncSession,
    path: Sequence[m.ChatMessage],
    *,
    hidden: Collection[uuid.UUID] = (),
    own_id: uuid.UUID | None = None,
) -> dict[uuid.UUID, RequestNote]:
    """By message on `path` that no answer of its own follows directly, what became of
    it. One whose run nobody knows (a restore leaves runs out) has no note. `hidden`:
    those whose content the turn's writer may not see. `own_id`: the message the turn
    itself answers. One read for all of them, none when every message is answered."""
    asked: list[tuple[m.ChatMessage, m.ChatMessage | None]] = []
    for index, message in enumerate(path):
        if message.role == "assistant" or message.id == own_id:
            continue
        following = path[index + 1] if index + 1 < len(path) else None
        if following is not None and (
            _answered_by(message, following)
            # oc8's own words, or an answer from before it said what it answers.
            or (following.role == "assistant" and following.reply_to_id is None)
        ):
            continue
        asked.append((message, following))
    if not asked:
        return {}
    replies_to = m.AgentRun.context["reply_to_message_id"].astext
    named = {run_id for message, _ in asked if (run_id := _run_named(message)) is not None}
    rows = await db.execute(
        select(m.AgentRun.id, m.AgentRun.state, replies_to)
        .where(
            m.AgentRun.tenant_id == path[0].tenant_id,
            m.AgentRun.source == "chat",
            m.AgentRun.context["chat_session_id"].astext == str(path[0].session_id),
            or_(
                replies_to.in_([str(message.id) for message, _ in asked]),
                one_of(m.AgentRun.id, named),
            ),
        )
        .order_by(m.AgentRun.created_at, m.AgentRun.id)
    )
    runs = [(run_id, str(state), answers) for run_id, state, answers in rows]
    notes: dict[uuid.UUID, RequestNote] = {}
    for message, following in asked:
        own_run = _run_named(message)
        of_it = {
            run_id: state
            for run_id, state, answers in runs
            if run_id == own_run or (own_run is None and answers == str(message.id))
        }
        if not of_it or (following is not None and _run_named(following) in of_it):
            # Nobody knows its run, or that run goes on in what follows: its answer, or
            # the person's to a question it asked.
            continue
        answer = next(
            (
                other
                for other in path
                if _answered_by(message, other)
                or (other.role == "assistant" and other.run_id in of_it)
            ),
            None,
        )
        # Asked for a second answer, it may have several runs: one at work counts first.
        states = list(of_it.values())
        state = next((s for s in reversed(states) if RunState(s) not in TERMINAL), states[-1])
        notes[message.id] = _note(
            state,
            hidden=message.id in hidden,
            answer_id=answer.id if answer is not None else None,
        )
    return notes


def still_open_block(
    covered: Sequence[m.ChatMessage],
    notes: Mapping[uuid.UUID, RequestNote],
    *,
    unnamed: Collection[uuid.UUID],
) -> str | None:
    """The state of the messages a summary covers but holds no answer to, as it is now;
    None when there are none. Those in `unnamed` without their words."""
    inside = {message.id for message in covered}
    found = [
        (message, note)
        for message in covered
        if (note := notes.get(message.id)) is not None
        and not note.hidden
        and note.answer_id not in inside
    ]
    if not found:
        return None
    newest = sorted(found, key=lambda pair: (pair[1].unfinished, pair[0].id))[-_NAMED:]
    lines = []
    for message, note in sorted(newest, key=lambda pair: pair[0].id):
        words = (
            "An earlier message"
            if message.id in unnamed
            else f"“{one_line(message.content, _WORDS)}”"
        )
        lines.append(f"- {words}: {note.text.removeprefix(REQUEST_STATE_HEADER).strip()}")
    return "\n".join([SUMMARISED_STATE_HEADER, *lines])
