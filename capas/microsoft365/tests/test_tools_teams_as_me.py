"""Teams as the signed-in person: the `teams_my_*` and `*_as_me` tools.

They act on `/me` with a person's own delegated token and refuse the
organisation's app grant. A write names its target in words the approval
card shows, and the bridge checks those words against Graph before posting.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from typing import Any

import httpx
import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    names = {"connector", "mcp_bridge", "events"}
    prefixes = ("connector.", "mcp_bridge.", "events.")
    for stale in [n for n in sys.modules if n in names or n.startswith(prefixes)]:
        del sys.modules[stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))
from mcp_bridge import graph  # noqa: E402
from mcp_bridge.tools.teams import CALL_HANDLERS, TOOLS  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

READS = ["teams_my_chats", "teams_read_my_chat", "teams_my_teams", "teams_read_channel_as_me"]
WRITES = ["teams_send_chat_as_me", "teams_post_channel_as_me"]
ME = "me-object-id"
CHAT = {
    "id": "19:abc@thread.v2",
    "topic": "Projekt X",
    "chatType": "group",
    "members": [
        {"userId": ME, "displayName": "Anna Schmidt", "email": "anna@contoso.com", "tenantId": "T"},
        {"userId": "u2", "displayName": "Tom Weber", "email": "Tom@contoso.com", "tenantId": "T"},
        {"userId": "u3", "displayName": "Lea Braun", "email": "lea@contoso.com", "tenantId": "T"},
    ],
}
MEMBERS = ["lea@contoso.com", "tom@contoso.com"]
GRANTED = (
    "openid User.Read Mail.Send Chat.ReadWrite ChannelMessage.Send ChannelMessage.Read.All "
    "https://graph.microsoft.com/Team.ReadBasic.All Channel.ReadBasic.All"
)
TEAMS = {"value": [{"id": "team-1", "displayName": "Vertrieb"}]}
CHANNEL = {"id": "19:chan@thread.tacv2", "displayName": "Angebote"}


class _Graph:
    """Records every Graph call; answers from `answers` by path."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str, Any]] = []

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append(("GET", path, params))
        return dict(self.answers[path])

    async def find(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        self.calls.append(("FIND", path, params))
        found = self.answers.get(path)
        return None if found is None else dict(found)

    async def post(self, path: str, json: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("POST", path, json))
        return {"id": "new-1", "webUrl": "https://teams.microsoft.com/l/message/x"}

    @property
    def posts(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] == "POST"]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _Graph:
    g = _Graph(
        {
            "/me": {"id": ME},
            "/me/chats": {"value": [CHAT]},
            "/me/chats/19%3Aabc%40thread.v2": CHAT,
            "/me/chats/19%3Aabc%40thread.v2/messages": {
                "value": [
                    {
                        "id": "m2",
                        "messageType": "message",
                        "from": {"user": {"displayName": "Tom Weber"}},
                        "body": {"contentType": "html", "content": "<p>Hallo&nbsp;<b>Anna</b></p>"},
                    },
                    {"id": "m1", "messageType": "systemEventMessage", "body": {}},
                ]
            },
            "/me/joinedTeams": TEAMS,
            "/teams/team-1/channels/19%3Achan%40thread.tacv2": CHANNEL,
            "/teams/team-1/channels/19%3Achan%40thread.tacv2/messages": {"value": []},
            "/teams/team-1/channels/19%3Achan%40thread.tacv2/messages/root-1": {"id": "root-1"},
            "/teams/team-1/channels/19%3Achan%40thread.tacv2/messages/reply-1": {
                "id": "reply-1",
                "replyToId": "root-1",
            },
        }
    )
    monkeypatch.setattr(graph, "get", g.get)
    monkeypatch.setattr(graph, "find", g.find)
    monkeypatch.setattr(graph, "post", g.post)
    return g


@pytest.fixture
def personal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OC8_OAUTH_GRANT", "authorization_code")
    monkeypatch.setenv("OC8_OAUTH_ACCOUNT", "anna@contoso.com")
    monkeypatch.setenv("OC8_OAUTH_SCOPES", GRANTED)
    monkeypatch.setenv("OC8_OAUTH_OWNER", "person")
    monkeypatch.setenv("OC8_OAUTH_ACTING_IS_OWNER", "1")


def _send(**extra: Any) -> dict[str, Any]:
    return {"chatId": CHAT["id"], "chatMembers": list(MEMBERS), "text": "Hallo", **extra}


def _post(**extra: Any) -> dict[str, Any]:
    return {
        "teamId": "team-1",
        "teamName": "Vertrieb",
        "channelId": CHANNEL["id"],
        "channelName": "Angebote",
        "text": "Update",
        **extra,
    }


_ARGS: dict[str, dict[str, Any]] = {
    "teams_my_chats": {},
    "teams_read_my_chat": {"chatId": CHAT["id"]},
    "teams_my_teams": {},
    "teams_read_channel_as_me": {"teamId": "team-1", "channelId": CHANNEL["id"]},
    "teams_send_chat_as_me": _send(),
    "teams_post_channel_as_me": _post(),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", READS + WRITES)
async def test_an_app_grant_is_refused_before_graph_is_called(
    tool: str, fake: _Graph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OC8_OAUTH_GRANT", raising=False)
    with pytest.raises(RuntimeError, match="own Microsoft sign-in"):
        await CALL_HANDLERS[tool](dict(_ARGS[tool]))
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", READS + WRITES)
async def test_a_connect_without_teams_as_me_is_refused_before_graph_is_called(
    tool: str, fake: _Graph, personal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Connected before "Teams as me" was switched on, or without it: the
    tools say how to switch it on instead of failing at Microsoft."""
    for granted in ("openid User.Read Mail.Send", "Chat.ReadWrite ChannelMessage.Send", ""):
        monkeypatch.setenv("OC8_OAUTH_SCOPES", granted)
        with pytest.raises(RuntimeError, match=r"Teams as me.*connect their Microsoft account"):
            await CALL_HANDLERS[tool](dict(_ARGS[tool]))
    monkeypatch.delenv("OC8_OAUTH_SCOPES")
    with pytest.raises(RuntimeError, match="Teams as me"):
        await CALL_HANDLERS[tool](dict(_ARGS[tool]))
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", READS + WRITES)
async def test_an_organisation_s_delegated_sign_in_is_refused(
    tool: str, fake: _Graph, personal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admin signed in for everybody: a delegated token with the Teams
    permissions, yet nobody's own. "As me" would mean as that admin."""
    for owner in ("organisation", ""):
        monkeypatch.setenv("OC8_OAUTH_OWNER", owner)
        with pytest.raises(RuntimeError, match="sign-in for the whole organisation"):
            await CALL_HANDLERS[tool](dict(_ARGS[tool]))
    monkeypatch.delenv("OC8_OAUTH_OWNER")
    with pytest.raises(RuntimeError, match="whole organisation"):
        await CALL_HANDLERS[tool](dict(_ARGS[tool]))
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", WRITES)
async def test_a_write_for_someone_else_s_run_is_refused_before_graph_is_called(
    tool: str, fake: _Graph, personal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anna's sign-in serving Bob's run (a binding she confirmed), or a run
    for nobody: writing as Anna is refused."""
    for acting in ("0", "", "true"):
        monkeypatch.setenv("OC8_OAUTH_ACTING_IS_OWNER", acting)
        with pytest.raises(RuntimeError, match="not acting for that person"):
            await CALL_HANDLERS[tool](dict(_ARGS[tool]))
    monkeypatch.delenv("OC8_OAUTH_ACTING_IS_OWNER")
    with pytest.raises(RuntimeError, match="not acting for that person"):
        await CALL_HANDLERS[tool](dict(_ARGS[tool]))
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", READS)
async def test_a_read_for_someone_else_s_run_stays_allowed(
    tool: str, fake: _Graph, personal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OC8_OAUTH_ACTING_IS_OWNER", "0")
    await CALL_HANDLERS[tool](dict(_ARGS[tool]))
    assert fake.calls


@pytest.mark.asyncio
async def test_my_chats_reads_me_and_labels_each_chat(fake: _Graph, personal: None) -> None:
    [chat] = await CALL_HANDLERS["teams_my_chats"]({"top": 10})
    assert ("GET", "/me/chats", {"$expand": "members", "$top": 10}) in fake.calls
    assert chat["chatMembers"] == MEMBERS
    assert chat["externalMembers"] == []
    assert [p["name"] for p in chat["members"]] == ["Lea Braun", "Tom Weber"]
    assert chat["topic"] == "Projekt X"


@pytest.mark.asyncio
async def test_reading_a_chat_and_teams_goes_through_me(fake: _Graph, personal: None) -> None:
    messages = await CALL_HANDLERS["teams_read_my_chat"]({"chatId": CHAT["id"]})
    assert fake.calls[-1][:2] == ("GET", "/me/chats/19%3Aabc%40thread.v2/messages")
    # HTML becomes text; system events are dropped.
    assert [(m["id"], m["from"], m["text"]) for m in messages] == [
        ("m2", "Tom Weber", "Hallo Anna")
    ]
    teams = await CALL_HANDLERS["teams_my_teams"]({})
    assert fake.calls[-1][:2] == ("GET", "/me/joinedTeams")
    assert teams == [{"id": "team-1", "displayName": "Vertrieb", "description": None}]
    await CALL_HANDLERS["teams_read_channel_as_me"](
        {"teamId": "team-1", "channelId": CHANNEL["id"], "top": 5}
    )
    assert fake.calls[-1] == (
        "GET",
        "/teams/team-1/channels/19%3Achan%40thread.tacv2/messages",
        {"$top": 5},
    )


@pytest.mark.asyncio
async def test_top_is_bounded(fake: _Graph, personal: None) -> None:
    for bad in (0, 51, "5", True):
        with pytest.raises(RuntimeError, match="top"):
            await CALL_HANDLERS["teams_my_chats"]({"top": bad})


@pytest.mark.asyncio
async def test_a_chat_message_is_escaped_text_with_no_mention(fake: _Graph, personal: None) -> None:
    text = 'Hi <at id="0">Boss</at> & <script>x</script>\nZeile 2'
    result = await CALL_HANDLERS["teams_send_chat_as_me"](_send(text=text))
    [(_, path, body)] = fake.posts
    assert path == "/chats/19%3Aabc%40thread.v2/messages"
    assert body == {
        "body": {
            "contentType": "html",
            "content": (
                'Hi &lt;at id="0"&gt;Boss&lt;/at&gt; &amp; &lt;script&gt;x&lt;/script&gt;'
                "<br>Zeile 2"
            ),
        }
    }
    assert "mentions" not in body
    assert result["chatMembers"] == MEMBERS
    assert ("FIND", "/me/chats/19%3Aabc%40thread.v2", {"$expand": "members"}) in fake.calls


@pytest.mark.asyncio
async def test_the_members_may_be_listed_in_any_order_and_case(
    fake: _Graph, personal: None
) -> None:
    await CALL_HANDLERS["teams_send_chat_as_me"](
        _send(chatMembers=[" TOM@contoso.com", "lea@contoso.com"], chatTopic="projekt x")
    )
    assert len(fake.posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "members",
    [
        # The topic and the names are editable and ambiguous: only addresses count.
        ["Projekt X"],
        ["Lea Braun", "Tom Weber"],
        ["tom@contoso.com"],
        ["lea@contoso.com", "tom@contoso.com", "max@contoso.com"],
        [],
    ],
)
async def test_a_wrong_member_list_sends_nothing(
    members: list[str], fake: _Graph, personal: None
) -> None:
    with pytest.raises(RuntimeError, match=r"tom@contoso\.com") as exc:
        await CALL_HANDLERS["teams_send_chat_as_me"](_send(chatMembers=members))
    assert "nothing was sent" in str(exc.value)
    assert fake.posts == []


@pytest.mark.asyncio
async def test_a_member_list_must_be_a_list(fake: _Graph, personal: None) -> None:
    with pytest.raises(RuntimeError, match="list of email addresses"):
        await CALL_HANDLERS["teams_send_chat_as_me"](
            _send(chatMembers="lea@contoso.com, tom@contoso.com")
        )
    assert fake.posts == []


def _chat(*members: dict[str, Any], topic: str | None = None) -> dict[str, Any]:
    me = {"userId": ME, "displayName": "Anna", "email": "anna@contoso.com", "tenantId": "T"}
    return {"id": CHAT["id"], "topic": topic, "members": [me, *members]}


@pytest.mark.asyncio
async def test_names_with_commas_and_twins_are_told_apart_by_address(
    fake: _Graph, personal: None
) -> None:
    chat = _chat(
        {"userId": "a", "displayName": "Weber, Tom", "email": "tom.a@contoso.com", "tenantId": "T"},
        {"userId": "b", "displayName": "Weber, Tom", "email": "tom.b@contoso.com", "tenantId": "T"},
    )
    fake.answers["/me/chats"] = {"value": [chat]}
    fake.answers["/me/chats/19%3Aabc%40thread.v2"] = chat
    [listed] = await CALL_HANDLERS["teams_my_chats"]({})
    assert listed["chatMembers"] == ["tom.a@contoso.com", "tom.b@contoso.com"]
    with pytest.raises(RuntimeError, match=r"tom\.b@contoso\.com"):
        await CALL_HANDLERS["teams_send_chat_as_me"](_send(chatMembers=["tom.a@contoso.com"]))
    assert fake.posts == []
    await CALL_HANDLERS["teams_send_chat_as_me"](_send(chatMembers=listed["chatMembers"]))
    assert len(fake.posts) == 1


@pytest.mark.asyncio
async def test_guests_and_other_organisations_must_be_named_as_external(
    fake: _Graph, personal: None
) -> None:
    chat = _chat(
        {"userId": "u2", "displayName": "Tom", "email": "tom@contoso.com", "tenantId": "T"},
        {"userId": "g", "displayName": "Gast", "email": "gast@extern.de", "roles": ["guest"]},
        {"userId": "p", "displayName": "Partner", "email": "p@partner.com", "tenantId": "OTHER"},
    )
    fake.answers["/me/chats"] = {"value": [chat]}
    fake.answers["/me/chats/19%3Aabc%40thread.v2"] = chat
    [listed] = await CALL_HANDLERS["teams_my_chats"]({})
    assert listed["externalMembers"] == ["gast@extern.de", "p@partner.com"]
    assert [p["external"] for p in listed["members"]] == [True, True, False]
    everyone = listed["chatMembers"]
    with pytest.raises(RuntimeError, match="external members"):
        await CALL_HANDLERS["teams_send_chat_as_me"](_send(chatMembers=everyone))
    with pytest.raises(RuntimeError, match="external members"):
        await CALL_HANDLERS["teams_send_chat_as_me"](
            _send(chatMembers=everyone, externalMembers=["gast@extern.de"])
        )
    assert fake.posts == []
    result = await CALL_HANDLERS["teams_send_chat_as_me"](
        _send(chatMembers=everyone, externalMembers=["p@partner.com", "gast@extern.de"])
    )
    assert result["externalMembers"] == ["gast@extern.de", "p@partner.com"]


@pytest.mark.asyncio
async def test_a_chat_too_big_to_show_is_refused(fake: _Graph, personal: None) -> None:
    people = [
        {"userId": f"u{i}", "displayName": "P", "email": f"p{i}@contoso.com", "tenantId": "T"}
        for i in range(26)
    ]
    fake.answers["/me/chats/19%3Aabc%40thread.v2"] = _chat(*people)
    with pytest.raises(RuntimeError, match="too many people to show"):
        await CALL_HANDLERS["teams_send_chat_as_me"](
            _send(chatMembers=[p["email"] for p in people])
        )
    fake.answers["/me/chats/19%3Aabc%40thread.v2"] = _chat(*people[:25])
    await CALL_HANDLERS["teams_send_chat_as_me"](
        _send(chatMembers=[p["email"] for p in people[:25]])
    )
    assert len(fake.posts) == 1


@pytest.mark.asyncio
async def test_a_member_without_an_address_blocks_the_send(fake: _Graph, personal: None) -> None:
    fake.answers["/me/chats/19%3Aabc%40thread.v2"] = _chat(
        {"userId": "u2", "displayName": "Tom", "email": "tom@contoso.com"},
        {"userId": "x", "displayName": "No Mail"},
    )
    with pytest.raises(RuntimeError, match="no email address"):
        await CALL_HANDLERS["teams_send_chat_as_me"](_send(chatMembers=["tom@contoso.com"]))
    assert fake.posts == []


@pytest.mark.asyncio
async def test_a_wrong_topic_sends_nothing(fake: _Graph, personal: None) -> None:
    with pytest.raises(RuntimeError, match="Projekt X"):
        await CALL_HANDLERS["teams_send_chat_as_me"](_send(chatTopic="Projekt Y"))
    assert fake.posts == []


@pytest.mark.asyncio
async def test_a_chat_that_is_not_the_person_s_sends_nothing(fake: _Graph, personal: None) -> None:
    with pytest.raises(RuntimeError, match="among your chats"):
        await CALL_HANDLERS["teams_send_chat_as_me"](_send(chatId="19:other@thread.v2"))
    assert fake.posts == []


@pytest.mark.asyncio
async def test_empty_or_long_text_sends_nothing(fake: _Graph, personal: None) -> None:
    for text in ("", "   ", "x" * 4001):
        with pytest.raises(RuntimeError, match="text"):
            await CALL_HANDLERS["teams_send_chat_as_me"](_send(text=text))
    assert fake.posts == []


@pytest.mark.asyncio
async def test_a_channel_post_checks_team_and_channel_names(fake: _Graph, personal: None) -> None:
    result = await CALL_HANDLERS["teams_post_channel_as_me"](_post(text="a < b"))
    [(_, path, body)] = fake.posts
    assert path == "/teams/team-1/channels/19%3Achan%40thread.tacv2/messages"
    assert body["body"] == {"contentType": "html", "content": "a &lt; b"}
    assert (result["team"], result["channel"]) == ("Vertrieb", "Angebote")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"teamName": "Einkauf"}, "Vertrieb"),
        ({"channelName": "Allgemein"}, "Angebote"),
        ({"teamId": "team-2"}, "not a member"),
        ({"channelId": "19:gone@thread.tacv2"}, "No such channel"),
    ],
)
async def test_a_wrong_team_or_channel_posts_nothing(
    change: dict[str, str], match: str, fake: _Graph, personal: None
) -> None:
    with pytest.raises(RuntimeError, match=match):
        await CALL_HANDLERS["teams_post_channel_as_me"](_post(**change))
    assert fake.posts == []


@pytest.mark.asyncio
async def test_a_reply_reads_its_post_back_first(fake: _Graph, personal: None) -> None:
    await CALL_HANDLERS["teams_post_channel_as_me"](_post(replyToMessageId="root-1"))
    base = "/teams/team-1/channels/19%3Achan%40thread.tacv2/messages"
    assert ("FIND", f"{base}/root-1", None) in fake.calls
    [(_, path, _body)] = fake.posts
    assert path == f"{base}/root-1/replies"


@pytest.mark.asyncio
async def test_a_reply_to_a_missing_post_or_to_a_reply_posts_nothing(
    fake: _Graph, personal: None
) -> None:
    with pytest.raises(RuntimeError, match="No such post"):
        await CALL_HANDLERS["teams_post_channel_as_me"](_post(replyToMessageId="nope"))
    with pytest.raises(RuntimeError, match="root-1"):
        await CALL_HANDLERS["teams_post_channel_as_me"](_post(replyToMessageId="reply-1"))
    assert fake.posts == []


def test_the_writes_name_their_target_as_required_arguments() -> None:
    """The approval card shows a call's arguments: a write must carry the
    target's name, not only an id."""
    schemas = {t.name: t.input_schema for t in TOOLS}
    assert {"chatId", "chatMembers", "text"} <= set(schemas["teams_send_chat_as_me"]["required"])
    assert {"teamId", "teamName", "channelId", "channelName", "text"} <= set(
        schemas["teams_post_channel_as_me"]["required"]
    )
    for name in READS + WRITES:
        assert "userId" not in schemas[name]["properties"], name


def _toml(relative: str) -> dict[str, Any]:
    return tomllib.loads((PLUGIN_ROOT / relative).read_text(encoding="utf-8"))


def test_reads_and_writes_are_classified() -> None:
    conn = _toml("tool_pack.toml")["connections"][0]
    # Core keys the one-message-per-task guard on the people a chat reaches.
    assert conn["config"]["focus_spec"]["outward_fields"]["teams_send_chat_as_me"] == [
        "chatMembers"
    ]
    from oc8.agent.outward import outward_target

    config = conn["config"]
    target = outward_target(
        "teams_send_chat_as_me",
        {"chatId": "c", "chatMembers": ["Tom@contoso.com", "lea@contoso.com"], "text": "x"},
        config["focus_spec"],
        config["outward_tools"],
    )
    assert target is not None and "lea@contoso.com" in target and "tom@contoso.com" in target
    assert set(READS) <= set(conn["scopes"]["read"])
    assert set(WRITES) <= set(conn["scopes"]["modify"])
    assert set(WRITES) <= set(conn["config"]["outward_tools"])
    assert set(WRITES) <= set(conn["config"]["irreversible_tools"])


def test_every_preset_that_can_write_teams_as_me_needs_approval() -> None:
    """A preset reaches a tool when it allows its scope and either lists it
    in `only` or has no `only` list. Every one that reaches a write must ask
    for approval of `modify` (or of the tool itself)."""
    conn = _toml("tool_pack.toml")["connections"][0]
    reaching = []
    for path in sorted((PLUGIN_ROOT / "guardrails").glob("*.toml")):
        entry = tomllib.loads(path.read_text(encoding="utf-8"))
        only = entry.get("only") or []
        for tool in WRITES:
            if not entry.get("modify") or (only and tool not in only):
                continue
            reaching.append((path.name, tool))
            approvals = entry.get("approval_actions") or []
            assert "modify" in approvals or tool in approvals, (path.name, tool)
    assert ("assist_with_approval.toml", "teams_send_chat_as_me") in reaching
    assert ("no_deletions.toml", "teams_post_channel_as_me") in reaching
    assert not [p for p, _ in reaching if p.startswith(("autonomous", "internal"))]
    assert conn["scopes"]["modify"]  # sanity: the classification above is real


def test_the_mail_assistant_template_leaves_teams_out() -> None:
    """The personal mail assistant is about mail: its narrowing keeps Teams
    reading and writing out."""
    template = tomllib.loads(
        (PLUGIN_ROOT.parent / "personal_mail_assistant" / "plugin.toml").read_text(encoding="utf-8")
    )
    narrowing = template["plugin"]["agent_template"]["narrowing"]["tools"]["microsoft365"]
    assert not set(READS + WRITES) & set(narrowing["only"])


def test_a_403_on_a_personal_grant_says_to_connect_again(personal: None) -> None:
    """A grant from before the Teams scopes holds none of them: Graph answers
    403, and the person has to connect again."""
    with pytest.raises(RuntimeError, match="connect their Microsoft account again"):
        graph._raise_for_status(httpx.Response(403), "POST /chats/x/messages")
