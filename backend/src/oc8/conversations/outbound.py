"""Messages a run sends into a conversation, logged as they are sent.

A connection declares which of its tools send a message into a conversation
(`[connections.config] conversation_tools`, `capas.manifest.ConversationToolSpec`):
the argument naming the conversation (its key) and the one holding the text.
Every place that records a tool call on a run (`append_tool_call`: the
in-process engine and the isolated runtime's step endpoint, the parked
approval path included) hands the entry here, so a declared call that ran
is logged as an `out` row of its conversation, with the arguments actually
executed (after an approver's edit), and the platform's id of the message
from the call's whole output (`MESSAGE_ID_KEY`, `message_id_of`). The next
run of that conversation then sees what was answered.

The row's login is the one the call went out on, where the caller knows it
(the in-process engine: the session it holds open), as what the run would be
given by now may be another, or none. Else the one the run resolves for the
tool's connection
(`connections.access.resolve_tool_access`, the resolution the bridge's
environment is built from) -- never the login of the conversation that
started the run: a reply sent through another login belongs to that login's
conversation. No login resolves, or the one it went out on was removed since: nothing is
logged here, as this log goes with its login. The run's own record of its calls says what
was sent.

Never raises into the tool path: a failure is logged and swallowed, inside a
savepoint, so the caller's transaction stays usable.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.capas.discovery import resolve_tool_pack_connection
from oc8.capas.manifest import ConversationToolSpec
from oc8.connections.access import ConnectionRequired, resolve_tool_access
from oc8.connections.tool_connection import tool_connection
from oc8.conversations.log import ConversationRef, record
from oc8.data_rights.areas import is_data_system
from oc8.data_rights.decide import LoginGone, SessionLogin, login_key
from oc8.data_rights.touched import entries_in, system_key, take_over

logger = logging.getLogger(__name__)

#: `oc8.agent.tool_routing.SEPARATOR` (not imported: the engine imports this
#: module): a tool name two connections share is advertised qualified.
_ROUTE_SEPARATOR: Final = "__"

#: The entry key a call record carries the platform's id of the message it
#: sent under (`message_id_of`, set by the call sites from the full output).
MESSAGE_ID_KEY: Final = "messageId"

_MESSAGE_ID_MAX: Final = 256
#: Appended to the logged text of a send that failed part-way.
PARTLY_DELIVERED: Final = " [partly delivered]"
#: How much of a tool's output `message_id_of` reads.
MESSAGE_ID_SCAN_CHARS: Final = 64 * 1024
#: How many JSON objects `message_id_of` tries to parse: the first `{` and
#: three more.
MESSAGE_ID_PARSE_TRIES: Final = 4


def _first_id(value: Any) -> str | None:
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, str) and 0 < len(value) <= _MESSAGE_ID_MAX:
        return value
    return None


def message_id_of(output: Any) -> str | None:
    """The platform's id of the (first) message a tool call sent, as its
    whole (uncut) output names it: a JSON object with `"message_ids": [...]`
    or `"message_id": "..."`. None for any other output.

    Bounded, as the output is whatever the tool returned: only the first
    `MESSAGE_ID_SCAN_CHARS` are read, and at most `MESSAGE_ID_PARSE_TRIES`
    objects are parsed -- from the first `{`, then past an object without an
    id or at the next `{` after one that does not parse. Never raises: the
    call sites record the tool call whatever this returns."""
    try:
        return _scan_message_id(output)
    except Exception:
        logger.debug("message id not read from a tool output", exc_info=True)
        return None


def _scan_message_id(output: Any) -> str | None:
    if not isinstance(output, str):
        return None
    head = output[:MESSAGE_ID_SCAN_CHARS]
    if "message_id" not in head:
        return None
    decoder = json.JSONDecoder()
    start = head.find("{")
    for _ in range(MESSAGE_ID_PARSE_TRIES):
        if start < 0:
            return None
        try:
            parsed, end = decoder.raw_decode(head, start)
        except (ValueError, RecursionError):
            start = head.find("{", start + 1)
            continue
        if isinstance(parsed, dict):
            found = _first_id(parsed.get("message_ids")) or _first_id(parsed.get("message_id"))
            if found is not None:
                return found
        start = head.find("{", end)
    return None


def _text(arguments: Mapping[str, Any], spec: ConversationToolSpec) -> str:
    raw = arguments.get(spec.text)
    text = raw if isinstance(raw, str) else ""
    files = arguments.get("files")
    if isinstance(files, list) and files:
        text = f"{text} [{len(files)} files]".lstrip()
    return text


async def _login(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, conn: m.McpConnection, tool: str
) -> uuid.UUID | None:
    """The login the run resolved for `conn`, as the bridge's environment
    is built from it (`connections.runtime_env.run_mcp_env`)."""
    try:
        access = await resolve_tool_access(db, run=run, agent=agent, conn=conn, tool=tool)
    except ConnectionRequired:
        return None
    except LoginGone:
        # It may have been a member's own, and nobody can say whose: an id no member has
        # (`data_rights.conversation.origin_mark`), so that nobody is shown what the run sent
        # as the organisation's.
        if is_data_system(conn):
            nobodys = entries_in(system_key(conn), (), login_key(conn, None))
            await take_over(db, run, nobodys, readers=())
        return None
    if access.kind != "credential" or access.credential is None:
        return None
    return access.credential.id


async def _record_outbound(
    db: AsyncSession, run: m.AgentRun, entry: Mapping[str, Any], sent_on: SessionLogin | None
) -> None:
    if entry.get("simulated"):
        return
    # A send that failed after some of its messages went out names their ids
    # in its error (`message_id_of` finds them): the customer read those, so
    # the call is logged, marked as partly delivered.
    partly = entry.get("state") == "failed" and _first_id(entry.get(MESSAGE_ID_KEY)) is not None
    if entry.get("state") != "done" and not partly:
        return
    connection = entry.get("connection")
    tool = entry.get("tool")
    arguments = entry.get("arguments")
    if not (isinstance(connection, str) and connection and isinstance(tool, str)):
        return
    if not isinstance(arguments, Mapping):
        return
    tool = tool.removeprefix(f"{connection}{_ROUTE_SEPARATOR}")
    agent = await db.get(m.Agent, run.agent_id)
    if agent is None:
        return
    conn = await tool_connection(
        db, name=connection, department_id=agent.department_id, connected_only=False
    )
    if conn is None:
        return
    cfg = conn.config if isinstance(conn.config, dict) else {}
    source = str(cfg.get("_plugin_name") or "")
    declared = resolve_tool_pack_connection(source, str(cfg.get("_connection_key") or ""))
    spec = declared.conversation_tools.get(tool) if declared is not None else None
    if spec is None:
        return
    key = arguments.get(spec.key)
    if isinstance(key, int) and not isinstance(key, bool):
        key = str(key)
    if not isinstance(key, str) or not key.strip():
        return
    if sent_on is None:
        login_id = await _login(db, run, agent, conn, tool)
    else:
        # A sign-in is no saved login: it keeps no log, as in `_login`.
        # Read anew: it may have been removed while the message went out.
        saved = (
            await db.get(m.Credential, sent_on.stored, populate_existing=True)
            if sent_on.stored
            else None
        )
        login_id = saved.id if saved is not None else None
    if login_id is None:
        logger.debug(
            "run %s: no login resolved for %s on %s; outgoing message not logged",
            run.id,
            tool,
            connection,
        )
        return
    await record(
        db,
        tenant_id=run.tenant_id,
        source=source,
        login_id=login_id,
        ref=ConversationRef(
            key=key.strip(),
            text=_text(arguments, spec) + (PARTLY_DELIVERED if partly else ""),
            kind="template" if "template" in tool else "text",
            external_id=_first_id(entry.get(MESSAGE_ID_KEY)),
        ),
        direction="out",
        run_id=run.id,
    )


async def record_outbound_call(
    db: AsyncSession,
    run: m.AgentRun,
    entry: Mapping[str, Any],
    *,
    sent_on: SessionLogin | None = None,
) -> None:
    """Log `entry` (a tool-call record, as `append_tool_call` stores it) as
    an outgoing message of its conversation when it is a call that ran of a
    tool its connection declares in `conversation_tools`. `sent_on`: the login of
    the session the call went out on, None when the caller holds none. Never
    raises."""
    try:
        async with db.begin_nested():
            await _record_outbound(db, run, entry, sent_on)
    except Exception:
        logger.warning(
            "run %s: outgoing message of %s not logged",
            getattr(run, "id", None),
            entry.get("tool") if isinstance(entry, Mapping) else None,
            exc_info=True,
        )
