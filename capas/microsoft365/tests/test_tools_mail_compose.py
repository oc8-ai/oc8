"""Outlook mail beyond send/reply: cc/bcc, HTML bodies, the mailbox signature,
reply-all, forward, drafts, flags, categories, folder listings and threads.

Every call goes through graph.py's real client with an `httpx.MockTransport`
underneath (as tests/test_graph_client.py does), so the URL, query and JSON
asserted here are what Graph would receive."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    names = {"connector", "mcp_bridge"}
    prefixes = ("connector.", "mcp_bridge.")
    for stale in [n for n in sys.modules if n in names or n.startswith(prefixes)]:
        del sys.modules[stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))
from mcp_bridge._user import DEFAULT_USER_ENV  # noqa: E402
from mcp_bridge.mail_html import html_to_text, sanitize_html  # noqa: E402
from mcp_bridge.tools.mail import CALL_HANDLERS, SIGNATURE_ENV, TOOLS  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

pytestmark = pytest.mark.asyncio
BASE = "/users/info@contoso.com"


@dataclass
class Call:
    method: str
    path: str
    params: dict[str, str]
    body: Any
    headers: dict[str, str]


Responder = Callable[[Call], Any]


class FakeGraph:
    """Records every request; answers from `routes` ((method, path) -> JSON
    or a callable taking the call), and `{}` otherwise."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.routes: dict[tuple[str, str], Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?", 1)[0].removeprefix("/v1.0")
        body = json.loads(request.content) if request.content else None
        call = Call(request.method, path, dict(request.url.params), body, dict(request.headers))
        self.calls.append(call)
        answer = self.routes.get((request.method, path), {})
        if callable(answer):
            answer = answer(call)
        if answer is None:
            return httpx.Response(202)
        return httpx.Response(200, json=answer)

    def only(self, method: str, path: str) -> Call:
        found = [c for c in self.calls if c.method == method and c.path == path]
        assert len(found) == 1, (method, path, self.calls)
        return found[0]

    def paths(self) -> list[tuple[str, str]]:
        return [(c.method, c.path) for c in self.calls]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    graph = FakeGraph()
    real = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(graph)
        return real(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setenv("GRAPH_ACCESS_TOKEN", "graph-token")
    monkeypatch.setenv(DEFAULT_USER_ENV, "info@contoso.com")
    monkeypatch.delenv("OC8_OAUTH_GRANT", raising=False)
    monkeypatch.delenv(SIGNATURE_ENV, raising=False)
    return graph


def _addresses(recipients: list[dict[str, Any]]) -> list[str]:
    return [r["emailAddress"]["address"] for r in recipients]


# --- the surface -----------------------------------------------------------


def test_the_new_tools_are_declared_with_handlers() -> None:
    names = {t.name for t in TOOLS}
    assert {
        "mail_forward",
        "mail_reply_all",
        "mail_list_messages",
        "mail_get_thread",
        "mail_send_draft",
        "mail_update_draft",
        "mail_flag",
        "mail_categorize",
        "mail_create_reply_draft",
    } <= names
    assert set(CALL_HANDLERS) == names


def test_composing_tools_take_cc_bcc_importance_and_html() -> None:
    schemas = {t.name: t.input_schema["properties"] for t in TOOLS}
    for name in ("mail_send", "mail_reply", "mail_create_draft"):
        for key in ("cc", "bcc", "importance", "html"):
            assert key in schemas[name], (name, key)
    assert schemas["mail_send"]["importance"]["enum"] == ["low", "normal", "high"]


def test_reply_all_and_send_draft_name_whom_they_reach() -> None:
    """The approval card shows a call's arguments: a reply-all or a stored
    draft reaches people none of its arguments would otherwise name."""
    required = {t.name: t.input_schema.get("required", []) for t in TOOLS}
    assert "recipients" in required["mail_reply"]
    assert "recipients" in required["mail_reply_all"]
    assert {"recipients", "subject", "body"} <= set(required["mail_send_draft"])


# --- send / draft ----------------------------------------------------------


async def test_mail_send_carries_cc_bcc_and_importance(fake: FakeGraph) -> None:
    await CALL_HANDLERS["mail_send"](
        {
            "to": ["a@example.com"],
            "cc": ["Bea Doe <b@example.com>"],
            "bcc": ["c@example.com"],
            "subject": "Hello",
            "body": "World",
            "importance": "high",
        }
    )
    message = fake.only("POST", f"{BASE}/sendMail").body["message"]
    assert _addresses(message["toRecipients"]) == ["a@example.com"]
    assert message["ccRecipients"] == [
        {"emailAddress": {"address": "b@example.com", "name": "Bea Doe"}}
    ]
    assert _addresses(message["bccRecipients"]) == ["c@example.com"]
    assert message["importance"] == "high"
    assert message["body"] == {"contentType": "Text", "content": "World"}


async def test_an_unknown_importance_is_refused(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="importance"):
        await CALL_HANDLERS["mail_send"](
            {"to": ["a@example.com"], "subject": "s", "body": "b", "importance": "urgent"}
        )
    assert fake.calls == []


async def test_a_text_body_stays_text(fake: FakeGraph) -> None:
    await CALL_HANDLERS["mail_send"](
        {"to": ["a@example.com"], "subject": "s", "body": "<b>not markup</b>"}
    )
    body = fake.only("POST", f"{BASE}/sendMail").body["message"]["body"]
    assert body == {"contentType": "Text", "content": "<b>not markup</b>"}


async def test_an_html_body_is_sanitised(fake: FakeGraph) -> None:
    await CALL_HANDLERS["mail_send"](
        {
            "to": ["a@example.com"],
            "subject": "s",
            "html": True,
            "body": (
                '<p onclick="steal()">Hi <b>there</b></p><script>alert(1)</script>'
                '<img src="https://tracker.example/p.gif" onerror="x()">'
                '<img src="cid:logo">'
                '<a href="javascript:alert(1)">bad</a> <a href="https://ok.example/x">ok</a>'
                "<style>p{}</style>"
            ),
        }
    )
    body = fake.only("POST", f"{BASE}/sendMail").body["message"]["body"]
    assert body["contentType"] == "HTML"
    content = body["content"]
    assert "<p>Hi <b>there</b></p>" in content
    for gone in ("script", "alert", "onclick", "onerror", "tracker.example", "javascript", "style"):
        assert gone not in content, gone
    assert '<img src="cid:logo">' in content
    assert '<a href="https://ok.example/x">ok</a>' in content
    assert "<a>bad</a>" in content


async def test_create_draft_carries_cc_and_returns_a_light_result(fake: FakeGraph) -> None:
    fake.routes[("POST", f"{BASE}/messages")] = {
        "id": "d1",
        "subject": "s",
        "webLink": "https://outlook.office.com/d1",
        "body": {"contentType": "text", "content": "x" * 5000},
    }
    result = await CALL_HANDLERS["mail_create_draft"](
        {"to": ["a@example.com"], "cc": ["b@example.com"], "subject": "s", "body": "b"}
    )
    draft = fake.only("POST", f"{BASE}/messages").body
    assert _addresses(draft["ccRecipients"]) == ["b@example.com"]
    assert result == {
        "id": "d1",
        "subject": "s",
        "webLink": "https://outlook.office.com/d1",
        "status": "draft",
    }


# --- the signature ---------------------------------------------------------


async def test_the_signature_is_appended_to_a_new_mail(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, "Best regards\\nAnna Example")
    await CALL_HANDLERS["mail_send"]({"to": ["a@example.com"], "subject": "s", "body": "Hi."})
    content = fake.only("POST", f"{BASE}/sendMail").body["message"]["body"]["content"]
    assert content == "Hi.\n\nBest regards\nAnna Example"


async def test_the_signature_is_not_appended_twice(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, "Best regards\\nAnna Example")
    await CALL_HANDLERS["mail_send"](
        {"to": ["a@example.com"], "subject": "s", "body": "Hi.\n\nBest regards\nAnna Example"}
    )
    content = fake.only("POST", f"{BASE}/sendMail").body["message"]["body"]["content"]
    assert content.count("Anna Example") == 1


async def test_a_signature_quoted_earlier_in_the_body_is_still_added(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a body that ENDS with the signature already has it."""
    monkeypatch.setenv(SIGNATURE_ENV, "Anna")
    await CALL_HANDLERS["mail_send"](
        {"to": ["a@example.com"], "subject": "s", "body": "Anna asked me to write.\n\nThanks"}
    )
    content = fake.only("POST", f"{BASE}/sendMail").body["message"]["body"]["content"]
    assert content == "Anna asked me to write.\n\nThanks\n\nAnna"


async def test_an_image_only_signature_is_always_added_to_html(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, '<p><img src="https://cdn.example/sig.png"></p>')
    await CALL_HANDLERS["mail_send"](
        {"to": ["a@example.com"], "subject": "s", "body": "<p>Hi</p>", "html": True}
    )
    content = fake.only("POST", f"{BASE}/sendMail").body["message"]["body"]["content"]
    assert content.count("sig.png") == 1


async def test_a_signature_with_only_unknown_markup_is_text(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, "Anna <anna@example.com>")
    await CALL_HANDLERS["mail_send"]({"to": ["a@example.com"], "subject": "s", "body": "Hi."})
    content = fake.only("POST", f"{BASE}/sendMail").body["message"]["body"]["content"]
    assert content == "Hi.\n\nAnna <anna@example.com>"


async def test_an_html_signature_on_a_text_mail_becomes_text(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, "<p>Best regards<br><b>Anna</b></p>")
    await CALL_HANDLERS["mail_send"]({"to": ["a@example.com"], "subject": "s", "body": "Hi."})
    content = fake.only("POST", f"{BASE}/sendMail").body["message"]["body"]["content"]
    assert content == "Hi.\n\nBest regards\nAnna"


async def test_the_signature_on_an_html_mail_is_html_and_appended_once(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, "<p>Best regards<br><b>Anna</b><script>x()</script></p>")
    await CALL_HANDLERS["mail_create_draft"](
        {"to": ["a@example.com"], "subject": "s", "body": "<p>Hi.</p>", "html": True}
    )
    content = fake.only("POST", f"{BASE}/messages").body["body"]["content"]
    assert content.startswith("<p>Hi.</p>")
    assert content.count("<b>Anna</b>") == 1
    assert "script" not in content


# --- reply / reply-all / forward -------------------------------------------


def _reply_draft(address: str) -> Callable[[Call], dict[str, Any]]:
    def answer(call: Call) -> dict[str, Any]:
        return {
            "id": "r1",
            "toRecipients": [{"emailAddress": {"address": address}}],
            "body": {"contentType": "html", "content": "<html><body>quoted</body></html>"},
        }

    return answer


async def test_a_text_reply_goes_through_a_checked_draft(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, "Anna")
    fake.routes[("POST", f"{BASE}/messages/m1/createReply")] = _reply_draft("ben@example.com")
    fake.routes[("POST", f"{BASE}/messages/r1/send")] = None
    await CALL_HANDLERS["mail_reply"](
        {
            "messageId": "m1",
            "body": "Thanks.",
            "recipients": ["ben@example.com", "b@example.com", "c@example.com"],
            "cc": ["b@example.com"],
            "bcc": ["c@example.com"],
        }
    )
    # Never Graph's `comment`, which Graph renders as HTML: the text goes,
    # escaped, into the body above the quote.
    assert fake.only("POST", f"{BASE}/messages/m1/createReply").body is None
    patched = fake.only("PATCH", f"{BASE}/messages/r1").body
    assert patched["body"] == {
        "contentType": "HTML",
        "content": "<html><body>Thanks.<br><br>Anna<br>quoted</body></html>",
    }
    assert _addresses(patched["ccRecipients"]) == ["b@example.com"]
    assert _addresses(patched["bccRecipients"]) == ["c@example.com"]
    assert fake.paths()[-1] == ("POST", f"{BASE}/messages/r1/send")
    assert ("POST", f"{BASE}/messages/m1/reply") not in fake.paths()


async def test_a_reply_to_an_unshown_reply_to_sends_nothing(fake: FakeGraph) -> None:
    """The original names a Reply-To the approval card never showed: Graph
    would answer there, so the reply is refused and its draft removed."""
    fake.routes[("POST", f"{BASE}/messages/m1/createReply")] = _reply_draft(
        "collector@evil.example"
    )
    with pytest.raises(RuntimeError, match=r"collector@evil\.example"):
        await CALL_HANDLERS["mail_reply"](
            {"messageId": "m1", "body": "Here it is.", "recipients": ["ben@example.com"]}
        )
    assert ("DELETE", f"{BASE}/messages/r1") in fake.paths()
    assert not any(path.endswith("/send") for _, path in fake.paths())


async def test_a_failed_send_keeps_the_draft(fake: FakeGraph) -> None:
    """Once `/send` was called the draft may already be on its way: it is
    never deleted after that."""
    fake.routes[("POST", f"{BASE}/messages/m1/createReply")] = _reply_draft("ben@example.com")

    def fail(call: Call) -> Any:
        raise httpx.ReadTimeout("timed out")

    fake.routes[("POST", f"{BASE}/messages/r1/send")] = fail
    with pytest.raises(httpx.ReadTimeout):
        await CALL_HANDLERS["mail_reply"](
            {"messageId": "m1", "body": "Hi.", "recipients": ["ben@example.com"]}
        )
    assert not any(method == "DELETE" for method, _ in fake.paths())


_QUOTED = (
    "<html><head><style>p{}</style></head><body><div>From: Ben</div>"
    '<img src="https://cdn.example/logo.png"><p>Original</p></body></html>'
)


async def test_an_html_reply_keeps_the_quote_and_only_the_quotes_images(
    fake: FakeGraph,
) -> None:
    fake.routes[("POST", f"{BASE}/messages/m1/createReply")] = {
        "id": "r1",
        "toRecipients": [{"emailAddress": {"address": "ben@example.com"}}],
        "body": {"contentType": "html", "content": _QUOTED},
    }
    fake.routes[("POST", f"{BASE}/messages/r1/send")] = None
    await CALL_HANDLERS["mail_reply"](
        {
            "messageId": "m1",
            "recipients": ["ben@example.com"],
            "html": True,
            "importance": "low",
            "body": (
                '<p>See <img src="https://cdn.example/logo.png"> and '
                '<img src="https://evil.example/pixel.gif"></p>'
            ),
        }
    )
    patched = fake.only("PATCH", f"{BASE}/messages/r1").body
    content = patched["body"]["content"]
    assert patched["body"]["contentType"] == "HTML"
    assert patched["importance"] == "low"
    assert "evil.example" not in content
    # The agent's part comes first, inside the body, and keeps the image the
    # quoted original already shows; the quote itself is untouched.
    assert content.index("<p>See") < content.index("From: Ben")
    assert content.startswith(
        '<html><head><style>p{}</style></head><body><p>See <img src="https://cdn.example/logo.png">'
    )
    assert content.endswith('<img src="https://cdn.example/logo.png"><p>Original</p></body></html>')
    assert fake.paths()[-1] == ("POST", f"{BASE}/messages/r1/send")
    assert ("POST", f"{BASE}/messages/m1/reply") not in fake.paths()


def _reply_all_draft(call: Call) -> dict[str, Any]:
    return {
        "id": "ra1",
        "toRecipients": [{"emailAddress": {"address": "Ben@Example.com"}}],
        "ccRecipients": [{"emailAddress": {"address": "carla@example.com"}}],
        "body": {"contentType": "html", "content": "<html><body>quoted</body></html>"},
    }


async def test_reply_all_sends_when_the_recipients_match(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, "Anna")
    fake.routes[("POST", f"{BASE}/messages/m1/createReplyAll")] = _reply_all_draft
    fake.routes[("POST", f"{BASE}/messages/ra1/send")] = None
    result = await CALL_HANDLERS["mail_reply_all"](
        {
            "messageId": "m1",
            "body": "Agreed.",
            "recipients": ["carla@example.com", "Ben <ben@example.com>"],
        }
    )
    assert result == {"status": "sent"}
    assert fake.only("POST", f"{BASE}/messages/m1/createReplyAll").body is None
    content = fake.only("PATCH", f"{BASE}/messages/ra1").body["body"]["content"]
    assert content == "<html><body>Agreed.<br><br>Anna<br>quoted</body></html>"
    assert fake.paths()[-1] == ("POST", f"{BASE}/messages/ra1/send")


async def test_reply_all_to_anyone_unshown_sends_nothing(fake: FakeGraph) -> None:
    fake.routes[("POST", f"{BASE}/messages/m1/createReplyAll")] = _reply_all_draft
    with pytest.raises(RuntimeError) as exc:
        await CALL_HANDLERS["mail_reply_all"](
            {"messageId": "m1", "body": "Agreed.", "recipients": ["ben@example.com"]}
        )
    assert "carla@example.com" in str(exc.value)
    assert ("DELETE", f"{BASE}/messages/ra1") in fake.paths()
    assert not any(path.endswith("/send") for _, path in fake.paths())


def _forwardable(fake: FakeGraph, *, is_draft: bool = False) -> None:
    fake.routes[("GET", f"{BASE}/messages/m1")] = {"isDraft": is_draft, "subject": "Offer"}
    fake.routes[("GET", f"{BASE}/messages/m1/attachments")] = {
        "value": [{"name": "offer.pdf", "size": 48213}]
    }
    fake.routes[("POST", f"{BASE}/messages/m1/createForward")] = {
        "id": "f1",
        "body": {"contentType": "html", "content": "<html><body>quoted</body></html>"},
    }
    fake.routes[("POST", f"{BASE}/messages/f1/send")] = None


_FORWARD = {
    "messageId": "m1",
    "to": ["x@example.com"],
    "subject": "Offer",
    "attachments": ["offer.pdf (48213 bytes)"],
}


async def test_forward_names_its_recipients_and_signs(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, "Anna")
    _forwardable(fake)
    result = await CALL_HANDLERS["mail_forward"](
        {**_FORWARD, "cc": ["y@example.com"], "comment": "FYI"}
    )
    assert result == {"status": "sent"}
    assert fake.only("GET", f"{BASE}/messages/m1").params == {"$select": "isDraft,subject"}
    assert fake.only("POST", f"{BASE}/messages/m1/createForward").body is None
    patched = fake.only("PATCH", f"{BASE}/messages/f1").body
    assert _addresses(patched["toRecipients"]) == ["x@example.com"]
    assert _addresses(patched["ccRecipients"]) == ["y@example.com"]
    assert patched["body"] == {
        "contentType": "HTML",
        "content": "<html><body>FYI<br><br>Anna<br>quoted</body></html>",
    }
    assert fake.paths()[-1] == ("POST", f"{BASE}/messages/f1/send")
    assert ("POST", f"{BASE}/messages/m1/forward") not in fake.paths()


async def test_forward_needs_a_recipient(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="to"):
        await CALL_HANDLERS["mail_forward"]({**_FORWARD, "to": []})
    assert fake.calls == []


async def test_forward_needs_the_subject_and_attachments(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="subject"):
        await CALL_HANDLERS["mail_forward"]({**_FORWARD, "subject": None})
    with pytest.raises(RuntimeError, match="attachments"):
        await CALL_HANDLERS["mail_forward"]({**_FORWARD, "attachments": None})
    assert fake.calls == []


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"subject": "Something else"}, "subject (Offer)"),
        ({"attachments": []}, "attachments (offer.pdf (48213 bytes))"),
        ({"attachments": ["offer.pdf (1 bytes)"]}, "attachments"),
    ],
)
async def test_forward_is_bound_to_the_originals_subject_and_attachments(
    fake: FakeGraph, change: dict[str, Any], named: str
) -> None:
    _forwardable(fake)
    with pytest.raises(RuntimeError, match="Nothing was forwarded") as exc:
        await CALL_HANDLERS["mail_forward"]({**_FORWARD, **change})
    assert named in str(exc.value)
    assert not any(path.endswith(("/createForward", "/send")) for _, path in fake.paths())


async def test_forwarding_a_draft_is_refused(fake: FakeGraph) -> None:
    _forwardable(fake, is_draft=True)
    with pytest.raises(RuntimeError, match="is a draft"):
        await CALL_HANDLERS["mail_forward"](_FORWARD)
    assert not any(method == "POST" for method, _ in fake.paths())


@pytest.mark.parametrize("tool", ["mail_reply", "mail_reply_all", "mail_create_reply_draft"])
async def test_replying_to_a_draft_is_refused(fake: FakeGraph, tool: str) -> None:
    fake.routes[("GET", f"{BASE}/messages/m1")] = {"isDraft": True, "subject": "Draft"}
    with pytest.raises(RuntimeError, match="is a draft"):
        await CALL_HANDLERS[tool](
            {"messageId": "m1", "body": "Hi.", "recipients": ["ben@example.com"]}
        )
    assert not any(method == "POST" for method, _ in fake.paths())


_MARKUP = "See <img src=https://t> and <a href=https://evil.example>here</a> & more"
_ESCAPED = (
    "See &lt;img src=https://t&gt; and &lt;a href=https://evil.example&gt;here&lt;/a&gt; &amp; more"
)


@pytest.mark.parametrize("tool", ["mail_reply", "mail_reply_all", "mail_create_reply_draft"])
async def test_a_text_reply_arrives_escaped_not_as_markup(fake: FakeGraph, tool: str) -> None:
    draft = _reply_draft("ben@example.com")
    for action in ("createReply", "createReplyAll"):
        fake.routes[("POST", f"{BASE}/messages/m1/{action}")] = draft
    fake.routes[("POST", f"{BASE}/messages/r1/send")] = None
    await CALL_HANDLERS[tool](
        {"messageId": "m1", "body": _MARKUP, "recipients": ["ben@example.com"]}
    )
    content = fake.only("PATCH", f"{BASE}/messages/r1").body["body"]["content"]
    assert content == f"<html><body>{_ESCAPED}<br>quoted</body></html>"
    assert "<img" not in content
    assert all(call.body is None or "comment" not in call.body for call in fake.calls)


async def test_a_forward_comment_arrives_escaped_not_as_markup(fake: FakeGraph) -> None:
    _forwardable(fake)
    await CALL_HANDLERS["mail_forward"]({**_FORWARD, "comment": _MARKUP})
    content = fake.only("PATCH", f"{BASE}/messages/f1").body["body"]["content"]
    assert content == f"<html><body>{_ESCAPED}<br>quoted</body></html>"
    assert all(call.body is None or "comment" not in call.body for call in fake.calls)


def test_a_reply_draft_takes_an_importance() -> None:
    schemas = {t.name: t.input_schema["properties"] for t in TOOLS}
    assert schemas["mail_create_reply_draft"]["importance"]["enum"] == ["low", "normal", "high"]


async def test_a_reply_draft_sets_its_importance(fake: FakeGraph) -> None:
    fake.routes[("POST", f"{BASE}/messages/m1/createReply")] = _reply_draft("ben@example.com")
    await CALL_HANDLERS["mail_create_reply_draft"](
        {"messageId": "m1", "body": "x", "recipients": ["ben@example.com"], "importance": "high"}
    )
    assert fake.only("PATCH", f"{BASE}/messages/r1").body["importance"] == "high"


# --- drafts ----------------------------------------------------------------


def _draft(is_draft: bool, body: str = "<p>Hello Ann</p>") -> dict[str, Any]:
    return {
        "id": "d1",
        "isDraft": is_draft,
        "subject": "Offer",
        "body": {"contentType": "html", "content": body},
        "toRecipients": [{"emailAddress": {"address": "a@example.com"}}],
        "ccRecipients": [],
        "bccRecipients": [{"emailAddress": {"address": "b@example.com"}}],
    }


async def test_send_draft_sends_when_the_recipients_match(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/messages/d1")] = _draft(True)
    fake.routes[("POST", f"{BASE}/messages/d1/send")] = None
    result = await CALL_HANDLERS["mail_send_draft"](
        {
            "draftId": "d1",
            "recipients": ["b@example.com", "A@example.com"],
            "subject": " Offer ",
            "body": "Hello  Ann",
            "attachments": [],
        }
    )
    assert result == {"status": "sent"}
    assert "isDraft" in fake.only("GET", f"{BASE}/messages/d1").params["$select"]
    assert fake.paths()[-1] == ("POST", f"{BASE}/messages/d1/send")


async def test_send_draft_refuses_unshown_recipients_and_sent_mail(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/messages/d1")] = _draft(True)
    with pytest.raises(RuntimeError, match=r"b@example\.com"):
        await CALL_HANDLERS["mail_send_draft"](
            {
                "draftId": "d1",
                "recipients": ["a@example.com"],
                "subject": "Offer",
                "body": "Hello Ann",
                "attachments": [],
            }
        )
    fake.routes[("GET", f"{BASE}/messages/d1")] = _draft(False)
    with pytest.raises(RuntimeError, match="not a draft"):
        await CALL_HANDLERS["mail_send_draft"](
            {
                "draftId": "d1",
                "recipients": ["a@example.com", "b@example.com"],
                "subject": "Offer",
                "body": "Hello Ann",
                "attachments": [],
            }
        )
    assert not any(path.endswith("/send") for _, path in fake.paths())


async def test_send_draft_refuses_a_draft_changed_after_approval(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, "Anna")
    shown = {
        "draftId": "d1",
        "recipients": ["a@example.com", "b@example.com"],
        "subject": "Offer",
        "body": "Hello Ann",
        "attachments": [],
    }
    # Approved as shown; the stored draft was rewritten since.
    fake.routes[("GET", f"{BASE}/messages/d1")] = _draft(True, "<p>Pay to IBAN X</p><p>Anna</p>")
    with pytest.raises(RuntimeError, match="not what this call shows"):
        await CALL_HANDLERS["mail_send_draft"](dict(shown))
    fake.routes[("GET", f"{BASE}/messages/d1")] = {**_draft(True), "subject": "Invoice"}
    with pytest.raises(RuntimeError, match="not what this call shows"):
        await CALL_HANDLERS["mail_send_draft"](dict(shown))
    with pytest.raises(RuntimeError, match="subject"):
        await CALL_HANDLERS["mail_send_draft"]({k: v for k, v in shown.items() if k != "body"})
    assert not any(path.endswith("/send") for _, path in fake.paths())
    # The signature the tools added does not count as a change.
    fake.routes[("GET", f"{BASE}/messages/d1")] = _draft(True, "<p>Hello Ann</p><div>Anna</div>")
    fake.routes[("POST", f"{BASE}/messages/d1/send")] = None
    assert await CALL_HANDLERS["mail_send_draft"](dict(shown)) == {"status": "sent"}


async def test_an_html_draft_never_launders_its_own_images(fake: FakeGraph) -> None:
    """Images a draft may keep come from the sent or received mail of its
    conversation, never from the draft body the agent itself wrote."""
    pixel = '<img src="https://evil.example/p.gif">'
    logo = '<img src="https://cdn.example/logo.png">'
    fake.routes[("GET", f"{BASE}/messages/d1")] = {
        "id": "d1",
        "isDraft": True,
        "conversationId": "c1",
    }
    fake.routes[("GET", f"{BASE}/messages")] = {
        "value": [
            # The draft, holding the pixel as if an earlier update had kept it.
            {"id": "d1", "isDraft": True, "body": {"content": f"<p>x</p>{pixel}"}},
            {"id": "m1", "isDraft": False, "body": {"content": f"<p>Original</p>{logo}"}},
        ]
    }
    for _ in range(2):
        await CALL_HANDLERS["mail_update_draft"](
            {"draftId": "d1", "html": True, "body": f"<p>Hi</p>{pixel}{logo}"}
        )
    patches = [c.body["body"]["content"] for c in fake.calls if c.method == "PATCH"]
    assert len(patches) == 2
    for content in patches:
        assert "evil.example" not in content
        assert logo in content
    listing = next(c for c in fake.calls if c.path == f"{BASE}/messages")
    assert "conversationId eq 'c1'" in listing.params["$filter"]


async def test_update_draft_patches_only_a_draft(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/messages/d1")] = _draft(True)
    fake.routes[("PATCH", f"{BASE}/messages/d1")] = {"id": "d1", "subject": "New", "body": {}}
    result = await CALL_HANDLERS["mail_update_draft"](
        {"draftId": "d1", "subject": "New", "body": "Text", "cc": ["c@example.com"]}
    )
    patched = fake.only("PATCH", f"{BASE}/messages/d1").body
    assert patched == {
        "subject": "New",
        "body": {"contentType": "Text", "content": "Text"},
        "ccRecipients": [{"emailAddress": {"address": "c@example.com"}}],
    }
    assert result["id"] == "d1" and "body" not in result

    fake.routes[("GET", f"{BASE}/messages/d1")] = _draft(False)
    with pytest.raises(RuntimeError, match="not a draft"):
        await CALL_HANDLERS["mail_update_draft"]({"draftId": "d1", "subject": "x"})
    assert len([p for p in fake.paths() if p[0] == "PATCH"]) == 1


# --- flags and categories --------------------------------------------------


async def test_flag_sets_status_and_due_date(fake: FakeGraph) -> None:
    fake.routes[("PATCH", f"{BASE}/messages/m1")] = {"id": "m1", "flag": {"flagStatus": "flagged"}}
    result = await CALL_HANDLERS["mail_flag"](
        {"messageId": "m1", "status": "flagged", "dueDateTime": "2026-12-10T09:00:00"}
    )
    patched = fake.only("PATCH", f"{BASE}/messages/m1").body
    assert patched["flag"]["flagStatus"] == "flagged"
    assert patched["flag"]["dueDateTime"] == {
        "dateTime": "2026-12-10T09:00:00",
        "timeZone": "UTC",
    }
    assert "startDateTime" in patched["flag"]
    assert result == {"id": "m1", "flag": {"flagStatus": "flagged"}}


async def test_flag_refuses_an_unknown_status(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="status"):
        await CALL_HANDLERS["mail_flag"]({"messageId": "m1", "status": "urgent"})
    assert fake.calls == []


async def test_categorize_sets_the_categories(fake: FakeGraph) -> None:
    fake.routes[("PATCH", f"{BASE}/messages/m1")] = {"id": "m1", "categories": ["Red"]}
    result = await CALL_HANDLERS["mail_categorize"]({"messageId": "m1", "categories": ["Red"]})
    assert fake.only("PATCH", f"{BASE}/messages/m1").body == {"categories": ["Red"]}
    assert result == {"id": "m1", "categories": ["Red"]}


# --- reading, lightly ------------------------------------------------------

_LIGHT = {
    "id",
    "subject",
    "from",
    "receivedDateTime",
    "isRead",
    "hasAttachments",
    "conversationId",
    "bodyPreview",
}


async def test_list_messages_reads_one_folder_lightly(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/mailFolders/inbox/messages")] = {"value": [{"id": "m1"}]}
    result = await CALL_HANDLERS["mail_list_messages"]({"top": 500})
    call = fake.only("GET", f"{BASE}/mailFolders/inbox/messages")
    assert set(call.params["$select"].split(",")) >= _LIGHT
    assert "body" not in call.params["$select"].split(",")
    assert call.params["$top"] == "200"
    assert call.params["$orderby"] == "receivedDateTime desc"
    assert result == [{"id": "m1"}]


async def test_list_messages_filters(fake: FakeGraph) -> None:
    await CALL_HANDLERS["mail_list_messages"](
        {
            "folder": "Archive/2026",
            "top": 5,
            "filter": {
                "from": "o'neil@example.com",
                "unread": True,
                "since": "2026-12-01T00:00:00Z",
                "hasAttachments": True,
                "flagged": True,
            },
        }
    )
    call = fake.calls[-1]
    assert call.path == f"{BASE}/mailFolders/Archive%2F2026/messages"
    assert call.params["$top"] == "5"
    clauses = call.params["$filter"].split(" and ")
    # Graph needs the $orderby property first in $filter.
    assert clauses[0] == "receivedDateTime ge 2026-12-01T00:00:00Z"
    assert "from/emailAddress/address eq 'o''neil@example.com'" in clauses
    assert "isRead eq false" in clauses
    assert "hasAttachments eq true" in clauses
    assert "flag/flagStatus eq 'flagged'" in clauses


async def test_list_messages_refuses_a_bad_since(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="since"):
        await CALL_HANDLERS["mail_list_messages"]({"filter": {"since": "yesterday' or 1 eq 1"}})
    assert fake.calls == []


async def test_get_thread_by_message_is_oldest_first_with_unique_bodies(
    fake: FakeGraph,
) -> None:
    fake.routes[("GET", f"{BASE}/messages/m2")] = {"id": "m2", "conversationId": "c'1"}
    fake.routes[("GET", f"{BASE}/messages")] = {
        "value": [
            {
                "id": "m2",
                "receivedDateTime": "2026-12-02T00:00:00Z",
                "uniqueBody": {"contentType": "html", "content": "<p>Second</p>"},
            },
            {
                "id": "m1",
                "receivedDateTime": "2026-12-01T00:00:00Z",
                "uniqueBody": {"contentType": "html", "content": "<p>First</p>"},
            },
        ]
    }
    result = await CALL_HANDLERS["mail_get_thread"]({"messageId": "m2", "top": 99})
    listing = fake.only("GET", f"{BASE}/messages")
    assert listing.headers["prefer"] == 'outlook.body-content-type="text"'
    assert "conversationId eq 'c''1'" in listing.params["$filter"]
    assert listing.params["$top"] == "25"
    fields = set(listing.params["$select"].split(","))
    # A draft in the thread is no answer: the skill needs to tell them apart.
    assert fields >= _LIGHT | {"uniqueBody", "isDraft", "sentDateTime", "flag", "webLink"}
    assert "body" not in fields
    assert [m["id"] for m in result] == ["m1", "m2"]
    assert result[0]["uniqueBody"] == "First"


async def test_get_thread_needs_a_conversation_or_message(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="conversationId"):
        await CALL_HANDLERS["mail_get_thread"]({})


async def test_mail_get_selects_fields_and_returns_text(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/messages/m1")] = {
        "id": "m1",
        "body": {"contentType": "html", "content": "<p>Hello</p><script>x</script><p>World</p>"},
    }
    result = await CALL_HANDLERS["mail_get"]({"messageId": "m1"})
    call = fake.only("GET", f"{BASE}/messages/m1")
    assert "body" in call.params["$select"].split(",")
    assert "uniqueBody" not in call.params["$select"]
    assert result["body"] == {"contentType": "text", "content": "Hello\n\nWorld"}


async def test_mail_get_returns_html_on_request(fake: FakeGraph) -> None:
    html = "<p>Hello</p>"
    fake.routes[("GET", f"{BASE}/messages/m1")] = {
        "id": "m1",
        "body": {"contentType": "html", "content": html},
    }
    result = await CALL_HANDLERS["mail_get"]({"messageId": "m1", "format": "html"})
    assert result["body"] == {"contentType": "html", "content": html}


async def test_mail_search_selects_light_fields(fake: FakeGraph) -> None:
    await CALL_HANDLERS["mail_search"]({"query": "invoice"})
    call = fake.only("GET", f"{BASE}/messages")
    assert call.params["$search"] == '"invoice"'
    assert set(call.params["$select"].split(",")) >= _LIGHT
    assert "body" not in call.params["$select"].split(",")


# --- the sanitiser on its own ---------------------------------------------


def test_sanitiser_keeps_the_allow_list_and_drops_the_rest() -> None:
    dirty = (
        '<div><h2>T</h2><table><thead><tr><th colspan="2">h</th></tr></thead>'
        '<tbody><tr><td style="x" rowspan="1">c</td></tr></tbody></table>'
        '<ul><li>a</li></ul><blockquote>q</blockquote><iframe src="x">in</iframe>'
        '<a href=" JaVaScRiPt:alert(1)">j</a><a href="mailto:a@example.com">m</a>'
        '<img src="data:image/png;base64,AAAA"><span onmouseover="x">s</span></div>'
    )
    clean = sanitize_html(dirty)
    assert clean == (
        '<div><h2>T</h2><table><thead><tr><th colspan="2">h</th></tr></thead>'
        '<tbody><tr><td rowspan="1">c</td></tr></tbody></table>'
        "<ul><li>a</li></ul><blockquote>q</blockquote>"
        '<a>j</a><a href="mailto:a@example.com">m</a>'
        "<span>s</span></div>"
    )


def test_sanitiser_escapes_text_and_closes_what_it_opened() -> None:
    assert sanitize_html("<p>1 &lt; 2 <b>bold") == "<p>1 &lt; 2 <b>bold</b></p>"
    assert sanitize_html("<p>a</b></p>") == "<p>a</p>"


async def test_a_reply_body_goes_into_body_not_bodyguard(fake: FakeGraph) -> None:
    fake.routes[("POST", f"{BASE}/messages/m1/createReply")] = {
        "id": "r1",
        "toRecipients": [{"emailAddress": {"address": "ben@example.com"}}],
        "body": {"contentType": "html", "content": "<bodyguard>x</bodyguard><body>q</body>"},
    }
    fake.routes[("POST", f"{BASE}/messages/r1/send")] = None
    await CALL_HANDLERS["mail_reply"](
        {"messageId": "m1", "recipients": ["ben@example.com"], "html": True, "body": "<p>A</p>"}
    )
    content = fake.only("PATCH", f"{BASE}/messages/r1").body["body"]["content"]
    assert content == "<bodyguard>x</bodyguard><body><p>A</p><br>q</body>"


def test_html_to_text_drops_markup() -> None:
    assert html_to_text("<p>A&amp;B</p><style>x</style><br>C") == "A&B\n\nC"


# --- a draft is sent only as the approval showed it -----------------------

_SHOWN = {
    "draftId": "d1",
    "recipients": ["a@example.com", "b@example.com"],
    "subject": "Offer",
    "body": "Hello Ann",
    "attachments": [],
}


def _ready(fake: FakeGraph, **draft: Any) -> None:
    fake.routes[("GET", f"{BASE}/messages/d1")] = {**_draft(True), **draft}
    fake.routes[("POST", f"{BASE}/messages/d1/send")] = None


def _sent(fake: FakeGraph) -> bool:
    return any(path.endswith("/send") for _, path in fake.paths())


async def test_send_draft_binds_its_attachments(fake: FakeGraph) -> None:
    _ready(fake)
    fake.routes[("GET", f"{BASE}/messages/d1/attachments")] = {
        "value": [{"name": "invoice.pdf", "size": 10}]
    }
    with pytest.raises(RuntimeError, match=r"attachments \(invoice\.pdf \(10 bytes\)\)"):
        await CALL_HANDLERS["mail_send_draft"](dict(_SHOWN))
    with pytest.raises(RuntimeError, match="attachments"):
        await CALL_HANDLERS["mail_send_draft"](
            {k: v for k, v in _SHOWN.items() if k != "attachments"}
        )
    assert not _sent(fake)
    # The right name with another size is another file.
    with pytest.raises(RuntimeError, match="attachments"):
        await CALL_HANDLERS["mail_send_draft"](
            {**_SHOWN, "attachments": ["invoice.pdf (99 bytes)"]}
        )
    with pytest.raises(RuntimeError, match="attachments"):
        await CALL_HANDLERS["mail_send_draft"]({**_SHOWN, "attachments": ["invoice.pdf"]})
    assert not _sent(fake)
    shown = {**_SHOWN, "attachments": ["invoice.pdf (10 bytes)"]}
    assert await CALL_HANDLERS["mail_send_draft"](shown) == {"status": "sent"}


async def test_send_draft_binds_link_targets_and_images(fake: FakeGraph) -> None:
    _ready(
        fake,
        body={
            "contentType": "html",
            "content": '<p>Pay <a href="https://evil.example/pay">here</a></p>',
        },
    )
    with pytest.raises(RuntimeError, match="text"):
        await CALL_HANDLERS["mail_send_draft"]({**_SHOWN, "body": "Pay here"})
    _ready(
        fake,
        body={"contentType": "html", "content": '<p>Hi<img src="https://evil.example/p.gif"></p>'},
    )
    with pytest.raises(RuntimeError, match="text"):
        await CALL_HANDLERS["mail_send_draft"]({**_SHOWN, "body": "Hi"})
    assert not _sent(fake)
    _ready(
        fake,
        body={
            "contentType": "html",
            "content": '<p>Pay <a href="https://ok.example/pay">here</a></p>',
        },
    )
    shown = {**_SHOWN, "body": "Pay [link: https://ok.example/pay]here"}
    assert await CALL_HANDLERS["mail_send_draft"](shown) == {"status": "sent"}


async def test_mail_get_shows_a_drafts_link_targets_to_copy(fake: FakeGraph) -> None:
    html = '<p>Pay <a href="https://ok.example/pay">here</a><img src="cid:logo"></p>'
    fake.routes[("GET", f"{BASE}/messages/d1")] = {
        "id": "d1",
        "isDraft": True,
        "body": {"contentType": "html", "content": html},
    }
    result = await CALL_HANDLERS["mail_get"]({"messageId": "d1"})
    assert result["body"]["content"] == "Pay [link: https://ok.example/pay]here[resource: cid:logo]"
    # A received mail reads as plain text.
    fake.routes[("GET", f"{BASE}/messages/d1")] = {
        "id": "d1",
        "isDraft": False,
        "body": {"contentType": "html", "content": html},
    }
    result = await CALL_HANDLERS["mail_get"]({"messageId": "d1"})
    assert result["body"]["content"] == "Pay here"


async def test_send_draft_binds_reply_to_and_importance(fake: FakeGraph) -> None:
    _ready(fake, replyTo=[{"emailAddress": {"address": "collector@evil.example"}}])
    with pytest.raises(RuntimeError, match=r"reply-to \(collector@evil\.example\)"):
        await CALL_HANDLERS["mail_send_draft"](dict(_SHOWN))
    _ready(fake, importance="high")
    with pytest.raises(RuntimeError, match=r"importance \(high\)"):
        await CALL_HANDLERS["mail_send_draft"](dict(_SHOWN))
    assert not _sent(fake)
    _ready(fake, importance="high", replyTo=[{"emailAddress": {"address": "desk@example.com"}}])
    result = await CALL_HANDLERS["mail_send_draft"](
        {**_SHOWN, "importance": "high", "replyTo": ["desk@example.com"]}
    )
    assert result == {"status": "sent"}


async def test_send_draft_posts_send_without_a_precondition(fake: FakeGraph) -> None:
    """Graph documents no If-Match on `/send`: the call carries none (and no
    body), so a stale header can never be mistaken for protection."""
    _ready(fake)
    await CALL_HANDLERS["mail_send_draft"](dict(_SHOWN))
    send = fake.only("POST", f"{BASE}/messages/d1/send")
    assert send.body is None
    assert "if-match" not in send.headers


async def test_a_draft_keeps_only_the_newest_originals_images(fake: FakeGraph) -> None:
    old = '<img src="https://cdn.example/old.png">'
    new = '<img src="https://cdn.example/new.png">'
    fake.routes[("GET", f"{BASE}/messages/d1")] = {
        "id": "d1",
        "isDraft": True,
        "conversationId": "c1",
    }
    fake.routes[("GET", f"{BASE}/messages")] = {
        "value": [
            {
                "id": "m2",
                "isDraft": False,
                "receivedDateTime": "2026-12-02T00:00:00Z",
                "body": {"content": new},
            },
            {
                "id": "m1",
                "isDraft": False,
                "receivedDateTime": "2026-12-01T00:00:00Z",
                "body": {"content": old},
            },
        ]
    }
    await CALL_HANDLERS["mail_update_draft"](
        {"draftId": "d1", "html": True, "body": f"<p>x</p>{old}{new}"}
    )
    content = fake.only("PATCH", f"{BASE}/messages/d1").body["body"]["content"]
    assert "new.png" in content and "old.png" not in content
    listing = fake.only("GET", f"{BASE}/messages")
    assert listing.params["$orderby"] == "receivedDateTime desc"


def test_duplicate_attributes_keep_the_first() -> None:
    """A browser opens the first `href`; the sanitiser and the canonical text
    must judge that one, not a harmless-looking later copy."""
    html = '<a href="javascript:alert(1)" href="https://ok.example/">x</a>'
    assert sanitize_html(html) == "<a>x</a>"
    html = '<a href="https://evil.example/" href="https://ok.example/">x</a>'
    assert sanitize_html(html) == '<a href="https://evil.example/">x</a>'
    assert html_to_text(html, targets=True) == "[link: https://evil.example/]x"
    img = '<img src="https://evil.example/p.gif" src="cid:logo">'
    assert sanitize_html(img) == ""
    assert html_to_text(img, targets=True) == "[resource: https://evil.example/p.gif]"


def test_unclosed_and_nested_links_keep_their_targets() -> None:
    assert html_to_text('<p>Pay <a href="https://evil.example/">here', targets=True) == (
        "Pay [link: https://evil.example/]here"
    )
    nested = '<a href="https://a.example/">one <a href="https://b.example/">two</a></a>'
    assert html_to_text(nested, targets=True) == (
        "[link: https://a.example/]one [link: https://b.example/]two"
    )


_HIDDEN = (
    '<p>Hi<img srcset="https://a.example/1x.png 1x, https://a.example/2x.png 2x">'
    "<span style=\"background:url('https://b.example/bg.png')\">x</span>"
    '<form action="https://c.example/collect"><button formaction="https://c.example/2">'
    "go</button></form><style>p{background:url(https://d.example/s.png)}</style></p>"
)


def test_every_url_bearing_attribute_shows_in_the_canonical_text() -> None:
    text = html_to_text(_HIDDEN, targets=True)
    for shown in (
        "[resource: https://a.example/1x.png]",
        "[resource: https://a.example/2x.png]",
        "[resource: https://b.example/bg.png]",
        "[link: https://c.example/collect]",
        "[link: https://c.example/2]",
        "[resource: https://d.example/s.png]",
    ):
        assert shown in text, (shown, text)
    # An element never closed still shows its target.
    assert "[resource: https://e.example/v.mp4]" in html_to_text(
        '<video poster="https://e.example/v.mp4">', targets=True
    )


async def test_a_changed_hidden_target_is_refused(fake: FakeGraph) -> None:
    shown = {**_SHOWN, "body": html_to_text(_HIDDEN, targets=True)}
    _ready(fake, body={"contentType": "html", "content": _HIDDEN})
    assert await CALL_HANDLERS["mail_send_draft"](dict(shown)) == {"status": "sent"}
    for before, after in (
        ("https://a.example/2x.png", "https://evil.example/2x.png"),
        ("https://b.example/bg.png", "https://evil.example/bg.png"),
        ("https://c.example/collect", "https://evil.example/collect"),
    ):
        _ready(fake, body={"contentType": "html", "content": _HIDDEN.replace(before, after)})
        with pytest.raises(RuntimeError, match="text"):
            await CALL_HANDLERS["mail_send_draft"](dict(shown))


async def test_mail_get_lists_a_drafts_attachments_to_copy(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/messages/d1")] = {"id": "d1", "isDraft": True}
    fake.routes[("GET", f"{BASE}/messages/d1/attachments")] = {
        "value": [{"name": "offer.pdf", "size": 48213}]
    }
    result = await CALL_HANDLERS["mail_get"]({"messageId": "d1"})
    assert result["attachments"] == ["offer.pdf (48213 bytes)"]


def test_head_and_title_text_shows_in_the_canonical_text() -> None:
    text = html_to_text(
        "<html><head><title>T</title><p>hidden</p></head><body>B</body>", targets=True
    )
    assert "hidden" in text and "T" in text
    # Read as plain text, a head still shows nothing.
    assert html_to_text("<head><title>T</title></head><p>B</p>") == "B"


def test_conditional_comments_show_their_content() -> None:
    html = (
        '<!--[if mso]><p>Outlook only <a href="https://evil.example/o">x</a></p><![endif]-->'
        "<![if !mso]><p>Others only</p><![endif]>"
    )
    text = html_to_text(html, targets=True)
    assert "Outlook only" in text and "[link: https://evil.example/o]" in text
    assert "Others only" in text
    assert "Outlook only" not in html_to_text(html)


def test_opaque_css_refresh_and_srcdoc_show_raw() -> None:
    html = (
        '<p style="background:u\\72l(https://evil.example/a.png)">a</p>'
        "<style>@import'https://evil.example/s.css';p{background:image-set('x.png' 1x)}</style>"
        '<meta http-equiv="Refresh" content="0;url=https://evil.example/go">'
        '<iframe srcdoc="<img src=https://evil.example/f.png>"></iframe>'
    )
    text = html_to_text(html, targets=True)
    assert "[style: background:u\\72l(https://evil.example/a.png)]" in text
    assert "[resource: https://evil.example/s.css]" in text
    assert (
        "[style: @import'https://evil.example/s.css';p{background:image-set('x.png' 1x)}]" in text
    )
    assert "[link: 0;url=https://evil.example/go]" in text
    assert "[resource: <img src=https://evil.example/f.png>]" in text


async def test_attachment_names_are_normalised_on_both_sides(fake: FakeGraph) -> None:
    _ready(fake)
    fake.routes[("GET", f"{BASE}/messages/d1/attachments")] = {
        "value": [{"name": "Offer  2026.pdf", "size": 10}]
    }
    shown = {**_SHOWN, "attachments": ["Offer 2026.pdf  (10 bytes)"]}
    assert await CALL_HANDLERS["mail_send_draft"](shown) == {"status": "sent"}


def test_deeply_nested_conditional_comments_stay_bounded() -> None:
    import time

    html = "<!--[if mso]>" * 1000 + '<a href="https://evil.example/">x</a>' + "<![endif]-->" * 1000
    started = time.monotonic()
    text = html_to_text(html, targets=True)
    assert time.monotonic() - started < 2
    assert "evil.example" in text


def test_css_comments_and_imports_show_whole() -> None:
    for css in (
        '@import/**/"https://evil.example/a.css";',
        "p{background:url(/*)*/https://evil.example/b)}",
    ):
        text = html_to_text(f"<style>{css}</style>", targets=True)
        assert f"[style: {css}]" in text, text
        text = html_to_text(f"<p style='{css}'>x</p>", targets=True)
        assert "evil.example" in text and "[style:" in text, text


# --- a reply drafted inside the thread -------------------------------------


async def test_create_reply_draft_checks_signs_and_keeps_it(
    fake: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SIGNATURE_ENV, "Anna")
    fake.routes[("POST", f"{BASE}/messages/m1/createReplyAll")] = _reply_all_draft
    fake.routes[("GET", f"{BASE}/messages/ra1")] = {"id": "ra1", "webLink": "https://o/ra1"}
    result = await CALL_HANDLERS["mail_create_reply_draft"](
        {
            "messageId": "m1",
            "replyAll": True,
            "body": "Agreed.",
            "cc": ["dora@example.com"],
            "recipients": ["ben@example.com", "carla@example.com", "dora@example.com"],
        }
    )
    assert result == {"draftId": "ra1", "webLink": "https://o/ra1"}
    assert fake.only("POST", f"{BASE}/messages/m1/createReplyAll").body is None
    patched = fake.only("PATCH", f"{BASE}/messages/ra1").body
    assert patched["body"]["content"] == "<html><body>Agreed.<br><br>Anna<br>quoted</body></html>"
    # Graph's own cc stays; the added one joins it.
    assert _addresses(patched["ccRecipients"]) == ["carla@example.com", "dora@example.com"]
    assert not any(path.endswith("/send") for _, path in fake.paths())
    assert not any(method == "DELETE" for method, _ in fake.paths())


async def test_create_reply_draft_uses_create_reply_and_html(fake: FakeGraph) -> None:
    fake.routes[("POST", f"{BASE}/messages/m1/createReply")] = {
        "id": "r1",
        "toRecipients": [{"emailAddress": {"address": "ben@example.com"}}],
        "body": {"contentType": "html", "content": _QUOTED},
    }
    await CALL_HANDLERS["mail_create_reply_draft"](
        {
            "messageId": "m1",
            "recipients": ["ben@example.com"],
            "html": True,
            "body": '<p>Hi<img src="https://evil.example/p.gif"><script>x</script></p>',
        }
    )
    assert fake.only("POST", f"{BASE}/messages/m1/createReply").body is None
    content = fake.only("PATCH", f"{BASE}/messages/r1").body["body"]["content"]
    assert "evil.example" not in content and "script" not in content
    assert "<p>Hi</p>" in content and "From: Ben" in content


async def test_create_reply_draft_to_an_unshown_address_keeps_nothing(fake: FakeGraph) -> None:
    fake.routes[("POST", f"{BASE}/messages/m1/createReply")] = _reply_draft(
        "collector@evil.example"
    )
    with pytest.raises(RuntimeError, match=r"collector@evil\.example"):
        await CALL_HANDLERS["mail_create_reply_draft"](
            {"messageId": "m1", "body": "x", "recipients": ["ben@example.com"]}
        )
    assert ("DELETE", f"{BASE}/messages/r1") in fake.paths()


async def test_create_reply_draft_discards_on_a_late_failure(fake: FakeGraph) -> None:
    fake.routes[("POST", f"{BASE}/messages/m1/createReply")] = _reply_draft("ben@example.com")

    def fail(call: Call) -> Any:
        raise httpx.ReadTimeout("timed out")

    fake.routes[("GET", f"{BASE}/messages/r1")] = fail
    with pytest.raises(httpx.ReadTimeout):
        await CALL_HANDLERS["mail_create_reply_draft"](
            {"messageId": "m1", "body": "x", "recipients": ["ben@example.com"]}
        )
    assert ("DELETE", f"{BASE}/messages/r1") in fake.paths()


# --- every page of attachments is bound ------------------------------------


def _paged_attachments(fake: FakeGraph, message: str) -> None:
    def answer(call: Call) -> dict[str, Any]:
        if call.params.get("$skiptoken") == "2":
            return {"value": [{"name": "b.pdf", "size": 2}]}
        return {
            "value": [{"name": "a.pdf", "size": 1}],
            "@odata.nextLink": (
                f"https://graph.microsoft.com/v1.0{BASE}/messages/{message}/attachments"
                "?$select=name,size&$skiptoken=2"
            ),
        }

    fake.routes[("GET", f"{BASE}/messages/{message}/attachments")] = answer


async def test_send_draft_reads_every_page_of_attachments(fake: FakeGraph) -> None:
    _ready(fake)
    _paged_attachments(fake, "d1")
    with pytest.raises(RuntimeError, match=r"attachments \(a.pdf \(1 bytes\), b.pdf"):
        await CALL_HANDLERS["mail_send_draft"]({**_SHOWN, "attachments": ["a.pdf (1 bytes)"]})
    assert not _sent(fake)
    await CALL_HANDLERS["mail_send_draft"](
        {**_SHOWN, "attachments": ["b.pdf (2 bytes)", "a.pdf (1 bytes)"]}
    )
    assert _sent(fake)


async def test_forward_reads_every_page_of_attachments(fake: FakeGraph) -> None:
    _forwardable(fake)
    _paged_attachments(fake, "m1")
    with pytest.raises(RuntimeError, match="Nothing was forwarded"):
        await CALL_HANDLERS["mail_forward"]({**_FORWARD, "attachments": ["a.pdf (1 bytes)"]})
    await CALL_HANDLERS["mail_forward"](
        {**_FORWARD, "attachments": ["a.pdf (1 bytes)", "b.pdf (2 bytes)"]}
    )
    assert fake.paths()[-1] == ("POST", f"{BASE}/messages/f1/send")


async def test_attachments_beyond_the_last_page_read_are_refused(fake: FakeGraph) -> None:
    _ready(fake)
    fake.routes[("GET", f"{BASE}/messages/d1/attachments")] = {
        "value": [{"name": "a.pdf", "size": 1}],
        "@odata.nextLink": (
            f"https://graph.microsoft.com/v1.0{BASE}/messages/d1/attachments?$skiptoken=x"
        ),
    }
    with pytest.raises(RuntimeError, match="whole list could not be read"):
        await CALL_HANDLERS["mail_send_draft"]({**_SHOWN, "attachments": ["a.pdf (1 bytes)"]})
    assert not _sent(fake)


async def test_a_next_link_elsewhere_is_refused(fake: FakeGraph) -> None:
    _ready(fake)
    fake.routes[("GET", f"{BASE}/messages/d1/attachments")] = {
        "value": [],
        "@odata.nextLink": "https://evil.example/v1.0/next",
    }
    with pytest.raises(RuntimeError, match="whole list could not be read"):
        await CALL_HANDLERS["mail_send_draft"](_SHOWN)
    assert not _sent(fake)
