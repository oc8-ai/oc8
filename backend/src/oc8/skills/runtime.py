"""Load an agent's enabled skills and shape them for the agent loop (§6.5).

Mirrors the retriever shape of `memory.router.retrieve_context` (§10) and
`knowledge.retrieval.retrieve_kb_context` (§11) so the engine reads
consistently: an async loader returning data, plus pure formatters that return
"" when there is nothing to say.

Degrades rather than raises. A skill whose definition cannot be parsed, or whose
version row has gone, is skipped with a warning -- it must not fail a run that
is otherwise fine.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from oc8 import models as m
from oc8.config import get_settings
from oc8.modelrouter import NeutralTool
from oc8.skills.schema import SkillDefinition, SkillDefinitionError, parse_definition

logger = logging.getLogger(__name__)

SKILL_TOOL_PREFIX = "skill_"


@dataclass(frozen=True)
class LoadedSkill:
    skill_id: uuid.UUID
    skill_version_id: uuid.UUID
    name: str
    description: str
    tool_name: str
    definition: SkillDefinition
    creator_id: uuid.UUID | None


def slugify(value: str) -> str:
    out = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return out or "skill"


async def _held_rows(
    db: AsyncSession,
    rows: Sequence[tuple[m.SkillAssignment, m.SkillVersion | None, m.Skill | None]],
    entries: dict[str, list[Any]],
    tenant_id: uuid.UUID,
) -> list[tuple[m.SkillAssignment, m.SkillVersion | None, m.Skill | None]]:
    """`rows` as the owner confirmed them (`held_skill_entries`): an
    assignment they did not confirm is left out, one whose version moved
    since runs the confirmed version. `SkillVersion` rows never change, so
    the confirmed one, read by id, is exactly what they confirmed."""
    kept = [(a, v, s) for a, v, s in rows if str(a.id) in entries]
    wanted = {uuid.UUID(entries[str(a.id)][0]) for a, _v, _s in kept}
    moved = wanted - {a.skill_version_id for a, _v, _s in kept}
    confirmed: dict[uuid.UUID, tuple[m.SkillVersion, m.Skill | None]] = {}
    if moved:
        found = await db.execute(
            select(m.SkillVersion, m.Skill)
            .outerjoin(m.Skill, m.Skill.id == m.SkillVersion.skill_id)
            .where(m.SkillVersion.tenant_id == tenant_id, m.SkillVersion.id.in_(moved))
        )
        confirmed = {version.id: (version, skill) for version, skill in found.tuples()}
    out: list[tuple[m.SkillAssignment, m.SkillVersion | None, m.Skill | None]] = []
    for assignment, version, skill in kept:
        version_id = uuid.UUID(entries[str(assignment.id)][0])
        if version_id != assignment.skill_version_id:
            version, skill = confirmed.get(version_id, (None, None))
        out.append((assignment, version, skill))
    return out


def reaches_agent(agent: m.Agent) -> ColumnElement[bool]:
    """An assignment that reaches `agent`: its own, its department's, or the
    tenant's."""
    return or_(
        m.SkillAssignment.agent_id == agent.id,
        m.SkillAssignment.department_id == agent.department_id,
        and_(
            m.SkillAssignment.agent_id.is_(None),
            m.SkillAssignment.department_id.is_(None),
        ),
    )


async def load_assigned_skills(
    db: AsyncSession,
    *,
    agent: m.Agent,
    tenant_id: uuid.UUID,
    pinned: Mapping[str, Any] | None = None,
) -> list[LoadedSkill]:
    """The agent's enabled skills, narrowest assignment first. An agent in a
    department with an owner runs on the skills the owner confirmed
    (`connections.confirmation.held_skill_entries`), with the name and
    description they confirmed: a newer assignment, version or text waits
    for them, a removal applies at once.

    After them, the skills the agent has by themselves
    (`auto_assigned_skills`): never held, and never a second time beside an
    assignment of the same skill. A run passes its resolved version as
    `pinned` (`agents.versioning.resolve_version`): which of those apply
    follows the version the run executes, not the live row's draft."""
    # Deferred: confirmation reaches the agent package, which imports this module.
    from oc8.connections.confirmation import held_skill_entries

    rows: Sequence[tuple[m.SkillAssignment, m.SkillVersion | None, m.Skill | None]] = (
        (
            await db.execute(
                select(m.SkillAssignment, m.SkillVersion, m.Skill)
                .outerjoin(m.SkillVersion, m.SkillVersion.id == m.SkillAssignment.skill_version_id)
                .outerjoin(m.Skill, m.Skill.id == m.SkillVersion.skill_id)
                .where(
                    m.SkillAssignment.tenant_id == tenant_id,
                    m.SkillAssignment.enabled.is_(True),
                    # Three scopes, one query: what was given to this agent,
                    # what was given to its department, and what the tenant
                    # gives everyone. A standard set is turned on once and
                    # reaches whoever is hired afterwards without a second act.
                    reaches_agent(agent),
                )
                # Narrowest first, so a skill an agent was given personally wins
                # the de-duplication below over the same skill from a set.
                .order_by(
                    m.SkillAssignment.agent_id.is_(None),
                    m.SkillAssignment.department_id.is_(None),
                    m.SkillAssignment.created_at,
                )
            )
        )
        .tuples()
        .all()
    )
    entries = await held_skill_entries(db, agent)
    if entries is not None:
        rows = await _held_rows(db, rows, entries, tenant_id)

    out: list[LoadedSkill] = []
    used: set[str] = set()
    # The SAME skill can now reach an agent by more than one route -- personally,
    # through its department, and through a tenant-wide set. Offering it three
    # times would fill the tool list with skill_x, skill_x_2 and skill_x_3, all
    # identical. The rows arrive narrowest-first, so the first one wins.
    seen_versions: set[uuid.UUID] = set()
    for assignment, version, skill in rows:
        if version is not None and version.id in seen_versions:
            continue
        if version is None or skill is None:
            # There is no FK on skill_assignment.skill_version_id, so an
            # assignment can outlive the version it points at (e.g. the
            # version's skill was deleted). Skip it -- with a warning --
            # rather than fail a run that is otherwise fine. A held version
            # (`_held_rows`) that cannot be read is skipped the same way.
            logger.warning(
                "skipping assignment %s: skill version %s not found",
                assignment.id,
                assignment.skill_version_id,
            )
            continue
        try:
            definition = parse_definition(version.definition or {})
        except SkillDefinitionError as exc:
            logger.warning("skipping skill %s (version %s): %s", skill.id, version.id, exc)
            continue
        # What the model reads of the skill: as the owner confirmed it, for
        # an agent whose skills are held (`held_skill_entries`).
        name, description = skill.name, skill.description
        if entries is not None:
            name, description = entries[str(assignment.id)][2:4]
            if name is None:
                logger.warning("skipping assignment %s: confirmed without a name", assignment.id)
                continue
        base = f"{SKILL_TOOL_PREFIX}{slugify(definition.slug or name)}"
        tool_name = base
        suffix = 2
        while tool_name in used:
            tool_name = f"{base}_{suffix}"
            suffix += 1
        used.add(tool_name)
        seen_versions.add(version.id)
        out.append(
            LoadedSkill(
                skill_id=skill.id,
                skill_version_id=version.id,
                name=name,
                description=description or name,
                tool_name=tool_name,
                definition=definition,
                creator_id=skill.owner_user_id,
            )
        )
    # After the explicit ones, which win: an assignment of the same skill --
    # or of another copy of the same shared skill -- (here, or held for an
    # owner) is never offered twice.
    auto = await auto_assigned_skills(
        db, agent=agent, pinned=pinned, explicit={auto_group_of(s) for s in out}
    )
    for loaded in auto:
        tool_name, suffix = loaded.tool_name, 2
        while tool_name in used:
            tool_name = f"{loaded.tool_name}_{suffix}"
            suffix += 1
        used.add(tool_name)
        out.append(replace(loaded, tool_name=tool_name))
    return out


def auto_group_of(skill: LoadedSkill) -> str:
    """Skills with the same group reach an agent by themselves once: copies
    of one shared skill (`SkillDefinition.source_id`) shipped by several
    capas, or else the one skill itself."""
    return skill.definition.source_id or str(skill.skill_id)


@dataclass(frozen=True)
class AutoSkillCandidate:
    """A skill that applies to an agent by itself, before any assignment of
    it is considered: its SHIPPED version, the capa that ships it (internal
    name and display label) and its group (`auto_group_of`)."""

    skill: m.Skill
    version: m.SkillVersion
    capa: str
    capa_label: str
    group: str


def _shipped_skill_names(manifest: Any) -> set[str]:
    """The skill names a capa version's manifest ships."""
    if not isinstance(manifest, Mapping):
        return set()
    names: set[str] = set()
    pack = manifest.get("skill_pack")
    if isinstance(pack, Mapping) and isinstance(pack.get("skills"), list):
        names.update(
            str(spec["name"])
            for spec in pack["skills"]
            if isinstance(spec, Mapping) and spec.get("name")
        )
    template = manifest.get("skill_template")
    if isinstance(template, Mapping) and template.get("name"):
        names.add(str(template["name"]))
    return names


def runtime_offers(definition: Any, features: Collection[str]) -> bool:
    """Whether a runtime offering `features` (`Settings.
    agent_runtime_features`) has everything a definition's
    `requires_runtime` names. A malformed value fails closed."""
    wanted = definition.get("requires_runtime") if isinstance(definition, Mapping) else None
    if wanted is None:
        return True
    if not isinstance(wanted, list):
        return False
    return all(isinstance(token, str) and token in features for token in wanted)


def _requires_tools(definition: Any) -> list[Any] | None:
    """`requires.tools` of a definition, or None when it names no tool."""
    requires = definition.get("requires") if isinstance(definition, Mapping) else None
    tools = requires.get("tools") if isinstance(requires, Mapping) else None
    return tools if isinstance(tools, list) and tools else None


async def auto_skill_candidates(
    db: AsyncSession, *, agent: m.Agent, pinned: Mapping[str, Any] | None = None
) -> list[AutoSkillCandidate]:
    """The skills that reach `agent` without an assignment, every copy of a
    shared one included (`auto_assigned_skills` picks one per group).

    A candidate is a skill a capa enabled in the tenant ships with
    `auto_assign`, under the name it ships it by, as the SHIPPED version
    (`Skill.shipped_version_id`) -- never an admin's edit of it, nor their
    description: an auto skill reaches agents in departments that admin may
    not be able to write to, so what it says must be the capa's own text. An
    admin's customised version still reaches an agent through an explicit
    assignment, as before. The shipped version must name the tools it needs,
    all of them granted to the agent (`authz.pdp.missing_skill_requirements`),
    and the agent's runtime must offer a shell (`runtime.registry.
    runs_shell_work`) -- never the tenant Assistant, never in-process -- and
    whatever the skill's `requires_runtime` names (`runtime_offers`).

    `pinned` is the run's resolved version (`agents.versioning.
    resolve_version`): its runtime and narrowing decide, not the draft on the
    live row, which is the default for a caller with no run (the agent's
    Skills tab). Computed every time, never stored: take the tools away or
    move the agent in-process and the next run has no such skill."""
    # Deferred: both reach packages that import this module.
    from oc8.authz.pdp import missing_skill_requirements
    from oc8.runtime.registry import LIVE_ROW, runs_shell_work

    runtime_ref = pinned.get("runtime_ref") if pinned is not None else LIVE_ROW
    features = frozenset(get_settings().agent_runtime_features)
    if not runs_shell_work(agent, runtime_ref=runtime_ref):
        return []
    narrowing = (pinned.get("narrowing") if pinned is not None else agent.narrowing) or {}
    shipped = aliased(m.SkillVersion)
    rows = (
        await db.execute(
            select(m.Skill, shipped, m.Capa.name, m.CapaVersion.manifest)
            .join(shipped, shipped.id == m.Skill.shipped_version_id)
            .join(
                m.Capa,
                and_(m.Capa.tenant_id == m.Skill.tenant_id, m.Capa.name == m.Skill.author),
            )
            .join(m.CapaInstallation, m.CapaInstallation.capa_id == m.Capa.id)
            .join(m.CapaVersion, m.CapaVersion.id == m.Capa.current_version_id)
            .where(
                m.Skill.tenant_id == agent.tenant_id,
                m.Skill.origin == "store",
                m.Skill.deleted_at.is_(None),
                m.CapaInstallation.status == "enabled",
                shipped.definition["auto_assign"].as_boolean().is_(True),
            )
            # Capa first in name order: of several copies of one shared
            # skill, the first one an agent may use is the one it gets.
            .order_by(m.Capa.name, m.Skill.name, m.Skill.created_at)
        )
    ).tuples()
    candidates: list[AutoSkillCandidate] = []
    for skill, version, capa, manifest in rows:
        # Renamed by an admin: no longer the skill the capa ships by that
        # name, and its name is text the model reads.
        if skill.name not in _shipped_skill_names(manifest):
            continue
        if _requires_tools(version.definition) is None:
            continue
        # The image must offer what the skill's text relies on (LibreOffice,
        # say): the operator declares it, nothing is guessed.
        if not runtime_offers(version.definition, features):
            continue
        label = manifest.get("label") if isinstance(manifest, Mapping) else None
        source_id = (version.definition or {}).get("source_id")
        candidates.append(
            AutoSkillCandidate(
                skill=skill,
                version=version,
                capa=capa,
                capa_label=str(label or capa),
                group=source_id if isinstance(source_id, str) and source_id else str(skill.id),
            )
        )
    if not candidates:
        return []
    department = await db.get(m.Department, agent.department_id)
    frame = department.frame if department is not None else {}
    granted_kb_ids: set[str] | None = None
    out: list[AutoSkillCandidate] = []
    for candidate in candidates:
        requires = (candidate.version.definition or {}).get("requires") or {}
        if not isinstance(requires, dict):
            continue
        if requires.get("kbs") and granted_kb_ids is None:
            granted = await db.execute(
                select(m.KnowledgeGrant.kb_id).where(
                    m.KnowledgeGrant.grantee_id.in_([agent.id, agent.department_id])
                )
            )
            granted_kb_ids = {str(k) for k in granted.scalars().all()}
        if missing_skill_requirements(frame or {}, narrowing, requires, granted_kb_ids):
            continue
        out.append(candidate)
    return out


async def reaching_assignments(
    db: AsyncSession, *, agent: m.Agent, skill_ids: Collection[uuid.UUID]
) -> list[tuple[m.SkillAssignment, uuid.UUID]]:
    """Every live assignment of one of `skill_ids` that reaches `agent` -- its
    own, its department's or the tenant's -- whatever version it names, with
    the skill it is of."""
    if not skill_ids:
        return []
    rows = await db.execute(
        select(m.SkillAssignment, m.SkillVersion.skill_id)
        .join(m.SkillVersion, m.SkillVersion.id == m.SkillAssignment.skill_version_id)
        .where(
            m.SkillAssignment.tenant_id == agent.tenant_id,
            m.SkillAssignment.deleted_at.is_(None),
            m.SkillVersion.skill_id.in_(list(skill_ids)),
            reaches_agent(agent),
        )
        .order_by(m.SkillAssignment.created_at)
    )
    return list(rows.tuples().all())


def pick_auto(
    candidates: Sequence[AutoSkillCandidate], *, skip_groups: Collection[str]
) -> list[AutoSkillCandidate]:
    """One candidate per group, the first (capa name order), and none of a
    group in `skip_groups`."""
    out: list[AutoSkillCandidate] = []
    seen = set(skip_groups)
    for candidate in candidates:
        if candidate.group in seen:
            continue
        seen.add(candidate.group)
        out.append(candidate)
    return out


async def auto_assigned_skills(
    db: AsyncSession,
    *,
    agent: m.Agent,
    pinned: Mapping[str, Any] | None = None,
    explicit: Collection[str] = (),
) -> list[LoadedSkill]:
    """The skills `agent` has by themselves (`auto_skill_candidates`): one
    per group (`auto_group_of`), none of a group in `explicit` (the groups of
    the skills it already has through an assignment), and none of a group an
    assignment that reaches it switches off (`enabled = false`, on any copy).

    Not held for an owner's confirmation (`held_skill_entries`): such a skill
    adds instructions, never rights -- the tools it needs are already the
    agent's -- and only ever the shipping capa's own text (see
    `auto_skill_candidates`). The cost: an owner is not asked before one
    starts appearing in their agent's prompt."""
    candidates = await auto_skill_candidates(db, agent=agent, pinned=pinned)
    group_of = {c.skill.id: c.group for c in candidates}
    off = {
        group_of[skill_id]
        for assignment, skill_id in await reaching_assignments(
            db, agent=agent, skill_ids=set(group_of)
        )
        if not assignment.enabled
    }
    out: list[LoadedSkill] = []
    for candidate in pick_auto(candidates, skip_groups={*explicit, *off}):
        skill, version = candidate.skill, candidate.version
        try:
            definition = parse_definition(version.definition or {})
        except SkillDefinitionError as exc:
            logger.warning("skipping skill %s (version %s): %s", skill.id, version.id, exc)
            continue
        out.append(
            LoadedSkill(
                skill_id=skill.id,
                skill_version_id=version.id,
                name=skill.name,
                description=skill.shipped_description or skill.name,
                tool_name=f"{SKILL_TOOL_PREFIX}{slugify(definition.slug or skill.name)}",
                definition=definition,
                creator_id=skill.owner_user_id,
            )
        )
    return out


def skill_tool_schemas(skills: Sequence[LoadedSkill]) -> list[NeutralTool]:
    return [
        NeutralTool(
            name=s.tool_name,
            description=f"{s.name}: {s.description}",
            parameters={"type": "object", "properties": {}, "required": []},
        )
        for s in skills
    ]


def catalog_block(skills: Sequence[LoadedSkill], *, prefix: str = "") -> str:
    """The catalogue an agent reads to know what it may load.

    ``prefix`` exists because a tool's name is not the same everywhere. In-process
    the model calls `skill_x`; through an MCP bridge the same tool is
    `mcp__<server>__skill_x`, and a catalogue that names the bare form sends the
    model looking for a tool that is not on its list. Observed live 2026-07-29: a
    lead read "(skill_auftrag_zerlegen)", could not find it, and reached for the
    harness's own generic `Skill` tool instead -- which does not reach oc8 at
    all, so the procedure never loaded and the work it describes never happened.
    """
    if not skills:
        return ""
    lines = "\n".join(f"- {s.name} ({prefix}{s.tool_name}): {s.description}" for s in skills)
    return (
        "Skills available to you. Call the named tool to load its procedure "
        f"before doing that kind of work:\n{lines}"
    )


#: Where the isolated runtime puts a skill's files (`runtime.isolated`).
SKILLS_ROOT = "/skills"


def canonical_files_path(skill: LoadedSkill) -> str:
    """Where a skill's text says its files are: ``/skills/<its folder>``.
    The isolated runtime puts them there unless another skill of the run took
    that folder first (`runtime.isolated._skill_tree` then adds ``_2``...)."""
    from oc8.skills.files import skill_dir_name  # deferred: files imports this module

    return f"{SKILLS_ROOT}/{skill_dir_name(skill)}"


def _moved(skill: LoadedSkill, files_path: str | None) -> str | None:
    """The folder a skill's text names when its files landed elsewhere."""
    if not files_path:
        return None
    canonical = canonical_files_path(skill)
    return canonical if canonical != files_path.rstrip("/") else None


def localize_paths(text: str, skill: LoadedSkill, files_path: str | None) -> str:
    """`text` with the skill's canonical folder (``/skills/xlsx``) replaced
    by ``files_path`` (``/skills/xlsx_2``) where they differ, so the procedure
    runs the scripts that were seeded for THIS skill -- not another skill's
    that took the canonical folder. Only whole path segments are replaced:
    ``/skills/xlsx_tools`` is left alone."""
    canonical = _moved(skill, files_path)
    if canonical is None or files_path is None:
        return text
    pattern = re.compile(re.escape(canonical) + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])")
    target = files_path.rstrip("/")
    return pattern.sub(lambda _m: target, text)


def files_note(files_path: str, *, canonical: str | None = None) -> str:
    """Where a skill's own files are in the agent's sandbox, and where the
    files it works on and the ones it hands back are. ``canonical``: the
    folder the skill's own files name, when it differs (`localize_paths`
    rewrites the procedure, not the files the agent reads)."""
    moved = (
        f" Where this skill's text or reference files say `{canonical}/`, use "
        f"`{files_path}/` instead."
        if canonical
        else ""
    )
    return (
        f"This skill's files are in `{files_path}`: run its scripts from there.{moved} "
        "Files attached to the conversation are in `/workspace/input/`; write "
        "what you hand back to `/workspace/output/`."
    )


def skill_files_note(skill: LoadedSkill, files_path: str) -> str:
    """`files_note` for `skill`, naming its canonical folder when moved."""
    return files_note(files_path, canonical=_moved(skill, files_path))


def instruction_block(
    skill: LoadedSkill,
    satisfied: frozenset[str] | None = None,
    *,
    files_path: str | None = None,
) -> str:
    """The skill's procedure as the model reads it. ``files_path``: where the
    skill's own files were put in the agent's sandbox, when they were; the
    procedure's paths are pointed there (`localize_paths`)."""
    parts = [f"[Skill: {skill.name}]", skill.definition.instruction]
    if skill.definition.prose_guardrails:
        rules = "\n".join(f"- {g}" for g in skill.definition.prose_guardrails)
        parts.append(f"Rules you must follow:\n{rules}")
    if skill.definition.steps:
        # Imported here: `oc8.agent` loads the engine, whose control tools
        # import this module, so a top-level import is circular.
        from oc8.agent.harness.procedures import checklist

        parts.append(checklist(skill.definition.steps, satisfied or frozenset()))
    block = localize_paths("\n\n".join(parts), skill, files_path)
    if files_path:
        block = f"{block}\n\n{skill_files_note(skill, files_path)}"
    return block
