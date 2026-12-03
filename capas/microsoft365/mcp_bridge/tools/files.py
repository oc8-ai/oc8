from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

from mcp.types import Tool

from .. import graph
from ..files import UPLOAD_FILE_SCHEMA, FileContent, media_type_of, safe_name, upload_bytes_of


def _segment(value: object, label: str) -> str:
    """A Graph id as one path segment, whatever characters it carries."""
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"`{label}` is required.")
    return quote(value, safe="")


async def files_list(args: dict[str, Any]) -> Any:
    path = args.get("path", "")
    endpoint = (
        f"/drives/{args['driveId']}/root/children"
        if not path
        else f"/drives/{args['driveId']}/root:/{path}:/children"
    )
    result = await graph.get(endpoint)
    return result.get("value", [])


async def files_get_content(args: dict[str, Any]) -> Any:
    """A file's own content, decoded as text — format-agnostic on purpose.

    Deliberately NOT an extractor: this is the generic "read this file" tool
    for text/Markdown/CSV/JSON/HTML (the same set the connector's
    `DOWNLOAD_AS_TEXT` ingests byte-for-byte). The OOXML formats have their own
    parsing tools (`word_get_text`, `powerpoint_get_text`, `excel_read_range`)
    because each needs a different parser; teaching this one to sniff types
    would duplicate all three. The size cap lives in `graph.get_text`.
    """
    # get_text, not get: /content answers with the file itself (after a 302 to
    # a pre-authenticated download host), never with JSON.
    return await graph.get_text(f"/drives/{args['driveId']}/items/{args['itemId']}/content")


async def files_download(args: dict[str, Any]) -> FileContent:
    """The file itself, as a file of the run -- never as text for the model.

    Core keeps the bytes as a run file and, in an isolated run, writes them
    into the run's `/workspace/input/`, where the agent's office skills edit
    them. The model reads only the details below and the reference core adds.
    The size is checked against the item's metadata first, so a file over the
    cap is refused before a byte of it is fetched."""
    drive = _segment(args.get("driveId"), "driveId")
    item = _segment(args.get("itemId"), "itemId")
    meta = await graph.get(
        f"/drives/{drive}/items/{item}",
        params={
            "$select": "id,name,size,file,folder,package,webUrl,eTag,cTag,lastModifiedDateTime"
        },
    )
    if "folder" in meta or "package" in meta or "file" not in meta:
        raise RuntimeError(
            f"{meta.get('name') or args['itemId']!r} is a folder, not a file; "
            "list it with files_list and download one of its files."
        )
    limit = graph.MAX_DOWNLOAD_BYTES
    size = meta.get("size")
    if isinstance(size, int) and size > limit:
        raise RuntimeError(
            f"{meta.get('name')!r} is {size} bytes; a file can be downloaded up to "
            f"{limit // (1024 * 1024)} MB."
        )
    data = await graph.get_bytes(f"/drives/{drive}/items/{item}/content", max_bytes=limit)
    name = safe_name(meta.get("name"))
    file_meta = meta.get("file")
    declared = file_meta.get("mimeType") if isinstance(file_meta, dict) else ""
    mime = media_type_of(name, declared)
    return FileContent(
        name=name,
        mime_type=mime,
        data=data,
        details={
            "id": meta.get("id"),
            "driveId": args["driveId"],
            "name": name,
            "mimeType": mime,
            "size": len(data),
            "webUrl": meta.get("webUrl"),
            "eTag": meta.get("eTag"),
            "lastModifiedDateTime": meta.get("lastModifiedDateTime"),
        },
    )


#: What an upload session is opened with for a new file at a path: the same
#: as the simple PUT there, which replaces a file already at that path.
_NEW_FILE_SESSION = {"item": {"@microsoft.graph.conflictBehavior": "replace"}}


def _drive_path(value: object) -> str:
    """A path in a drive as `root:/<path>:` takes it: each part quoted."""
    if not isinstance(value, str) or not value.strip("/"):
        raise RuntimeError("`path` is required.")
    return "/".join(quote(part, safe="") for part in value.strip("/").split("/"))


async def files_upload(args: dict[str, Any]) -> Any:
    """A new file at `path`, from `file` (any file of the run, up to 25 MB;
    an upload session above 4 MB) or from `content` (text)."""
    raw, _name, _mime = upload_bytes_of(args)
    drive = _segment(args.get("driveId"), "driveId")
    at = f"/drives/{drive}/root:/{_drive_path(args.get('path'))}:"
    return await graph.upload_bytes(
        f"{at}/content", f"{at}/createUploadSession", raw, session_body=_NEW_FILE_SESSION
    )


async def replace_item_content(args: dict[str, Any]) -> Any:
    """An existing file's bytes replaced (a new version of the same item),
    from `file` or `content`; shared with `powerpoint_replace_file`."""
    raw, _name, _mime = upload_bytes_of(args)
    drive = _segment(args.get("driveId"), "driveId")
    item = _segment(args.get("itemId"), "itemId")
    at = f"/drives/{drive}/items/{item}"
    return await graph.upload_bytes(
        f"{at}/content", f"{at}/createUploadSession", raw, session_body={}
    )


async def files_update_content(args: dict[str, Any]) -> Any:
    return await replace_item_content(args)


async def files_delete(args: dict[str, Any]) -> Any:
    await graph.delete(f"/drives/{args['driveId']}/items/{args['itemId']}")
    return {"status": "deleted"}


async def files_search(args: dict[str, Any]) -> Any:
    result = await graph.get(
        f"/drives/{args['driveId']}/root/search(q='{args['query']}')"
    )
    return result.get("value", [])


async def sites_list(args: dict[str, Any]) -> Any:
    result = await graph.get("/sites", params={"search": args.get("query", "*")})
    return result.get("value", [])


TOOLS: list[Tool] = [
    Tool(
        name="files_list",
        description="List files in a drive, optionally under a path.",
        inputSchema={
            "type": "object",
            "properties": {"driveId": {"type": "string"}, "path": {"type": "string"}},
            "required": ["driveId"],
        },
    ),
    Tool(
        name="files_get_content",
        description=(
            "Get a text file's content (plain text, Markdown, CSV, JSON, HTML). "
            "For Word/PowerPoint/Excel use word_get_text, powerpoint_get_text or "
            "excel_read_range instead — this returns their raw bytes as text."
        ),
        inputSchema={
            "type": "object",
            "properties": {"driveId": {"type": "string"}, "itemId": {"type": "string"}},
            "required": ["driveId", "itemId"],
        },
    ),
    Tool(
        name="files_download",
        description=(
            "Fetch a file (Word, Excel, PowerPoint, PDF, any file up to 25 MB) as a file of "
            "this run, to edit or convert it. In a run with a workspace it is written to "
            "/workspace/input/; the result names its path and file id. You never see the "
            "bytes. To read a document's text, use word_get_text, powerpoint_get_text or "
            "excel_read_range instead."
        ),
        inputSchema={
            "type": "object",
            "properties": {"driveId": {"type": "string"}, "itemId": {"type": "string"}},
            "required": ["driveId", "itemId"],
        },
    ),
    Tool(
        name="files_upload",
        description=(
            "Upload a file at the given path (folders/name.ext). A file already at that path "
            "is replaced; to make a new version of a file you know, use files_update_content "
            "with its itemId. Pass `file` for a file of this run, such as one you wrote to "
            "/workspace/output/ (any type, up to 25 MB), or `content` for text."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "driveId": {"type": "string"},
                "path": {"type": "string"},
                "file": UPLOAD_FILE_SCHEMA,
                "content": {"type": "string", "description": "Text. Use this or `file`."},
            },
            "required": ["driveId", "path"],
        },
    ),
    Tool(
        name="files_update_content",
        description=(
            "Replace an existing file's content; it becomes a new version of the same file. "
            "Pass `file` for a file of this run, such as one you wrote to /workspace/output/ "
            "(up to 25 MB), or `content` for text."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "driveId": {"type": "string"},
                "itemId": {"type": "string"},
                "file": UPLOAD_FILE_SCHEMA,
                "content": {"type": "string", "description": "Text. Use this or `file`."},
            },
            "required": ["driveId", "itemId"],
        },
    ),
    Tool(
        name="files_delete",
        description="Delete a file.",
        inputSchema={
            "type": "object",
            "properties": {"driveId": {"type": "string"}, "itemId": {"type": "string"}},
            "required": ["driveId", "itemId"],
        },
    ),
    Tool(
        name="files_search",
        description="Search for files in a drive by name/content.",
        inputSchema={
            "type": "object",
            "properties": {"driveId": {"type": "string"}, "query": {"type": "string"}},
            "required": ["driveId", "query"],
        },
    ),
    Tool(
        name="sites_list",
        description="List SharePoint sites reachable by this app registration.",
        inputSchema={"type": "object", "properties": {"query": {"type": "string"}}},
    ),
]

CALL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
    "files_list": files_list,
    "files_get_content": files_get_content,
    "files_download": files_download,
    "files_upload": files_upload,
    "files_update_content": files_update_content,
    "files_delete": files_delete,
    "files_search": files_search,
    "sites_list": sites_list,
}
