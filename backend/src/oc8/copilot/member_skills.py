"""A person's own skill set for the Copilot.

An admin chooses the skills the Copilot offers everyone (`oc8.copilot.skills`).
On top of those a person keeps their own: organisation skills they switched on
for themselves, and skills they wrote. Both reach the Copilot only in that
person's own chats (`member_loaded_skills`, called by the run preamble), and
only the person's own routes read or change them.

What a person writes is private: an admin is shown its name and owner
(`personal_skill_owners`), never the text. It grants nothing: a skill is a
procedure, and the Copilot still reaches every system through what that person
may use, call by call. So, as for the Copilot's own skills, an organisation
skill's required systems are not checked against a department frame here.

Kept free of `oc8.agent` imports at module level: the run preamble imports
this module, and `oc8.agent` imports the preamble.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.models.copilot import (
    MEMBER_SKILL_DESCRIPTION_MAX,
    MEMBER_SKILL_INSTRUCTIONS_MAX,
    MEMBER_SKILL_NAME_MAX,
)
from oc8.skills.runtime import SKILL_TOOL_PREFIX, LoadedSkill, load_assigned_skills, slugify
from oc8.skills.schema import SkillDefinitionError, parse_definition
from oc8.tenants.settings import change_settings, locked_organization

#: How many skills of their own one person may keep. Each enabled one is a
#: line in every prompt of their Copilot.
MAX_OWN_SKILLS = 30

#: An organisation skill as one person sees it: on for everyone (an admin's
#: switch, not theirs to change), on for them, or off.
ChoiceState = Literal["everyone", "mine", "off"]


#: Which organisation skills a person may switch on for themselves
#: (`organization.settings["copilot_personal_skill_choice"]`): "released",
#: the ones an admin released (the default), or "all". Choosing a skill lets
#: its text be read through the Copilot, so an organisation whose skills hold
#: what not everybody should read releases them one by one.
PersonalChoice = Literal["released", "all"]
PERSONAL_CHOICE_KEY = "copilot_personal_skill_choice"
RELEASED_IDS_KEY = "copilot_personal_skill_ids"


async def personal_choice(db: AsyncSession, *, tenant_id: uuid.UUID) -> PersonalChoice:
    org = await db.get(m.Organization, tenant_id)
    stored = org.settings.get(PERSONAL_CHOICE_KEY) if org is not None else None
    return "all" if stored == "all" else "released"


async def released_skill_ids(db: AsyncSession, *, tenant_id: uuid.UUID) -> set[uuid.UUID]:
    """The skills an admin released for personal choice. Kept whatever the
    mode, so switching to "all" and back loses nothing."""
    org = await db.get(m.Organization, tenant_id)
    stored = org.settings.get(RELEASED_IDS_KEY) if org is not None else None
    out: set[uuid.UUID] = set()
    for raw in stored if isinstance(stored, list) else []:
        try:
            out.add(uuid.UUID(str(raw)))
        except ValueError:
            continue
    return out


async def choosable_skill_ids(db: AsyncSession, *, tenant_id: uuid.UUID) -> set[uuid.UUID] | None:
    """The organisation skills a person may switch on for themselves; None
    for all of them. Asked on every list, switch and load: a release taken
    back, or the mode tightened, counts from the next turn."""
    if await personal_choice(db, tenant_id=tenant_id) == "all":
        return None
    return await released_skill_ids(db, tenant_id=tenant_id)


async def set_personal_choice(
    db: AsyncSession, *, tenant_id: uuid.UUID, choice: PersonalChoice
) -> None:
    await change_settings(db, tenant_id, {PERSONAL_CHOICE_KEY: choice})


async def release_skill(
    db: AsyncSession, *, tenant_id: uuid.UUID, skill_id: uuid.UUID, released: bool
) -> bool:
    """Release an organisation skill for personal choice, or take that back.
    False for a skill the organisation does not have."""
    skill = await db.get(m.Skill, skill_id)
    if skill is None or skill.tenant_id != tenant_id or skill.deleted_at is not None:
        return False
    # Before the list is read: another skill may be released at this moment.
    if await locked_organization(db, tenant_id) is None:
        return False
    ids = await released_skill_ids(db, tenant_id=tenant_id)
    ids = ids | {skill_id} if released else ids - {skill_id}
    await change_settings(db, tenant_id, {RELEASED_IDS_KEY: sorted(str(i) for i in ids)})
    return True


class MemberSkillError(ValueError):
    """A person's skill that cannot be stored; `code` is what the route says."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class OrganisationSkillChoice:
    skill_id: uuid.UUID
    name: str
    description: str
    systems: tuple[str, ...]
    state: ChoiceState


def skill_systems(definition: dict[str, Any] | None) -> tuple[str, ...]:
    """Tool keys a skill's procedure calls (`requires.tools`), in order."""
    requires = (definition or {}).get("requires")
    tools = requires.get("tools", []) if isinstance(requires, dict) else []
    keys = [str(t.get("tool") if isinstance(t, dict) else t) for t in tools or []]
    return tuple(dict.fromkeys(k for k in keys if k and k != "None"))


# ---------------------------------------------------------------- own skills


def _clean(
    name: str | None, description: str | None, instructions: str | None
) -> tuple[str | None, str | None, str | None]:
    if name is not None:
        name = " ".join(name.split())
        if not name or len(name) > MEMBER_SKILL_NAME_MAX:
            raise MemberSkillError("name_invalid")
    if description is not None:
        description = " ".join(description.split())
        if len(description) > MEMBER_SKILL_DESCRIPTION_MAX:
            raise MemberSkillError("description_too_long")
    if instructions is not None:
        instructions = instructions.strip()
        if not instructions or len(instructions) > MEMBER_SKILL_INSTRUCTIONS_MAX:
            raise MemberSkillError("instructions_invalid")
    return name, description, instructions


async def list_own_skills(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> list[m.CopilotMemberSkill]:
    rows = await db.execute(
        select(m.CopilotMemberSkill)
        .where(
            m.CopilotMemberSkill.tenant_id == tenant_id,
            m.CopilotMemberSkill.member_id == member_id,
        )
        .order_by(func.lower(m.CopilotMemberSkill.name), m.CopilotMemberSkill.created_at)
    )
    return list(rows.scalars().all())


async def _name_taken(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    name: str,
    but: uuid.UUID | None = None,
) -> bool:
    stmt = select(m.CopilotMemberSkill.id).where(
        m.CopilotMemberSkill.tenant_id == tenant_id,
        m.CopilotMemberSkill.member_id == member_id,
        func.lower(m.CopilotMemberSkill.name) == name.lower(),
    )
    if but is not None:
        stmt = stmt.where(m.CopilotMemberSkill.id != but)
    return (await db.execute(stmt.limit(1))).scalar_one_or_none() is not None


async def create_own_skill(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    name: str,
    description: str,
    instructions: str,
) -> m.CopilotMemberSkill:
    cleaned = _clean(name, description, instructions)
    assert cleaned[0] is not None and cleaned[1] is not None and cleaned[2] is not None
    kept = await db.scalar(
        select(func.count())
        .select_from(m.CopilotMemberSkill)
        .where(
            m.CopilotMemberSkill.tenant_id == tenant_id,
            m.CopilotMemberSkill.member_id == member_id,
        )
    )
    if (kept or 0) >= MAX_OWN_SKILLS:
        raise MemberSkillError("too_many")
    if await _name_taken(db, tenant_id=tenant_id, member_id=member_id, name=cleaned[0]):
        raise MemberSkillError("name_taken")
    skill = m.CopilotMemberSkill(
        tenant_id=tenant_id,
        member_id=member_id,
        name=cleaned[0],
        description=cleaned[1],
        instructions=cleaned[2],
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    return skill


async def get_own_skill(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID, skill_id: uuid.UUID
) -> m.CopilotMemberSkill | None:
    """The person's own skill, or None: another person's is not found."""
    skill = await db.get(m.CopilotMemberSkill, skill_id)
    if skill is None or skill.tenant_id != tenant_id or skill.member_id != member_id:
        return None
    return skill


async def update_own_skill(
    db: AsyncSession,
    skill: m.CopilotMemberSkill,
    *,
    name: str | None = None,
    description: str | None = None,
    instructions: str | None = None,
    enabled: bool | None = None,
) -> m.CopilotMemberSkill:
    name, description, instructions = _clean(name, description, instructions)
    if name is not None and name != skill.name:
        if await _name_taken(
            db, tenant_id=skill.tenant_id, member_id=skill.member_id, name=name, but=skill.id
        ):
            raise MemberSkillError("name_taken")
        skill.name = name
    if description is not None:
        skill.description = description
    if instructions is not None:
        skill.instructions = instructions
    if enabled is not None:
        skill.enabled = enabled
    await db.flush()
    return skill


# ----------------------------------------------------- organisation skills


async def _chosen_ids(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> set[uuid.UUID]:
    rows = await db.execute(
        select(m.CopilotMemberSkillChoice.skill_id).where(
            m.CopilotMemberSkillChoice.tenant_id == tenant_id,
            m.CopilotMemberSkillChoice.member_id == member_id,
        )
    )
    return set(rows.scalars().all())


async def list_organisation_choices(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> list[OrganisationSkillChoice]:
    """Every organisation skill with a version, by name, as this person's
    Copilot stands to it."""
    # Deferred: see the module docstring.
    from oc8.agent.assistant import get_or_create_assistant

    assistant = await get_or_create_assistant(db, tenant_id=tenant_id)
    for_everyone = {
        s.skill_id for s in await load_assigned_skills(db, agent=assistant, tenant_id=tenant_id)
    }
    chosen = await _chosen_ids(db, tenant_id=tenant_id, member_id=member_id)
    choosable = await choosable_skill_ids(db, tenant_id=tenant_id)
    rows = await db.execute(
        select(m.Skill, m.SkillVersion)
        .join(m.SkillVersion, m.SkillVersion.id == m.Skill.current_version_id)
        .where(m.Skill.tenant_id == tenant_id, m.Skill.deleted_at.is_(None))
        .order_by(m.Skill.name, m.Skill.created_at)
    )
    return [
        OrganisationSkillChoice(
            skill_id=skill.id,
            name=skill.name,
            description=skill.description or "",
            systems=skill_systems(version.definition),
            state="everyone"
            if skill.id in for_everyone
            else ("mine" if skill.id in chosen else "off"),
        )
        for skill, version in rows.all()
        # What the Copilot offers everyone is theirs to see; of the rest,
        # only what they may choose -- not even the name of another.
        if skill.id in for_everyone or choosable is None or skill.id in choosable
    ]


async def choose_organisation_skill(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    skill_id: uuid.UUID,
    enabled: bool,
) -> bool:
    """Switch an organisation skill on or off for this person. False for a
    skill the organisation does not have."""
    skill = await db.get(m.Skill, skill_id)
    if (
        skill is None
        or skill.tenant_id != tenant_id
        or skill.deleted_at is not None
        or skill.current_version_id is None
    ):
        return False
    choosable = await choosable_skill_ids(db, tenant_id=tenant_id)
    # Switching off is always allowed; on only for a skill they may choose.
    if enabled and choosable is not None and skill_id not in choosable:
        return False
    chosen = skill_id in await _chosen_ids(db, tenant_id=tenant_id, member_id=member_id)
    if enabled and not chosen:
        db.add(
            m.CopilotMemberSkillChoice(tenant_id=tenant_id, member_id=member_id, skill_id=skill_id)
        )
    elif not enabled and chosen:
        await db.execute(
            delete(m.CopilotMemberSkillChoice).where(
                m.CopilotMemberSkillChoice.tenant_id == tenant_id,
                m.CopilotMemberSkillChoice.member_id == member_id,
                m.CopilotMemberSkillChoice.skill_id == skill_id,
            )
        )
    await db.flush()
    return True


# ------------------------------------------------------------------ runtime


async def member_loaded_skills(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    taken: Sequence[LoadedSkill],
) -> list[LoadedSkill]:
    """What this person adds to the Copilot's skills in their own chat:
    their chosen organisation skills (current version), then their own.

    `taken` is what the Copilot offers already: a skill among them is not
    offered twice, and no tool name of theirs is reused."""
    used = {s.tool_name for s in taken}
    have = {s.skill_id for s in taken}
    out: list[LoadedSkill] = []

    def tool_name(base: str) -> str:
        name, suffix = base, 2
        while name in used:
            name, suffix = f"{base}_{suffix}", suffix + 1
        used.add(name)
        return name

    chosen = await _chosen_ids(db, tenant_id=tenant_id, member_id=member_id)
    choosable = await choosable_skill_ids(db, tenant_id=tenant_id)
    if choosable is not None:
        # A choice made while the skill was released does not outlast it.
        chosen &= choosable
    if chosen:
        rows = await db.execute(
            select(m.Skill, m.SkillVersion)
            .join(m.SkillVersion, m.SkillVersion.id == m.Skill.current_version_id)
            .where(
                m.Skill.tenant_id == tenant_id,
                m.Skill.deleted_at.is_(None),
                m.Skill.id.in_(chosen),
            )
            .order_by(m.Skill.name, m.Skill.created_at)
        )
        for skill, version in rows.all():
            if skill.id in have:
                continue
            try:
                definition = parse_definition(version.definition or {})
            except SkillDefinitionError:
                continue
            out.append(
                LoadedSkill(
                    skill_id=skill.id,
                    skill_version_id=version.id,
                    name=skill.name,
                    description=skill.description or skill.name,
                    tool_name=tool_name(
                        f"{SKILL_TOOL_PREFIX}{slugify(definition.slug or skill.name)}"
                    ),
                    definition=definition,
                    creator_id=skill.owner_user_id,
                )
            )

    for own in await list_own_skills(db, tenant_id=tenant_id, member_id=member_id):
        if not own.enabled:
            continue
        try:
            definition = parse_definition(
                {
                    "oc8_skill": 1,
                    "id": f"my-{slugify(own.name)}",
                    "version": "1.0.0",
                    "instruction": own.instructions,
                    "requires": {"tools": [], "kbs": []},
                    "guardrails": [],
                }
            )
        except SkillDefinitionError:
            continue
        out.append(
            LoadedSkill(
                # The row stands for both: a person's skill has no versions.
                skill_id=own.id,
                skill_version_id=own.id,
                name=own.name,
                description=own.description or own.name,
                tool_name=tool_name(f"{SKILL_TOOL_PREFIX}my_{slugify(own.name)}"),
                definition=definition,
                creator_id=None,
            )
        )
    return out


# -------------------------------------------------------------- housekeeping


async def delete_member_skills(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> None:
    """A person who leaves takes their skill set with them."""
    for model in (m.CopilotMemberSkill, m.CopilotMemberSkillChoice):
        await db.execute(
            delete(model).where(model.tenant_id == tenant_id, model.member_id == member_id)
        )


async def personal_skill_owners(
    db: AsyncSession, *, tenant_id: uuid.UUID
) -> list[tuple[uuid.UUID, str, str, bool]]:
    """What an admin may know of people's own skills: (member id, member's
    name, skill name, enabled). Never a description or the instructions."""
    rows = await db.execute(
        select(
            m.CopilotMemberSkill.member_id,
            m.OrgMember.display_name,
            m.OrgMember.email,
            m.CopilotMemberSkill.name,
            m.CopilotMemberSkill.enabled,
        )
        .join(m.OrgMember, m.OrgMember.id == m.CopilotMemberSkill.member_id)
        .where(m.CopilotMemberSkill.tenant_id == tenant_id)
        .order_by(m.OrgMember.display_name, func.lower(m.CopilotMemberSkill.name))
    )
    return [
        (member_id, display_name or email or "", name, enabled)
        for member_id, display_name, email, name, enabled in rows.all()
    ]
