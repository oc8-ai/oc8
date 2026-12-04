"""Page images of a file, rendered by oc8 from its stored bytes.

The approver of a held upload sees what goes out: these images are rendered
from the very attachment the held call names, never taken from anything the
agent made. One short-lived sandbox per render:

- the seed holds that file's bytes and nothing else;
- the network is off (`network_disabled`, no network attached);
- memory, CPU and processes are the isolated runtime's limits;
- LibreOffice converts the document to PDF with a hardened profile
  (`oc8.previews.profile`), Poppler draws the first pages at 60 dpi;
- the images are read back through `get_archive` and
  `safe_extract_to_memory`, capped, and only real PNGs are kept.

A render that fails, takes too long or is not possible here ends in no
images and a `note`. It is logged, never raised: a card without a preview is
still a card.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.config import get_settings
from oc8.db.session import tenant_session
from oc8.previews.profile import registry_modifications
from oc8.runtime.run_state import pack_files
from oc8.sandbox import SandboxDriver, SandboxSpec, ScratchDir, sandbox_session
from oc8.sandbox.archive import safe_extract_to_memory
from oc8.sandbox.naming import container_name
from oc8.sandbox.reaper import RUN_LABEL, TENANT_LABEL
from oc8.sandbox.types import SandboxError
from oc8.storage import s3
from oc8.storage.attachments import (
    DOCX_CONTENT_TYPE,
    PPTX_CONTENT_TYPE,
    XLSX_CONTENT_TYPE,
    store_attachment_bytes,
)

logger = logging.getLogger(__name__)

SessionOpener = Callable[[uuid.UUID], AbstractAsyncContextManager[AsyncSession]]

#: The most pages a card shows of one file.
MAX_PREVIEW_PAGES = 3
#: The note of a file whose type has no preview.
NO_PREVIEW_FOR_TYPE = "There is no preview for this type of file."
#: The runtime feature that says the image can render (LibreOffice, Poppler).
OFFICE_FEATURE = "office"
#: What a document is rendered as, by its stored type: the name it gets in
#: the sandbox. Never the file's own name -- nothing the agent chose reaches
#: the render command.
RENDERABLE: dict[str, str] = {
    DOCX_CONTENT_TYPE: "docx",
    XLSX_CONTENT_TYPE: "xlsx",
    PPTX_CONTENT_TYPE: "pptx",
    "application/pdf": "pdf",
}
#: Where the render happens: a scratch dir, the only writable place.
RENDER_ROOT = "/render"
_SCRATCH_MB = 512
#: One page image at 60 dpi is tens of kilobytes; a page drawn huge is cut
#: off here rather than read back whole.
_MAX_PAGE_BYTES = 4 * 1024 * 1024
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_PAGE_NAME = re.compile(r"page-(\d+)\.png")
#: How long the sandbox may outlive the render's own timeout before the
#: driver's reaper may remove it (a worker that died mid-render).
_LIFETIME_SLACK_S = 120


@dataclass(frozen=True)
class PreviewResult:
    """The stored page images, in page order, or none and why not."""

    previews: list[uuid.UUID] = field(default_factory=list)
    note: str | None = None


def unavailable_reason() -> str | None:
    """Why this deployment renders no preview, or None when it does."""
    settings = get_settings()
    if not settings.preview_render_enabled:
        return "Previews are switched off."
    if OFFICE_FEATURE not in settings.agent_runtime_features:
        return "This deployment's runtime image cannot render documents."
    return None


def render_command(ext: str, max_pages: int, timeout_s: int) -> list[str]:
    """The sandbox's command: the hardened profile, the document to PDF (a
    PDF as it is), and its first `max_pages` pages as PNG images under
    `out/`. Each tool is bounded by `timeout`, and killed past it."""
    pages = max(1, int(max_pages))
    limit = max(1, int(timeout_s))
    doc = f"work/document.{ext}"
    convert = (
        f"timeout -s KILL {limit} soffice "
        f"-env:UserInstallation=file://{RENDER_ROOT}/profile "
        "--headless --norestore --nologo --nodefault --nolockcheck "
        f"--convert-to pdf --outdir {RENDER_ROOT}/work {RENDER_ROOT}/{doc} "
        "> tmp/convert.log 2>&1\n"
        if ext != "pdf"
        else ""
    )
    script = (
        "set -eu\n"
        "umask 077\n"
        f"cd {RENDER_ROOT}\n"
        "mkdir -p home tmp work out profile/user\n"
        "cat > profile/user/registrymodifications.xcu <<'OC8_PROFILE'\n"
        f"{registry_modifications()}"
        "OC8_PROFILE\n"
        f"cp in/document.{ext} {doc}\n"
        f"{convert}"
        f"timeout -s KILL {limit} pdftoppm -png -r 60 -f 1 -l {pages} "
        "work/document.pdf out/page\n"
    )
    return ["sh", "-c", script]


def _seed_mode(name: str, is_dir: bool) -> int:
    # The scratch root stays open to the sandbox's user (like /tmp); the
    # input is read-only to everybody.
    if name == RENDER_ROOT.strip("/"):
        return 0o1777
    return 0o555 if is_dir else 0o444


def render_spec(
    raw: bytes, ext: str, *, max_pages: int, tenant_id: uuid.UUID, run_id: uuid.UUID | None
) -> SandboxSpec:
    settings = get_settings()
    timeout_s = settings.preview_render_timeout_s
    labels = {TENANT_LABEL: str(tenant_id)}
    if run_id is not None:
        labels[RUN_LABEL] = str(run_id)
    return SandboxSpec(
        image=settings.agent_runtime_image,
        name=container_name("preview", "render", run_id),
        labels=labels,
        # Nothing of the control plane: no token, no URL.
        env={
            "HOME": f"{RENDER_ROOT}/home",
            "TMPDIR": f"{RENDER_ROOT}/tmp",
            "SAL_USE_VCLPLUGIN": "svp",
        },
        workdir=RENDER_ROOT,
        command=render_command(ext, max_pages, timeout_s),
        # No network at all: not the agents' network, not the default bridge.
        network_disabled=True,
        network=None,
        egress="none",
        # Not `read_only`: the drivers refuse it with a seed or a scratch dir,
        # and the render needs both. HOME and TMPDIR point into the scratch
        # dir; the rest of the root is the throwaway container's own.
        mem_limit=settings.agent_runtime_mem_limit,
        pids_limit=settings.agent_runtime_pids_limit,
        cpu_limit=settings.agent_runtime_cpu_limit,
        scratch=(ScratchDir(RENDER_ROOT, _SCRATCH_MB),),
        seed=pack_files(
            {f"in/document.{ext}": raw}, prefix=RENDER_ROOT.strip("/"), mode_for=_seed_mode
        ),
        max_lifetime_s=timeout_s + _LIFETIME_SLACK_S,
        user=settings.sandbox_user or None,
    )


def _pages(files: dict[str, bytes], max_pages: int) -> list[bytes]:
    """The page images among what came back, in page order: only names
    Poppler gives, only real PNGs, at most `max_pages`."""
    numbered: list[tuple[int, bytes]] = []
    for name, data in files.items():
        found = _PAGE_NAME.fullmatch(posixpath.basename(name))
        if found is None or posixpath.dirname(name) not in ("", "."):
            continue
        if not data.startswith(_PNG_MAGIC) or len(data) > _MAX_PAGE_BYTES:
            continue
        numbered.append((int(found.group(1)), data))
    return [data for _, data in sorted(numbered)[:max_pages]]


#: Renders running at once in this process, at most
#: `preview_render_concurrency`. One per event loop: an asyncio semaphore
#: belongs to the loop it first waits on.
_slots: dict[int, tuple[int, asyncio.Semaphore]] = {}


def _render_slots() -> asyncio.Semaphore:
    size = max(1, int(get_settings().preview_render_concurrency))
    key = id(asyncio.get_running_loop())
    held = _slots.get(key)
    if held is None or held[0] != size:
        held = (size, asyncio.Semaphore(size))
        _slots.clear()
        _slots[key] = held
    return held[1]


async def render_pages(
    raw: bytes,
    ext: str,
    *,
    max_pages: int,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID | None,
    driver: SandboxDriver | None = None,
) -> list[bytes]:
    """The first pages of the document `raw` as PNG bytes. Waits for one of
    `preview_render_concurrency` slots first; the timeout counts from when
    the render starts. Raises `TimeoutError` past
    `preview_render_timeout_s`, `SandboxError` when the render fails."""
    timeout_s = get_settings().preview_render_timeout_s
    spec = render_spec(raw, ext, max_pages=max_pages, tenant_id=tenant_id, run_id=run_id)
    cap = max_pages * _MAX_PAGE_BYTES
    async with _render_slots():
        async with asyncio.timeout(timeout_s):
            async with sandbox_session(spec, driver=driver) as (drv, handle):
                code = await drv.wait(handle, timeout_s=timeout_s)
                if code != 0:
                    raise SandboxError(f"the render exited with {code}")
                archive = await drv.get_archive(handle, f"{RENDER_ROOT}/out", max_bytes=cap + 65536)
    files = safe_extract_to_memory(
        archive, max_members=max_pages + 8, max_total_bytes=cap, on_link="skip"
    )
    return _pages(files, max_pages)


@dataclass(frozen=True)
class Source:
    """What a render needs of a stored file, read in one short session."""

    raw: bytes = field(repr=False)
    ext: str
    owner: uuid.UUID


async def load_source(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    attachment_id: uuid.UUID,
    run_id: uuid.UUID | None = None,
) -> Source | str:
    """The file's bytes, its render type and the run its pages belong to
    (`run_id`; by default the run that owns the file), or the note saying
    why there is nothing to render."""
    note = unavailable_reason()
    if note is not None:
        return note
    row = (
        await db.execute(
            select(m.FileAttachment).where(
                m.FileAttachment.id == attachment_id, m.FileAttachment.tenant_id == tenant_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return "The file is no longer there."
    ext = RENDERABLE.get(row.content_type)
    if ext is None:
        return NO_PREVIEW_FOR_TYPE
    owner = run_id or (row.owner_id if row.owner_type == "agent_run" else None)
    if owner is None:
        return "The file belongs to no run."
    return Source(raw=await s3.get_object(row.bucket_key), ext=ext, owner=owner)


async def render_source(
    source: Source,
    *,
    tenant_id: uuid.UUID,
    attachment_id: uuid.UUID,
    max_pages: int = MAX_PREVIEW_PAGES,
    driver: SandboxDriver | None = None,
) -> list[bytes] | str:
    """The page images of `source`, or the note saying why there are none.
    Opens no database session: a render can take a minute. Never raises."""
    pages = max(1, min(int(max_pages), MAX_PREVIEW_PAGES))
    try:
        images = await render_pages(
            source.raw,
            source.ext,
            max_pages=pages,
            tenant_id=tenant_id,
            run_id=source.owner,
            driver=driver,
        )
    except TimeoutError:
        logger.warning("preview of file %s: the render timed out", attachment_id)
        return f"Rendering took longer than {get_settings().preview_render_timeout_s} s."
    except Exception:
        logger.warning("preview of file %s: the render failed", attachment_id, exc_info=True)
        return "The file could not be rendered."
    return images or "The render produced no page."


async def store_pages(
    db: AsyncSession, *, tenant_id: uuid.UUID, owner: uuid.UUID, images: list[bytes]
) -> list[uuid.UUID]:
    """Keep the page images as files of the run `owner`, in page order."""
    kept: list[uuid.UUID] = []
    for number, image in enumerate(images, start=1):
        stored = await store_attachment_bytes(
            db,
            tenant_id=tenant_id,
            owner_type="agent_run",
            owner_id=owner,
            filename=f"preview-{number}.png",
            raw=image,
            content_type="image/png",
        )
        kept.append(stored.id)
    return kept


async def render_previews(
    *,
    tenant_id: uuid.UUID,
    attachment_id: uuid.UUID,
    max_pages: int = MAX_PREVIEW_PAGES,
    run_id: uuid.UUID | None = None,
    driver: SandboxDriver | None = None,
    open_session: SessionOpener = tenant_session,
) -> PreviewResult:
    """Render the first pages of the attachment and keep them as files of
    the run. The file is read in one short session and the pages stored in
    another; none is open while the sandbox runs. Never raises: anything
    that goes wrong is a `note`."""
    try:
        async with open_session(tenant_id) as db:
            source = await load_source(
                db, tenant_id=tenant_id, attachment_id=attachment_id, run_id=run_id
            )
    except Exception:
        logger.warning("preview of file %s: reading it failed", attachment_id, exc_info=True)
        return PreviewResult(note="The file could not be read.")
    if isinstance(source, str):
        return PreviewResult(note=source)
    images = await render_source(
        source, tenant_id=tenant_id, attachment_id=attachment_id, max_pages=max_pages, driver=driver
    )
    if isinstance(images, str):
        return PreviewResult(note=images)
    try:
        async with open_session(tenant_id) as db:
            kept = await store_pages(db, tenant_id=tenant_id, owner=source.owner, images=images)
    except Exception:
        logger.warning("preview of file %s: storing a page failed", attachment_id, exc_info=True)
        return PreviewResult(note="The preview could not be stored.")
    return PreviewResult(previews=kept)
