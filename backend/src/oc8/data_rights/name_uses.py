"""What still uses a system's name: the departments and agents with rules
under it (`oc8.data_rights.lost_names`).

An archived one counts, since restoring it brings its rules back. Not a
department whose owner has left, nor its agents: it cannot be restored
(`departments.personal.ensure_owner_present`). An agent's older versions do not
count, or a name would never be free again.

Before a flush stores a new use, the record of a name nothing used until then
goes: whoever names a system from then on does not mean the lost one. Old rules
that come back are no new use: an entry that was only switched off, or an agent
set back to an older version (`rules_come_back`). Every way to save a frame, an
agent, a version or a login passes here. No name is waited
for (`releases.lock_systems` comes before the rows, which are held by now), and
no record either.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, delete, event, inspect, not_, select
from sqlalchemy.orm import Session

from oc8 import models as m


@dataclass(frozen=True)
class NameUser:
    """A department, or an agent of one, with rules for the name."""

    name: str
    department_id: uuid.UUID | None
    kind: str | None
    is_agent: bool
    archived: bool


def users_of(session: Session, tenant_id: uuid.UUID, name: str) -> list[NameUser]:
    """The departments whose frame switches the name on, and the agents that
    have it switched on, a rule for it or a login chosen for it, as edited or
    as published. Switched off, it lets nobody do anything."""
    owner = select(m.OrgMember.id).where(
        m.OrgMember.id == m.Department.owner_member_id,
        m.OrgMember.tenant_id == m.Department.tenant_id,
        m.OrgMember.deleted_at.is_(None),
    )
    # Never NULL, for an agent whose department is gone too.
    gone_for_good = and_(
        m.Department.deleted_at.is_not(None),
        m.Department.owner_member_id.is_not(None),
        not_(owner.exists()),
    )
    departments = session.execute(
        select(
            m.Department.id,
            m.Department.name,
            m.Department.kind,
            m.Department.deleted_at,
            m.Department.frame["tools"],
            m.Department.pending_frame_tools,
        )
        .where(m.Department.tenant_id == tenant_id, not_(gone_for_good))
        .order_by(m.Department.name)
    )
    found = [
        NameUser(title, dept_id, kind, is_agent=False, archived=gone is not None)
        for dept_id, title, kind, gone, *tools in departments.tuples()
        if any(name in _switched_on(each) for each in tools)
    ]
    logins = set(
        session.scalars(
            select(m.AgentToolAccess.agent_id).where(
                m.AgentToolAccess.tenant_id == tenant_id, m.AgentToolAccess.tool_key == name
            )
        )
    )
    published = m.AgentVersion.payload
    agents = session.execute(
        select(
            m.Agent.id,
            m.Agent.name,
            m.Agent.department_id,
            m.Department.kind,
            m.Agent.deleted_at,
            m.Department.deleted_at,
            m.Agent.narrowing["tools"],
            published["narrowing"]["tools"],
            m.Agent.guardrails,
            published["guardrails"],
        )
        .outerjoin(m.Department, m.Department.id == m.Agent.department_id)
        .outerjoin(m.AgentVersion, m.AgentVersion.id == m.Agent.current_version_id)
        .where(m.Agent.tenant_id == tenant_id, not_(gone_for_good))
        .order_by(m.Agent.name)
    )
    for agent_id, title, dept_id, kind, gone, dept_gone, *said in agents.tuples():
        tools, live_tools, rules, live_rules = said
        if (
            agent_id in logins
            or any(name in _switched_on(each) for each in (tools, live_tools))
            or any(name in _ruled(each) for each in (rules, live_rules))
        ):
            archived = gone is not None or dept_gone is not None
            found.append(NameUser(title, dept_id, kind, is_agent=True, archived=archived))
    return found


def _switched_on(tools: Any) -> set[str]:
    if not isinstance(tools, dict):
        return set()
    return {
        name
        for name, entry in tools.items()
        if (entry.get("enabled") if isinstance(entry, dict) else entry is not None)
    }


def _ruled(rules: Any) -> set[str]:
    """The connections a rule set (`guardrails.model`) names anywhere."""
    if isinstance(rules, dict):
        named = rules.get("connection")
        found = {named} if isinstance(named, str) else set()
        return found.union(*(_ruled(each) for each in rules.values()))
    return set().union(*(_ruled(each) for each in rules)) if isinstance(rules, list) else set()


# ------------------------------------------------------------- a new use is saved


def forget(session: Session, tenant_id: uuid.UUID, names: Collection[str]) -> None:
    """The records of these names go. One that another transaction is just
    dropping is left to it."""
    lost = m.LostSystemName
    held = (
        select(lost.id)
        .where(lost.tenant_id == tenant_id, lost.name.in_(names))
        .with_for_update(skip_locked=True)
    )
    session.execute(
        delete(lost).where(lost.id.in_(held)), execution_options={"synchronize_session": False}
    )


@event.listens_for(Session, "before_flush")
def _before_a_new_use(session: Session, _context: Any, _instances: Any) -> None:
    named: dict[uuid.UUID, dict[str, list[Any]]] = {}
    for row in (*session.new, *session.dirty):
        for name in _named_by(row):
            named.setdefault(row.tenant_id, {}).setdefault(name, []).append(row)
    for tenant_id, names in named.items():
        kept = session.scalars(
            select(m.LostSystemName.name)
            .where(m.LostSystemName.tenant_id == tenant_id, m.LostSystemName.name.in_(names))
            .distinct()
        )
        # As stored: what this flush saves is no use yet.
        unused = [
            name
            for name in kept.all()
            if not any(_said_before(session, row, name) for row in names[name])
            and not users_of(session, tenant_id, name)
        ]
        if unused:
            forget(session, tenant_id, unused)


def rules_come_back(agent: m.Agent, payload: Mapping[str, Any]) -> None:
    """Before `agent` is set back to an older version: the names in it are no
    new use, whatever they were lost by. Holds for this loaded agent."""
    inspect(agent).info[_CAME_BACK] = _in_version(payload)


_CAME_BACK = "names_of_an_older_version"


def _in_version(payload: Any) -> set[str]:
    if not isinstance(payload, Mapping):
        return set()
    return _switched_on(_tools(payload.get("narrowing"))) | _ruled(payload.get("guardrails"))


def _said_before(session: Session, row: Any, name: str) -> bool:
    """Whether the row as stored names the system already, switched off
    included, or gets its older rules back: then they are the lost system's."""
    if name in inspect(row).info.get(_CAME_BACK, ()):
        return True
    if row in session.new:
        return False
    if isinstance(row, m.Department):
        frame, pending = m.Department.frame, m.Department.pending_frame_tools
        found = session.execute(select(frame, pending).where(m.Department.id == row.id)).one()
        return any(name in (tools or {}) for tools in (_tools(found[0]), found[1]))
    if isinstance(row, m.Agent):
        found = session.execute(
            select(m.Agent.narrowing, m.Agent.guardrails).where(m.Agent.id == row.id)
        ).one()
        return name in (_tools(found[0]) or {}) or name in _ruled(found[1])
    return False


def _named_by(row: Any) -> Iterator[str]:
    """The names a row uses in what is about to be stored of it."""
    if isinstance(row, m.Department):
        yield from _switched_on(_tools(_changed(row, "frame")))
        yield from _switched_on(_changed(row, "pending_frame_tools"))
    elif isinstance(row, m.Agent):
        yield from _switched_on(_tools(_changed(row, "narrowing")))
        yield from _ruled(_changed(row, "guardrails"))
    elif isinstance(row, m.AgentVersion):
        yield from _in_version(_changed(row, "payload"))
    elif isinstance(row, m.AgentToolAccess) and _changed(row, "tool_key"):
        yield row.tool_key


def _changed(row: Any, field: str) -> Any:
    """The new value of `field`; None when it stays."""
    added = inspect(row).attrs[field].history.added
    return added[0] if added else None


def _tools(value: Any) -> Any:
    return value.get("tools") if isinstance(value, Mapping) else None
