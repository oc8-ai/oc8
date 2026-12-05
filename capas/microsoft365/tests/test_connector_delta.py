"""The connector's change stream: `/drives/{id}/root/delta`, per configured drive.

Graph and SharePoint REST are faked with an httpx MockTransport. Item shapes
follow Graph's documented `driveItem` delta answers: folders and the root carry
`folder`, removed items `deleted`, files `file.hashes.quickXorHash` and `cTag`.
"""

from __future__ import annotations

import base64
import dataclasses
import gc
import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from oc8.knowledge.connectors.base import (
    ConnectorError,
    DocumentAccess,
    RawDocument,
    ResyncRequired,
    SourceChange,
    SyncToken,
)
from oc8.oauth import http as oauth_http

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    """Generic package names are shared by every plugin; see test_connector.py."""
    for _stale in [
        n
        for n in sys.modules
        if n in {"connector", "mcp_bridge", "events"}
        or n.startswith(("connector.", "mcp_bridge.", "events."))
    ]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

import connector.connector as connector_module  # noqa: E402
from connector.connector import Microsoft365FilesConnector  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

pytestmark = pytest.mark.asyncio

GRAPH = "https://graph.microsoft.com/v1.0"
TID = "11111111-1111-1111-1111-111111111111"
ALICE = "aaaaaaaa-0000-0000-0000-000000000001"
DELTA_LINK = f"{GRAPH}/drives/d1/root/delta?token=next-1"


def _jwt(claims: dict[str, Any]) -> str:
    def part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


class FakeAuth:
    async def token(self, scope: str | None = None) -> str:
        return _jwt({"tid": TID}) if scope is None else f"token-for:{scope}"

    async def secret(self, ref: str) -> str:
        raise AssertionError(ref)

    async def credential(self, credential_id: str, field_key: str) -> str:
        raise AssertionError(credential_id)


@pytest.fixture
def graph() -> Iterator[Callable[[Callable[[httpx.Request], httpx.Response]], list[str]]]:
    calls: list[str] = []

    def install(handler: Callable[[httpx.Request], httpx.Response]) -> list[str]:
        def record(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return handler(request)

        oauth_http.set_transport_override(httpx.MockTransport(record))
        return calls

    yield install
    oauth_http.set_transport_override(None)


def _file(item_id: str, name: str, *, qx: str | None = "qx-1", drive: str = "d1") -> dict[str, Any]:
    file: dict[str, Any] = {"mimeType": "text/plain"}
    if qx is not None:
        file["hashes"] = {"quickXorHash": qx}
    return {
        "id": item_id,
        "name": name,
        "cTag": f"ctag-{item_id}",
        "file": file,
        "parentReference": {"driveId": drive, "id": "parent"},
    }


def _serve(delta_pages: dict[str, dict[str, Any]]) -> Callable[[httpx.Request], httpx.Response]:
    """Delta pages by URL; every file reads as `text of <id>`, every item is
    granted to Alice."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in delta_pages:
            return httpx.Response(200, json=delta_pages[url])
        if url.endswith("/permissions"):
            return httpx.Response(200, json={"value": [{"grantedToV2": {"user": {"id": ALICE}}}]})
        if url.endswith("/content"):
            item = url.rsplit("/items/", 1)[1].split("/")[0]
            return httpx.Response(200, content=f"text of {item}".encode())
        return httpx.Response(404, json={"error": {"code": "itemNotFound", "url": url}})

    return handler


async def _read(stream: Any) -> list[SourceChange | SyncToken]:
    """The stream with every file read, as core reads one it will ingest:
    while the stream waits at that change."""
    out: list[SourceChange | SyncToken] = []
    async for item in stream:
        if isinstance(item, SourceChange) and item.load is not None:
            item = dataclasses.replace(item, document=await item.load(), load=None)
        out.append(item)
    return out


async def _drain(
    connector: Microsoft365FilesConnector, config: dict[str, Any], cursor: dict[str, Any] | None
) -> list[SourceChange | SyncToken]:
    return await _read(connector.changes(config, cursor, FakeAuth()))


async def test_connector_declares_access_and_its_content_limit() -> None:
    c = Microsoft365FilesConnector()
    assert c.carries_access is True
    assert c.content_limit({"maxFiles": 7}) == 7
    assert c.content_limit({}) == 100


async def test_delta_reads_subfolders(graph: Any) -> None:
    root = {"id": "root", "name": "root", "root": {}, "folder": {"childCount": 1}}
    sub = {"id": "sub", "name": "Reports", "folder": {"childCount": 1}}
    nested = _file("f1", "q3.txt", qx="qx-f1")
    nested["parentReference"]["path"] = "/drive/root:/Reports"
    gone = {"id": "f9", "deleted": {"state": "deleted"}, "parentReference": {"driveId": "d1"}}
    elsewhere = _file("x1", "other.txt", drive="d2")
    notebook = {"id": "nb", "name": "Notes", "package": {"type": "oneNote"}}
    graph(
        _serve(
            {
                f"{GRAPH}/drives/d1/root/delta": {
                    "value": [root, sub, nested, gone, elsewhere, notebook],
                    "@odata.deltaLink": DELTA_LINK,
                }
            }
        )
    )

    items = await _drain(Microsoft365FilesConnector(), {"driveIds": ["d1"]}, None)

    assert [type(i).__name__ for i in items] == ["SourceChange", "SourceChange", "SyncToken"]
    content, deleted = items[0], items[1]
    assert isinstance(content, SourceChange) and isinstance(deleted, SourceChange)
    assert content.kind == "content"
    assert content.source_uri == f"{GRAPH}/drives/d1/items/f1"
    doc = content.document
    assert isinstance(doc, RawDocument)
    assert doc.source_uri == content.source_uri
    assert doc.content == "text of f1"
    assert doc.content_hash == "qx:qx-f1"
    assert doc.access == DocumentAccess(frozenset({f"ms:user:{ALICE}"}), complete=True)
    assert deleted == SourceChange(kind="deleted", source_uri=f"{GRAPH}/drives/d1/items/f9")


async def test_delta_link_is_returned_as_the_sync_token(graph: Any) -> None:
    page2 = f"{GRAPH}/drives/d1/root/delta?token=page-2"
    calls = graph(
        _serve(
            {
                f"{GRAPH}/drives/d1/root/delta": {
                    "value": [_file("f1", "a.txt")],
                    "@odata.nextLink": page2,
                },
                page2: {"value": [_file("f2", "b.txt")], "@odata.deltaLink": DELTA_LINK},
                DELTA_LINK: {
                    "value": [],
                    "@odata.deltaLink": f"{GRAPH}/drives/d1/root/delta?token=next-2",
                },
            }
        )
    )
    c = Microsoft365FilesConnector()

    first = await _drain(c, {"driveIds": ["d1"]}, None)
    assert [i.source_uri for i in first if isinstance(i, SourceChange)] == [
        f"{GRAPH}/drives/d1/items/f1",
        f"{GRAPH}/drives/d1/items/f2",
    ]
    token = first[-1]
    assert token == SyncToken({"deltaLinks": {"d1": DELTA_LINK}})

    # The next stream starts where the last one ended, and nothing changed.
    calls.clear()
    second = await _drain(c, {"driveIds": ["d1"]}, {"hashes": [], "sync": token.value})
    assert second == [
        SyncToken({"deltaLinks": {"d1": f"{GRAPH}/drives/d1/root/delta?token=next-2"}})
    ]
    assert calls == [DELTA_LINK]


async def test_gone_raises_resync_required(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(410, json={"error": {"code": "resyncRequired"}})

    graph(handler)
    with pytest.raises(ResyncRequired):
        await _drain(
            Microsoft365FilesConnector(),
            {"driveIds": ["d1"]},
            {"sync": {"deltaLinks": {"d1": DELTA_LINK}}},
        )


async def test_a_resync_error_code_raises_resync_required(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": "resyncChangesApplyDifferences"}})

    graph(handler)
    with pytest.raises(ResyncRequired):
        await _drain(
            Microsoft365FilesConnector(),
            {"driveIds": ["d1"]},
            {"sync": {"deltaLinks": {"d1": DELTA_LINK}}},
        )


async def test_a_stored_link_off_graph_is_never_followed(graph: Any) -> None:
    calls = graph(_serve({}))
    with pytest.raises(ResyncRequired):
        await _drain(
            Microsoft365FilesConnector(),
            {"driveIds": ["d1"]},
            {"sync": {"deltaLinks": {"d1": "https://evil.example/steal"}}},
        )
    assert calls == []


async def test_content_hash_falls_back_to_the_ctag(graph: Any) -> None:
    graph(
        _serve(
            {
                f"{GRAPH}/drives/d1/root/delta": {
                    "value": [_file("f1", "a.txt", qx=None)],
                    "@odata.deltaLink": DELTA_LINK,
                }
            }
        )
    )
    items = await _drain(Microsoft365FilesConnector(), {"driveIds": ["d1"]}, None)
    change = items[0]
    assert isinstance(change, SourceChange) and change.document is not None
    assert change.document.content_hash == "ctag:ctag-f1"


async def test_a_failed_permission_read_hides_the_file_and_is_reported(graph: Any) -> None:
    pages = {
        f"{GRAPH}/drives/d1/root/delta": {
            "value": [_file("f1", "a.txt")],
            "@odata.deltaLink": DELTA_LINK,
        }
    }
    serve = _serve(pages)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/permissions"):
            return httpx.Response(500, json={"error": {"code": "generalException"}})
        return serve(request)

    graph(handler)
    c = Microsoft365FilesConnector()
    auth = FakeAuth()
    items = await _read(c.changes({"driveIds": ["d1"]}, None, auth))
    change = items[0]
    assert isinstance(change, SourceChange) and change.document is not None
    assert change.document.access == DocumentAccess(frozenset(), complete=False)
    assert c.access_gaps(auth) == {"permission_read_failed": 1}
    assert c.access_gaps(FakeAuth()) == {}


async def test_fetch_is_recursive_and_carries_access_and_the_same_hash(graph: Any) -> None:
    nested = _file("f1", "q3.txt", qx="qx-f1")
    graph(
        _serve(
            {
                f"{GRAPH}/drives/d1/root/delta": {
                    "value": [{"id": "sub", "folder": {}}, nested],
                    "@odata.deltaLink": DELTA_LINK,
                }
            }
        )
    )
    c = Microsoft365FilesConnector()
    docs = [d async for d in c.fetch({"driveIds": ["d1"]}, None, FakeAuth())]
    assert [(d.source_uri, d.content_hash) for d in docs] == [
        (f"{GRAPH}/drives/d1/items/f1", "qx:qx-f1")
    ]
    assert docs[0].access == DocumentAccess(frozenset({f"ms:user:{ALICE}"}), complete=True)

    # A version the cursor already holds is not downloaded again.
    skipped = [d async for d in c.fetch({"driveIds": ["d1"]}, {"hashes": ["qx:qx-f1"]}, FakeAuth())]
    assert skipped == []


async def test_removing_a_drive_requires_a_resync(graph: Any) -> None:
    """Only a full pass, whose listing no longer holds the drive, removes the
    documents of a drive that left the source."""
    calls = graph(_serve({}))
    with pytest.raises(ResyncRequired):
        await _drain(
            Microsoft365FilesConnector(),
            {"driveIds": ["d1"]},
            {"sync": {"deltaLinks": {"d1": DELTA_LINK, "d2": f"{GRAPH}/drives/d2/root/delta?t=1"}}},
        )
    assert calls == []


async def test_an_added_drive_starts_from_the_beginning_without_a_resync(graph: Any) -> None:
    d2_link = f"{GRAPH}/drives/d2/root/delta?token=d2-1"
    calls = graph(
        _serve(
            {
                DELTA_LINK: {"value": [], "@odata.deltaLink": DELTA_LINK},
                f"{GRAPH}/drives/d2/root/delta": {
                    "value": [_file("f1", "new.txt", drive="d2")],
                    "@odata.deltaLink": d2_link,
                },
            }
        )
    )
    items = await _drain(
        Microsoft365FilesConnector(),
        {"driveIds": ["d1", "d2"]},
        {"sync": {"deltaLinks": {"d1": DELTA_LINK}}},
    )
    assert [i.source_uri for i in items if isinstance(i, SourceChange)] == [
        f"{GRAPH}/drives/d2/items/f1"
    ]
    assert items[-1] == SyncToken({"deltaLinks": {"d1": DELTA_LINK, "d2": d2_link}})
    assert calls[:2] == [DELTA_LINK, f"{GRAPH}/drives/d2/root/delta"]


async def test_a_run_is_forgotten_with_its_auth(graph: Any) -> None:
    graph(
        _serve(
            {
                f"{GRAPH}/drives/d1/root/delta": {
                    "value": [_file("f1", "a.txt")],
                    "@odata.deltaLink": DELTA_LINK,
                }
            }
        )
    )
    c = Microsoft365FilesConnector()
    auth = FakeAuth()
    items = await _read(c.changes({"driveIds": ["d1"]}, None, auth))
    assert items and auth in connector_module._RUNS
    before = len(connector_module._RUNS)
    del auth, items
    gc.collect()
    assert len(connector_module._RUNS) == before - 1


async def test_an_undownloadable_file_does_not_hold_the_stream(graph: Any) -> None:
    pages = {
        f"{GRAPH}/drives/d1/root/delta": {
            "value": [_file("gone", "gone.txt", qx="qx-gone"), _file("f2", "b.txt", qx="qx-f2")],
            "@odata.deltaLink": DELTA_LINK,
        }
    }
    serve = _serve(pages)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/items/gone/content"):
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        return serve(request)

    graph(handler)
    items = await _drain(Microsoft365FilesConnector(), {"driveIds": ["d1"]}, None)
    docs = [i.document for i in items if isinstance(i, SourceChange)]
    assert [(d.source_uri, d.content, d.content_hash) for d in docs if d] == [
        (f"{GRAPH}/drives/d1/items/gone", "", "qx:qx-gone"),
        (f"{GRAPH}/drives/d1/items/f2", "text of f2", "qx:qx-f2"),
    ]
    assert all(d is not None and d.access is not None for d in docs)
    assert items[-1] == SyncToken({"deltaLinks": {"d1": DELTA_LINK}})


@pytest.mark.parametrize("status", [401, 429, 500, 503])
async def test_a_transient_download_failure_aborts_the_stream(graph: Any, status: int) -> None:
    serve = _serve(
        {
            f"{GRAPH}/drives/d1/root/delta": {
                "value": [_file("f1", "a.txt")],
                "@odata.deltaLink": DELTA_LINK,
            }
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/content"):
            return httpx.Response(status, json={"error": {"code": "x"}})
        return serve(request)

    graph(handler)
    with pytest.raises(ConnectorError):
        await _drain(Microsoft365FilesConnector(), {"driveIds": ["d1"]}, None)


async def test_a_file_is_read_only_when_core_asks(graph: Any) -> None:
    """The stream names each file's version; its content and permissions are
    read by `load`, which core calls only for a version it will ingest."""
    calls = graph(
        _serve(
            {
                f"{GRAPH}/drives/d1/root/delta": {
                    "value": [_file("f1", "a.txt", qx="qx-f1"), _file("f2", "b.txt", qx="qx-f2")],
                    "@odata.deltaLink": DELTA_LINK,
                }
            }
        )
    )
    c = Microsoft365FilesConnector()
    auth = FakeAuth()  # core holds the run's context for the whole sync
    items = [i async for i in c.changes({"driveIds": ["d1"]}, None, auth)]

    changes = [i for i in items if isinstance(i, SourceChange)]
    assert [(i.source_uri, i.content_hash, i.document) for i in changes] == [
        (f"{GRAPH}/drives/d1/items/f1", "qx:qx-f1", None),
        (f"{GRAPH}/drives/d1/items/f2", "qx:qx-f2", None),
    ]
    assert calls == [f"{GRAPH}/drives/d1/root/delta"]

    load = changes[1].load
    assert load is not None
    doc = await load()
    assert doc is not None and doc.content == "text of f2" and doc.content_hash == "qx:qx-f2"
    assert calls[1:] == [
        f"{GRAPH}/drives/d1/items/f2/content",
        f"{GRAPH}/drives/d1/items/f2/permissions",
    ]


async def test_a_file_type_never_ingested_is_not_offered(graph: Any) -> None:
    image = _file("img", "photo.png")
    image["file"]["mimeType"] = "image/png"
    graph(
        _serve(
            {
                f"{GRAPH}/drives/d1/root/delta": {
                    "value": [image],
                    "@odata.deltaLink": DELTA_LINK,
                }
            }
        )
    )
    items = await _drain(Microsoft365FilesConnector(), {"driveIds": ["d1"]}, None)
    assert items == [SyncToken({"deltaLinks": {"d1": DELTA_LINK}})]
