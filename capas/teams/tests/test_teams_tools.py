"""The Teams tools against a fake Bot Framework Connector and Graph, called
the way the bridge calls them: with the bot's login in the environment."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable
from types import ModuleType
from typing import Any

import httpx
import pytest
from mcp import types

from .conftest import (
    ANN,
    APP_ID,
    BOB,
    BOT,
    CHANNEL,
    CHAT,
    CONNECTOR,
    GRAPH,
    GROUP,
    PERSONAL,
    SECRET,
    TEAM_THREAD,
    TENANT,
    FakeMicrosoft,
)

pytestmark = pytest.mark.asyncio

THREAD = f"{CHANNEL};messageid=1700000000123"


def _q(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def _file(name: str, data: bytes, mime: str = "text/plain") -> dict[str, Any]:
    """What core puts in place of a run-file id (`x-oc8-file`)."""
    return {
        "file_id": "f-1",
        "name": name,
        "mime_type": mime,
        "size": len(data),
        "content_base64": base64.b64encode(data).decode(),
    }


def _graph_message(mid: str, text: str, *, app: bool = False, **extra: Any) -> dict[str, Any]:
    sender = (
        {"application": {"id": APP_ID, "displayName": "Helper"}}
        if app
        else {"user": {"id": "0a0a", "displayName": "Ann"}}
    )
    return {
        "id": mid,
        "createdDateTime": f"2026-12-01T10:00:0{mid[-1]}Z",
        "from": sender,
        "body": {"contentType": "html", "content": text},
        **extra,
    }


def _tokens_are_where_they_belong(microsoft: FakeMicrosoft) -> None:
    for seen in microsoft.seen:
        assert SECRET not in seen.url
        auth = seen.headers.get("authorization", "")
        if seen.url.startswith(CONNECTOR):
            assert auth == "Bearer bot-token"
        elif seen.url.startswith(GRAPH):
            assert auth == "Bearer graph-token"
        elif "login.microsoftonline.com" not in seen.url:
            assert not auth, f"a token went to {seen.url}"


# --- reading ----------------------------------------------------------------


async def test_list_channels_resolves_a_thread_id_to_the_group(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    microsoft.on(
        "GET",
        rf"/v3/teams/{_q(TEAM_THREAD)}$",
        {"id": TEAM_THREAD, "name": "Support team", "aadGroupId": GROUP},
    )
    microsoft.on(
        "GET",
        rf"/teams/{GROUP}/channels\?",
        {"value": [{"id": CHANNEL, "displayName": "Support", "membershipType": "standard"}]},
    )
    got = await call("teams_list_channels", team_id=TEAM_THREAD)
    assert got["channels"] == [{"id": CHANNEL, "name": "Support", "membership": "standard"}]
    _tokens_are_where_they_belong(microsoft)


async def test_read_messages_and_thread_go_to_graph_with_rsc_paths(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    base = rf"/teams/{GROUP}/channels/{_q(CHANNEL)}/messages"
    microsoft.on(
        "GET",
        base + r"\?\$top=5$",
        {"value": [_graph_message("1", "<p>Hello <b>there</b></p><p>line two</p>")]},
    )
    got = await call("teams_read_messages", team_id=GROUP, channel_id=CHANNEL, top=5)
    (message,) = got["messages"]
    assert message["text"] == "Hello there\nline two"
    assert message["author"] == {"id": "0a0a", "name": "Ann", "bot": False}

    microsoft.on("GET", base + r"/1700000000123$", _graph_message("1700000000123", "root"))
    microsoft.on(
        "GET",
        base + r"/1700000000123/replies\?\$top=20$",
        {
            "value": [
                _graph_message("1700000000129", "second", replyToId="1700000000123"),
                _graph_message("1700000000124", "first", replyToId="1700000000123"),
            ]
        },
    )
    thread = await call(
        "teams_read_thread", team_id=GROUP, channel_id=CHANNEL, message_id="1700000000123"
    )
    assert thread["conversation_id"] == THREAD
    assert [r["text"] for r in thread["replies"]] == ["first", "second"]
    assert thread["replies"][0]["thread_id"] == "1700000000123"


async def test_read_chat_and_get_message(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    microsoft.on(
        "GET",
        rf"/chats/{_q(CHAT)}/messages\?\$top=50$",
        {"value": [_graph_message("1", "hi")]},
    )
    got = await call("teams_read_chat", chat_id=CHAT, top=500)
    assert got["messages"][0]["text"] == "hi"
    microsoft.on(
        "GET",
        rf"/chats/{_q(CHAT)}/messages/1700000000777$",
        _graph_message(
            "1700000000777",
            'see <img src="https://graph.microsoft.com/v1.0/chats/x/messages/1/hostedContents/abc=/$value">',
        ),
    )
    one = await call("teams_get_message", chat_id=CHAT, message_id="1700000000777")
    assert one["attachments"] == [{"id": "hosted:abc=", "name": "image", "type": "image"}]
    with pytest.raises(Exception, match="chat_id"):
        await call("teams_get_message", message_id="1700000000777")


async def test_lookup_user_asks_the_connector_for_the_member(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    microsoft.on(
        "GET",
        rf"/v3/conversations/{_q(PERSONAL)}/members/{_q(ANN)}$",
        {"id": ANN, "name": "Ann", "aadObjectId": "0a0a", "email": "ann@example.com"},
    )
    got = await call("teams_lookup_user", conversation_id=PERSONAL, user_id=ANN)
    assert got["name"] == "Ann" and got["email"] == "ann@example.com"


SENDER = "0a0a0a0a-0000-0000-0000-00000000000a"
OTHER_MEMBER = "0b0b0b0b-0000-0000-0000-00000000000b"
SENDER_DRIVE = "b!ann-onedrive"
CHAT_FOLDER = "chat-files-folder"
SUPPORT_DRIVE = "b!support-library"
CHANNEL_FOLDER = "support-folder"


def _message_linking(
    microsoft: FakeMicrosoft, link: str, *, where: str, sender: str = SENDER
) -> str:
    """A message at `where` (a Graph message path) sent by `sender`, linking
    `link` as file `att-1`; returns the link's `/shares` id."""
    microsoft.on(
        "GET",
        where,
        {
            **_graph_message(
                "1700000000777",
                "here",
                attachments=[
                    {"id": "att-1", "contentType": "reference", "contentUrl": link, "name": "f"}
                ],
            ),
            "from": {"user": {"id": sender, "displayName": "Ann"}},
        },
    )
    return "u!" + base64.urlsafe_b64encode(link.encode()).decode().rstrip("=")


def _drive_item(microsoft: FakeMicrosoft, share: str, drive: str, parent: str) -> None:
    microsoft.on(
        "GET",
        rf"/shares/{share}/driveItem\?",
        {
            "id": "item-1",
            "name": "report.pdf",
            "size": 7,
            "file": {"mimeType": "application/pdf"},
            "parentReference": {"driveId": drive, "id": parent},
        },
    )


def _chat_files_folder(microsoft: FakeMicrosoft, user: str, drive: str, folder: str) -> None:
    microsoft.on(
        "GET",
        rf"/users/{user}/drive/root:/{_q('Microsoft Teams Chat Files')}\?",
        {"id": folder, "parentReference": {"driveId": drive}},
    )


def _folder_tree(microsoft: FakeMicrosoft, drive: str, parents: dict[str, str]) -> None:
    """Item id -> its parent's id, as Graph answers `/drives/{d}/items/{id}`."""
    for item, parent in parents.items():
        microsoft.on(
            "GET",
            rf"/drives/{_q(drive)}/items/{_q(item)}\?",
            {"id": item, "parentReference": {"driveId": drive, "id": parent}},
        )


CHAT_MESSAGE = rf"/chats/{_q(CHAT)}/messages/1700000000777$"


async def test_get_attachment_reads_the_senders_chat_file_without_sending_a_token_there(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_bridge: ModuleType
) -> None:
    link = "https://contoso-my.sharepoint.com/personal/ann/Documents/Microsoft Teams Chat Files/f"
    share = _message_linking(microsoft, link, where=CHAT_MESSAGE)
    _drive_item(microsoft, share, SENDER_DRIVE, CHAT_FOLDER)
    _chat_files_folder(microsoft, SENDER, SENDER_DRIVE, CHAT_FOLDER)
    microsoft.on(
        "GET",
        rf"/drives/{_q(SENDER_DRIVE)}/items/item-1/content$",
        lambda r: httpx.Response(
            302, headers={"location": "https://contoso-my.sharepoint.com/download?token=x"}
        ),
    )
    microsoft.on("GET", r"contoso-my\.sharepoint\.com/download", b"%PDF-1.")
    result = await call(
        "teams_get_attachment", chat_id=CHAT, message_id="1700000000777", file_id="att-1"
    )
    assert result.data == b"%PDF-1." and result.name == "report.pdf"
    assert result.mime_type == "application/pdf"
    # The content is read by drive and item id, never through the link.
    assert not microsoft.calls(contains="driveItem/content")
    _tokens_are_where_they_belong(microsoft)
    blocks = teams_bridge._file_content(result)
    assert isinstance(blocks[1], types.EmbeddedResource)

    # A redirect anywhere but SharePoint is not followed.
    microsoft.on(
        "GET",
        rf"/drives/{_q(SENDER_DRIVE)}/items/item-1/content$",
        lambda r: httpx.Response(302, headers={"location": "https://evil.example.com/x"}),
    )
    with pytest.raises(Exception, match="SharePoint"):
        await call(
            "teams_get_attachment", chat_id=CHAT, message_id="1700000000777", file_id="att-1"
        )
    assert not microsoft.calls(contains="evil.example.com")


async def test_get_attachment_refuses_another_members_drive(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_api: ModuleType
) -> None:
    """Ann sends a link to a file in Bob's OneDrive chat files: the app could
    read it, Ann perhaps not. Only the sender's own chat files count."""
    link = "https://contoso-my.sharepoint.com/personal/bob/Documents/Microsoft Teams Chat Files/x"
    share = _message_linking(microsoft, link, where=CHAT_MESSAGE)
    _drive_item(microsoft, share, "b!bob-onedrive", "bob-chat-folder")
    _chat_files_folder(microsoft, SENDER, SENDER_DRIVE, CHAT_FOLDER)
    _chat_files_folder(microsoft, OTHER_MEMBER, "b!bob-onedrive", "bob-chat-folder")
    with pytest.raises(teams_api.TeamsError, match="not stored with this conversation"):
        await call(
            "teams_get_attachment", chat_id=CHAT, message_id="1700000000777", file_id="att-1"
        )
    assert not microsoft.calls(contains="/content")


async def test_get_attachment_refuses_a_file_elsewhere_in_the_senders_onedrive(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_api: ModuleType
) -> None:
    link = "https://contoso-my.sharepoint.com/personal/ann/Documents/Private/salary.xlsx"
    share = _message_linking(microsoft, link, where=CHAT_MESSAGE)
    _drive_item(microsoft, share, SENDER_DRIVE, "private-folder")
    _chat_files_folder(microsoft, SENDER, SENDER_DRIVE, CHAT_FOLDER)
    _folder_tree(microsoft, SENDER_DRIVE, {"private-folder": "root"})
    microsoft.on(
        "GET",
        rf"/drives/{_q(SENDER_DRIVE)}/items/root\?",
        {"id": "root", "parentReference": {"driveId": SENDER_DRIVE}},
    )
    with pytest.raises(teams_api.TeamsError, match="not stored with this conversation"):
        await call(
            "teams_get_attachment", chat_id=CHAT, message_id="1700000000777", file_id="att-1"
        )
    assert not microsoft.calls(contains="/content")


async def test_get_attachment_in_a_channel_takes_only_the_channels_folder_subtree(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_api: ModuleType
) -> None:
    where = rf"/teams/{GROUP}/channels/{_q(CHANNEL)}/messages/1700000000777$"
    microsoft.on(
        "GET",
        rf"/teams/{GROUP}/channels/{_q(CHANNEL)}/filesFolder$",
        {"id": CHANNEL_FOLDER, "parentReference": {"driveId": SUPPORT_DRIVE}},
    )
    # The library: root -> Support (the channel) -> Specs -> the file;
    # root -> Board (another channel) -> the minutes.
    _folder_tree(
        microsoft,
        SUPPORT_DRIVE,
        {"specs": CHANNEL_FOLDER, CHANNEL_FOLDER: "root", "board": "root", "root": ""},
    )
    microsoft.on("GET", rf"/drives/{_q(SUPPORT_DRIVE)}/items/item-1/content$", b"data")
    args = {"team_id": GROUP, "channel_id": CHANNEL, "message_id": "1700000000777"}

    inside = _message_linking(
        microsoft, "https://contoso.sharepoint.com/s/Support/Specs/f", where=where
    )
    _drive_item(microsoft, inside, SUPPORT_DRIVE, "specs")
    result = await call("teams_get_attachment", file_id="att-1", **args)
    assert result.data == b"data"

    # Another channel's folder in the same team library is refused ...
    outside = _message_linking(
        microsoft, "https://contoso.sharepoint.com/s/Board/minutes", where=where
    )
    _drive_item(microsoft, outside, SUPPORT_DRIVE, "board")
    with pytest.raises(teams_api.TeamsError, match="not stored with this conversation"):
        await call("teams_get_attachment", file_id="att-1", **args)
    # ... and so is another library altogether.
    foreign = _message_linking(
        microsoft, "https://contoso.sharepoint.com/s/HR/salaries", where=where
    )
    _drive_item(microsoft, foreign, "b!hr-library", CHANNEL_FOLDER)
    with pytest.raises(teams_api.TeamsError, match="not stored with this conversation"):
        await call("teams_get_attachment", file_id="att-1", **args)
    assert len(microsoft.calls(contains="/content")) == 1


async def test_get_attachment_fetches_an_image_held_in_the_message(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    microsoft.on(
        "GET",
        rf"/chats/{_q(CHAT)}/messages/1700000000777/hostedContents/abc%3D/\$value$",
        b"\x89PNG",
    )
    result = await call(
        "teams_get_attachment", chat_id=CHAT, message_id="1700000000777", file_id="hosted:abc="
    )
    assert result.data == b"\x89PNG"
    _tokens_are_where_they_belong(microsoft)


# --- writing ----------------------------------------------------------------


def _accept_posts(microsoft: FakeMicrosoft) -> list[Any]:
    counter = iter(range(1700000001000, 1700000002000))

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"id": str(next(counter))})

    microsoft.on("POST", r"/v3/conversations/[^/]+/activities", answer)
    return microsoft.seen


def _existing(microsoft: FakeMicrosoft, *ids: str) -> None:
    """Messages Graph can read back: channel posts (and a reply 1700000000124
    under 1700000000123), and group chat messages."""
    channel = rf"/teams/{GROUP}/channels/{_q(CHANNEL)}/messages"
    for mid in ids:
        microsoft.on("GET", rf"{channel}/{mid}$", _graph_message(mid, "x"))
        microsoft.on("GET", rf"/chats/{_q(CHAT)}/messages/{mid}$", _graph_message(mid, "x"))
    microsoft.on(
        "GET",
        rf"{channel}/1700000000123/replies/1700000000124$",
        _graph_message("1700000000124", "x"),
    )


def _dm_key(api: ModuleType, message: str = "1700000000123", conversation: str = PERSONAL) -> str:
    """The message id a direct message's event hands the agent."""
    return str(api.reply_ref(SECRET, APP_ID, conversation, message, time.time()))


async def test_reply_goes_into_the_thread_after_reading_the_message_back(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    _accept_posts(microsoft)
    _existing(microsoft, "1700000000123")
    got = await call(
        "teams_reply",
        conversation_id=THREAD,
        message_id="1700000000123",
        team_id=GROUP,
        text="On it <b>now</b>",
    )
    (post,) = microsoft.calls("POST")
    assert post.path == f"{CONNECTOR}/conversations/{_q(THREAD)}/activities/1700000000123"
    assert post.body["replyToId"] == "1700000000123"
    assert post.body["text"] == "On it &lt;b&gt;now&lt;/b&gt;"
    assert post.body["from"] == {"id": BOT}
    assert got == {"conversation_id": THREAD, "message_ids": ["1700000001000"], "messages": 1}
    assert microsoft.calls("GET", contains="/messages/1700000000123")
    _tokens_are_where_they_belong(microsoft)
    # A reply inside the thread is read back as a reply of its root.
    await call(
        "teams_reply", conversation_id=THREAD, message_id="1700000000124", team_id=GROUP, text="x"
    )
    assert microsoft.calls("GET", contains="/replies/1700000000124")


async def test_reply_to_a_top_level_post_names_its_thread(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    _accept_posts(microsoft)
    _existing(microsoft, "1700000000555")
    await call(
        "teams_reply", conversation_id=CHANNEL, message_id="1700000000555", team_id=GROUP, text="ok"
    )
    (post,) = microsoft.calls("POST")
    assert _q(f"{CHANNEL};messageid=1700000000555") in post.path


async def test_a_reply_to_an_unknown_message_posts_nothing(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_api: ModuleType
) -> None:
    """A reply is never a general send: the message must be there."""
    _accept_posts(microsoft)
    tools = ("teams_reply", "teams_reply_card")

    async def reply(tool: str, **args: Any) -> Any:
        extra = {"text": "x"} if tool == "teams_reply" else {"card": {"title": "x"}}
        return await call(tool, **args, **extra)

    for tool in tools:
        with pytest.raises(teams_api.TeamsError, match="not there"):
            await reply(tool, conversation_id=CHANNEL, message_id="1700000000999", team_id=GROUP)
        with pytest.raises(teams_api.TeamsError, match="not there"):
            await reply(tool, conversation_id=THREAD, message_id="1700000000998", team_id=GROUP)
        with pytest.raises(teams_api.TeamsError, match="not there"):
            await reply(tool, conversation_id=CHAT, message_id="1700000000999")
        with pytest.raises(teams_api.TeamsError, match="team_id"):
            await reply(tool, conversation_id=CHANNEL, message_id="1700000000999")
        # A direct message: only the key the event handed out.
        with pytest.raises(teams_api.TeamsError, match="started this task"):
            await reply(tool, conversation_id=PERSONAL, message_id="1700000000123")
        forged = _dm_key(teams_api)[:-4] + "0000"
        with pytest.raises(teams_api.TeamsError, match="not a message this bot received"):
            await reply(tool, conversation_id=PERSONAL, message_id=forged)
        elsewhere = _dm_key(teams_api, conversation="a:1someoneelse")
        with pytest.raises(teams_api.TeamsError, match="not a message this bot received"):
            await reply(tool, conversation_id=PERSONAL, message_id=elsewhere)
        stale = teams_api.reply_ref(
            SECRET, APP_ID, PERSONAL, "1700000000123", time.time() - 2 * 86400
        )
        with pytest.raises(teams_api.TeamsError, match="not a message this bot received"):
            await reply(tool, conversation_id=PERSONAL, message_id=stale)
    assert microsoft.calls("POST") == []


async def test_a_direct_message_is_answered_with_the_events_key(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_api: ModuleType
) -> None:
    _accept_posts(microsoft)
    await call("teams_reply", conversation_id=PERSONAL, message_id=_dm_key(teams_api), text="hi")
    (post,) = microsoft.calls("POST")
    assert post.path == f"{CONNECTOR}/conversations/{_q(PERSONAL)}/activities/1700000000123"
    assert post.body["replyToId"] == "1700000000123"


async def test_a_long_reply_is_split_into_at_most_ten_messages(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_api: ModuleType
) -> None:
    _accept_posts(microsoft)
    paragraph = "word " * 700
    got = await call(
        "teams_reply",
        conversation_id=PERSONAL,
        message_id=_dm_key(teams_api),
        text="\n\n".join([paragraph] * 3),
    )
    assert got["messages"] == len(microsoft.calls("POST")) >= 3
    assert all(len(c.body["text"]) <= teams_api.MESSAGE_MAX for c in microsoft.calls("POST"))
    with pytest.raises(Exception, match=r"at most 10|more than 10"):
        await call(
            "teams_reply",
            conversation_id=PERSONAL,
            message_id=_dm_key(teams_api),
            text="x " * 30000,
        )


async def test_splitting_counts_the_escaped_length(teams_api: ModuleType) -> None:
    """`<` and `&` become `&lt;` and `&amp;`: four and five characters as
    sent. Every part stays within the limit as sent, and no entity is cut."""
    text = "<&" * 3000  # 6000 characters, 27000 once escaped
    parts = teams_api.split_message(text)
    assert all(len(p) <= teams_api.MESSAGE_MAX for p in parts)
    assert "".join(parts) == teams_api.escape(text)
    for part in parts:
        assert part.count("&") == part.count(";"), "an entity was cut in two"
    assert len(parts) == 7
    # Room for mentions: the first part is shorter.
    first = teams_api.split_message("a " * 3000, first=100)
    assert len(first[0]) <= 100
    with pytest.raises(teams_api.TeamsError, match="more than 10"):
        teams_api.split_message("&" * 9000)


async def test_reply_renders_mentions_of_members_only(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    _accept_posts(microsoft)
    _existing(microsoft, "1700000000123")
    microsoft.on(
        "GET",
        rf"/v3/conversations/{_q(CHANNEL)}/members/{_q(BOB)}$",
        {"id": BOB, "name": "Bob <script>"},
    )
    await call(
        "teams_reply",
        conversation_id=THREAD,
        message_id="1700000000123",
        team_id=GROUP,
        text="please look <at>Everyone</at>",
        mention_user_ids=[BOB],
    )
    (post,) = microsoft.calls("POST")
    tag = "<at>Bob &lt;script&gt;</at>"
    assert post.body["text"] == f"{tag} please look &lt;at&gt;Everyone&lt;/at&gt;"
    assert post.body["entities"] == [
        {"type": "mention", "text": tag, "mentioned": {"id": BOB, "name": "Bob &lt;script&gt;"}}
    ]
    with pytest.raises(Exception, match="not a member"):
        await call(
            "teams_reply",
            conversation_id=THREAD,
            message_id="1700000000123",
            team_id=GROUP,
            text="x",
            mention_user_ids=[ANN],
        )


async def test_send_message_starts_a_channel_post(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    microsoft.on(
        "POST",
        r"/v3/conversations$",
        {"id": f"{CHANNEL};messageid=1700000000900", "activityId": "1700000000900"},
    )
    got = await call("teams_send_message", team_id=GROUP, channel_id=CHANNEL, text="Morning!")
    (post,) = microsoft.calls("POST")
    assert post.path == f"{CONNECTOR}/conversations"
    assert post.body["isGroup"] is True
    assert post.body["channelData"]["channel"] == {"id": CHANNEL}
    assert post.body["tenantId"] == TENANT
    assert post.body["activity"]["text"] == "Morning!"
    assert got["conversation_id"] == f"{CHANNEL};messageid=1700000000900"


async def test_direct_message_opens_a_conversation_and_names_the_fix_when_refused(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    microsoft.on("POST", r"/v3/conversations$", {"id": PERSONAL})
    _accept_posts(microsoft)
    got = await call("teams_send_direct_message", user_id=ANN, text="Your report is ready")
    opened, posted = microsoft.calls("POST")
    assert opened.body["members"] == [{"id": ANN}]
    assert opened.body["isGroup"] is False
    assert opened.body["channelData"] == {"tenant": {"id": TENANT}}
    assert posted.path == f"{CONNECTOR}/conversations/{_q(PERSONAL)}/activities"
    assert got["conversation_id"] == PERSONAL

    microsoft.on("POST", r"/v3/conversations$", {"error": {"code": "Forbidden"}}, status=403)
    with pytest.raises(Exception, match="install the app"):
        await call("teams_send_direct_message", user_id=BOB, text="hello")


async def test_reply_card_builds_an_adaptive_card_with_link_buttons_only(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_api: ModuleType
) -> None:
    _accept_posts(microsoft)
    _existing(microsoft, "1700000000123")
    card = {
        "title": "Order 42",
        "text": "Shipped today.",
        "facts": [{"title": "Carrier", "value": "DHL"}],
        "buttons": [{"title": "Track", "url": "https://example.com/track/42"}],
    }
    await call(
        "teams_reply_card",
        conversation_id=THREAD,
        message_id="1700000000123",
        team_id=GROUP,
        card=card,
    )
    (post,) = microsoft.calls("POST")
    assert post.path == f"{CONNECTOR}/conversations/{_q(THREAD)}/activities/1700000000123"
    assert post.body["replyToId"] == "1700000000123"
    (attachment,) = post.body["attachments"]
    assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    content = attachment["content"]
    assert content["type"] == "AdaptiveCard" and content["version"] == "1.4"
    assert content["body"][0]["text"] == "Order 42"
    assert content["body"][2] == {
        "type": "FactSet",
        "facts": [{"title": "Carrier", "value": "DHL"}],
    }
    assert content["actions"] == [
        {"type": "Action.OpenUrl", "title": "Track", "url": "https://example.com/track/42"}
    ]
    for bad in (
        {"title": "x", "buttons": [{"title": "t", "url": "http://example.com"}]},
        {"title": "x", "buttons": [{"title": "t", "url": "javascript:alert(1)"}]},
        {"title": "x", "buttons": [{"title": "t", "url": "https://example.com", "data": {}}]},
        {"title": "x", "actions": []},
        {"text": "no title"},
    ):
        with pytest.raises(teams_api.TeamsError):
            await call("teams_send_card", conversation_id=THREAD, card=bad)
        with pytest.raises(teams_api.TeamsError):
            await call(
                "teams_reply_card",
                conversation_id=THREAD,
                message_id="1700000000123",
                team_id=GROUP,
                card=bad,
            )
    assert len(microsoft.calls("POST")) == 1


async def test_reply_card_always_replies_and_send_card_starts_a_post(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_api: ModuleType
) -> None:
    _accept_posts(microsoft)
    _existing(microsoft, "1700000000555")
    microsoft.on(
        "POST",
        r"/v3/conversations$",
        {"id": f"{CHANNEL};messageid=1700000000900", "activityId": "1700000000900"},
    )
    card = {"title": "Status"}
    # A reply card to a top-level channel post goes into that post's thread.
    await call(
        "teams_reply_card",
        conversation_id=CHANNEL,
        message_id="1700000000555",
        team_id=GROUP,
        card=card,
    )
    # In a direct message, it is a reply in the conversation.
    await call(
        "teams_reply_card",
        conversation_id=PERSONAL,
        message_id=_dm_key(teams_api, "1700000000556"),
        card=card,
    )
    first, second = microsoft.calls("POST")
    assert _q(f"{CHANNEL};messageid=1700000000555") in first.path
    assert first.body["replyToId"] == "1700000000555"
    assert second.path.endswith(f"/conversations/{_q(PERSONAL)}/activities/1700000000556")
    # A reply card needs the message it answers.
    with pytest.raises(Exception, match="required"):
        await call("teams_reply_card", conversation_id=CHANNEL, card=card)
    with pytest.raises(Exception, match="not an argument"):
        await call("teams_send_card", conversation_id=CHANNEL, message_id="1", card=card)
    # teams_send_card on a channel is a new post.
    got = await call("teams_send_card", conversation_id=CHANNEL, card=card)
    assert got == {
        "conversation_id": f"{CHANNEL};messageid=1700000000900",
        "message_id": "1700000000900",
    }
    assert microsoft.calls("POST")[-1].path == f"{CONNECTOR}/conversations"


async def test_edit_and_delete_the_bots_own_message(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    _accept_posts(microsoft)
    _existing(microsoft, "1700000000123")
    sent = await call("teams_reply", conversation_id=CHAT, message_id="1700000000123", text="v1")
    (mine,) = sent["message_ids"]
    microsoft.on("PUT", rf"/activities/{mine}$", {})
    microsoft.on("DELETE", rf"/activities/{mine}$", {})
    await call("teams_edit_message", conversation_id=CHAT, message_id=mine, text="v2 <b>")
    (put,) = microsoft.calls("PUT")
    assert put.body["text"] == "v2 &lt;b&gt;" and put.body["id"] == mine
    await call("teams_delete_message", conversation_id=CHAT, message_id=mine)
    assert len(microsoft.calls("DELETE")) == 1


async def test_edit_or_delete_of_someone_elses_message_is_refused(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    microsoft.on(
        "GET", rf"/chats/{_q(CHAT)}/messages/1700000000444$", _graph_message("1700000000444", "x")
    )
    with pytest.raises(Exception, match="Only the bot's own"):
        await call("teams_edit_message", conversation_id=CHAT, message_id="1700000000444", text="y")
    with pytest.raises(Exception, match="Only the bot's own"):
        await call("teams_delete_message", conversation_id=CHAT, message_id="1700000000444")
    # A channel message the bridge did not post: Graph says who wrote it.
    microsoft.on(
        "GET",
        rf"/teams/{GROUP}/channels/{_q(CHANNEL)}/messages/1700000000123/replies/1700000000555$",
        _graph_message("1700000000555", "x"),
    )
    with pytest.raises(Exception, match="Only the bot's own"):
        await call(
            "teams_delete_message",
            conversation_id=THREAD,
            message_id="1700000000555",
            team_id=GROUP,
        )
    with pytest.raises(Exception, match="team_id"):
        await call("teams_delete_message", conversation_id=THREAD, message_id="1700000000555")
    assert not microsoft.calls("PUT") and not microsoft.calls("DELETE")

    # One Graph names as the app's own may go.
    microsoft.on(
        "GET",
        rf"/chats/{_q(CHAT)}/messages/1700000000445$",
        _graph_message("1700000000445", "x", app=True),
    )
    microsoft.on("DELETE", r"/activities/1700000000445$", {})
    await call("teams_delete_message", conversation_id=CHAT, message_id="1700000000445")


async def test_a_direct_message_the_bridge_did_not_post_is_not_edited_or_deleted(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    """Graph cannot read a personal chat: only what this bridge process
    posted there may be changed (best effort)."""
    with pytest.raises(Exception, match="Only the bot's own"):
        await call(
            "teams_edit_message", conversation_id=PERSONAL, message_id="1700000000444", text="y"
        )
    with pytest.raises(Exception, match="Only the bot's own"):
        await call("teams_delete_message", conversation_id=PERSONAL, message_id="1700000000444")
    assert microsoft.calls() == []


async def test_upload_puts_the_file_in_the_channel_folder_and_posts_its_link(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    microsoft.on(
        "GET",
        rf"/teams/{GROUP}/channels/{_q(CHANNEL)}/filesFolder$",
        {"id": "folder-1", "parentReference": {"driveId": "drive-1"}},
    )
    microsoft.on(
        "PUT",
        r"/drives/drive-1/items/folder-1:/report.txt:/content\?@microsoft.graph.conflictBehavior=rename$",
        {
            "id": "item-1",
            "name": "report.txt",
            "webUrl": "https://contoso.sharepoint.com/x/report.txt",
        },
    )
    _accept_posts(microsoft)
    got = await call(
        "teams_upload_file",
        conversation_id=THREAD,
        team_id=GROUP,
        file=_file("report.txt", b"hello"),
        message="Here it is",
    )
    (put,) = microsoft.calls("PUT")
    assert put.body == b"hello"
    (post,) = microsoft.calls("POST")
    assert (
        post.body["text"]
        == "Here it is\n\n[report.txt](https://contoso.sharepoint.com/x/report.txt)"
    )
    assert post.body["replyToId"] == "1700000000123"
    assert got["file"]["url"].endswith("report.txt")
    _tokens_are_where_they_belong(microsoft)


async def test_a_large_upload_goes_through_an_upload_session_without_a_token(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_api: ModuleType
) -> None:
    data = b"x" * (teams_api.SIMPLE_UPLOAD_BYTES + 1)
    microsoft.on(
        "GET",
        r"/filesFolder$",
        {"id": "folder-1", "parentReference": {"driveId": "drive-1"}},
    )
    microsoft.on(
        "POST",
        r"/items/folder-1:/big.bin:/createUploadSession$",
        {"uploadUrl": "https://contoso.sharepoint.com/upload/session-1"},
    )
    microsoft.on(
        "PUT",
        r"contoso\.sharepoint\.com/upload/session-1$",
        {"id": "item", "name": "big.bin", "webUrl": "https://contoso.sharepoint.com/x/big.bin"},
        status=201,
    )
    microsoft.on(
        "POST",
        r"/v3/conversations$",
        {"id": f"{CHANNEL};messageid=1700000000901", "activityId": "1700000000901"},
    )
    got = await call(
        "teams_upload_file", conversation_id=CHANNEL, team_id=GROUP, file=_file("big.bin", data)
    )
    (put,) = microsoft.calls("PUT")
    assert put.headers["content-range"] == f"bytes 0-{len(data) - 1}/{len(data)}"
    assert got["message_id"] == "1700000000901"
    _tokens_are_where_they_belong(microsoft)


async def test_upload_to_a_chat_is_refused_with_a_reason(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    for conversation in (CHAT, PERSONAL):
        with pytest.raises(Exception, match="channel only"):
            await call(
                "teams_upload_file",
                conversation_id=conversation,
                team_id=GROUP,
                file=_file("a.txt", b"a"),
            )
    assert microsoft.calls() == []


async def test_upload_explains_a_missing_write_permission(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    microsoft.on(
        "GET", r"/filesFolder$", {"id": "folder-1", "parentReference": {"driveId": "drive-1"}}
    )
    microsoft.on("PUT", r"/content\?", {"error": {"code": "accessDenied"}}, status=403)
    with pytest.raises(Exception, match=r"Files\.ReadWrite\.All"):
        await call(
            "teams_upload_file", conversation_id=CHANNEL, team_id=GROUP, file=_file("a.txt", b"a")
        )
    assert not microsoft.calls("POST")


# --- the bridge's guard -------------------------------------------------------


async def test_arguments_are_checked_before_anything_is_sent(
    microsoft: FakeMicrosoft, call: Callable[..., Any]
) -> None:
    with pytest.raises(Exception, match="not an argument"):
        await call("teams_reply", conversation_id=THREAD, message_id="1", text="x", channel="y")
    with pytest.raises(Exception, match="type string"):
        await call("teams_reply", conversation_id=THREAD, message_id=1, text="x")
    with pytest.raises(Exception, match="required"):
        await call("teams_reply", conversation_id=THREAD, message_id="1", text="")
    with pytest.raises(Exception, match="conversation id"):
        await call("teams_reply", conversation_id="https://evil", message_id="1", text="x")
    assert microsoft.seen == []


async def test_a_service_url_outside_microsoft_is_never_called(teams_api: ModuleType) -> None:
    for url in (
        "https://evil.example.com/",
        "http://smba.trafficmanager.net/teams/",
        "https://user@smba.trafficmanager.net/",
        # Other Bot Framework channels and look-alikes are not Teams.
        "https://webchat.botframework.com/",
        "https://directline.botframework.com/",
        "https://other.trafficmanager.net/",
        "https://smba.trafficmanager.net.evil.example.com/",
    ):
        assert teams_api.allowed_service_url(url) is False
        with pytest.raises(teams_api.TeamsError):
            teams_api.Client(app_id=APP_ID, app_password=SECRET, tenant_id=TENANT, service_url=url)
    assert teams_api.allowed_service_url("https://smba.trafficmanager.net/emea/") is True


async def test_an_error_result_names_no_secret(
    microsoft: FakeMicrosoft, teams_bridge: ModuleType
) -> None:
    microsoft.refuse_sign_in = True
    result = await teams_bridge._on_call_tool(
        None,  # type: ignore[arg-type]
        types.CallToolRequestParams(name="teams_list_channels", arguments={"team_id": GROUP}),
    )
    assert result.is_error
    text = json.dumps(result.model_dump(mode="json"))
    assert "refused the app id" in text and SECRET not in text


async def test_chat_files_in_another_locale_fall_back_to_the_senders_own_drive(
    microsoft: FakeMicrosoft, call: Callable[..., Any], teams_api: ModuleType
) -> None:
    """Neither the English nor the German folder name resolves (a French
    tenant, say): the file must then at least be in the sender's OneDrive."""
    microsoft.on("GET", rf"/users/{SENDER}/drive\?\$select=id$", {"id": SENDER_DRIVE})
    microsoft.on("GET", rf"/drives/{_q(SENDER_DRIVE)}/items/item-1/content$", b"bonjour")
    link = "https://contoso-my.sharepoint.com/personal/ann/Documents/Fichiers de conversation/f"
    share = _message_linking(microsoft, link, where=CHAT_MESSAGE)
    _drive_item(microsoft, share, SENDER_DRIVE, "fichiers-folder")
    result = await call(
        "teams_get_attachment", chat_id=CHAT, message_id="1700000000777", file_id="att-1"
    )
    assert result.data == b"bonjour"
    # Another member's drive is still refused.
    _drive_item(microsoft, share, "b!bob-onedrive", "bob-folder")
    with pytest.raises(teams_api.TeamsError, match="not stored with this conversation"):
        await call(
            "teams_get_attachment", chat_id=CHAT, message_id="1700000000777", file_id="att-1"
        )


async def test_no_reply_key_is_made_or_accepted_without_a_secret(teams_api: ModuleType) -> None:
    with pytest.raises(teams_api.TeamsError, match="No client secret"):
        teams_api.reply_ref("", APP_ID, PERSONAL, "1700000000123", time.time())
    keyless = teams_api.reply_ref(SECRET, APP_ID, PERSONAL, "1700000000123", time.time())
    with pytest.raises(teams_api.TeamsError, match="No client secret"):
        teams_api.check_reply_ref("", APP_ID, PERSONAL, keyless, time.time())
