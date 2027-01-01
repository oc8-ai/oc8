"""Copilot solution proposals (scope widened 2026-12-14): one proposal that
groups what a requirement needs in oc8.

A solution (`CopilotProposal.kind = "solution"`) has parts, each with a key:

- `departments[]`: a new department (`department.create`'s fields);
- `agents[]`: a new agent as the builder's own step list (`agent.create` with
  its ref, then the steps naming it with `agentRef`), placed in an existing
  department (`department`: its id) or in one of the solution's new ones
  (`newdept:<key>`);
- `agentChanges[]`: one existing capability operation on an existing agent;
- `flow` (key "flow"): a flow draft `{spec, flowId?, baseSemver?, layout?,
  triggers?}` whose agent stages may run the solution's new agents
  (`new:<key>`); its triggers start the flow (`copilot.solution_triggers`),
  are created switched off, and one that cannot be created refuses only
  itself;
- `summary` and `rationale`, the Copilot's words for the card.

`create_solution_proposal` checks every part with the very functions the
builder and the flow dry run use, before anything is written, and refuses
model output that is not a solution with issues the model can act on. Whether
the person may apply each part is a verdict, not a refusal: a part they may
not apply is shown as "needs someone with X" and skipped on apply.

`apply_solution` is the person's explicit apply: departments, then agents
(each published as the person's own version, as the builder does), then the
changes, then the flow -- its `new:` refs resolved to the created ids and
validated again with them, and stored as a draft for the editor. The Copilot
never publishes a flow. One savepoint over everything included: every part
lands, or none does and the proposal names the part that refused.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire import create_hire_request
from oc8.agents.repo import visible_agent
from oc8.audit import append_event
from oc8.auth import Principal
from oc8.authz.authority import Authority, authority_for_member, tenant_wide_read
from oc8.authz.flow_access import flow_department, may_manage_flow, may_view_flow
from oc8.authz.permissions import (
    AGENT,
    AGENT_VERSION_PUBLISH,
    DEPARTMENT,
    FLOW,
    MANAGE,
    TRIGGER,
    VIEW,
    perm,
)
from oc8.authz.scope import (
    DepartmentScope,
    holds_in_department,
    may_create_agent,
    may_create_department,
    scope_for_member,
)
from oc8.chat.model_choice import chat_enabled_model_ids
from oc8.collab.flow_validation import (
    AGENT_NOT_STARTABLE,
    NEW_AGENT_PREFIX,
    NEW_DEPARTMENT_PREFIX,
    FlowIssue,
    SeesAgent,
    SeesDepartment,
    handoff_department_issues,
    validate_flow_spec,
)
from oc8.copilot.builder import (
    CARD_KINDS,
    PROPOSAL_LIFETIME,
    SOLUTION_KIND,
    AppliedAgent,
    StepFailed,
    announce_card,
    apply_agent_steps,
    check_board_specs,
    check_new_department_name,
    check_selections,
    create_step,
    expire_if_due,
    is_blocked,
    is_system_entry,
    lock_agent_name,
    operation_texts,
    owned_by,
    planned_department,
    read_rules,
    settle_waiting_requests,
    usable_systems,
)
from oc8.copilot.builder_ops import (
    PLACEHOLDER_DEPARTMENT_ID,
    BuilderInvalid,
    BuilderStep,
    builder_operation_data,
    is_board_only,
    parse_builder_operations,
)
from oc8.copilot.capabilities import (
    AWAITING_PUBLISH_KEY,
    AgentCreate,
    AgentGuardrailsSet,
    AgentModelSwitch,
    AgentNarrowingSet,
    AgentSkillAssign,
    DepartmentCreate,
    InvalidOperation,
    Operation,
    apply_operation,
    operation_data,
    operation_label,
    parse_operations,
    refuse_personal_agent,
)
from oc8.copilot.guardrail_rules import RULE_REFUSALS
from oc8.copilot.models import CopilotOperation, CopilotProposal
from oc8.copilot.privacy import agent_of_chat
from oc8.copilot.proposals import read_operation_rules
from oc8.copilot.redaction import carries_secret_value, leaf_texts
from oc8.copilot.solution_triggers import (
    MAX_FLOW_TRIGGERS,
    TRIGGER_REFUSALS_KEY,
    TRIGGERS_KEY,
    apply_triggers,
    check_triggers,
    normalized,
    part_departments,
)
from oc8.db.base import Base
from oc8.departments.repo import department_visible, visible_department
from oc8.guardrails.assignment import ASSIGNMENT_KEYS, LOGIN_KEYS, guardrail_fields
from oc8.models.core import DEPARTMENT_KIND_PERSONAL

#: The key of a solution's flow part.
FLOW_PART: Final = "flow"
#: What a solution may hold. Anything larger is not a proposal a person can
#: review on one card; the model is told to split or simplify.
MAX_PAYLOAD_BYTES: Final = 200_000
MAX_DEPARTMENT_PARTS: Final = 5
MAX_AGENT_PARTS: Final = 10
MAX_CHANGE_PARTS: Final = 20
MAX_FLOW_STAGES: Final = 30
MAX_SUMMARY: Final = 2_000
MAX_RATIONALE: Final = 4_000
#: The changes a solution may make to an existing agent: the builder's own
#: agent settings, each on an agent the person may edit.
CHANGE_TYPES: Final = frozenset(
    {
        "agent.mission.set",
        "agent.model.switch",
        "agent.skill.assign",
        "trigger.create",
        "agent.guardrails.set",
        "agent.narrowing.set",
    }
)

#: The changes that write an agent's versioned settings: published as the
#: person's own version when they may publish, else left in the working copy.
VERSIONED_CHANGE_TYPES: Final = frozenset(
    {"agent.mission.set", "agent.model.switch", "agent.guardrails.set", "agent.narrowing.set"}
)
UNPUBLISHED_MESSAGE: Final = "saved as draft, needs someone who may publish"
#: How long an applied solution's flow draft stays open in the editor,
#: counted from the apply -- not from the proposal, which may have waited.
FLOW_DRAFT_LIFETIME: Final = dt.timedelta(days=7)

_KEY = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
_FIELDS: Final = frozenset(
    {"summary", "rationale", "departments", "agents", "agentChanges", "flow"}
)
_DEPARTMENT_FIELDS: Final = frozenset({"key", "name", "goal", "icon"})
_AGENT_FIELDS: Final = frozenset({"key", "department", "operations"})
_CHANGE_FIELDS: Final = frozenset({"key", "operation"})
_FLOW_FIELDS: Final = frozenset({"spec", "flowId", "baseSemver", "layout", "triggers"})
_AGENT_BODIES: Final = ("agent", "for_each")
#: A notice on an applied solution: its flow runs a new agent the hire gate
#: holds, so it can be published once the hire is approved.
FLOW_AGENT_AWAITING_HIRE: Final = "flow_agent_awaiting_hire"
#: What a failed apply writes on the proposal; cleared on the next attempt.
_REFUSAL_KEYS: Final = ("refusal", "failedPart", "failedStep", "failedReason", "issues")
#: Refusals about the proposal's state, not its content.
STATE_REFUSALS: Final = frozenset(
    {
        "not_found",
        "expired",
        "already_applied",
        "not_open",
        "superseded_concurrently",
        "system_blocked",
    }
)

#: How each refusal reads to the model, in words it can act on.
_HINTS: Final[dict[str, str]] = {
    "invalid": "the solution must be an object with summary and its parts",
    "payload_too_large": (
        f"the solution is larger than {MAX_PAYLOAD_BYTES} bytes; propose fewer or shorter parts"
    ),
    "unknown_field": "this field is not part of a solution; remove it",
    "missing_key": "this required field is missing",
    "invalid_key": "a key is lower case letters, digits, '_' or '-', starting with a letter",
    "duplicate_key": "every part needs its own key ('flow' is the flow's)",
    "empty": "a solution needs at least one department, agent, change or flow",
    "too_many_departments": f"at most {MAX_DEPARTMENT_PARTS} new departments",
    "too_many_agents": f"at most {MAX_AGENT_PARTS} new agents; prefer existing agents",
    "too_many_changes": f"at most {MAX_CHANGE_PARTS} changes to existing agents",
    "too_many_stages": f"a flow has at most {MAX_FLOW_STAGES} stages",
    "too_many_triggers": f"a flow has at most {MAX_FLOW_TRIGGERS} triggers here",
    "type_not_allowed": "this operation type is not allowed here",
    "department_in_step": (
        "name the agent's department on the agent part ('department'), not in agent.create"
    ),
    "unknown_department_ref": (
        "'department' is an existing department's id or newdept:<key> of a department part"
    ),
    "department_unknown": "no such department you can see; use one from builder_options",
    "department_personal": "a personal department cannot hold a solution's agent",
    "department_exists": "a department of that name exists; place the agent there",
    "name_taken": "an agent of that name exists or another part uses it; choose another name",
    "agent_unknown": "no such agent you can see",
    "personal_agent": "a personal agent cannot be changed",
    "secret_value": "never put a credential value into a solution",
    "model_not_allowed": "use a chat-enabled model from builder_options",
    "skill_not_allowed": "use a current skill version from builder_options",
    "connection_not_allowed": "use a system the agent's department can use",
    "not_shown": (
        'a system takes only "enabled", "read" and "modify", each true, never a login; what '
        "the agent may do there is said as rules; a schedule no event fields and "
        "an event no schedule; a rule an action or a kind, never both, one given as "
        "text no except_tools, and a condition only the path or the key its source uses"
    ),
    "system_not_shown": (
        'narrowing holds only "tools", and a system there only "enabled" (true or false), '
        '"read" and "modify" (true): what the agent may do there is said as rules '
        "(agent.guardrails.set). Name no login: the person chooses it in the agent's settings"
    ),
    "system_login_held": (
        "a login is already chosen for a system this change would switch on, and the card "
        "cannot name it. Leave the change out; the person switches it on in the agent's settings"
    ),
    "system_limits_held": (
        "this agent has older limits on a system that the change could not keep. Leave the "
        "change out; the person changes the systems in the agent's settings"
    ),
    "flow_unknown": "no such flow to change",
    "flow_not_visible": ("this person may not see this flow; propose a new flow instead"),
    "invalid_flow": "the flow part needs a spec object",
    "invalid_spec": "fix the flow spec as the message says",
    "unknown_new_agent": "a new:<key> ref must name an agent part of this solution",
    "agent_not_startable": "the flow runs an agent the person may not start",
    "approval_department_unusable": "an approval stage asks a department that cannot decide",
    "handoff_department_unusable": (
        "a handoff stage hands to a department that is missing, archived or personal"
    ),
    "unknown_handoff_type": "use a registered handoff type",
    # The builder's own step codes (`parse_builder_operations`, `check_selections`).
    "missing_create": "an agent part's first operation is agent.create",
    "missing_ref": 'agent.create needs a ref such as "$new"',
    "two_refs": "an agent part creates exactly one agent",
    "unknown_ref": "every later step names its agent with agentRef, the ref of agent.create",
    "ref_before_create": "agent.create comes before the steps that name it",
    "agent_id_not_allowed": "steps of an agent part use agentRef, never an agentId",
    "skill_needs_system": (
        "a chosen skill needs a system the agent would not have; add the system or drop the skill"
    ),
    "board_spec_invalid": "the dashboard spec does not match the catalogue builder_options gives",
    "artifact_not_available": "artifact blocks are not available here",
    "rule_not_copilots": "a new agent has no rule of Oscar's to remove",
    "unknown_part": "no part has this key",
    "nothing_to_apply": "no included part may be applied",
    "step_failed": "applying this part failed; see failedReason",
    "flow_invalid": "the flow, with the created agents' ids, is not valid any more",
    "awaiting_approval": (
        "the chat's previous proposal is waiting for approval; tell the person to wait "
        "for the decision before proposing a solution"
    ),
    # The rule refusals, worded once (`guardrail_rules.RULE_REFUSALS`).
    **RULE_REFUSALS,
}


def _hint(code: str) -> str:
    return _HINTS.get(code, "check this part")


@dataclass(frozen=True)
class SolutionIssue:
    """One reason a solution is refused, worded for the model: what, where
    (`part`, its `step` or the flow's `stage_id`) and how to fix it."""

    code: str
    message: str
    part: str | None = None
    step: int | None = None
    stage_id: str | None = None

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.part is not None:
            out["part"] = self.part
        if self.step is not None:
            out["step"] = self.step
        if self.stage_id is not None:
            out["stageId"] = self.stage_id
        return out


def _issue(
    code: str,
    part: str | None = None,
    *,
    step: int | None = None,
    stage_id: str | None = None,
    detail: str | None = None,
) -> SolutionIssue:
    where = f"part '{part}'" if part is not None else "solution"
    if step is not None:
        where += f", step {step}"
    message = f"{where}: {code}: {detail or _hint(code)}"
    return SolutionIssue(code, message, part, step, stage_id)


class SolutionInvalid(ValueError):
    """A solution refused: a fixed `code` and the issues behind it. Never
    carries submitted text beyond what an issue names (keys, stage ids)."""

    def __init__(self, code: str, issues: Iterable[SolutionIssue] = ()) -> None:
        super().__init__(f"solution refused: {code}")
        self.code = code
        self.issues = list(issues)


# -- The parts ------------------------------------------------------------------


@dataclass(frozen=True)
class DepartmentPart:
    key: str
    operation: DepartmentCreate


@dataclass(frozen=True)
class AgentPart:
    key: str
    #: An existing department's id, or `newdept:<key>` of a department part.
    department: uuid.UUID | str
    steps: list[BuilderStep]

    @property
    def create(self) -> AgentCreate:
        return create_step(self.steps)

    @property
    def new_department(self) -> str | None:
        if isinstance(self.department, str):
            return self.department.removeprefix(NEW_DEPARTMENT_PREFIX)
        return None


@dataclass(frozen=True)
class ChangePart:
    key: str
    operation: Operation

    @property
    def agent_id(self) -> uuid.UUID:
        agent_id = getattr(self.operation, "agentId", None)
        assert isinstance(agent_id, uuid.UUID)  # `_parse_change`
        return agent_id


@dataclass(frozen=True)
class FlowPart:
    spec: dict[str, Any]
    flow_id: uuid.UUID | None = None
    base_semver: str | None = None
    layout: dict[str, Any] | None = None
    #: What starts the flow, as proposed (`solution_triggers.normalized`).
    triggers: list[dict[str, Any]] = field(default_factory=list)

    def agent_keys(self) -> list[str]:
        """The agent parts the spec runs (`new:<key>`), in stage order."""
        keys: list[str] = []
        for body in _agent_bodies(self.spec):
            ref = body.get("agent_id")
            if isinstance(ref, str) and ref.startswith(NEW_AGENT_PREFIX):
                key = ref.removeprefix(NEW_AGENT_PREFIX)
                if key not in keys:
                    keys.append(key)
        return keys

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"spec": self.spec}
        if self.flow_id is not None:
            out["flowId"] = str(self.flow_id)
        if self.base_semver is not None:
            out["baseSemver"] = self.base_semver
        if self.layout is not None:
            out["layout"] = self.layout
        if self.triggers:
            out[TRIGGERS_KEY] = self.triggers
        return out


@dataclass(frozen=True)
class Solution:
    summary: str
    rationale: str
    departments: list[DepartmentPart] = field(default_factory=list)
    agents: list[AgentPart] = field(default_factory=list)
    changes: list[ChangePart] = field(default_factory=list)
    flow: FlowPart | None = None

    def keys(self) -> list[str]:
        """Every part's key, in apply order."""
        keys = [p.key for p in self.departments]
        keys += [p.key for p in self.agents]
        keys += [p.key for p in self.changes]
        if self.flow is not None:
            keys.append(FLOW_PART)
        return keys


def _agent_bodies(spec: object) -> list[dict[str, Any]]:
    stages = spec.get("stages") if isinstance(spec, dict) else None
    bodies: list[dict[str, Any]] = []
    for stage in stages if isinstance(stages, list) else []:
        if not isinstance(stage, dict):
            continue
        for name in _AGENT_BODIES:
            body = stage.get(name)
            if isinstance(body, dict):
                bodies.append(body)
    return bodies


# -- Shape ----------------------------------------------------------------------


def _unknown_fields(
    item: Mapping[str, Any], allowed: frozenset[str], part: str | None
) -> list[SolutionIssue]:
    return [
        _issue("unknown_field", part, detail=f"'{name}' is not a field here; remove it")
        for name in sorted(str(k) for k in item if k not in allowed)
    ]


def _key_of(item: Mapping[str, Any], label: str, index: int) -> tuple[str, list[SolutionIssue]]:
    """A part's key, or the issue: missing or not a key."""
    key = item.get("key")
    where = f"{label}[{index}]"
    if key is None:
        return where, [_issue("missing_key", where, detail="every part needs a 'key'")]
    if not isinstance(key, str) or not _KEY.match(key):
        return where, [_issue("invalid_key", where)]
    return key, []


def _list_of(
    payload: Mapping[str, Any], name: str, limit: int, code: str
) -> tuple[list[Any], list[SolutionIssue]]:
    value = payload.get(name, [])
    if value is None:
        return [], []
    if not isinstance(value, list):
        return [], [_issue("invalid", None, detail=f"'{name}' is a list")]
    if len(value) > limit:
        return [], [_issue(code, None)]
    return value, []


def parse_solution(payload: object) -> Solution:
    """Validate a solution's shape, collecting every issue: each part passes
    the closed schema of its operations (`parse_builder_operations`,
    `parse_operations`) and the limits; keys are unique and every `newdept:`
    names a department part. What the parts name is checked against the
    tenant by `check_solution`."""
    if not isinstance(payload, Mapping):
        raise SolutionInvalid("invalid", [_issue("invalid")])
    try:
        size = len(json.dumps(payload, ensure_ascii=False, default=str).encode())
    except (TypeError, ValueError):
        raise SolutionInvalid("invalid", [_issue("invalid")]) from None
    if size > MAX_PAYLOAD_BYTES:
        raise SolutionInvalid("invalid", [_issue("payload_too_large")])
    issues = _unknown_fields(payload, _FIELDS, None)
    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        issues.append(_issue("missing_key", None, detail="'summary' is a short text for the card"))
        summary = ""
    elif len(summary) > MAX_SUMMARY:
        issues.append(_issue("invalid", None, detail=f"'summary' is at most {MAX_SUMMARY} chars"))
    rationale = payload.get("rationale", "")
    if rationale is None:
        rationale = ""
    if not isinstance(rationale, str) or len(rationale) > MAX_RATIONALE:
        issues.append(
            _issue("invalid", None, detail=f"'rationale' is a text of at most {MAX_RATIONALE}")
        )
        rationale = ""

    raw_departments, found = _list_of(
        payload, "departments", MAX_DEPARTMENT_PARTS, "too_many_departments"
    )
    issues += found
    raw_agents, found = _list_of(payload, "agents", MAX_AGENT_PARTS, "too_many_agents")
    issues += found
    raw_changes, found = _list_of(payload, "agentChanges", MAX_CHANGE_PARTS, "too_many_changes")
    issues += found

    seen: set[str] = set()

    def claim(key: str, part_issues: list[SolutionIssue]) -> bool:
        if part_issues:
            issues.extend(part_issues)
            return False
        if key in seen or key == FLOW_PART:
            issues.append(_issue("duplicate_key", key))
            return False
        seen.add(key)
        return True

    departments: list[DepartmentPart] = []
    for index, item in enumerate(raw_departments):
        if not isinstance(item, Mapping):
            issues.append(_issue("invalid", f"departments[{index}]", detail="a part is an object"))
            continue
        key, found = _key_of(item, "departments", index)
        if not claim(key, found):
            continue
        part_issues = _unknown_fields(item, _DEPARTMENT_FIELDS, key)
        if part_issues:
            issues += part_issues
            continue
        data = {"type": "department.create", **{k: v for k, v in item.items() if k != "key"}}
        try:
            operation = parse_operations([data])[0]
        except InvalidOperation:
            issues.append(_issue("invalid", key, detail="a department needs a name (and a goal)"))
            continue
        assert isinstance(operation, DepartmentCreate)
        departments.append(DepartmentPart(key, operation))
    department_keys = {p.key for p in departments}

    agents: list[AgentPart] = []
    for index, item in enumerate(raw_agents):
        if not isinstance(item, Mapping):
            issues.append(_issue("invalid", f"agents[{index}]", detail="a part is an object"))
            continue
        key, found = _key_of(item, "agents", index)
        if not claim(key, found):
            continue
        part, part_issues = _parse_agent(key, item, department_keys)
        issues += part_issues
        if part is not None:
            agents.append(part)

    changes: list[ChangePart] = []
    for index, item in enumerate(raw_changes):
        if not isinstance(item, Mapping):
            issues.append(_issue("invalid", f"agentChanges[{index}]", detail="a part is an object"))
            continue
        key, found = _key_of(item, "agentChanges", index)
        if not claim(key, found):
            continue
        change, part_issues = _parse_change(key, item)
        issues += part_issues
        if change is not None:
            changes.append(change)

    flow: FlowPart | None = None
    if payload.get("flow") is not None:
        flow, found = _parse_flow(payload["flow"])
        issues += found
    if not issues and not (departments or agents or changes or flow):
        issues.append(_issue("empty"))
    if issues:
        raise SolutionInvalid("invalid", issues)
    return Solution(
        summary=summary.strip(),
        rationale=rationale.strip(),
        departments=departments,
        agents=agents,
        changes=changes,
        flow=flow,
    )


def _parse_department_ref(
    key: str, value: object, department_keys: set[str]
) -> tuple[uuid.UUID | str | None, list[SolutionIssue]]:
    if value is None:
        return None, [_issue("missing_key", key, detail="an agent part needs its 'department'")]
    if isinstance(value, str) and value.startswith(NEW_DEPARTMENT_PREFIX):
        if value.removeprefix(NEW_DEPARTMENT_PREFIX) not in department_keys:
            return None, [_issue("unknown_department_ref", key)]
        return value, []
    try:
        return uuid.UUID(str(value)), []
    except ValueError:
        return None, [_issue("unknown_department_ref", key)]


def _parse_agent(
    key: str, item: Mapping[str, Any], department_keys: set[str]
) -> tuple[AgentPart | None, list[SolutionIssue]]:
    """One agent part: the builder's step list for one new agent, without a
    department of its own (a new one is a department part) and without
    changes to an existing board."""
    issues = _unknown_fields(item, _AGENT_FIELDS, key)
    department, found = _parse_department_ref(key, item.get("department"), department_keys)
    issues += found
    raw = item.get("operations")
    if not isinstance(raw, list) or not raw:
        issues.append(_issue("missing_key", key, detail="an agent part needs its 'operations'"))
        return None, issues
    ops: list[dict[str, Any]] = []
    for index, op in enumerate(raw):
        if not isinstance(op, Mapping):
            issues.append(_issue("invalid", key, step=index, detail="a step is an object"))
            return None, issues
        data = dict(op)
        kind = data.get("type")
        if kind in ("department.create", "board.update"):
            detail = (
                "add a new department as a department part and name it newdept:<key>"
                if kind == "department.create"
                else "an agent part cannot change an existing board"
            )
            issues.append(_issue("type_not_allowed", key, step=index, detail=detail))
            return None, issues
        if kind == "agent.create":
            if "departmentId" in data or "departmentRef" in data:
                issues.append(_issue("department_in_step", key, step=index))
                return None, issues
            data["departmentId"] = str(
                department if isinstance(department, uuid.UUID) else PLACEHOLDER_DEPARTMENT_ID
            )
        ops.append(data)
    try:
        steps = parse_builder_operations(ops)
    except BuilderInvalid as exc:
        issues.append(_issue(exc.code, key, step=exc.step))
        return None, issues
    if is_board_only(steps):
        issues.append(_issue("missing_create", key))
        return None, issues
    if department is None or issues:
        return None, issues
    return AgentPart(key, department, steps), []


def _parse_change(
    key: str, item: Mapping[str, Any]
) -> tuple[ChangePart | None, list[SolutionIssue]]:
    """One change to an existing agent: a `CHANGE_TYPES` operation naming the
    agent by `agentId`."""
    issues = _unknown_fields(item, _CHANGE_FIELDS, key)
    raw = item.get("operation")
    if not isinstance(raw, Mapping):
        issues.append(_issue("missing_key", key, detail="a change needs its 'operation'"))
        return None, issues
    kind = raw.get("type")
    if kind not in CHANGE_TYPES:
        allowed = ", ".join(sorted(CHANGE_TYPES))
        issues.append(
            _issue(
                "type_not_allowed", key, detail=f"a change to an existing agent is one of {allowed}"
            )
        )
        return None, issues
    if "agentId" not in raw:
        issues.append(_issue("missing_key", key, detail="a change names its agent by 'agentId'"))
        return None, issues
    try:
        operation = parse_operations([dict(raw)])[0]
    except InvalidOperation:
        issues.append(
            _issue("invalid", key, detail=f"the {kind} operation does not match its schema")
        )
        return None, issues
    if issues:
        return None, issues
    return ChangePart(key, operation), []


def _parse_flow(raw: object) -> tuple[FlowPart | None, list[SolutionIssue]]:
    if not isinstance(raw, Mapping):
        return None, [_issue("invalid_flow", FLOW_PART)]
    issues = _unknown_fields(raw, _FLOW_FIELDS, FLOW_PART)
    spec = raw.get("spec")
    if not isinstance(spec, dict):
        return None, [*issues, _issue("invalid_flow", FLOW_PART)]
    stages = spec.get("stages")
    if isinstance(stages, list) and len(stages) > MAX_FLOW_STAGES:
        issues.append(_issue("too_many_stages", FLOW_PART))
    flow_id: uuid.UUID | None = None
    if raw.get("flowId") is not None:
        try:
            flow_id = uuid.UUID(str(raw["flowId"]))
        except ValueError:
            issues.append(_issue("flow_unknown", FLOW_PART))
    # `baseSemver` is the server's: read from the flow when the proposal is
    # made (`_check_flow`). Whatever the model sends is ignored.
    layout = raw.get("layout")
    if layout is not None and not isinstance(layout, dict):
        issues.append(_issue("invalid", FLOW_PART, detail="'layout' is an object"))
    raw_triggers = raw.get(TRIGGERS_KEY)
    triggers: list[dict[str, Any]] = []
    if raw_triggers is not None:
        if not isinstance(raw_triggers, list) or not all(
            isinstance(t, Mapping) for t in raw_triggers
        ):
            issues.append(_issue("invalid", FLOW_PART, detail="'triggers' is a list of objects"))
        elif len(raw_triggers) > MAX_FLOW_TRIGGERS:
            issues.append(_issue("too_many_triggers", FLOW_PART))
        else:
            triggers = [normalized(t) for t in raw_triggers]
    if issues:
        return None, issues
    return FlowPart(
        spec=copy.deepcopy(spec),
        flow_id=flow_id,
        layout=copy.deepcopy(layout) if isinstance(layout, dict) else None,
        triggers=triggers,
    ), []


# -- Verdicts -------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """Whether the person may apply one part, and if not, what it needs: a
    permission (`needs`, in a department when it is one), or other parts
    that will not be applied (`blocked_by`)."""

    key: str
    kind: str
    allowed: bool
    needs: str | None = None
    department_id: uuid.UUID | None = None
    department_name: str | None = None
    depends_on: list[str] = field(default_factory=list)
    blocked_by: list[str] = field(default_factory=list)
    #: A change applied but not published: the person may change the agent
    #: and not publish it (`agent_version:publish`), so it joins the working copy.
    unpublished: bool = False

    @property
    def message(self) -> str | None:
        if self.allowed and self.unpublished:
            return UNPUBLISHED_MESSAGE
        if self.needs is not None:
            where = f" in {self.department_name}" if self.department_name else ""
            return f"needs someone with {self.needs}{where}"
        if self.blocked_by:
            parts = ", ".join(f"'{key}'" for key in self.blocked_by)
            return f"needs the part {parts}, which is not applied"
        return None

    def as_json(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "allowed": self.allowed,
            "needs": self.needs,
            "departmentId": str(self.department_id) if self.department_id else None,
            "departmentName": self.department_name,
            "dependsOn": list(self.depends_on),
            "blockedBy": list(self.blocked_by),
            "unpublished": self.unpublished,
            "message": self.message,
        }

    def skipped_json(self) -> dict[str, Any]:
        out = self.as_json()
        out["part"] = out.pop("key")
        out.pop("unpublished", None)
        return out


async def tenant_row[Row: Base](
    db: AsyncSession, model: type[Row], row_id: uuid.UUID, tenant_id: uuid.UUID
) -> Row | None:
    """One row of the tenant by id, freshly read -- never another tenant's."""
    columns = model.__table__.c
    row: Row | None = (
        await db.execute(
            select(model)
            .where(columns.id == row_id, columns.tenant_id == tenant_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return row


async def _department_name(
    db: AsyncSession, department_id: uuid.UUID, tenant_id: uuid.UUID
) -> str | None:
    department = await tenant_row(db, m.Department, department_id, tenant_id)
    return department.name if department is not None else None


def department_namer(
    authority: Authority, scope: DepartmentScope, member_id: uuid.UUID
) -> SeesDepartment:
    """Whose names a refusal may give the person behind the Copilot: the
    departments `visible_department` would show them (tenant-wide read or
    their scope; a personal one only their own, or with tenant-wide
    `department:manage`). The rest are worded by id."""
    tenant_wide = tenant_wide_read(authority, perm(DEPARTMENT, VIEW))
    manage_all = tenant_wide_read(authority, perm(DEPARTMENT, MANAGE))

    def sees(department: m.Department) -> bool:
        return department_visible(
            department,
            scope=scope,
            tenant_wide=tenant_wide,
            member_id=member_id,
            manage_all=manage_all,
        )

    return sees


def agent_namer(
    db: AsyncSession, authority: Authority, scope: DepartmentScope, member_id: uuid.UUID
) -> SeesAgent:
    """Whose names a refusal may give the person behind the Copilot: the
    agents the agent list shows them (`visible_agent` on their scope or
    tenant-wide `agent:view`; one in a personal department only its owner or
    tenant-wide `department:manage`), archived ones included. The rest are
    worded by id."""
    tenant_wide = tenant_wide_read(authority, perm(AGENT, VIEW))
    manage_all = tenant_wide_read(authority, perm(DEPARTMENT, MANAGE))

    async def sees(agent: m.Agent) -> bool:
        found = await visible_agent(
            db,
            scope=scope,
            tenant_wide=tenant_wide,
            agent_id=agent.id,
            member_id=member_id,
            manage_all=manage_all,
            include_archived=True,
        )
        return found is not None

    return sees


def may_view_flows(authority: Authority) -> bool:
    """Who may see EVERY flow, those without an owner too: `flow:view` held
    tenant-wide in the sense of `tenant_wide_read` (the token floor or a
    built-in role), as `authz.flow_access.may_view_flow` reads it. A seat
    sees its departments' flows besides: ask `sees_flow` for one."""
    return tenant_wide_read(authority, perm(FLOW, VIEW))


async def sees_flow(
    db: AsyncSession,
    authority: Authority,
    scope: DepartmentScope,
    flow_id: uuid.UUID,
    tenant_id: uuid.UUID,
) -> bool:
    """May the person see the live flow `flow_id` -- read its spec, propose an
    edit of it, see its diff? `may_view_flow` by its owning department, as
    `GET /flows` lists it. False for a flow that is gone or archived."""
    flow = await tenant_row(db, m.Flow, flow_id, tenant_id)
    if flow is None or flow.archived_at is not None:
        return False
    return may_view_flow(authority, scope, await flow_department(db, flow))


async def named_department(
    db: AsyncSession,
    authority: Authority,
    scope: DepartmentScope,
    department_id: uuid.UUID | None,
    tenant_id: uuid.UUID,
) -> str | None:
    """A department's name for a verdict, only when the person may see it."""
    if department_id is None:
        return None
    if not (tenant_wide_read(authority, perm(DEPARTMENT, VIEW)) or scope.may_view(department_id)):
        return None
    return await _department_name(db, department_id, tenant_id)


async def flow_manage_refusals(
    db: AsyncSession,
    authority: Authority,
    scope: DepartmentScope,
    spec: Mapping[str, Any],
    flow_id: uuid.UUID | None,
    tenant_id: uuid.UUID,
) -> list[uuid.UUID | None]:
    """The departments where publishing `spec` (onto `flow_id`, for an edit)
    would refuse this person, as `POST /flows` asks it: management rights in
    the draft spec's owning department and, for an edit, in the one owning
    the flow now. Empty when they may publish it."""
    return [
        department_id
        for department_id in await part_departments(db, spec, flow_id, tenant_id)
        if not may_manage_flow(authority, scope, department_id)
    ]


def change_permission(operation: Operation) -> str:
    """The right a change needs in its agent's department, as its REST route
    asks it: a trigger `trigger:manage`; any other agent setting -- assigning a
    skill included (`POST /agents/{id}/skills`) -- the agent-write rule."""
    if operation.type == "trigger.create":
        return perm(TRIGGER, MANAGE)
    return perm(AGENT, MANAGE)


def may_change(
    authority: Authority, scope: DepartmentScope, operation: Operation, department_id: uuid.UUID
) -> bool:
    needed = change_permission(operation)
    if needed == perm(AGENT, MANAGE):
        return may_create_agent(authority, scope, department_id)
    return holds_in_department(authority, scope, needed, department_id)


async def solution_verdicts(
    db: AsyncSession,
    solution: Solution,
    *,
    tenant_id: uuid.UUID,
    authority: Authority,
    scope: DepartmentScope,
    include: Iterable[str] | None = None,
) -> dict[str, Verdict]:
    """Each part's verdict for this person, read now. A part not in `include`
    is not applied, so a part that depends on it is blocked by it."""
    included = set(solution.keys() if include is None else include)
    own: dict[str, Verdict] = {}
    for department in solution.departments:
        allowed = may_create_department(authority)
        own[department.key] = Verdict(
            department.key,
            "department",
            allowed,
            needs=None if allowed else perm(DEPARTMENT, MANAGE),
        )
    for agent in solution.agents:
        if isinstance(agent.department, uuid.UUID):
            allowed = may_create_agent(authority, scope, agent.department)
            own[agent.key] = Verdict(
                agent.key,
                "agent",
                allowed,
                needs=None if allowed else perm(AGENT, MANAGE),
                department_id=agent.department,
                department_name=await _department_name(db, agent.department, tenant_id),
            )
        else:
            # Nobody has a seat in a department that does not exist yet.
            allowed = may_create_agent(authority, scope, None)
            own[agent.key] = Verdict(
                agent.key,
                "agent",
                allowed,
                needs=None if allowed else perm(AGENT, MANAGE),
                depends_on=[agent.new_department or ""],
            )
    for change in solution.changes:
        live = await tenant_row(db, m.Agent, change.agent_id, tenant_id)
        if live is None or live.deleted_at is not None:
            # An agent gone since is not a permission: apply refuses it as unknown.
            own[change.key] = Verdict(change.key, "change", True)
            continue
        department_id = live.department_id
        allowed = may_change(authority, scope, change.operation, department_id)
        own[change.key] = Verdict(
            change.key,
            "change",
            allowed,
            needs=None if allowed else change_permission(change.operation),
            department_id=department_id,
            department_name=await _department_name(db, department_id, tenant_id),
            # Published as the person's own version only by who may publish.
            unpublished=change.operation.type in VERSIONED_CHANGE_TYPES
            and not holds_in_department(authority, scope, AGENT_VERSION_PUBLISH, department_id),
        )
    if solution.flow is not None:
        refused = await flow_manage_refusals(
            db, authority, scope, solution.flow.spec, solution.flow.flow_id, tenant_id
        )
        allowed = not refused
        where = refused[0] if refused else None
        own[FLOW_PART] = Verdict(
            FLOW_PART,
            "flow",
            allowed,
            needs=None if allowed else perm(FLOW, MANAGE),
            department_id=where,
            department_name=await named_department(db, authority, scope, where, tenant_id),
            depends_on=solution.flow.agent_keys(),
        )
    # Dependencies point backwards (departments <- agents <- flow): one pass
    # in apply order settles them.
    out: dict[str, Verdict] = {}
    for key in solution.keys():
        verdict = own[key]
        blocked = [
            dep
            for dep in verdict.depends_on
            if dep not in included or dep not in out or not out[dep].allowed
        ]
        if blocked:
            verdict = replace(verdict, allowed=False, blocked_by=blocked)
        out[key] = verdict
    return out


# -- Checks against the tenant --------------------------------------------------


async def _member_reach(
    db: AsyncSession, member: m.OrgMember, principal: Principal
) -> tuple[Authority, DepartmentScope]:
    authority = await authority_for_member(db, member, token_role=principal.role)
    scope = await scope_for_member(db, member, token_role=principal.role)
    return authority, scope


async def check_solution(
    db: AsyncSession,
    solution: Solution,
    *,
    principal: Principal,
    member: m.OrgMember,
    authority: Authority,
    scope: DepartmentScope,
) -> tuple[Solution, list[SolutionIssue], dict[str, Any], dict[str, Verdict]]:
    """Every issue of the parts against the tenant, as the builder and the
    flow dry run check them; the rule statuses the card shows (by part); and
    each part's verdict. Reads only. Returns the solution as it is stored:
    rules read, and the flow's `baseSemver` read from the flow it changes."""
    tenant_id = principal.tenant_id
    issues: list[SolutionIssue] = []
    rules: dict[str, Any] = {}
    sees_departments = tenant_wide_read(authority, perm(DEPARTMENT, VIEW))
    sees_agents = tenant_wide_read(authority, perm(AGENT, VIEW))
    for text in (solution.summary, solution.rationale):
        if carries_secret_value(text):
            issues.append(_issue("secret_value"))
    names: set[str] = set()
    planned: dict[str, m.Department] = {}
    for part in solution.departments:
        name = part.operation.name.strip().lower()
        if name in names:
            issues.append(_issue("department_exists", part.key, detail="two parts share the name"))
        names.add(name)
        if any(carries_secret_value(t) for t in operation_texts(part.operation)):
            issues.append(_issue("secret_value", part.key))
        try:
            await check_new_department_name(db, tenant_id=tenant_id, operation=part.operation)
        except BuilderInvalid as exc:
            issues.append(_issue(exc.code, part.key))
        planned[part.key] = planned_department(tenant_id, part.operation)
    agent_names: set[str] = set()
    for index, agent in enumerate(solution.agents):
        name = agent.create.name.strip().lower()
        if name in agent_names:
            issues.append(_issue("name_taken", agent.key, detail="two agent parts share the name"))
        agent_names.add(name)
        if isinstance(agent.department, uuid.UUID):
            department = await visible_department(
                db, scope=scope, tenant_wide=sees_departments, department_id=agent.department
            )
            if department is None or not scope.may_view(department.id):
                issues.append(_issue("department_unknown", agent.key))
                continue
            if department.kind == DEPARTMENT_KIND_PERSONAL:
                issues.append(_issue("department_personal", agent.key))
                continue
        else:
            department = planned[agent.new_department or ""]
        try:
            await check_selections(
                db, tenant_id=tenant_id, department=department, steps=agent.steps
            )
            await check_board_specs(tenant_id, agent.steps, board_only=False)
            read, rule_result = await read_rules(
                db, tenant_id=tenant_id, department=department, steps=agent.steps
            )
        except BuilderInvalid as exc:
            issues.append(_issue(exc.code, agent.key, step=exc.step))
            continue
        # Stored as the card shows them: free text read, "selbstständig" filled.
        solution.agents[index] = AgentPart(agent.key, agent.department, read)
        if rule_result:
            rules[agent.key] = rule_result
    for index, change in enumerate(solution.changes):
        found = await _check_change(
            db, change, tenant_id=tenant_id, scope=scope, sees_agents=sees_agents
        )
        if isinstance(found, SolutionIssue):
            issues.append(found)
            continue
        operation, rule_result = found
        solution.changes[index] = ChangePart(change.key, operation)
        if rule_result:
            rules[change.key] = rule_result
    verdicts = await solution_verdicts(
        db, solution, tenant_id=tenant_id, authority=authority, scope=scope
    )
    if solution.flow is not None:
        flow_issues, base = await _check_flow(
            db,
            solution,
            principal=principal,
            member=member,
            verdicts=verdicts,
            authority=authority,
            scope=scope,
            sees_department=department_namer(authority, scope, member.id),
            sees_agent=agent_namer(db, authority, scope, member.id),
        )
        issues += flow_issues
        solution = replace(solution, flow=replace(solution.flow, base_semver=base))
    return solution, issues, rules, verdicts


def _one_right_off(entry: Mapping[str, Any]) -> bool:
    """Whether an entry, also a switched-off one, leaves out one of reading and changing. An
    entry with both off is only one that is off."""
    off = [right for right in ("read", "modify") if entry.get(right, True) is not True]
    return len(off) == 1 and any(entry.get(right) is True for right in ("read", "modify"))


def merged_systems(
    held: Mapping[str, Any] | None, narrowing: Mapping[str, Any]
) -> dict[str, Any] | str:
    """The agent's narrowing (`held`) with the systems a change names switched on or off, and
    everything else as it was: what the card does not name stays. Or why it cannot be: the
    change says more than on and off, the agent has a limit from before rules, which is not
    written again (`guardrails.assignment`), or the login of a system that was off would come
    into use without the card naming it."""
    tools = narrowing.get("tools", {})
    if not narrowing.keys() <= {"tools"} or not (
        isinstance(tools, dict)
        and all(is_system_entry(entry, may_be_off=True) for entry in tools.values())
    ):
        return "system_not_shown"
    kept = dict(held or {})
    stored = kept.get("tools")
    entries = dict(stored) if isinstance(stored, dict) else {}
    for entry in entries.values():
        if isinstance(entry, dict) and (
            any(value for key, value in entry.items() if key not in ASSIGNMENT_KEYS)
            or guardrail_fields(entry)
            or _one_right_off(entry)
        ):
            return "system_limits_held"
    for name, entry in tools.items():
        was = entries.get(name)
        was = was if isinstance(was, dict) else {}
        logins = {key: was[key] for key in LOGIN_KEYS if was.get(key)}
        if logins and entry["enabled"] and not was.get("enabled"):
            return "system_login_held"
        entries[name] = {**entry, **logins}
    return {**kept, "tools": entries}


def _named_systems(operation: Operation) -> frozenset[str] | None:
    """The systems a change names; None for one that is not about systems."""
    if not isinstance(operation, AgentNarrowingSet):
        return None
    return frozenset(operation.narrowing.get("tools", {}))


async def _change_data(
    db: AsyncSession, change: ChangePart, tenant_id: uuid.UUID
) -> dict[str, Any]:
    """The change as it is applied: of an agent's systems, merged into what it has now."""
    operation = change.operation
    if isinstance(operation, AgentNarrowingSet):
        agent = await db.scalar(
            select(m.Agent)
            .where(m.Agent.tenant_id == tenant_id, m.Agent.id == change.agent_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if agent is None:
            raise _PartFailed(change.key, "agent_unknown")
        merged = merged_systems(agent.narrowing, operation.narrowing)
        if isinstance(merged, str):
            raise _PartFailed(change.key, merged)
        operation = operation.model_copy(update={"narrowing": merged})
    return operation_data(operation)


async def _check_change(
    db: AsyncSession,
    change: ChangePart,
    *,
    tenant_id: uuid.UUID,
    scope: DepartmentScope,
    sees_agents: bool,
    read_guardrails: bool = True,
) -> SolutionIssue | tuple[Operation, dict[str, Any]]:
    """A change to an existing agent: one the member may see, not a personal
    one, choosing only what the builder lets them choose. Returns the change
    as it is stored (a guardrails change with its rules read, and their
    statuses: `proposals.read_operation_rules`), or the issue. Apply runs it
    again without reading the rules a second time (`read_guardrails`)."""
    operation = change.operation
    agent = await visible_agent(db, scope=scope, tenant_wide=sees_agents, agent_id=change.agent_id)
    if agent is None:
        return _issue("agent_unknown", change.key)
    try:
        await refuse_personal_agent(db, operation)
    except InvalidOperation:
        return _issue("personal_agent", change.key)
    if any(carries_secret_value(text) for text in operation_texts(operation)):
        return _issue("secret_value", change.key)
    if isinstance(operation, AgentModelSwitch):
        if operation.modelConfigId not in await chat_enabled_model_ids(db, tenant_id=tenant_id):
            return _issue("model_not_allowed", change.key)
    if isinstance(operation, AgentSkillAssign):
        current = await db.scalar(
            select(func.count())
            .select_from(m.Skill)
            .where(
                m.Skill.tenant_id == tenant_id,
                m.Skill.deleted_at.is_(None),
                m.Skill.current_version_id == operation.skillVersionId,
            )
        )
        if not current:
            return _issue("skill_not_allowed", change.key)
    if isinstance(operation, AgentNarrowingSet):
        merged = merged_systems(agent.narrowing, operation.narrowing)
        if isinstance(merged, str):
            return _issue(merged, change.key)
        department = await tenant_row(db, m.Department, agent.department_id, tenant_id)
        tools = operation.narrowing.get("tools", {})
        systems = (
            await usable_systems(db, tenant_id=tenant_id, department=department)
            if department is not None
            else frozenset()
        )
        if not isinstance(tools, dict) or any(name not in systems for name in tools):
            return _issue("connection_not_allowed", change.key)
    if isinstance(operation, AgentGuardrailsSet) and read_guardrails:
        try:
            (read,), result = await read_operation_rules(db, tenant_id, [operation])
        except InvalidOperation as exc:
            return _issue(exc.reason or "invalid", change.key)
        return read, result
    return operation, {}


async def _check_flow(
    db: AsyncSession,
    solution: Solution,
    *,
    principal: Principal,
    member: m.OrgMember,
    verdicts: Mapping[str, Verdict],
    authority: Authority,
    scope: DepartmentScope,
    sees_department: SeesDepartment,
    sees_agent: SeesAgent,
) -> tuple[list[SolutionIssue], str | None]:
    """The flow dry run (`validate_flow_spec`) with the agent parts as its
    placeholders, and the flow it changes. That the person may not create a
    placeholder's agent is that part's verdict, not an issue of the flow.
    Also returns the semver of the changed flow's current version: the base
    the draft is an edit of, so the editor can tell when somebody published
    since. The server's reading, never the model's. Only who may see the
    flow (`may_view_flow` by its owning department, as `GET /flows` lists
    it) may edit it: the card would show the flow's stages."""
    flow = solution.flow
    assert flow is not None
    issues: list[SolutionIssue] = []
    base: str | None = None
    if any(
        carries_secret_value(text) for text in (*leaf_texts(flow.spec), *leaf_texts(flow.triggers))
    ):
        issues.append(_issue("secret_value", FLOW_PART))
    if flow.flow_id is not None:
        existing = await tenant_row(db, m.Flow, flow.flow_id, principal.tenant_id)
        if existing is None or existing.archived_at is not None:
            # Gone, or never there: the same answer whoever asks, so it
            # tells nobody about a flow they may not see.
            issues.append(
                _issue(
                    "flow_unknown" if may_view_flows(authority) else "flow_not_visible", FLOW_PART
                )
            )
        elif not may_view_flow(authority, scope, await flow_department(db, existing)):
            issues.append(_issue("flow_not_visible", FLOW_PART))
        elif existing.current_version_id is not None:
            current = await tenant_row(
                db, m.FlowVersion, existing.current_version_id, principal.tenant_id
            )
            base = current.semver if current is not None else None
    found = await validate_flow_spec(
        db,
        flow.spec,
        principal=principal,
        member=member,
        extra_agents={agent.key: agent.department for agent in solution.agents},
        sees_department=sees_department,
        sees_agent=sees_agent,
    )
    # Where a handoff goes must be able to receive it, like an approval's.
    found += await handoff_department_issues(
        db, flow.spec, principal.tenant_id, sees_department=sees_department
    )
    for issue in found:
        if issue.code == AGENT_NOT_STARTABLE and _is_withheld(issue, verdicts):
            continue
        issues.append(_flow_issue(issue))
    return issues, base


def _is_withheld(issue: FlowIssue, verdicts: Mapping[str, Verdict]) -> bool:
    """A placeholder the person may not create: its part's verdict says so."""
    ref = issue.ref or ""
    if not ref.startswith(NEW_AGENT_PREFIX):
        return False
    verdict = verdicts.get(ref.removeprefix(NEW_AGENT_PREFIX))
    return verdict is not None and not verdict.allowed


def _flow_issue(issue: FlowIssue) -> SolutionIssue:
    where = f"part 'flow', stage '{issue.stage_id}'" if issue.stage_id else "part 'flow'"
    return SolutionIssue(
        issue.code,
        f"{where}: {issue.code}: {issue.message} ({_hint(issue.code)})",
        FLOW_PART,
        stage_id=issue.stage_id,
    )


# -- Storage --------------------------------------------------------------------


def _stored_parts(solution: Solution) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The proposal's steps, in order, and the part map that says which
    steps are which part."""
    rows: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    for department in solution.departments:
        parts.append({"key": department.key, "kind": "department", "ordinals": [len(rows)]})
        rows.append(operation_data(department.operation))
    for agent in solution.agents:
        start = len(rows)
        rows += [builder_operation_data(step) for step in agent.steps]
        parts.append(
            {
                "key": agent.key,
                "kind": "agent",
                "department": str(agent.department),
                "ordinals": list(range(start, len(rows))),
            }
        )
    for change in solution.changes:
        parts.append({"key": change.key, "kind": "change", "ordinals": [len(rows)]})
        rows.append(operation_data(change.operation))
    return rows, parts


async def load_solution(db: AsyncSession, proposal: CopilotProposal) -> Solution:
    """The stored solution, validated again as when it was proposed: a stored
    row is never trusted to still be one."""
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
    configs = [dict(row.configuration) for row in rows]
    result = proposal.result or {}
    payload: dict[str, Any] = {
        "summary": result.get("summary"),
        "rationale": result.get("rationale"),
        "departments": [],
        "agents": [],
        "agentChanges": [],
    }
    try:
        for part in result.get("parts") or []:
            steps = [configs[i] for i in part["ordinals"]]
            if part["kind"] == "department":
                (data,) = steps
                if data.get("type") != "department.create":
                    raise SolutionInvalid("invalid")
                payload["departments"].append(
                    {"key": part["key"], **{k: v for k, v in data.items() if k != "type"}}
                )
            elif part["kind"] == "agent":
                department = str(part["department"])
                expected = (
                    str(PLACEHOLDER_DEPARTMENT_ID)
                    if department.startswith(NEW_DEPARTMENT_PREFIX)
                    else department
                )
                ops = []
                for data in steps:
                    data = dict(data)
                    if data.get("type") == "agent.create":
                        if data.pop("departmentId", None) != expected:
                            raise SolutionInvalid("invalid")
                    ops.append(data)
                payload["agents"].append(
                    {"key": part["key"], "department": department, "operations": ops}
                )
            elif part["kind"] == "change":
                (data,) = steps
                payload["agentChanges"].append({"key": part["key"], "operation": data})
            else:
                raise SolutionInvalid("invalid")
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        if isinstance(exc, SolutionInvalid):
            raise
        raise SolutionInvalid("invalid") from None
    if len(configs) != sum(len(p.get("ordinals") or []) for p in result.get("parts") or []):
        raise SolutionInvalid("invalid")
    stored_flow = result.get("flow")
    if isinstance(stored_flow, dict):
        payload["flow"] = stored_flow
    solution = parse_solution(payload)
    if solution.flow is not None and isinstance(stored_flow, dict):
        # The base the server read when the proposal was made (`_check_flow`).
        base = stored_flow.get("baseSemver")
        solution = replace(
            solution,
            flow=replace(solution.flow, base_semver=base if isinstance(base, str) else None),
        )
    return solution


def flow_draft(proposal: CopilotProposal) -> dict[str, Any] | None:
    """The applied solution's flow draft for the editor -- resolved, never
    holding a placeholder -- or None when none was stored."""
    draft = (proposal.result or {}).get("flowDraft")
    return draft if isinstance(draft, dict) else None


def flow_draft_expires_at(proposal: CopilotProposal) -> dt.datetime | None:
    """When the applied solution's flow draft is gone: its own expiry,
    stored on apply (`FLOW_DRAFT_LIFETIME`); the proposal's when none was."""
    raw = (proposal.result or {}).get("flowDraftExpiresAt")
    if isinstance(raw, str):
        try:
            return dt.datetime.fromisoformat(raw)
        except ValueError:
            pass
    return proposal.expires_at


async def lock_solution(
    db: AsyncSession, proposal_id: uuid.UUID, tenant_id: uuid.UUID
) -> CopilotProposal | None:
    """The tenant's solution row, locked and freshly read: a second click
    waits here and then sees the first one's outcome. Another tenant's row is
    never locked."""
    return (
        await db.execute(
            select(CopilotProposal)
            .where(
                CopilotProposal.id == proposal_id,
                CopilotProposal.tenant_id == tenant_id,
                CopilotProposal.kind == SOLUTION_KIND,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def create_solution_proposal(
    db: AsyncSession,
    *,
    principal: Principal,
    member: m.OrgMember,
    session_id: uuid.UUID,
    payload: object,
    now: dt.datetime,
    run_id: uuid.UUID | None = None,
) -> CopilotProposal:
    """Validate and store one solution for `member`'s chat (the live token
    in `principal`), superseding the chat's open one. Refused with
    `SolutionInvalid` and its issues before anything is written."""
    solution = parse_solution(payload)
    authority, scope = await _member_reach(db, member, principal)
    solution, issues, rules, verdicts = await check_solution(
        db, solution, principal=principal, member=member, authority=authority, scope=scope
    )
    if issues:
        raise SolutionInvalid("invalid", issues)
    trigger_refusals: list[str | None] = []
    if solution.flow is not None and solution.flow.triggers:
        trigger_refusals = await check_triggers(
            db,
            solution.flow.triggers,
            tenant_id=principal.tenant_id,
            member_id=member.id,
            flow_id=solution.flow.flow_id,
            spec=solution.flow.spec,
            agent_keys=[agent.key for agent in solution.agents],
        )
    # A builder request awaiting approval in this chat is not replaced, as
    # the builder itself refuses: the person waits for the decision.
    try:
        expired_requests = await settle_waiting_requests(
            db, tenant_id=principal.tenant_id, session_id=session_id, now=now
        )
    except BuilderInvalid as exc:
        if exc.code == "awaiting_approval":
            raise SolutionInvalid(exc.code, [_issue(exc.code)]) from None
        raise SolutionInvalid("superseded_concurrently") from None
    rows, parts = _stored_parts(solution)
    result: dict[str, Any] = {
        "summary": solution.summary,
        "rationale": solution.rationale,
        "parts": parts,
        "verdicts": [verdict.as_json() for verdict in verdicts.values()],
    }
    if solution.flow is not None:
        result["flow"] = solution.flow.as_json()
    if trigger_refusals:
        result[TRIGGER_REFUSALS_KEY] = trigger_refusals
    if rules:
        result["rules"] = rules
    in_session = (
        CopilotProposal.tenant_id == principal.tenant_id,
        # Either card kind: a solution replaces an open builder draft too, so
        # only the latest card stays open (`create_builder_proposal` likewise).
        CopilotProposal.kind.in_(CARD_KINDS),
        CopilotProposal.session_id == session_id,
        CopilotProposal.status == "draft",
    )
    # Like the builder's: never WAIT on a row somebody holds (an apply under
    # way) from inside a Copilot run; a draft held elsewhere is a concurrent
    # change in this chat.
    drafts = (
        (
            await db.execute(
                select(CopilotProposal)
                .where(*in_session)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    open_ids = set((await db.execute(select(CopilotProposal.id).where(*in_session))).scalars())
    if open_ids - {row.id for row in drafts}:
        raise SolutionInvalid("superseded_concurrently")
    superseded: list[str] = []
    replaced: list[CopilotProposal] = []
    async with db.begin_nested():
        for row in drafts:
            if expire_if_due(row, now=now):
                continue
            row.status = "superseded"
            row.revision += 1
            superseded.append(str(row.id))
            replaced.append(row)
        proposal = CopilotProposal(
            tenant_id=principal.tenant_id,
            created_by=member.subject,
            kind=SOLUTION_KIND,
            session_id=session_id,
            run_id=run_id,
            expires_at=now + PROPOSAL_LIFETIME,
            status="draft",
            result=result,
        )
        db.add(proposal)
        await db.flush()
        for ordinal, data in enumerate(rows):
            db.add(
                CopilotOperation(
                    tenant_id=principal.tenant_id,
                    proposal_id=proposal.id,
                    ordinal=ordinal,
                    operation_type=operation_label(str(data["type"])),
                    configuration=data,
                )
            )
        await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="agent",
        actor_id=await agent_of_chat(db, session_id),
        category="copilot",
        action="proposal.created",
        resource={
            "proposal_id": str(proposal.id),
            "kind": SOLUTION_KIND,
            "parts": solution.keys(),
            "operation_count": len(rows),
            "superseded": superseded,
            "member_id": str(member.id),
            # The parts' keys are the model's own words: by these the log tells whose.
            "chat_session_id": str(session_id),
            **({"run_id": str(run_id)} if run_id is not None else {}),
        },
        originating_operator=member.subject,
    )
    # A replaced card and an expired request collapse live, once this commits.
    for row in [*replaced, *expired_requests]:
        await announce_card(db, row)
    return proposal


# -- Apply ----------------------------------------------------------------------


class _PartFailed(Exception):
    def __init__(
        self, part: str, code: str, *, step: int | None = None, reason: str | None = None
    ) -> None:
        super().__init__(f"solution part {part} failed: {code}")
        self.part = part
        self.code = code
        self.step = step
        self.reason = reason
        self.issues: list[SolutionIssue] = []


async def _remember(
    db: AsyncSession, proposal: CopilotProposal, failed: _PartFailed
) -> SolutionInvalid:
    """Keep the refusal on the proposal for the card (codes, keys, stage ids)."""
    kept = {k: v for k, v in (proposal.result or {}).items() if k not in _REFUSAL_KEYS}
    proposal.result = {**kept, "refusal": failed.code, "failedPart": failed.part}
    if failed.step is not None:
        proposal.result["failedStep"] = failed.step
    if failed.reason is not None:
        proposal.result["failedReason"] = failed.reason
    if failed.issues:
        proposal.result["issues"] = [issue.as_json() for issue in failed.issues]
    await db.flush()
    issues = failed.issues or [_issue(failed.code, failed.part, step=failed.step)]
    return SolutionInvalid(failed.code, issues)


def resolve_flow_spec(spec: dict[str, Any], agents: Mapping[str, uuid.UUID]) -> dict[str, Any]:
    """A copy of `spec` with every `new:<key>` replaced by the created
    agent's id. A key without one stays -- the caller refuses such a spec."""
    out = copy.deepcopy(spec)
    for body in _agent_bodies(out):
        ref = body.get("agent_id")
        if isinstance(ref, str) and ref.startswith(NEW_AGENT_PREFIX):
            created = agents.get(ref.removeprefix(NEW_AGENT_PREFIX))
            if created is not None:
                body["agent_id"] = str(created)
    return out


async def apply_solution(
    db: AsyncSession,
    *,
    principal: Principal,
    member: m.OrgMember,
    proposal_id: uuid.UUID,
    include: list[str] | None,
    now: dt.datetime,
) -> dict[str, Any]:
    """The person's apply of their own solution: every included part they
    may apply, in order (departments, agents, changes, flow), in one
    savepoint. A part they may not apply, or one that needs a part that is
    not applied, is skipped and reported. Single-use. Returns
    `{created: {departments, agents, changes}, skipped: [...], flowDraftId}`."""
    proposal = await lock_solution(db, proposal_id, member.tenant_id)
    if proposal is None or not await owned_by(db, proposal, member):
        raise SolutionInvalid("not_found")
    if expire_if_due(proposal, now=now):
        await db.flush()
        raise SolutionInvalid("expired")
    if proposal.status == "expired":
        raise SolutionInvalid("expired")
    if proposal.status == "applied":
        raise SolutionInvalid("already_applied")
    if proposal.status != "draft":
        raise SolutionInvalid("not_open")
    if await is_blocked(db, proposal):
        raise SolutionInvalid("system_blocked")
    solution = await load_solution(db, proposal)
    keys = solution.keys()
    chosen = list(keys) if include is None else list(dict.fromkeys(include))
    unknown = [key for key in chosen if key not in keys]
    if unknown:
        raise SolutionInvalid(
            "unknown_part",
            [_issue("unknown_part", key, detail="no part has this key") for key in unknown],
        )
    authority, scope = await _member_reach(db, member, principal)
    verdicts = await solution_verdicts(
        db, solution, tenant_id=proposal.tenant_id, authority=authority, scope=scope, include=chosen
    )
    applying = {key for key in chosen if verdicts[key].allowed}
    skipped = [
        verdicts[key].skipped_json() for key in keys if key in chosen and key not in applying
    ]
    if not applying:
        raise SolutionInvalid(
            "nothing_to_apply",
            [_issue("nothing_to_apply", None, detail="no included part may be applied")],
        )
    tenant_id = proposal.tenant_id
    try:
        await _precheck(
            db,
            solution,
            applying,
            tenant_id=tenant_id,
            authority=authority,
            scope=scope,
            member_id=member.id,
        )
    except _PartFailed as failed:
        raise await _remember(db, proposal, failed) from None
    db.info.pop(AWAITING_PUBLISH_KEY, None)
    created_departments: dict[str, uuid.UUID] = {}
    created_agents: dict[str, uuid.UUID] = {}
    changed: list[str] = []
    unpublished: list[dict[str, Any]] = []
    notices: dict[str, list[str]] = {}
    draft: dict[str, Any] | None = None
    triggers: list[dict[str, Any]] = []
    current = keys[0]
    try:
        async with db.begin_nested():
            for department in solution.departments:
                if department.key not in applying:
                    continue
                current = department.key
                created = await _apply_part(
                    db,
                    department.key,
                    tenant_id=tenant_id,
                    data=operation_data(department.operation),
                    member=member,
                    publish=False,
                )
                if created is None:
                    raise _PartFailed(department.key, "step_failed")
                created_departments[department.key] = created
            for agent in solution.agents:
                if agent.key not in applying:
                    continue
                current = agent.key
                department_id = (
                    agent.department
                    if isinstance(agent.department, uuid.UUID)
                    else created_departments[agent.new_department or ""]
                )
                applied = await _apply_agent(
                    db, agent, department_id=department_id, tenant_id=tenant_id, member=member
                )
                created_agents[agent.key] = applied.agent_id
                if applied.notices:
                    notices[agent.key] = applied.notices
            for change in solution.changes:
                if change.key not in applying:
                    continue
                current = change.key
                draft_only = verdicts[change.key].unpublished
                await _apply_part(
                    db,
                    change.key,
                    tenant_id=tenant_id,
                    data=await _change_data(db, change, tenant_id),
                    systems=_named_systems(change.operation),
                    member=member,
                    # Who may not publish leaves the change in the working
                    # copy, for somebody who may to publish.
                    publish=not draft_only,
                )
                changed.append(change.key)
                if draft_only:
                    unpublished.append(
                        {
                            "part": change.key,
                            "needs": AGENT_VERSION_PUBLISH,
                            "message": UNPUBLISHED_MESSAGE,
                        }
                    )
            if solution.flow is not None and FLOW_PART in applying:
                current = FLOW_PART
                spec = resolve_flow_spec(solution.flow.spec, created_agents)
                found = await validate_flow_spec(
                    db,
                    spec,
                    principal=principal,
                    member=member,
                    extra_agents=None,
                    sees_department=department_namer(authority, scope, member.id),
                    sees_agent=agent_namer(db, authority, scope, member.id),
                )
                held = await _awaiting_hire(db, found, created_agents.values(), tenant_id=tenant_id)
                if held:
                    # The hire gate holds a new agent (Ruling A11): the flow
                    # cannot be published until it is approved, but a draft
                    # may wait for that -- the editor says so on publish.
                    found = [issue for issue in found if issue not in held]
                    notices[FLOW_PART] = [FLOW_AGENT_AWAITING_HIRE]
                if found:
                    refused = _PartFailed(FLOW_PART, "flow_invalid")
                    refused.issues = [_flow_issue(issue) for issue in found]
                    raise refused
                draft = {**solution.flow.as_json(), "spec": spec}
                if solution.flow.triggers:
                    # Switched off; a new flow's wait for its first publish.
                    stored = (proposal.result or {}).get(TRIGGER_REFUSALS_KEY)
                    triggers, waiting = await apply_triggers(
                        db,
                        solution.flow.triggers,
                        stored if isinstance(stored, list) else [],
                        tenant_id=tenant_id,
                        member_id=member.id,
                        flow_id=solution.flow.flow_id,
                        created_agents=created_agents,
                        authority=authority,
                        scope=scope,
                        departments=await part_departments(
                            db, solution.flow.spec, solution.flow.flow_id, tenant_id
                        ),
                    )
                    draft[TRIGGERS_KEY] = waiting
    except _PartFailed as failed:
        db.info.pop(AWAITING_PUBLISH_KEY, None)
        raise await _remember(db, proposal, failed) from None
    except SQLAlchemyError:
        db.info.pop(AWAITING_PUBLISH_KEY, None)
        # The savepoint itself refused on release: the last part is to blame.
        raise await _remember(db, proposal, _PartFailed(current, "step_failed")) from None
    awaiting = [str(agent_id) for agent_id in db.info.pop(AWAITING_PUBLISH_KEY, None) or ()]
    for agent_id in created_agents.values():
        hired = await tenant_row(db, m.Agent, agent_id, tenant_id)
        if hired is not None and hired.status == "pending_approval":
            # The tenant's hire gate held it, as in the builder (Ruling A11).
            await create_hire_request(db, agent=hired)
    outcome: dict[str, Any] = {
        "created": {
            "departments": {k: str(v) for k, v in created_departments.items()},
            "agents": {k: str(v) for k, v in created_agents.items()},
            "changes": changed,
        },
        "skipped": skipped,
        "unpublished": unpublished,
        "flowDraftId": str(proposal.id) if draft is not None else None,
    }
    if triggers:
        outcome["triggers"] = triggers
    kept = {k: v for k, v in (proposal.result or {}).items() if k not in _REFUSAL_KEYS}
    proposal.result = {**kept, "applied": outcome}
    if draft is not None:
        proposal.result["flowDraft"] = draft
        proposal.result["flowDraftExpiresAt"] = (now + FLOW_DRAFT_LIFETIME).isoformat()
    if notices:
        proposal.result["notices"] = notices
    if awaiting:
        proposal.result["awaitingPublish"] = awaiting
    proposal.status = "applied"
    proposal.applied_by = member.subject
    proposal.revision += 1
    await db.flush()
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type="operator",
        actor_id=member.id,
        category="copilot",
        action="solution.applied",
        resource={
            "proposal_id": str(proposal.id),
            "chat_session_id": str(proposal.session_id) if proposal.session_id else None,
            # Without the keys, which are Oscar's words, for whoever may not read those.
            "department_ids": list(outcome["created"]["departments"].values()),
            "agent_ids": list(outcome["created"]["agents"].values()),
            "departments": outcome["created"]["departments"],
            "agents": outcome["created"]["agents"],
            "changes": changed,
            "skipped": [entry["part"] for entry in skipped],
            "flow_draft": draft is not None,
            "applied_by": member.subject,
            "applied_by_member_id": str(member.id),
        },
        principal=principal,
    )
    return outcome


async def _awaiting_hire(
    db: AsyncSession,
    issues: list[FlowIssue],
    created: Iterable[uuid.UUID],
    *,
    tenant_id: uuid.UUID,
) -> list[FlowIssue]:
    """The issues that only say a just-created agent awaits hire approval."""
    pending: set[str] = set()
    for agent_id in created:
        agent = await tenant_row(db, m.Agent, agent_id, tenant_id)
        if agent is not None and agent.status == "pending_approval":
            pending.add(str(agent_id))
    return [issue for issue in issues if issue.code == AGENT_NOT_STARTABLE and issue.ref in pending]


async def _precheck(
    db: AsyncSession,
    solution: Solution,
    applying: set[str],
    *,
    tenant_id: uuid.UUID,
    authority: Authority,
    scope: DepartmentScope,
    member_id: uuid.UUID,
) -> None:
    """What the world must still allow, checked again before anything lands
    (the builder's apply-time checks): new department names still free, each
    agent's department still there and its selections still usable, the
    changed agents still there and their changes' choices still allowed
    (`_check_change`), and the flow's (`_precheck_flow`). Agent names are
    locked in one sorted order, so two applies naming the same agents never
    wait on each other in a cycle."""
    planned = {
        part.key: planned_department(tenant_id, part.operation) for part in solution.departments
    }
    for part in solution.departments:
        if part.key in applying:
            try:
                await check_new_department_name(db, tenant_id=tenant_id, operation=part.operation)
            except BuilderInvalid as exc:
                raise _PartFailed(part.key, exc.code) from None
    agents = [agent for agent in solution.agents if agent.key in applying]
    for name in sorted({agent.create.name.strip().lower() for agent in agents}):
        await lock_agent_name(db, tenant_id=tenant_id, name=name)
    for agent in agents:
        if isinstance(agent.department, uuid.UUID):
            department = await tenant_row(db, m.Department, agent.department, tenant_id)
            if (
                department is None
                or department.deleted_at is not None
                or department.kind == DEPARTMENT_KIND_PERSONAL
            ):
                raise _PartFailed(agent.key, "department_unknown")
        else:
            department = planned[agent.new_department or ""]
        try:
            await check_selections(
                db, tenant_id=tenant_id, department=department, steps=agent.steps
            )
            await check_board_specs(tenant_id, agent.steps, board_only=False)
        except BuilderInvalid as exc:
            raise _PartFailed(agent.key, exc.code, step=exc.step) from None
    sees_agents = tenant_wide_read(authority, perm(AGENT, VIEW))
    for change in solution.changes:
        if change.key not in applying:
            continue
        live = await tenant_row(db, m.Agent, change.agent_id, tenant_id)
        if live is None or live.deleted_at is not None:
            raise _PartFailed(change.key, "agent_unknown")
        found = await _check_change(
            db,
            change,
            tenant_id=tenant_id,
            scope=scope,
            sees_agents=sees_agents,
            read_guardrails=False,
        )
        if isinstance(found, SolutionIssue):
            raise _PartFailed(change.key, found.code)
    if solution.flow is not None and FLOW_PART in applying:
        await _precheck_flow(
            db,
            solution.flow,
            tenant_id=tenant_id,
            sees_department=department_namer(authority, scope, member_id),
        )


async def _precheck_flow(
    db: AsyncSession,
    flow: FlowPart,
    *,
    tenant_id: uuid.UUID,
    sees_department: SeesDepartment,
) -> None:
    """The flow part's world, as it was proposed against: the flow an edit
    changes is still there and not archived, and every handoff still goes to
    a department that can receive it. The spec itself is validated again with
    the created agents' ids once they exist."""
    if flow.flow_id is not None:
        existing = await tenant_row(db, m.Flow, flow.flow_id, tenant_id)
        if existing is None or existing.archived_at is not None:
            failed = _PartFailed(FLOW_PART, "flow_unknown")
            failed.issues = [
                _issue(
                    "flow_unknown",
                    FLOW_PART,
                    detail="the flow this solution changes was archived or removed since",
                )
            ]
            raise failed
    found = await handoff_department_issues(
        db, flow.spec, tenant_id, sees_department=sees_department
    )
    if found:
        failed = _PartFailed(FLOW_PART, "flow_invalid")
        failed.issues = [_flow_issue(issue) for issue in found]
        raise failed


async def _apply_part(
    db: AsyncSession,
    key: str,
    *,
    tenant_id: uuid.UUID,
    data: dict[str, Any],
    member: m.OrgMember,
    publish: bool,
    systems: frozenset[str] | None = None,
) -> uuid.UUID | None:
    """One department or change, as the person: a change to an existing agent
    is published as theirs, or joins that agent's pending draft. `systems`: those a
    change of systems names."""
    try:
        return await apply_operation(
            db,
            tenant_id=tenant_id,
            data=data,
            actor_member_id=member.id,
            publish=publish,
            systems=systems,
        )
    except (InvalidOperation, ValueError, SQLAlchemyError) as exc:
        reason = exc.reason if isinstance(exc, InvalidOperation) else None
        raise _PartFailed(key, "step_failed", reason=reason) from exc


async def _apply_agent(
    db: AsyncSession,
    agent: AgentPart,
    *,
    department_id: uuid.UUID,
    tenant_id: uuid.UUID,
    member: m.OrgMember,
) -> AppliedAgent:
    """One agent part through the builder's own apply (`apply_agent_steps`),
    in the department it goes into -- the one this apply created for a
    `newdept:` part."""
    steps = [
        BuilderStep(
            operation=step.operation.model_copy(update={"departmentId": department_id}),
            ref=step.ref,
        )
        if isinstance(step.operation, AgentCreate)
        else step
        for step in agent.steps
    ]
    try:
        return await apply_agent_steps(
            db, tenant_id=tenant_id, steps=steps, bases={}, applied_by_member=member.id
        )
    except StepFailed as exc:
        cause = exc.__cause__
        reason = cause.reason if isinstance(cause, InvalidOperation) else None
        raise _PartFailed(agent.key, "step_failed", step=exc.step, reason=reason) from exc
