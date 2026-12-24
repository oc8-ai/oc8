"""What each messenger and mailbox lets an agent do in the conversation that
started it, held against the tools its bridge really serves: a new argument of
a declared tool is decided on, not forgotten."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import (
    ConversationCall,
    ManifestError,
    MessageConversation,
    TriggerDecl,
    parse_manifest,
)
from tests.capas.test_shipped_message_events import SHIPPED

_CAPAS = Path(__file__).resolve().parents[3] / "capas"
#: In a process of its own, so no other capa's `mcp_bridge` can answer it and
#: none is left behind.
_LIST_TOOLS = """
import asyncio, importlib, json, sys
sys.path.insert(0, sys.argv[1])
bridge = importlib.import_module("mcp_bridge.__main__")
tools = asyncio.run(bridge._on_list_tools(None, None)).tools
print(json.dumps({t.name: t.input_schema for t in tools}))
"""


def _raw(capa: str) -> dict[str, Any]:
    found = find_plugin(capa, [str(_CAPAS)])
    assert found is not None and found.manifest is not None
    raw: dict[str, Any] = json.loads(json.dumps(found.manifest))
    return raw


def _conversation(capa: str, event: str) -> MessageConversation:
    [decl] = [
        d
        for d in parse_manifest(_raw(capa)).triggers
        if isinstance(d, TriggerDecl) and d.type == event
    ]
    assert decl.conversation is not None
    return decl.conversation


def _schemas(capa: str) -> dict[str, dict[str, Any]]:
    done = subprocess.run(
        [sys.executable, "-c", _LIST_TOOLS, str(_CAPAS / capa)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    schemas: dict[str, dict[str, Any]] = json.loads(done.stdout)
    return schemas


def _types(schema: dict[str, Any], name: str) -> list[str]:
    declared = schema["properties"][name].get("type", [])
    return [declared] if isinstance(declared, str) else list(declared)


@pytest.mark.parametrize(("capa", "event"), sorted(SHIPPED))
def test_every_argument_of_a_declared_tool_is_decided_on(capa: str, event: str) -> None:
    schemas = _schemas(capa)
    for call in _conversation(capa, event).calls:
        taken = set(schemas[call.tool]["properties"])
        assert taken == {*call.match, *call.free, *call.absent}, call.tool
        assert not set(schemas[call.tool].get("required", [])) & set(call.absent), call.tool
        given = [*call.match, *call.free]
        takes_list = {n for n in given if "array" in _types(schemas[call.tool], n)}
        assert takes_list == set(call.lists), call.tool


#: What each capa declares. A tool added here widens what a stranger may have an
#: agent do with nobody's release: read what it returns and whom it reaches first.
DECLARED = {
    "discord": {
        "reply": {"discord_reply", "discord_add_reaction"},
        "read": {"discord_get_message", "discord_get_attachment"},
    },
    "slack": {
        "reply": {"slack_reply", "slack_add_reaction"},
        "read": {"slack_get_message", "slack_get_attachment"},
    },
    "teams": {"reply": {"teams_reply"}, "read": {"teams_get_message", "teams_get_attachment"}},
    "email": {
        "reply": {"mail_reply", "mail_mark_read", "mail_draft", "mail_move"},
        "read": {"mail_get", "mail_get_attachment"},
    },
    "microsoft365": {
        "reply": {"mail_reply", "mail_create_reply_draft"},
        "read": {
            "mail_get",
            "mail_list_attachments",
            "mail_get_attachment",
            "mail_mark_read",
            "mail_move",
        },
    },
    "google_workspace": {
        "reply": {"gmail_reply", "gmail_create_draft"},
        "read": {"gmail_get", "gmail_get_attachment", "gmail_modify_labels"},
    },
    "whatsapp": {
        "reply": {"whatsapp_send_message", "whatsapp_react", "whatsapp_mark_read"},
        "read": {"whatsapp_get_media"},
    },
}


@pytest.mark.parametrize(("capa", "event"), sorted(SHIPPED))
def test_only_these_tools_are_declared(capa: str, event: str) -> None:
    found: dict[str, set[str]] = {"reply": set(), "read": set()}
    for call in _conversation(capa, event).calls:
        found[call.does].add(call.tool)
    assert found == DECLARED[capa]


# ------------------------------------------------------------------ the format


def _changed(change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    raw = _raw("discord")
    change(raw["triggers"][0])
    return raw


def _first(trigger: dict[str, Any]) -> dict[str, Any]:
    call: dict[str, Any] = trigger["conversation"]["calls"][0]
    return call


BROKEN: dict[str, Callable[[dict[str, Any]], None]] = {
    "a tool no connection serves": lambda t: _first(t).update(tool="discord_teleport"),
    "a field that is not listed": lambda t: _first(t)["match"].update(channel_id="channel"),
    "a listed field no call uses": lambda t: t["conversation"]["fields"].append("author_id"),
    "a field listed twice": lambda t: t["conversation"]["fields"].append("channel_id"),
    "no field name": lambda t: t["conversation"]["fields"].append("$.a.b.c"),
    "an unknown key": lambda t: t["conversation"].update(anyone=True),
    "an unknown key of a call": lambda t: _first(t).update(optional=["x"]),
    "nothing to match": lambda t: _first(t).update(match={}),
    "a list it does not take": lambda t: _first(t).update(lists=["also_channel_id"]),
    "a list that is absent": lambda t: _first(t).update(absent=["files"], lists=["files"]),
    "an argument in two lists": lambda t: _first(t).update(absent=["text"]),
    "neither reply nor read": lambda t: _first(t).update(does="send"),
    "no calls": lambda t: t["conversation"].update(calls=[]),
    "an event no person wrote": lambda t: t.update(person_message=False),
}


@pytest.mark.parametrize("why", BROKEN)
def test_a_conversation_that_does_not_hold_together_is_refused(why: str) -> None:
    parse_manifest(_raw("discord"))
    with pytest.raises(ManifestError):
        parse_manifest(_changed(BROKEN[why]))


def test_a_trigger_without_one_is_stored_as_before() -> None:
    assert "conversation" not in TriggerDecl(type="x").model_dump(mode="json")
    call = ConversationCall(tool="t", does="reply", match={"a": "a"})
    kept = TriggerDecl(
        type="x",
        person_message=True,
        conversation=MessageConversation(fields=["a"], calls=[call]),
    ).model_dump(mode="json")
    assert TriggerDecl.model_validate(kept).conversation is not None
