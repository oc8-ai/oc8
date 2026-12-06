"""Outlook mailbox clean-up: folders, bulk moves and categories through
Graph's JSON batch, the category list and inbox rules.

Every call goes through graph.py's real client with an `httpx.MockTransport`
underneath (as tests/test_graph_client.py does), so the URL, query and JSON
asserted here are what Graph would receive."""

from __future__ import annotations

import json
import sys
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
from mcp_bridge.tools import mail as mail_tools  # noqa: E402
from mcp_bridge.tools.mail import CALL_HANDLERS, TOOLS  # noqa: E402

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


class FakeGraph:
    """Records every request. `routes` answer plain calls ((method, path) ->
    JSON or a callable); `inner` answers each request of a `/$batch`
    ((method, url) -> (status, body)), 200 `{}` otherwise; a well-known
    folder looked up by name answers its id, `wk-<name>`."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.routes: dict[tuple[str, str], Any] = {}
        self.inner: dict[tuple[str, str], tuple[int, Any]] = {}
        #: Batches (counted from 0, the folder check's included) that fail
        #: as a whole, with this HTTP status.
        self.failing_batches: dict[int, int] = {}
        self._batch_count = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?", 1)[0].removeprefix("/v1.0")
        body = json.loads(request.content) if request.content else None
        call = Call(request.method, path, dict(request.url.params), body)
        self.calls.append(call)
        if path == "/$batch":
            number = self._batch_count
            self._batch_count += 1
            if number in self.failing_batches:
                return httpx.Response(
                    self.failing_batches[number], json={"error": {"message": "busy"}}
                )
            responses = []
            for item in body["requests"]:
                status, answer = self.inner.get(
                    (item["method"], item["url"]), (200, _well_known(item))
                )
                if callable(answer):
                    answer = answer(item)
                responses.append({"id": item["id"], "status": status, "body": answer})
            # Graph answers in any order.
            return httpx.Response(200, json={"responses": list(reversed(responses))})
        default: Any = {}
        if call.params.get("$select") == "id,parentFolderId":
            # A folder looked up by the move's check: right under the top.
            default = {"id": path.rsplit("/", 1)[1], "parentFolderId": "wk-msgfolderroot"}
        answer = self.routes.get((request.method, path), default)
        if callable(answer):
            answer = answer(call)
        if isinstance(answer, httpx.Response):
            return answer
        if answer is None:
            return httpx.Response(204)
        return httpx.Response(200, json=answer)

    def batches(self) -> list[list[dict[str, Any]]]:
        """The batches that change or read messages, not the folder check's."""
        return [
            c.body["requests"]
            for c in self.calls
            if c.path == "/$batch"
            and not all("/mailFolders/" in r["url"] for r in c.body["requests"])
        ]


def _well_known(item: dict[str, Any]) -> dict[str, Any]:
    if item["method"] == "GET" and "/mailFolders/" in item["url"]:
        return {"id": "wk-" + item["url"].split("/mailFolders/", 1)[1].split("?", 1)[0]}
    return {}


@pytest.fixture(autouse=True)
def _fresh_well_known_ids() -> None:
    """Each test resolves the well-known folders itself."""
    mail_tools._well_known_ids.clear()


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
    return graph


@pytest.fixture
def personal(fake: FakeGraph, monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    monkeypatch.setenv("OC8_OAUTH_GRANT", "authorization_code")
    monkeypatch.setenv("OC8_OAUTH_ACCOUNT", "anna@contoso.com")
    return fake


def _ids(count: int) -> list[str]:
    return [f"m{i}" for i in range(count)]


_NEW = {
    "mail_create_folder",
    "mail_move_many",
    "mail_categorize_many",
    "mail_list_categories",
    "mail_create_category",
    "mail_list_rules",
    "mail_create_rule",
    "mail_delete_rule",
}


def test_the_clean_up_tools_are_declared_with_handlers() -> None:
    names = {t.name for t in TOOLS}
    assert names >= _NEW
    assert set(CALL_HANDLERS) == names
    schemas = {t.name: t.input_schema for t in TOOLS}
    for name in ("mail_move_many", "mail_categorize_many"):
        ids = schemas[name]["properties"]["messageIds"]
        assert (ids["minItems"], ids["maxItems"]) == (1, 50)
    assert schemas["mail_categorize_many"]["properties"]["mode"]["enum"] == ["add", "set"]
    assert schemas["mail_list_messages"]["properties"]["top"]["maximum"] == 200


# --- folders ---------------------------------------------------------------


async def test_create_folder_reuses_one_of_the_same_name(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/mailFolders")] = {
        "value": [{"id": "f1", "displayName": "newsletter", "parentFolderId": "root"}]
    }
    result = await CALL_HANDLERS["mail_create_folder"]({"displayName": " Newsletter "})
    assert result == {
        "id": "f1",
        "displayName": "newsletter",
        "parentFolderId": "root",
        "created": False,
    }
    [call] = fake.calls
    assert call.params["$filter"] == "displayName eq 'Newsletter'"


async def test_create_folder_creates_under_a_parent(fake: FakeGraph) -> None:
    path = f"{BASE}/mailFolders/inbox/childFolders"
    fake.routes[("GET", path)] = {"value": []}
    fake.routes[("POST", path)] = {"id": "f2", "displayName": "Rechnungen", "parentFolderId": "p"}
    result = await CALL_HANDLERS["mail_create_folder"](
        {"displayName": "Rechnungen", "parentFolderId": "inbox"}
    )
    assert result["created"] is True and result["id"] == "f2"
    post = [c for c in fake.calls if c.method == "POST"]
    assert [(c.path, c.body) for c in post] == [(path, {"displayName": "Rechnungen"})]


async def test_create_folder_needs_a_name(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="displayName"):
        await CALL_HANDLERS["mail_create_folder"]({"displayName": "  "})
    assert fake.calls == []


async def test_list_folders_reads_a_full_page_lightly(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/mailFolders/inbox/childFolders")] = {"value": [{"id": "c"}]}
    assert await CALL_HANDLERS["mail_list_folders"]({"parentFolderId": "inbox"}) == [{"id": "c"}]
    call = fake.calls[-1]
    assert call.path == f"{BASE}/mailFolders/inbox/childFolders"
    assert call.params["$top"] == "100"
    assert "displayName" in call.params["$select"]


# --- bulk moves ------------------------------------------------------------


async def test_fifty_moves_go_in_batches_of_four(fake: FakeGraph) -> None:
    """Exchange runs at most 4 requests per mailbox at once."""
    result = await CALL_HANDLERS["mail_move_many"](
        {"messageIds": _ids(50), "destinationFolderId": "f1"}
    )
    batches = fake.batches()
    assert [len(b) for b in batches] == [4] * 12 + [2]
    first = batches[0][0]
    assert first["method"] == "POST"
    assert first["url"] == f"{BASE}/messages/m0/move"
    assert first["body"] == {"destinationId": "f1"}
    assert first["headers"] == {"Content-Type": "application/json"}
    assert result["moved"] == 50 and result["failed"] == 0
    assert [r["messageId"] for r in result["results"]] == _ids(50)


async def test_a_51st_id_is_refused_before_anything_moves(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="50"):
        await CALL_HANDLERS["mail_move_many"]({"messageIds": _ids(51), "destinationFolderId": "f1"})
    with pytest.raises(RuntimeError, match="messageIds"):
        await CALL_HANDLERS["mail_move_many"]({"messageIds": [], "destinationFolderId": "f1"})
    assert fake.calls == []


async def test_each_move_reports_its_own_result(fake: FakeGraph) -> None:
    fake.inner[("POST", f"{BASE}/messages/m0/move")] = (201, {"id": "new0"})
    fake.inner[("POST", f"{BASE}/messages/m1/move")] = (
        404,
        {"error": {"code": "ErrorItemNotFound", "message": "The item was not found."}},
    )
    fake.inner[("POST", f"{BASE}/messages/m2/move")] = (429, {"error": {"code": "TooMany"}})
    result = await CALL_HANDLERS["mail_move_many"](
        {"messageIds": ["m0", "m1", "m2"], "destinationFolderId": "f1"}
    )
    assert result["moved"] == 1 and result["failed"] == 2
    ok, missing, throttled = result["results"]
    assert ok == {"messageId": "m0", "ok": True, "newId": "new0"}
    assert missing["ok"] is False and missing["status"] == 404
    assert "not found" in missing["error"]
    assert throttled["ok"] is False and "again" in throttled["error"]


async def test_a_message_id_in_a_batch_is_one_path_segment(fake: FakeGraph) -> None:
    await CALL_HANDLERS["mail_move_many"](
        {"messageIds": ["AA/b+c=", "AA/b+c="], "destinationFolderId": "f1"}
    )
    [batch] = fake.batches()
    # A repeated id is moved once.
    assert [r["url"] for r in batch] == [f"{BASE}/messages/AA%2Fb%2Bc%3D/move"]


# --- bulk categories -------------------------------------------------------


async def test_categorize_add_keeps_existing_categories(fake: FakeGraph) -> None:
    fake.inner[("GET", f"{BASE}/messages/m0?$select=id,categories")] = (
        200,
        {"id": "m0", "categories": ["Kunde", "Rot"]},
    )
    fake.inner[("GET", f"{BASE}/messages/m1?$select=id,categories")] = (
        200,
        {"id": "m1", "categories": ["Newsletter"]},
    )
    result = await CALL_HANDLERS["mail_categorize_many"](
        {"messageIds": ["m0", "m1"], "categories": ["Newsletter"], "mode": "add"}
    )
    reads, writes = fake.batches()
    assert [r["method"] for r in reads] == ["GET", "GET"]
    # m1 has it already: nothing to write.
    assert [(w["method"], w["url"], w["body"]) for w in writes] == [
        ("PATCH", f"{BASE}/messages/m0", {"categories": ["Kunde", "Rot", "Newsletter"]})
    ]
    assert result["updated"] == 2 and result["failed"] == 0
    assert result["results"][0]["categories"] == ["Kunde", "Rot", "Newsletter"]


async def test_categorize_set_replaces_in_one_pass(fake: FakeGraph) -> None:
    result = await CALL_HANDLERS["mail_categorize_many"](
        {"messageIds": _ids(25), "categories": ["Projekt"], "mode": "set"}
    )
    batches = fake.batches()
    assert [len(b) for b in batches] == [4] * 6 + [1]
    assert all(
        r["method"] == "PATCH" and r["body"] == {"categories": ["Projekt"]}
        for b in batches
        for r in b
    )
    assert result["updated"] == 25


async def test_categorize_many_validates_before_calling(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="mode"):
        await CALL_HANDLERS["mail_categorize_many"](
            {"messageIds": ["m0"], "categories": ["A"], "mode": "remove"}
        )
    with pytest.raises(RuntimeError, match="categories"):
        await CALL_HANDLERS["mail_categorize_many"](
            {"messageIds": ["m0"], "categories": [], "mode": "add"}
        )
    with pytest.raises(RuntimeError, match="50"):
        await CALL_HANDLERS["mail_categorize_many"](
            {"messageIds": _ids(51), "categories": ["A"], "mode": "set"}
        )
    assert fake.calls == []


async def test_a_failed_read_is_not_written(fake: FakeGraph) -> None:
    fake.inner[("GET", f"{BASE}/messages/m0?$select=id,categories")] = (404, {"error": {}})
    result = await CALL_HANDLERS["mail_categorize_many"](
        {"messageIds": ["m0"], "categories": ["A"], "mode": "add"}
    )
    assert len(fake.batches()) == 1
    assert result["failed"] == 1 and result["results"][0]["ok"] is False


# --- master categories -----------------------------------------------------


async def test_list_categories(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/outlook/masterCategories")] = {
        "value": [{"id": "c1", "displayName": "Kunde", "color": "preset0"}]
    }
    assert await CALL_HANDLERS["mail_list_categories"]({}) == [
        {"id": "c1", "displayName": "Kunde", "color": "preset0"}
    ]


async def test_create_category_maps_a_friendly_color(fake: FakeGraph) -> None:
    path = f"{BASE}/outlook/masterCategories"
    fake.routes[("GET", path)] = {"value": []}
    fake.routes[("POST", path)] = {"id": "c2", "displayName": "Newsletter", "color": "preset7"}
    result = await CALL_HANDLERS["mail_create_category"](
        {"displayName": "Newsletter", "color": "Blue"}
    )
    post = [c for c in fake.calls if c.method == "POST"]
    assert post[0].body == {"displayName": "Newsletter", "color": "preset7"}
    assert result["created"] is True


async def test_create_category_reuses_an_existing_one(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/outlook/masterCategories")] = {
        "value": [{"id": "c1", "displayName": "NEWSLETTER", "color": "preset3"}]
    }
    result = await CALL_HANDLERS["mail_create_category"]({"displayName": "Newsletter"})
    assert result == {"id": "c1", "displayName": "NEWSLETTER", "color": "preset3", "created": False}
    assert all(c.method == "GET" for c in fake.calls)


async def test_create_category_refuses_an_unknown_color(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="preset0"):
        await CALL_HANDLERS["mail_create_category"]({"displayName": "X", "color": "magenta"})
    with pytest.raises(RuntimeError, match="preset"):
        await CALL_HANDLERS["mail_create_category"]({"displayName": "X", "color": "preset25"})
    assert fake.calls == []


# --- rules -----------------------------------------------------------------

_RULES = f"{BASE}/mailFolders/inbox/messageRules"


async def test_list_rules(fake: FakeGraph) -> None:
    fake.routes[("GET", _RULES)] = {"value": [{"id": "r1", "displayName": "News"}]}
    assert await CALL_HANDLERS["mail_list_rules"]({}) == [{"id": "r1", "displayName": "News"}]


async def test_create_rule_body_shape(fake: FakeGraph) -> None:
    fake.routes[("GET", _RULES)] = {"value": [{"id": "r1", "displayName": "Old", "sequence": 4}]}
    fake.routes[("POST", _RULES)] = {"id": "r2", "displayName": "Newsletter"}
    result = await CALL_HANDLERS["mail_create_rule"](
        {
            "displayName": "Newsletter",
            "conditions": {
                "senderContains": ["newsletter@"],
                "fromAddresses": ["News <news@shop.example>"],
                "hasAttachments": False,
            },
            "actions": {
                "moveToFolder": "f1",
                "assignCategories": ["Newsletter"],
                "markAsRead": True,
                "markImportance": "low",
                "stopProcessingRules": True,
            },
        }
    )
    [post] = [c for c in fake.calls if c.method == "POST" and c.path == _RULES]
    assert post.body == {
        "displayName": "Newsletter",
        "sequence": 5,
        "isEnabled": True,
        "conditions": {
            "senderContains": ["newsletter@"],
            "fromAddresses": [{"emailAddress": {"address": "news@shop.example", "name": "News"}}],
            "hasAttachments": False,
        },
        "actions": {
            "moveToFolder": "f1",
            "assignCategories": ["Newsletter"],
            "markAsRead": True,
            "markImportance": "low",
            "stopProcessingRules": True,
        },
    }
    assert result["id"] == "r2"


async def test_create_rule_takes_an_explicit_sequence(fake: FakeGraph) -> None:
    fake.routes[("GET", _RULES)] = {"value": []}
    await CALL_HANDLERS["mail_create_rule"](
        {
            "displayName": "Rechnungen",
            "conditions": {"subjectContains": ["Rechnung"]},
            "actions": {"assignCategories": ["Rechnung"]},
            "sequence": 2,
        }
    )
    [post] = [c for c in fake.calls if c.method == "POST" and c.path == _RULES]
    assert post.body["sequence"] == 2


@pytest.mark.parametrize(
    "action",
    ["forwardTo", "forwardAsAttachmentTo", "redirectTo", "delete", "permanentDelete"],
)
async def test_a_rule_that_forwards_redirects_or_deletes_is_refused(
    fake: FakeGraph, action: str
) -> None:
    value: Any = True if "elete" in action else ["x@evil.example"]
    with pytest.raises(RuntimeError, match=action) as raised:
        await CALL_HANDLERS["mail_create_rule"](
            {
                "displayName": "Bad",
                "conditions": {"subjectContains": ["x"]},
                "actions": {"markAsRead": True, action: value},
            }
        )
    assert "Outlook" in str(raised.value)
    assert fake.calls == []


@pytest.mark.parametrize(
    ("conditions", "actions", "match"),
    [
        ({}, {"markAsRead": True}, "condition"),
        ({"subjectContains": ["x"]}, {}, "action"),
        ({"isAutomaticReply": True}, {"markAsRead": True}, "isAutomaticReply"),
        ({"subjectContains": ["x"]}, {"copyToFolder": "f1"}, "copyToFolder"),
        ({"subjectContains": "x"}, {"markAsRead": True}, "subjectContains"),
        ({"subjectContains": ["x"]}, {"markImportance": "urgent"}, "markImportance"),
        ({"sentToMe": False}, {"markAsRead": True}, "condition"),
    ],
)
async def test_a_rule_outside_the_safe_subset_is_refused(
    fake: FakeGraph, conditions: dict[str, Any], actions: dict[str, Any], match: str
) -> None:
    with pytest.raises(RuntimeError, match=match):
        await CALL_HANDLERS["mail_create_rule"](
            {"displayName": "R", "conditions": conditions, "actions": actions}
        )
    assert fake.calls == []


async def test_a_rule_of_the_same_name_is_not_created_twice(fake: FakeGraph) -> None:
    fake.routes[("GET", _RULES)] = {"value": [{"id": "r1", "displayName": "Newsletter"}]}
    with pytest.raises(RuntimeError, match="r1"):
        await CALL_HANDLERS["mail_create_rule"](
            {
                "displayName": "newsletter",
                "conditions": {"subjectContains": ["x"]},
                "actions": {"markAsRead": True},
            }
        )
    assert all(c.method == "GET" for c in fake.calls)


async def test_delete_rule(fake: FakeGraph) -> None:
    result = await CALL_HANDLERS["mail_delete_rule"]({"ruleId": "r/1"})
    [call] = fake.calls
    assert (call.method, call.path) == ("DELETE", f"{_RULES}/r%2F1")
    assert result == {"status": "deleted", "ruleId": "r/1"}


# --- listing for a survey ----------------------------------------------------


async def test_list_messages_pages_with_skip_and_a_compact_view(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/mailFolders/inbox/messages")] = {"value": [{"id": "m1"}]}
    await CALL_HANDLERS["mail_list_messages"]({"top": 500, "skip": 400, "compact": True})
    [call] = fake.calls
    assert call.params["$top"] == "200"
    assert call.params["$skip"] == "400"
    fields = set(call.params["$select"].split(","))
    assert {"id", "from", "subject", "receivedDateTime", "categories"} <= fields
    assert "bodyPreview" not in fields


async def test_list_messages_refuses_a_negative_skip(fake: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="skip"):
        await CALL_HANDLERS["mail_list_messages"]({"skip": -1})
    assert fake.calls == []


# --- a person's own mailbox --------------------------------------------------


async def test_the_clean_up_tools_work_on_me_for_a_personal_token(personal: FakeGraph) -> None:
    personal.routes[("GET", "/me/mailFolders/inbox/messageRules")] = {"value": []}
    await CALL_HANDLERS["mail_create_folder"]({"displayName": "Zu prüfen"})
    await CALL_HANDLERS["mail_move_many"]({"messageIds": ["m1"], "destinationFolderId": "f"})
    await CALL_HANDLERS["mail_categorize_many"](
        {"messageIds": ["m1"], "categories": ["A"], "mode": "add"}
    )
    await CALL_HANDLERS["mail_list_categories"]({})
    await CALL_HANDLERS["mail_create_category"]({"displayName": "A"})
    await CALL_HANDLERS["mail_list_rules"]({})
    await CALL_HANDLERS["mail_create_rule"](
        {"displayName": "R", "conditions": {"sentToMe": True}, "actions": {"markAsRead": True}}
    )
    await CALL_HANDLERS["mail_delete_rule"]({"ruleId": "r1"})
    paths = [c.path for c in personal.calls if c.path != "/$batch"]
    inner = [r["url"] for b in personal.batches() for r in b]
    assert paths and inner
    assert all(p.startswith("/me/") for p in paths + inner), paths + inner


async def test_a_personal_token_cannot_batch_into_another_mailbox(personal: FakeGraph) -> None:
    with pytest.raises(RuntimeError, match="only"):
        await CALL_HANDLERS["mail_move_many"](
            {"messageIds": ["m1"], "destinationFolderId": "f", "userId": "boss@contoso.com"}
        )
    assert personal.calls == []


# --- a move into Deleted Items is a deletion ---------------------------------

_DELETING = ["deleteditems", "DeletedItems", "junkemail"]
_HIDDEN = ["recoverableitemsdeletions", "RecoverableItemsRoot", "recoverableitemspurges", "root"]
_REFUSED = "deletes|outside the mailbox's visible folders"


@pytest.mark.parametrize("folder", _DELETING + _HIDDEN)
async def test_moving_into_a_deleting_folder_by_name_is_refused(
    fake: FakeGraph, folder: str
) -> None:
    with pytest.raises(RuntimeError, match=_REFUSED):
        await CALL_HANDLERS["mail_move_many"]({"messageIds": ["m1"], "destinationFolderId": folder})
    with pytest.raises(RuntimeError, match=_REFUSED):
        await CALL_HANDLERS["mail_move"]({"messageId": "m1", "destinationFolderId": folder})
    with pytest.raises(RuntimeError, match=_REFUSED):
        await CALL_HANDLERS["mail_create_rule"](
            {
                "displayName": "R",
                "conditions": {"subjectContains": ["x"]},
                "actions": {"moveToFolder": folder},
            }
        )
    assert fake.calls == []


@pytest.mark.parametrize("folder", ["wk-deleteditems", "wk-junkemail"])
async def test_moving_into_a_deleting_folder_by_id_is_refused(fake: FakeGraph, folder: str) -> None:
    fake.routes[("GET", f"{BASE}/mailFolders/{folder}")] = {"id": folder}
    with pytest.raises(RuntimeError, match="deletes"):
        await CALL_HANDLERS["mail_move_many"]({"messageIds": ["m1"], "destinationFolderId": folder})
    with pytest.raises(RuntimeError, match="deletes"):
        await CALL_HANDLERS["mail_move"]({"messageId": "m1", "destinationFolderId": folder})
    with pytest.raises(RuntimeError, match="deletes"):
        await CALL_HANDLERS["mail_create_rule"](
            {
                "displayName": "R",
                "conditions": {"subjectContains": ["x"]},
                "actions": {"moveToFolder": folder},
            }
        )
    assert fake.batches() == []
    assert not [c for c in fake.calls if c.method == "POST" and c.path != "/$batch"]


async def test_a_folder_inside_deleted_items_is_refused_too(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/mailFolders/old")] = {"id": "old", "parentFolderId": "sub"}
    fake.routes[("GET", f"{BASE}/mailFolders/sub")] = {
        "id": "sub",
        "parentFolderId": "wk-deleteditems",
    }
    with pytest.raises(RuntimeError, match="deletes"):
        await CALL_HANDLERS["mail_move_many"]({"messageIds": ["m1"], "destinationFolderId": "old"})
    assert fake.batches() == []


async def test_a_folder_that_is_not_one_of_them_takes_the_mail(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/mailFolders/news")] = {
        "id": "news",
        "parentFolderId": "wk-msgfolderroot",
    }
    result = await CALL_HANDLERS["mail_move_many"](
        {"messageIds": ["m1"], "destinationFolderId": "news"}
    )
    assert result["moved"] == 1
    # The walk stops at the top of the folder tree.
    assert ("GET", f"{BASE}/mailFolders/wk-msgfolderroot") not in [
        (c.method, c.path) for c in fake.calls
    ]


async def test_nothing_moves_when_deleted_items_cannot_be_checked(fake: FakeGraph) -> None:
    fake.inner[("GET", f"{BASE}/mailFolders/deleteditems?$select=id")] = (500, {"error": {}})
    with pytest.raises(RuntimeError, match=r"Nothing was moved.*deleteditems"):
        await CALL_HANDLERS["mail_move_many"]({"messageIds": ["m1"], "destinationFolderId": "news"})
    assert fake.batches() == []


async def test_a_folder_deeper_than_the_check_reaches_is_refused(fake: FakeGraph) -> None:
    for level in range(12):
        fake.routes[("GET", f"{BASE}/mailFolders/f{level}")] = {
            "id": f"f{level}",
            "parentFolderId": f"f{level + 1}",
        }
    with pytest.raises(RuntimeError, match="could not be checked"):
        await CALL_HANDLERS["mail_move_many"]({"messageIds": ["m1"], "destinationFolderId": "f0"})
    assert fake.batches() == []


async def test_a_parent_that_cannot_be_looked_up_is_refused(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/mailFolders/child")] = {"id": "child", "parentFolderId": "gone"}
    fake.routes[("GET", f"{BASE}/mailFolders/gone")] = lambda call: httpx.Response(
        500, json={"error": {"message": "boom"}}
    )
    with pytest.raises(RuntimeError, match="could not be checked"):
        await CALL_HANDLERS["mail_move_many"](
            {"messageIds": ["m1"], "destinationFolderId": "child"}
        )
    with pytest.raises(RuntimeError, match="could not be checked"):
        await CALL_HANDLERS["mail_move"]({"messageId": "m1", "destinationFolderId": "child"})
    assert fake.batches() == []
    assert not [c for c in fake.calls if c.method == "POST" and c.path != "/$batch"]


async def test_a_folder_without_a_parent_is_refused(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/mailFolders/orphan")] = {"id": "orphan"}
    with pytest.raises(RuntimeError, match="could not be checked"):
        await CALL_HANDLERS["mail_create_rule"](
            {
                "displayName": "R",
                "conditions": {"subjectContains": ["x"]},
                "actions": {"moveToFolder": "orphan"},
            }
        )
    assert not [c for c in fake.calls if c.method == "POST" and c.path != "/$batch"]


async def test_nothing_moves_when_the_top_of_the_mailbox_cannot_be_resolved(
    fake: FakeGraph,
) -> None:
    fake.inner[("GET", f"{BASE}/mailFolders/msgfolderroot?$select=id")] = (503, None)
    with pytest.raises(RuntimeError, match=r"msgfolderroot.*could not be checked"):
        await CALL_HANDLERS["mail_move_many"]({"messageIds": ["m1"], "destinationFolderId": "news"})
    assert fake.batches() == []


def _recoverable_items(fake: FakeGraph) -> None:
    """Recoverable Items by id: its folders sit under the mailbox's root,
    beside the visible folders, never under msgfolderroot."""
    fake.routes[("GET", f"{BASE}/mailFolders/rec-deletions")] = {
        "id": "rec-deletions",
        "parentFolderId": "rec-root",
    }
    fake.routes[("GET", f"{BASE}/mailFolders/rec-root")] = {
        "id": "rec-root",
        "parentFolderId": "mbx-root",
    }
    fake.routes[("GET", f"{BASE}/mailFolders/mbx-root")] = {
        "id": "mbx-root",
        "parentFolderId": "mbx-root",
    }


async def test_a_walk_that_reaches_the_mailbox_root_is_refused(fake: FakeGraph) -> None:
    _recoverable_items(fake)
    with pytest.raises(RuntimeError, match="could not be checked"):
        await CALL_HANDLERS["mail_move_many"](
            {"messageIds": ["m1"], "destinationFolderId": "rec-deletions"}
        )
    with pytest.raises(RuntimeError, match="could not be checked"):
        await CALL_HANDLERS["mail_move"]({"messageId": "m1", "destinationFolderId": "rec-root"})
    assert fake.batches() == []
    assert not [c for c in fake.calls if c.method == "POST" and c.path != "/$batch"]


async def test_a_destination_by_id_is_refused_while_the_lookups_are_throttled(
    fake: FakeGraph,
) -> None:
    _recoverable_items(fake)
    for name in ("msgfolderroot", "deleteditems", "junkemail"):
        fake.inner[("GET", f"{BASE}/mailFolders/{name}?$select=id")] = (429, None)
    with pytest.raises(RuntimeError, match="HTTP 429"):
        await CALL_HANDLERS["mail_move_many"](
            {"messageIds": ["m1"], "destinationFolderId": "rec-deletions"}
        )
    assert fake.batches() == []
    assert not [c for c in fake.calls if c.method == "POST" and c.path != "/$batch"]


async def test_only_the_three_well_known_folders_are_looked_up_once(fake: FakeGraph) -> None:
    for _ in range(2):
        await CALL_HANDLERS["mail_move_many"]({"messageIds": ["m1"], "destinationFolderId": "news"})
    lookups = [
        c.body["requests"]
        for c in fake.calls
        if c.path == "/$batch" and all("/mailFolders/" in r["url"] for r in c.body["requests"])
    ]
    assert len(lookups) == 1
    assert [r["url"] for r in lookups[0]] == [
        f"{BASE}/mailFolders/{name}?$select=id"
        for name in ("msgfolderroot", "deleteditems", "junkemail")
    ]


@pytest.mark.parametrize("parent", ["recoverableitemsdeletions", "RecoverableItemsRoot", "root"])
async def test_listing_folders_outside_the_visible_tree_is_refused_by_name(
    fake: FakeGraph, parent: str
) -> None:
    with pytest.raises(RuntimeError, match="outside the mailbox's visible folders"):
        await CALL_HANDLERS["mail_list_folders"]({"parentFolderId": parent})
    assert fake.calls == []


async def test_listing_folders_outside_the_visible_tree_is_refused_by_id(fake: FakeGraph) -> None:
    _recoverable_items(fake)
    with pytest.raises(RuntimeError, match="could not be checked"):
        await CALL_HANDLERS["mail_list_folders"]({"parentFolderId": "rec-root"})
    assert not [c for c in fake.calls if c.path.endswith("/childFolders")]


async def test_listing_the_folders_inside_deleted_items_is_allowed(fake: FakeGraph) -> None:
    fake.routes[("GET", f"{BASE}/mailFolders/deleteditems/childFolders")] = {"value": []}
    assert await CALL_HANDLERS["mail_list_folders"]({"parentFolderId": "deleteditems"}) == []


# --- a batch that fails as a whole -------------------------------------------


async def test_a_failed_batch_marks_its_own_messages_and_keeps_the_rest(fake: FakeGraph) -> None:
    # Batch 0 is the folder check; batch 2 holds m4 to m7.
    fake.failing_batches[2] = 503
    result = await CALL_HANDLERS["mail_move_many"](
        {"messageIds": _ids(10), "destinationFolderId": "f1"}
    )
    assert result["moved"] == 6 and result["failed"] == 4
    by_id = {r["messageId"]: r for r in result["results"]}
    for mid in ("m4", "m5", "m6", "m7"):
        assert by_id[mid]["ok"] is False and by_id[mid]["status"] == 0
        assert "busy" in by_id[mid]["error"] and "again" in by_id[mid]["error"]
    assert all(by_id[mid]["ok"] for mid in ("m0", "m1", "m2", "m3", "m8", "m9"))


async def test_a_failed_read_batch_leaves_those_messages_unwritten(fake: FakeGraph) -> None:
    fake.failing_batches[0] = 429
    result = await CALL_HANDLERS["mail_categorize_many"](
        {"messageIds": _ids(6), "categories": ["A"], "mode": "add"}
    )
    assert result["updated"] == 2 and result["failed"] == 4
    assert [r["ok"] for r in result["results"]] == [False] * 4 + [True] * 2
    writes = [r["url"] for b in fake.batches() for r in b if r["method"] == "PATCH"]
    assert writes == [f"{BASE}/messages/m4", f"{BASE}/messages/m5"]


async def test_a_failed_folder_check_batch_moves_nothing(fake: FakeGraph) -> None:
    fake.failing_batches[0] = 503
    with pytest.raises(RuntimeError, match="Nothing was moved"):
        await CALL_HANDLERS["mail_move_many"]({"messageIds": ["m1"], "destinationFolderId": "f1"})
    assert fake.batches() == []
