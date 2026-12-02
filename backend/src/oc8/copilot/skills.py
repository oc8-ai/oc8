"""Which of the organisation's skills the Copilot offers.

The Copilot is an agent, and loads the skills assigned to it like any other
(`oc8.skills.runtime.load_assigned_skills`). What it lacked was a way to give
it one: it appears in no agent list, so nobody could open its skills. An admin
switches a skill on here, which assigns the skill's current version to the
Copilot, and off, which removes the assignment.

A skill's required systems are not checked against a department frame as they
are for other agents (`pdp.missing_skill_requirements`): the Copilot has no
systems of its own. It reaches one only through what the person it acts for
may use, checked on every call (copilot direct access), so a skill that names
a system the person cannot reach gives the Copilot a procedure it cannot
carry out there, never more access. The systems are listed for the admin.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.copilot.member_skills import released_skill_ids, skill_systems


@dataclass(frozen=True)
class CopilotSkill:
    skill_id: uuid.UUID
    name: str
    description: str
    category: str | None
    semver: str
    #: Tool keys the skill's procedure calls (`requires.tools`).
    systems: tuple[str, ...]
    enabled: bool
    #: The version the Copilot runs when that is not the current one: a
    #: published version reaches an assignment only when it is moved. None
    #: when off, or on the current version.
    pinned_semver: str | None = None
    #: An admin released it for people to switch on for themselves
    #: (`oc8.copilot.member_skills`). Counts while the organisation's mode
    #: is "released"; under "all" every skill may be chosen.
    released: bool = False


async def _assignments(
    db: AsyncSession, *, tenant_id: uuid.UUID, agent_id: uuid.UUID
) -> list[tuple[m.SkillAssignment, uuid.UUID, str]]:
    """The Copilot's own assignments, each with the skill it is a version of
    and that version's number."""
    rows = await db.execute(
        select(m.SkillAssignment, m.SkillVersion.skill_id, m.SkillVersion.semver)
        .join(m.SkillVersion, m.SkillVersion.id == m.SkillAssignment.skill_version_id)
        .where(
            m.SkillAssignment.tenant_id == tenant_id,
            m.SkillAssignment.agent_id == agent_id,
            m.SkillAssignment.deleted_at.is_(None),
        )
    )
    return [(assignment, skill_id, semver) for assignment, skill_id, semver in rows.all()]


async def list_copilot_skills(db: AsyncSession, *, tenant_id: uuid.UUID) -> list[CopilotSkill]:
    """Every skill of the organisation that has a version, by name, with
    whether the Copilot offers it."""
    assistant = await get_or_create_assistant(db, tenant_id=tenant_id)
    on = {
        skill_id: semver
        for assignment, skill_id, semver in await _assignments(
            db, tenant_id=tenant_id, agent_id=assistant.id
        )
        if assignment.enabled
    }
    released = await released_skill_ids(db, tenant_id=tenant_id)
    rows = await db.execute(
        select(m.Skill, m.SkillVersion)
        .join(m.SkillVersion, m.SkillVersion.id == m.Skill.current_version_id)
        .where(m.Skill.tenant_id == tenant_id, m.Skill.deleted_at.is_(None))
        .order_by(m.Skill.name, m.Skill.created_at)
    )
    return [
        CopilotSkill(
            released=skill.id in released,
            skill_id=skill.id,
            name=skill.name,
            description=skill.description or "",
            category=skill.category,
            semver=version.semver,
            systems=skill_systems(version.definition),
            enabled=skill.id in on,
            pinned_semver=on[skill.id]
            if on.get(skill.id, version.semver) != version.semver
            else None,
        )
        for skill, version in rows.all()
    ]


def _usable(skill: m.Skill | None, tenant_id: uuid.UUID) -> bool:
    return (
        skill is not None
        and skill.tenant_id == tenant_id
        and skill.deleted_at is None
        and skill.current_version_id is not None
    )


async def _switch(
    db: AsyncSession,
    *,
    assistant: m.Agent,
    skill: m.Skill,
    mine: list[m.SkillAssignment],
    enabled: bool,
) -> None:
    """`mine`: the Copilot's assignments of any version of `skill`."""
    current = next((a for a in mine if a.skill_version_id == skill.current_version_id), None)
    for assignment in mine:
        # Off removes it; on leaves one assignment, of the current version.
        if not enabled or assignment is not current:
            await db.delete(assignment)
    if not enabled:
        return
    if current is None:
        db.add(
            m.SkillAssignment(
                tenant_id=skill.tenant_id,
                agent_id=assistant.id,
                skill_version_id=skill.current_version_id,
                enabled=True,
            )
        )
    else:
        current.enabled = True


async def set_copilot_skill(
    db: AsyncSession, *, tenant_id: uuid.UUID, skill_id: uuid.UUID, enabled: bool
) -> CopilotSkill | None:
    """Switch one skill on or off for the Copilot. None for a skill the
    organisation does not have (or that has no version yet)."""
    skill = await db.get(m.Skill, skill_id)
    if skill is None or not _usable(skill, tenant_id):
        return None
    assistant = await get_or_create_assistant(db, tenant_id=tenant_id)
    mine = [
        assignment
        for assignment, of_skill, _semver in await _assignments(
            db, tenant_id=tenant_id, agent_id=assistant.id
        )
        if of_skill == skill_id
    ]
    await _switch(db, assistant=assistant, skill=skill, mine=mine, enabled=enabled)
    await db.flush()
    return next(
        (s for s in await list_copilot_skills(db, tenant_id=tenant_id) if s.skill_id == skill_id),
        None,
    )


async def set_copilot_skills(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    enabled: bool,
    skill_ids: list[uuid.UUID] | None = None,
) -> tuple[list[CopilotSkill], int]:
    """Switch several skills at once: those named, or every skill of the
    organisation. Returns the list as it then stands and how many changed.

    On leaves a skill that is already on as it is, on the version the Copilot
    has: moving a version is asked for skill by skill, not swept along."""
    assistant = await get_or_create_assistant(db, tenant_id=tenant_id)
    stmt = select(m.Skill).where(
        m.Skill.tenant_id == tenant_id,
        m.Skill.deleted_at.is_(None),
        m.Skill.current_version_id.is_not(None),
    )
    if skill_ids is not None:
        stmt = stmt.where(m.Skill.id.in_(skill_ids))
    skills = list((await db.execute(stmt)).scalars().all())
    by_skill: dict[uuid.UUID, list[m.SkillAssignment]] = {}
    for assignment, of_skill, _semver in await _assignments(
        db, tenant_id=tenant_id, agent_id=assistant.id
    ):
        by_skill.setdefault(of_skill, []).append(assignment)
    changed = 0
    for skill in skills:
        mine = by_skill.get(skill.id, [])
        is_on = any(a.enabled for a in mine)
        if is_on == enabled:
            continue
        await _switch(db, assistant=assistant, skill=skill, mine=mine, enabled=enabled)
        changed += 1
    await db.flush()
    return await list_copilot_skills(db, tenant_id=tenant_id), changed
