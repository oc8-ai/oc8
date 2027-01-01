"""Executors for the agent builder's tools (Copilot Agent Builder §3.1).

Same seam as the dot tools (oc8.copilot.tools): Copilot only, and every call
resolves the member behind the run's chat and acts as them. On top of that the
web door only -- the card is a web surface (Ruling A7) -- and the session's own
member only.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.control_tools import (
    BUILDER_OPTIONS,
    BUILDER_TOOL_NAMES,
    CHECK_FLOW,
    ENTER_AGENT_MODE,
    FIND_TEMPLATES,
    GUARDRAIL_SETUP,
    PROPOSE_BOARD,
    PROPOSE_SOLUTION,
    SOLUTION_OPTIONS,
    ControlOutcome,
    _acting_token_role,
    _resolve_agent_actor,
)
from oc8.agent.harness.prompts import resolve_timezone
from oc8.agent.harness.stages.c_spill import SPILL_THRESHOLD_CHARS
from oc8.agents.repo import visible_agents
from oc8.auth.principal import Principal
from oc8.authz.authority import Authority, authority_for_member, tenant_wide_read
from oc8.authz.permissions import AGENT as AGENT_RESOURCE
from oc8.authz.permissions import DEPARTMENT, VIEW, perm
from oc8.authz.scope import AgentActor, may_create_agent, may_create_department
from oc8.boards.repo import visible_boards
from oc8.chat.model_choice import chat_enabled_model_ids
from oc8.chat.modes import (
    AGENT,
    ENTERED_MODE,
    mode_directive,
    mode_from_context,
    mode_refusal,
)
from oc8.connections.causal import rights_door
from oc8.connections.usable import department_systems, system_tool_scopes
from oc8.copilot.builder import create_builder_proposal
from oc8.copilot.builder_ops import (
    FLAT_FIELDS,
    BuilderInvalid,
    flat_department_id,
    flat_new_department,
    proposal_operations,
)
from oc8.copilot.capabilities import new_department_frame
from oc8.copilot.guardrail_rules import (
    OWN_ACTION_OP,
    RECORD_FIELDS_OP,
    RULE_REFUSALS,
    own_action_text,
    record_fields_text,
)
from oc8.copilot.proposed import mark_of_boards, take_over_wording
from oc8.copilot.template_match import candidate_dict, matching_templates
from oc8.copilot.tools import uuid_or_none
from oc8.departments.repo import visible_departments
from oc8.edition.tools import tenant_has_capability
from oc8.knowledge.embedding_policy import holds_restricted
from oc8.licensing.capabilities import ENTERPRISE_CANVAS
from oc8.modelrouter import ToolCall
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.runtime.fencing import fence, one_line
from oc8.runtime.run_context import merge_context

#: What propose_board takes; anything else is refused, never dropped.
_BOARD_FIELDS: frozenset[str] = frozenset(
    {"agentId", "boardId", "title", "description", "spec", "restoreVersion"}
)

#: What the model is told for each refusal code -- value-free, actionable.
_REFUSALS: dict[str, str] = {
    "invalid": "an operation does not match its fields",
    "missing_create": "the first operation must be agent.create",
    "missing_ref": 'agent.create needs ref "$new"',
    "two_refs": "propose exactly one new agent",
    "unknown_ref": 'every later step needs agentRef "$new", the ref of the agent.create',
    "agent_id_not_allowed": "use agentRef, never an agentId",
    "type_not_allowed": "only agent settings may follow agent.create",
    "department_unknown": "pick a department from builder_options",
    "secret_value": "remove the credential value; secrets are set up elsewhere",
    "not_shown": (
        "the step carries something its card cannot show the person; nothing was saved. A "
        'system takes only "enabled", "read" and "modify", each true: what the agent may do '
        "there is said as rules, and a login the person chooses in the agent's settings. A "
        "schedule takes no event fields and an event no schedule. A rule names an action "
        "or a kind of action, never both; one given as text takes no except_tools, and a "
        "condition only the path or the key its source uses. Propose it again without the rest"
    ),
    "name_taken": "an agent with this name exists; pick another name",
    "model_not_allowed": "pick a model from builder_options",
    "skill_not_allowed": "pick a skill from builder_options",
    "connection_not_allowed": "use only systems builder_options lists for that department",
    "skill_needs_system": (
        "a chosen skill needs a system the agent would not have; add that system "
        "to systems (builder_options lists the usable ones) or drop the skill"
    ),
    "unknown_field": "use only these fields: " + ", ".join(sorted(FLAT_FIELDS)),
    "mixed_shapes": "pass either the agent's fields or operations, not both",
    "event_config_without_event": (
        "eventConfig belongs to an event trigger: pass eventSource and eventType "
        "with it, or leave it out"
    ),
    "precondition_without_event": (
        "precondition belongs to an event trigger: pass eventSource and eventType "
        "with it, or leave it out"
    ),
    "missing_agent": "give at least departmentId, name and mission",
    "department_create_not_allowed": (
        "this person may not create departments; pick the best-fitting existing "
        "department from builder_options and tell them why it is that one"
    ),
    "department_exists": "a department with this name exists; use its departmentId instead",
    "two_departments": "pass either departmentId or newDepartment, not both",
    "unknown_department_ref": (
        "an agent.create after department.create needs departmentRef, the ref of that "
        "department.create, and no departmentId"
    ),
    "awaiting_approval": (
        "the previous proposal is waiting for approval; tell the person to wait "
        "for the decision before changing it"
    ),
    "board_spec_invalid": (
        "the dashboard spec does not match the catalogue builder_options gives "
        "(section dashboards); "
        "check the datasets, fields, blocks and the keys they name"
    ),
    "board_builder_only": "dashboards are proposed with propose_agent or propose_board",
    "board_unknown": "pick a dashboard from builder_options, section dashboards (boardId)",
    "agent_unknown": (
        "pick an agent from builder_options, section dashboards, that may get a dashboard (agentId)"
    ),
    "agent_other_department": "a dashboard can only be handed to an agent of its own department",
    "board_version_unknown": "that version does not exist; leave restoreVersion out",
    "board_changed": (
        "the dashboard changed since this proposal; propose again from the current version"
    ),
    "artifact_not_available": "artifact blocks are not available here; use the other block types",
    "dataset_removed": "a dashboard change may only add datasets; keep every existing one",
    "field_removed": "a dashboard change may only add fields; keep every existing one",
    "grain_changed": "keep every dataset's grain; add a new dataset instead",
    "field_type_changed": "keep every field's type; add a new field instead",
    "currency_changed": "keep every field's currency; add a new field instead",
    "board_unknown_field": "use only these fields: " + ", ".join(sorted(_BOARD_FIELDS)),
    "missing_board_target": "pass agentId to create a dashboard or boardId to change one",
    # The rule refusals, worded once (`guardrail_rules.RULE_REFUSALS`).
    **RULE_REFUSALS,
}

#: Losing the open-proposal race to a concurrent call is not the model's fault.
_RETRY = (
    "ERROR: this conversation's proposal was being changed at the same moment "
    "(saved, created or sent for approval), so nothing was saved. Call "
    "propose_agent or propose_board again with the same arguments; if that reports "
    "awaiting_approval, tell the person to wait for the decision."
)


def _refusal(exc: BuilderInvalid) -> str:
    if exc.code == "superseded_concurrently":
        return _RETRY
    where = f" at step {exc.step}" if exc.step is not None else ""
    hint = _REFUSALS.get(exc.code, "check the operations")
    return f"ERROR: proposal refused ({exc.code}{where}): {hint}"


def board_operations(arguments: object) -> list[dict[str, Any]]:
    """The one board operation a propose_board call stands for: a change when
    it names `boardId` (an `agentId` alongside hands the board to that agent),
    else a new board for `agentId`. Unvalidated -- `parse_builder_operations`
    judges it, exactly as for a board step of propose_agent."""
    if not isinstance(arguments, Mapping):
        raise BuilderInvalid("invalid")
    if set(arguments) - _BOARD_FIELDS:
        raise BuilderInvalid("board_unknown_field")
    # Small models send null or "" for a field they mean to leave out.
    given = {k: v for k, v in arguments.items() if v not in (None, "", [], {})}
    if "boardId" in given:
        return [{"type": "board.update", **given}]
    if "agentId" not in given or "restoreVersion" in given:
        raise BuilderInvalid("missing_board_target")
    return [{"type": "board.create", **given}]


#: The dashboard catalogue the model writes a spec from (spec §6.1); the
#: artifact block only for a tenant entitled to it (§6.7).
_CATALOGUE = (
    "Dashboard spec: {datasets: [{key, label, grain, fields: [{key, label, type, "
    "currency?}]}], blocks: [{type, title?, width?, ...}]}. Keys are lower_snake_case. "
    "Grains: day | week | month | moment. Field types: number | money (needs a "
    "three-letter currency) | percent | text | category | date. Blocks: kpi "
    "(dataset, field) | line, bar, area (dataset, fields, split_by?) | table "
    "(dataset, fields) | filter_bar (at most one, width 12) | note (dataset)"
)
_ARTIFACT_BLOCK = " | artifact (artifact_ref, datasets)"
_ADDITIVE = (
    "Width is 3, 4, 6, 8 or 12. A change (board.update, propose_board with "
    "boardId) may only add datasets and fields: never remove one or change its "
    "grain, type or currency."
)
#: How the figures add up and what a good board looks like: the model otherwise
#: stamps a batch total on every row and lays out a bare table.
_DESIGN = (
    "A kpi sums its field over the period's rows (percent: averages), so never "
    "store a precomputed total or count on each row: to count rows use a number "
    "field set to 1 per row; a headline figure that is not a sum of rows gets its "
    "own dataset with one row per period. Design: KPIs first (width 3 or 4), at "
    "least one chart (line or area over time for a trend, bar with split_by a "
    "category for a breakdown), table last (width 12) with the most useful "
    "fields, a filter_bar when there is a category to filter by, and a note "
    "block if the agent writes notes."
)


#: How to write the mission. An agent's prompt is its name, its mission and a
#: generic block (harness/prompts.render_system_prompt), so the mission alone
#: carries the job; without this the model writes two sentences.
_MISSION_GUIDE = (
    "Mission guide: the mission is the agent's full working instructions and the "
    "only part of its prompt that describes this job, so a short summary leaves "
    "it guessing. Write it in the person's language, addressed to the agent "
    '("you"), 150-400 words, with these sections in this order, each under a '
    "short heading: "
    "1. Goal -- what the agent is for and who gets the result. "
    "2. Procedure -- the numbered steps of one run, in order. "
    "3. Data -- which system, which records and fields, which filters (period, "
    "status). "
    "4. Rules -- what counts as noteworthy, thresholds, priorities. "
    "5. Result -- format and length of the answer, what to link. "
    "6. Special cases -- nothing found, data missing, a system unreachable, an "
    "ambiguous match. "
    "7. Limits -- what it must never do and what needs approval. "
    "Take thresholds and rules from the person; where they gave none, ask, or "
    "write a sensible default into the mission and mark it with the word "
    "default (in their language), so they see it on the card. Name a tool only "
    "when the tools list has it for that system, and never invent a field "
    "name: describe the data in business terms and let the agent look the "
    "fields up. Never put a password, a key or a record id into the mission. "
    "The agent never estimates or guesses a missing figure: Special cases says "
    "it reports what is missing. With a dashboard, Procedure names each "
    "dataset and field of the spec and the figure that goes into it, one row "
    "per period. Leave out what every agent is told anyway: read before "
    "changing, link records, report at the end."
)
#: Tool names listed per system and kind in `section="tools"`; the rest is
#: counted, not dropped silently.
_TOOLS_SHOWN = 40
#: The same in the overview, which names a few and points at the tools section.
_TOOLS_SHOWN_OVERVIEW = 10
#: Usable systems named on one department's line; the rest is counted.
_SYSTEMS_SHOWN = 12

#: What `builder_options` may be asked for (its `section` argument).
OVERVIEW = "overview"
TOOLS = "tools"
DASHBOARDS = "dashboards"
SECTIONS: tuple[str, ...] = (OVERVIEW, TOOLS, DASHBOARDS)

#: Room left for the step stamp and the preview the harness puts around a tool
#: result (`agent.harness.pipeline`, C3), so the text is never spilled (C1).
STAMP_MARGIN = 200
#: The longest builder_options text. A spilled result costs the model extra
#: turns paging through a file -- each a full round-trip -- so a large tenant's
#: lists are cut instead and the model narrows them with `query`.
OPTIONS_BUDGET = SPILL_THRESHOLD_CHARS - STAMP_MARGIN - 800
#: Room the "+N more" line of a cut list takes.
_MORE_ROOM = 110
#: The cut list's last line; `{tag}` is the tool whose query narrows it.
_MORE = "call {tag} with query (part of a name) to narrow the list"

#: What the lists get at least before the mission guide gives way.
_LIST_FLOOR = 1_500
#: Tool names per system and kind in the brief overview `enter_agent_mode` returns.
_TOOLS_SHOWN_BRIEF = 3
#: Ends the brief overview, in place of the filter hint and the mission guide.
_BRIEF_HINT = (
    "Lists are cut to fit: call builder_options for the full lists and the "
    "mission guide before you write the mission."
)

_FILTER_HINT = (
    "Cut lists end with +N more: call builder_options with query (part of a "
    "name or a system key) to narrow every list; section tools lists every tool "
    "of the usable systems; section dashboards lists the agents that may get a "
    "dashboard, the dashboards you may change and the dashboard spec catalogue."
)


def _tool_names(names: list[str], limit: int = _TOOLS_SHOWN) -> str:
    shown = ", ".join(one_line(n, 60) for n in sorted(names)[:limit]) or "-"
    more = len(names) - limit
    return f"{shown} (+{more} more)" if more > 0 else shown


def matches_query(query: str, *texts: str | None) -> bool:
    """`query` is a case-insensitive part of one of `texts`; no query matches all."""
    if not query:
        return True
    q = query.casefold()
    return any(q in (t or "").casefold() for t in texts)


def _fit(
    blocks: list[list[str]], budget: int, more: str = _MORE.format(tag="builder_options")
) -> list[list[str]]:
    """Cut each block of list lines to its share of `budget` -- max-min fair:
    every block gets an equal share and a block needing less leaves the rest
    to the others. A cut block ends with a line counting what it left out."""
    sizes = [sum(len(line) + 1 for line in block) for block in blocks]
    allowance = [0] * len(blocks)
    remaining = max(budget, 0)
    order = sorted(range(len(blocks)), key=lambda i: sizes[i])
    for done, i in enumerate(order):
        share = remaining // (len(order) - done)
        allowance[i] = min(sizes[i], share)
        remaining -= allowance[i]
    out: list[list[str]] = []
    for block, size, allowed in zip(blocks, sizes, allowance, strict=True):
        if size <= allowed:
            out.append(block)
            continue
        kept: list[str] = []
        used = 0
        for line in block:
            if used + len(line) + 1 > allowed - _MORE_ROOM:
                break
            kept.append(line)
            used += len(line) + 1
        kept.append(f"- +{len(block) - len(kept)} more: {more}")
        out.append(kept)
    return out


@dataclass(frozen=True)
class _Department:
    """One department a proposal may land in, as builder_options lists it."""

    id: uuid.UUID
    name: str
    mine: bool
    how: str
    usable: tuple[str, ...]
    #: (system key, why it is not usable yet)
    missing: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class _Options:
    """What the member may choose -- gathered once, rendered per section."""

    new_department: str
    departments: list[_Department]
    #: system key -> (read tool names, change tool names)
    tools: dict[str, tuple[list[str], list[str]]]
    models: list[tuple[uuid.UUID, str]]
    skills: list[tuple[uuid.UUID | None, str]]
    schedule: str


#: From this many departments on, what every one of them has is written once.
_SHARED_FROM = 3
#: Stands for the shared systems on a department's line.
_SHARED = "shared"


def _system_list(keys: list[str], limit: int) -> str:
    shown = ", ".join(keys[:limit])
    return f"{shown} (+{len(keys) - limit} more)" if len(keys) > limit else shown


def _matching_first(items: list[Any], query: str, key: Any = lambda x: x) -> list[Any]:
    """`items` with those whose key matches `query` first (stable): a system
    the person asked for is named even past a list's cap."""
    if not query:
        return items
    return sorted(items, key=lambda item: not matches_query(query, key(item)))


def _department_lines(departments: list[_Department], query: str) -> tuple[list[str], list[str]]:
    """The department lines, and what they refer to: the systems every listed
    department shares and the legend of why systems are not usable yet. Both
    are written once -- the same systems and the same few reasons otherwise
    repeat on every department's line. Every list is capped at
    `_SYSTEMS_SHOWN`, and only the reasons of the systems shown get a number,
    so the legend stays short however many systems a tenant has."""
    listed = [
        d
        for d in departments
        if matches_query(query, d.name, *d.usable, *(k for k, _ in d.missing))
    ]
    shared_usable: set[str] = set()
    shared_missing: set[tuple[str, str]] = set()
    if len(listed) >= _SHARED_FROM:
        shared_usable = set.intersection(*(set(d.usable) for d in listed))
        shared_missing = set.intersection(*(set(d.missing) for d in listed))
    reasons: dict[str, int] = {}

    def usable_list(keys: list[str], lead: list[str]) -> str:
        ordered = lead + _matching_first([one_line(k, 60) for k in keys], query)
        return _system_list(ordered, _SYSTEMS_SHOWN)

    def missing_list(pairs: list[tuple[str, str]], lead: list[str]) -> str:
        ordered = _matching_first(pairs, query, key=lambda pair: pair[0])
        room = max(_SYSTEMS_SHOWN - len(lead), 0)
        shown = [
            f"{one_line(key, 60)} [{reasons.setdefault(why, len(reasons) + 1)}]"
            for key, why in ordered[:room]
        ]
        more = len(ordered) - len(shown)
        text = ", ".join(lead + shown)
        return f"{text} (+{more} more)" if more > 0 else text

    refers: list[str] = []
    if shared_usable or shared_missing:
        refers.append(
            f'"{_SHARED}" on a department line stands for: connected systems '
            f"{usable_list(sorted(shared_usable), []) or 'none'}; not usable yet "
            f"{missing_list(sorted(shared_missing), []) or '-'}"
        )
    lines = []
    for dept in listed:
        own = [k for k in dept.usable if k not in shared_usable]
        own_missing = [p for p in dept.missing if p not in shared_missing]
        mine = " (their department)" if dept.mine else ""
        lines.append(
            f"- {dept.id} | {one_line(dept.name, 80)}{mine} | {dept.how} | "
            f"{usable_list(own, [_SHARED] if shared_usable else []) or 'none'} | "
            f"{missing_list(own_missing, [_SHARED] if shared_missing else []) or '-'}"
        )
    if reasons:
        refers.append("Why a system is not usable yet:")
        refers.extend(f"[{n}] {one_line(why, 160)}" for why, n in reasons.items())
    return lines, refers


def _tools_lines(options: _Options, query: str, limit: int) -> list[str]:
    lines = []
    for key in sorted(options.tools):
        reads, changes = options.tools[key]
        if query and not matches_query(query, key):
            # A query naming a tool keeps the system with the matching tools only.
            reads = [n for n in reads if matches_query(query, n)]
            changes = [n for n in changes if matches_query(query, n)]
            if not reads and not changes:
                continue
        lines.append(
            f"- {one_line(key, 60)} | {_tool_names(reads, limit)} | {_tool_names(changes, limit)}"
        )
    return lines


#: A titled list in a builder_options text: (header, lines, may be cut).
OptionsBlock = tuple[str, list[str], bool]


def render_options(
    head: list[str],
    blocks: list[OptionsBlock],
    tail: list[str],
    budget: int,
    spare: tuple[str, ...] = (),
    *,
    tag: str = "builder_options",
) -> str:
    """`head`, the blocks (an empty header writes none) -- those that may be
    cut sharing what `budget` leaves -- `tail` and `spare`, fenced. A block
    without lines is left out unless it may be cut (a list the model should
    see empty). `spare` lines are dropped, last first, when they would leave
    the lists less than `_LIST_FLOOR`; if what is never cut still does not
    fit, it is cut too -- the text never outgrows `budget`."""
    present = [b for b in blocks if b[1] or b[2]]
    frame = len(fence("", tag=tag))

    def fixed_size(blocks_: list[OptionsBlock], tail_: list[str]) -> int:
        return (
            frame
            + sum(len(line) + 1 for line in head)
            + sum(len(h) + 1 for h, _, _ in blocks_ if h)
            + sum(len(line) + 1 for _, lines, cut in blocks_ if not cut for line in lines)
            + sum(len(line) + 1 for line in tail_)
        )

    tail = [*tail, *spare]
    kept_spare = len(spare)
    while kept_spare and budget - fixed_size(present, tail) < _LIST_FLOOR:
        tail.pop()
        kept_spare -= 1
    if fixed_size(present, tail) > budget:
        present = [(h, lines, True) for h, lines, _ in present]
    fixed = fixed_size(present, tail)
    more = _MORE.format(tag=tag)
    fitted = iter(_fit([lines for _, lines, cut in present if cut], budget - fixed, more))
    out = list(head)
    for header, lines, cut in present:
        if header:
            out.append(header)
        out.extend(next(fitted) if cut else lines)
    out.extend(tail)
    return fence("\n".join(out), tag=tag)


def render_overview(
    options: _Options,
    query: str,
    budget: int,
    *,
    brief: bool = False,
    tag: str = "builder_options",
    extra: tuple[str, ...] = (),
) -> str:
    departments, refers = _department_lines(options.departments, query)
    models = [
        f"- {mid} | {one_line(label, 80)}"
        for mid, label in options.models
        if matches_query(query, label)
    ]
    skills = [
        f"- {sid} | {one_line(name, 80)}"
        for sid, name in options.skills
        if matches_query(query, name)
    ]
    tools = _tools_lines(options, query, _TOOLS_SHOWN_BRIEF if brief else _TOOLS_SHOWN_OVERVIEW)
    head = [options.new_department, *extra]
    if query:
        head.append(f"Filtered by query: {query}")
    blocks: list[OptionsBlock] = [
        (
            "Departments (id | name | how | connected systems | not usable yet [why]):",
            departments,
            True,
        ),
        # Short, and the department lines refer to it: never cut.
        ("", refers, False),
        ("Models (modelConfigId | label):", models, True),
        ("Skills (skillVersionId | name):", skills, True),
    ]
    if tools:
        blocks.append(("Tools per system (system | reads | changes):", tools, True))
    if brief:
        return render_options(head, blocks, [options.schedule, _BRIEF_HINT], budget, tag=tag)
    return render_options(
        head, blocks, [options.schedule, _FILTER_HINT], budget, (_MISSION_GUIDE,), tag=tag
    )


async def gather_options(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor: AgentActor,
    authority: Authority,
    with_tools: bool,
) -> _Options:
    departments, _total = await visible_departments(
        db, scope=actor.scope, tenant_wide=reads_every_department(authority)
    )
    if may_create_department(authority):
        how = (
            "create directly"
            if may_create_agent(authority, actor.scope, None)
            else "needs approval"
        )
        new_department = (
            "New department: allowed (newDepartment instead of departmentId, "
            f"{how}) -- only when the agent clearly belongs to none of these"
        )
    else:
        new_department = (
            "New department: not allowed for this person -- pick the best-fitting "
            "department below and say why"
        )
    own = actor.scope.viewable
    usable: set[str] = set()
    listed: list[_Department] = []
    for dept in sorted(departments, key=lambda d: d.name.lower()):
        if not actor.scope.may_view(dept.id):
            # Only where a proposal may land (create_builder_proposal's check).
            continue
        systems = await department_systems(db, tenant_id=tenant_id, department=dept)
        usable.update(s.key for s in systems if s.usable)
        listed.append(
            _Department(
                id=dept.id,
                name=dept.name,
                mine=dept.id in own,
                how=(
                    "create directly"
                    if may_create_agent(authority, actor.scope, dept.id)
                    else "needs approval"
                ),
                usable=tuple(s.key for s in systems if s.usable),
                missing=tuple((s.key, s.missing) for s in systems if s.missing),
            )
        )
    # Their own departments first: a cut list keeps the likeliest home.
    listed.sort(key=lambda d: not d.mine)
    tools: dict[str, tuple[list[str], list[str]]] = {}
    if with_tools:
        for key in sorted(usable):
            scopes = await system_tool_scopes(db, tenant_id=tenant_id, key=key)
            reads = scopes.get("read", [])
            changes = [n for scope, names in scopes.items() if scope != "read" for n in names]
            if reads or changes:
                tools[key] = (reads, changes)
    model_ids = await chat_enabled_model_ids(db, tenant_id=tenant_id)
    models = (
        (await db.execute(select(m.ModelConfig).where(m.ModelConfig.id.in_(model_ids))))
        .scalars()
        .all()
        if model_ids
        else []
    )
    skills = (
        (
            await db.execute(
                select(m.Skill)
                .where(
                    m.Skill.tenant_id == tenant_id,
                    m.Skill.deleted_at.is_(None),
                    m.Skill.current_version_id.is_not(None),
                )
                .order_by(m.Skill.name)
            )
        )
        .scalars()
        .all()
    )
    return _Options(
        new_department=new_department,
        departments=listed,
        tools=tools,
        models=[
            (mc.id, mc.display_name or mc.model)
            for mc in sorted(models, key=lambda c: (c.display_name or c.model).lower())
        ],
        skills=[(s.current_version_id, s.name) for s in skills],
        schedule=await _schedule_line(db, tenant_id),
    )


async def builder_options_text(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor: AgentActor,
    token_role: str | None,
    section: str = OVERVIEW,
    query: str = "",
    budget: int = OPTIONS_BUDGET,
    brief: bool = False,
    run: m.AgentRun | None = None,
) -> str:
    """What the member may choose, fenced: department, system, model and skill
    names are tenant data, never instructions (Ruling 38). Systems are the
    usable ones only (Ruling A12) -- exactly what a proposal may select.

    At most `budget` characters, so the harness never spills it to a file
    (C1): long lists are cut and counted, and `query` narrows them. The
    overview carries every id a plain propose_agent needs; `section` "tools"
    lists every tool of the usable systems, "dashboards" what propose_board
    and a proposal's board need. `brief` (entering Agent mode, beside the
    mode's instruction) leaves out the mission guide and the filter hint for
    one line pointing at the full overview."""
    authority = await authority_for_member(db, actor.member, token_role=token_role)
    query = one_line(query, 80) if query else ""
    if section == DASHBOARDS:
        return await _dashboards_text(
            db,
            tenant_id=tenant_id,
            actor=actor,
            authority=authority,
            query=query,
            budget=budget,
            run=run,
        )
    options = await gather_options(
        db, tenant_id=tenant_id, actor=actor, authority=authority, with_tools=True
    )
    if section == TOOLS:
        head = ["Every tool of the usable systems."]
        if query:
            head.append(f"Filtered by query: {query}")
        tools = _tools_lines(options, query, _TOOLS_SHOWN)
        block = ("Tools per system (system | reads | changes):", tools, True)
        return render_options(head, [block], [], budget)
    return render_overview(options, query, budget, brief=brief)


async def _dashboards_text(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor: AgentActor,
    authority: Authority,
    query: str,
    budget: int,
    run: m.AgentRun | None,
) -> str:
    """The agents the member may give a dashboard and the dashboards they may
    change -- exactly where they may edit the producing agent (§6.6) -- and
    the spec catalogue. Agents and boards by their own reach, `agent:view`
    tenant-wide (as `api/v1/boards.py`), not the departments'."""
    tenant_wide = reads_every_agent(authority)
    agents, _total = await visible_agents(db, scope=actor.scope, tenant_wide=tenant_wide)
    names: dict[uuid.UUID | None, str] = {a.id: a.name for a in agents}
    agent_lines = [
        f"- {a.id} | {one_line(a.name, 80)}"
        for a in sorted(agents, key=lambda a: a.name.lower())
        if may_create_agent(authority, actor.scope, a.department_id)
        and matches_query(query, a.name)
    ]
    boards = [
        board
        for board in await visible_boards(
            db, scope=actor.scope, tenant_wide=tenant_wide, tenant_id=tenant_id
        )
        if may_create_agent(authority, actor.scope, board.department_id)
        and matches_query(query, board.title, names.get(board.agent_id))
    ]
    await take_over_wording(db, run, await mark_of_boards(db, tenant_id, boards))
    board_lines = [
        f"- {b.id} | {one_line(b.title, 80)} | {one_line(names.get(b.agent_id, '-'), 80)} "
        f"| {b.spec_version}"
        for b in boards
    ]
    artifact = await tenant_has_capability(tenant_id, ENTERPRISE_CANVAS)
    agents_header = "Agents you may give a dashboard (agentId | name):"
    boards_header = "Dashboards you may change (boardId | title | agent | version):"
    head = [f"Filtered by query: {query}"] if query else []
    return render_options(
        head,
        [(agents_header, agent_lines, True), (boards_header, board_lines, True)],
        [_CATALOGUE + (_ARTIFACT_BLOCK if artifact else "") + ". " + _ADDITIVE, _DESIGN],
        budget,
    )


def reads_every_agent(authority: Authority) -> bool:
    """`tenant_wide` for the scoped agent and board repositories (§6.8.2)."""
    return tenant_wide_read(authority, perm(AGENT_RESOURCE, VIEW))


def reads_every_department(authority: Authority) -> bool:
    """`tenant_wide` for the scoped department repository, as the Copilot's
    department_status tool derives it."""
    return tenant_wide_read(authority, perm(DEPARTMENT, VIEW))


async def _department_frame(
    db: AsyncSession, tenant_id: uuid.UUID, department_id: str | None
) -> dict[str, Any] | None:
    """The frame a flat proposal's systems keep their rights from. Only a
    rights lookup: whether the member may use the department and its systems
    is `create_builder_proposal`'s check, exactly as for explicit operations."""
    dept_id = uuid_or_none(department_id)
    dept = await db.get(m.Department, dept_id) if dept_id else None
    if dept is None or dept.tenant_id != tenant_id or not isinstance(dept.frame, dict):
        return None
    return dept.frame


async def _schedule_line(db: AsyncSession, tenant_id: uuid.UUID) -> str:
    """Agent schedules are read in their trigger's timezone, by default the
    organisation's (triggers.service.create_trigger), and the card names it --
    so the model writes the person's own clock time and never converts."""
    org = await db.get(m.Organization, tenant_id)
    label, zone = resolve_timezone(org.timezone if org is not None else "UTC")
    offset = dt.datetime.now(zone).strftime("%z")
    return (
        "Schedules (schedule, cronExpression) run in their timezone, by default "
        f"this organisation's: {label} (now UTC{offset[:3]}:{offset[3:]}). Write the "
        "cron in the person's local time, e.g. 0 7 * * 1-5 for weekdays at 7:00; "
        "set timezone (an IANA name) only when the person is in another one."
    )


def _text_arg(arguments: Mapping[str, Any], key: str, limit: int) -> str | None:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:limit]


async def _guardrail_setup(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor: AgentActor,
    token_role: str | None,
    arguments: object,
    run_id: uuid.UUID | None,
) -> str:
    """`guardrail_setup`: one of `guardrail_rules`' read-only operations on
    an existing agent the member may change the rules of -- the permission
    `agent.guardrails.set` needs (`api.deps.agent_write_allowed`, as
    `proposals._may_write_rules` applies it), never of a personal department
    (as `refuse_personal_agent`). Writes nothing to the rules."""
    from oc8.api.deps import agent_write_allowed

    if not isinstance(arguments, Mapping):
        return "ERROR: guardrail_setup takes op and agent_id"
    op = arguments.get("op")
    agent_id = uuid_or_none(arguments.get("agent_id"))
    if op not in (RECORD_FIELDS_OP, OWN_ACTION_OP) or agent_id is None:
        return f"ERROR: op is {RECORD_FIELDS_OP} or {OWN_ACTION_OP}, with the agent's agent_id"
    target = await db.get(m.Agent, agent_id)
    dept = await db.get(m.Department, target.department_id) if target is not None else None
    authority = await authority_for_member(db, actor.member, token_role=token_role)
    if (
        target is None
        or dept is None
        or target.tenant_id != tenant_id
        or target.deleted_at is not None
        or target.is_tenant_assistant
        # As `agent.guardrails.set` (`capabilities.refuse_personal_agent`): no
        # Copilot operation reaches a personal department's agent.
        or dept.kind == DEPARTMENT_KIND_PERSONAL
        or not agent_write_allowed(
            kind=dept.kind, department_id=dept.id, scope=actor.scope, authority=authority
        )
    ):
        # One answer for both: the refusal confirms nothing.
        return "ERROR: no agent whose rules this person may change has that id"
    connection = _text_arg(arguments, "connection", 200)
    if op == OWN_ACTION_OP:
        text = _text_arg(arguments, "text", 1000)
        if text is None:
            return "ERROR: own_action needs the person's words (text)"
        return await own_action_text(db, target, text=text, connection=connection)
    tool = _text_arg(arguments, "tool", 200)
    if connection is None or tool is None:
        return "ERROR: record_fields needs connection and tool"
    return await record_fields_text(
        db,
        target,
        connection=connection,
        tool=tool,
        entity=_text_arg(arguments, "entity", 200),
        field=_text_arg(arguments, "field", 200),
        actor_member_id=actor.member.id,
        operator=actor.member.subject,
        run_id=run_id,
    )


#: Longest template name or role put on one of the tool result's lines.
_TEMPLATE_NAME_LIMIT = 120
#: What the Copilot is told when nothing fits: carry on, say nothing of it.
_NO_TEMPLATE = "No fitting template -- continue from scratch and do not mention templates."
_TEMPLATE_SOURCE: dict[str, str] = {
    "agent": "an agent they can see",
    "agent_shared": "an agent shared as a template",
    "capa_installed": "an installed capa template",
    "capa_available": "a capa template not installed yet",
}


async def _find_templates(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    copilot: m.Agent,
    member: m.OrgMember,
    token_role: str | None,
    run: m.AgentRun,
    context: Mapping[str, Any],
    need: object,
    keywords: object = None,
) -> ControlOutcome:
    """Rank the person's template catalog against `need` and leave the fitting
    ones on the run for the answer's card (`template_suggestion`). The catalog
    is the person's own -- their authority, as a request of theirs would carry
    it (`token_role`; without one only an assigned role counts)."""
    if not isinstance(need, str) or not need.strip():
        return ControlOutcome(output="ERROR: find_templates needs the agent's job as need")
    principal = Principal(
        subject=member.subject,
        tenant_id=tenant_id,
        role=token_role or "",
        kind="operator",
        email=member.email,
    )
    matches = await matching_templates(
        db,
        principal=principal,
        member=member,
        need=need.strip(),
        copilot=copilot,
        # The need's English key terms (optional): only a string counts.
        keywords=keywords.strip()[:500] if isinstance(keywords, str) else "",
        restricted=await holds_restricted(db, run),
    )
    if not matches:
        if context.get("template_suggestion"):
            # A suggestion an earlier call left on this run is withdrawn.
            await merge_context(db, run, {"template_suggestion": None})
        return ControlOutcome(output=_NO_TEMPLATE)
    await merge_context(
        db, run, {"template_suggestion": [candidate_dict(match) for match in matches]}
    )
    lines = [
        f"- {one_line(match.item.label, _TEMPLATE_NAME_LIMIT)}"
        + (
            f" ({one_line(match.item.role_title, _TEMPLATE_NAME_LIMIT)})"
            if match.item.role_title
            else ""
        )
        + f": {_TEMPLATE_SOURCE[match.item.kind]}, fit {match.score:.2f}"
        for match in matches
    ]
    return ControlOutcome(
        output=(
            "These templates fit and are shown to the person as a card, best "
            "first. Tell them so in one sentence and wait for their choice on "
            "the card; do not call propose_agent unless they decline.\n"
            + fence("\n".join(lines), tag="find_templates")
        )
    )


async def execute_builder_tool(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent: m.Agent,
    task: m.Task,
    tc: ToolCall,
    run_id: uuid.UUID | None,
) -> ControlOutcome | None:
    """Run one builder tool, or return None for a name this module does not own."""
    if tc.name not in BUILDER_TOOL_NAMES:
        return None
    if not agent.is_tenant_assistant:
        return ControlOutcome(output="ERROR: only Oscar sets up agents")
    actor = await _resolve_agent_actor(db, tenant_id=tenant_id, task=task, run_id=run_id)
    if actor is None:
        return ControlOutcome(
            output="ERROR: only the person this conversation belongs to can set up an agent here"
        )
    run = await db.get(m.AgentRun, run_id) if run_id else None
    context: dict[str, Any] = (run.context or {}) if run is not None else {}
    if run is None or await rights_door(db, run) != "web":
        return ControlOutcome(
            output="ERROR: agents are set up in the web chat; tell the person to open Oscar there"
        )
    session_id = uuid_or_none(context.get("chat_session_id"))
    session = await db.get(m.ChatSession, session_id) if session_id else None
    if session is None or session.tenant_id != tenant_id or session.member_id != actor.member.id:
        return ControlOutcome(output="ERROR: agents are set up in the person's own conversation")
    token_role = await _acting_token_role(
        db, tenant_id=tenant_id, run_id=run_id, member=actor.member
    )
    refused = mode_refusal(mode_from_context(context), tc.name, tool_scopes=None)
    if refused is not None:
        # The PEP decided the same already; the dispatch does not rely on it
        # (Ruling A22: a mode may only narrow, so /plan cannot enter Agent mode).
        return ControlOutcome(output=f"ERROR: {refused}")

    if tc.name == ENTER_AGENT_MODE.name:
        # This run's next leg (after an ask_user park) reads the mode back
        # through mode_from_context, and its task carries the directive. The
        # engine switches the rest of THIS leg itself (Ruling A6). The chat
        # itself is switched at the leg's end (`chat.service.apply_entered_mode`),
        # not here: locking its row now would hold it, ahead of the tenant's
        # audit lock, while the model is called for the rest of the leg.
        await merge_context(
            db,
            run,
            {
                "chat_mode": AGENT.key,
                ENTERED_MODE: AGENT.key,
                "task": str(context.get("task", "")) + "\n\n" + mode_directive(AGENT),
            },
        )
        await db.flush()
        intro = f"Agent mode is on for this conversation. {AGENT.instruction}\n\n"
        options = await builder_options_text(
            db,
            tenant_id=tenant_id,
            actor=actor,
            token_role=token_role,
            # The whole result stays under the spill threshold: the options
            # get what the mode's instruction leaves.
            budget=SPILL_THRESHOLD_CHARS - STAMP_MARGIN - len(intro),
            brief=True,
        )
        return ControlOutcome(output=intro + options)

    if tc.name == BUILDER_OPTIONS.name:
        section = tc.arguments.get("section") or OVERVIEW
        if section not in SECTIONS:
            return ControlOutcome(
                output="ERROR: section is one of " + ", ".join(SECTIONS) + ", or left out"
            )
        query = tc.arguments.get("query")
        return ControlOutcome(
            output=await builder_options_text(
                db,
                tenant_id=tenant_id,
                actor=actor,
                token_role=token_role,
                section=str(section),
                query=query.strip() if isinstance(query, str) else "",
                run=run,
            )
        )

    if tc.name == GUARDRAIL_SETUP.name:
        return ControlOutcome(
            output=await _guardrail_setup(
                db,
                tenant_id=tenant_id,
                actor=actor,
                token_role=token_role,
                arguments=tc.arguments,
                run_id=run_id,
            )
        )

    # The solution tools build on this module's options (`solution_tools`).
    from oc8.copilot import solution_tools

    if tc.name == SOLUTION_OPTIONS.name:
        section = tc.arguments.get("section") or solution_tools.OVERVIEW
        if section not in solution_tools.SECTIONS:
            return ControlOutcome(
                output="ERROR: section is one of "
                + ", ".join(solution_tools.SECTIONS)
                + ", or left out"
            )
        raw_flow = tc.arguments.get("flowId")
        flow_id = uuid_or_none(raw_flow) if raw_flow else None
        if raw_flow and flow_id is None:
            return ControlOutcome(output="ERROR: flowId is a flow id from section flows")
        query = tc.arguments.get("query")
        return ControlOutcome(
            output=await solution_tools.solution_options_text(
                db,
                tenant_id=tenant_id,
                actor=actor,
                token_role=token_role,
                section=str(section),
                query=query.strip() if isinstance(query, str) else "",
                flow_id=flow_id,
                run=run,
            )
        )
    if tc.name == CHECK_FLOW.name:
        return ControlOutcome(
            output=await solution_tools.check_flow_text(
                db, tenant_id=tenant_id, actor=actor, token_role=token_role, arguments=tc.arguments
            )
        )

    # find_templates, propose_agent, propose_board, propose_solution
    if context.get("chat_mode") != AGENT.key:
        return ControlOutcome(
            output=f"ERROR: {tc.name} works in Agent mode only; call enter_agent_mode first"
        )
    if tc.name == FIND_TEMPLATES.name:
        return await _find_templates(
            db,
            tenant_id=tenant_id,
            copilot=agent,
            member=actor.member,
            token_role=token_role,
            run=run,
            context=context,
            need=tc.arguments.get("need"),
            keywords=tc.arguments.get("keywords_en"),
        )
    if tc.name == PROPOSE_SOLUTION.name:
        return await solution_tools.propose_solution(
            db,
            tenant_id=tenant_id,
            actor=actor,
            token_role=token_role,
            run=run,
            session_id=session.id,
            arguments=tc.arguments,
        )
    authority = await authority_for_member(db, actor.member, token_role=token_role)
    board = tc.name == PROPOSE_BOARD.name
    try:
        if board:
            operations: object = board_operations(tc.arguments)
        else:
            operations = proposal_operations(
                tc.arguments,
                # A new department gets the default frame (`department.create`).
                frame=new_department_frame()
                if flat_new_department(tc.arguments)
                else await _department_frame(db, tenant_id, flat_department_id(tc.arguments)),
            )
        # A savepoint: a refused proposal leaves nothing behind -- neither the
        # draft it would have superseded nor a lost race's half (Task 4).
        async with db.begin_nested():
            proposal = await create_builder_proposal(
                db,
                tenant_id=tenant_id,
                member=actor.member,
                scope=actor.scope,
                tenant_wide=reads_every_department(authority),
                session_id=session.id,
                operations=operations,
                now=dt.datetime.now(tz=dt.UTC),
                may_create_departments=may_create_department(authority),
                boards_tenant_wide=reads_every_agent(authority),
                run_id=run.id,
            )
    except BuilderInvalid as exc:
        return ControlOutcome(output=_refusal(exc))
    # record_assistant_reply turns this into the answer's agent_builder part.
    await merge_context(db, run, {"builder_proposal_id": str(proposal.id)})
    return ControlOutcome(
        output=(
            f"Proposal {proposal.id} is shown to the person as a card. Nothing is "
            "created until they confirm it there. Say in one or two sentences what "
            f"the {'dashboard will show' if board else 'agent will do'}; do not "
            "repeat the card."
        )
    )
