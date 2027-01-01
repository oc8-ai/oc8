"""oc8's own objects as chat context: a compact summary and a deep link
(oc8 Chat spec §5.1). None of them is readable page by page.

Each check is the rule oc8 already applies to that object, held with the
VIEWING member's authority:

* agent, department -- the doors of `GET /agents/{id}` and
  `GET /departments/{id}` (`require_departmental(<kind>:view)`), then the
  scoped repository (`visible_agent` / `visible_department`, with
  `tenant_wide_read`). The rows are loaded ONLY through that repository, so
  `load` keeps the parsed id and `authorize` does the scoped load.
* run -- the Live tab's rule (`api/v1/chat_live.py`, `chat/live.py`,
  `chat/watch.py`, Rulings 15-18): the member must reach the run's agent
  (`reachable_chat_agent`); her own runs and the runs of her own chats show
  in full; the agent's autonomous runs in full only within run reach
  (`run:view`, `reaches_agent_runs`); a colleague's run only to whoever
  reaches the agent's runs and may manage the agent ("All runs"), and then
  REDACTED -- labels and state, never the task, tool arguments or result.
* approval -- the approvals view (`GET /approvals`): `approval:view` held
  tenant-wide or in a seat, then `approvals.repo.load_for_actor`, the only
  legal load of an approval for a person.
* responsibility -- `/copilot/responsibilities`: `copilot:use` held
  tenant-wide, and only the member's own (`copilot.responsibilities.get_owned`'s
  term).
* chat_session -- the chat routes' door, then OWNER ONLY
  (`api/v1/chat.py::_session_owned_by_caller`, Rulings 8/9): another member's
  chat is never pinnable, not even by an org admin.

A summary is shown to a model as untrusted data, so it is plain text of at
most `SUMMARY_CHARS`, credential-shaped text is redacted, and nothing from a
run's context but its result, step count and tool names is ever read: not its
task, which the Live tab does not show either, and never `pending_questions`,
`originating_operator` or any other key.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.repo import visible_agent, visible_agents
from oc8.approvals.content import withheld_from
from oc8.approvals.repo import load_for_actor
from oc8.authz.authority import tenant_wide_read
from oc8.authz.flow_access import (
    flow_department,
    may_view_flow,
    may_view_flows_anywhere,
    viewable_flow_departments,
)
from oc8.authz.permissions import (
    AGENT,
    COPILOT_USE,
    DEPARTMENT,
    MANAGE,
    SKILL,
    VIEW,
    perm,
)
from oc8.authz.scope import APPROVAL_VIEW, AgentActor
from oc8.chat.context.base import ContextPage, Viewer
from oc8.chat.context.registry import register
from oc8.chat.context.sources import DEFAULT_CLASSIFICATION
from oc8.chat.reach import reachable_chat_agent, reaches_agent_runs
from oc8.chat.told import told_to
from oc8.chat.tree import visible_path
from oc8.copilot.privacy import is_others_oscar_run
from oc8.copilot.redaction import redact_text
from oc8.data_rights.pins import closed_duties, words_restricted
from oc8.data_rights.results import may_see_content
from oc8.departments.repo import (
    department_kind,
    personal_content_hidden,
    visible_department,
    visible_departments,
)
from oc8.runtime.person import whose_run
from oc8.runtime.run_inputs import may_manage_agent

#: The longest summary a resolver hands back.
SUMMARY_CHARS = 500
#: How many of a chat's newest messages its summary quotes, at most.
_CHAT_MESSAGES = 6
_CHAT_MESSAGE_CHARS = 160
#: How many distinct tool names a run summary lists.
_RUN_TOOLS = 8


def _compact(text: str, limit: int = SUMMARY_CHARS) -> str:
    """One line, credentials redacted, at most `limit` characters."""
    flat = redact_text(" ".join(str(text).split()))
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _holds(viewer: Viewer, permission: str) -> bool:
    """`require_departmental(permission)`'s admission test: held tenant-wide or
    in at least one seat."""
    return permission in viewer.authority.tenant_wide or viewer.scope.holds_anywhere(permission)


def _chat_door(viewer: Viewer) -> bool:
    """The chat and Live routes' door:
    `require_departmental(agent:view, or_tenant_wide=copilot:use)`."""
    return _holds(viewer, perm(AGENT, VIEW)) or COPILOT_USE in viewer.authority.tenant_wide


@dataclass
class Scoped[T]:
    """A pinned id, and -- once `authorize` has loaded it through the scoped
    repository for THIS viewer -- its row. A fresh instance per resolution."""

    id: uuid.UUID
    row: T | None = None
    #: Set by `authorize` when this viewer may see the object's metadata but
    #: not its content -- a personal agent reached as a `department:manage`
    #: holder (`departments.repo.personal_content_hidden`), or an approval
    #: about data they may not see (`approvals.content`).
    metadata_only: bool = False

    def loaded(self) -> T:
        if self.row is None:
            raise LookupError("not authorized yet")
        return self.row


class _Summarized:
    readable = False

    async def classification(self, db: AsyncSession, obj: Any) -> str:
        return DEFAULT_CLASSIFICATION

    async def read(self, db: AsyncSession, obj: Any, page: int) -> ContextPage | None:
        return None


# ----------------------------------------------------------------------- agent


class AgentResolver(_Summarized):
    kind = "agent"

    def admits(self, viewer: Viewer) -> bool:
        return _holds(viewer, perm(AGENT, VIEW))

    async def load(self, db: AsyncSession, tenant_id: Any, ref_id: str) -> Any | None:
        return Scoped[m.Agent](id=uuid.UUID(ref_id))

    async def authorize(self, db: AsyncSession, viewer: Viewer, obj: Any) -> bool:
        row = await visible_agent(
            db,
            scope=viewer.scope,
            tenant_wide=tenant_wide_read(viewer.authority, perm(AGENT, VIEW)),
            agent_id=obj.id,
            member_id=viewer.member.id,
            manage_all=tenant_wide_read(viewer.authority, perm(DEPARTMENT, MANAGE)),
        )
        if row is None or row.tenant_id != viewer.member.tenant_id:
            return False
        obj.row = row
        if row.department_id is not None:
            kind = await department_kind(
                db, tenant_id=row.tenant_id, department_id=row.department_id
            )
            obj.metadata_only = personal_content_hidden(
                kind=kind, department_id=row.department_id, scope=viewer.scope
            )
        return True

    def ref_id(self, obj: Any) -> str:
        return str(obj.id)

    def label(self, obj: Any) -> str:
        return str(obj.loaded().name)

    async def summary(self, db: AsyncSession, obj: Any) -> str:
        agent = obj.loaded()
        head = f"Agent {agent.name} ({agent.role_title or 'no role title'}), status {agent.status}."
        if obj.metadata_only:
            return _compact(head)
        return _compact(f"{head} Mission: {agent.mission or 'none'}")

    def deep_link(self, obj: Any) -> str | None:
        return f"/agents/{obj.id}"

    async def search(self, db: AsyncSession, viewer: Viewer, query: str, limit: int) -> list[Any]:
        if not self.admits(viewer):
            return []
        rows, _total = await visible_agents(
            db,
            scope=viewer.scope,
            tenant_wide=tenant_wide_read(viewer.authority, perm(AGENT, VIEW)),
            search=query,
            limit=limit,
        )
        return [Scoped(id=row.id, row=row) for row in rows]


# ------------------------------------------------------------------ department


class DepartmentResolver(_Summarized):
    kind = "department"

    def admits(self, viewer: Viewer) -> bool:
        return _holds(viewer, perm(DEPARTMENT, VIEW))

    async def load(self, db: AsyncSession, tenant_id: Any, ref_id: str) -> Any | None:
        return Scoped[m.Department](id=uuid.UUID(ref_id))

    async def authorize(self, db: AsyncSession, viewer: Viewer, obj: Any) -> bool:
        row = await visible_department(
            db,
            scope=viewer.scope,
            tenant_wide=tenant_wide_read(viewer.authority, perm(DEPARTMENT, VIEW)),
            department_id=obj.id,
            member_id=viewer.member.id,
            manage_all=tenant_wide_read(viewer.authority, perm(DEPARTMENT, MANAGE)),
        )
        if row is None or row.tenant_id != viewer.member.tenant_id:
            return False
        obj.row = row
        return True

    def ref_id(self, obj: Any) -> str:
        return str(obj.id)

    def label(self, obj: Any) -> str:
        return str(obj.loaded().name)

    async def summary(self, db: AsyncSession, obj: Any) -> str:
        dept = obj.loaded()
        return _compact(f"Department {dept.name}. Goal: {dept.goal or 'none'}")

    def deep_link(self, obj: Any) -> str | None:
        return f"/departments/{obj.id}"

    async def search(self, db: AsyncSession, viewer: Viewer, query: str, limit: int) -> list[Any]:
        if not self.admits(viewer):
            return []
        rows, _total = await visible_departments(
            db,
            scope=viewer.scope,
            tenant_wide=tenant_wide_read(viewer.authority, perm(DEPARTMENT, VIEW)),
            search=query,
            limit=limit,
        )
        return [Scoped(id=row.id, row=row) for row in rows]


# ------------------------------------------------------------------------- run


@dataclass
class RunView:
    """A run as one viewer may see it. Both flags fail closed and only
    `authorize` sets them: `authorized` once the viewer may see the run at
    all (until then nothing of it is shown, like `Scoped.loaded()`), and
    `redacted` is cleared for a run that is the viewer's own, the agent's
    autonomous run, or a run of the viewer's own chat. `hidden`, too, is
    cleared by it: for a viewer who may see what the run read
    (`data_rights.results`)."""

    run: m.AgentRun
    redacted: bool = True
    hidden: bool = True
    authorized: bool = False

    def shown(self) -> m.AgentRun:
        if not self.authorized:
            raise LookupError("not authorized yet")
        return self.run


class RunResolver(_Summarized):
    kind = "run"

    def admits(self, viewer: Viewer) -> bool:
        return _chat_door(viewer)

    async def load(self, db: AsyncSession, tenant_id: Any, ref_id: str) -> Any | None:
        run = (
            await db.execute(
                select(m.AgentRun).where(
                    m.AgentRun.id == uuid.UUID(ref_id), m.AgentRun.tenant_id == tenant_id
                )
            )
        ).scalar_one_or_none()
        return RunView(run=run) if run is not None else None

    async def authorize(self, db: AsyncSession, viewer: Viewer, obj: Any) -> bool:
        obj.hidden = not await may_see_content(db, obj.run, member_id=viewer.member.id)
        return await self._reaches(db, viewer, obj)

    async def _reaches(self, db: AsyncSession, viewer: Viewer, obj: Any) -> bool:
        run: m.AgentRun = obj.run
        agent = await reachable_chat_agent(
            db, authority=viewer.authority, scope=viewer.scope, agent_id=run.agent_id
        )
        if agent is None or await is_others_oscar_run(db, run, viewer.member.id):
            return False
        whose = await whose_run(db, run)
        if whose.is_own(viewer.member.id) or await self._of_own_chat(db, viewer, run):
            obj.redacted = False
            obj.authorized = True
            return True
        # Not her conversation: a run read, so run reach first (`run:view`,
        # the run doors' rule), as on the Live timeline.
        if not await reaches_agent_runs(
            db, authority=viewer.authority, scope=viewer.scope, agent=agent
        ):
            return False
        if whose.autonomous:
            obj.redacted = False
            obj.authorized = True
            return True
        # A colleague's run: under "All runs" only, which needs the right to
        # manage the agent -- and then labels and state only (Ruling 15).
        obj.redacted = True
        obj.authorized = await may_manage_agent(
            db, agent=agent, authority=viewer.authority, scope=viewer.scope
        )
        return bool(obj.authorized)

    @staticmethod
    async def _of_own_chat(db: AsyncSession, viewer: Viewer, run: m.AgentRun) -> bool:
        """A run of one of the viewer's own chats with this agent -- the
        session-audience branch of `chat/watch.py::may_watch_run`."""
        raw = (run.context or {}).get("chat_session_id")
        if not raw:
            return False
        try:
            session_id = uuid.UUID(str(raw))
        except ValueError:
            return False
        owned = await db.execute(
            select(m.ChatSession.id).where(
                m.ChatSession.id == session_id,
                m.ChatSession.tenant_id == viewer.member.tenant_id,
                m.ChatSession.member_id == viewer.member.id,
                m.ChatSession.agent_id == run.agent_id,
            )
        )
        return owned.scalar_one_or_none() is not None

    def ref_id(self, obj: Any) -> str:
        return str(obj.run.id)

    def label(self, obj: Any) -> str:
        run = obj.shown()
        return f"Run {str(run.id)[:8]} ({run.source})"

    async def summary(self, db: AsyncSession, obj: Any) -> str:
        run: m.AgentRun = obj.shown()
        ctx = run.context or {}
        steps = ctx.get("steps") if isinstance(ctx.get("steps"), int) else 0
        head = f"run ({run.source}), state {run.state}, {steps} steps."
        if obj.hidden:
            return _compact(f"Agent {head} It read data the viewer may not see: no result shown.")
        if obj.redacted:
            tools: list[str] = []
            for call in ctx.get("toolCalls") or []:
                name = call.get("tool") if isinstance(call, dict) else None
                if isinstance(name, str) and name and name not in tools:
                    tools.append(name)
            listed = f" Tools used: {', '.join(tools[:_RUN_TOOLS])}." if tools else ""
            return _compact(f"A colleague's {head}{listed} Task and result are not shown.")
        # Never the task: no more than the Live tab's run item shows.
        output = ctx.get("output")
        result = _compact(str(output), 400) if output else "none yet"
        return _compact(f"Agent {head} Result: {result}")

    def deep_link(self, obj: Any) -> str | None:
        return f"/activity?run={obj.run.id}"

    async def search(self, db: AsyncSession, viewer: Viewer, query: str, limit: int) -> list[Any]:
        # A run is pinned from a link to it, not found by a name search.
        return []


# -------------------------------------------------------------------- approval


class ApprovalResolver(_Summarized):
    kind = "approval"

    def admits(self, viewer: Viewer) -> bool:
        return _holds(viewer, APPROVAL_VIEW)

    async def load(self, db: AsyncSession, tenant_id: Any, ref_id: str) -> Any | None:
        return Scoped[m.ApprovalRequest](id=uuid.UUID(ref_id))

    async def authorize(self, db: AsyncSession, viewer: Viewer, obj: Any) -> bool:
        actor = AgentActor(member=viewer.member, scope=viewer.scope, via="chat_context")
        row = await load_for_actor(db, obj.id, actor=actor)
        if row is None or row.tenant_id != viewer.member.tenant_id:
            return False
        obj.row = row
        # A model reads what is quoted: that somebody may decide the card is
        # not enough (R98), they must be able to read the work behind it.
        obj.metadata_only = bool(await withheld_from(db, [row], member_id=viewer.member.id))
        return True

    def ref_id(self, obj: Any) -> str:
        return str(obj.id)

    def label(self, obj: Any) -> str:
        row = obj.loaded()
        if obj.metadata_only:
            return f"Approval {str(row.id)[:8]}"
        return str(row.title or "Approval")

    async def summary(self, db: AsyncSession, obj: Any) -> str:
        row = obj.loaded()
        if obj.metadata_only:
            return _compact(
                f"Approval ({row.action_type}), status {row.status}. It is about data "
                "the viewer may not see: no content shown."
            )
        amount = f", amount {row.amount_text}" if row.amount_text else ""
        return _compact(
            f"Approval '{row.title or 'untitled'}' ({row.action_type}), status "
            f"{row.status}{amount}. {row.detail or ''}"
        )

    def deep_link(self, obj: Any) -> str | None:
        return "/workspace"

    async def search(self, db: AsyncSession, viewer: Viewer, query: str, limit: int) -> list[Any]:
        # An approval is pinned from the queue, not found by a name search:
        # `visible_approvals` lists by status, it does not search.
        return []


# -------------------------------------------------------------- responsibility


class ResponsibilityResolver(_Summarized):
    kind = "responsibility"

    def admits(self, viewer: Viewer) -> bool:
        return COPILOT_USE in viewer.authority.tenant_wide

    async def load(self, db: AsyncSession, tenant_id: Any, ref_id: str) -> Any | None:
        return (
            await db.execute(
                select(m.Responsibility).where(
                    m.Responsibility.id == uuid.UUID(ref_id),
                    m.Responsibility.tenant_id == tenant_id,
                )
            )
        ).scalar_one_or_none()

    async def authorize(self, db: AsyncSession, viewer: Viewer, obj: Any) -> bool:
        return bool(obj.member_id == viewer.member.id) and not await closed_duties(
            db, [obj], tenant_id=obj.tenant_id
        )

    def ref_id(self, obj: Any) -> str:
        return str(obj.id)

    def label(self, obj: Any) -> str:
        return str(obj.title)

    async def classification(self, db: AsyncSession, obj: Any) -> str:
        # Its words are those of the runs that wrote them, and go to whatever model the
        # chat has.
        wrote = [(obj.created_by_run_id, obj.created_at)]
        if obj.next_step:
            wrote.append((obj.next_step_run_id, obj.updated_at))
        holds = await words_restricted(db, obj, wrote, chat=obj.chat_session_id)
        return "restricted" if holds else DEFAULT_CLASSIFICATION

    async def summary(self, db: AsyncSession, obj: Any) -> str:
        return _compact(
            f"Responsibility '{obj.title}', state {obj.state}. Goal: {obj.goal}. "
            f"Next step: {obj.next_step or 'none'}"
        )

    def deep_link(self, obj: Any) -> str | None:
        return "/oscar"

    async def search(self, db: AsyncSession, viewer: Viewer, query: str, limit: int) -> list[Any]:
        if not self.admits(viewer):
            return []
        rows = await db.execute(
            select(m.Responsibility)
            .where(
                m.Responsibility.tenant_id == viewer.member.tenant_id,
                m.Responsibility.member_id == viewer.member.id,
                m.Responsibility.title.icontains(query, autoescape=True),
            )
            .order_by(m.Responsibility.created_at.desc())
            .limit(limit)
        )
        found = list(rows.scalars())
        closed = await closed_duties(db, found, tenant_id=viewer.member.tenant_id)
        return [duty for duty in found if duty.id not in closed]


# ---------------------------------------------------------------- chat session


class ChatSessionResolver(_Summarized):
    kind = "chat_session"

    def admits(self, viewer: Viewer) -> bool:
        return _chat_door(viewer)

    async def load(self, db: AsyncSession, tenant_id: Any, ref_id: str) -> Any | None:
        return (
            await db.execute(
                select(m.ChatSession).where(
                    m.ChatSession.id == uuid.UUID(ref_id), m.ChatSession.tenant_id == tenant_id
                )
            )
        ).scalar_one_or_none()

    async def authorize(self, db: AsyncSession, viewer: Viewer, obj: Any) -> bool:
        # Owner only, with nobody else (Rulings 8/9). Never a
        # temporary chat (`chat.temporary`): pinned into a kept chat, its
        # summary would outlive it.
        return bool(obj.member_id == viewer.member.id and not obj.temporary)

    def ref_id(self, obj: Any) -> str:
        return str(obj.id)

    def label(self, obj: Any) -> str:
        return str(obj.title or "Chat")

    async def summary(self, db: AsyncSession, obj: Any) -> str:
        if obj.kind == "chat" and obj.current_leaf_id is not None:
            # The conversation its owner sees: the newest messages of the
            # visible path, never a hidden variant or another branch.
            path = (await visible_path(db, session=obj))[-_CHAT_MESSAGES:]
            newest_first = list(reversed(path))
        else:
            # No tree (a Live timeline, or a chat with no leaf yet): every
            # message is on screen, the newest last.
            newest_first = list(
                await db.scalars(
                    select(m.ChatMessage)
                    .where(
                        m.ChatMessage.tenant_id == obj.tenant_id,
                        m.ChatMessage.session_id == obj.id,
                    )
                    .order_by(m.ChatMessage.created_at.desc(), m.ChatMessage.id.desc())
                    .limit(_CHAT_MESSAGES)
                )
            )
        # Its owner is the only one who pins it (`authorize`).
        told = await told_to(db, newest_first, writer=obj.member_id, owner=obj.member_id)
        text = f"Chat '{_compact(obj.title or 'Chat', 80)}':"
        lines: list[str] = []
        budget = SUMMARY_CHARS - len(text)
        for msg in newest_first:
            content = told.answer(msg)
            if msg.id in told.hidden:
                content = "(not shown)"
            elif msg.id in told.restricted:
                # Any model may get the summary, as in `chat.context.manifest`.
                content = "(restricted)"
            # Of a colleague who wrote in it: their name, else it reads as the owner's words.
            other = told.by_others.get(msg.id)
            role = msg.role if other is None else f"{msg.role} ({_compact(other, 80)}, a colleague)"
            line = f" {role}: {_compact(content, _CHAT_MESSAGE_CHARS)}"
            if len(line) > budget:
                break
            lines.insert(0, line)
            budget -= len(line)
        return text + "".join(lines)

    def deep_link(self, obj: Any) -> str | None:
        return f"/oscar?session={obj.id}"

    async def search(self, db: AsyncSession, viewer: Viewer, query: str, limit: int) -> list[Any]:
        if not self.admits(viewer):
            return []
        rows = await db.execute(
            select(m.ChatSession)
            .where(
                m.ChatSession.tenant_id == viewer.member.tenant_id,
                m.ChatSession.member_id == viewer.member.id,
                m.ChatSession.temporary.is_(False),
                m.ChatSession.title.icontains(query, autoescape=True),
            )
            .order_by(m.ChatSession.last_message_at.desc().nulls_last())
            .limit(limit)
        )
        return list(rows.scalars())


# ----------------------------------------------------------------------- skill


class SkillResolver(_Summarized):
    """A skill in the tenant's library, as `GET /skills` shows it: the
    library is tenant-wide, so `skill:view` held tenant-wide is the whole
    rule. An archived (soft-deleted) skill is not offered and not resolved."""

    kind = "skill"

    def admits(self, viewer: Viewer) -> bool:
        return perm(SKILL, VIEW) in viewer.authority.tenant_wide

    async def load(self, db: AsyncSession, tenant_id: Any, ref_id: str) -> Any | None:
        return (
            await db.execute(
                select(m.Skill).where(
                    m.Skill.id == uuid.UUID(ref_id),
                    m.Skill.tenant_id == tenant_id,
                    m.Skill.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()

    async def authorize(self, db: AsyncSession, viewer: Viewer, obj: Any) -> bool:
        return bool(obj.tenant_id == viewer.member.tenant_id)

    def ref_id(self, obj: Any) -> str:
        return str(obj.id)

    def label(self, obj: Any) -> str:
        return str(obj.name)

    async def summary(self, db: AsyncSession, obj: Any) -> str:
        category = f" ({obj.category})" if obj.category else ""
        return _compact(f"Skill {obj.name}{category}. {obj.description or 'No description.'}")

    def deep_link(self, obj: Any) -> str | None:
        return "/skills"

    async def search(self, db: AsyncSession, viewer: Viewer, query: str, limit: int) -> list[Any]:
        if not self.admits(viewer):
            return []
        rows = await db.execute(
            select(m.Skill)
            .where(
                m.Skill.tenant_id == viewer.member.tenant_id,
                m.Skill.deleted_at.is_(None),
                m.Skill.name.icontains(query, autoescape=True),
            )
            .order_by(m.Skill.name)
            .limit(limit)
        )
        return list(rows.scalars())


# ------------------------------------------------------------------------ flow


class FlowResolver(_Summarized):
    """A published, not archived flow, as `GET /flows` lists it: its door
    (`require_flow_read`: `flow:view` tenant-wide or a seat anywhere), then
    `may_view_flow` by the flow's owning department -- a seat there, or
    `flow:view` held tenant-wide, which alone sees a flow with no owner. The
    summary names its stages, never a run's data."""

    kind = "flow"

    def admits(self, viewer: Viewer) -> bool:
        return may_view_flows_anywhere(viewer.authority, viewer.scope)

    async def load(self, db: AsyncSession, tenant_id: Any, ref_id: str) -> Any | None:
        return (
            await db.execute(
                select(m.Flow).where(
                    m.Flow.id == uuid.UUID(ref_id),
                    m.Flow.tenant_id == tenant_id,
                    m.Flow.archived_at.is_(None),
                    m.Flow.current_version_id.is_not(None),
                )
            )
        ).scalar_one_or_none()

    async def authorize(self, db: AsyncSession, viewer: Viewer, obj: Any) -> bool:
        if obj.tenant_id != viewer.member.tenant_id:
            return False
        return may_view_flow(viewer.authority, viewer.scope, await flow_department(db, obj))

    def ref_id(self, obj: Any) -> str:
        return str(obj.id)

    def label(self, obj: Any) -> str:
        return str(obj.name)

    async def summary(self, db: AsyncSession, obj: Any) -> str:
        version = await db.get(m.FlowVersion, obj.current_version_id)
        spec = version.spec if version is not None and isinstance(version.spec, dict) else {}
        raw = spec.get("stages")
        stages: list[Any] = raw if isinstance(raw, list) else []
        names = [
            str(st.get("id") or st.get("name"))
            for st in stages
            if isinstance(st, dict) and (st.get("id") or st.get("name"))
        ][:12]
        semver = f" v{version.semver}" if version is not None else ""
        stage_text = f" Stages: {', '.join(names)}." if names else ""
        return _compact(f"Flow {obj.name}{semver}.{stage_text}")

    def deep_link(self, obj: Any) -> str | None:
        return "/flows"

    async def search(self, db: AsyncSession, viewer: Viewer, query: str, limit: int) -> list[Any]:
        if not self.admits(viewer):
            return []
        stmt = select(m.Flow).where(
            m.Flow.tenant_id == viewer.member.tenant_id,
            m.Flow.archived_at.is_(None),
            m.Flow.current_version_id.is_not(None),
            m.Flow.name.icontains(query, autoescape=True),
        )
        departments = viewable_flow_departments(viewer.authority, viewer.scope)
        if departments is not None:
            # Narrowed in the statement, before the limit, so a flow the
            # viewer may not see never makes a page short.
            if not departments:
                return []
            stmt = stmt.join(m.FlowVersion, m.FlowVersion.id == m.Flow.current_version_id).where(
                m.FlowVersion.department_id.in_(departments)
            )
        rows = await db.execute(stmt.order_by(m.Flow.name).limit(limit))
        return list(rows.scalars())


for _resolver in (
    AgentResolver(),
    DepartmentResolver(),
    RunResolver(),
    ApprovalResolver(),
    ResponsibilityResolver(),
    ChatSessionResolver(),
    SkillResolver(),
    FlowResolver(),
):
    register(_resolver)
