"""The six WhatsApp tools against a fake Cloud API, called the way the
bridge calls them: with the login in the environment."""

from __future__ import annotations

import json
from collections.abc import Callable
from types import ModuleType
from typing import Any

import httpx
import pytest
from mcp import types

from .conftest import CUSTOMER, PHONE_NUMBER_ID, TOKEN, WABA_ID, FakeMeta, run_file

_NO_CTX: Any = None
META_TEXT = "Meta says: secret wording nobody may read"


def _text(result: types.CallToolResult) -> str:
    block = result.content[0]
    assert isinstance(block, types.TextContent), block
    return block.text


# --- the tool list ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_tools_matches_scopes(wa_bridge: ModuleType, wa_tools: ModuleType) -> None:
    result = await wa_bridge._on_list_tools(_NO_CTX, None)
    names = {t.name for t in result.tools}
    assert names == {
        "whatsapp_send_message",
        "whatsapp_send_template",
        "whatsapp_react",
        "whatsapp_mark_read",
        "whatsapp_get_media",
        "whatsapp_list_templates",
    }
    assert set(wa_tools.CALL_HANDLERS) == names
    for tool in result.tools:
        assert tool.input_schema["type"] == "object"
        assert tool.description


def test_files_argument_is_marked_for_core(wa_tools: ModuleType) -> None:
    tool = next(t for t in wa_tools.TOOLS if t.name == "whatsapp_send_message")
    files = tool.input_schema["properties"]["files"]
    assert files["type"] == "array"
    assert files["maxItems"] == 10
    assert files["items"]["x-oc8-file"] is True


def test_server_constructs(wa_bridge: ModuleType) -> None:
    assert wa_bridge.server.create_initialization_options().server_name == "whatsapp"


# --- arguments refused before any call --------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "to", ["+4917012345678", "49 170", "../x", "", "0170123456", 4917012345678]
)
async def test_to_must_be_e164_digits(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any], to: Any
) -> None:
    for name, extra in (
        ("whatsapp_send_message", {"text": "hi"}),
        ("whatsapp_send_template", {"name": "hello", "language": "en"}),
        ("whatsapp_react", {"message_id": "wamid.X", "emoji": "👍"}),
    ):
        with pytest.raises(wa_tools.WhatsAppError) as caught:
            await call(name, to=to, **extra)
        assert caught.value.code == "bad_request"
    assert meta.seen == []


@pytest.mark.asyncio
async def test_empty_text_and_no_files_refused(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any]
) -> None:
    for args in ({}, {"text": ""}, {"text": "   \n"}, {"text": "", "files": []}):
        with pytest.raises(wa_tools.WhatsAppError):
            await call("whatsapp_send_message", to=CUSTOMER, **args)
    assert meta.seen == []


@pytest.mark.asyncio
async def test_more_than_10_files_refused(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any]
) -> None:
    files = [run_file(f"{i}.txt", b"x", "text/plain") for i in range(11)]
    with pytest.raises(wa_tools.WhatsAppError):
        await call("whatsapp_send_message", to=CUSTOMER, files=files)
    assert meta.seen == []


@pytest.mark.asyncio
async def test_unresolved_file_refused_before_anything_is_sent(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any]
) -> None:
    with pytest.raises(wa_tools.WhatsAppError):
        await call("whatsapp_send_message", to=CUSTOMER, text="hi", files=["file-123"])
    assert meta.seen == []


# --- send_message -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_text_returns_message_ids_first(
    meta: FakeMeta, call: Callable[..., Any], wa_bridge: ModuleType
) -> None:
    meta.accept_messages()
    params = types.CallToolRequestParams(
        name="whatsapp_send_message", arguments={"to": CUSTOMER, "text": "Hello"}
    )
    result = await wa_bridge._on_call_tool(_NO_CTX, params)
    assert result.is_error is False
    out = json.loads(_text(result))
    assert next(iter(out)) == "message_ids"
    assert out == {"message_ids": ["wamid.1"], "message_id": "wamid.1", "to": CUSTOMER}
    assert meta.messages() == [
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": CUSTOMER,
            "type": "text",
            "text": {"body": "Hello", "preview_url": False},
        }
    ]


@pytest.mark.asyncio
async def test_long_text_split_at_4096(meta: FakeMeta, call: Callable[..., Any]) -> None:
    meta.accept_messages()
    out = await call("whatsapp_send_message", to=CUSTOMER, text="a" * 5000)
    bodies = [m["text"]["body"] for m in meta.messages()]
    assert [len(b) for b in bodies] == [4096, 904]
    assert "".join(bodies) == "a" * 5000
    assert out["message_ids"] == ["wamid.1", "wamid.2"]


@pytest.mark.asyncio
async def test_long_text_prefers_a_line_break(meta: FakeMeta, call: Callable[..., Any]) -> None:
    meta.accept_messages()
    text = "x" * 4000 + "\n" + "y" * 500
    await call("whatsapp_send_message", to=CUSTOMER, text=text)
    bodies = [m["text"]["body"] for m in meta.messages()]
    assert all(len(b) <= 4096 for b in bodies)
    assert bodies[0] == "x" * 4000
    assert "".join(bodies).replace("\n", "") == text.replace("\n", "")


@pytest.mark.asyncio
async def test_file_kind_by_mime(meta: FakeMeta, call: Callable[..., Any]) -> None:
    meta.accept_messages()
    meta.accept_uploads()
    files = [
        run_file("a.jpg", b"jpg", "image/jpeg"),
        run_file("b.png", b"png", "image/png"),
        run_file("c.mp4", b"mp4", "video/mp4"),
        run_file("d.ogg", b"ogg", "audio/ogg"),
        run_file("e.pdf", b"pdf", "application/pdf"),
        run_file("f.bin", b"bin", "application/x-strange"),
        run_file("g.svg", b"<svg/>", "image/svg+xml"),
    ]
    out = await call("whatsapp_send_message", to=CUSTOMER, text="See attached", files=files)
    sent = meta.messages()
    assert [m["type"] for m in sent] == [
        "text",
        "image",
        "image",
        "video",
        "audio",
        "document",
        "document",
        "document",
    ]
    assert sent[1]["image"] == {"id": "media-1"}
    assert sent[5]["document"] == {"id": "media-5", "filename": "e.pdf"}
    # With text, no file carries a caption: the text already went first.
    assert all("caption" not in m[m["type"]] for m in sent[1:])
    assert len(out["message_ids"]) == 8
    # Unknown types are uploaded as a generic document, not as what they claim.
    uploads = meta.calls("POST", "/media")
    assert b"application/x-strange" not in uploads[5].raw
    assert b"application/octet-stream" in uploads[5].raw


def test_send_message_has_no_caption_argument(wa_tools: ModuleType) -> None:
    tool = next(t for t in wa_tools.TOOLS if t.name == "whatsapp_send_message")
    assert set(tool.input_schema["properties"]) == {"to", "text", "files"}


@pytest.mark.asyncio
async def test_files_go_without_a_caption_even_without_text(
    meta: FakeMeta, call: Callable[..., Any]
) -> None:
    meta.accept_messages()
    meta.accept_uploads()
    files = [run_file("a.jpg", b"jpg", "image/jpeg"), run_file("e.pdf", b"pdf", "application/pdf")]
    await call("whatsapp_send_message", to=CUSTOMER, files=files)
    sent = meta.messages()
    assert [m["type"] for m in sent] == ["image", "document"]
    assert all("caption" not in m[m["type"]] for m in sent)


@pytest.mark.asyncio
async def test_exactly_10_files_are_sent(meta: FakeMeta, call: Callable[..., Any]) -> None:
    meta.accept_messages()
    meta.accept_uploads()
    files = [run_file(f"{i}.txt", b"x", "text/plain") for i in range(10)]
    out = await call("whatsapp_send_message", to=CUSTOMER, files=files)
    assert len(out["message_ids"]) == 10


@pytest.mark.asyncio
async def test_a_file_over_25_mib_refused_before_anything_is_sent(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any]
) -> None:
    files = [
        run_file("a.txt", b"x", "text/plain"),
        run_file("big.mp4", b"x" * (25 * 1024 * 1024 + 1), "video/mp4"),
    ]
    with pytest.raises(wa_tools.WhatsAppError) as caught:
        await call("whatsapp_send_message", to=CUSTOMER, text="hi", files=files)
    assert caught.value.code == "too_large"
    assert meta.seen == []


@pytest.mark.asyncio
async def test_text_over_10_messages_refused_before_anything_is_sent(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any]
) -> None:
    meta.accept_messages()
    await call("whatsapp_send_message", to=CUSTOMER, text="a" * (10 * 4096))
    assert len(meta.messages()) == 10
    meta.seen.clear()
    with pytest.raises(wa_tools.WhatsAppError):
        await call("whatsapp_send_message", to=CUSTOMER, text="a" * (10 * 4096 + 1))
    assert meta.seen == []


@pytest.mark.asyncio
async def test_partial_failure_names_what_was_delivered(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any]
) -> None:
    meta.accept_messages()

    def second_fails(request: httpx.Request) -> httpx.Response:
        if meta.sent >= 1:
            return httpx.Response(400, json={"error": {"code": 131047, "message": META_TEXT}})
        meta.sent += 1
        return httpx.Response(200, json={"messages": [{"id": "wamid.1"}]})

    meta.on("POST", f"/{PHONE_NUMBER_ID}/messages$", second_fails)
    with pytest.raises(wa_tools.WhatsAppError) as caught:
        await call("whatsapp_send_message", to=CUSTOMER, text="a" * 5000)
    text = str(caught.value)
    assert caught.value.code == "window_closed"
    assert "1 of 2" in text
    assert "wamid.1" in text
    assert '{"message_ids": ["wamid.1"], "message_id": "wamid.1"}' in text
    assert "secret wording" not in text


@pytest.mark.asyncio
async def test_window_closed_maps_to_fixed_message_without_meta_text(
    meta: FakeMeta, wa_bridge: ModuleType
) -> None:
    meta.on(
        "POST",
        "/messages$",
        {"error": {"code": 131047, "message": META_TEXT, "error_user_msg": META_TEXT}},
        status=400,
    )
    params = types.CallToolRequestParams(
        name="whatsapp_send_message", arguments={"to": CUSTOMER, "text": "Hi"}
    )
    result = await wa_bridge._on_call_tool(_NO_CTX, params)
    assert result.is_error is True
    assert _text(result) == (
        "ERROR: The 24-hour window with this customer is closed. Send an approved "
        "template instead (whatsapp_send_template)."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "meta_code", [131047, 190, 10, 200, 4, 80007, 130429, 100, 131009, 131026, 1, 999999]
)
async def test_meta_error_text_never_in_result(
    meta: FakeMeta, wa_bridge: ModuleType, meta_code: int
) -> None:
    body = {
        "error": {
            "code": meta_code,
            "message": META_TEXT,
            "error_user_msg": META_TEXT,
            "error_data": {"details": META_TEXT},
        }
    }
    meta.on("POST", "/messages$", body, status=400)
    meta.on("GET", "/message_templates", body, status=400)
    meta.on("GET", r"/v21\.0/123", {"url": "https://lookaside.fbsbx.com/x", "file_size": 3})
    meta.on("GET", "lookaside.fbsbx.com", body, status=400)
    meta.on("GET", r"/v21\.0/456", body, status=400)
    for name, args in (
        ("whatsapp_get_media", {"media_id": "123"}),
        ("whatsapp_get_media", {"media_id": "456"}),
        ("whatsapp_send_message", {"to": CUSTOMER, "text": "Hi"}),
        ("whatsapp_send_template", {"to": CUSTOMER, "name": "hello", "language": "en"}),
        ("whatsapp_react", {"to": CUSTOMER, "message_id": "wamid.X", "emoji": "👍"}),
        ("whatsapp_mark_read", {"message_id": "wamid.X"}),
        ("whatsapp_list_templates", {}),
    ):
        params = types.CallToolRequestParams(name=name, arguments=args)
        result = await wa_bridge._on_call_tool(_NO_CTX, params)
        assert result.is_error is True, name
        assert "secret wording" not in _text(result), name


@pytest.mark.asyncio
async def test_token_never_in_errors_or_results(meta: FakeMeta, wa_bridge: ModuleType) -> None:
    def echo_token(request: httpx.Request) -> httpx.Response:
        auth = request.headers["authorization"]
        return httpx.Response(400, json={"error": {"code": 190, "message": f"bad {auth}"}})

    def explode(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(request.headers["authorization"])

    meta.accept_messages()
    meta.on(
        "GET",
        f"/{WABA_ID}/message_templates",
        {"data": [{"name": "t", "language": "en", "status": "APPROVED", "components": []}]},
    )
    texts = []
    for name, args in (
        ("whatsapp_send_message", {"to": CUSTOMER, "text": "Hi"}),
        ("whatsapp_list_templates", {}),
    ):
        params = types.CallToolRequestParams(name=name, arguments=args)
        texts.append(_text(await wa_bridge._on_call_tool(_NO_CTX, params)))
    meta.on("POST", "/messages$", echo_token)
    meta.on("GET", "/message_templates", explode)
    meta.on("GET", r"/v21\.0/123", {"url": "https://lookaside.fbsbx.com/x", "file_size": 3})
    meta.on("GET", "lookaside.fbsbx.com", echo_token)
    meta.on("GET", r"/v21\.0/789", {"url": "https://lookaside.fbsbx.com/y", "file_size": 3})
    meta.on("GET", "lookaside.fbsbx.com/y", explode)
    for name, args in (
        ("whatsapp_send_message", {"to": CUSTOMER, "text": "Hi"}),
        ("whatsapp_list_templates", {}),
        ("whatsapp_get_media", {"media_id": "123"}),
        ("whatsapp_get_media", {"media_id": "789"}),
    ):
        params = types.CallToolRequestParams(name=name, arguments=args)
        result = await wa_bridge._on_call_tool(_NO_CTX, params)
        assert result.is_error is True
        texts.append(_text(result))
    # Both get_media calls reached the download, which saw the token.
    downloads = meta.calls("GET", "lookaside.fbsbx.com")
    assert len(downloads) == 2
    assert all(d.headers["authorization"] == f"Bearer {TOKEN}" for d in downloads)
    for text in texts:
        assert TOKEN not in text


# --- send_template ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_template_with_positional_body_parameters(
    meta: FakeMeta, call: Callable[..., Any]
) -> None:
    meta.accept_messages()
    out = await call(
        "whatsapp_send_template",
        to=CUSTOMER,
        name="order_update",
        language="de",
        parameters=["Anna", "4711"],
    )
    assert out["message_id"] == "wamid.1"
    assert next(iter(out)) == "message_ids"
    assert meta.messages()[0] == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": CUSTOMER,
        "type": "template",
        "template": {
            "name": "order_update",
            "language": {"code": "de"},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": "Anna"},
                        {"type": "text", "text": "4711"},
                    ],
                }
            ],
        },
    }


@pytest.mark.asyncio
async def test_send_template_without_parameters_has_no_components(
    meta: FakeMeta, call: Callable[..., Any]
) -> None:
    meta.accept_messages()
    await call("whatsapp_send_template", to=CUSTOMER, name="hello_world", language="en_US")
    assert "components" not in meta.messages()[0]["template"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"name": "../x", "language": "en"},
        {"name": "Hello World", "language": "en"},
        {"name": "hello", "language": "english please"},
        {"name": "hello", "language": "en", "parameters": ["p"] * 21},
        {"name": "hello", "language": "en", "parameters": ["x" * 1025]},
        {"name": "hello", "language": "en", "parameters": [""]},
        {"name": "hello", "language": "en", "parameters": [3]},
        {"name": "hello", "language": "en", "parameters": "Anna"},
        {"name": "hello", "language": "en", "parameters": ["two\nlines"]},
        {"name": "hello", "language": "en", "parameters": ["a\ttab"]},
        {"name": "hello", "language": "en", "parameters": ["five     spaces"]},
    ],
)
async def test_send_template_refuses_bad_arguments(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any], args: dict[str, Any]
) -> None:
    with pytest.raises(wa_tools.WhatsAppError):
        await call("whatsapp_send_template", to=CUSTOMER, **args)
    assert meta.seen == []


# --- react and mark_read ----------------------------------------------------------


@pytest.mark.asyncio
async def test_react_sends_the_emoji(meta: FakeMeta, call: Callable[..., Any]) -> None:
    meta.accept_messages()
    out = await call("whatsapp_react", to=CUSTOMER, message_id="wamid.ABC", emoji="👍")
    assert meta.messages()[0]["reaction"] == {"message_id": "wamid.ABC", "emoji": "👍"}
    assert meta.messages()[0]["type"] == "reaction"
    assert out["removed"] is False


@pytest.mark.asyncio
async def test_react_empty_emoji_removes(meta: FakeMeta, call: Callable[..., Any]) -> None:
    meta.accept_messages()
    out = await call("whatsapp_react", to=CUSTOMER, message_id="wamid.ABC", emoji="")
    assert meta.messages()[0]["reaction"] == {"message_id": "wamid.ABC", "emoji": ""}
    assert out["removed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("message_id", ["ABC", "", "wamid.", "wamid.a b", "wamid.\n", 5])
async def test_react_and_mark_read_need_a_wamid(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any], message_id: Any
) -> None:
    with pytest.raises(wa_tools.WhatsAppError):
        await call("whatsapp_react", to=CUSTOMER, message_id=message_id, emoji="👍")
    with pytest.raises(wa_tools.WhatsAppError):
        await call("whatsapp_mark_read", message_id=message_id)
    assert meta.seen == []


@pytest.mark.asyncio
async def test_react_refuses_long_emoji_text(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any]
) -> None:
    with pytest.raises(wa_tools.WhatsAppError):
        await call("whatsapp_react", to=CUSTOMER, message_id="wamid.X", emoji="this is no emoji")
    assert meta.seen == []


@pytest.mark.asyncio
async def test_mark_read_posts_the_status(meta: FakeMeta, call: Callable[..., Any]) -> None:
    meta.on("POST", f"/{PHONE_NUMBER_ID}/messages$", {"success": True})
    out = await call("whatsapp_mark_read", message_id="wamid.ABC")
    assert meta.messages() == [
        {"messaging_product": "whatsapp", "status": "read", "message_id": "wamid.ABC"}
    ]
    assert out == {"read": True, "message_id": "wamid.ABC"}


@pytest.mark.asyncio
async def test_a_new_login_closes_the_old_client(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    meta.on("POST", f"/{PHONE_NUMBER_ID}/messages$", {"success": True})
    await call("whatsapp_mark_read", message_id="wamid.A")
    (old,) = wa_tools._shared.values()
    old_http = old._http
    monkeypatch.setenv("WA_ACCESS_TOKEN", "another-token")
    await call("whatsapp_mark_read", message_id="wamid.B")
    assert old_http.is_closed
    assert old not in wa_tools._shared.values()
    await wa_tools.close()
    assert wa_tools._shared == {}


# --- get_media --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_media_returns_a_file(
    meta: FakeMeta, call: Callable[..., Any], wa_bridge: ModuleType
) -> None:
    url = "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=123"
    meta.on(
        "GET",
        r"/v21\.0/123",
        {"url": url, "mime_type": "image/jpeg", "file_size": 3, "id": "123"},
    )
    meta.on("GET", "lookaside.fbsbx.com", b"jpg")
    params = types.CallToolRequestParams(name="whatsapp_get_media", arguments={"media_id": "123"})
    result = await wa_bridge._on_call_tool(_NO_CTX, params)
    assert result.is_error is False
    details = json.loads(_text(result))
    assert details["mime_type"] == "image/jpeg"
    assert "url" not in details
    blob = result.content[1]
    assert isinstance(blob, types.EmbeddedResource)
    assert isinstance(blob.resource, types.BlobResourceContents)
    assert blob.resource.mime_type == "image/jpeg"
    assert str(blob.resource.uri).endswith(".jpg")
    assert meta.calls("GET", "lookaside")[0].headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.asyncio
async def test_get_media_refuses_non_meta_host_and_over_25mib(
    wa_tools: ModuleType, meta: FakeMeta, call: Callable[..., Any]
) -> None:
    meta.on(
        "GET",
        r"/v21\.0/111",
        {"url": "https://evil.example/x", "mime_type": "image/jpeg", "file_size": 3},
    )
    meta.on(
        "GET",
        r"/v21\.0/222",
        {
            "url": "https://lookaside.fbsbx.com/x",
            "mime_type": "video/mp4",
            "file_size": 25 * 1024 * 1024 + 1,
        },
    )
    with pytest.raises(wa_tools.WhatsAppError) as caught:
        await call("whatsapp_get_media", media_id="111")
    assert "evil.example" not in str(caught.value)
    with pytest.raises(wa_tools.WhatsAppError) as caught:
        await call("whatsapp_get_media", media_id="222")
    assert caught.value.code == "too_large"
    assert not meta.calls("GET", "evil.example")
    assert not meta.calls("GET", "lookaside")


# --- list_templates ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_templates_marks_only_approved_usable(
    meta: FakeMeta, call: Callable[..., Any]
) -> None:
    meta.on(
        "GET",
        f"/{WABA_ID}/message_templates",
        {
            "data": [
                {
                    "name": "order_update",
                    "language": "de",
                    "category": "UTILITY",
                    "status": "APPROVED",
                    "id": "1",
                    "components": [
                        {"type": "HEADER", "format": "TEXT", "text": "Order {{1}}"},
                        {"type": "BODY", "text": "Hi {{1}}, order {{2}} ships. {{1}}"},
                    ],
                },
                {
                    "name": "promo",
                    "language": "en",
                    "category": "MARKETING",
                    "status": "PENDING",
                    "components": [{"type": "BODY", "text": "Sale!"}],
                },
                {"name": "old", "language": "en", "category": "UTILITY", "status": "REJECTED"},
            ]
        },
    )
    out = await call("whatsapp_list_templates")
    assert out["templates"] == [
        {
            "name": "order_update",
            "language": "de",
            "category": "UTILITY",
            "status": "APPROVED",
            "body_parameters": 2,
            "usable": True,
        },
        {
            "name": "promo",
            "language": "en",
            "category": "MARKETING",
            "status": "PENDING",
            "body_parameters": 0,
            "usable": False,
        },
        {
            "name": "old",
            "language": "en",
            "category": "UTILITY",
            "status": "REJECTED",
            "body_parameters": 0,
            "usable": False,
        },
    ]
