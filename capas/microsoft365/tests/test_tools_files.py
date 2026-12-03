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
from mcp_bridge.files import FileContent  # noqa: E402
from mcp_bridge.tools.files import CALL_HANDLERS, TOOLS  # noqa: E402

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
