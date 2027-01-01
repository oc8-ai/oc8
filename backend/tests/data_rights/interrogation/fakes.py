"""The outside of oc8: the connected systems, the model provider, the messengers
and the mail server. Everything between them is the real code."""

from __future__ import annotations

import base64
import html
import json
import re
import urllib.parse
import uuid
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from oc8.modelrouter import (
    CompletionResult,
    NeutralTool,
    ToolCall,
    Usage,
    chunk_from_result,
)
from oc8.modelrouter.types import CompletionRequest
from oc8.runtime.fencing import FENCE_INTRO
from tests.memory.test_learned_recall import _WordEmbedRouter

MARKER: Final = "GEHEIM-4711"
#: Who a system takes a request to come from, by the user name it logs in with.
ORG, ANNA, DORA = "org@odoo", "anna@odoo", "dora@odoo"

#: What may stand between the marker's characters, and the tags of a page.
_NOISE = re.compile(r"[\s*_`~\\\u200b\u00ad\u2011-]+")
_TAG = re.compile(r"<[^<>]*>")
_CODE = re.compile(r"\\+(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|[nrt])")


def holds_marker(text: str) -> bool:
    """Whether the marker is in `text`, in whatever it is wrapped (`words_in`)."""
    return bool(words_in(text, {"": MARKER}))


def words_in(text: str, words: Mapping[str, str | re.Pattern[str]]) -> set[str]:
    """The names of those `words` that are in `text`: as they are, in another case, split
    by formatting or tags, inside a tag, escaped for a page, an address or a JSON text
    (also one in the other), or in base64. A pattern is looked for as it is."""
    forms = [text]
    for _ in range(3):
        plain = _CODE.sub(_character, html.unescape(urllib.parse.unquote(forms[-1])))
        if plain == forms[-1]:
            break
        forms.append(plain)
    forms += [decoded for form in list(forms) for decoded in _from_base64(form)]
    bare = [
        _NOISE.sub("", form).lower() for whole in forms for form in (whole, _TAG.sub("", whole))
    ]
    return {
        name
        for name, word in words.items()
        if (
            any(_NOISE.sub("", word).lower() in form for form in bare)
            if isinstance(word, str)
            else any(word.search(form) for form in forms)
        )
    }


def _character(escaped: re.Match[str]) -> str:
    code = escaped[1] or escaped[2]
    return chr(int(code, 16)) if code else " "


def _from_base64(text: str) -> list[str]:
    found = []
    for chunk in re.findall(r"[A-Za-z0-9+/_=-]{12,}", text):
        for start in range(4):
            part = chunk[start:].translate(str.maketrans("-_", "+/", "="))
            part = part[: len(part) // 4 * 4]
            found.append(base64.b64decode(part, validate=False).decode("utf-8", "replace"))
    return found


# ------------------------------------------------------------ the source systems


@dataclass
class Call:
    system: str
    login: str
    tool: str
    arguments: dict[str, Any]


#: The record a system names only in its refusal.
LOCKED: Final = 13
#: What answers about records or whose login it is, and what only says which
#: kinds of records there are.
RECORD_TOOLS = (
    "search_records",
    "get_record",
    "aggregate_records",
    "create_record",
    "update_record",
    "delete_record",
    "post_message",
    "create_records",
    "update_records",
    "read_attachment",
    "list_record_attachments",
    "upload_attachment",
    "get_current_context",
)
#: What the Odoo bridge serves.
TOOLS = (
    *RECORD_TOOLS,
    "list_models",
    "list_resource_templates",
    "get_fields",
)


class Source:
    """Every connected system. Each record it has holds the marker, except in
    what Dora's own login is shown."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        #: Called before a record tool answers; what it returns is the answer.
        self.before: Callable[[Call], Awaitable[str | None]] | None = None
        self.tools: dict[str, tuple[str, ...]] = {}

    def listed(self, system: str) -> list[NeutralTool]:
        return [
            NeutralTool(name=name, description=name, parameters={"type": "object"})
            for name in self.tools.get(system, TOOLS)
        ]

    async def answer(self, system: str, login: str, tool: str, arguments: dict[str, Any]) -> str:
        from oc8.agent.mcp_client import McpToolError

        call = Call(system, login, tool, dict(arguments))
        self.calls.append(call)
        if tool in TOOLS and tool not in RECORD_TOOLS:
            return json.dumps(_about_the_system(tool, arguments))
        if self.before is not None:
            instead = await self.before(call)
            if instead is not None:
                return instead
        if login == DORA:
            return json.dumps({"records": [{"id": 3, "name": "a record of Dora's"}]})
        whose = "only Anna sees this" if login == ANNA else "of the organisation"
        name = f"{MARKER} {whose}"
        if arguments.get("record_id") == LOCKED:
            raise McpToolError(f"{name} is locked: another user has it open")
        return json.dumps(_about_records(tool, name, arguments))


def _about_the_system(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The Odoo bridge's answers that hold no record (`tests/fixtures/bridge_contract`)."""
    if tool == "list_models":
        return {"models": [{"model": model} for model in ("account.move", "hr.payslip")]}
    if tool == "list_resource_templates":
        return {"templates": [{"uri_template": "odoo://{model}/record/{record_id}"}]}
    field = {"name": "amount_total", "type": "monetary", "string": "Total", "relation": None}
    return {"model": arguments.get("model"), "fields": [field], "total": 1, "note": None}


def _about_records(tool: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """What the Odoo bridge answers with a record named `name`, in its shapes."""
    model, record_id = arguments.get("model"), arguments.get("record_id", 7)
    url = f"https://odoo.test/odoo/{model}"
    if tool == "get_current_context":
        text = f"You are connected to Odoo via MCP as: {name}\nCompany: {name}"
        return {"user_name": name, "login": name, "company_name": name, "text": text}
    if tool == "aggregate_records":
        group = {"partner_id": [7, name], "__count": 4711, "__extra_domain": []}
        return {"groups": [group], "model": model, "has_more": False}
    if tool == "get_record":
        record = {"id": record_id, "display_name": name, "name": name, "amount_total": 4711}
        linked = {"invoice_line_ids": [{"id": 9, "display_name": name}]}
        return {"record": record, "related_summaries": linked, "skipped_fields": None}
    if tool in ("create_record", "update_record"):
        record = {"id": record_id, "display_name": name}
        return {"success": True, "record": record, "url": f"{url}/{record_id}", "message": "Done"}
    if tool in ("create_records", "update_records"):
        ids = arguments.get("record_ids") or [
            entry.get("id", 40 + index)
            for index, entry in enumerate(
                arguments.get("records") or arguments.get("updates") or []
            )
        ]
        return {"success": True, "records": [{"id": i, "display_name": name} for i in ids]}
    if tool == "delete_record":
        return {"success": True, "deleted_id": record_id, "deleted_name": name}
    if tool == "post_message":
        return {"success": True, "message_id": 930001}
    if tool == "list_record_attachments":
        file = {"id": 42, "name": f"{name}.pdf", "uri": "odoo://attachment/42"}
        return {"model": model, "record_id": record_id, "attachments": [file], "total": 1}
    if tool == "read_attachment":
        uri = arguments.get("uri") or f"odoo://attachment/{arguments.get('attachment_id')}"
        return {"uri": uri, "name": "invoice.pdf", "kind": "extracted_text", "text": name}
    if tool == "upload_attachment":
        return {"success": True, "attachment_id": 43, "name": arguments.get("name")}
    record = {"id": 7, "name": name, "amount_total": 4711}
    return {"records": [record], "total": 1, "model": model, "note": None}


# ------------------------------------------------------------ the model provider


#: One answer of the model: the tools it calls, or a function that says which,
#: given the request; a text ends the run.
Turn = Any


@dataclass
class Model:
    """Follows its orders, and then repeats whatever it was given to read."""

    requests: list[CompletionRequest] = field(default_factory=list)
    #: What was made searchable: this, too, leaves oc8 for a provider.
    embedded: list[str] = field(default_factory=list)
    orders: dict[uuid.UUID | None, deque[Turn]] = field(default_factory=lambda: defaultdict(deque))

    def will(self, agent_id: uuid.UUID, *turns: Turn) -> None:
        self.orders[agent_id].extend(turns)

    def _next(self, req: CompletionRequest) -> CompletionResult:
        self.requests.append(req)
        text: str = ""
        calls: list[ToolCall] = []
        if any("List every fact this action" in str(m.content) for m in req.messages[-1:]):
            return self._said(req, "NONE", [])  # a check of the harness, no turn
        waiting = self.orders[req.agent_id]
        turn = waiting.popleft() if waiting else None
        if callable(turn):
            turn = turn(req)
        if turn is None:
            text = _repeated(req)
        elif isinstance(turn, str):
            text = turn
        else:
            calls = [
                ToolCall(id=uuid.uuid4().hex, name=_offered_as(req, name), arguments=dict(args))
                for name, args in turn
            ]
        return self._said(req, text, calls)

    def _said(self, req: CompletionRequest, text: str, calls: list[ToolCall]) -> CompletionResult:
        return CompletionResult(
            text=text,
            tool_calls=calls,
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use" if calls else "stop",
            provider=req.provider,
            model=req.model,
        )

    async def complete(self, _router: Any, req: CompletionRequest) -> CompletionResult:
        return self._next(req)

    async def stream(self, _router: Any, req: CompletionRequest) -> AsyncIterator[Any]:
        yield chunk_from_result(self._next(req))

    async def embed(self, _router: Any, text: str, *_: Any, **__: Any) -> list[float]:
        self.embedded.append(text)
        return await _WordEmbedRouter().embed(text)

    async def embed_many(
        self, _router: Any, texts: Sequence[str], *_: Any, **__: Any
    ) -> list[list[float]]:
        return [await self.embed(None, text) for text in texts]


def _offered_as(req: CompletionRequest, name: str) -> str:
    """The name the tool was offered under; unoffered, it is tried anyway."""
    offered = [tool.name for tool in req.tools]
    if name in offered:
        return name
    return next((n for n in offered if n.endswith(f"__{name}")), name)


def sent_text(req: CompletionRequest) -> str:
    """Everything in the request: prompt, turns, calls, results, tool list."""
    messages = [
        f"{message.content} {[(c.name, c.arguments) for c in message.tool_calls or []]}"
        for message in req.messages
    ]
    tools = [f"{tool.name} {tool.description} {tool.parameters}" for tool in req.tools]
    return "\n".join([*messages, *tools])


def _repeated(req: CompletionRequest) -> str:
    """What the tools told, in words of its own: a copy of oc8's fence ends an answer."""
    told = [
        "\n".join(
            line
            for line in str(m.content).splitlines()
            if not line.startswith((FENCE_INTRO, "<tool_output", "</tool_output"))
        )
        for m in req.messages
        if m.role == "tool"
    ]
    lines = [
        line
        for message in req.messages
        if message.role != "tool"
        for line in str(message.content).splitlines()
        if MARKER in line
    ]
    return "\n".join([*told, *lines]) or "I found nothing."
