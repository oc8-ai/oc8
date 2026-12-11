"""The template catalog: everything a person may start a new agent from, as
one list of uniform items (the hire dialog's gallery, the Copilot's
`find_templates`).

* `capa_installed` -- the capa agent templates the person may hire today:
  exactly `GET /capas/agent-templates` (holders of `plugin:manage`) and
  `GET /personal-department/templates` (holders of `department:own`), with
  the same rules, because they are those two lists.
* `capa_available` -- agent templates on disk this tenant has not installed
  (`GET /capas/available`, `plugin:view`). Only in the `all` view: the
  Copilot offers them, the dialog does not.
* `agent` -- the agents `agents.repo.visible_agents` shows the person.
* `agent_shared` -- the agents others shared as templates that the person
  cannot see otherwise. Of those only the catalog fields below leave this
  module: name, role, a trimmed summary, the avatar seed, who shared it and
  what a copy would need -- never the agent.

Agent items show the source's PUBLISHED role and mission, which is what a copy
carries (`agents.hire_copy`); an unpublished edit is nobody else's yet. Only
copyable agents are listed (`hire_copy.is_copyable`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire_copy import (
    CopyPlan,
    copy_plans,
    is_copyable,
    offered_logins,
    trigger_token,
)
from oc8.agents.repo import TemplateSource, template_sources
from oc8.agents.versioning import version_payload
from oc8.authz.authority import resolve_authority, tenant_wide_read
from oc8.authz.permissions import AGENT, DEPARTMENT_OWN, MANAGE, PLUGIN, VIEW, perm
from oc8.authz.scope import scope_for_principal
from oc8.connections.integrations import installed_integrations

if TYPE_CHECKING:
    from oc8.api.v1.capas import AgentTemplateDTO
    from oc8.api.v1.personal_departments import PersonalTemplateDTO
    from oc8.auth import Principal

__all__ = ["CatalogItem", "CatalogKind", "CatalogView", "catalog_for", "summary_of"]

CatalogKind = Literal["capa_installed", "capa_available", "agent", "agent_shared"]
CatalogView = Literal["capas", "agents", "all"]

#: The longest summary a tile shows.
SUMMARY_MAX = 160


@dataclass(frozen=True)
class CatalogItem:
    kind: CatalogKind
    #: The capa id (installed), the plugin id (available) or the agent id.
    id: uuid.UUID | str
    label: str
    role_title: str
    summary: str
    avatar_seed: str
    #: Where a hire from it goes: a standard department, or a personal one.
    scope: Literal["department", "personal"]
    #: The source agent's department; None for a capa and for somebody else's
    #: personal department.
    department_name: str | None
    #: The display name of whoever shared it (`agent_shared` from a personal
    #: department: its owner); None otherwise.
    shared_by: str | None
    #: The systems a hire offers logins for, all optional for an agent.
    systems: list[str]
    has_triggers: bool
    #: What a copy would leave out for this person: knowledge sources they may
    #: not read, skills they may not use.
    knowledge_dropped: int
    skills_dropped: int
    requires_install: bool
    can_install: bool
    #: Agents with triggers: pins the trigger list a hire's `trigger_settings`
    #: name by position (`hire_copy.trigger_token`). None otherwise.
    trigger_token: str | None = None
    #: The version the item's texts were read from: an agent's published
    #: version id, an available capa's manifest version. None for an installed
    #: capa (its capa id names it). Keys the Copilot's embedding cache; not
    #: shown.
    version: str | None = None


def summary_of(text: str, limit: int = SUMMARY_MAX) -> str:
    """`text` on one line, cut to `limit` characters on a word boundary."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1]
    if " " in cut and flat[limit - 1] != " ":
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-") + "…"


def _matches(item: CatalogItem, query: str | None) -> bool:
    if not query or not query.strip():
        return True
    needle = query.strip().lower()
    return any(needle in text.lower() for text in (item.label, item.role_title, item.summary))


def _installed_item(
    template: AgentTemplateDTO | PersonalTemplateDTO, scope: Literal["department", "personal"]
) -> CatalogItem:
    connections = (*template.connections_any, *template.connections_optional)
    return CatalogItem(
        kind="capa_installed",
        id=uuid.UUID(template.capa_id),
        label=template.label,
        role_title=template.agent.role_title,
        summary=summary_of(template.summary or template.agent.mission),
        avatar_seed=template.label,
        scope=scope,
        department_name=None,
        shared_by=None,
        systems=[c.integration for c in connections],
        has_triggers=bool(template.agent.triggers),
        knowledge_dropped=0,
        skills_dropped=0,
        requires_install=False,
        can_install=False,
    )


async def _capa_items(
    db: AsyncSession, principal: Principal, *, tenant_wide: frozenset[str], available: bool
) -> list[CatalogItem]:
    # Deferred: the capa lists are those routes' own bodies -- reusing them is
    # what keeps "the same rules" true -- and `oc8.api.v1` imports this
    # package (the same cycle `agents.repo` defers `_listquery` for).
    from oc8.api.v1.capas import list_agent_templates, list_available
    from oc8.api.v1.personal_departments import list_personal_templates

    out: list[CatalogItem] = []
    manage = perm(PLUGIN, MANAGE) in tenant_wide
    if manage:
        out += [_installed_item(t, "department") for t in await list_agent_templates(db, principal)]
    if DEPARTMENT_OWN in tenant_wide:
        out += [
            _installed_item(t, "personal") for t in await list_personal_templates(db, principal)
        ]
    if available and perm(PLUGIN, VIEW) in tenant_wide:
        page = await list_available(
            db, principal, search=None, type="agent_template", group_by=None, limit=1000, offset=0
        )
        for plugin in page.items:
            if plugin.installed or not plugin.valid:
                continue
            label = plugin.label or plugin.name
            out.append(
                CatalogItem(
                    kind="capa_available",
                    id=plugin.plugin_id,
                    label=label,
                    role_title="",
                    summary=summary_of(plugin.summary or ""),
                    avatar_seed=label,
                    scope="department",
                    department_name=None,
                    shared_by=None,
                    systems=[],
                    has_triggers=False,
                    knowledge_dropped=0,
                    skills_dropped=0,
                    requires_install=True,
                    can_install=manage,
                    version=plugin.version,
                )
            )
    return out


async def _published_payloads(
    db: AsyncSession, agents: list[m.Agent]
) -> dict[uuid.UUID, dict[str, object]]:
    """Each agent's published configuration, by agent id, in one statement."""
    ids = [a.current_version_id for a in agents if a.current_version_id is not None]
    if not ids:
        return {}
    rows = (await db.execute(select(m.AgentVersion).where(m.AgentVersion.id.in_(ids)))).scalars()
    return {v.agent_id: version_payload(v) for v in rows}


async def _display_names(db: AsyncSession, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = await db.execute(
        select(m.OrgMember.id, m.OrgMember.display_name).where(m.OrgMember.id.in_(ids))
    )
    return {member_id: name for member_id, name in rows.tuples() if name}


def _agent_item(
    source: TemplateSource,
    payload: dict[str, object],
    plan: CopyPlan,
    shared_by: str | None,
    systems: list[str],
) -> CatalogItem:
    agent = source.agent
    return CatalogItem(
        kind="agent_shared" if source.shared else "agent",
        id=agent.id,
        label=agent.name,
        role_title=str(payload.get("role_title") or ""),
        summary=summary_of(str(payload.get("mission") or "")),
        avatar_seed=str(agent.id),
        scope="personal" if source.personal else "department",
        department_name=source.department_name,
        shared_by=shared_by if source.shared else None,
        systems=systems,
        has_triggers=bool(plan.triggers),
        knowledge_dropped=plan.knowledge_total - plan.knowledge_kept,
        skills_dropped=plan.skills_total - plan.skills_kept,
        requires_install=False,
        can_install=False,
        trigger_token=trigger_token(plan) if plan.triggers else None,
        version=str(agent.current_version_id),
    )


async def _agent_items(
    db: AsyncSession,
    principal: Principal,
    member: m.OrgMember,
    *,
    tenant_wide_view: bool,
) -> list[CatalogItem]:
    _member, scope = await scope_for_principal(db, principal)
    sources = [
        s
        for s in await template_sources(
            db,
            tenant_id=principal.tenant_id,
            scope=scope,
            tenant_wide=tenant_wide_view,
            member_id=member.id,
        )
        if is_copyable(s.agent)
    ]
    agents = [s.agent for s in sources]
    payloads = await _published_payloads(db, agents)
    plans = await copy_plans(db, sources=agents, hirer=member, principal=principal)
    names = await _display_names(
        db, {s.owner_member_id for s in sources if s.shared and s.owner_member_id is not None}
    )
    installed = await installed_integrations(db) if plans else []
    return [
        _agent_item(
            s,
            payloads[s.agent.id],
            plans[s.agent.id],
            names.get(s.owner_member_id) if s.owner_member_id is not None else None,
            offered_logins(plans[s.agent.id], installed),
        )
        for s in sources
        if s.agent.id in payloads and s.agent.id in plans
    ]


async def catalog_for(
    db: AsyncSession,
    *,
    principal: Principal,
    member: m.OrgMember,
    view: CatalogView,
    query: str | None,
) -> list[CatalogItem]:
    """The catalog `member` (the person behind `principal`) may start from:
    `capas` -- the installed capa templates; `agents` -- their own visible and
    the shared agents; `all` -- both, plus the capa templates not installed
    (with `plugin:view`). `query` keeps items whose label, role or summary
    contains it."""
    authority = await resolve_authority(db, principal)
    items: list[CatalogItem] = []
    if view in ("capas", "all"):
        items += await _capa_items(
            db, principal, tenant_wide=authority.tenant_wide, available=view == "all"
        )
    if view in ("agents", "all"):
        items += await _agent_items(
            db,
            principal,
            member,
            tenant_wide_view=tenant_wide_read(authority, perm(AGENT, VIEW)),
        )
    return [item for item in items if _matches(item, query)]
