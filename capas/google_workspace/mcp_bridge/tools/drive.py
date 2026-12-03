"""Drive tools, scoped to Shared Drives (the RAG connector's own domain, §3 --
these tools are the read/write counterpart). Auth is the service account's OWN
identity (google_api.self_token), never a delegated mailbox: Shared Drive
membership needs no domain-wide delegation."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx
from mcp.types import Tool

from .. import files as bridge_files
from .. import google_api
from ..files import FileContent, media_type_of, safe_name

# Drive's upload endpoint lives at a different path prefix than every other
# Drive call (`/upload/drive/v3/...` vs `/drive/v3/...`) -- computed once here
# rather than re-deriving it (and re-tripping the E501 line limit) at each of
# the two call sites that need it.
API_DRIVE_UPLOAD = google_api.API_DRIVE.replace("/drive/v3", "/upload/drive/v3")


async def drive_list(args: dict[str, Any]) -> Any:
    """Lists every non-trashed file in the Shared Drive, paginating through
    `nextPageToken` until Drive reports none left -- unlike a single-page
    request (Drive's own default page size), this never silently truncates a
    large Shared Drive's listing."""
    token = google_api.self_token()
    files: list[dict[str, Any]] = []
    page_token = ""
    while True:
        params: dict[str, Any] = {
            "q": "trashed = false",
            "corpora": "drive",
            "driveId": args["driveId"],
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
            "pageSize": 1000,
            "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,webViewLink)",
        }
        if page_token:
            params["pageToken"] = page_token
        page = await google_api.get_json(google_api.API_DRIVE, "/files", token=token, params=params)
        files.extend(page.get("files", []))
        page_token = page.get("nextPageToken", "")
        if not page_token:
            break
    return {"files": files}


async def drive_get_content(args: dict[str, Any]) -> Any:
    token = google_api.self_token()
    raw = await google_api.get_bytes(
        google_api.API_DRIVE,
        f"/files/{args['fileId']}",
        token=token,
        params={"alt": "media", "supportsAllDrives": "true"},
    )
    return raw.decode(errors="replace")


#: What a Google-native file is exported as on `drive_download`: the Office
#: format the office skills edit (a Drawing has none; it comes as PDF). The
#: knowledge connector's own `EXPORT_AS` is for reading text, a different job.
NATIVE_EXPORTS: dict[str, tuple[str, str, str]] = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
        "Google Docs",
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
        "Google Sheets",
    ),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pptx",
        "Google Slides",
    ),
    "application/vnd.google-apps.drawing": ("application/pdf", ".pdf", "Google Drawings"),
}
_NATIVE_PREFIX = "application/vnd.google-apps."


async def drive_download(args: dict[str, Any]) -> FileContent:
    """The file itself, as a file of the run -- never as text for the model.

    Core keeps the bytes as a run file and, in an isolated run, writes them
    into the run's `/workspace/input/`. A Google-native Doc, Sheet or Slides
    file is exported as .docx, .xlsx or .pptx (a Drawing as .pdf), and the
    details say so with the original type. A binary file's size is checked
    against its metadata first; every download is also capped as it streams
    (an export's size is only known once it arrives)."""
    file_id = args.get("fileId")
    if not isinstance(file_id, str) or not file_id:
        raise RuntimeError("`fileId` is required.")
    segment = quote(file_id, safe="")
    token = google_api.self_token()
    meta = await google_api.get_json(
        google_api.API_DRIVE,
        f"/files/{segment}",
        token=token,
        params={
            "supportsAllDrives": "true",
            "fields": "id,name,mimeType,size,modifiedTime,version,webViewLink,driveId",
        },
    )
    native = str(meta.get("mimeType") or "")
    limit = bridge_files.MAX_ATTACHMENT_BYTES
    limit_mb = limit // (1024 * 1024)
    details: dict[str, Any] = {
        "id": meta.get("id"),
        "driveId": meta.get("driveId"),
        "webViewLink": meta.get("webViewLink"),
        "modifiedTime": meta.get("modifiedTime"),
        "version": meta.get("version"),
    }
    export = NATIVE_EXPORTS.get(native)
    if export is not None:
        mime, suffix, label = export
        title = safe_name(meta.get("name"))
        name = title if title.lower().endswith(suffix) else f"{title}{suffix}"
        data = await google_api.get_bytes(
            google_api.API_DRIVE,
            f"/files/{segment}/export",
            token=token,
            params={"mimeType": mime},
            max_bytes=limit,
        )
        details["exportedFrom"] = native
        details["note"] = (
            f"Exported from a native {label} file as {suffix}; the original stays a "
            f"{label} file."
        )
    elif native.startswith(_NATIVE_PREFIX):
        raise RuntimeError(
            f"{meta.get('name')!r} is a {native} file, which cannot be downloaded as a "
            "file; only Google Docs, Sheets, Slides and Drawings are exported."
        )
    else:
        size = meta.get("size")
        if isinstance(size, str) and size.isdigit() and int(size) > limit:
            raise RuntimeError(
                f"{meta.get('name')!r} is {size} bytes; a file can be downloaded up to "
                f"{limit_mb} MB."
            )
        name = safe_name(meta.get("name"))
        mime = media_type_of(name, native)
        data = await google_api.get_bytes(
            google_api.API_DRIVE,
            f"/files/{segment}",
            token=token,
            params={"alt": "media", "supportsAllDrives": "true"},
            max_bytes=limit,
        )
    details.update({"name": name, "mimeType": mime, "size": len(data)})
    return FileContent(name=name, mime_type=mime, data=data, details=details)


async def drive_search(args: dict[str, Any]) -> Any:
    token = google_api.self_token()
    safe_query = args["query"].replace("\\", "\\\\").replace("'", "\\'")
    return await google_api.get_json(
        google_api.API_DRIVE,
        "/files",
        token=token,
        params={
            "corpora": "drive",
            "driveId": args["driveId"],
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
            "q": f"name contains '{safe_query}' and trashed = false",
            "fields": "files(id,name,mimeType,modifiedTime,webViewLink)",
        },
    )


#: Drive takes a file in one request up to 5 MiB; a larger one goes through a
#: resumable upload, chunk by chunk.
SIMPLE_UPLOAD_MAX_BYTES = 5 * 1024 * 1024
#: A resumable upload's chunks are multiples of 256 KiB (all but the last).
UPLOAD_CHUNK_UNIT = 256 * 1024
UPLOAD_CHUNK_BYTES = 20 * UPLOAD_CHUNK_UNIT
#: What an Office file becomes with `convert_to_native`: the Google-native
#: type `drive_download` exports as that format (a Drawing has none to come
#: back to: it is exported as PDF).
NATIVE_IMPORTS: dict[str, str] = {
    office: native for native, (office, suffix, _) in NATIVE_EXPORTS.items() if suffix != ".pdf"
}
_FILE_SUFFIX_TYPES = {suffix: office for office, suffix, _ in NATIVE_EXPORTS.values()}


#: How often in a row a resumable upload may get no further before it fails.
_MAX_STALLS = 3


def _received(header: str | None, total: int) -> int:
    """How many bytes a resumable upload holds, from a 308's `Range` header
    (`bytes=0-N`; none: nothing yet)."""
    if not header or not header.startswith("bytes=0-"):
        return 0
    last = header.removeprefix("bytes=0-")
    if not last.isdigit() or int(last) >= total:
        raise RuntimeError(f"Google Drive reported an impossible upload range: {header!r}")
    return int(last) + 1


def _api_error(resp: httpx.Response) -> RuntimeError:
    return RuntimeError(f"Google API error (HTTP {resp.status_code}): {resp.text[:200]}")


def _native_type(name: str | None, mime: str) -> str:
    """The Google-native type `convert_to_native` uploads an Office file as."""
    suffix = ("." + name.rsplit(".", 1)[-1].lower()) if name and "." in name else ""
    native = NATIVE_IMPORTS.get(mime) or NATIVE_IMPORTS.get(_FILE_SUFFIX_TYPES.get(suffix, ""))
    if native is None:
        raise RuntimeError(
            "`convert_to_native` takes a .docx, .xlsx or .pptx file, which becomes a Google "
            "Doc, Sheet or Slides file."
        )
    return native


async def _upload(
    method: str,
    path: str,
    *,
    token: str,
    data: bytes,
    mime: str,
    metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    """Send `data` (and `metadata`, when given) to Drive's upload endpoint at
    `path`: one media or multipart request up to `SIMPLE_UPLOAD_MAX_BYTES`,
    otherwise a resumable upload in chunks of `UPLOAD_CHUNK_BYTES`."""
    url = f"{API_DRIVE_UPLOAD}{path}"
    auth = {"Authorization": f"Bearer {token}"}
    if len(data) > SIMPLE_UPLOAD_MAX_BYTES:
        return await _resumable(method, url, auth=auth, data=data, mime=mime, metadata=metadata)
    async with google_api.get_client() as client:
        if metadata is None:
            resp = await client.request(
                method,
                url,
                params={"uploadType": "media", "supportsAllDrives": "true"},
                headers={**auth, "Content-Type": mime},
                content=data,
            )
        else:
            # A random, unpredictable boundary per request -- a static boundary
            # would let model-supplied `content` (untrusted, LLM-generated)
            # inject an extra MIME part into the request body by embedding the
            # boundary sequence itself. As defense in depth (belt-and-suspenders,
            # not a substitute for the randomness above) content that happens to
            # contain the chosen boundary is refused outright, rather than
            # silently building a malformed request.
            boundary = uuid.uuid4().hex
            if boundary.encode() in data:
                raise RuntimeError("drive upload: content collides with the multipart boundary")
            head = (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                f"{json.dumps(metadata)}\r\n"
                f"--{boundary}\r\nContent-Type: {mime}\r\n\r\n"
            )
            body = head.encode() + data + f"\r\n--{boundary}--".encode()
            resp = await client.request(
                method,
                url,
                params={"uploadType": "multipart", "supportsAllDrives": "true"},
                headers={**auth, "Content-Type": f"multipart/related; boundary={boundary}"},
                content=body,
            )
    if resp.status_code >= 400:
        raise _api_error(resp)
    result: dict[str, Any] = resp.json()
    return result


async def _resumable(
    method: str,
    url: str,
    *,
    auth: dict[str, str],
    data: bytes,
    mime: str,
    metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    total = len(data)
    async with google_api.get_client() as client:
        resp = await client.request(
            method,
            url,
            params={"uploadType": "resumable", "supportsAllDrives": "true"},
            headers={
                **auth,
                "X-Upload-Content-Type": mime,
                "X-Upload-Content-Length": str(total),
            },
            json=metadata or {},
        )
        if resp.status_code >= 400:
            raise _api_error(resp)
        session = resp.headers.get("location", "")
        # The session URI carries the upload; the token goes only to Drive's
        # own upload endpoint, never to wherever a response points.
        if not session.startswith(f"{API_DRIVE_UPLOAD}/"):
            raise RuntimeError("Google Drive opened no resumable upload session.")
        result: dict[str, Any] | None = None
        try:
            start, stalls = 0, 0
            while start < total and result is None:
                chunk = data[start : start + UPLOAD_CHUNK_BYTES]
                end = start + len(chunk) - 1
                resp = await client.put(
                    session,
                    headers={**auth, "Content-Range": f"bytes {start}-{end}/{total}"},
                    content=chunk,
                )
                if resp.status_code in (200, 201):
                    result = resp.json() if resp.content else {}
                elif resp.status_code == 308:
                    # Drive says how much it has (`Range: bytes=0-N`); the next
                    # chunk starts right after it, which may be before the end
                    # of the one just sent.
                    received = _received(resp.headers.get("range"), total)
                    stalls = stalls + 1 if received <= start else 0
                    if stalls > _MAX_STALLS:
                        raise RuntimeError("Google Drive stopped taking the upload.")
                    start = received
                else:
                    raise _api_error(resp)
            if result is None:
                raise RuntimeError("Google Drive did not confirm the upload.")
        except BaseException:
            try:
                await client.delete(session, headers=auth)
            except httpx.HTTPError:
                pass
            raise
    return result if result is not None else {}


async def drive_upload(args: dict[str, Any]) -> Any:
    """A new file in the Shared Drive, from `file` (any file of the run, up to
    25 MB) or `content` (text). With `convert_to_native` an Office file
    becomes a Google Doc, Sheet or Slides file."""
    data, file_name, file_mime = bridge_files.upload_bytes_of(args)
    name = args.get("name") or file_name
    if not isinstance(name, str) or not name.strip():
        raise RuntimeError("`name` is required with `content`.")
    mime = file_mime or "text/plain"
    metadata: dict[str, Any] = {"name": name, "parents": [args["driveId"]]}
    if args.get("convert_to_native"):
        metadata["mimeType"] = _native_type(name, mime)
    return await _upload(
        "POST", "/files", token=google_api.self_token(), data=data, mime=mime, metadata=metadata
    )


async def drive_update_content(args: dict[str, Any]) -> Any:
    """A file's content replaced (a new revision of the same file), from
    `file` or `content`. With `convert_to_native` an Office file is imported
    into the Google Doc, Sheet or Slides file it was exported from."""
    file_id = args.get("fileId")
    if not isinstance(file_id, str) or not file_id:
        raise RuntimeError("`fileId` is required.")
    data, file_name, file_mime = bridge_files.upload_bytes_of(args)
    mime = file_mime or "text/plain"
    metadata = (
        {"mimeType": _native_type(file_name, mime)} if args.get("convert_to_native") else None
    )
    return await _upload(
        "PATCH",
        f"/files/{quote(file_id, safe='')}",
        token=google_api.self_token(),
        data=data,
        mime=mime,
        metadata=metadata,
    )


async def drive_delete(args: dict[str, Any]) -> Any:
    token = google_api.self_token()
    await google_api.delete(
        google_api.API_DRIVE,
        f"/files/{args['fileId']}",
        token=token,
        params={"supportsAllDrives": "true"},
    )
    return {"deleted": args["fileId"]}


_CONVERT_SCHEMA: dict[str, Any] = {
    "type": "boolean",
    "default": False,
    "description": (
        "Upload a .docx, .xlsx or .pptx as a Google Doc, Sheet or Slides file. Use it when "
        "the original is one (drive_download exported it)."
    ),
}

TOOLS: list[Tool] = [
    Tool(
        name="drive_list",
        description="List files in a Shared Drive.",
        inputSchema={
            "type": "object",
            "properties": {"driveId": {"type": "string"}},
            "required": ["driveId"],
        },
    ),
    Tool(
        name="drive_get_content",
        description=(
            "Get a file's raw text content (for text-native files; use "
            "docs_get_text/sheets_read_range/slides_get_text for Google-native formats)."
        ),
        inputSchema={
            "type": "object",
            "properties": {"fileId": {"type": "string"}},
            "required": ["fileId"],
        },
    ),
    Tool(
        name="drive_download",
        description=(
            "Fetch a file (any file up to 25 MB) as a file of this run, to edit or convert "
            "it. A Google Doc, Sheet or Slides file comes as .docx, .xlsx or .pptx (a "
            "Drawing as .pdf). In a run with a workspace it is written to /workspace/input/; "
            "the result names its path and file id. You never see the bytes. To read a "
            "document's text, use docs_get_text, sheets_read_range or slides_get_text."
        ),
        inputSchema={
            "type": "object",
            "properties": {"fileId": {"type": "string"}},
            "required": ["fileId"],
        },
    ),
    Tool(
        name="drive_search",
        description="Search filenames within a Shared Drive.",
        inputSchema={
            "type": "object",
            "properties": {"driveId": {"type": "string"}, "query": {"type": "string"}},
            "required": ["driveId", "query"],
        },
    ),
    Tool(
        name="drive_upload",
        description=(
            "Upload a new file into a Shared Drive. Pass `file` for a file of this run, such "
            "as one you wrote to /workspace/output/ (any type, up to 25 MB), or `content` for "
            "text. With convert_to_native=true a .docx, .xlsx or .pptx becomes a Google Doc, "
            "Sheet or Slides file."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "driveId": {"type": "string"},
                "name": {
                    "type": "string",
                    "description": "The new file's name; by default the name of `file`.",
                },
                "file": bridge_files.UPLOAD_FILE_SCHEMA,
                "content": {"type": "string", "description": "Text. Use this or `file`."},
                "convert_to_native": _CONVERT_SCHEMA,
            },
            "required": ["driveId"],
        },
    ),
    Tool(
        name="drive_update_content",
        description=(
            "Replace an existing file's content; it becomes a new revision of the same file. "
            "Pass `file` for a file of this run, such as one you wrote to /workspace/output/ "
            "(up to 25 MB), or `content` for text. When the file is a Google Doc, Sheet or "
            "Slides file (drive_download exported it), set convert_to_native=true."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "fileId": {"type": "string"},
                "file": bridge_files.UPLOAD_FILE_SCHEMA,
                "content": {"type": "string", "description": "Text. Use this or `file`."},
                "convert_to_native": _CONVERT_SCHEMA,
            },
            "required": ["fileId"],
        },
    ),
    Tool(
        name="drive_delete",
        description="Delete a file from a Shared Drive.",
        inputSchema={
            "type": "object",
            "properties": {"fileId": {"type": "string"}},
            "required": ["fileId"],
        },
    ),
]

CALL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
    "drive_list": drive_list,
    "drive_get_content": drive_get_content,
    "drive_download": drive_download,
    "drive_search": drive_search,
    "drive_upload": drive_upload,
    "drive_update_content": drive_update_content,
    "drive_delete": drive_delete,
}
