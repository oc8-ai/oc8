from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    """Drop every cached `connector`/`mcp_bridge` module from sys.modules.

    Both names are generic -- after the package restructure every plugin ships
    a package called one of them (design §5.2) -- and sys.modules is keyed by
    NAME, not by path. Called SYMMETRICALLY around the import below: before,
    so a sibling plugin's cached copy cannot answer it; after, so nothing
    generic is left cached for anyone else. The "after" half is the
    load-bearing one -- `loader.import_entry_point` (Task 6's collision fix)
    only evicts modules IT ITSELF introduced, so a name left cached here makes
    a later `find_plugin`/`load_plugin` for gdrive_source or google_workspace
    silently hand back THIS plugin's code. Verified live. The module objects
    bound by the import block stay valid across the eviction.
    """
    for _stale in [
        n
        for n in sys.modules
        if n in {"connector", "mcp_bridge", "events"}
        or n.startswith(("connector.", "mcp_bridge.", "events."))
    ]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

from mcp_bridge import graph  # noqa: E402
from mcp_bridge.files import FileContent, upload_bytes_of  # noqa: E402
from mcp_bridge.tools.files import CALL_HANDLERS, TOOLS  # noqa: E402
from mcp_bridge.tools.powerpoint import CALL_HANDLERS as PPT  # noqa: E402
from mcp_bridge.tools.powerpoint import TOOLS as PPT_TOOLS  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

pytestmark = pytest.mark.asyncio


def test_declares_the_eight_files_tools() -> None:
    names = {t.name for t in TOOLS}
    assert names == {
        "files_list",
        "files_get_content",
        "files_download",
        "files_upload",
        "files_update_content",
        "files_delete",
        "files_search",
        "sites_list",
    }
    assert set(CALL_HANDLERS) == names


async def test_files_upload_puts_content_at_the_right_path(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_put(path: str, content: bytes) -> dict[str, Any]:
        captured["path"] = path
        captured["content"] = content
        return {"id": "f1"}

    monkeypatch.setattr(graph, "put_bytes", fake_put, raising=False)
    result = await CALL_HANDLERS["files_upload"](
        {"driveId": "d1", "path": "reports/q1.txt", "content": "hello"}
    )
    assert captured["path"] == "/drives/d1/root:/reports/q1.txt:/content"
    assert captured["content"] == b"hello"
    assert result == {"id": "f1"}


_PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def _route(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> list[str]:
    """graph.py's own clients through `handler`, every hop recorded."""
    hops: list[str] = []

    def recording(request: httpx.Request) -> httpx.Response:
        hops.append(str(request.url))
        return handler(request)

    real = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(recording)
        return real(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setenv("GRAPH_ACCESS_TOKEN", "graph-token")
    return hops


def _drive_item(**over: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": "f1",
        "name": "Q3 review.pptx",
        "size": 9,
        "file": {"mimeType": _PPTX},
        "webUrl": "https://contoso.sharepoint.com/Q3%20review.pptx",
        "eTag": '"{ETAG},3"',
        "lastModifiedDateTime": "2026-11-30T10:00:00Z",
    }
    item.update(over)
    return item


async def test_files_download_returns_the_file_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bytes follow `/content`'s 302 and come back as a `FileContent`:
    core keeps them as a run file, the model reads only the details."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/content"):
            return httpx.Response(302, headers={"Location": "https://contoso.sharepoint.com/dl?t=x"})
        if "sharepoint.com/dl" in url:
            return httpx.Response(200, content=b"PK\x03\x04deck")
        return httpx.Response(200, json=_drive_item())

    hops = _route(monkeypatch, handler)
    result = await CALL_HANDLERS["files_download"]({"driveId": "d1", "itemId": "f1"})

    assert isinstance(result, FileContent)
    assert result.data == b"PK\x03\x04deck"
    assert result.name == "Q3 review.pptx"
    assert result.mime_type == _PPTX
    assert result.details["id"] == "f1"
    assert result.details["driveId"] == "d1"
    assert result.details["eTag"] == '"{ETAG},3"'
    assert result.details["size"] == len(b"PK\x03\x04deck")
    assert "content_base64" not in str(result.details)
    assert hops[0].startswith("https://graph.microsoft.com/v1.0/drives/d1/items/f1?")
    assert hops[1] == "https://graph.microsoft.com/v1.0/drives/d1/items/f1/content"


async def test_files_download_refuses_a_file_over_25_mib_before_fetching_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_drive_item(size=30 * 1024 * 1024))

    hops = _route(monkeypatch, handler)
    with pytest.raises(RuntimeError) as exc:
        await CALL_HANDLERS["files_download"]({"driveId": "d1", "itemId": "f1"})
    assert "25 MB" in str(exc.value)
    assert not any(h.endswith("/content") for h in hops)


async def test_files_download_refuses_a_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        item = _drive_item(folder={"childCount": 2})
        item.pop("file")
        return httpx.Response(200, json=item)

    _route(monkeypatch, handler)
    with pytest.raises(RuntimeError) as exc:
        await CALL_HANDLERS["files_download"]({"driveId": "d1", "itemId": "f1"})
    assert "folder" in str(exc.value)


async def test_files_download_keeps_an_empty_file_and_a_name_of_only_a_slash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/content"):
            return httpx.Response(200, content=b"")
        return httpx.Response(200, json=_drive_item(name="/", size=0, file={}))

    _route(monkeypatch, handler)
    result = await CALL_HANDLERS["files_download"]({"driveId": "d1", "itemId": "f1"})
    assert isinstance(result, FileContent)
    assert result.data == b""
    assert "/" not in result.name and result.name
    assert result.mime_type == "application/octet-stream"


async def test_files_download_needs_both_ids() -> None:
    with pytest.raises(RuntimeError) as exc:
        await CALL_HANDLERS["files_download"]({"driveId": "d1"})
    assert "itemId" in str(exc.value)


# --- putting a file back --------------------------------------------------------


def _run_file(data: bytes, name: str = "Q3 review.pptx") -> dict[str, Any]:
    """A `file` argument as core resolves it before the call arrives."""
    import base64

    return {
        "file_id": "0f4c2a51-0000-4000-8000-000000000000",
        "name": name,
        "mime_type": _PPTX,
        "size": len(data),
        "content_base64": base64.b64encode(data).decode(),
    }


@pytest.mark.parametrize("tool", ["files_upload", "files_update_content"])
async def test_file_and_content_are_one_or_the_other(tool: str) -> None:
    args = {"driveId": "d1", "path": "a.pptx", "itemId": "i1"}
    with pytest.raises(RuntimeError, match="not both"):
        await CALL_HANDLERS[tool]({**args, "file": _run_file(b"x"), "content": "x"})
    with pytest.raises(RuntimeError, match="`file`"):
        await CALL_HANDLERS[tool](args)


def test_an_empty_content_beside_a_file_is_no_second_source() -> None:
    """A model fills every parameter it sees; `content: ""` next to `file`
    means it left `content` blank, and the file is uploaded."""
    data, name, _ = upload_bytes_of({"file": _run_file(b"deck"), "content": ""})
    assert (data, name) == (b"deck", "Q3 review.pptx")
    with pytest.raises(RuntimeError, match="not both"):
        upload_bytes_of({"file": _run_file(b"deck"), "content": " "})


def test_an_empty_content_and_no_file_is_refused() -> None:
    """A model that left both blank must not upload an empty file."""
    with pytest.raises(RuntimeError, match="`file`"):
        upload_bytes_of({"content": ""})


async def test_an_unresolved_file_is_refused() -> None:
    with pytest.raises(RuntimeError, match="unresolved"):
        await CALL_HANDLERS["files_update_content"](
            {"driveId": "d1", "itemId": "i1", "file": "/workspace/output/deck.pptx"}
        )


async def test_the_upload_tools_take_a_file_marked_for_core() -> None:
    for tool in [*TOOLS, *PPT_TOOLS]:
        if tool.name in {"files_upload", "files_update_content", "powerpoint_replace_file"}:
            props = tool.input_schema["properties"]
            assert props["file"]["x-oc8-file"] is True
            assert "content" in props
            assert "content" not in tool.input_schema["required"]
            assert "file" not in tool.input_schema["required"]


async def test_a_small_file_goes_in_one_put(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.read())
        return httpx.Response(200, json={"id": "i1", "name": "Q3 review.pptx"})

    hops = _route(monkeypatch, handler)
    result = await CALL_HANDLERS["files_update_content"](
        {"driveId": "d1", "itemId": "i1", "file": _run_file(b"PK\x03\x04deck")}
    )

    assert result == {"id": "i1", "name": "Q3 review.pptx"}
    assert hops == ["https://graph.microsoft.com/v1.0/drives/d1/items/i1/content"]
    assert bodies == [b"PK\x03\x04deck"]


def _session_handler(
    seen: list[tuple[str, str, dict[str, str], bytes]], *, fail_at: int | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = request.read()
        seen.append((request.method, url, dict(request.headers), body))
        if url.endswith("/createUploadSession"):
            return httpx.Response(
                200, json={"uploadUrl": "https://contoso.sharepoint.com/upload?tempauth=t"}
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        start, rest = request.headers["content-range"].removeprefix("bytes ").split("-")
        end, total = (int(n) for n in rest.split("/"))
        if fail_at is not None and int(start) >= fail_at:
            return httpx.Response(500, text="boom")
        if end + 1 == total:
            return httpx.Response(201, json={"id": "i9", "size": total})
        return httpx.Response(202, json={"nextExpectedRanges": [f"{end + 1}-"]})

    return handler


async def test_a_large_file_goes_through_an_upload_session_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deck = bytes(range(256)) * (6 * 1024 * 4)  # 6 MiB
    seen: list[tuple[str, str, dict[str, str], bytes]] = []
    _route(monkeypatch, _session_handler(seen))

    result = await CALL_HANDLERS["files_upload"](
        {"driveId": "d1", "path": "Reports/Q3 review.pptx", "file": _run_file(deck)}
    )

    assert result == {"id": "i9", "size": len(deck)}
    method, url, headers, body = seen[0]
    assert (method, url) == (
        "POST",
        "https://graph.microsoft.com/v1.0/drives/d1/root:/Reports/Q3%20review.pptx:"
        "/createUploadSession",
    )
    assert headers["authorization"] == "Bearer graph-token"
    assert b"replace" in body
    puts = seen[1:]
    upload_url = "https://contoso.sharepoint.com/upload"
    assert all(m == "PUT" and u.startswith(upload_url) for m, u, _, _ in puts)
    # The pre-authenticated upload URL never gets the Graph token.
    assert all("authorization" not in h for _, _, h, _ in puts)
    ranges = [h["content-range"] for _, _, h, _ in puts]
    chunk = 10 * 320 * 1024
    assert ranges == [
        f"bytes 0-{chunk - 1}/{len(deck)}",
        f"bytes {chunk}-{len(deck) - 1}/{len(deck)}",
    ]
    assert len(puts[0][3]) % (320 * 1024) == 0
    assert b"".join(b for _, _, _, b in puts) == deck


async def test_a_large_replacement_opens_its_session_on_the_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deck = b"\x01" * (5 * 1024 * 1024)
    seen: list[tuple[str, str, dict[str, str], bytes]] = []
    _route(monkeypatch, _session_handler(seen))

    await PPT["powerpoint_replace_file"]({"driveId": "d1", "itemId": "i1", "file": _run_file(deck)})

    assert seen[0][1] == "https://graph.microsoft.com/v1.0/drives/d1/items/i1/createUploadSession"
    assert b"".join(b for m, _, _, b in seen[1:] if m == "PUT") == deck


async def test_a_failed_range_cancels_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    deck = b"\x02" * (6 * 1024 * 1024)
    seen: list[tuple[str, str, dict[str, str], bytes]] = []
    _route(monkeypatch, _session_handler(seen, fail_at=1))

    with pytest.raises(RuntimeError, match="500"):
        await CALL_HANDLERS["files_update_content"](
            {"driveId": "d1", "itemId": "i1", "file": _run_file(deck)}
        )

    method, url, headers, _ = seen[-1]
    assert (method, url) == ("DELETE", "https://contoso.sharepoint.com/upload?tempauth=t")
    assert "authorization" not in headers


async def test_an_upload_session_never_confirmed_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/createUploadSession"):
            return httpx.Response(
                200, json={"uploadUrl": "https://contoso.sharepoint.com/upload?tempauth=t"}
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(202, json={"nextExpectedRanges": []})

    seen = _route(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="did not confirm"):
        await CALL_HANDLERS["files_update_content"](
            {"driveId": "d1", "itemId": "i1", "file": _run_file(b"\x02" * (6 * 1024 * 1024))}
        )
    assert seen[-1] == "https://contoso.sharepoint.com/upload?tempauth=t"


async def test_files_upload_says_it_replaces_what_is_at_the_path() -> None:
    (upload,) = [t for t in TOOLS if t.name == "files_upload"]
    assert "replaced" in (upload.description or "")
    assert "files_update_content" in (upload.description or "")
