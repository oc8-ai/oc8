"""The agent builder's proposals (Copilot Agent Builder §3.2-§3.5).

One kind of `CopilotProposal` (`kind="agent_builder"`), not a parallel store:
created by the Copilot's `propose_agent` tool in a member's chat, shown as a
card, applied by the member or -- through an approval -- by somebody who may
create agents in that department. One open proposal per chat; a new one
supersedes the draft. Apply is one savepoint: every step lands, or none does
and the proposal names the step that refused.

A proposal may also be board-only (`builder_ops.is_board_only`): one
`board.create` for an existing agent, or one `board.update`. It acts in the
department its producing agent or board lives in (`target_department`) and is
applied by whoever may edit that agent there (`may_apply`), or approved like an
agent proposal.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any, Final, Literal

from sqlalchemy import Text, cast, func, literal, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire import create_hire_request
from oc8.agents.publish_hooks import PublishHookFailed
from oc8.agents.repo import visible_agent
from oc8.agents.versioning import NoChangesToPublish, publish_version
from oc8.approvals import expire_approval
from oc8.audit import append_event
from oc8.auth import Principal
from oc8.authz import pdp
from oc8.authz.authority import Authority, granted_for_member
from oc8.authz.permissions import DEPARTMENT, MANAGE, perm
from oc8.authz.scope import (
    DecisionActor,
    DepartmentScope,
    HumanActor,
    may_create_agent,
    may_create_department,
)
from oc8.boards.lifecycle import lock_live_board
from oc8.boards.spec import BoardSpecInvalid, parse_board_spec, uses_artifact
from oc8.channels.replies import class_of_run
from oc8.chat.model_choice import chat_enabled_model_ids
from oc8.connections.usable import department_systems
from oc8.copilot.builder_ops import (
    BuilderInvalid,
    BuilderStep,
    builder_operation_data,
    is_board_only,
    parse_builder_operations,
    resolve_step,
)
from oc8.copilot.capabilities import (
    AgentCreate,
    AgentGuardrailsSet,
    AgentModelSwitch,
    AgentNarrowingSet,
    AgentSkillAssign,
    BoardCreate,
    BoardUpdate,
    DepartmentCreate,
    InvalidOperation,
    MissionSet,
    Operation,
    TriggerCreate,
    add_new_agent_rules,
    apply_operation,
    new_department_frame,
    operation_label,
    start_new_agent_rules,
    target_revision,
)
from oc8.copilot.guardrail_rules import (
    OWN_ACTIONS_KEY,
    STATUSES_KEY,
    BatchRefused,
    RuleBatch,
    RuleInput,
    RulesInput,
    catalog_for,
    mark_overridden,
    prepare_batches,
    with_selbststaendig_rules,
)
from oc8.copilot.models import CopilotOperation, CopilotProposal
from oc8.copilot.privacy import agent_of_chat
from oc8.copilot.redaction import carries_secret_value, leaf_texts
from oc8.departments.repo import visible_department
from oc8.edition.tools import tenant_has_capability
from oc8.guardrails.catalog import internal_domains
from oc8.guardrails.model import OwnAction, is_text_only
from oc8.guardrails.validate import RuleRefused
from oc8.licensing.capabilities import ENTERPRISE_CANVAS
from oc8.runtime.fencing import one_line

logger = logging.getLogger(__name__)

BUILDER_KIND: Final = "agent_builder"
#: A whole solution (`copilot.solutions`): defined here so both kinds can
#: supersede each other's open draft without an import cycle.
SOLUTION_KIND: Final = "solution"
#: The kinds that hold the chat's one open card: a new builder proposal or
#: solution replaces the chat's open draft of either kind.
CARD_KINDS: Final = (BUILDER_KIND, SOLUTION_KIND)
#: The approval an employee's builder proposal becomes (spec §3.4).
AGENT_BUILDER_ACTION: Final = "copilot.agent_builder"
OPEN_STATUSES: Final = ("draft", "awaiting_approval")
PROPOSAL_LIFETIME: Final = dt.timedelta(days=7)


def may_create_in(authority: Authority, scope: DepartmentScope, steps: list[BuilderStep]) -> bool:
    """Whether the member may create the proposal's agent where it goes: in an
    existing department, `may_create_agent` there; in a new one, the right to
    create departments and agents outside any seat (nobody has a seat in a
    department that does not exist yet)."""
    department_id = target_department_id(steps)
    if department_id is None:
        return may_create_department(authority) and may_create_agent(authority, scope, None)
    return may_create_agent(authority, scope, department_id)


def expire_if_due(proposal: CopilotProposal, *, now: dt.datetime) -> bool:
    """Expire an open proposal past its time. Lazy, on every read and write --
    there is no sweeper, and none is needed: an expired card only has to say so
    the next time anybody looks."""
    if (
        proposal.status in OPEN_STATUSES
        and proposal.expires_at is not None
        and proposal.expires_at <= now
    ):
        proposal.status = "expired"
        return True
    return False


async def load_steps(db: AsyncSession, proposal: CopilotProposal) -> list[BuilderStep]:
    """The stored steps, in order, validated again exactly as when they were
    proposed: a stored row is never trusted to still be a builder proposal (two
    creates, a reordered list, a raw `agentId` all refuse here)."""
    rows = (
        (
            await db.execute(
                select(CopilotOperation)
                .where(CopilotOperation.proposal_id == proposal.id)
                .order_by(CopilotOperation.ordinal)
            )
        )
        .scalars()
        .all()
    )
    return parse_builder_operations([dict(r.configuration) for r in rows])


async def lock_builder_proposal(db: AsyncSession, proposal_id: uuid.UUID) -> CopilotProposal | None:
    """The proposal row, locked and freshly read: a second click waits here
    and then sees the first one's outcome rather than a stale identity-map copy."""
    return (
        await db.execute(
            select(CopilotProposal)
            .where(CopilotProposal.id == proposal_id, CopilotProposal.kind == BUILDER_KIND)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _lock_if_free(db: AsyncSession, proposal_id: uuid.UUID) -> CopilotProposal | None:
    """The proposal row locked and freshly read -- or None at once if somebody
    else holds it. For the run side only (see `create_builder_proposal`)."""
    return (
        await db.execute(
            select(CopilotProposal)
            .where(CopilotProposal.id == proposal_id, CopilotProposal.kind == BUILDER_KIND)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _pending_request_if_free(
    db: AsyncSession, proposal: CopilotProposal
) -> m.ApprovalRequest | None:
    """The pending approval `proposal` waits on, locked -- None when there is
    none. Raises `superseded_concurrently` when somebody holds it (a decision is
    under way): like `_lock_if_free`, never a wait."""
    try:
        approval_id = uuid.UUID(str((proposal.result or {}).get("approvalId")))
    except ValueError:
        return None
    in_tenant = (
        m.ApprovalRequest.id == approval_id,
        m.ApprovalRequest.tenant_id == proposal.tenant_id,
    )
    approval = (
        await db.execute(
            select(m.ApprovalRequest)
            .where(*in_tenant)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if approval is None:
        if await db.scalar(select(m.ApprovalRequest.id).where(*in_tenant)) is not None:
            raise BuilderInvalid("superseded_concurrently")
        return None
    return approval if approval.status == "pending" else None


async def _live_department(db: AsyncSession, department_id: uuid.UUID) -> m.Department | None:
    dept = await db.get(m.Department, department_id)
    return dept if dept is not None and dept.deleted_at is None else None


async def usable_systems(
    db: AsyncSession, *, tenant_id: uuid.UUID, department: m.Department
) -> frozenset[str]:
    """What a builder proposal may select (Ruling A12): the systems a new
    agent in `department` can actually use -- the shared rule in
    `connections.usable`, the one the runtime applies. A revoked connection
    or a removed organisation login drops out."""
    return frozenset(
        s.key
        for s in await department_systems(db, tenant_id=tenant_id, department=department)
        if s.usable
    )


def _rule_texts(rules: list[RuleInput]) -> list[str]:
    return [text for rule in rules for text in leaf_texts(rule.model_dump(mode="json"))]


def operation_texts(operation: Operation) -> list[str]:
    """Free text a step stores as configuration -- what the secret gate reads."""
    if isinstance(operation, AgentCreate):
        rules = operation.guardrails.rules if operation.guardrails is not None else []
        return [operation.name, operation.roleTitle, operation.mission, *_rule_texts(rules)]
    if isinstance(operation, DepartmentCreate):
        return [operation.name, operation.goal]
    if isinstance(operation, MissionSet):
        return [operation.mission]
    if isinstance(operation, TriggerCreate):
        return [
            text
            for text in (
                operation.taskText,
                operation.eventSource,
                operation.eventType,
                *leaf_texts(operation.eventConfig or {}),
                operation.precondition,
            )
            if text is not None
        ]
    if isinstance(operation, AgentGuardrailsSet):
        return _rule_texts(operation.upsert)
    if isinstance(operation, AgentNarrowingSet):
        return list(leaf_texts(operation.narrowing))
    if isinstance(operation, BoardCreate | BoardUpdate):
        # Labels, titles and an artifact block's ref are free text in the spec.
        return [
            text
            for text in (operation.title, operation.description, *leaf_texts(operation.spec))
            if text is not None
        ]
    return []


#: All a proposed step says of a system: that the agent gets it. Which login it uses, a
#: person chooses in the agent's settings, never a model.
_SYSTEM_ENTRY: Final = frozenset({"enabled", "read", "modify"})


def is_system_entry(entry: object, *, may_be_off: bool = False) -> bool:
    """Whether a proposed system entry says that the agent has the system, and no more: what
    it may do there is its rules, and a person chooses the login. With `may_be_off`, for an
    agent that exists, also that it has it no longer."""
    if not isinstance(entry, dict) or not entry.keys() <= _SYSTEM_ENTRY:
        return False
    if may_be_off and entry.get("enabled") is False:
        return all(isinstance(value, bool) for value in entry.values())
    return entry.get("enabled") is True and all(value is True for value in entry.values())


def _rule_is_shown(rule: RuleInput) -> bool:
    """A rule still in the person's words is shown with those and its system, one that is read
    in oc8's words, which name one place for each condition, and the kind beside an action
    (`instant.understood_as`)."""
    unread = is_text_only(rule.rule(accepted=False))
    if unread and (rule.scope.except_tools or (rule.scope.tool and rule.scope.kind)):
        return False
    return all(
        not (where.source == "arg" and where.key is not None)
        and not (where.source == "capa" and where.path is not None)
        for where in (condition.field for condition in rule.conditions)
    )


def is_shown(operation: Operation) -> bool:
    """Whether the card has a place for all the step carries. What it has none for would reach
    the agent, or who decides, without anybody having been told of it."""
    if isinstance(operation, AgentNarrowingSet):
        tools = operation.narrowing.get("tools", {})
        return isinstance(tools, dict) and all(map(is_system_entry, tools.values()))
    if isinstance(operation, TriggerCreate):
        if operation.kind == "cron":
            others = (operation.eventSource, operation.eventType, operation.eventConfig)
        else:
            others = (operation.cronExpression, operation.timezone, None)
        return not any(others)
    return all(map(_rule_is_shown, _step_rules(operation)))


def check_shown(steps: list[BuilderStep]) -> None:
    for index, step in enumerate(steps):
        if not is_shown(step.operation):
            raise BuilderInvalid("not_shown", index)


def _create_index(steps: list[BuilderStep]) -> int:
    """`agent.create` is first, or second after the new department's step."""
    return 1 if steps and isinstance(steps[0].operation, DepartmentCreate) else 0


def create_step(steps: list[BuilderStep]) -> AgentCreate:
    index = _create_index(steps)
    create = steps[index].operation if len(steps) > index else None
    if not isinstance(create, AgentCreate):
        raise BuilderInvalid("missing_create")
    return create


def new_department(steps: list[BuilderStep]) -> DepartmentCreate | None:
    """The department the proposal creates for its agent, if it does."""
    first = steps[0].operation if steps else None
    return first if isinstance(first, DepartmentCreate) else None


def target_department_id(steps: list[BuilderStep]) -> uuid.UUID | None:
    """The existing department the agent goes into; None for a new one. None
    is also what `DepartmentScope` answers for "no department": only a
    tenant-wide right reaches it, which is exactly who may act on a
    department that does not exist yet."""
    if new_department(steps) is not None:
        return None
    return create_step(steps).departmentId


#: Whether the caller may see a live board's own content, asked with the
#: board's department: `may_view` there, or `agent:view` tenant-wide (§6.8.2).
SeesBoard = Callable[[uuid.UUID], bool]


async def _live_agent(db: AsyncSession, agent_id: uuid.UUID) -> m.Agent | None:
    agent = await db.get(m.Agent, agent_id, populate_existing=True)
    return agent if agent is not None and agent.deleted_at is None else None


async def _live_board(db: AsyncSession, board_id: uuid.UUID) -> m.DataBoard | None:
    """A board neither archived nor removed, freshly read."""
    board: m.DataBoard | None = await db.scalar(
        select(m.DataBoard)
        .where(
            m.DataBoard.id == board_id,
            m.DataBoard.deleted_at.is_(None),
            m.DataBoard.removed_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    return board


def board_step(steps: list[BuilderStep]) -> BoardCreate | BoardUpdate | None:
    """The proposal's first board operation, if it has one."""
    for step in steps:
        if isinstance(step.operation, BoardCreate | BoardUpdate):
            return step.operation
    return None


async def target_department(
    db: AsyncSession, steps: list[BuilderStep], *, lock: bool = False
) -> uuid.UUID | None:
    """Where the proposal acts, read live. A board-only `board.create` acts in
    its producing agent's department (a board's department is always its
    agent's, §6.8.5), a board-only `board.update` in the board's; anything else
    where its agent goes (`target_department_id`).

    `lock` is the apply path's: the board row `FOR UPDATE` (`lock_live_board`,
    the lock `board_write` and the delete route take, the board before anything
    else), so the department decided on is the one the change lands in."""
    if not is_board_only(steps):
        return target_department_id(steps)
    operation = steps[0].operation
    if isinstance(operation, BoardCreate):
        agent = await _live_agent(db, operation.agentId)
        if agent is None:
            raise BuilderInvalid("agent_unknown", 0)
        return agent.department_id
    if not isinstance(operation, BoardUpdate):  # pragma: no cover - is_board_only
        raise BuilderInvalid("invalid", 0)
    board = (
        await lock_live_board(db, operation.boardId)
        if lock
        else await _live_board(db, operation.boardId)
    )
    if board is None or board.deleted_at is not None:
        raise BuilderInvalid("board_unknown", 0)
    return board.department_id


async def may_apply(
    db: AsyncSession, authority: Authority, scope: DepartmentScope, steps: list[BuilderStep]
) -> bool:
    """Whether the member may apply the proposal themself. A board-only one
    needs the right to edit its producing agent there (§6.6): the agent-write
    rule in the agent's department for a new board, in the board's for a
    change. Raises `BuilderInvalid` when that agent or board is gone."""
    if is_board_only(steps):
        return may_create_agent(authority, scope, await target_department(db, steps))
    return may_create_in(authority, scope, steps)


async def _seen_board(
    db: AsyncSession, operation: BoardCreate | BoardUpdate, sees: SeesBoard | None
) -> m.DataBoard | None:
    """The live board a change names, only when the caller may see it: a card
    outlives the seat it was proposed under, and must not keep showing the
    board's current content to somebody who lost it. `sees=None` is for
    callers that checked reach already (`_check_board_reach`)."""
    if not isinstance(operation, BoardUpdate):
        return None
    board = await _live_board(db, operation.boardId)
    if board is None or (sees is not None and not sees(board.department_id)):
        return None
    return board


async def board_title(
    db: AsyncSession, steps: list[BuilderStep], *, sees: SeesBoard | None = None
) -> str:
    """The title a board proposal shows: the step's, or for a change that
    keeps it, the live board's (`_seen_board`). Empty when there is none."""
    operation = board_step(steps)
    if operation is None:
        return ""
    if operation.title is not None:
        return operation.title
    board = await _seen_board(db, operation, sees)
    return board.title if board is not None else ""


async def board_spec(
    db: AsyncSession, steps: list[BuilderStep], *, sees: SeesBoard | None = None
) -> dict[str, Any] | None:
    """The spec a board proposal shows: the step's, or for a change that keeps
    it, the live board's (`_seen_board`)."""
    operation = board_step(steps)
    if operation is None:
        return None
    if operation.spec is not None:
        return operation.spec
    board = await _seen_board(db, operation, sees)
    return board.spec if board is not None else None


async def _check_board_reach(
    db: AsyncSession, *, scope: DepartmentScope, tenant_wide: bool, steps: list[BuilderStep]
) -> None:
    """Only boards and agents the member may see (§6.8.2). A `board.update` in
    ANY proposal -- an agent proposal may hand an existing board to its new
    agent -- names a board in a department the member may view; a board-only
    `board.create`, and a board-only update's new producer, an agent they may
    see. Anything else reads as unknown, never as "exists elsewhere"."""
    board_only = is_board_only(steps)
    for index, step in enumerate(steps):
        operation = step.operation
        if isinstance(operation, BoardUpdate):
            board = await _live_board(db, operation.boardId)
            if board is None or not (tenant_wide or scope.may_view(board.department_id)):
                raise BuilderInvalid("board_unknown", index)
        if not board_only:
            continue
        agent_id = operation.agentId if isinstance(operation, BoardCreate | BoardUpdate) else None
        if agent_id is not None and (
            await visible_agent(db, scope=scope, tenant_wide=tenant_wide, agent_id=agent_id) is None
        ):
            raise BuilderInvalid("agent_unknown", index)


async def check_board_specs(
    tenant_id: uuid.UUID, steps: list[BuilderStep], *, board_only: bool
) -> None:
    """No credential in a board-only proposal's text (an agent proposal's
    `check_selections` reads the same), and an artifact block only for a tenant
    entitled to it (§6.7)."""
    canvas: bool | None = None
    for index, step in enumerate(steps):
        operation = step.operation
        if not isinstance(operation, BoardCreate | BoardUpdate):
            continue
        if board_only and any(carries_secret_value(text) for text in operation_texts(operation)):
            raise BuilderInvalid("secret_value", index)
        if operation.spec is None:
            continue
        try:
            artifact = uses_artifact(parse_board_spec(operation.spec))
        except BoardSpecInvalid:
            raise BuilderInvalid("board_spec_invalid", index) from None
        if artifact:
            if canvas is None:
                canvas = await tenant_has_capability(tenant_id, ENTERPRISE_CANVAS)
            if not canvas:
                raise BuilderInvalid("artifact_not_available", index)


def planned_department(tenant_id: uuid.UUID, operation: DepartmentCreate) -> m.Department:
    """The new department as the checks see it before it exists: its name and
    the frame it will get. Never added to the session."""
    return m.Department(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name=operation.name,
        goal=operation.goal,
        frame=new_department_frame(),
    )


async def check_new_department_name(
    db: AsyncSession, *, tenant_id: uuid.UUID, operation: DepartmentCreate
) -> None:
    """A department of that name exists: the agent belongs there."""
    taken = await db.scalar(
        select(func.count())
        .select_from(m.Department)
        .where(
            m.Department.tenant_id == tenant_id,
            m.Department.deleted_at.is_(None),
            func.lower(m.Department.name) == func.lower(operation.name.strip()),
        )
    )
    if taken:
        raise BuilderInvalid("department_exists", 0)


def _narrowed_systems(operation: AgentNarrowingSet) -> list[str] | None:
    """The connection names a narrowing names, or None when it is malformed."""
    tools = operation.narrowing.get("tools", {})
    return list(tools) if isinstance(tools, dict) else None


async def check_selections(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    department: m.Department,
    steps: list[BuilderStep],
) -> None:
    """Only what the member may use (spec §3.5): chat-enabled models (U1),
    current skill versions, usable systems (A12), no credential value in stored
    text (A20), nothing its card does not show (`is_shown`), and a name nobody
    else has. Run when the proposal is made and again when it is applied -- the
    world may have moved."""
    create = create_step(steps)
    for index, step in enumerate(steps):
        if any(carries_secret_value(text) for text in operation_texts(step.operation)):
            raise BuilderInvalid("secret_value", index)
    check_shown(steps)
    taken = await db.scalar(
        select(func.count())
        .select_from(m.Agent)
        .where(
            m.Agent.tenant_id == tenant_id,
            m.Agent.deleted_at.is_(None),
            func.lower(m.Agent.name) == func.lower(create.name.strip()),
        )
    )
    if taken:
        raise BuilderInvalid("name_taken", 0)
    models = await chat_enabled_model_ids(db, tenant_id=tenant_id)
    current_skills = set(
        (
            await db.execute(
                select(m.Skill.current_version_id).where(
                    m.Skill.tenant_id == tenant_id,
                    m.Skill.deleted_at.is_(None),
                    m.Skill.current_version_id.is_not(None),
                )
            )
        ).scalars()
    )
    systems = await usable_systems(db, tenant_id=tenant_id, department=department)
    for index, step in enumerate(steps):
        op = step.operation
        if isinstance(op, AgentModelSwitch) and op.modelConfigId not in models:
            raise BuilderInvalid("model_not_allowed", index)
        if isinstance(op, AgentSkillAssign) and op.skillVersionId not in current_skills:
            raise BuilderInvalid("skill_not_allowed", index)
        if any(
            rule.scope.connection is not None and rule.scope.connection not in systems
            for rule in _step_rules(op)
        ):
            raise BuilderInvalid("connection_not_allowed", index)
        if isinstance(op, AgentNarrowingSet):
            named = _narrowed_systems(op)
            if named is None or any(name not in systems for name in named):
                raise BuilderInvalid("connection_not_allowed", index)
    await _check_skill_systems(db, department=department, steps=steps)


def _step_rules(operation: Operation) -> list[RuleInput]:
    """The rules a step proposes: `agent.create`'s own, or a change's."""
    if isinstance(operation, AgentCreate) and operation.guardrails is not None:
        return list(operation.guardrails.rules)
    if isinstance(operation, AgentGuardrailsSet):
        return list(operation.upsert)
    return []


def _step_own_actions(operation: Operation) -> list[OwnAction]:
    """The own actions a step proposes: `agent.create`'s, or a change's."""
    if isinstance(operation, AgentCreate) and operation.guardrails is not None:
        return list(operation.guardrails.own_actions)
    if isinstance(operation, AgentGuardrailsSet):
        return list(operation.own_actions)
    return []


def _step_basic(operation: Operation) -> str | None:
    """The basic setting a step proposes, if any."""
    if isinstance(operation, AgentCreate) and operation.guardrails is not None:
        return operation.guardrails.basic
    if isinstance(operation, AgentGuardrailsSet):
        return operation.basic
    return None


def _with_rules(step: BuilderStep, rules: list[RuleInput]) -> BuilderStep:
    operation = step.operation
    if isinstance(operation, AgentCreate) and operation.guardrails is not None:
        guardrails = operation.guardrails.model_copy(update={"rules": rules})
        return replace(step, operation=operation.model_copy(update={"guardrails": guardrails}))
    if isinstance(operation, AgentGuardrailsSet):
        return replace(step, operation=operation.model_copy(update={"upsert": rules}))
    return step


async def read_rules(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    department: m.Department,
    steps: list[BuilderStep],
) -> tuple[list[BuilderStep], dict[str, dict[str, Any]]]:
    """The proposal's rules as the card shows them, and the proposal result
    that records each rule's status (`STATUSES_KEY`) and each own action's
    check (`OWN_ACTIONS_KEY`) (`guardrail_rules.prepare_batches`): free
    text read by the parser, else the interpreter, against the actions the
    new agent will have -- its department's frame with the proposal's own
    narrowing. A rule id is used once in a proposal."""
    narrowing: dict[str, Any] = {}
    for index, step in enumerate(steps):
        if isinstance(step.operation, AgentNarrowingSet):
            narrowing = step.operation.narrowing
        if isinstance(step.operation, AgentGuardrailsSet) and step.operation.remove:
            # The new agent has no rule of the Copilot's yet: whatever a
            # removal names is its department's, never the Copilot's to drop.
            raise BuilderInvalid("rule_not_copilots", index)
    selbst = [i for i, step in enumerate(steps) if _step_basic(step.operation) == "selbststaendig"]
    if not selbst and not any(
        _step_rules(step.operation) or _step_own_actions(step.operation) for step in steps
    ):
        return steps, {}
    catalog = await catalog_for(
        db, tenant_id=tenant_id, frame=dict(department.frame or {}), narrowing=narrowing
    )
    # "Selbstständig" with what the new agent's connections propose for it.
    steps = list(steps)
    for index in selbst:
        taken = [rule for step in steps for rule in _step_rules(step.operation)]
        try:
            rules = with_selbststaendig_rules(
                "selbststaendig", _step_rules(steps[index].operation), catalog, held=taken
            )
        except RuleRefused as exc:
            raise BuilderInvalid(exc.code, index) from exc
        steps[index] = _with_rules(steps[index], rules)
    internal = await internal_domains(db, tenant_id=tenant_id)
    # Every step's rules under ONE interpreter budget for the whole proposal.
    at = [
        i
        for i, step in enumerate(steps)
        if _step_rules(step.operation) or _step_own_actions(step.operation)
    ]
    seen: set[str] = set()
    for index in at:
        ids = {rule.id for rule in _step_rules(steps[index].operation)}
        if seen & ids:
            raise BuilderInvalid("invalid", index)
        seen |= ids
    try:
        prepared = await prepare_batches(
            [
                RuleBatch(
                    _step_rules(steps[i].operation),
                    catalog,
                    own_actions=_step_own_actions(steps[i].operation),
                )
                for i in at
            ],
            tenant_id=tenant_id,
            internal=internal,
        )
    except BatchRefused as exc:
        raise BuilderInvalid(exc.code, at[exc.batch]) from exc
    out = list(steps)
    statuses: dict[str, dict[str, Any]] = {}
    own_statuses: dict[str, dict[str, Any]] = {}
    for index, done in zip(at, prepared, strict=True):
        statuses.update(done.statuses)
        own_statuses.update(done.own_actions)
        out[index] = _with_rules(steps[index], done.rules)
    mark_overridden(
        [rule for step in out for rule in _step_rules(step.operation)], statuses, catalog
    )
    result: dict[str, dict[str, Any]] = {}
    if statuses:
        result[STATUSES_KEY] = statuses
    if own_statuses:
        result[OWN_ACTIONS_KEY] = own_statuses
    return out, result


async def _check_skill_systems(
    db: AsyncSession, *, department: m.Department, steps: list[BuilderStep]
) -> None:
    """Every skill's required systems are ones the new agent will have -- the
    department's frame with the proposal's own narrowing, the very check
    `apply_operation` makes when it assigns the skill. Refused here, while the
    Copilot can still add the system, instead of failing on "Create"."""
    narrowing: dict[str, Any] = {}
    for step in steps:
        if isinstance(step.operation, AgentNarrowingSet):
            narrowing = step.operation.narrowing
    for index, step in enumerate(steps):
        op = step.operation
        if not isinstance(op, AgentSkillAssign):
            continue
        version = await db.get(m.SkillVersion, op.skillVersionId)
        requires = (version.definition or {}).get("requires") if version is not None else None
        tools = requires.get("tools") if isinstance(requires, dict) else None
        if tools and pdp.missing_skill_requirements(
            department.frame or {}, narrowing, {"tools": tools}
        ):
            raise BuilderInvalid("skill_needs_system", index)


async def settle_waiting_requests(
    db: AsyncSession, *, tenant_id: uuid.UUID, session_id: uuid.UUID, now: dt.datetime
) -> list[CopilotProposal]:
    """The chat's builder request awaiting approval blocks a new card of
    either kind: refused `awaiting_approval` while it is open, the person
    waits for the decision. One that is due is expired here (with its
    approval) and returned, for the caller to announce once it commits.

    A request awaiting approval is only READ unless it is due: the funnel
    owns it while it is open, and neither it nor its approval is waited on."""
    waiting = (
        (
            await db.execute(
                select(CopilotProposal).where(
                    CopilotProposal.tenant_id == tenant_id,
                    CopilotProposal.kind == BUILDER_KIND,
                    CopilotProposal.session_id == session_id,
                    CopilotProposal.status == "awaiting_approval",
                )
            )
        )
        .scalars()
        .all()
    )
    expired_requests: list[CopilotProposal] = []
    for row in waiting:
        if row.expires_at is None or row.expires_at > now:
            raise BuilderInvalid("awaiting_approval")
        # The funnel's order: the approval, then the proposal -- neither waited on.
        approval = await _pending_request_if_free(db, row)
        locked = await _lock_if_free(db, row.id)
        if locked is None:
            raise BuilderInvalid("superseded_concurrently")
        if expire_if_due(locked, now=now):
            if approval is not None:
                # Its request closes with it: the queue must not keep offering a
                # decision that can only ever be refused.
                await expire_approval(db, approval)
            expired_requests.append(locked)
        elif locked.status == "awaiting_approval":
            raise BuilderInvalid("awaiting_approval")
    return expired_requests


async def create_builder_proposal(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member: m.OrgMember,
    scope: DepartmentScope,
    tenant_wide: bool,
    session_id: uuid.UUID,
    operations: object,
    now: dt.datetime,
    may_create_departments: bool = False,
    boards_tenant_wide: bool | None = None,
    run_id: uuid.UUID | None = None,
) -> CopilotProposal:
    """Validate and store one builder proposal for `member`'s chat, superseding
    the chat's open draft (a builder proposal or a solution). A proposal
    already waiting for approval is not replaced: the member waits for the
    decision (or it expires).

    A proposal for a new department only from a member who may create
    departments (`may_create_departments`, the caller's `may_create_department`).

    `boards_tenant_wide` is the boards' own reach (§6.8.2): `agent:view`
    tenant-wide, `tenant_wide_read(authority, perm(AGENT, VIEW))`, not the
    departments' `department:view`. None takes `tenant_wide` (test helpers
    whose member holds both or neither)."""
    steps = parse_builder_operations(operations)
    board_only = is_board_only(steps)
    if not board_only:
        create = create_step(steps)
        planned = new_department(steps)
        if planned is not None:
            if not may_create_departments:
                raise BuilderInvalid("department_create_not_allowed", 0)
            await check_new_department_name(db, tenant_id=tenant_id, operation=planned)
            department = planned_department(tenant_id, planned)
        else:
            # Through the scoped repository, like builder_options lists them (A24):
            # a department outside the member's reach reads as unknown.
            visible = await visible_department(
                db, scope=scope, tenant_wide=tenant_wide, department_id=create.departmentId
            )
            if visible is None or not scope.may_view(visible.id):
                raise BuilderInvalid("department_unknown", 0)
            department = visible
        await check_selections(db, tenant_id=tenant_id, department=department, steps=steps)
        steps, rule_result = await read_rules(
            db, tenant_id=tenant_id, department=department, steps=steps
        )
    else:
        rule_result = {}
    await _check_board_reach(
        db,
        scope=scope,
        tenant_wide=tenant_wide if boards_tenant_wide is None else boards_tenant_wide,
        steps=steps,
    )
    await check_board_specs(tenant_id, steps, board_only=board_only)
    # Lock order (one way: the tenant audit lock first, then the rest). This
    # runs inside the Copilot's run, which already holds the tenant audit lock
    # from its `tool.call:propose_agent` event; the card's routes and the
    # approvals funnel lock a builder row FIRST and append audit after. So this
    # side never WAITS on a builder row: a row somebody else holds is a
    # concurrent change in this chat, answered `superseded_concurrently` (the
    # tool tells the model to retry). Waiting would close the cycle -- AB/BA,
    # "Anpassen" and "Anlegen" at once. Holds as well if audit locks at commit.
    expired_requests = await settle_waiting_requests(
        db, tenant_id=tenant_id, session_id=session_id, now=now
    )
    # The chat's open draft of either card kind: a builder proposal replaces
    # an open solution too, so only the latest card stays open.
    open_drafts = (
        CopilotProposal.tenant_id == tenant_id,
        CopilotProposal.kind.in_(CARD_KINDS),
        CopilotProposal.session_id == session_id,
        CopilotProposal.status == "draft",
    )
    drafts = (
        (
            await db.execute(
                select(CopilotProposal)
                .where(*open_drafts)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    # SKIP LOCKED leaves out a draft somebody holds ("Anlegen", "Zur Freigabe
    # senden" mid-flight): one still visible but not locked here is theirs.
    open_ids = (await db.execute(select(CopilotProposal.id).where(*open_drafts))).scalars()
    if set(open_ids) - {row.id for row in drafts}:
        raise BuilderInvalid("superseded_concurrently")
    superseded: list[str] = []
    superseded_rows: list[CopilotProposal] = []
    for row in drafts:
        if expire_if_due(row, now=now):
            continue
        row.status = "superseded"
        row.revision += 1
        superseded.append(str(row.id))
        superseded_rows.append(row)
    await db.flush()
    proposal = CopilotProposal(
        tenant_id=tenant_id,
        created_by=member.subject,
        kind=BUILDER_KIND,
        session_id=session_id,
        run_id=run_id,
        expires_at=now + PROPOSAL_LIFETIME,
        status="draft",
        # Each rule's ⏳ / ✅ / ⚠️ and its "Verstanden als …", and each own
        # action's check, for the card.
        result=dict(rule_result),
    )
    try:
        # The open-builder unique index is the last word: a concurrent propose
        # in the same chat that this one's FOR UPDATE could not see yet loses.
        async with db.begin_nested():
            db.add(proposal)
            await db.flush()
    except IntegrityError:
        raise BuilderInvalid("superseded_concurrently") from None
    for ordinal, step in enumerate(steps):
        db.add(
            CopilotOperation(
                tenant_id=tenant_id,
                proposal_id=proposal.id,
                ordinal=ordinal,
                operation_type=operation_label(step.operation.type),
                configuration=builder_operation_data(step),
                target_revision=await _board_base(db, step.operation),
            )
        )
    await db.flush()
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type="agent",
        actor_id=await agent_of_chat(db, session_id),
        category="copilot",
        action="proposal.created",
        resource={
            "proposal_id": str(proposal.id),
            "kind": BUILDER_KIND,
            "operation_count": len(steps),
            "superseded": superseded,
            "member_id": str(member.id),
            "chat_session_id": str(session_id),
            **({"run_id": str(run_id)} if run_id is not None else {}),
        },
        originating_operator=member.subject,
    )
    # The replaced and the expired cards collapse live, once this commits.
    for row in [*superseded_rows, *expired_requests]:
        await announce_card(db, row)
    return proposal


async def _board_base(db: AsyncSession, operation: Operation) -> str | None:
    """The board's `spec_version` a `board.update` is proposed against (its
    base), kept as the step's `target_revision`; None for any other step, and
    for a board gone since `_check_board_reach` (apply then says `board_unknown`)."""
    if not isinstance(operation, BoardUpdate):
        return None
    try:
        return await target_revision(db, operation)
    except InvalidOperation:
        return None


async def _board_bases(db: AsyncSession, proposal: CopilotProposal) -> dict[int, str | None]:
    """Each stored step's base, by its index (`_board_base`)."""
    rows = await db.execute(
        select(CopilotOperation.ordinal, CopilotOperation.target_revision).where(
            CopilotOperation.proposal_id == proposal.id
        )
    )
    return {ordinal: revision for ordinal, revision in rows.tuples()}


async def _check_board_base(db: AsyncSession, operation: Operation, base: str | None) -> None:
    """A `board.update` lands only on the version it was proposed against.

    The board row is locked first (`target_revision(lock_for_apply=True)`, the
    lock `board_write` and the delete route take) and held to commit, so no
    change lands between this check and the update. A change made since --
    another proposal's update, a restore -- refuses (`board_changed`): the
    person proposes again from the current version instead of silently
    dropping what that change added. A step stored without a base is refused
    the same way."""
    if not isinstance(operation, BoardUpdate):
        return
    try:
        current = await target_revision(db, operation, lock_for_apply=True)
    except InvalidOperation:
        raise InvalidOperation("board_unknown") from None
    if base is None or current != base:
        raise InvalidOperation("board_changed")


async def _remember(
    db: AsyncSession,
    proposal: CopilotProposal,
    refused: BuilderInvalid,
    reason: str | None = None,
) -> BuilderInvalid:
    """Keep the refusal on the proposal, for the card (codes only): the
    refusal, the step to blame and, for a failed step, why (an
    `InvalidOperation.reason` code) when the step said."""
    kept = {k: v for k, v in (proposal.result or {}).items() if k not in _REFUSAL_KEYS}
    proposal.result = {**kept, "refusal": refused.code, "failedStep": refused.step}
    if reason is not None:
        proposal.result["failedReason"] = reason
    await db.flush()
    return refused


#: What `_remember` writes; cleared on the next refusal and on success.
_REFUSAL_KEYS: Final = ("refusal", "failedStep", "failedReason")
#: A step skipped on apply: a trigger on a polled event of a new agent that has
#: no fixed login for the event's tools yet (`InvalidOperation.reason`).
TRIGGER_NEEDS_LOGIN: Final = "trigger_needs_login"


def _apply_order(steps: list[BuilderStep]) -> list[tuple[int, BuilderStep]]:
    """The steps in the order apply runs them, each with its stored index:
    `agent.create`, then the agent's tool access, then everything else as
    proposed, then its triggers. A skill's requirements are checked against
    the agent's effective tools when it is assigned
    (`pdp.missing_skill_requirements`), and a system the department frame
    does not list is only reachable through the narrowing -- so the narrowing
    must exist before the skill that needs it, whatever order the proposal
    names them in. Triggers come last because the agent is published before
    them (`apply_builder_proposal`): a trigger records what its creator saw of
    the PUBLISHED agent (`connections.access.trigger_fingerprint`)."""
    indexed = list(enumerate(steps))
    first = [(i, s) for i, s in indexed if isinstance(s.operation, DepartmentCreate)]
    first += [(i, s) for i, s in indexed if isinstance(s.operation, AgentCreate)]
    access = [(i, s) for i, s in indexed if isinstance(s.operation, AgentNarrowingSet)]
    triggers = [(i, s) for i, s in indexed if isinstance(s.operation, TriggerCreate)]
    rest = [
        (i, s)
        for i, s in indexed
        if not isinstance(
            s.operation, DepartmentCreate | AgentCreate | AgentNarrowingSet | TriggerCreate
        )
    ]
    return [*first, *access, *rest, *triggers]


async def _publish_new_agent(
    db: AsyncSession, agent_id: uuid.UUID, *, published_by: uuid.UUID | None
) -> None:
    """Publish the builder's new agent once, with every step applied so far.

    Runs execute the published version (`versioning.resolve_version`), so an
    agent whose tool access, model or guardrails stayed in the working copy
    would run without them -- the person's "Create" is their decision for all
    of it, and a brand-new agent has no draft of anybody's to protect."""
    agent = await db.get(m.Agent, agent_id)
    if agent is None:
        raise InvalidOperation()
    if not agent.guardrails:
        # Never published without rules: `agent.create` wrote its starting
        # ones; a missing set would read as the default, not its department's.
        dept = await db.get(m.Department, agent.department_id)
        if dept is None:
            raise InvalidOperation()
        await start_new_agent_rules(db, agent, dept)
    try:
        await publish_version(
            db,
            agent,
            note="created by Oscar",
            published_by=published_by,
            at_hire=True,
            origin="person",
        )
    except NoChangesToPublish:
        pass
    except PublishHookFailed as exc:
        raise InvalidOperation() from exc


async def _member_id(db: AsyncSession, *, tenant_id: uuid.UUID, subject: str) -> uuid.UUID | None:
    """The live member behind a subject, for the audit trail (Ruling A13)."""
    return (
        (
            await db.execute(
                select(m.OrgMember.id).where(
                    m.OrgMember.tenant_id == tenant_id,
                    m.OrgMember.subject == subject,
                    m.OrgMember.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .first()
    )


async def lock_agent_name(db: AsyncSession, *, tenant_id: uuid.UUID, name: str) -> None:
    """Serialise applies that would create the same agent name in a tenant
    until this transaction ends, so the name check cannot race."""
    key = cast(literal(str(tenant_id)), Text) + ":" + func.lower(literal(name.strip()))
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


@dataclass(frozen=True)
class AppliedAgent:
    """What one builder step list created: the agent, its board (when a step
    made or handed it one), and the fixed notice codes for the person."""

    agent_id: uuid.UUID
    board_id: uuid.UUID | None
    notices: list[str]
    #: The step that ran last: blamed when the caller's savepoint refuses on
    #: release (a deferred constraint, say), as the builder always has.
    last_step: int = 0


class StepFailed(Exception):
    """A step of `apply_agent_steps` refused; `step` is its stored index (the
    create step for the publish), `__cause__` the refusal."""

    def __init__(self, step: int) -> None:
        super().__init__(f"builder step {step} failed")
        self.step = step


async def apply_agent_steps(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    steps: list[BuilderStep],
    bases: Mapping[int, str | None],
    applied_by_member: uuid.UUID | None,
) -> AppliedAgent:
    """Create one agent and apply its steps in `_apply_order`, with the ref
    mapped to the created id, and publish it once as the person's own version.
    The CALLER holds the savepoint and has decided the applier may; a refusal
    raises `StepFailed` naming the step to blame."""
    agent_ref = steps[_create_index(steps)].ref
    assert agent_ref is not None  # `parse_builder_operations` requires it
    refs: dict[str, uuid.UUID] = {}
    board_id: uuid.UUID | None = None
    failed_at = 0
    published = False
    notices: list[str] = []
    order = _apply_order(steps)
    # `agent.create`'s own rules land once the agent has its systems: after
    # its last tool-access step, or right after it when it has none.
    setup = [i for i, s in order if isinstance(s.operation, AgentCreate | AgentNarrowingSet)]
    rules_after = setup[-1]
    create_rules: RulesInput | None = None
    try:
        for index, step in order:
            if isinstance(step.operation, TriggerCreate) and not published:
                # The agent's first version, with everything but its
                # triggers (`_apply_order` puts them last), before them.
                failed_at = _create_index(steps)
                await _publish_new_agent(db, refs[agent_ref], published_by=applied_by_member)
                published = True
            failed_at = index
            await _check_board_base(db, step.operation, bases.get(index))
            data, ref = resolve_step(builder_operation_data(step), refs)
            if isinstance(step.operation, TriggerCreate):
                try:
                    async with db.begin_nested():
                        await apply_operation(
                            db,
                            tenant_id=tenant_id,
                            data=data,
                            actor_member_id=applied_by_member,
                            publish=False,
                        )
                except InvalidOperation as exc:
                    if exc.reason != TRIGGER_NEEDS_LOGIN:
                        raise
                    # A brand-new agent has no fixed login yet, so a
                    # trigger on a polled event cannot listen on one: the
                    # agent is created without it, and the card tells the
                    # person to pick the login and add the trigger.
                    if TRIGGER_NEEDS_LOGIN not in notices:
                        notices.append(TRIGGER_NEEDS_LOGIN)
                continue
            if isinstance(step.operation, AgentCreate):
                create_rules = step.operation.guardrails
                data.pop("guardrails", None)
            created = await apply_operation(
                db,
                tenant_id=tenant_id,
                data=data,
                actor_member_id=applied_by_member,
                publish=False,
            )
            if ref is not None:
                if created is None:
                    raise InvalidOperation()
                refs[ref] = created
            if index == rules_after and create_rules is not None:
                failed_at = _create_index(steps)
                new_agent = await db.get(m.Agent, refs[agent_ref])
                if new_agent is None:
                    raise InvalidOperation()
                await add_new_agent_rules(
                    db, new_agent, create_rules, actor_member_id=applied_by_member
                )
            if isinstance(step.operation, BoardCreate):
                board_id = created
            elif isinstance(step.operation, BoardUpdate):
                board_id = step.operation.boardId
        if not published:
            failed_at = _create_index(steps)
            await _publish_new_agent(db, refs[agent_ref], published_by=applied_by_member)
    except (InvalidOperation, ValueError, SQLAlchemyError) as exc:
        # ValueError covers BuilderInvalid from resolve_step and any service
        # refusal that is not yet an InvalidOperation; SQLAlchemyError a step
        # the database refused. The caller's savepoint is gone either way.
        raise StepFailed(failed_at) from exc
    # `load_steps` admits one agent ref, defined by the create step.
    return AppliedAgent(
        agent_id=refs[agent_ref], board_id=board_id, notices=notices, last_step=failed_at
    )


async def apply_builder_proposal(
    db: AsyncSession,
    *,
    proposal_id: uuid.UUID,
    expect_status: Literal["draft", "awaiting_approval"],
    applied_by: str,
    principal: Principal | None,
    now: dt.datetime,
    approval_id: uuid.UUID | None = None,
    decided_department: uuid.UUID | None = None,
) -> uuid.UUID:
    """Create the agent and apply every step in one savepoint, in order, with
    the ref mapped to the created id. Single-use. The CALLER has decided that
    `applied_by` may create agents in the proposal's department -- the member
    on the direct path, the approver on the approval path (spec §3.4).

    `decided_department` is the department that decision was made in, for a
    board-only proposal: its board or agent may have moved since, so it is read
    again under the board's lock and must still be there (`department_changed`)."""
    proposal = await lock_builder_proposal(db, proposal_id)
    if proposal is None:
        raise BuilderInvalid("not_found")
    if expire_if_due(proposal, now=now):
        await db.flush()
        raise BuilderInvalid("expired")
    if proposal.status == "applied":
        raise BuilderInvalid("already_applied")
    if proposal.status != expect_status:
        raise BuilderInvalid("not_open")
    if await is_blocked(db, proposal):
        raise BuilderInvalid("system_blocked")
    try:
        steps = await load_steps(db, proposal)
    except BuilderInvalid as refused:
        raise await _remember(db, proposal, refused) from None
    if is_board_only(steps):
        return await _apply_board_only(
            db,
            proposal=proposal,
            steps=steps,
            applied_by=applied_by,
            principal=principal,
            approval_id=approval_id,
            decided_department=decided_department,
        )
    create = create_step(steps)
    planned = new_department(steps)
    if planned is not None:
        department: m.Department | None = planned_department(proposal.tenant_id, planned)
    else:
        department = await _live_department(db, create.departmentId)
    if department is None:
        raise await _remember(db, proposal, BuilderInvalid("department_unknown", 0))
    await lock_agent_name(db, tenant_id=proposal.tenant_id, name=create.name)
    try:
        if planned is not None:
            await check_new_department_name(db, tenant_id=proposal.tenant_id, operation=planned)
        await check_selections(db, tenant_id=proposal.tenant_id, department=department, steps=steps)
        await check_board_specs(proposal.tenant_id, steps, board_only=False)
    except BuilderInvalid as refused:
        raise await _remember(db, proposal, refused) from None
    # The applier owns any trigger a step creates, as on a plain Copilot
    # proposal (`apply_proposal` passes its actor the same way).
    applied_by_member = await _member_id(db, tenant_id=proposal.tenant_id, subject=applied_by)
    bases = await _board_bases(db, proposal)
    applied: AppliedAgent | None = None
    try:
        async with db.begin_nested():
            applied = await apply_agent_steps(
                db,
                tenant_id=proposal.tenant_id,
                steps=steps,
                bases=bases,
                applied_by_member=applied_by_member,
            )
    except StepFailed as exc:
        cause = exc.__cause__
        reason = cause.reason if isinstance(cause, InvalidOperation) else None
        failed = await _remember(db, proposal, BuilderInvalid("step_failed", exc.step), reason)
        raise failed from cause
    except SQLAlchemyError as exc:
        # The savepoint itself refused on release: the last step that ran.
        blamed = applied.last_step if applied is not None else _create_index(steps)
        failed = await _remember(db, proposal, BuilderInvalid("step_failed", blamed))
        raise failed from exc
    assert applied is not None
    agent_id, board_id, notices = applied.agent_id, applied.board_id, applied.notices
    agent = await db.get(m.Agent, agent_id)
    if agent is not None and agent.status == "pending_approval":
        # The tenant's hire gate held the new agent (`apply_operation` read the
        # same flag): raise its hire request here, in this transaction, exactly
        # as the agent-create route does (Ruling A11).
        await create_hire_request(db, agent=agent)
    proposal.status = "applied"
    proposal.applied_by = applied_by
    proposal.revision += 1
    kept = {k: v for k, v in (proposal.result or {}).items() if k not in _REFUSAL_KEYS}
    proposal.result = {**kept, "agentId": str(agent_id)}
    if board_id is not None:
        proposal.result["boardId"] = str(board_id)
    if notices:
        # Fixed codes only: what the person still has to do (`AgentBuilderDTO.notices`).
        proposal.result["notices"] = notices
    await db.flush()
    requested_by_member = await _member_id(
        db, tenant_id=proposal.tenant_id, subject=proposal.created_by
    )
    await append_event(
        db,
        tenant_id=proposal.tenant_id,
        actor_type="operator",
        actor_id=applied_by_member,
        category="copilot",
        action="agent_builder.applied",
        resource={
            "proposal_id": str(proposal.id),
            "agent_id": str(agent_id),
            "department_id": str(agent.department_id if agent else create.departmentId),
            "new_department": planned is not None,
            "requested_by": proposal.created_by,
            "requested_by_member_id": str(requested_by_member) if requested_by_member else None,
            "applied_by": applied_by,
            "applied_by_member_id": str(applied_by_member) if applied_by_member else None,
            "approval_id": str(approval_id) if approval_id else None,
            "board_id": str(board_id) if board_id else None,
        },
        principal=principal,
    )
    return agent_id


async def _apply_board_only(
    db: AsyncSession,
    *,
    proposal: CopilotProposal,
    steps: list[BuilderStep],
    applied_by: str,
    principal: Principal | None,
    approval_id: uuid.UUID | None,
    decided_department: uuid.UUID | None,
) -> uuid.UUID:
    """A board-only proposal's one step, in a savepoint, against the board or
    agent as they are NOW: the caller decided `applied_by` may edit agents in
    `decided_department`, and the board (locked first, held to commit) or the
    agent must still be there. Returns the board's id."""
    try:
        department_id = await target_department(db, steps, lock=True)
        if decided_department is not None and department_id != decided_department:
            raise BuilderInvalid("department_changed", 0)
        await check_board_specs(proposal.tenant_id, steps, board_only=True)
    except BuilderInvalid as refused:
        raise await _remember(db, proposal, refused) from None
    step = steps[0]
    bases = await _board_bases(db, proposal)
    applied_by_member = await _member_id(db, tenant_id=proposal.tenant_id, subject=applied_by)
    try:
        async with db.begin_nested():
            await _check_board_base(db, step.operation, bases.get(0))
            data, _ref = resolve_step(builder_operation_data(step), {}, board_only=True)
            created = await apply_operation(
                db,
                tenant_id=proposal.tenant_id,
                data=data,
                actor_member_id=applied_by_member,
                publish=False,
            )
    except (InvalidOperation, ValueError, SQLAlchemyError) as exc:
        reason = exc.reason if isinstance(exc, InvalidOperation) else None
        failed = await _remember(db, proposal, BuilderInvalid("step_failed", 0), reason)
        raise failed from exc
    operation = step.operation
    if isinstance(operation, BoardUpdate):
        board_id = operation.boardId
    elif created is not None:
        board_id = created
    else:  # pragma: no cover - board.create always returns its id
        raise await _remember(db, proposal, BuilderInvalid("step_failed", 0))
    proposal.status = "applied"
    proposal.applied_by = applied_by
    proposal.revision += 1
    kept = {k: v for k, v in (proposal.result or {}).items() if k not in _REFUSAL_KEYS}
    proposal.result = {**kept, "boardId": str(board_id)}
    await db.flush()
    requested_by_member = await _member_id(
        db, tenant_id=proposal.tenant_id, subject=proposal.created_by
    )
    await append_event(
        db,
        tenant_id=proposal.tenant_id,
        actor_type="operator",
        actor_id=applied_by_member,
        category="copilot",
        action="agent_builder.applied",
        resource={
            "proposal_id": str(proposal.id),
            "board_id": str(board_id),
            "department_id": str(department_id) if department_id else None,
            "requested_by": proposal.created_by,
            "requested_by_member_id": str(requested_by_member) if requested_by_member else None,
            "applied_by": applied_by,
            "applied_by_member_id": str(applied_by_member) if applied_by_member else None,
            "approval_id": str(approval_id) if approval_id else None,
        },
        principal=principal,
    )
    return board_id


async def announce_builder(db: AsyncSession, proposal: CopilotProposal) -> None:
    """Tell the requester's open tabs the card changed, once this transaction
    commits (a refetch before it would read the old status and stay stale; a
    rollback drops the event). Best effort: realtime never breaks the write."""
    from oc8.realtime.emit import publish_builder_changed

    await _announce(db, proposal, publish_builder_changed)


async def announce_solution(db: AsyncSession, proposal: CopilotProposal) -> None:
    """`announce_builder` for a solution card (`copilot.solution`)."""
    from oc8.realtime.emit import publish_solution_changed

    await _announce(db, proposal, publish_solution_changed)


async def announce_card(db: AsyncSession, proposal: CopilotProposal) -> None:
    """Announce a builder or a solution card, by its kind."""
    if proposal.kind == BUILDER_KIND:
        await announce_builder(db, proposal)
    elif proposal.kind == SOLUTION_KIND:
        await announce_solution(db, proposal)


async def _announce(
    db: AsyncSession, proposal: CopilotProposal, publish: Callable[..., Awaitable[None]]
) -> None:
    try:
        from oc8.realtime.emit import publish_after_commit

        session = await db.get(m.ChatSession, proposal.session_id) if proposal.session_id else None
        if session is None:
            return
        tenant_id, member_id = proposal.tenant_id, session.member_id
        proposal_id, session_id = proposal.id, proposal.session_id

        async def _publish() -> None:
            try:
                await publish(
                    tenant_id, member_id=member_id, proposal_id=proposal_id, session_id=session_id
                )
            except Exception:
                logger.warning(
                    "could not announce proposal from Oscar %s", proposal_id, exc_info=True
                )

        publish_after_commit(db, _publish)
    except Exception:
        logger.warning("could not announce proposal from Oscar %s", proposal.id, exc_info=True)


async def owned_by(db: AsyncSession, proposal: CopilotProposal, member: m.OrgMember) -> bool:
    """The proposal's owner: whoever proposed it, in their own chat. The chat
    is read within the proposal's tenant and freshly, never from the
    identity map -- either card kind (builder or solution) asks this."""
    if proposal.tenant_id != member.tenant_id or proposal.created_by != member.subject:
        return False
    if proposal.session_id is None:
        return False
    session = (
        await db.execute(
            select(m.ChatSession)
            .where(
                m.ChatSession.id == proposal.session_id,
                m.ChatSession.tenant_id == proposal.tenant_id,
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return session is not None and session.member_id == member.id


async def closed_proposals(
    db: AsyncSession, proposals: Collection[CopilotProposal]
) -> frozenset[uuid.UUID]:
    """Those of one organisation's proposals worded from a system an administrator blocks: until
    the block ends nobody reads them, and they are neither sent nor applied, only rejected."""
    # Deferred: `data_rights` imports the connections, which import this package.
    from oc8.data_rights.results import closed_runs

    if not proposals:
        return frozenset()
    [tenant_id] = {proposal.tenant_id for proposal in proposals}
    runs = await closed_runs(db, [p.run_id for p in proposals], tenant_id=tenant_id)
    return frozenset(p.id for p in proposals if p.run_id in runs)


async def is_blocked(db: AsyncSession, proposal: CopilotProposal) -> bool:
    return bool(await closed_proposals(db, [proposal]))


async def request_builder_approval(
    db: AsyncSession,
    *,
    proposal_id: uuid.UUID,
    requester: m.OrgMember,
    scope: DepartmentScope,
    tenant_wide: bool,
    now: dt.datetime,
    shown: int | None,
    boards_tenant_wide: bool | None = None,
) -> m.ApprovalRequest:
    """Zur Freigabe senden: one ApprovalRequest in the agent's target
    department, raised by the Copilot (an approval needs an agent; the agent
    being proposed does not exist yet). Only the proposal's owner may send it;
    for anybody else it does not exist. The approval carries ids, the name and
    the role title -- never the mission (the queue and a messenger show it).

    `shown`: the revision the owner has before them. Whoever decides reads all of the
    proposal (`approvals.repo.SENT_BY_ITS_PERSON`), so only what its person was shown goes:
    not another state, nor a change to a dashboard that is no longer the one it was for."""
    from oc8.agent.assistant import get_or_create_assistant
    from oc8.approvals import raise_approval

    proposal = await lock_builder_proposal(db, proposal_id)
    if proposal is None or not await owned_by(db, proposal, requester):
        raise BuilderInvalid("not_found")
    if expire_if_due(proposal, now=now):
        await db.flush()
        raise BuilderInvalid("expired")
    if proposal.status != "draft":
        raise BuilderInvalid("not_open")
    if shown != proposal.revision:
        raise BuilderInvalid("changed")
    if await is_blocked(db, proposal):
        raise BuilderInvalid("system_blocked")
    steps = await load_steps(db, proposal)
    check_shown(steps)
    if is_board_only(steps):
        # The queue of the department the board lives in (or its new agent's),
        # read live; still within the requester's reach, as at propose time.
        department_id = await target_department(db, steps)
        await _check_board_reach(
            db,
            scope=scope,
            tenant_wide=tenant_wide if boards_tenant_wide is None else boards_tenant_wide,
            steps=steps,
        )
        name = one_line(await board_title(db, steps), 120)
        if isinstance(steps[0].operation, BoardCreate):
            title, title_de = f"Create dashboard: {name}", f"Dashboard anlegen: {name}"
        else:
            title, title_de = f"Change dashboard: {name}", f"Dashboard ändern: {name}"
        detail = ""
    else:
        create = create_step(steps)
        department_id = target_department_id(steps)
        if department_id is not None:
            # Still within the requester's reach, through the scoped repository like
            # at propose time: a seat removed since then cannot file into that queue.
            department = await visible_department(
                db, scope=scope, tenant_wide=tenant_wide, department_id=department_id
            )
            if department is None or not scope.may_view(department.id):
                raise BuilderInvalid("department_unknown", 0)
        # A new department has no queue yet: the request goes to whoever decides
        # everywhere (no department), and its approver must be allowed to create
        # departments (`resolve_builder_approval`).
        name = one_line(create.name, 120)
        title, title_de = f"Create agent: {name}", f"Agent anlegen: {name}"
        detail = one_line(create.roleTitle, 200)
    bases = await _board_bases(db, proposal)
    for index, step in enumerate(steps):
        try:
            await _check_board_base(db, step.operation, bases.get(index))
        except InvalidOperation as exc:
            raise BuilderInvalid(exc.reason or "invalid", index) from exc
    assistant = await get_or_create_assistant(db, tenant_id=proposal.tenant_id)
    drafted_in = await db.get(m.AgentRun, proposal.run_id) if proposal.run_id else None
    approval = await raise_approval(
        db,
        tenant_id=proposal.tenant_id,
        agent_id=assistant.id,
        action_type=AGENT_BUILDER_ACTION,
        title=title,
        detail=detail,
        payload={
            "proposal_id": str(proposal.id),
            "requested_by": str(requester.id),
            "i18n": {"de": {"title": title_de}},
            **(await class_of_run(db, drafted_in)),
        },
        expires_at=proposal.expires_at,
        department_id=department_id,
    )
    proposal.status = "awaiting_approval"
    proposal.revision += 1
    proposal.result = {**(proposal.result or {}), "approvalId": str(approval.id)}
    await db.flush()
    await append_event(
        db,
        tenant_id=proposal.tenant_id,
        actor_type="operator",
        actor_id=requester.id,
        category="copilot",
        action="agent_builder.requested",
        resource={
            "proposal_id": str(proposal.id),
            "approval_id": str(approval.id),
            "department_id": str(department_id) if department_id else None,
            "requested_by": requester.subject,
            "requested_by_member_id": str(requester.id),
        },
    )
    await announce_builder(db, proposal)
    return approval


async def _creates_department(db: AsyncSession, proposal: CopilotProposal) -> bool:
    try:
        return new_department(await load_steps(db, proposal)) is not None
    except BuilderInvalid:
        return False  # apply refuses it on its own


async def _approver_may_create_department(db: AsyncSession, actor: DecisionActor) -> bool:
    """POST /departments' right, held by the approver themself -- resolved
    the way the funnel resolves the agent right (`_may_apply_the_effect`),
    and only for a person at the screen, like that check."""
    if not isinstance(actor, HumanActor):
        return False
    granted, _source = await granted_for_member(db, actor.principal, actor.member)
    return perm(DEPARTMENT, MANAGE) in granted


async def resolve_builder_approval(
    db: AsyncSession,
    *,
    approval: m.ApprovalRequest,
    decision: str,
    reason: str | None,
    actor: DecisionActor,
) -> None:
    """The approvals funnel's effect for `copilot.agent_builder`. Approve applies
    the proposal as the approver; reject records the reason for the card.

    Rejecting succeeds unless the proposal was applied -- an expired request
    too, or nothing could ever clear it (Ruling A5); a proposal that is gone or
    waits on another request is left alone and the approval still closes. Approving an expired one
    is refused and, the caller rolling back, leaves the approval pending. The
    proposal row is locked (and the funnel locked the approval), so racing
    decisions end in one outcome."""
    from oc8.approvals.service import EffectRefused

    proposal_id: uuid.UUID | None
    try:
        proposal_id = uuid.UUID(str((approval.payload or {}).get("proposal_id")))
    except (TypeError, ValueError):
        proposal_id = None
    now = dt.datetime.now(tz=dt.UTC)
    proposal = await lock_builder_proposal(db, proposal_id) if proposal_id else None
    if (
        proposal is None
        or proposal.tenant_id != approval.tenant_id
        or (proposal.result or {}).get("approvalId") != str(approval.id)
    ):
        # Gone, or not the request this proposal is waiting on. A rejection
        # still clears the approval (there is nothing to undo); only approving
        # needs the proposal.
        if decision == "reject":
            return
        raise EffectRefused("not_found" if proposal is None else "not_open")
    expire_if_due(proposal, now=now)
    if proposal.status == "applied":
        raise EffectRefused("already_applied")
    if decision == "reject":
        if proposal.status not in ("awaiting_approval", "expired"):
            return  # nothing open to close; the approval is still cleared
        proposal.status = "rejected"
        proposal.applied_by = actor.member.subject
        proposal.revision += 1
        proposal.result = {
            **(proposal.result or {}),
            "rejectedReason": (reason or "").strip()[:500],
        }
        await db.flush()
        await announce_builder(db, proposal)
        return
    if proposal.status == "expired":
        raise EffectRefused("expired")
    if await _creates_department(db, proposal) and not await _approver_may_create_department(
        db, actor
    ):
        # Checked when it is applied, as the approver: the requester's right
        # to propose it is not the approver's to create it.
        raise EffectRefused("department_create_not_allowed")
    try:
        await apply_builder_proposal(
            db,
            proposal_id=proposal.id,
            expect_status="awaiting_approval",
            applied_by=actor.member.subject,
            principal=actor.principal if isinstance(actor, HumanActor) else None,
            now=now,
            approval_id=approval.id,
            # A board-only proposal must still be in this queue's department:
            # this approver's right does not reach one that moved.
            decided_department=approval.department_id,
        )
    except BuilderInvalid as exc:
        raise EffectRefused(exc.code) from exc
    await announce_builder(db, proposal)
