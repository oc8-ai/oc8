"""An answer into the conversation a message from outside started a run in.

Whoever wrote to an agent may be answered without a release, in that very
conversation, and the agent may read that very message. The capa declares which
calls these are (`TriggerDecl.conversation`), core keeps on the run what the
event said of the message, and a call counts only when every argument is
accounted for. Whatever is missing or unclear makes it an ordinary call.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.asker import Asker
from oc8.ids import uuid_or_none

if TYPE_CHECKING:
    from oc8.capas.manifest import ConversationCall, MessageConversation
    from oc8.data_rights.touched import Mark

#: On a run a message event started: the capa and event, the login it came in on
#: and, of each message, the values a call may be compared with. Written when the
#: event comes in; `enqueue_run` drops it from any run no event started.
ORIGIN_KEY: Final = "event_origin"


def declared_conversation(source: str, event_type: str) -> MessageConversation | None:
    """What the capa on disk declares, never what a row or an installed
    manifest says: those may be older, or changed."""
    from oc8.capas.discovery import find_plugin
    from oc8.capas.manifest import ManifestError, TriggerDecl, parse_manifest

    found = find_plugin(source) if source else None
    if found is None or not found.valid or found.manifest is None:
        return None
    try:
        manifest = parse_manifest(found.manifest)
    except ManifestError:
        return None
    for decl in manifest.triggers:
        if isinstance(decl, TriggerDecl) and decl.type == event_type:
            return decl.conversation
    return None


def event_origin(
    source: str, event_type: str, login_id: uuid.UUID, payload: Mapping[str, Any]
) -> dict[str, Any]:
    """What a run keeps under `ORIGIN_KEY` of the message that starts it. Without
    messages when its event declares no conversation: nothing is an answer then."""
    declared = declared_conversation(source, event_type)
    messages = (
        [{name: message_values(payload, name) for name in declared.fields}] if declared else []
    )
    return {
        "source": source,
        "type": event_type,
        "login_id": str(login_id),
        "messages": messages,
    }


async def origin_mark(db: AsyncSession, origin: object, agent_id: uuid.UUID | None) -> Mark:
    """What work started by the message `origin` is of holds: content of the
    system it came in through, like a read of it on the same login by the agent
    the message is for."""
    from oc8.capas.discovery import find_plugin
    from oc8.capas.manifest import ManifestError, parse_manifest
    from oc8.data_rights.decide import LoginGone, login_owner
    from oc8.data_rights.touched import NO_MARK, UNPLACED, Mark, read_by

    if not isinstance(origin, Mapping):
        return NO_MARK
    source = str(origin.get("source") or "")
    found = find_plugin(source) if source else None
    if found is None or not found.valid or found.manifest is None:
        return NO_MARK
    try:
        manifest = parse_manifest(found.manifest)
    except ManifestError:
        return NO_MARK
    connections = manifest.tool_pack.connections if manifest.tool_pack else []
    declared = declared_conversation(source, str(origin.get("type") or ""))
    if declared is not None:
        tools = {call.tool for call in declared.calls}
        connections = [c for c in connections if tools & set(c.served_tools)] or connections
    login = uuid_or_none(origin.get("login_id"))
    try:
        owner = await login_owner(db, login)
    except LoginGone:
        # It may have been a member's own, and nobody can say whose: an id no member has,
        # so that nobody is shown it as the organisation's.
        owner = login
    entries = set()
    for connection in connections:
        # `touched.system_key` of a shipped capa's connection. A capa with areas
        # does not say which one a message is of.
        area = UNPLACED if connection.data_areas else "all"
        entries.add(f"{source}/{connection.key}:" + (f"member:{owner}" if owner else area))
    return Mark(frozenset(entries), unasked=True, readers=read_by(agent_id, entries))


def message_values(payload: Mapping[str, Any], name: str) -> list[str]:
    """The texts under `name`: a field, or `list.field` of each of its items."""
    head, _, inner = name.partition(".")
    found = payload.get(head)
    if inner:
        items = found if isinstance(found, list) else []
        candidates = [item.get(inner) for item in items if isinstance(item, Mapping)]
    else:
        candidates = [found]
    return [value for value in candidates if isinstance(value, str) and value]


def conversation_call(
    run: m.AgentRun,
    *,
    asker: Asker,
    conn: m.McpConnection,
    login: uuid.UUID,
    tool: str,
    arguments: Mapping[str, Any],
) -> Literal["reply", "read"] | None:
    """Whether the call answers, or reads, a message that started this very
    run. `login`: the one the call runs on (`decide.login_key`)."""
    from oc8.connections.causal import has_causal_link
    from oc8.data_rights.systems import is_shipped

    context = run.context if isinstance(run.context, dict) else {}
    origin = context.get(ORIGIN_KEY)
    if run.source != "event" or not asker.outside or has_causal_link(run):
        return None
    if not isinstance(origin, dict) or conn.tenant_id != run.tenant_id or not is_shipped(conn):
        return None
    source, event_type = origin.get("source"), origin.get("type")
    if not isinstance(source, str) or not isinstance(event_type, str):
        return None
    if (conn.config or {}).get("_plugin_name") != source or origin.get("login_id") != str(login):
        return None
    declared = declared_conversation(source, event_type)
    messages = origin.get("messages")
    if declared is None or not isinstance(messages, list):
        return None
    for call in declared.calls:
        if call.tool == tool and any(
            isinstance(message, dict) and _is_of(call, message, arguments) for message in messages
        ):
            return call.does
    return None


def _is_of(call: ConversationCall, message: dict[str, Any], arguments: Mapping[str, Any]) -> bool:
    if not call.match.keys() <= arguments.keys():
        return False
    for name, value in arguments.items():
        if name in call.match:
            if not _equals(value, message.get(call.match[name]), as_list=name in call.lists):
                return False
        elif name in call.free:
            several = name in call.lists and isinstance(value, list)
            if not all(map(_is_plain, value if several else [value])):
                return False
        elif name not in call.absent or not _is_absent(value):
            return False
    return True


def _equals(value: Any, known: Any, *, as_list: bool) -> bool:
    """`value` is one of the event's texts, or with `as_list` a list of that one
    alone. Letter for letter: what only looks alike is another."""
    if as_list and isinstance(value, list) and len(value) == 1:
        value = value[0]
    return isinstance(value, str) and isinstance(known, list) and value != "" and value in known


def _is_plain(value: Any) -> bool:
    return value is None or isinstance(value, str | int | float)


def _is_absent(value: Any) -> bool:
    return value is None or value is False or (isinstance(value, str | list | dict) and not value)
