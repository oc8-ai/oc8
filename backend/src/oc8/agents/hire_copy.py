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

Its published rules come along as far as they fit the copy
(`guardrails.save.copy_rules`): on the target department's own rules, the
source's basic setting and the rules a person decided for it; a rule on a
connection the copy does not have, or one a save would refuse, is left out
and counted, and no acknowledged risk carries over.

Never copied: its logins (`AgentToolAccess`, and the login pins in its
narrowing), memory, runs, files, version history, team relations
(`is_team_lead`, `reports_to`), test gate and sharing flag. The copy gets a
fresh, empty memory store and its own v1.

add/flush only -- the caller owns the commit.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire import hire_is_gated, initial_status
from oc8.agents.presentation import show_model
from oc8.agents.versioning import publish_version, version_payload
from oc8.authz.authority import authority_for_member
from oc8.authz.permissions import KNOWLEDGE, VIEW, perm
from oc8.capas.service import (
    HireOverrides,
    HireReport,
    _checked_trigger_settings,
    add_hired_agent,
    finish_hire,
    hire_department,
    hire_narrowing,
)
from oc8.departments.frames import fit_narrowing_to_frame
from oc8.guardrails.assignment import LOGIN_KEYS
from oc8.guardrails.model import GuardrailSet, parse_guardrails
from oc8.guardrails.save import plan_copy_rules
from oc8.modelrouter.speech import not_a_chat_model
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.models.knowledge import KB_KIND_SHARED
from oc8.triggers.world import not_a_watch

if TYPE_CHECKING:
    from oc8.auth import Principal
    from oc8.connections.integrations import InstalledIntegration
    from oc8.departments.personal_hire import HireBinding

__all__ = [
    "CopyPlan",
    "SourceNotCopyable",
    "copy_plan",
    "copy_plans",
    "dropped_rules",
    "hire_copy",
    "is_copyable",
    "offered_logins",
    "portable_narrowing",
    "published_payload",
    "source_rules",
    "trigger_token",
]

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


async def published_payload(db: AsyncSession, source: m.Agent) -> dict[str, Any]:
    """The configuration of the source's published version."""
    version = await db.get(m.AgentVersion, source.current_version_id)
    if version is None or version.agent_id != source.id:
        raise SourceNotCopyable(f"agent {source.id} has no published version")
    return version_payload(version)


def portable_narrowing(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The published narrowing without its login pins (`LOGIN_KEYS`): a pin
    names one of the source's logins, which the copy never gets -- it binds
    its own (as a capa export drops them, `capas.export`)."""
    narrowing = dict(payload.get("narrowing") or {})
    tools = narrowing.get("tools")
    if isinstance(tools, Mapping):
        narrowing["tools"] = {
            key: (
                {k: v for k, v in policy.items() if k not in LOGIN_KEYS}
                if isinstance(policy, Mapping)
                else policy
            )
            for key, policy in tools.items()
        }
    return narrowing


def source_rules(payload: Mapping[str, Any]) -> GuardrailSet:
    """The source's published rules, read leniently: an invalid rule that
    says `never` stays one, any other is left out."""
    return parse_guardrails(payload.get("guardrails") or None, strict=False)


async def dropped_rules(
    db: AsyncSession, *, source: m.Agent, payload: Mapping[str, Any], dept: m.Department
) -> int:
    """How many of the source's rules a copy into `dept` would leave out
    (`guardrails.save.plan_copy_rules`), for the hire wizard's preview. The
    narrowing is fitted to `dept`'s frame as the hire fits it."""
    narrowing = fit_narrowing_to_frame(dict(dept.frame or {}), portable_narrowing(payload))
    _, _, dropped = await plan_copy_rules(
        db,
        tenant_id=source.tenant_id,
        dept=dept,
        narrowing=narrowing,
        source_rules=source_rules(payload),
    )
    return dropped


async def _systems_of(
    db: AsyncSession, agent_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """Per agent: the systems its tools are bound for (`AgentToolAccess`,
    modes user and fixed), sorted."""
    found: dict[uuid.UUID, set[str]] = {}
    if agent_ids:
        rows = await db.execute(
            select(m.AgentToolAccess.agent_id, m.AgentToolAccess.tool_key).where(
                m.AgentToolAccess.agent_id.in_(agent_ids),
                m.AgentToolAccess.mode.in_(("user", "fixed")),
            )
        )
        for agent_id, key in rows.tuples():
            found.setdefault(agent_id, set()).add(key.split(".", 1)[0])
    return {agent_id: sorted(found.get(agent_id, ())) for agent_id in agent_ids}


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
    elif trigger.carries_messages:
        out["carries_messages"] = True
    return out


async def _triggers_of(
    db: AsyncSession, agent_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """Per agent: its switched-on cron, event and webhook triggers, oldest
    first. A switched-off one was switched off for a reason the copy would
    not know."""
    found: dict[uuid.UUID, list[dict[str, Any]]] = {agent_id: [] for agent_id in agent_ids}
    if agent_ids:
        rows = (
            await db.execute(
                select(m.Trigger)
                .where(
                    m.Trigger.agent_id.in_(agent_ids),
                    # A flow's trigger listening through the agent is the flow's.
                    m.Trigger.flow_id.is_(None),
                    m.Trigger.kind.in_(_COPIED_TRIGGER_KINDS),
                    not_a_watch(),
                    m.Trigger.enabled.is_(True),
                )
                .order_by(m.Trigger.created_at, m.Trigger.id)
            )
        ).scalars()
        for trigger in rows:
            assert trigger.agent_id is not None  # ck_trigger_target: no flow_id
            found[trigger.agent_id].append(_trigger_prefill(trigger))
    return found


async def _triggers(db: AsyncSession, source: m.Agent) -> list[dict[str, Any]]:
    return (await _triggers_of(db, [source.id]))[source.id]


def _token_role(hirer: m.OrgMember, principal: Principal | None) -> str | None:
    """The role on the hirer's own live token. A principal that is not the
    hirer's lends nothing (`chat.context.base.viewer_for_member`)."""
    if principal is None or principal.kind != "operator":
        return None
    if principal.subject != hirer.subject or principal.tenant_id != hirer.tenant_id:
        return None
    return principal.role


async def _knowledge_of(
    db: AsyncSession,
    agent_ids: Sequence[uuid.UUID],
    hirer: m.OrgMember,
    principal: Principal | None,
) -> dict[uuid.UUID, tuple[list[m.KnowledgeGrant], int]]:
    """Per agent: its own knowledge grants the hirer may read, and how many
    it has. A person reads a base the way every `/knowledge/*` read route and
    a chat's context let them (`chat.context.sources`): holding
    `knowledge:view`, for a live shared base. A chat's own base is no one's
    knowledge."""
    grants: dict[uuid.UUID, list[m.KnowledgeGrant]] = {agent_id: [] for agent_id in agent_ids}
    if agent_ids:
        rows = (
            await db.execute(
                select(m.KnowledgeGrant)
                .where(
                    m.KnowledgeGrant.grantee_type == "agent",
                    m.KnowledgeGrant.grantee_id.in_(agent_ids),
                )
                .order_by(m.KnowledgeGrant.created_at, m.KnowledgeGrant.id)
            )
        ).scalars()
        for grant in rows:
            grants[grant.grantee_id].append(grant)
    every = [g for found in grants.values() for g in found]
    readable: set[uuid.UUID] = set()
    if every:
        authority = await authority_for_member(db, hirer, token_role=_token_role(hirer, principal))
        if perm(KNOWLEDGE, VIEW) in authority.tenant_wide:
            readable = set(
                (
                    await db.execute(
                        select(m.KnowledgeBase.id).where(
                            m.KnowledgeBase.id.in_({g.kb_id for g in every}),
                            m.KnowledgeBase.deleted_at.is_(None),
                            m.KnowledgeBase.kind == KB_KIND_SHARED,
                        )
                    )
                ).scalars()
            )
    return {
        agent_id: ([g for g in found if g.kb_id in readable], len(found))
        for agent_id, found in grants.items()
    }


async def _knowledge(
    db: AsyncSession, source: m.Agent, hirer: m.OrgMember, principal: Principal | None
) -> tuple[list[m.KnowledgeGrant], int]:
    return (await _knowledge_of(db, [source.id], hirer, principal))[source.id]


def _own_ids(member: m.OrgMember) -> tuple[uuid.UUID, ...]:
    """The ids a personal skill of `member` may carry in `Skill.owner_user_id`.
    No writer in core sets that column, so its domain is not settled by any
    code: the tables' `*_user_id` columns hold an `org_member.id`
    (`OAuthConnection.created_by_user_id`, from `member_id`), while a
    channel's `user_id` holds `org_member.subject_uuid`. Either is this
    member's alone, so both count as theirs -- and anything else is another
    person's skill."""
    return (member.id, member.subject_uuid)


async def _skills_of(
    db: AsyncSession, agent_ids: Sequence[uuid.UUID], hirer: m.OrgMember
) -> dict[uuid.UUID, tuple[list[m.SkillAssignment], int]]:
    """Per agent: its own enabled skill assignments the hirer may use, and
    how many it has: a live skill with a published version, of the
    organisation or the hirer's own -- another person's personal skill is
    theirs."""
    totals: dict[uuid.UUID, int] = {agent_id: 0 for agent_id in agent_ids}
    kept: dict[uuid.UUID, list[m.SkillAssignment]] = {agent_id: [] for agent_id in agent_ids}
    if not agent_ids:
        return {}
    rows = (
        await db.execute(
            select(m.SkillAssignment, m.Skill)
            .outerjoin(m.SkillVersion, m.SkillVersion.id == m.SkillAssignment.skill_version_id)
            .outerjoin(m.Skill, m.Skill.id == m.SkillVersion.skill_id)
            .where(
                m.SkillAssignment.agent_id.in_(agent_ids),
                m.SkillAssignment.deleted_at.is_(None),
                m.SkillAssignment.enabled.is_(True),
            )
            .order_by(m.SkillAssignment.created_at, m.SkillAssignment.id)
        )
    ).tuples()
    own = (None, *_own_ids(hirer))
    for assignment, skill in rows:
        if assignment.agent_id is None:  # pragma: no cover - filtered by the query
            continue
        totals[assignment.agent_id] += 1
        if (
            skill is not None
            and skill.deleted_at is None
            and skill.current_version_id is not None
            and skill.owner_user_id in own
        ):
            kept[assignment.agent_id].append(assignment)
    return {agent_id: (kept[agent_id], totals[agent_id]) for agent_id in agent_ids}


async def _skills(
    db: AsyncSession, source: m.Agent, hirer: m.OrgMember
) -> tuple[list[m.SkillAssignment], int]:
    return (await _skills_of(db, [source.id], hirer))[source.id]


async def copy_plans(
    db: AsyncSession,
    *,
    sources: Sequence[m.Agent],
    hirer: m.OrgMember,
    principal: Principal | None = None,
) -> dict[uuid.UUID, CopyPlan]:
    """`copy_plan` for many sources at once, in a fixed number of statements
    (the template catalog lists a tenant's agents). A source that cannot be
    copied (`is_copyable`) has no plan."""
    copyable = [s for s in sources if is_copyable(s)]
    ids = [s.id for s in copyable]
    knowledge = await _knowledge_of(db, ids, hirer, principal)
    skills = await _skills_of(db, ids, hirer)
    systems = await _systems_of(db, ids)
    triggers = await _triggers_of(db, ids)
    return {
        agent_id: CopyPlan(
            systems=systems[agent_id],
            triggers=triggers[agent_id],
            knowledge_total=knowledge[agent_id][1],
            knowledge_kept=len(knowledge[agent_id][0]),
            skills_total=skills[agent_id][1],
            skills_kept=len(skills[agent_id][0]),
        )
        for agent_id in ids
    }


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
    return (await copy_plans(db, sources=[source], hirer=hirer, principal=principal))[source.id]


def offered_logins(plan: CopyPlan, installed: Sequence[InstalledIntegration]) -> list[str]:
    """The systems a hire of the copy offers logins for, as integration names,
    sorted: each system the source's tools are bound for (by the integration
    of that name or tool key; else the system as is, which no hire can bind),
    and the source of each of its event triggers -- without a login there an
    event trigger is not created. The catalog's `systems`, the preview's
    connections and the hire's offered logins are this one list."""
    by_key: dict[str, str] = {}
    for item in installed:
        by_key.setdefault(item.integration.tool_key, item.integration.name)
        by_key[item.integration.name] = item.integration.name
    names = {by_key.get(system, system) for system in plan.systems}
    names |= {
        str(t["source"]) for t in plan.triggers if t.get("kind") == "event" and t.get("source")
    }
    return sorted(names)


def trigger_token(plan: CopyPlan) -> str:
    """What pins the plan's trigger list: `trigger_settings` name triggers by
    position, so a hire that names any confirms it was shown this list
    (`POST /agents/{id}/hire-copy`, 409 `source_changed` otherwise)."""
    raw = json.dumps(plan.triggers, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


async def usable_model(db: AsyncSession, model_config_id: Any) -> m.ModelConfig | None:
    """The source's model when it can run an agent here, else None (the
    tenant default): what a copy runs on unless the hire picks another one
    -- the hire and its preview both ask this."""
    if not model_config_id:
        return None
    mc = await db.get(m.ModelConfig, uuid.UUID(str(model_config_id)))
    if mc is None or not_a_chat_model(mc):
        return None
    return mc


async def _usable_model(db: AsyncSession, model_config_id: Any) -> uuid.UUID | None:
    mc = await usable_model(db, model_config_id)
    return mc.id if mc is not None else None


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
    `dropped_skills`, `dropped_rules`) and which triggers start switched
    off."""
    _require_copyable(source)
    if source.tenant_id != tenant_id:
        raise SourceNotCopyable(f"agent {source.id} cannot be copied")
    dept = await hire_department(
        db,
        tenant_id=tenant_id,
        department_id=department_id,
        owner_hire=owner_hire,
        owner_member_id=hirer.id,
    )
    report = report if report is not None else HireReport()
    payload = await published_payload(db, source)
    triggers = await _triggers(db, source)
    bound = {binding.integration.name for binding in bindings}
    settings = dict(trigger_settings or {})
    _checked_trigger_settings(triggers, settings, bound)

    narrowing = await hire_narrowing(
        db,
        dept=dept,
        narrowing=portable_narrowing(payload),
        # Copied without its login pins, then tightened to the target department's frame:
        # the source's department may allow more.
        fit_to_frame=True,
        agent_name=source.name,
        what="agent",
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
    report.dropped_rules = await add_hired_agent(
        db,
        agent,
        dept,
        gated=gated,
        copy_from=source_rules(payload),
        hired_by=hirer.id,
    )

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
    await finish_hire(
        db,
        agent=agent,
        # `hire_department` admits a personal department only as the hirer's own.
        member=hirer.id if dept.kind == DEPARTMENT_KIND_PERSONAL else None,
        triggers=triggers,
        config={},
        bindings=bindings,
        settings=settings,
        report=report,
        actor_id=hirer.id,
        principal=principal,
    )
    return agent
