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


async def drive_upload(args: dict[str, Any]) -> Any:
    token = google_api.self_token()
    metadata = {"name": args["name"], "parents": [args["driveId"]]}
    # A random, unpredictable boundary per request -- a static boundary would
    # let model-supplied `content` (untrusted, LLM-generated) inject an extra
    # MIME part into the request body by embedding the boundary sequence
    # itself. As defense in depth (belt-and-suspenders, not a substitute for
    # the randomness above) we also reject content that happens to contain
    # the chosen boundary outright, rather than silently building a malformed
    # request.
    boundary = uuid.uuid4().hex
    if boundary in args["content"]:
        raise RuntimeError("drive_upload: content collides with the generated multipart boundary")
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata)}\r\n"
        f"--{boundary}\r\nContent-Type: text/plain\r\n\r\n"
        f"{args['content']}\r\n--{boundary}--"
    )
    async with google_api.get_client() as client:
        resp = await client.post(
            f"{API_DRIVE_UPLOAD}/files",
            params={"uploadType": "multipart", "supportsAllDrives": "true"},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/related; boundary={boundary}",
            },
            content=body.encode(),
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"Google API error (HTTP {resp.status_code}): {resp.text[:200]}")
    result: dict[str, Any] = resp.json()
    return result


async def drive_update_content(args: dict[str, Any]) -> Any:
    token = google_api.self_token()
    content = args["content"]
    raw = content.encode() if isinstance(content, str) else content
    async with google_api.get_client() as client:
        resp = await client.patch(
            f"{API_DRIVE_UPLOAD}/files/{args['fileId']}",
            params={"uploadType": "media", "supportsAllDrives": "true"},
            headers={"Authorization": f"Bearer {token}"},
            content=raw,
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"Google API error (HTTP {resp.status_code}): {resp.text[:200]}")
    result: dict[str, Any] = resp.json()
    return result


async def drive_delete(args: dict[str, Any]) -> Any:
    token = google_api.self_token()
    await google_api.delete(
        google_api.API_DRIVE,
        f"/files/{args['fileId']}",
        token=token,
        params={"supportsAllDrives": "true"},
    )
    return {"deleted": args["fileId"]}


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
        description="Upload a new text file into a Shared Drive.",
        inputSchema={
            "type": "object",
            "properties": {
                "driveId": {"type": "string"},
                "name": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["driveId", "name", "content"],
        },
    ),
    Tool(
        name="drive_update_content",
        description="Replace an existing file's content.",
        inputSchema={
            "type": "object",
            "properties": {"fileId": {"type": "string"}, "content": {"type": "string"}},
            "required": ["fileId", "content"],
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
