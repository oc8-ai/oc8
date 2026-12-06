from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    names = {"connector", "mcp_bridge"}
    prefixes = ("connector.", "mcp_bridge.")
    for stale in [n for n in sys.modules if n in names or n.startswith(prefixes)]:
        del sys.modules[stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))
from mcp_bridge import graph  # noqa: E402
from mcp_bridge._user import DEFAULT_USER_ENV, user_base  # noqa: E402
from mcp_bridge.tools import mail  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()


@pytest.fixture
def personal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OC8_OAUTH_GRANT", "authorization_code")
    monkeypatch.setenv("OC8_OAUTH_ACCOUNT", "Anna@Contoso.com")
    monkeypatch.setenv(DEFAULT_USER_ENV, "info@contoso.com")  # an org default never applies here


def test_a_personal_token_works_on_me(personal: None) -> None:
    assert user_base({}) == "/me"
    assert user_base({"userId": "anna@contoso.com"}) == "/me"  # her own id is still her own mailbox


def test_a_personal_token_refuses_another_mailbox(personal: None) -> None:
    with pytest.raises(RuntimeError, match=r"Anna@Contoso\.com only"):
        user_base({"userId": "shared@contoso.com"})


def test_an_app_token_keeps_naming_the_mailbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OC8_OAUTH_GRANT", raising=False)
    monkeypatch.setenv(DEFAULT_USER_ENV, "info@contoso.com")
    assert user_base({}) == "/users/info@contoso.com"
    assert user_base({"userId": "x@contoso.com"}) == "/users/x@contoso.com"


@pytest.mark.asyncio
async def test_mail_search_reads_the_persons_own_mailbox(
    personal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    async def fake_get(path: str, params: dict[str, str] | None = None) -> dict[str, object]:
        seen["path"] = path
        return {"value": []}

    monkeypatch.setattr(graph, "get", fake_get)
    await mail.mail_search({"query": "invoice"})
    assert seen["path"] == "/me/messages"


@pytest.mark.asyncio
async def test_mail_search_cannot_reach_another_mailbox(
    personal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_get(path: str, params: dict[str, str] | None = None) -> dict[str, object]:
        raise AssertionError(f"must not call Graph: {path}")

    monkeypatch.setattr(graph, "get", fake_get)
    with pytest.raises(RuntimeError):
        await mail.mail_search({"query": "x", "userId": "boss@contoso.com"})


@pytest.mark.asyncio
async def test_every_mail_tool_works_on_me_for_a_personal_token(
    personal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newer mail tools too: each addresses the person's own mailbox."""
    seen: list[str] = []

    async def record(path: str, *a: object, **k: object) -> dict[str, Any]:
        if path == "/$batch":
            # The batch endpoint itself has no mailbox; each request in it does.
            assert isinstance(a[0], dict)
            requests = a[0]["requests"]
            seen.extend(r["url"] for r in requests)
            return {
                "responses": [
                    {"id": r["id"], "status": 200, "body": {"id": _well_known(r["url"])}}
                    for r in requests
                ]
            }
        seen.append(path)
        return {
            "value": [],
            "@odata.type": "#microsoft.graph.fileAttachment",
            "id": "d1",
            # A draft, except the source of a reply or forward.
            "isDraft": (k.get("params") or {}).get("$select") != "isDraft,subject",
            "conversationId": "c1",
            "subject": "s",
            "body": {"contentType": "text", "content": "b"},
            "parentFolderId": "wk-msgfolderroot",
        }

    for verb in ("get", "post", "patch", "delete"):
        monkeypatch.setattr(graph, verb, record)
    args = {
        "query": "q",
        "messageId": "m1",
        "draftId": "d1",
        "subject": "s",
        "body": "b",
        "to": ["a@example.com"],
        "recipients": [],
        "destinationFolderId": "folder1",
        "attachmentId": "a1",
        "status": "flagged",
        "categories": ["Red"],
        "attachments": [],
        "messageIds": ["m1", "m2"],
        "mode": "add",
        "displayName": "Newsletter",
        "conditions": {"senderContains": ["news@"]},
        "actions": {"markAsRead": True},
        "ruleId": "r1",
    }
    for name, handler in mail.CALL_HANDLERS.items():
        seen.clear()
        await handler(dict(args))
        assert seen and all(p.startswith("/me/") for p in seen), (name, seen)


def _well_known(url: str) -> str:
    """A well-known folder's id, as the move's folder check resolves it; any
    other request's own URL."""
    if "/mailFolders/" not in url:
        return url
    return "wk-" + url.split("/mailFolders/", 1)[1].split("?", 1)[0]
