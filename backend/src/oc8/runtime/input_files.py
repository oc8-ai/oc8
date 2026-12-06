"""The files an isolated run finds in ``/workspace/input/``.

On a run's first leg the isolated runtime seeds the original bytes of the
files of the conversation it answers -- by the rule of the chat-file tools
(``control_tools.owner_run_chat_files``: the run's own chat, on its owner's
own turn, only the branch it answers; never another chat's file, nor one
uploaded but not sent yet) -- and of the agent's Instructions files. Later
legs carry them on in the saved workspace (``oc8.runtime.workspace_state``).

Newest files first, until ``run_input_max_files`` or ``run_input_max_bytes``
is reached; what does not fit is left out and named to the agent in one line
of its first prompt (``input_note``). Names are made safe (no directories,
no ``..``, no control characters) and unique (``report (2).pptx``).
"""

from __future__ import annotations

import logging
import posixpath
import re
import shlex
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.config import get_settings
from oc8.runtime.fencing import one_line
from oc8.runtime.workspace import MAX_OUTPUT_SEGMENT_BYTES, sanitize_output_name
from oc8.storage import s3

logger = logging.getLogger(__name__)

#: Where the files are in the sandbox, and under ``/workspace`` in the seed.
INPUT_PATH = "/workspace/input/"
INPUT_SUBDIR = "input"
#: Run-context marker: the run's ``/workspace/input/`` was seeded (on its
#: first leg), so a later leg does not seed it again.
INPUT_SEEDED_KEY = "workspace_input_seeded"
#: The name a file whose own name leaves nothing usable is given.
_FALLBACK_NAME = "file"
#: The most characters of one file name on oc8's own lines.
_NAME_CHARS = 120
#: The most left-out files ``input_note`` names; the rest are counted.
_MAX_SKIPPED_NAMED = 20


@dataclass(frozen=True)
class InputFiles:
    #: Safe, unique basename -> the file's original bytes.
    files: dict[str, bytes] = field(default_factory=dict)
    #: The files left out, each as ``"<name> (<why>)"``.
    skipped: list[str] = field(default_factory=list)


def _safe_name(filename: str) -> str:
    """A basename that can only land directly under the input directory."""
    clean = sanitize_output_name(filename.replace("\\", "/"))
    return posixpath.basename(clean) if clean else _FALLBACK_NAME


def _size(n: int) -> str:
    mb = 1024 * 1024
    return f"{n // mb} MB" if n >= mb else f"{n} bytes"


def _unique(name: str, taken: set[str]) -> str:
    """`name`, or `name (2)`, `name (3)`, ... -- the first not in `taken`.
    The suffix never takes a name over `MAX_OUTPUT_SEGMENT_BYTES`: the stem
    is shortened to make room, and the extension kept."""
    if name not in taken:
        return name
    stem, ext = posixpath.splitext(name)
    if not stem:  # ".env": the whole name is the stem
        stem, ext = name, ""
    n = 2
    while True:
        suffix = f" ({n}){ext}"
        room = MAX_OUTPUT_SEGMENT_BYTES - len(suffix.encode())
        candidate = stem.encode()[: max(room, 1)].decode(errors="ignore") + suffix
        if candidate not in taken:
            return candidate
        n += 1


def unique_input_name(filename: str, taken: Iterable[str]) -> str:
    """The name a file gets in ``/workspace/input/``: safe (`_safe_name`, so
    it can only land directly in that directory) and unique among `taken`
    (``report (2).pptx``) -- the same naming the seeded files get, for a file
    a tool fetches into a run that is already going."""
    return _unique(_safe_name(filename), set(taken))


async def _candidates(db: AsyncSession, *, run: m.AgentRun) -> list[m.FileAttachment]:
    from oc8.agent.control_tools import owner_run_chat_files

    agent = await db.get(m.Agent, run.agent_id)
    if agent is None or agent.tenant_id != run.tenant_id:
        return []
    chat = await owner_run_chat_files(db, tenant_id=run.tenant_id, agent=agent, run_id=run.id)
    instructions = (
        (
            await db.execute(
                select(m.FileAttachment).where(
                    m.FileAttachment.tenant_id == run.tenant_id,
                    m.FileAttachment.owner_type == "agent_instructions",
                    m.FileAttachment.owner_id == agent.id,
                )
            )
        )
        .scalars()
        .all()
    )

    def newest_first(rows: list[m.FileAttachment]) -> list[m.FileAttachment]:
        return sorted(rows, key=lambda row: (row.created_at, row.id), reverse=True)

    # The conversation's own files before the agent's standing ones.
    return newest_first(chat) + newest_first(list(instructions))


async def run_input_files(db: AsyncSession, *, run: m.AgentRun) -> InputFiles:
    """What ``run``'s ``/workspace/input/`` holds. Never raises for a single
    file: one that cannot be read is skipped (and logged)."""
    settings = get_settings()
    max_bytes, max_files = settings.run_input_max_bytes, settings.run_input_max_files
    files: dict[str, bytes] = {}
    skipped: list[str] = []
    total = 0
    for row in await _candidates(db, run=run):
        name = _unique(_safe_name(row.filename), set(files))
        shown = one_line(name, _NAME_CHARS)
        if len(files) >= max_files:
            skipped.append(f"{shown} (more than {max_files} files)")
            continue
        if total + row.size_bytes > max_bytes:
            skipped.append(f"{shown} (over the {_size(max_bytes)} limit for all files)")
            continue
        try:
            raw = await s3.get_object(row.bucket_key)
        except Exception:
            logger.warning("run %s: file %s could not be read", run.id, row.id, exc_info=True)
            skipped.append(f"{shown} (could not be read)")
            continue
        files[name] = raw
        total += len(raw)
    return InputFiles(files=files, skipped=skipped)


def input_note(inputs: InputFiles) -> str | None:
    """The lines the run's first prompt gets about ``/workspace/input/``:
    which files are there, and which were left out and why -- at most
    `_MAX_SKIPPED_NAMED` of those, the rest counted. Every name on one line
    and bounded (`one_line`). None when there is nothing to say."""
    lines = []
    if inputs.files:
        lines.append(
            f"Files attached to this conversation are in {INPUT_PATH}: "
            + ", ".join(one_line(name, _NAME_CHARS) for name in sorted(inputs.files))
            + "."
        )
    if inputs.skipped:
        named = inputs.skipped[:_MAX_SKIPPED_NAMED]
        more = len(inputs.skipped) - len(named)
        lines.append(
            f"These files were not put into {INPUT_PATH}: "
            + "; ".join(named)
            + (f"; and {more} more" if more else "")
            + "."
        )
    return "\n".join(lines) or None


#: What a name in a fetch command may hold: it is spoken in a shell command
#: the agent runs, and the name came from a tool -- a stranger.
_COMMAND_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
#: The most characters of a fetched file's stem in its command name.
_COMMAND_STEM_CHARS = 80
#: The env var a CLI sandbox carries the run's own token in.
TOKEN_ENV = "OC8_TOKEN"
#: How long the fetch command waits for the run's file endpoint.
FETCH_TIMEOUT_S = 120


def fetched_input_name(filename: str, file_id: uuid.UUID) -> str:
    """The name a fetched run file gets in a CLI sandbox's ``/workspace/input/``:
    only ``[A-Za-z0-9._-]``, never hidden, and unique by construction -- the
    gateway cannot list the sandbox -- through the file id's first block
    (``report-01a24543.pdf``)."""
    stem, ext = posixpath.splitext(_safe_name(filename))
    stem = _COMMAND_NAME_UNSAFE.sub("_", stem).strip("._-")[:_COMMAND_STEM_CHARS] or _FALLBACK_NAME
    ext = _COMMAND_NAME_UNSAFE.sub("", ext)[:16]
    return f"{stem}-{file_id.hex[:8]}{ext if len(ext) > 1 else ''}"


def fetch_command(*, url: str, path: str) -> str:
    """One shell command that pulls the run file at `url` (the run's file
    endpoint) to `path`, authorised by the run's token from the sandbox's env
    (`TOKEN_ENV`) -- so neither the token nor the bytes ever appear in the
    model's text. Python's standard library only: every CLI image has it."""
    program = (
        "import os,urllib.request as u;"
        f"q=u.Request({url!r},headers={{'Authorization':'Bearer '+os.environ[{TOKEN_ENV!r}]}});"
        # Fetched whole before anything is written: a failed fetch leaves no
        # empty file behind.
        f"b=u.urlopen(q,timeout={FETCH_TIMEOUT_S}).read();"
        f"os.makedirs({posixpath.dirname(path)!r},exist_ok=True);"
        f"open({path!r},'wb').write(b);"
        f"print({path!r})"
    )
    return f"python3 -c {shlex.quote(program)}"
