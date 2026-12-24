"""`view_images`: a model with vision looks at images from its own workspace.

An isolated agent renders a slide, a chart or a page to a PNG under
/workspace and has, until now, no way to see it. The shell reads the files
(`oc8.isolated_shell._view_images_locally`) and posts them as the call's
`local_result`; this module is the control plane's side of it. The
in-process engine has no /workspace: there the agent names its run files
(`read_run_images` builds the same `local_result` from them), and the rest is
the same:

* `check_local_result` never trusts the shell: it checks the count, that each
  image is one of the requested paths, the decoded size, and the magic bytes,
  and takes the content type from the bytes, never from the shell.
* The tool's own result is text only (`describe`). The image bytes never go
  into a tool's text output, an audit event, a log line or a DTO: they are
  queued (`queue_viewed_images`) and appended as ONE user message after every tool result
  of the turn (`viewed_images_content`), because no provider takes an image
  in a tool result.
* The transcript keeps the newest `KEEP_VIEWED_IMAGES` viewed images
  (`cap_viewed_images`); older ones become a short text. Images the task
  itself carries (chat attachments) carry no marker and are never touched.
"""

from __future__ import annotations

import base64
import binascii
import struct
import uuid
from collections.abc import Mapping, MutableSequence, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.modelrouter.types import ContentPart, ImagePart, NeutralMessage, TextPart

if TYPE_CHECKING:
    from oc8.agent.run_files import RunFiles

#: The tool's name, shared by the shell, the dispatch and the tables.
VIEW_IMAGES = "view_images"
#: The most paths one call may name.
MAX_PATHS = 4
#: The most bytes one image may have, decoded. Anthropic refuses an image over
#: 5 MB of base64 (about 3.75 MB decoded) and a request over 32 MB: 2 MiB
#: each keeps one image well under the first and the stored images (at most
#: `KEEP_VIEWED_IMAGES`, about 11 MB of base64) well under the second.
MAX_IMAGE_BYTES = 2 * 1024 * 1024
#: The widest or tallest an image may be, in pixels (Anthropic refuses a side
#: over 8000 px).
MAX_IMAGE_SIDE = 8000
#: How many tool-viewed images the stored transcript keeps.
KEEP_VIEWED_IMAGES = 4
#: The marker on a tool-viewed image part in the transcript's JSON form.
SOURCE = VIEW_IMAGES
#: Where a workspace path starts, as the model writes it.
WORKSPACE_PATH = "/workspace/"
#: Where the images a call names live (`offered_tools(view_images_from=...)`):
#: the run's container workspace (paths), or -- the in-process engine, which
#: has none -- the run's files (ids, `file:<id>` or a unique name).
FROM_WORKSPACE = "workspace"
FROM_RUN_FILES = "run_files"
#: The run-context keys: whether the run's model sees images, and the images
#: waiting for the next step.
VISION_KEY = "vision"
PENDING_KEY = "pending_images"
#: The run-context key for the images a leg viewed before it paused, shown
#: again at the start of the leg that resumes it (`carried_images_content`).
CARRIED_KEY = "carried_images"

#: Said in place of a viewed image when no tier of an Auto config that can
#: see images is available -- and only then.
NO_VISION_TIER = "no model that can see images is available."

_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"


def sniff_image(data: bytes) -> str | None:
    """The content type the bytes are (PNG, JPEG or WebP), or None."""
    if data.startswith(_PNG):
        return "image/png"
    if data.startswith(_JPEG):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def image_size(data: bytes, content_type: str) -> tuple[int, int] | None:
    """Width and height read from the header, or None when it can't be read."""
    try:
        if content_type == "image/png":
            width, height = struct.unpack(">II", data[16:24])
            return int(width), int(height)
        if content_type == "image/webp":
            return _webp_size(data)
        if content_type == "image/jpeg":
            return _jpeg_size(data)
    except (struct.error, IndexError, ValueError):
        return None
    return None


def _webp_size(data: bytes) -> tuple[int, int] | None:
    chunk = data[12:16]
    if chunk == b"VP8X":
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return width, height
    if chunk == b"VP8L":
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if chunk == b"VP8 ":
        width, height = struct.unpack("<HH", data[26:30])
        return int(width) & 0x3FFF, int(height) & 0x3FFF
    return None


#: The JPEG start-of-frame markers that carry the image's size.
_SOF = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            return None
        marker = data[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        if marker in _SOF:
            height, width = struct.unpack(">HH", data[pos + 5 : pos + 9])
            return int(width), int(height)
        pos += 2 + length
    return None


@dataclass(frozen=True)
class ViewedImage:
    """One image the control plane checked: its path and its bytes."""

    path: str
    content_type: str
    data: bytes


def requested_paths(arguments: Mapping[str, Any]) -> list[str] | str:
    """The call's paths, or why the call names none it may."""
    raw = arguments.get("paths")
    if not isinstance(raw, list) or not raw or not all(isinstance(p, str) for p in raw):
        return f"paths must be a list of 1 to {MAX_PATHS} images"
    if len(raw) > MAX_PATHS:
        return f"at most {MAX_PATHS} images per call; {len(raw)} were given"
    return list(raw)


def check_local_result(
    arguments: Mapping[str, Any], local_result: Mapping[str, Any]
) -> tuple[list[ViewedImage], list[tuple[str, str]]] | str:
    """The images the shell read, checked again, and the paths it could not
    show with why -- or why the whole call is refused.

    Nothing the shell says is taken on trust: an image for a path the call did
    not name, bytes that are not base64, larger than `MAX_IMAGE_BYTES`, not a
    PNG, JPEG or WebP, or wider or taller than `MAX_IMAGE_SIDE` pixels are
    each refused here, whatever the shell claimed."""
    paths = requested_paths(arguments)
    if isinstance(paths, str):
        return paths
    raw_images = local_result.get("images")
    raw_errors = local_result.get("errors")
    images_in = raw_images if isinstance(raw_images, list) else []
    errors_in = raw_errors if isinstance(raw_errors, list) else []
    if len(images_in) > MAX_PATHS:
        return f"at most {MAX_PATHS} images per call; the runtime sent {len(images_in)}"
    images: list[ViewedImage] = []
    errors: list[tuple[str, str]] = []
    shown: set[str] = set()
    for entry in images_in:
        if not isinstance(entry, Mapping):
            continue
        path = entry.get("path")
        if not isinstance(path, str) or path not in paths or path in shown:
            errors.append((str(path)[:200], "not one of the paths asked for"))
            continue
        refused = _refusal(entry.get("data_b64"))
        if isinstance(refused, str):
            errors.append((path, refused))
            continue
        data, content_type = refused
        shown.add(path)
        images.append(ViewedImage(path=path, content_type=content_type, data=data))
    for entry in errors_in:
        if isinstance(entry, Mapping):
            path = str(entry.get("path") or "")
            if path in paths and path not in shown:
                errors.append((path, str(entry.get("reason") or "could not be read")[:300]))
    for path in paths:
        if path not in shown and all(path != p for p, _ in errors):
            errors.append((path, "the runtime did not read it"))
    return images, errors


def _refusal(raw: Any) -> tuple[bytes, str] | str:
    """`raw` decoded, with its sniffed type -- or why it is refused."""
    if not isinstance(raw, str):
        return "no image data"
    # base64 is 4 characters per 3 bytes: anything longer cannot fit the cap.
    if len(raw) > (MAX_IMAGE_BYTES + 2) // 3 * 4 + 4:
        return f"larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB"
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return "the image data is not valid base64"
    if len(data) > MAX_IMAGE_BYTES:
        return f"larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB"
    content_type = sniff_image(data)
    if content_type is None:
        return "not a PNG, JPEG or WebP image"
    size = image_size(data, content_type)
    if size is not None and max(size) > MAX_IMAGE_SIDE:
        return (
            f"{size[0]}x{size[1]} pixels; an image may be at most "
            f"{MAX_IMAGE_SIDE} pixels wide and tall"
        )
    return data, content_type


def describe(images: Sequence[ViewedImage], errors: Sequence[tuple[str, str]]) -> str:
    """The tool's text result: what is shown and what is not. Never bytes."""
    parts: list[str] = []
    if images:
        shown = []
        for image in images:
            size = image_size(image.data, image.content_type)
            shown.append(f"{image.path} ({size[0]}x{size[1]})" if size else image.path)
        parts.append(
            f"Showing {len(images)} image(s): {', '.join(shown)}; they follow as the next message."
        )
    if errors:
        refused = "; ".join(f"{path}: {reason}" for path, reason in errors)
        if not images:
            return f"ERROR: no image could be shown. {refused}"
        parts.append(f"Not shown: {refused}.")
    return " ".join(parts)


def omitted_text(path: str) -> str:
    return f"[image {path} omitted: only the {KEEP_VIEWED_IMAGES} most recent are kept]"


def queue_viewed_images(pending: Any, images: Sequence[ViewedImage]) -> list[dict[str, Any]]:
    """`pending` with `images` added: `{path, content_type, data_b64}` each.

    Never more than `KEEP_VIEWED_IMAGES` of them hold bytes -- one turn of
    many calls must not grow the run's context without bound. An older one
    keeps only its path, and is shown as `omitted_text`."""
    entries = (
        [dict(e) for e in pending if isinstance(e, Mapping)] if isinstance(pending, list) else []
    )
    entries.extend(
        {
            "path": image.path,
            "content_type": image.content_type,
            "data_b64": base64.b64encode(image.data).decode(),
        }
        for image in images
    )
    with_data = [i for i, e in enumerate(entries) if e.get("data_b64")]
    for i in with_data[:-KEEP_VIEWED_IMAGES] if len(with_data) > KEEP_VIEWED_IMAGES else []:
        entries[i] = {"path": entries[i].get("path", "")}
    return entries


def viewed_images_content(
    pending: Sequence[Mapping[str, Any]], refusal: str | None
) -> list[dict[str, Any]]:
    """The one user message, in the transcript's JSON form, that shows the
    queued images -- or says, as an error, why they cannot be shown.

    The image parts carry `source`/`path`, which is what `cap_viewed_images`
    tells them apart from the task's own images by."""
    paths = [str(e.get("path", "")) for e in pending]
    if refusal is not None:
        return [
            {
                "type": "text",
                "text": f"[view_images: ERROR: {refusal} Not shown: {', '.join(paths)}.]",
            }
        ]
    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": f"[view_images: the images you asked to see, in order: {', '.join(paths)}]",
        }
    ]
    for entry in pending:
        path = str(entry.get("path", ""))
        data = entry.get("data_b64")
        if not isinstance(data, str) or not data:
            content.append({"type": "text", "text": omitted_text(path)})
            continue
        content.append(
            {
                "type": "image",
                "data": data,
                "content_type": str(entry.get("content_type") or "image/png"),
                "source": SOURCE,
                "path": path,
            }
        )
    return content


def _carried_entry(path: Any, raw: Any) -> dict[str, str] | None:
    """One carried image `{path, content_type, data_b64}`, checked as a
    shell's image is (`_refusal`), or None when it cannot be shown."""
    checked = _refusal(raw)
    if isinstance(checked, str):
        return None
    _data, content_type = checked
    return {"path": str(path or ""), "content_type": content_type, "data_b64": str(raw)}


def carry_viewed_images(transcript: Sequence[Any], pending: Any) -> list[dict[str, str]]:
    """The newest `KEEP_VIEWED_IMAGES` images a leg viewed -- in its
    transcript (JSON form), then those still queued -- to show again when
    the run resumes on a fresh conversation."""
    entries: list[dict[str, str]] = []
    for i, j in _viewed_slots(transcript):
        part = transcript[i]["content"][j]
        entry = _carried_entry(part.get("path"), part.get("data"))
        if entry is not None:
            entries.append(entry)
    for queued in pending if isinstance(pending, list) else []:
        if isinstance(queued, Mapping) and queued.get("data_b64"):
            entry = _carried_entry(queued.get("path"), queued.get("data_b64"))
            if entry is not None:
                entries.append(entry)
    return entries[-KEEP_VIEWED_IMAGES:]


def carried_images_content(carried: Any) -> list[dict[str, Any]]:
    """The one user message, in the transcript's JSON form, that shows a
    resumed leg the images its run viewed before the pause -- marked as
    viewed images, so the transcript budget counts them. Empty when none
    can be shown."""
    entries = [
        entry
        for raw in (carried if isinstance(carried, list) else [])[-KEEP_VIEWED_IMAGES:]
        if isinstance(raw, Mapping)
        and (entry := _carried_entry(raw.get("path"), raw.get("data_b64"))) is not None
    ]
    if not entries:
        return []
    paths = ", ".join(entry["path"] for entry in entries)
    return [
        {"type": "text", "text": f"Images you viewed before the pause: {paths}"},
        *(
            {
                "type": "image",
                "data": entry["data_b64"],
                "content_type": entry["content_type"],
                "source": SOURCE,
                "path": entry["path"],
            }
            for entry in entries
        ),
    ]


def _viewed_slots(transcript: Sequence[Any]) -> list[tuple[int, int]]:
    slots: list[tuple[int, int]] = []
    for i, message in enumerate(transcript):
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, list):
            continue
        for j, part in enumerate(content):
            if (
                isinstance(part, Mapping)
                and part.get("type") == "image"
                and part.get("source") == SOURCE
            ):
                slots.append((i, j))
    return slots


def cap_viewed_images(transcript: MutableSequence[Any], keep: int = KEEP_VIEWED_IMAGES) -> int:
    """Keep the newest `keep` tool-viewed images of `transcript` (JSON form),
    in place; each older one becomes `omitted_text`. Returns how many went."""
    slots = _viewed_slots(transcript)
    dropped = slots[:-keep] if keep > 0 else slots
    for i, j in dropped:
        message = dict(transcript[i])
        content = list(message["content"])
        content[j] = {"type": "text", "text": omitted_text(str(content[j].get("path", "")))}
        message["content"] = content
        transcript[i] = message
    return len(dropped)


def queued_with_data(pending: Any) -> int:
    """How many images queued by `queue_viewed_images` still hold bytes."""
    if not isinstance(pending, list):
        return 0
    return sum(1 for e in pending if isinstance(e, Mapping) and e.get("data_b64"))


def cap_stored_viewed_images(transcript: MutableSequence[Any], pending: Any) -> int:
    """`cap_viewed_images` for a run whose `pending` images (not yet in the
    transcript) are stored beside it: together they never hold more than
    `KEEP_VIEWED_IMAGES` images, so the stored run context stays bounded
    between a turn's /tools and the next /step too."""
    return cap_viewed_images(
        transcript, keep=max(0, KEEP_VIEWED_IMAGES - queued_with_data(pending))
    )


def drop_viewed_images(transcript: MutableSequence[Any], reason: str) -> int:
    """Replace every tool-viewed image with a text saying why it is not shown
    (the step has no model that can see it). Returns how many went."""
    slots = _viewed_slots(transcript)
    for i, j in slots:
        message = dict(transcript[i])
        content = list(message["content"])
        path = str(content[j].get("path", ""))
        content[j] = {"type": "text", "text": f"[image {path} not shown: {reason}]"}
        message["content"] = content
        transcript[i] = message
    return len(slots)


def holds_images(transcript: Sequence[Any]) -> bool:
    """Whether any message of `transcript` (JSON form) carries an image."""
    for message in transcript:
        content = message.get("content") if isinstance(message, Mapping) else None
        if isinstance(content, list) and any(
            isinstance(p, Mapping) and p.get("type") == "image" for p in content
        ):
            return True
    return False


def config_sees_images(cfg: m.ModelConfig | None) -> bool:
    return cfg is not None and bool((cfg.params or {}).get("supports_vision", False))


async def model_sees_images(db: AsyncSession, cfg: m.ModelConfig | None) -> bool:
    """Whether a run on `cfg` can be shown an image: the model says so, or --
    for an Auto config -- any of its tiers does (the engine's rule)."""
    from oc8.modelrouter.auto_router import AutoRouterError, is_auto_config, tier_map

    if cfg is None:
        return False
    if not is_auto_config(cfg):
        return config_sees_images(cfg)
    try:
        tiers = tier_map(cfg)
    except AutoRouterError:
        return False
    for cfg_id in tiers.values():
        tier = await db.get(m.ModelConfig, uuid.UUID(str(cfg_id)))
        if config_sees_images(tier):
            return True
    return False


# ----------------------------------------------------- the in-process engine


async def read_run_images(
    db: AsyncSession, files: RunFiles, arguments: Mapping[str, Any]
) -> dict[str, Any] | str:
    """What the isolated shell does for a workspace, for the run's files: each
    named file (an id, `file:<id>` or a unique name), under the rules an
    `x-oc8-file` argument resolves by, read into the call's `local_result`
    -- or why the whole call is refused. A file that is too large is never
    loaded; `check_local_result` checks every image again all the same."""
    from oc8.agent.run_files import FileReferenceError, unresolved_file_message
    from oc8.data_rights.touched import inherit_from_files
    from oc8.storage import s3

    paths = requested_paths(arguments)
    if isinstance(paths, str):
        return paths
    images: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    for ref in paths:
        try:
            row = await files.find(db, ref)
        except FileReferenceError as exc:
            errors.append({"path": ref, "reason": str(exc)})
            continue
        if row is None:
            errors.append({"path": ref, "reason": unresolved_file_message(ref)})
            continue
        if row.size_bytes > MAX_IMAGE_BYTES:
            errors.append(
                {"path": ref, "reason": f"larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB"}
            )
            continue
        await inherit_from_files(db, await db.get_one(m.AgentRun, files.run_id), [row.id])
        data = await s3.get_object(row.bucket_key)
        content_type = sniff_image(data[:16])
        if content_type is None:
            errors.append({"path": ref, "reason": "not a PNG, JPEG or WebP image"})
            continue
        images.append(
            {"path": ref, "content_type": content_type, "data_b64": base64.b64encode(data).decode()}
        )
    return {"images": images, "errors": errors}


def viewed_images_parts(
    pending: Sequence[Mapping[str, Any]], refusal: str | None = None
) -> list[ContentPart]:
    """`viewed_images_content` as message parts: the one user message the
    engine appends after the turn's tool results."""
    return _as_parts(viewed_images_content(pending, refusal))


def _as_parts(content: Sequence[Mapping[str, Any]]) -> list[ContentPart]:
    """Message content in the transcript's JSON form, as message parts."""
    parts: list[ContentPart] = []
    for part in content:
        if part.get("type") == "image":
            parts.append(
                ImagePart(
                    data=base64.b64decode(part["data"]),
                    content_type=str(part["content_type"]),
                    viewed_path=str(part.get("path", "")),
                )
            )
        else:
            parts.append(TextPart(text=str(part.get("text", ""))))
    return parts


def carry_viewed_image_parts(
    messages: Sequence[NeutralMessage], unshown: Sequence[ViewedImage] = ()
) -> list[dict[str, str]]:
    """`carry_viewed_images` for the engine's messages, then the images of
    the turn that paused (`unshown`, viewed but not appended yet): the newest
    `KEEP_VIEWED_IMAGES`, base64 as the run context stores them, none over
    `MAX_IMAGE_BYTES`."""
    found: list[tuple[str | None, bytes]] = []
    for i, j in _viewed_part_slots(messages):
        part = messages[i].content[j]
        assert isinstance(part, ImagePart)
        found.append((part.viewed_path, part.data))
    found.extend((image.path, image.data) for image in unshown)
    entries: list[dict[str, str]] = []
    for path, data in found:
        if len(data) > MAX_IMAGE_BYTES:
            continue
        entry = _carried_entry(path, base64.b64encode(data).decode())
        if entry is not None:
            entries.append(entry)
    return entries[-KEEP_VIEWED_IMAGES:]


def carried_images_parts(carried: Any) -> list[ContentPart]:
    """`carried_images_content` as message parts, for the engine."""
    return _as_parts(carried_images_content(carried))


def _viewed_part_slots(messages: Sequence[NeutralMessage]) -> list[tuple[int, int]]:
    return [
        (i, j)
        for i, message in enumerate(messages)
        if isinstance(message.content, list)
        for j, part in enumerate(message.content)
        if isinstance(part, ImagePart) and part.viewed_path is not None
    ]


def _replace_part(messages: list[NeutralMessage], i: int, j: int, text: str) -> None:
    message = messages[i]
    assert isinstance(message.content, list)
    content = list(message.content)
    content[j] = TextPart(text=text)
    messages[i] = replace(message, content=content)


def cap_viewed_image_parts(messages: list[NeutralMessage], keep: int = KEEP_VIEWED_IMAGES) -> int:
    """`cap_viewed_images` for a list of messages, in place."""
    slots = _viewed_part_slots(messages)
    dropped = slots[:-keep] if keep > 0 else slots
    for i, j in dropped:
        part = messages[i].content[j]
        assert isinstance(part, ImagePart)
        _replace_part(messages, i, j, omitted_text(part.viewed_path or ""))
    return len(dropped)


def drop_viewed_image_parts(messages: list[NeutralMessage], reason: str) -> int:
    """`drop_viewed_images` for a list of messages, in place."""
    slots = _viewed_part_slots(messages)
    for i, j in slots:
        part = messages[i].content[j]
        assert isinstance(part, ImagePart)
        _replace_part(messages, i, j, f"[image {part.viewed_path} not shown: {reason}]")
    return len(slots)


def holds_viewed_image_parts(messages: Sequence[NeutralMessage]) -> bool:
    """Whether any message shows an image the agent viewed with the tool."""
    return bool(_viewed_part_slots(messages))
