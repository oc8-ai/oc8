"""A skill's own files -- its references/, assets/ and scripts/ -- for both
shapes of `SkillDefinition.reference_root`:

- ``<capa>/<subpath>``: a capa-installed skill, on disk under the capa's
  folder (resolved with `capas.discovery.find_plugin` at call time);
- ``imported:<skill_version_id>``: a skill imported from a repository, its
  files in `ImportedSkillFile` rows pinned to that exact version.

The one reader for both: `read_reference_file` serves one file to the model,
the isolated runtime seeds all of them into the run container. Nothing outside
the three subdirectories is ever served, whatever else a skill's folder holds
(its manifest, guardrails, setup forms, secrets, ...).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.capas.discovery import find_plugin

if TYPE_CHECKING:
    # Only a type here: skills.runtime reaches agent.control_tools, which
    # imports this module.
    from oc8.skills.runtime import LoadedSkill

#: Where a skill's own material may live -- matches skills.importer.parse_skill's
#: detection and capas.manifest.SkillTemplateSpec.reference_root's docstring.
REFERENCE_SUBDIRS: Final = frozenset({"references", "assets", "scripts"})

#: Run-context key: skill version id -> where that skill's files are in the
#: run's container. Only skills the isolated runtime actually seeded are in
#: it; the prompt names the path from it (api.v1.internal_agent).
SKILL_FILES_KEY: Final = "skill_files"

_IMPORTED = "imported:"

#: Looks a capa up by name (`capas.discovery.find_plugin`'s shape).
FindPlugin = Callable[[str], Any]


class SkillFileError(Exception):
    """A skill file that cannot be served; the message is for the model."""


def skill_dir_name(skill: LoadedSkill) -> str:
    """The folder a skill's files go in: a capa skill's own folder name, an
    imported skill's name made path-safe -- and that name too for a capa
    root whose last segment names no folder (``.``, ``..``, empty)."""
    from oc8.skills.runtime import slugify  # deferred, see the imports above

    root = skill.definition.reference_root or ""
    last = root.rsplit("/", 1)[-1]
    if root.startswith(_IMPORTED) or last in ("", ".", ".."):
        return slugify(skill.name)
    return last


def _imported_version(skill: LoadedSkill) -> uuid.UUID:
    root = skill.definition.reference_root or ""
    try:
        return uuid.UUID(root.removeprefix(_IMPORTED))
    except ValueError:
        raise SkillFileError(f"'{skill.name}' has a malformed reference_root") from None


def _capa_base(skill: LoadedSkill, find: FindPlugin | None) -> Path:
    capa_name, _, subpath = (skill.definition.reference_root or "").partition("/")
    plugin = (find or find_plugin)(capa_name)
    if plugin is None or not plugin.valid:
        raise SkillFileError(f"'{skill.name}'s capa is not installed here")
    return (Path(plugin.path) / subpath).resolve()


def _within(base: Path, target: Path) -> bool:
    try:
        target.relative_to(base)
    except ValueError:
        return False
    return True


async def read_skill_file(
    db: AsyncSession | None,
    *,
    tenant_id: uuid.UUID,
    skill: LoadedSkill,
    rel_path: str,
    find: FindPlugin | None = None,
) -> bytes:
    """One file of ``skill``, by its path relative to the skill's folder.

    Raises `SkillFileError` for a skill without files, a path outside the
    three subdirectories, or a file that is not there. ``find`` replaces
    `find_plugin` (a caller that resolves capas its own way)."""
    if not skill.definition.reference_root:
        raise SkillFileError(f"'{skill.name}' has no reference files")
    normalized = rel_path.replace("\\", "/").lstrip("/")
    segments = normalized.split("/")
    if segments[0] not in REFERENCE_SUBDIRS or ".." in segments:
        raise SkillFileError(
            "path must start with references/, assets/, or scripts/ and stay "
            "within the skill's own directory"
        )
    if skill.definition.reference_root.startswith(_IMPORTED):
        version_id = _imported_version(skill)
        if db is None:
            raise SkillFileError(f"'{skill.name}'s files need the database")
        content = (
            await db.execute(
                select(m.ImportedSkillFile.content).where(
                    m.ImportedSkillFile.tenant_id == tenant_id,
                    m.ImportedSkillFile.skill_version_id == version_id,
                    m.ImportedSkillFile.rel_path == normalized,
                )
            )
        ).scalar_one_or_none()
        if content is None:
            raise SkillFileError(f"no such file: {rel_path}")
        return bytes(content)
    base = _capa_base(skill, find)
    target = (base / normalized).resolve()
    # The RESOLVED file must sit inside the subdirectory it was named under,
    # not merely inside the skill's folder: a link (`scripts/x -> ../plugin
    # .toml`, or a subdirectory that is itself a link to `.`) must not reach
    # the skill's manifest, setup or secrets beside it.
    if not _within(base / segments[0], target):
        raise SkillFileError("path escapes the skill's own directory")
    if not target.is_file():
        raise SkillFileError(f"no such file: {rel_path}")
    return target.read_bytes()


async def skill_files(
    db: AsyncSession | None,
    *,
    tenant_id: uuid.UUID,
    skill: LoadedSkill,
    find: FindPlugin | None = None,
) -> dict[str, bytes]:
    """Every file under ``skill``'s three subdirectories, keyed by its path
    relative to the skill's folder; empty for a skill without files. A
    subdirectory that is a link is left out, and so is a file whose link
    leads out of its own subdirectory."""
    root = skill.definition.reference_root
    if not root:
        return {}
    if root.startswith(_IMPORTED):
        version_id = _imported_version(skill)
        if db is None:
            raise SkillFileError(f"'{skill.name}'s files need the database")
        rows = (
            await db.execute(
                select(m.ImportedSkillFile.rel_path, m.ImportedSkillFile.content).where(
                    m.ImportedSkillFile.tenant_id == tenant_id,
                    m.ImportedSkillFile.skill_version_id == version_id,
                )
            )
        ).tuples()
        out: dict[str, bytes] = {}
        for rel, content in rows:
            segments = rel.split("/")
            if segments[0] in REFERENCE_SUBDIRS and ".." not in segments and len(segments) > 1:
                out[rel] = bytes(content)
        return out
    base = _capa_base(skill, find)
    found: dict[str, bytes] = {}
    for sub in sorted(REFERENCE_SUBDIRS):
        folder = base / sub
        if folder.is_symlink() or not folder.is_dir() or folder.resolve() != folder:
            continue
        for path in sorted(folder.rglob("*")):
            resolved = path.resolve()
            if not resolved.is_file() or not _within(folder, resolved):
                continue
            found[path.relative_to(base).as_posix()] = resolved.read_bytes()
    return found
