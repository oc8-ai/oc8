"""What the backup leaves out so that nobody reads a colleague's conversation
with Oscar in it: an archive is readable, and whoever may export one is not
the person who had the chat (`oc8.copilot.privacy`).

Decided by the agent, as there, never by who owns the chat: one whose chat was
deleted, or that names nobody, stays out as well. Every exported table is
either in `RULES` (some or all of its rows stay out) or in `KEPT`, with the
reason; `tests/backup/test_oscar_chats_stay_out.py` fails for one in neither.
In doubt a row stays out.

What Oscar handed to another agent is that agent's work and stays in. Where
such a row names a chat, run or task that stayed out, the id goes and the row
stays (`without_oscars_ids`).

But not work told of a member's own appointments or mails (`world.own`): that
is theirs alone, whichever agent it reached. A run that holds their mark counts
as Oscar's here (`_own_runs`), with its task and all other runs of that, the
chat it was in, the flow it was a stage of and what was handed on from there
(`_own_tasks`, `_own_chats`, `_own_flows`). A row that keeps such a mark
itself stays out by that as well (`_marked_own`).

Nor a task that was handed on and has no run, once the task it came from stays
out (`_lost_tasks`): the reference is all that says that nobody may read its
title (`data_rights.results.tasks_hidden`).

One thing oc8 itself carries over: what a member pins into a chat with another
agent is copied into that turn's run (`chat.context.manifest`). Such a run
stays out with what hangs on it (`_quoting`), and so does the pin; the messages
of that chat stay, the answer included.

Only the export asks here. A restore takes an archive as it is, so one from
before this rule brings its chats with Oscar back.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Final

from sqlalchemy import (
    CTE,
    ColumnElement,
    FromClause,
    Select,
    String,
    Table,
    Uuid,
    and_,
    case,
    cast,
    false,
    func,
    not_,
    or_,
    select,
    true,
    union,
)
from sqlalchemy import column as sql_column
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.backup.tables import table_by_name
from oc8.channels.replies import SAID_BY_RUN
from oc8.collab.flow_context import FLOW_ROOT_KEY
from oc8.copilot.privacy import oscar_agent_ids
from oc8.data_rights.touched import AREAS_KEY, FLOW_AREAS_KEY, run_is_marked, run_mark
from oc8.db.lists import one_of
from oc8.world.own import holds_own_sql
from oc8.world.watch.contract import WORLD_CHANGED

#: The manifest's "excluded" entry for all of this.
OSCAR_CHATS: Final = "oscar_chats"

#: A `Rule` target: the tenant Assistant itself, whose own row stays in.
OSCAR: Final = "oscar"

#: What a JSON value says instead of an id that stayed out. Not a removed key:
#: a run's `chat_session_id` or `followup` also limits who sees it and what it
#: may do, and an id that leads nowhere is what a deleted chat leaves behind.
_NOBODY: Final = str(uuid.UUID(int=0))

#: How Postgres writes an id as text.
_ID: Final = "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"

#: The kinds of pin (`chat.context`) that can name something of Oscar's, and
#: their tables. Their label is copied into the pin, their text into the run.
PINNED: Final[Mapping[str, str]] = {
    "chat_session": "chat_session",
    "run": "agent_run",
    "approval": "approval_request",
    "responsibility": "responsibility",
    "file": "file_attachment",
}

#: Where pins are stored, besides a run's context.
PINS: Final[Mapping[str, str]] = {
    "chat_session": "pinned_refs",
    "chat_project": "pinned_refs",
    "chat_message": "context_refs",
}


@dataclass(frozen=True)
class Rule:
    #: Columns naming a row of the target table: the row stays out with it.
    omit: Mapping[str, str] = field(default_factory=dict)
    #: The same, but the row is ordinary: it stays, the reference is emptied.
    clear: Mapping[str, str] = field(default_factory=dict)
    #: Columns emptied with a cleared one: what oc8 copied from there.
    copied: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: Rows that stay out for another reason.
    extra: Callable[[Table, uuid.UUID], ColumnElement[bool]] | None = None
    #: Rows that stay in whatever the rest of the rule says.
    keep: Callable[[Table, uuid.UUID], ColumnElement[bool]] | None = None
    #: UUID columns that name nothing outside the row's own chat, or that
    #: `extra` reads.
    within: tuple[str, ...] = ()


def _all_rows(_table: Table, _tenant_id: uuid.UUID) -> ColumnElement[bool]:
    return true()


def _ids_as_text(name: str, tenant_id: uuid.UUID, prefix: str = "") -> Select[tuple[str]]:
    ids = _ids(name, tenant_id).subquery()
    return select(func.concat(prefix, cast(ids.c.id, String)))


class _Parts(threading.local):
    """The query parts of the organisation asked for last, by who builds them."""

    tenant_id: uuid.UUID | None = None
    built: Mapping[Callable[[uuid.UUID], CTE], CTE] = {}


_parts = _Parts()


def _part(build: Callable[[uuid.UUID], CTE]) -> Callable[[uuid.UUID], CTE]:
    """One object per organisation, so that a statement asking it often reads the runs once.
    The parts are built of each other, and no statement takes two of one name: they are
    replaced all together, never one by one. Per thread, as a statement is put together
    without a pause, but in threads several are at once."""

    @wraps(build)
    def part(tenant_id: uuid.UUID) -> CTE:
        if _parts.tenant_id != tenant_id:
            _parts.tenant_id, _parts.built = tenant_id, {}
        if build not in _parts.built:
            made = build(tenant_id)
            _parts.built = {**_parts.built, build: made}
        return _parts.built[build]

    return part


@_part
def _told_runs(tenant_id: uuid.UUID) -> CTE:
    """The runs that were told of a member's own, by their mark."""
    context = m.AgentRun.context
    return (
        select(
            m.AgentRun.id,
            m.AgentRun.agent_id,
            m.AgentRun.task_id,
            _as_id(context[FLOW_ROOT_KEY].astext).label("flow_run_id"),
        )
        .where(
            m.AgentRun.tenant_id == tenant_id,
            run_is_marked(),
            holds_own_sql(run_mark()[AREAS_KEY]),
        )
        .cte("told_run")
    )


@_part
def _own_flows(tenant_id: uuid.UUID) -> CTE:
    """The flow runs with such a run in them, or begun by what one said."""
    told = _told_runs(tenant_id)
    begun = m.FlowRun.context[FLOW_AREAS_KEY][AREAS_KEY]
    return (
        select(m.FlowRun.id)
        .where(
            m.FlowRun.tenant_id == tenant_id,
            or_(m.FlowRun.id.in_(select(told.c.flow_run_id)), holds_own_sql(begun)),
        )
        .cte("own_flow_run")
    )


def _own_handoff(handoff: FromClause, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """It says what such work found. One an agent made without naming its task or flow may
    be from any run of that agent."""
    told = _told_runs(tenant_id)
    unnamed = and_(handoff.c.source_task_id.is_(None), handoff.c.flow_run_id.is_(None))
    return or_(
        handoff.c.source_task_id.in_(select(told.c.task_id)),
        handoff.c.target_task_id.in_(select(told.c.task_id)),
        handoff.c.flow_run_id.in_(select(_own_flows(tenant_id).c.id)),
        and_(unnamed, handoff.c.created_by.in_(select(told.c.agent_id))),
    )


@_part
def _own_tasks(tenant_id: uuid.UUID) -> CTE:
    """The tasks of such runs, whose titles say what they were told, and those handed on
    from there, which may not have begun yet."""
    told = _told_runs(tenant_id)
    handoff = table_by_name("handoff").alias("own_handoff")
    return union(
        select(told.c.task_id.label("id")).where(told.c.task_id.is_not(None)),
        select(handoff.c.target_task_id).where(
            handoff.c.tenant_id == tenant_id,
            handoff.c.target_task_id.is_not(None),
            _own_handoff(handoff, tenant_id),
        ),
    ).cte("own_task")


@_part
def _own_runs(tenant_id: uuid.UUID) -> CTE:
    """Those runs, and the others of their tasks."""
    of_task = select(m.AgentRun.id).where(
        m.AgentRun.tenant_id == tenant_id,
        m.AgentRun.task_id.in_(select(_own_tasks(tenant_id).c.id)),
    )
    return union(select(_told_runs(tenant_id).c.id), of_task).cte("own_run")


@_part
def _own_chats(tenant_id: uuid.UUID) -> CTE:
    """The chats such a run was a turn of. Whole: later turns quote it."""
    runs = select(_own_runs(tenant_id).c.id)
    return union(
        select(_as_id(m.AgentRun.context["chat_session_id"].astext).label("id")).where(
            m.AgentRun.tenant_id == tenant_id, m.AgentRun.id.in_(runs)
        ),
        select(m.ChatMessage.session_id).where(
            m.ChatMessage.tenant_id == tenant_id, m.ChatMessage.run_id.in_(runs)
        ),
    ).cte("own_chat")


def _is_own(name: str, table: FromClause, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    of = {
        "agent_run": _own_runs,
        "chat_session": _own_chats,
        "flow_run": _own_flows,
        "task": _own_tasks,
    }[name]
    return table.c.id.in_(select(of(tenant_id).c.id))


def _marked_own(column: str) -> Callable[[Table, uuid.UUID], ColumnElement[bool]]:
    """Rows that say themselves, in `column`, what they were told of."""
    return lambda table, _tenant_id: holds_own_sql(table.c[column][AREAS_KEY])


def _own_chat(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    return _is_own("chat_session", table, tenant_id)


def _own_flow(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    return _is_own("flow_run", table, tenant_id)


@_part
def _lost_tasks(tenant_id: uuid.UUID) -> CTE:
    task, parent = (table_by_name("task").alias(name) for name in ("lost", "from_task"))
    run = table_by_name("agent_run")
    without_a_run = and_(
        task.c.tenant_id == tenant_id, ~select(run.c.id).where(run.c.task_id == task.c.id).exists()
    )
    stays_out = or_(
        parent.c.assigned_agent_id.in_(oscar_agent_ids()), _is_own("task", parent, tenant_id)
    )
    first = select(task.c.id).join_from(task, parent, parent.c.id == task.c.parent_task_id)
    lost = first.where(without_a_run, stays_out).cte("lost_task", recursive=True)
    return lost.union(
        select(task.c.id)
        .join_from(task, lost, lost.c.id == task.c.parent_task_id)
        .where(without_a_run)
    )


def _own_or_lost_task(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    lost = table.c.id.in_(select(_lost_tasks(tenant_id).c.id).distinct())  # as `_in_quoting`
    return or_(_is_own("task", table, tenant_id), lost)


def _of_a_chat(chat: ColumnElement[str], tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """`chat`, a chat's id as text, is one with Oscar -- or names a chat that
    was deleted: whose it was cannot be told any more, so it counts as his."""
    return and_(chat.is_not(None), _none_of("chat_session", tenant_id, chat))


def _as_id(raw: ColumnElement[Any]) -> ColumnElement[uuid.UUID | None]:
    """`raw`, from a JSON value, as an id; NULL when it is not written as one."""
    return case((raw.regexp_match(_ID), cast(raw, Uuid)))


def _none_of(name: str, tenant_id: uuid.UUID, ref: ColumnElement[Any]) -> ColumnElement[bool]:
    """`ref`, an id or one as text, names no row of `name` that is Oscar's or none that
    exists (whose it was cannot be told). Asks what is Oscar's own or a member's only,
    not what else stays out: `_quoting` builds the rest on it."""
    table = table_by_name(name).alias()
    if name == "approval_request":
        owned = _oscars_card(table, tenant_id)
    elif name == "file_attachment":
        owned = _oscars_file(table, tenant_id)
    elif name == "chat_message":
        owned = _none_of("chat_session", tenant_id, table.c.session_id)
    else:
        owned = table.c.agent_id.in_(oscar_agent_ids())
        if name in ("agent_run", "chat_session"):
            owned = or_(owned, _is_own(name, table, tenant_id))
    # Looked up by its key for each `ref`: a list of every id, as NOT IN reads
    # it, stops fitting in memory in a big organisation. No id finds no row.
    others = select(table.c.id).where(
        table.c.id == (ref if isinstance(ref.type, Uuid) else _as_id(ref)),
        table.c.tenant_id == tenant_id,
        ~func.coalesce(owned, false()),
    )
    return ~others.correlate_except(table).exists()


def _run_of_card(card: FromClause) -> ColumnElement[str]:
    """The run a decision goes on with, or the one whose words the card says."""
    return func.coalesce(
        card.c.payload["run_id"].astext, card.c.payload[SAID_BY_RUN].astext, type_=String
    )


def _oscars_card(card: FromClause, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """A card names its run, and a direct-access one its chat, in the payload."""
    task = table_by_name("task")
    his_tasks = select(task.c.id).where(
        task.c.tenant_id == tenant_id, task.c.assigned_agent_id.in_(oscar_agent_ids())
    )
    run = _run_of_card(card)
    chat = card.c.payload["direct_access"]["session_id"].astext
    return and_(
        or_(
            card.c.agent_id.in_(oscar_agent_ids()),
            card.c.task_id.in_(his_tasks.correlate(None)),
            _as_id(card.c.payload["flow_run_id"].astext).in_(select(_own_flows(tenant_id).c.id)),
            and_(run.is_not(None), _none_of("agent_run", tenant_id, run)),
            _of_a_chat(chat, tenant_id),
        ),
        not_(func.coalesce(_figures_only(card, tenant_id), false())),
    )


def _figures_only(card: FromClause, _tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """The card of a used-up budget (`metering.budget`) is raised under the
    agent that hit the limit, holds figures only, and is what lifts the pause."""
    return and_(
        card.c.action_type == "budget_incident",
        card.c.task_id.is_(None),
        card.c.payload["run_id"].astext.is_(None),
    )


def _oscars_file(file: FromClause, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    owner = file.c.owner_id
    # Not sent yet, a file names the chat instead of the message.
    of_chat = and_(
        _none_of("chat_session", tenant_id, owner), _none_of("chat_message", tenant_id, owner)
    )
    of_run = _none_of("agent_run", tenant_id, owner)
    return or_(
        holds_own_sql(file.c.data_rights[AREAS_KEY]),
        and_(file.c.owner_type == "chat_message", of_chat),
        and_(file.c.owner_type == "agent_run", of_run),
    )


@_part
def _quoting(tenant_id: uuid.UUID) -> CTE:
    """The ordinary runs whose context names something of Oscar's, or something
    that is gone: `build_manifest` copied its text into them. And, on from
    there, the runs that name such a run, a card it raised or a file it wrote."""
    run = table_by_name("agent_run").alias("chat_run")
    card = table_by_name("approval_request").alias("pinned_card")
    file = table_by_name("file_attachment").alias("pinned_file")
    entries = run.c.context["context_manifest"]
    listed = case((func.jsonb_typeof(entries) == "array", entries), else_=cast([], JSONB))
    pin = func.jsonb_array_elements(listed).table_valued(sql_column("value", JSONB)).alias("pin")
    kind, target = pin.c.value["kind"].astext, pin.c.value["id"].astext
    card_run = _run_of_card(card)
    named = (
        select(
            run.c.id,
            run.c.task_id,
            case(
                (kind == "run", target),
                (kind == "approval", card_run),
                (file.c.owner_type == "agent_run", cast(file.c.owner_id, String)),
            ).label("of_run"),
            case((card_run.is_(None), card.c.task_id)).label("of_task"),
            or_(
                kind == "responsibility",
                and_(kind == "chat_session", _of_a_chat(func.coalesce(target, ""), tenant_id)),
                *(
                    and_(kind == k, _none_of(PINNED[k], tenant_id, target))
                    for k in ("run", "approval", "file")
                ),
            ).label("oscars"),
        )
        .select_from(run)
        .join(pin, true())
        .outerjoin(
            card,
            and_(
                kind == "approval",
                card.c.tenant_id == tenant_id,
                cast(card.c.id, String) == target,
            ),
        )
        .outerjoin(
            file,
            and_(kind == "file", file.c.tenant_id == tenant_id, cast(file.c.id, String) == target),
        )
        # Only a chat's turn has a manifest (`chat.service._build_turn_context`).
        .where(run.c.tenant_id == tenant_id, run.c.source == "chat", kind.in_(PINNED))
        .cte("run_with_a_pin")
    )
    first = select(named.c.id, named.c.task_id).where(named.c.oscars)
    quoting = first.cte("quoting_run", recursive=True)
    return quoting.union(
        select(named.c.id, named.c.task_id)
        .join(
            quoting,
            or_(named.c.of_run == cast(quoting.c.id, String), named.c.of_task == quoting.c.task_id),
        )
        # Can match nothing, and would be compared with every quoting run.
        .where(or_(named.c.of_run.is_not(None), named.c.of_task.is_not(None)))
    )


def _in_quoting(ref: ColumnElement[Any], name: str, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """DISTINCT changes no answer, only the estimate: Postgres expects millions
    of rows from a recursive query and then reads them all again for each `ref`
    instead of hashing them once."""
    return ref.in_(select(_quoting(tenant_id).c[name]).distinct())


def _own_or_quoting_run(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    return or_(_is_own("agent_run", table, tenant_id), _in_quoting(table.c.id, "id", tenant_id))


def _of_a_quoting_task(task_id: ColumnElement[Any], tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """All turns of a chat work on one task, so what names only the task may be
    a quoting turn's. The task itself says no more than the header oc8 puts
    before pinned text (its title is cut there)."""
    return _in_quoting(task_id, "task_id", tenant_id)


def _call_of_a_quoting_task(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    return _of_a_quoting_task(table.c.task_id, tenant_id)


def _own_or_quoting_handoff(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    quoting = _of_a_quoting_task(table.c.source_task_id, tenant_id)
    return or_(_own_handoff(table, tenant_id), quoting)


def _summary_of_a_quoting_chat(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """A model wrote it from the answers and their `work_digest`; the chat works
    without and gets a new one."""
    message = table_by_name("chat_message")
    return table.c.session_id.in_(
        select(message.c.session_id).where(
            message.c.tenant_id == tenant_id,
            _in_quoting(message.c.run_id, "id", tenant_id),
        )
    )


def _raised_in_a_chat(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    run = _run_of_card(table)
    return or_(
        _oscars_card(table, tenant_id),
        run.in_(_ids_as_text("agent_run", tenant_id)),
        and_(run.is_(None), _of_a_quoting_task(table.c.task_id, tenant_id)),
    )


def _file_of_a_chat(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    of_run = table.c.owner_id.in_(_ids("agent_run", tenant_id))
    return or_(_oscars_file(table, tenant_id), and_(table.c.owner_type == "agent_run", of_run))


def _chat_files_source(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    chat: ColumnElement[str] = table.c.config["chat_session_id"].astext
    return _of_a_chat(chat, tenant_id)


def _chat_files_index(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    return _of_a_chat(cast(table.c.chat_session_id, String), tenant_id)


def _note_of_oscars(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    store = table_by_name("memory_store")
    return table.c.store_id.in_(
        select(store.c.id).where(
            store.c.tenant_id == tenant_id, store.c.owner_id.in_(oscar_agent_ids())
        )
    )


def _note_of_oscars_or_own(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    return or_(_note_of_oscars(table, tenant_id), _marked_own("metadata")(table, tenant_id))


def _watch(table: Table, _tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """Not Oscar's: what a member watches is theirs alone, also when it starts an agent."""
    return and_(table.c.event_source == "core", table.c.event_type == WORLD_CHANGED)


def _learned_from_a_card(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """Its pattern is made of what the cards for that tool held, and it does not say of
    which: one that stays out is enough."""
    signal = table_by_name("agent_rule_signal")
    return (
        select(signal.c.id)
        .where(
            signal.c.tenant_id == tenant_id,
            signal.c.agent_id == table.c.agent_id,
            signal.c.connection == table.c.connection,
            signal.c.tool == table.c.tool,
            signal.c.approval_id.in_(_ids("approval_request", tenant_id)),
        )
        .correlate(table)
        .exists()
    )


def _issued_in_a_chat(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """`records.registry.link_scope` spells what a link was issued in."""
    scope = table.c.scope
    return or_(
        and_(scope.startswith("chat:"), _of_a_chat(func.substr(scope, 6), tenant_id)),
        table.c.scope.in_(_ids_as_text("task", tenant_id, "task:")),
        table.c.scope.in_(_ids_as_text("agent_run", tenant_id, "run:")),
    )


_OF_A_RUN = Rule(omit={"run_id": "agent_run"})
_OF_OSCARS = Rule(omit={"agent_id": OSCAR})

RULES: Final[Mapping[str, Rule]] = {
    # The conversation.
    "chat_session": Rule(
        omit={"agent_id": OSCAR},
        clear={"task_id": "task"},
        extra=_own_chat,
        within=("current_leaf_id",),
    ),
    "chat_message": Rule(
        omit={"session_id": "chat_session"},
        clear={"run_id": "agent_run"},
        # Tool results, a pinned file's among them (`chat.digest`).
        copied={"run_id": ("work_digest",)},
        within=("reply_to_id", "parent_id"),
    ),
    "chat_checkpoint": Rule(
        omit={"session_id": "chat_session"},
        extra=_summary_of_a_quoting_chat,
        within=("upto_message_id",),
    ),
    "file_attachment": Rule(
        clear={"indexed_from_id": "file_attachment"}, extra=_file_of_a_chat, within=("owner_id",)
    ),
    # A chat's own search index over its files. It outlives the chat as
    # tombstones, which still name the files.
    "knowledge_base": Rule(extra=_chat_files_index, within=("chat_session_id",)),
    "data_source": Rule(extra=_chat_files_source),
    "kb_chunk": Rule(omit={"kb_id": "knowledge_base", "data_source_id": "data_source"}),
    "kb_document_access": Rule(omit={"kb_id": "knowledge_base", "data_source_id": "data_source"}),
    "knowledge_grant": Rule(omit={"kb_id": "knowledge_base"}),
    "ingestion_job": Rule(omit={"kb_id": "knowledge_base", "data_source_id": "data_source"}),
    # Oscar's runs and what they left. A run of another agent he handed work
    # to is that agent's.
    "agent_run": Rule(
        omit={"agent_id": OSCAR}, clear={"task_id": "task"}, extra=_own_or_quoting_run
    ),
    "run_cancellation": _OF_A_RUN,
    "run_input": _OF_A_RUN,
    "run_message": _OF_A_RUN,
    "run_state_transition": _OF_A_RUN,
    "run_outcome": Rule(
        omit={"run_id": "agent_run", "agent_id": OSCAR}, clear={"lesson_record_id": "memory_record"}
    ),
    "clarification": Rule(omit={"run_id": "agent_run", "agent_id": OSCAR}),
    "record_claim": Rule(omit={"run_id": "agent_run", "agent_id": OSCAR}),
    "record_link": Rule(extra=_issued_in_a_chat),
    "conversation_messages": _OF_A_RUN,
    # A line without its run would be open to whoever sees the feed.
    "activity_event": Rule(omit={"agent_id": OSCAR, "run_id": "agent_run"}),
    # A chat's task has the first message as its title.
    "task": Rule(
        omit={"assigned_agent_id": OSCAR},
        clear={"parent_task_id": "task"},
        extra=_own_or_lost_task,
    ),
    "tool_invocation": Rule(omit={"task_id": "task"}, extra=_call_of_a_quoting_task),
    "handoff": Rule(
        omit={"source_task_id": "task", "flow_run_id": "flow_run"},
        clear={"target_task_id": "task"},
        extra=_own_or_quoting_handoff,
    ),
    # Cards he raised, and what was granted or learned from them. An allow
    # rule of his names the web host a chat asked for.
    "approval_request": Rule(
        omit={"agent_id": OSCAR, "task_id": "task"}, extra=_raised_in_a_chat, keep=_figures_only
    ),
    "direct_access_grant": Rule(
        omit={"chat_session_id": "chat_session", "approval_id": "approval_request"}
    ),
    "tool_allow_rule": Rule(
        omit={"agent_id": OSCAR, "created_from_approval_id": "approval_request"}
    ),
    "agent_rule_signal": Rule(omit={"agent_id": OSCAR, "approval_id": "approval_request"}),
    "agent_rule_suggestion": Rule(omit={"agent_id": OSCAR}, extra=_learned_from_a_card),
    # What he keeps for a member: notes, lessons, responsibilities and their
    # follow-ups, proposals. The last two exist for him only.
    "memory_record": Rule(
        omit={"written_by": OSCAR, "source_run_id": "agent_run"},
        extra=_note_of_oscars_or_own,
        within=("store_id",),
    ),
    "responsibility": Rule(
        omit={"chat_session_id": "chat_session"},
        extra=_all_rows,
        within=("last_report_run_id", "created_by_run_id", "next_step_run_id"),
    ),
    "trigger": Rule(
        omit={
            "agent_id": OSCAR,
            "chat_session_id": "chat_session",
            "responsibility_id": "responsibility",
        },
        extra=_watch,
        within=("written_by_run_id",),
    ),
    "copilot_proposal": Rule(extra=_all_rows, within=("session_id", "run_id")),
    "copilot_operation": Rule(omit={"proposal_id": "copilot_proposal"}, extra=_all_rows),
    # A test case made from a chat message quotes it.
    "agent_test_case": Rule(omit={"agent_id": OSCAR, "source_message_id": "chat_message"}),
    "agent_test_suite_run": _OF_OSCARS,
    "agent_test_result": Rule(
        omit={
            "suite_run_id": "agent_test_suite_run",
            "case_id": "agent_test_case",
            "agent_run_id": "agent_run",
        }
    ),
    # A flow's own run: Oscar is no stage of one (`collab.flow_agent_stage`).
    "flow_run": Rule(extra=_own_flow),
    "agent_batch": Rule(omit={"agent_id": OSCAR, "flow_run_id": "flow_run"}),
    "agent_batch_row": Rule(omit={"batch_id": "agent_batch", "agent_run_id": "agent_run"}),
    # He writes none; a run that quotes his chats may have.
    "world_note": Rule(
        omit={"run_id": "agent_run", "agent_id": OSCAR}, extra=_marked_own("data_rights")
    ),
    # Rows a run wrote to a board. Oscar has no tool for it.
    "data_board_batch": Rule(omit={"run_id": "agent_run"}, extra=_marked_own("data_rights")),
    "data_board_record": Rule(omit={"run_id": "agent_run", "batch_id": "data_board_batch"}),
}

_AGENT_SETTING = "an agent's configuration, Oscar's included"
_ACCESS = "accounts, roles and access"
_SYSTEMS = "connected systems and their settings"
_COMPANY = "the company's own configuration"
_BOARD = "a board's definition and sharing; no chat writes here"
_SKILL = "a skill: company content"
_FIGURES = "limits and figures, no text of a conversation"
_VIEW = "a person's own view settings"

#: Exported whole, and why no row can hold what was said to Oscar.
KEPT: Final[Mapping[str, str]] = {
    "agent": "agents and their settings; Oscar's own row stays, a restore needs him",
    "agent_data_release": _AGENT_SETTING,
    "agent_guardrail_legacy": _AGENT_SETTING,
    "agent_guardrail_rule_status": _AGENT_SETTING,
    "agent_tool_access": _AGENT_SETTING,
    "agent_version": _AGENT_SETTING,
    "guardrail_modify_legacy": _AGENT_SETTING,
    "memory_store": "names whose store it is; the notes are memory_record",
    "copilot_profile": "Oscar's look, whether he is paused, the chosen messenger, the time zone",
    "copilot_member_skill": "an instruction a member wrote in their settings, not in a chat",
    "copilot_member_skill_choice": "which skills a member chose",
    "chat_project": "a member's named folder and its instructions, written by hand; see `PINS`",
    "api_key": _ACCESS,
    "approval_channel_binding": _ACCESS,
    "org_member": _ACCESS,
    "org_member_department": _ACCESS,
    "permission": _ACCESS,
    "role": _ACCESS,
    "role_permission": _ACCESS,
    "second_factor": _ACCESS,
    "totp_credential": _ACCESS,
    "capa": _SYSTEMS,
    "capa_installation": _SYSTEMS,
    "capa_version": _SYSTEMS,
    "channel_poll_cursor": _SYSTEMS,
    "component_grant": _SYSTEMS,
    "credential": _SYSTEMS,
    "credential_agent": _SYSTEMS,
    "credential_department": _SYSTEMS,
    "integration": _SYSTEMS,
    "mcp_connection": _SYSTEMS,
    "model_config": _SYSTEMS,
    "oauth_connection": _SYSTEMS,
    "contract_binding": _COMPANY,
    "data_area_release": _COMPANY,
    "lost_system_name": _COMPANY,
    "world_correction": "two record ids, whether they are the same thing, who said so: no text",
    "department": _COMPANY,
    "directory_hidden": "whom an administrator does not show: no chat writes it",
    "directory_person": "who works here, typed by an administrator or fetched: no chat writes it",
    "flow": _COMPANY,
    "flow_version": _COMPANY,
    "handoff_type": _COMPANY,
    "imported_skill_file": _SKILL,
    "skill": _SKILL,
    "skill_assignment": _SKILL,
    "skill_version": _SKILL,
    "data_board": _BOARD,
    "data_board_share": _BOARD,
    "data_board_spec_version": _BOARD,
    "budget": _FIGURES,
    "model_cost_reconciliation": _FIGURES,
    "provider_budget": _FIGURES,
    "dashboard_preset": _VIEW,
    "member_dashboard_layout": _VIEW,
    "member_notification_setting": _VIEW,
}


def _stays_out(name: str, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """The rows of `name` that stay out; never NULL, so safely negatable."""
    rule = RULES[name]
    table = table_by_name(name)
    terms: list[ColumnElement[bool]] = []
    for column, target in rule.omit.items():
        ref = table.c[column]
        terms.append(ref.in_(oscar_agent_ids() if target == OSCAR else _ids(target, tenant_id)))
        if target in ("agent_run", "chat_session"):
            terms.append(and_(ref.is_not(None), _none_of(target, tenant_id, ref)))
    if rule.extra is not None:
        terms.append(rule.extra(table, tenant_id))
    out = func.coalesce(or_(*terms), false())
    if rule.keep is None:
        return out
    return and_(out, not_(func.coalesce(rule.keep(table, tenant_id), false())))


def _ids(name: str, tenant_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
    # An alias-free nested select: each level names another table, and a table
    # a level shares with its parent is not correlated with it.
    table = table_by_name(name)
    return (
        select(table.c.id)
        .where(table.c.tenant_id == tenant_id, _stays_out(name, tenant_id))
        .correlate(None)
    )


def not_oscars(name: str, tenant_id: uuid.UUID) -> list[ColumnElement[bool]]:
    """The extra WHERE that keeps Oscar's rows out of `name`'s. Asked in the
    very query that reads the rows, not by ids collected before: a message
    written while the export runs stays out too."""
    return [~_stays_out(name, tenant_id)] if name in RULES else []


@dataclass(frozen=True)
class LeftOut:
    """What the rows that stay in must not name."""

    #: The id of every row that stays out.
    ids: Set[str]
    #: Every `PINNED` thing somebody pinned and that is in the archive, as kind
    #: and id. Asked this way round: the label of a deleted chat is a quote too.
    pinned: Set[tuple[str, str]]


async def left_out(db: AsyncSession, *, tenant_id: uuid.UUID) -> LeftOut:
    ids: set[str] = set()
    for name in RULES:
        ids.update(str(i) for i in await db.scalars(_ids(name, tenant_id)))
    named: set[tuple[str, str]] = set()
    for name, column in PINS.items():
        table = table_by_name(name)
        for refs in await db.scalars(
            select(table.c[column]).where(
                table.c.tenant_id == tenant_id, table.c[column] != cast([], JSONB)
            )
        ):
            named.update(p for p in map(_pin, refs) if p is not None)
    pinned: set[tuple[str, str]] = set()
    for kind, name in PINNED.items():
        table = table_by_name(name)
        found = await db.scalars(
            select(cast(table.c.id, String)).where(
                table.c.tenant_id == tenant_id,
                one_of(cast(table.c.id, String), [i for k, i in named if k == kind]),
                *not_oscars(name, tenant_id),
            )
        )
        pinned.update((kind, i) for i in found)
    return LeftOut(ids, pinned)


def _pin(ref: Any) -> tuple[str, str] | None:
    """The kind and id of a stored pin that can be Oscar's."""
    if not isinstance(ref, dict) or ref.get("kind") not in PINNED:
        return None
    return str(ref["kind"]), str(ref.get("id"))


#: Columns no archive says anything in. After a restore nobody was here lately, so a role
#: known only from sign-in counts again from its holder's next visit (`authz.off_request`).
#: Nor when a link was last used: until it is again, the one linked last counts.
EMPTIED: Final[Mapping[str, tuple[str, ...]]] = {
    "org_member": ("last_seen_at",),
    "approval_channel_binding": ("last_used_at",),
}


def without_oscars_ids(table: Table, row: Mapping[str, Any], out: LeftOut) -> dict[str, Any]:
    """`row`, which stays in, naming nothing that stayed out, without what is `EMPTIED`."""
    rule = RULES.get(table.name)
    clean = dict(row)
    clean.update(dict.fromkeys(EMPTIED.get(table.name, ())))
    for column in rule.clear if rule else ():
        if str(clean[column]) in out.ids:
            clean[column] = None
            for copy in rule.copied.get(column, ()) if rule else ():
                clean[copy] = None
    pins = PINS.get(table.name)
    if pins is not None:
        clean[pins] = [
            ref for ref in clean[pins] or [] if (pin := _pin(ref)) is None or pin in out.pinned
        ]
    for col in table.columns:
        if isinstance(col.type, JSONB):
            clean[col.name] = _scrubbed(clean[col.name], out.ids)
    return clean


def _scrubbed(value: Any, omitted: Set[str]) -> Any:
    if isinstance(value, str):
        return _NOBODY if value in omitted else value
    if isinstance(value, dict):
        return {k: _scrubbed(v, omitted) for k, v in value.items()}
    if isinstance(value, list):
        # A pin or a source in a list goes whole: its label quotes the chat.
        return [_scrubbed(v, omitted) for v in value if not _names_omitted(v, omitted)]
    return value


def _names_omitted(item: Any, omitted: Set[str]) -> bool:
    named = item.get("id") if isinstance(item, dict) else item
    return isinstance(named, str) and named in omitted
