"""Start a new agent from an existing one ("agents as templates").

A copy is a hire, like one from a capa template: the same department rules,
hire gate, login bindings and trigger settings (`capas.service`). What it
starts from is another agent, and only the parts of it that are not private
to it:

* from the source's PUBLISHED version (`current_version_id`, the versioned
  columns): role, mission, definition, model, narrowing, role and runtime --
  never the working copy, whose unpublished edits are nobody else's yet;
* from the live source (none of these is a draft): its presentation, its
  skill assignments and knowledge grants -- each only when the person hiring
  may use that skill or read that base themselves -- and its triggers, as a
  prefill the person confirms.

Never copied: its logins (`AgentToolAccess`), memory, runs, files, version
history, team relations (`is_team_lead`, `reports_to`), test gate and
sharing flag. The copy gets a fresh, empty memory store and its own v1.

add/flush only -- the caller owns the commit.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire import create_hire_request, hire_is_gated, initial_status
from oc8.agents.presentation import show_model
from oc8.agents.versioning import publish_version, version_payload
from oc8.authz.authority import authority_for_member
from oc8.authz.permissions import KNOWLEDGE, VIEW, perm
from oc8.capas.service import (
    HireOverrides,
    HireReport,
    PluginError,
    _bind_hire_logins,
    _checked_template_narrowing,
    _checked_trigger_settings,
    _create_template_triggers,
    _stamp_owner_hire,
)
from oc8.departments.frames import fit_narrowing_to_frame
from oc8.departments.personal import (
    PersonalFrameViolation,
    enforce_personal_narrowing,
    ensure_personal_capacity,
)
from oc8.departments.repo import live_department
from oc8.modelrouter.speech import not_a_chat_model
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.models.knowledge import KB_KIND_SHARED

if TYPE_CHECKING:
    from oc8.auth import Principal
    from oc8.departments.personal_hire import HireBinding

__all__ = ["CopyPlan", "SourceNotCopyable", "copy_plan", "hire_copy", "is_copyable"]

#: The trigger kinds a copy carries. `once` (a Copilot follow-up of the
#: source's chat) never is.
_COPIED_TRIGGER_KINDS = ("cron", "event", "webhook")

#: Definition keys that are a relation to other agents, not behaviour.
_RELATION_KEYS = frozenset({"reports_to"})


@dataclass(frozen=True)
class CopyPlan:
    """What a hire of a copy of `source` would carry; the catalog and the hire
    wizard show it."""

    #: The systems the source's tools are bound for (`AgentToolAccess`, modes
    #: user and fixed), sorted: the logins the wizard offers, all optional.
    systems: list[str]
    #: The source's copyable triggers, in the shape of a template's
    #: (`capas.service.template_triggers`); `trigger_settings` name them by
    #: position.
    triggers: list[dict[str, Any]]
    knowledge_total: int
    knowledge_kept: int
    skills_total: int
    skills_kept: int


class SourceNotCopyable(Exception):
    """The agent is archived, has never been published or awaits its hire
    approval: there is nothing settled to copy."""


def is_copyable(source: m.Agent) -> bool:
    """Not archived, has a published version, not awaiting hire approval.
    Paused is copyable."""
    return (
        source.deleted_at is None
        and source.current_version_id is not None
        and source.status != "pending_approval"
    )


def _require_copyable(source: m.Agent) -> None:
    if not is_copyable(source):
        raise SourceNotCopyable(f"agent {source.id} cannot be copied")


async def _published(db: AsyncSession, source: m.Agent) -> dict[str, Any]:
    """The configuration of the source's published version."""
    version = await db.get(m.AgentVersion, source.current_version_id)
    if version is None or version.agent_id != source.id:
        raise SourceNotCopyable(f"agent {source.id} has no published version")
    return version_payload(version)


async def _systems(db: AsyncSession, source: m.Agent) -> list[str]:
    keys = (
        await db.execute(
            select(m.AgentToolAccess.tool_key).where(
                m.AgentToolAccess.agent_id == source.id,
                m.AgentToolAccess.mode.in_(("user", "fixed")),
            )
        )
    ).scalars()
    return sorted({key.split(".", 1)[0] for key in keys})


def _trigger_prefill(trigger: m.Trigger) -> dict[str, Any]:
    """A source trigger as a template's: what it does and when, never where
    it listens (its login) nor its URL token."""
    out: dict[str, Any] = {"kind": trigger.kind, "task_text": trigger.task_text}
    if trigger.name:
        out["name"] = trigger.name
    if trigger.kind == "cron":
        out["cron_expression"] = trigger.cron_expression
        if trigger.timezone:
            out["timezone"] = trigger.timezone
    elif trigger.kind == "event":
        out["source"] = trigger.event_source
        out["event_type"] = trigger.event_type
        out["config"] = {str(k): v for k, v in (trigger.event_config or {}).items()}
        if trigger.precondition:
            out["precondition"] = trigger.precondition
    return out


async def _triggers(db: AsyncSession, source: m.Agent) -> list[dict[str, Any]]:
    """The source's switched-on cron, event and webhook triggers, oldest
    first. A switched-off one was switched off for a reason the copy would
    not know."""
    rows = (
        await db.execute(
            select(m.Trigger)
            .where(
                m.Trigger.agent_id == source.id,
                m.Trigger.kind.in_(_COPIED_TRIGGER_KINDS),
                m.Trigger.enabled.is_(True),
            )
            .order_by(m.Trigger.created_at, m.Trigger.id)
        )
    ).scalars()
    return [_trigger_prefill(t) for t in rows]


def _token_role(hirer: m.OrgMember, principal: Principal | None) -> str | None:
    """The role on the hirer's own live token. A principal that is not the
    hirer's lends nothing (`chat.context.base.viewer_for_member`)."""
    if principal is None or principal.kind != "operator":
        return None
    if principal.subject != hirer.subject or principal.tenant_id != hirer.tenant_id:
        return None
    return principal.role


async def _knowledge(
    db: AsyncSession, source: m.Agent, hirer: m.OrgMember, principal: Principal | None
) -> tuple[list[m.KnowledgeGrant], int]:
    """The source's own knowledge grants the hirer may read, and how many it
    has. A person reads a base the way every `/knowledge/*` read route and a
    chat's context let them (`chat.context.sources`): holding `knowledge:view`,
    for a live shared base. A chat's own base is no one's knowledge."""
    grants = list(
        (
            await db.execute(
                select(m.KnowledgeGrant)
                .where(
                    m.KnowledgeGrant.grantee_type == "agent",
                    m.KnowledgeGrant.grantee_id == source.id,
                )
                .order_by(m.KnowledgeGrant.created_at, m.KnowledgeGrant.id)
            )
        ).scalars()
    )
    authority = await authority_for_member(db, hirer, token_role=_token_role(hirer, principal))
    if not grants or perm(KNOWLEDGE, VIEW) not in authority.tenant_wide:
        return [], len(grants)
    readable = set(
        (
            await db.execute(
                select(m.KnowledgeBase.id).where(
                    m.KnowledgeBase.id.in_([g.kb_id for g in grants]),
                    m.KnowledgeBase.deleted_at.is_(None),
                    m.KnowledgeBase.kind == KB_KIND_SHARED,
                )
            )
        ).scalars()
    )
    return [g for g in grants if g.kb_id in readable], len(grants)


async def _skills(
    db: AsyncSession, source: m.Agent, hirer: m.OrgMember
) -> tuple[list[m.SkillAssignment], int]:
    """The source's own enabled skill assignments the hirer may use, and how
    many it has: a live skill with a published version, of the organisation
    or the hirer's own -- another person's personal skill is theirs."""
    rows = (
        await db.execute(
            select(m.SkillAssignment, m.Skill)
            .outerjoin(m.SkillVersion, m.SkillVersion.id == m.SkillAssignment.skill_version_id)
            .outerjoin(m.Skill, m.Skill.id == m.SkillVersion.skill_id)
            .where(
                m.SkillAssignment.agent_id == source.id,
                m.SkillAssignment.deleted_at.is_(None),
                m.SkillAssignment.enabled.is_(True),
            )
            .order_by(m.SkillAssignment.created_at, m.SkillAssignment.id)
        )
    ).tuples()
    total = 0
    kept: list[m.SkillAssignment] = []
    for assignment, skill in rows:
        total += 1
        if (
            skill is not None
            and skill.deleted_at is None
            and skill.current_version_id is not None
            and skill.owner_user_id in (None, hirer.id)
        ):
            kept.append(assignment)
    return kept, total


async def copy_plan(
    db: AsyncSession,
    *,
    source: m.Agent,
    hirer: m.OrgMember,
    principal: Principal | None = None,
) -> CopyPlan:
    """What a copy of `source` hired by `hirer` would carry. `principal` is
    the hirer's own request principal: the role on their token counts towards
    what they may read; without it only their assigned role does (fails
    closed)."""
    _require_copyable(source)
    grants, knowledge_total = await _knowledge(db, source, hirer, principal)
    skills, skills_total = await _skills(db, source, hirer)
    return CopyPlan(
        systems=await _systems(db, source),
        triggers=await _triggers(db, source),
        knowledge_total=knowledge_total,
        knowledge_kept=len(grants),
        skills_total=skills_total,
        skills_kept=len(skills),
    )


async def _usable_model(db: AsyncSession, model_config_id: Any) -> uuid.UUID | None:
    """The source's model when it can run an agent here, else None (the
    tenant default)."""
    if not model_config_id:
        return None
    mc = await db.get(m.ModelConfig, uuid.UUID(str(model_config_id)))
    if mc is None or not_a_chat_model(mc):
        return None
    return mc.id


async def hire_copy(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    source: m.Agent,
    hirer: m.OrgMember,
    department_id: uuid.UUID,
    bindings: Sequence[HireBinding] = (),
    overrides: HireOverrides | None = None,
    trigger_settings: Mapping[int, Mapping[str, Any]] | None = None,
    owner_hire: bool = False,
    report: HireReport | None = None,
    principal: Principal,
    name: str | None = None,
) -> m.Agent:
    """Hire a copy of `source` into a live department. add/flush only.

    Department rules as `capas.service.instantiate_agent`: a personal
    department only with `owner_hire`, and only the hirer's own; the hire
    gate (exempt in a personal department); `bindings` are the hirer's
    checked login choices (`departments.personal_hire`), `trigger_settings`
    name the plan's triggers by position. An event trigger is created only
    for a system the hire bound, and listens on that login -- never on the
    source's. Who may copy `source` and hire into the department is the
    caller's to check. `report` says what was left out (`dropped_knowledge`,
    `dropped_skills`) and which triggers start switched off."""
    _require_copyable(source)
    if source.tenant_id != tenant_id:
        raise SourceNotCopyable(f"agent {source.id} cannot be copied")
    dept = await live_department(db, tenant_id=tenant_id, department_id=department_id)
    if dept is None:
        raise PluginError("department not found")
    is_personal_dept = dept.kind == DEPARTMENT_KIND_PERSONAL
    if is_personal_dept and (not owner_hire or dept.owner_member_id != hirer.id):
        raise PluginError("department not found")
    report = report if report is not None else HireReport()
    payload = await _published(db, source)
    triggers = await _triggers(db, source)
    bound = {binding.integration.name for binding in bindings}
    settings = dict(trigger_settings or {})
    _checked_trigger_settings(triggers, settings, bound)

    # Copied unchanged, then tightened to the target department's frame: the
    # source's department may allow more.
    narrowing = fit_narrowing_to_frame(dict(dept.frame or {}), dict(payload.get("narrowing") or {}))
    try:
        enforce_personal_narrowing(dept, narrowing)
    except PersonalFrameViolation as exc:
        raise PluginError("the agent grants tools the personal department does not allow") from exc
    await ensure_personal_capacity(db, dept)
    narrowing = await _checked_template_narrowing(
        db,
        tenant_id=tenant_id,
        frame=dict(dept.frame or {}),
        narrowing=narrowing,
        agent_name=source.name,
    )
    tools = narrowing.get("tools")
    overridden = [
        key
        for key in payload.get("narrowing_overridden_keys") or []
        if isinstance(tools, Mapping) and key in tools
    ]
    gated = await hire_is_gated(db, tenant_id=tenant_id, department=dept)

    ov = overrides or HireOverrides()
    model_config_id = (
        ov.model_config_id
        if ov.model_config_id is not None
        else await _usable_model(db, payload.get("model_config_id"))
    )
    definition = {
        k: v for k, v in dict(payload.get("definition") or {}).items() if k not in _RELATION_KEYS
    }
    role_id = payload.get("role_id")
    agent = m.Agent(
        tenant_id=tenant_id,
        department_id=department_id,
        name=name or source.name,
        role_title=(
            ov.role_title if ov.role_title is not None else str(payload.get("role_title") or "")
        ),
        mission=ov.mission if ov.mission is not None else str(payload.get("mission") or ""),
        definition=definition,
        model_config_id=model_config_id,
        narrowing=narrowing,
        narrowing_overridden_keys=overridden,
        role_id=uuid.UUID(str(role_id)) if role_id else None,
        runtime_ref=payload.get("runtime_ref"),
        is_team_lead=False,
        status=initial_status(gated=gated),
        # Never more trusted than its source.
        trust_level=source.trust_level,
        presentation=dict(source.presentation or {}),
    )
    if ov.avatar_color:
        agent.presentation = {**agent.presentation, "avatar_color": ov.avatar_color}
    show_model(agent, await db.get(m.ModelConfig, model_config_id) if model_config_id else None)
    db.add(agent)
    await db.flush()
    if gated:
        await create_hire_request(db, agent=agent)
    db.add(m.MemoryStore(tenant_id=tenant_id, tier="agent", owner_id=agent.id))

    skills, skills_total = await _skills(db, source, hirer)
    for assignment in skills:
        db.add(
            m.SkillAssignment(
                tenant_id=tenant_id,
                agent_id=agent.id,
                skill_version_id=assignment.skill_version_id,
                overrides=dict(assignment.overrides or {}),
            )
        )
    grants, knowledge_total = await _knowledge(db, source, hirer, principal)
    for grant in grants:
        db.add(
            m.KnowledgeGrant(
                tenant_id=tenant_id,
                kb_id=grant.kb_id,
                grantee_type="agent",
                grantee_id=agent.id,
                scope=dict(grant.scope or {}),
            )
        )
    report.dropped_skills = skills_total - len(skills)
    report.dropped_knowledge = knowledge_total - len(grants)
    await db.flush()

    # v1 after the skills and grants, so the snapshot holds them.
    await publish_version(
        db,
        agent,
        at_hire=True,
        origin="person",
        published_by=hirer.id,
        meta={"copied_from": str(source.id), "copied_version": str(source.current_version_id)},
    )
    if is_personal_dept:
        from oc8.connections.confirmation import record_created_skills

        await record_created_skills(db, agent)
        await _bind_hire_logins(
            db, agent=agent, hired_by=hirer.id, bindings=bindings, principal=principal
        )
        created = await _create_template_triggers(
            db,
            tenant_id=tenant_id,
            agent_id=agent.id,
            triggers=triggers,
            config={},
            hired_by=hirer.id,
            bound=bound,
            settings=settings,
            report=report,
        )
        await _stamp_owner_hire(db, agent=agent, hired_by=hirer.id, triggers=created)
    else:
        await _bind_hire_logins(
            db,
            agent=agent,
            hired_by=None,
            bindings=bindings,
            actor_id=hirer.id,
            principal=principal,
        )
        await _create_template_triggers(
            db,
            tenant_id=tenant_id,
            agent_id=agent.id,
            triggers=triggers,
            config={},
            hired_by=None,
            bound=bound,
            settings=settings,
            report=report,
        )
    return agent
