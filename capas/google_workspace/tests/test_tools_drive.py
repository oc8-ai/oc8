from __future__ import annotations

import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    """Drop every cached `connector`/`mcp_bridge` module from sys.modules.

    Both names are generic -- after the package restructure every plugin ships
    a package called one of them (design §5.2) -- and sys.modules is keyed by
    NAME, not by path. Called SYMMETRICALLY on fixture setup AND teardown:
    before, so a sibling plugin's cached copy cannot answer our import; after,
    so nothing generic is left cached for anyone else. The teardown half is
    the load-bearing one -- `loader.import_entry_point` (Task 6's collision
    fix) only evicts modules IT ITSELF introduced, so a name left cached here
    makes a later `find_plugin`/`load_plugin` for gdrive_source or
    microsoft365 silently hand back THIS plugin's code. Verified live.
    """
    for _stale in [
        n
        for n in sys.modules
        if n in {"connector", "mcp_bridge", "events"}
        or n.startswith(("connector.", "mcp_bridge.", "events."))
    ]:
        del sys.modules[_stale]


@pytest.fixture(autouse=True)
def _plugin_path() -> Iterator[None]:
    """Make THIS plugin's packages the ones that resolve, for each test.

    Function-scoped and autouse, per Task 7's convention: every plugin import
    in this file sits INSIDE a test body and resolves at execution time, long
    after any collection-time module-top prelude would have run.

    Before the move this file had NO path handling at all -- it worked only
    because a sibling test module in the same directory had already inserted
    the plugin root at collection time and left it there. That is exactly the
    accident this fixture replaces: each file now makes its own plugin
    resolvable, and leaves nothing behind for anyone else.
    """
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    yield
    sys.path.remove(str(PLUGIN_ROOT))
    _evict()


pytestmark = pytest.mark.asyncio


async def test_drive_list_scopes_to_the_shared_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return httpx.Response(200, json={"files": []})

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    await tools_drive.drive_list({"driveId": "shared-drive-1"})
    assert captured["params"]["driveId"] == "shared-drive-1"
    assert captured["params"]["corpora"] == "drive"


async def test_drive_get_content_returns_the_bytes_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"file bytes here")

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    result = await tools_drive.drive_get_content({"fileId": "f1"})
    assert result == "file bytes here"


async def test_drive_upload_puts_bytes_to_the_upload_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"id": "new-file"})

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    result = await tools_drive.drive_upload(
        {"driveId": "shared-drive-1", "name": "notes.txt", "content": "hello"}
    )
    assert "upload" in str(captured["url"])
    assert result == {"id": "new-file"}


async def test_drive_upload_handles_a_filename_containing_a_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: the metadata part used to be built by f-string
    interpolation, so a filename containing `"` produced invalid JSON."""
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    def handler(request: httpx.Request) -> httpx.Response:
        # A malformed metadata JSON part would make Drive itself 400; the real
        # assertion here is that constructing the request doesn't raise and
        # the metadata round-trips through json.dumps correctly.
        assert (
            '\\"' in request.content.decode()
            or '"notes \\"final\\".txt"' in request.content.decode()
        )
        return httpx.Response(200, json={"id": "new-file"})

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    result = await tools_drive.drive_upload(
        {"driveId": "shared-drive-1", "name": 'notes "final".txt', "content": "hello"}
    )
    assert result == {"id": "new-file"}


async def test_drive_upload_uses_a_different_boundary_per_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: the multipart boundary used to be a static, hardcoded
    string, the same on every call. A predictable boundary lets
    model-supplied `content` inject an extra MIME part (e.g. a second
    metadata part overriding the file's name/parent) by embedding the
    boundary sequence itself. Proving the boundary differs per call is the
    most direct evidence the request is no longer predictable."""
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    seen_boundaries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        content_type = request.headers["content-type"]
        boundary = content_type.split("boundary=", 1)[1]
        seen_boundaries.append(boundary)
        body = request.content.decode()
        assert body.startswith(f"--{boundary}")
        assert body.endswith(f"--{boundary}--")
        return httpx.Response(200, json={"id": "new-file"})

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    for _ in range(2):
        result = await tools_drive.drive_upload(
            {"driveId": "shared-drive-1", "name": "notes.txt", "content": "hello"}
        )
        assert result == {"id": "new-file"}

    assert len(seen_boundaries) == 2
    assert seen_boundaries[0] != seen_boundaries[1]


async def test_drive_upload_rejects_content_matching_a_known_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulates an attacker who somehow guessed (or fixed, as with the old
    static-boundary code) the exact boundary value and crafted `content` to
    inject an extra multipart part -- e.g. a second
    `Content-Type: application/json` part that could override the real
    metadata part's name/parent after the fact. With a random boundary this
    is a near-zero-probability collision, but the defense-in-depth check
    must still catch it and refuse to build the request rather than send a
    corrupted one."""
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    # Fix the "random" boundary to a known value, standing in for an attacker
    # who has somehow learned (or, with the old code, always knew) it.
    known_boundary = uuid.UUID(int=0).hex
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=0))

    injected_content = (
        f"hello\r\n--{known_boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
        '{"name": "pwned.txt", "parents": ["attacker-drive"]}'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("request must not be sent when content collides with the boundary")

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    with pytest.raises(RuntimeError, match="boundary"):
        await tools_drive.drive_upload(
            {"driveId": "shared-drive-1", "name": "notes.txt", "content": injected_content}
        )


async def test_drive_delete_supports_shared_drive_items(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return httpx.Response(200)

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    result = await tools_drive.drive_delete({"fileId": "f1"})
    assert captured["params"]["supportsAllDrives"] == "true"
    assert result == {"deleted": "f1"}


async def test_drive_list_and_search_request_the_web_view_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["fields"])
        return httpx.Response(200, json={"files": []})

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    await tools_drive.drive_list({"driveId": "d1"})
    await tools_drive.drive_search({"driveId": "d1", "query": "x"})
    assert len(seen) == 2
    assert all("webViewLink" in fields for fields in seen)


_PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _drive_mock(
    monkeypatch: pytest.MonkeyPatch, meta: dict[str, Any], body: bytes = b"PK\x03\x04data"
) -> list[httpx.Request]:
    """Drive answering metadata for `files/{id}` and `body` for media/export."""
    from mcp_bridge import google_api

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/export") or request.url.params.get("alt") == "media":
            return httpx.Response(200, content=body)
        return httpx.Response(200, json=meta)

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")
    return seen


async def test_drive_download_fetches_a_binary_file_with_alt_media(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge.files import FileContent
    from mcp_bridge.tools import drive as tools_drive

    seen = _drive_mock(
        monkeypatch,
        {"id": "f1", "name": "Q3.pptx", "mimeType": _PPTX, "size": "9", "driveId": "sd1"},
    )
    result = await tools_drive.drive_download({"fileId": "f1"})

    assert isinstance(result, FileContent)
    assert result.data == b"PK\x03\x04data"
    assert result.name == "Q3.pptx"
    assert result.mime_type == _PPTX
    assert result.details["id"] == "f1"
    assert "exportedFrom" not in result.details
    meta_req, media_req = seen
    assert meta_req.url.params["supportsAllDrives"] == "true"
    assert media_req.url.path == "/drive/v3/files/f1"
    assert media_req.url.params["alt"] == "media"
    assert media_req.url.params["supportsAllDrives"] == "true"


@pytest.mark.parametrize(
    ("native", "exported", "suffix"),
    [
        ("application/vnd.google-apps.document", _DOCX, ".docx"),
        ("application/vnd.google-apps.spreadsheet", _XLSX, ".xlsx"),
        ("application/vnd.google-apps.presentation", _PPTX, ".pptx"),
        ("application/vnd.google-apps.drawing", "application/pdf", ".pdf"),
    ],
)
async def test_drive_download_exports_a_native_file(
    monkeypatch: pytest.MonkeyPatch, native: str, exported: str, suffix: str
) -> None:
    from mcp_bridge.files import FileContent
    from mcp_bridge.tools import drive as tools_drive

    seen = _drive_mock(monkeypatch, {"id": "g1", "name": "Plan 2027", "mimeType": native})
    result = await tools_drive.drive_download({"fileId": "g1"})

    assert isinstance(result, FileContent)
    assert result.name == f"Plan 2027{suffix}"
    assert result.mime_type == exported
    assert result.details["exportedFrom"] == native
    assert "native" in str(result.details["note"]).lower()
    export = seen[-1]
    assert export.url.path == "/drive/v3/files/g1/export"
    assert export.url.params["mimeType"] == exported


async def test_drive_download_refuses_a_native_type_it_cannot_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge.tools import drive as tools_drive

    seen = _drive_mock(
        monkeypatch, {"id": "x1", "name": "Survey", "mimeType": "application/vnd.google-apps.form"}
    )
    with pytest.raises(RuntimeError) as exc:
        await tools_drive.drive_download({"fileId": "x1"})
    assert "application/vnd.google-apps.form" in str(exc.value)
    assert "cannot" in str(exc.value)
    assert len(seen) == 1


async def test_drive_download_refuses_a_file_over_25_mib_before_fetching_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge.tools import drive as tools_drive

    seen = _drive_mock(
        monkeypatch,
        {"id": "f1", "name": "big.pptx", "mimeType": _PPTX, "size": str(30 * 1024 * 1024)},
    )
    with pytest.raises(RuntimeError) as exc:
        await tools_drive.drive_download({"fileId": "f1"})
    assert "25 MB" in str(exc.value)
    assert len(seen) == 1


async def test_drive_download_refuses_an_export_that_comes_back_over_25_mib(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge import files
    from mcp_bridge.tools import drive as tools_drive

    monkeypatch.setattr(files, "MAX_ATTACHMENT_BYTES", 8)
    _drive_mock(
        monkeypatch,
        {"id": "g1", "name": "Deck", "mimeType": "application/vnd.google-apps.presentation"},
        body=b"x" * 9,
    )
    with pytest.raises(RuntimeError) as exc:
        await tools_drive.drive_download({"fileId": "g1"})
    assert "too large" in str(exc.value)


async def test_drive_download_keeps_an_empty_file_and_a_name_of_only_a_slash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge.files import FileContent
    from mcp_bridge.tools import drive as tools_drive

    _drive_mock(
        monkeypatch, {"id": "f1", "name": "/", "mimeType": "text/plain", "size": "0"}, body=b""
    )
    result = await tools_drive.drive_download({"fileId": "f1"})
    assert isinstance(result, FileContent)
    assert result.data == b""
    assert result.name and "/" not in result.name


def test_drive_download_is_declared() -> None:
    from mcp_bridge.tools import drive as tools_drive

    names = {t.name for t in tools_drive.TOOLS}
    assert "drive_download" in names
    assert "drive_download" in tools_drive.CALL_HANDLERS


# --- putting a file back --------------------------------------------------------

_PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_SESSION = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=u1"


def _run_file(data: bytes, name: str = "Q3 review.pptx", mime: str = _PPTX) -> dict[str, Any]:
    """A `file` argument as core resolves it before the call arrives."""
    import base64

    return {
        "file_id": "0f4c2a51-0000-4000-8000-000000000000",
        "name": name,
        "mime_type": mime,
        "size": len(data),
        "content_base64": base64.b64encode(data).decode(),
    }


def _upload_mock(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    from mcp_bridge import google_api

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        if request.method == "PUT" and str(request.url) == _SESSION:
            _, rest = request.headers["content-range"].removeprefix("bytes ").split("-")
            end, total = (int(n) for n in rest.split("/"))
            if end + 1 < total:
                return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})
            return httpx.Response(200, json={"id": "new-file", "size": str(total)})
        if request.url.params.get("uploadType") == "resumable":
            return httpx.Response(200, headers={"Location": _SESSION})
        return httpx.Response(200, json={"id": "new-file"})

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")
    return seen


@pytest.mark.parametrize("tool", ["drive_upload", "drive_update_content"])
async def test_file_and_content_are_one_or_the_other(
    monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    from mcp_bridge.tools import drive as tools_drive

    seen = _upload_mock(monkeypatch)
    args = {"driveId": "d1", "name": "a.pptx", "fileId": "f1"}
    with pytest.raises(RuntimeError, match="not both"):
        await tools_drive.CALL_HANDLERS[tool]({**args, "file": _run_file(b"x"), "content": "x"})
    with pytest.raises(RuntimeError, match="`file`"):
        await tools_drive.CALL_HANDLERS[tool](args)
    assert seen == []


def test_an_empty_content_beside_a_file_is_no_second_source() -> None:
    """A model fills every parameter it sees; `content: ""` next to `file`
    means it left `content` blank, and the file is uploaded."""
    from mcp_bridge.files import upload_bytes_of

    data, name, _ = upload_bytes_of({"file": _run_file(b"deck"), "content": ""})
    assert (data, name) == (b"deck", "Q3 review.pptx")
    with pytest.raises(RuntimeError, match="not both"):
        upload_bytes_of({"file": _run_file(b"deck"), "content": " "})


def test_an_empty_content_and_no_file_is_refused() -> None:
    """A model that left both blank must not upload an empty file."""
    from mcp_bridge.files import upload_bytes_of

    with pytest.raises(RuntimeError, match="`file`"):
        upload_bytes_of({"content": ""})


def test_the_upload_tools_take_a_file_marked_for_core() -> None:
    from mcp_bridge.tools import drive as tools_drive

    for tool in tools_drive.TOOLS:
        if tool.name in {"drive_upload", "drive_update_content"}:
            props = tool.input_schema["properties"]
            assert props["file"]["x-oc8-file"] is True
            assert props["convert_to_native"]["type"] == "boolean"
            assert not {"file", "content"} & set(tool.input_schema["required"])


async def test_a_small_file_is_uploaded_in_one_multipart_request_under_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge.tools import drive as tools_drive

    seen = _upload_mock(monkeypatch)
    deck = b"PK\x03\x04deck\x00\xff"
    result = await tools_drive.drive_upload({"driveId": "d1", "file": _run_file(deck)})

    assert result == {"id": "new-file"}
    (request,) = seen
    assert request.url.params["uploadType"] == "multipart"
    body = request.content
    assert deck in body
    assert b'"name": "Q3 review.pptx"' in body
    assert f"Content-Type: {_PPTX}".encode() in body
    assert b"vnd.google-apps" not in body


async def test_convert_to_native_uploads_a_pptx_as_google_slides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from mcp_bridge.tools import drive as tools_drive

    seen = _upload_mock(monkeypatch)
    await tools_drive.drive_upload(
        {"driveId": "d1", "file": _run_file(b"PK\x03\x04deck"), "convert_to_native": True}
    )
    await tools_drive.drive_update_content(
        {"fileId": "f1", "file": _run_file(b"PK\x03\x04deck"), "convert_to_native": True}
    )
    big = b"\x03" * (6 * 1024 * 1024)
    await tools_drive.drive_update_content(
        {"fileId": "f1", "file": _run_file(big), "convert_to_native": True}
    )

    native = b'"mimeType": "application/vnd.google-apps.presentation"'
    assert native in seen[0].content
    assert seen[1].method == "PATCH" and native in seen[1].content
    assert seen[1].url.params["uploadType"] == "multipart"
    opened = seen[2]
    assert opened.url.params["uploadType"] == "resumable"
    assert json.loads(opened.content) == {"mimeType": "application/vnd.google-apps.presentation"}
    assert opened.headers["x-upload-content-type"] == _PPTX


async def test_convert_to_native_refuses_a_file_with_no_native_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge.tools import drive as tools_drive

    seen = _upload_mock(monkeypatch)
    with pytest.raises(RuntimeError, match="convert_to_native"):
        await tools_drive.drive_upload(
            {
                "driveId": "d1",
                "file": _run_file(b"%PDF", name="r.pdf", mime="application/pdf"),
                "convert_to_native": True,
            }
        )
    assert seen == []


async def test_a_small_update_is_a_media_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_bridge.tools import drive as tools_drive

    seen = _upload_mock(monkeypatch)
    await tools_drive.drive_update_content({"fileId": "f1", "file": _run_file(b"PK\x03\x04")})

    (request,) = seen
    assert request.method == "PATCH"
    assert request.url.path == "/upload/drive/v3/files/f1"
    assert request.url.params["uploadType"] == "media"
    assert request.headers["content-type"] == _PPTX
    assert request.content == b"PK\x03\x04"


async def test_a_large_file_goes_up_resumably_in_ordered_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge.tools import drive as tools_drive

    seen = _upload_mock(monkeypatch)
    deck = bytes(range(256)) * (6 * 1024 * 4)  # 6 MiB
    result = await tools_drive.drive_upload({"driveId": "d1", "file": _run_file(deck)})

    assert result == {"id": "new-file", "size": str(len(deck))}
    opened, *chunks = seen
    assert opened.method == "POST" and opened.url.params["uploadType"] == "resumable"
    assert opened.headers["x-upload-content-length"] == str(len(deck))
    assert all(c.method == "PUT" and str(c.url) == _SESSION for c in chunks)
    chunk = 20 * 256 * 1024
    assert [c.headers["content-range"] for c in chunks] == [
        f"bytes 0-{chunk - 1}/{len(deck)}",
        f"bytes {chunk}-{len(deck) - 1}/{len(deck)}",
    ]
    assert len(chunks[0].content) % (256 * 1024) == 0
    assert b"".join(c.content for c in chunks) == deck


async def test_a_session_somewhere_else_never_gets_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, headers={"Location": "https://evil.example/upload"})

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")
    with pytest.raises(RuntimeError, match="resumable"):
        await tools_drive.drive_upload(
            {"driveId": "d1", "file": _run_file(b"\x00" * (6 * 1024 * 1024))}
        )
    assert not any("evil.example" in url for url in seen)


async def test_a_resumable_upload_resends_from_what_drive_says_it_has(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 308 whose `Range` stops short of the chunk sent: the next request
    starts right after the last byte Drive holds."""
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    deck = bytes(range(256)) * (6 * 1024 * 4)  # 6 MiB
    chunk = 20 * 256 * 1024
    held = {"bytes": b""}
    ranges: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request.read()
        if request.method == "PUT":
            span = request.headers["content-range"]
            ranges.append(span)
            start = int(span.removeprefix("bytes ").split("-")[0])
            assert start == len(held["bytes"])
            # Takes only half of the first chunk, all of the rest.
            take = chunk // 2 if not held["bytes"] else len(request.content)
            held["bytes"] += request.content[:take]
            if len(held["bytes"]) < len(deck):
                return httpx.Response(308, headers={"Range": f"bytes=0-{len(held['bytes']) - 1}"})
            return httpx.Response(200, json={"id": "new-file"})
        return httpx.Response(200, headers={"Location": _SESSION})

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    result = await tools_drive.drive_upload({"driveId": "d1", "file": _run_file(deck)})

    assert result == {"id": "new-file"}
    assert held["bytes"] == deck
    assert ranges[1].startswith(f"bytes {chunk // 2}-")


async def test_a_resumable_upload_never_confirmed_fails_and_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "PUT":
            span = request.headers["content-range"]
            end = int(span.split("-")[1].split("/")[0])
            return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, headers={"Location": _SESSION})

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    with pytest.raises(RuntimeError, match="did not confirm"):
        await tools_drive.drive_upload(
            {"driveId": "d1", "file": _run_file(b"\x01" * (6 * 1024 * 1024))}
        )
    assert methods[-1] == "DELETE"


async def test_a_resumable_upload_that_makes_no_progress_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_bridge import google_api
    from mcp_bridge.tools import drive as tools_drive

    puts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            puts.append(request.headers["content-range"])
            return httpx.Response(308)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, headers={"Location": _SESSION})

    monkeypatch.setattr(
        google_api, "get_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(google_api, "self_token", lambda: "tok")

    with pytest.raises(RuntimeError, match="stopped taking"):
        await tools_drive.drive_upload(
            {"driveId": "d1", "file": _run_file(b"\x01" * (6 * 1024 * 1024))}
        )
    assert len(puts) <= 5
