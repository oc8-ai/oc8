"""Response DTOs mirroring the frontend interfaces (src/lib/*.ts)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field, PlainSerializer, model_validator

from oc8.modelrouter.types import ReasoningLevel
from oc8.schemas.base import CamelModel
from oc8.schemas.paging import Page
from oc8.world.contract import EventCode, Kind
from oc8.world.problems import Problem


class AgentDTO(CamelModel):
    id: str
    name: str
    role: str
    llm: str
    provider: str
    status: str  # running | warning | error | paused | waiting_for_task
    #: Hired while the tenant requires hire approval, and not yet decided:
    #: nothing may be published on top of what the approver sees.
    awaiting_hire_approval: bool = False
    #: Nothing starts the agent automatically (`oc8.agents.pause.is_paused`).
    #: Not the same as `status == "paused"`: a new agent's "stopped" reads as
    #: paused there without being one.
    paused: bool = False
    #: Why: "manual" (a person paused it) or "budget" (only the budget lifts it).
    pause_reason: str | None = None
    tools: list[str]
    last_action: str
    last_run: str
    tasks_today: int
    guardrails: list[str]
    schedule: str
    avatar_color: str
    department_id: str | None = None
    model_config_id: str | None = None
    is_lead: bool = False
    #: Opening questions the composer offers on an empty conversation (§5.3).
    #: Empty for every agent whose template shipped none -- the composer then
    #: falls back to three generic starters.
    prompt_starters: list[str] = []
    deleted_at: str | None = None
    #: Demo-seed locale overlays (`{de: "…"}`). Empty on live agents.
    role_translations: dict[str, str] = {}
    last_action_translations: dict[str, str] = {}
    last_run_translations: dict[str, str] = {}
    schedule_translations: dict[str, str] = {}
    mission_translations: dict[str, str] = {}
    guardrails_translations: dict[str, list[str]] = {}


class DepartmentDTO(CamelModel):
    id: str
    name: str
    icon: str
    goal: str
    okr: str
    kpi_label: str
    kpi_value: str
    activity: int
    accent: str
    prompt_caching_enabled: bool
    #: `standard`, `assistant` or `personal` (`DEPARTMENT_KIND_*`).
    kind: Literal["standard", "assistant", "personal"] = "standard"
    deleted_at: str | None = None
    name_translations: dict[str, str] = {}
    goal_translations: dict[str, str] = {}
    okr_translations: dict[str, str] = {}
    kpi_label_translations: dict[str, str] = {}


class DepartmentDetailDTO(DepartmentDTO):
    #: True when this reader sees a member's personal department without
    #: being its owner (`departments.repo.personal_content_hidden`): its task
    #: board and what its agents did are not theirs to see (the board answers
    #: 404), so the page shows a notice instead of asking for it.
    content_hidden: bool = False


class TaskDTO(CamelModel):
    id: str
    department_id: str
    title: str
    agent_id: str | None = None
    column: str  # backlog | in_progress | waiting | done
    meta: str | None = None
    #: Form URL of the record this task is on, when the connection can name one.
    record_url: str | None = None
    title_translations: dict[str, str] = {}
    meta_translations: dict[str, str] = {}
    #: The reader may not see what the task's run read: `title`, `meta` and
    #: `record_url` quote it and are left out.
    content_hidden: bool = False


class ActivityDTO(CamelModel):
    id: str
    agent_id: str | None = None
    status: str  # success | warning | error | info
    message: str
    time: str
    detail: str | None = None
    cache_hit: bool = False
    message_translations: dict[str, str] = {}
    detail_translations: dict[str, str] = {}


class BoardDTO(CamelModel):
    """A page of a department's board, plus what it is NOT showing.

    The totals are not decoration: without them a truncated board looks exactly
    like a finished one, and the operator has no way to tell that 40 more tasks
    exist below the fold.
    """

    tasks: list[TaskDTO] = []
    totals: dict[str, int] = {}


class RecordLinkDTO(CamelModel):
    label: str
    url: str


class RecordLinkVerdictDTO(CamelModel):
    url: str
    #: The server's reading of the URL's host (`records.registry.host_of`).
    host: str
    connected: bool
    issued: bool


class RecordLinkVerdictsDTO(CamelModel):
    links: list[RecordLinkVerdictDTO]


class ApprovalOptionDTO(CamelModel):
    key: str
    label: str
    detail: str = ""


class DirectAccessAgentDTO(CamelModel):
    """An agent that fits the offer's request and the person may run."""

    id: str
    name: str
    department: str
    score: float


class DirectAccessChosenAgentDTO(CamelModel):
    """The agent the person chose to run instead, and its run."""

    id: str
    name: str
    run_id: str


class DirectAccessInfoDTO(CamelModel):
    """What a direct-access approval is about (copilot direct access §8). The
    localized title is `ApprovalDTO.title_translations`, as for every card."""

    session_id: str
    tool_key: str
    label: str
    member_name: str
    #: "own" | "organisation"; null when it could not be resolved.
    account: str | None = None
    #: "member" (the person decides) | "department" (its policy holds it).
    decider: str = "member"
    grant_id: str | None = None
    grant_active: bool = False
    #: The person approved; the department whose own policy holds the write
    #: still has to (person first, then the department -- spec §1).
    awaiting_department: bool = False
    #: An offer whose yes ends by itself: after so many hours. None: with its chat.
    grant_hours: int | None = None
    #: Fitting agents the person may run instead, best first (may be empty).
    agents: list[DirectAccessAgentDTO] = []
    #: The login the direct path would use ("Do it myself with {login}").
    login_name: str = ""
    #: The person's own request a chosen agent is handed (with the purpose).
    request: str = ""
    #: Set once the person chose one of `agents`: the card shows it is on it.
    chosen_agent: DirectAccessChosenAgentDTO | None = None


class DirectAccessGrantDTO(CamelModel):
    id: str
    session_id: str
    tool_key: str
    label: str
    approval_id: str
    granted_at: str
    #: When it ends by itself; None: with its chat.
    expires_at: str | None = None


class HeldFileDTO(CamelModel):
    """One file a held call would send (`payload.files`). A reference that
    did not resolve to a file of the run is listed too, `resolved` false,
    with only `reference` set."""

    resolved: bool
    file_id: str | None = None
    #: What the call said, for a reference that did not resolve.
    reference: str = ""
    name: str = ""
    size: int = 0
    mime_type: str = ""
    #: Page image ids for `GET /files/{id}/preview`, in page order. None
    #: while the render runs; empty when there is none (`preview_note`).
    previews: list[str] | None = None
    preview_note: str | None = None


def _json_number(value: Decimal) -> int | float:
    """An exact decimal as a JSON number: an int when integral (every digit
    kept, past 2**53 too), else a float."""
    integral = value.to_integral_value()
    return int(integral) if value == integral else float(value)


#: A bound or compared value: exact in Python, a number on the wire.
JsonDecimal = Annotated[
    Decimal, PlainSerializer(_json_number, return_type=int | float, when_used="json")
]


class SuggestionApproverDTO(CamelModel):
    """Who approved the calls a rule suggestion counts, as the viewer may see
    them (ruling G6): a name, or `you` for the viewer's own approvals (named
    only when the viewer would be named to others). Never a member id."""

    name: str | None
    you: bool
    count: int


class DomainCountDTO(CamelModel):
    """How many approvals counted toward one proposed recipient domain (D1:
    the domain only, never an address)."""

    domain: str
    approved: int


class RuleSuggestionDTO(CamelModel):
    """A rule the agent's approvals suggest for one action and tier
    (`agent_rule_suggestion`), for whoever may edit the agent only: the
    proposal, the counts and the highest approved / lowest rejected compared
    value (D1: no other record data; a "domains" one carries recipient
    domains and their counts, never an address)."""

    id: str
    agent_id: str
    connection: str
    connection_label: str
    tool: str
    tool_label: str
    own_action: str | None
    own_action_label: str | None
    tier: Literal["write", "outward"]
    pattern: Literal["always", "up_to", "domains"]
    #: A new learned rule, or the person's own bound raised (old -> new).
    change: Literal["new_rule", "raise_bound"]
    bound: JsonDecimal | None
    old_bound: JsonDecimal | None
    #: Only `value_eur` is shown as money; every other value as a number.
    value_kind: Literal["eur", "number"]
    field_label: str | None
    approved: int
    rejected: int
    highest_approved: JsonDecimal | None
    lowest_rejected: JsonDecimal | None
    approvers: list[SuggestionApproverDTO]
    #: The approvals of everyone the viewer may not see by name ("weitere").
    others: int
    #: A "domains" one: the proposed domains, sorted (the accepted ones too).
    domains: list[str] = []
    #: Those of `domains` the action's learned rule already holds.
    accepted_domains: list[str] = []
    #: The new domains' approval counts, sorted by domain.
    domain_counts: list[DomainCountDTO] = []
    #: The tool sends irreversibly: accepting needs `acknowledge_irreversible`
    #: in place of the outward tick.
    irreversible_send: bool = False
    state: Literal["open", "accepted", "declined", "superseded"]
    rule_id: str | None
    #: Whether the accepted rule is published; None until accepted.
    published: bool | None
    created_at: datetime


class ApprovalDTO(CamelModel):
    id: str
    #: None for a card no agent raised: a flow stage's question (`flow_approval`).
    agent_id: str | None
    title: str
    detail: str
    amount: str | None = None
    time: str
    status: str  # pending | approved | rejected | expired
    #: What kind of decision this is. "decision" ones carry options and are
    #: answered with one of them; everything else is a plain yes/no on a held
    #: action.
    action_type: str = ""
    #: The alternatives the agent proposed, and the one it would pick. The point
    #: is that a human can decide here rather than opening the source system.
    options: list[ApprovalOptionDTO] = []
    recommendation: str | None = None
    #: Which option was picked, once decided.
    decision_option: str | None = None
    reason: str | None = None
    # Whether deciding this approval actually resumed the suspended run. False on
    # a decision that could not be carried out (no run left to resume), so the UI
    # can say "recorded, but the held action never ran" instead of implying the
    # agent picked the work back up. `None` where there was no run to resume (a
    # flow's approval stage, a memory write, ...) and on a listed approval.
    resumed: bool | None = None

    # ------------------------------------------------------------------ §5, new
    #
    # Everything below is additive. Nothing above it changed name or meaning --
    # `time` in particular is left exactly as it was (it comes from
    # `payload["time"]`, which only the demo seed writes, so it is `""` on every
    # real row) because a client reading it must not start seeing a different
    # string in the same release that gives it `createdAt`.

    #: Whose approval this is. `null` means TENANT-WIDE, which today is only ever
    #: the tenant-scope budget incident, and only somebody unrestricted is shown
    #: one at all.
    department_id: str | None = None
    #: Resolved for the screen, which shows a department chip when the caller
    #: covers more than one. Empty when the department row is gone -- a renamed or
    #: archived department must not delete the approval from the queue.
    department_name: str = ""
    agent_name: str = ""
    #: A comment of the reader's takes the account of the person the work is
    #: for away from it (R62): with either decision, or only a rejection.
    comment_ends_account: Literal["any", "reject"] | None = None
    task_id: str | None = None
    task_title: str = ""
    #: The run this approval is holding, when there is one -- resolved from
    #: the approval's `task_id` (an ApprovalRequest has no run_id column; the
    #: run is what carries the task). `null` for an approval raised outside a
    #: run (a budget incident, a `request_decision` on a task with no run
    #: left), which is exactly the distinction the queue sorts on: an item
    #: with a parked run behind it is blocking work, one without it is not.
    run_id: str | None = None
    #: ISO-8601. What "vor 2 Std." on the row is computed from. There was no
    #: timestamp on this DTO at all, so the inbox could not say how long anything
    #: had been waiting.
    created_at: str = ""
    #: The person who answered it, by name. Empty while pending, and empty for a
    #: row decided before `decided_by` was ever written (it is declared in
    #: migration 0001 and was assigned nowhere in `src/` until this slice).
    decided_by_name: str = ""
    #: The heart of the detail pane: exactly which call is being held, and with
    #: which arguments. Both come out of `payload`, which is NEVER serialized
    #: wholesale -- `_announce` writes `channel_handles` into it, i.e. which
    #: messenger accounts were told, and that is nobody's business on a screen.
    tool_name: str | None = None
    tool_arguments: dict[str, Any] = {}
    #: The held call's arguments as the approver edited them before
    #: approving it; empty when it ran as held.
    edited_arguments: dict[str, Any] = {}
    title_translations: dict[str, str] = {}
    detail_translations: dict[str, str] = {}
    #: `ApprovalRequest.reason_context` verbatim: `{"code": ..., ...}` when
    #: this was raised from a PDP `authorize_tool_call` decision, letting the
    #: pane render an i18n template instead of `detail`'s raw English string.
    #: `None` for every approval not raised that way -- `detail` remains the
    #: only "why" for those.
    reason_context: dict[str, Any] | None = None
    #: The person's own "always allow" rule left the card to them, because the
    #: run makes the same call again and again. The page says it in words.
    rule_limit_reached: bool = False
    #: The record in the source system, when the held call names one.
    record_url: str | None = None
    #: The builder proposal a `copilot.agent_builder` approval decides, so the
    #: pane can show the same preview read-only. None for every other kind.
    proposal_id: str | None = None
    #: Set on a direct-access offer and on a write the Copilot made through a
    #: person's connection: on whose behalf, which system, which account.
    direct_access: DirectAccessInfoDTO | None = None
    #: Records the approved call references, e.g. the customer for a new quotation.
    #: Links to EXISTING records only (resolved at raise time, filtered for safe URLs).
    related_links: list[RecordLinkDTO] = []
    #: The record produced by the approved call, set once it runs.
    #: NULL until the call has run, and for tools that return no link.
    result_url: str | None = None
    #: The approved call was not made: its system was renamed or removed since
    #: the card was raised (`oc8.approvals.changed_system`).
    system_changed: bool = False
    #: The person's own write-tier card: it may offer "always allow for me"
    #: (`approvals.allow_rules.rule_eligible`).
    always_allow_offered: bool = False
    #: "Immer erlauben" here adds a rule to the agent, visible in its list
    #: (`guardrails.card_rule`): a plain hold of a connection's write, and
    #: the caller may edit the agent. False: it stays the caller's own
    #: standing approval (`always_allow_offered`), or is not offered.
    always_allow_as_rule: bool = False
    #: On a decision with "Immer erlauben" that added the agent rule: True
    #: while the rule waits in the working copy for "publish this version"
    #: (other unpublished changes, or no right to publish), False once it is
    #: published. None on every other response.
    rule_pending: bool | None = None
    #: What the held call is scoped to (a web host, or "search:web"): the
    #: "always allow" offer then covers only that.
    scope: str | None = None
    #: Every file a held call would send (an upload), in the order its
    #: arguments name them, unresolved references included
    #: (`oc8.previews.card`). Empty for a call that takes no file.
    held_files: list[HeldFileDTO] = []
    #: Where they go, from the call's other arguments, in neutral words.
    held_target: str = ""
    #: The open rule suggestion this card's action reached
    #: (`api.v1.rule_suggestions.suggestion_offers`), for a caller who may
    #: edit the agent only; None for everyone else and while learning is off.
    rule_suggestion: RuleSuggestionDTO | None = None
    #: The reader may neither read what the work behind the card read nor
    #: decide it now (`approvals.content`): of the card only its kind, agent,
    #: department, state, times, who decided it and the ids of the work that
    #: waits for it are filled in.
    content_hidden: bool = False
    #: `content_hidden`, and the reader decides it all the same: a part of it is meant for
    #: another person alone, or `hidden_because` says why. The page has to say so.
    part_withheld: bool = False
    #: Of `content_hidden`: "blocked" while an administrator blocks a system it was worded from.
    #: Then nobody reads it, and who decides it can only reject it.
    hidden_because: Literal["blocked"] | None = None


class ToolAllowRuleDTO(CamelModel):
    """One of the caller's own "always allow" rules (`approvals.allow_rules`)."""

    id: str
    agent_id: str
    agent_name: str
    #: None for a core tool, and once the connection is gone.
    connection_name: str | None = None
    tool_key: str
    #: The web host (or "search:web") the rule is limited to; None for the
    #: whole tool.
    scope: str | None = None
    created_at: str


class QuestionOptionDTO(CamelModel):
    key: str
    label: str
    detail: str = ""


class QuestionDTO(CamelModel):
    """One structured `ask_user` question (spec §4.1)."""

    id: str
    prompt: str
    kind: str  # single | multi | text
    options: list[QuestionOptionDTO] = []
    allow_other: bool = False
    required: bool = True


class PendingQuestionDTO(CamelModel):
    """What the chat's active run is parked on, for the question card.

    `questions` is empty for a plain question: `text` is then all there is."""

    clarification_id: str
    run_id: str
    text: str
    questions: list[QuestionDTO] = []
    #: `text` and `questions` left out: the member may neither see what the run
    #: read nor answer it. One they may answer is shown, or they could not.
    content_hidden: bool = False
    #: False: a colleague wrote the turn that asks. The chat's member can stop
    #: it, not answer it here.
    may_answer: bool
    #: Whether whoever answers questions for the agent's department can.
    answered_in_inbox: bool


class ClarificationDTO(CamelModel):
    """A question an agent parked mid-run, waiting for a person.

    The other half of the workspace queue, and the half that had no endpoint and
    no screen at all: the only way to answer one was `POST /runs/{id}/answer`,
    gated on `run:control`, which no seat carries.
    """

    id: str
    run_id: str
    agent_id: str
    agent_name: str
    #: Resolved through the agent -- `Clarification.agent_id` is NOT NULL and
    #: `Agent.department_id` is NOT NULL, so this is never null for a row that is
    #: listed at all.
    department_id: str
    department_name: str = ""
    question: str
    status: str  # open | answered
    created_at: str = ""
    #: The structured questions behind `question` (spec §4.1); empty for a
    #: plain question.
    questions: list[QuestionDTO] = []
    #: Where the asking run comes from, when that is worth a line of its own:
    #: a batch row's label ("Batch 'Leads Q1', row 37"); None otherwise.
    context_label: str | None = None
    #: An answer in the reader's own words takes the account of the person the
    #: run is for away from it (R61). An offered option does not.
    words_end_account: bool = False
    #: `question`, `questions` and `context_label` left out: the reader may
    #: neither see what the run read nor answer it.
    content_hidden: bool = False
    #: The reader answers it here: for its department, or as the one it is asked of.
    may_answer: bool = False


class TaskBoardRowDTO(CamelModel):
    """One card on the My Work task board -- the cross-department view, unlike
    `TaskDTO`/`BoardDTO` which are already scoped to one known department and
    so never needed a department name of their own.
    """

    id: str
    title: str
    state: str
    column: str  # backlog | in_progress | waiting | done
    department_id: str
    department_name: str = ""
    agent_id: str | None = None
    agent_name: str | None = None
    requested_by_member_id: str | None = None
    parent_task_id: str | None = None
    delegation_depth: int = 0
    created_at: str = ""
    #: The title is not for the reader, and left out (as in `TaskDTO`).
    content_hidden: bool = False


class ClarificationAnswerDTO(CamelModel):
    """What answering one gives back.

    Deliberately small. The run it re-queued is named so the screen can follow
    it, but nothing about the run's own state is echoed: it is published onto the
    run stream after the commit and a worker may already have moved it on, so any
    state reported here would be a claim this request cannot stand behind.
    """

    id: str
    run_id: str
    status: str
    answer: str | None


class SeatDTO(CamelModel):
    """One person standing in one department."""

    department_id: str
    #: Empty only when the department row is gone. A seat the screen can render
    #: only as a uuid is a subtitle nobody can read.
    department_name: str = ""
    seat_role: str  # dept_viewer | dept_approver
    #: WRITE authority over Agent, in this department. Independent of
    #: seat_role. Never a resource:action string -- see
    #: `OrgMemberDepartment.agent_manage`.
    agent_manage: bool
    #: Manage the flows this department owns, and their triggers. Independent
    #: of seat_role and of `agent_manage`; never a resource:action string --
    #: see `OrgMemberDepartment.flow_manage`.
    flow_manage: bool = False
    #: What this seat carries beyond its `seat_role`, in this department alone:
    #: `PERSONAL_OWNER_PERMISSIONS` for the owner's seat in their personal
    #: department, empty for every other seat. The screen gates Run now and
    #: Publish per department on it, the way it reads `agent_manage`.
    owner_permissions: list[str] = []


class MemberDTO(CamelModel):
    id: str
    #: The identity provider's stable id for this person (the token's `sub`).
    #: With an external OIDC provider this is often a uuid, not an address.
    subject: str
    #: The address they sign in with, as the identity provider last reported
    #: it. `null` when it never has; the screen then falls back to `subject`.
    email: str | None = None
    display_name: str = ""
    #: Sees and decides in every department, including ones created after the row
    #: was written. Written at an authenticated moment and revocable; never
    #: inferred.
    all_departments: bool = False
    #: When this tenant first saw the person -- the row is minted on their first
    #: workspace request. Deliberately NOT called `lastSeenAt`: nothing records a
    #: last request anywhere, and a "last seen" that never moves is worse than no
    #: column, because an administrator would use it to decide who to offboard.
    first_seen_at: str = ""
    seats: list[SeatDTO] = []
    #: The role an administrator ASSIGNED this person, and its name. `null` /
    #: `""` is the token floor -- not "no permissions", and the screen must not
    #: render it as one.
    #:
    #: On the wire because until it was, nothing in the product could answer
    #: "what does Anna hold": the only view of an assignment was a role's holder
    #: list, so the question cost one panel expansion per role, and the picker
    #: offered somebody whose current role it could not show and then replaced it
    #: silently.
    role_id: str | None = None
    role_name: str = ""
    #: Set only by `POST /members` when it minted an invite link for a
    #: passwordless member (community mode, no password given). `null` on
    #: every other response that carries a `MemberDTO` -- `GET /members`
    #: included -- because nothing else mints one.
    invite_link: str | None = None
    #: Whether that link was actually emailed. `False` alongside a non-null
    #: `invite_link` means "no mail server configured (or the send failed)" --
    #: the link itself is still returned so an administrator can copy/share it
    #: by hand; a failed or skipped send never fails the request that created
    #: the member.
    invite_sent: bool = False
    #: `all_departments` was set by linking a messenger (before 0.92.0), not by an
    #: administrator. Linking gives no right any more; who still has this one keeps it
    #: until an administrator takes it back or confirms it (`POST /members`).
    all_departments_by_linking: bool = False


class MemberPasswordResetDTO(CamelModel):
    """What `POST /members/{id}/password-reset` hands back.

    Always carries `reset_link` so an administrator can copy it even when
    mail is configured -- a send that lands in spam is not a failed mint.
    `reset_sent` is whether `deliver` actually handed it to the relay.
    """

    reset_link: str
    reset_sent: bool = False


class MeDTO(CamelModel):
    """The caller, and where they stand.

    `subject` / `role` / `kind` / `scopes` all keep their names and meanings; what
    this route used to return was the raw `Principal`, so the ONE rename on the
    wire is `tenant_id` -> `tenantId`, which every other body in this API already
    uses and which no in-repo consumer reads (`src/lib/hooks.ts` reads `subject`,
    `role` and `kind`). It is named in the release note rather than hidden: an
    out-of-repo client reading `tenant_id` sees it disappear.

    `seats` and `viewsAllDepartments` together are what let the screen tell its
    two empty states apart. "Nichts wartet auf dich" and "Du bist keiner
    Abteilung zugeordnet" are the same blank page today, and one of them is the
    system working while the other is a person locked out of their own job.
    """

    subject: str
    tenant_id: str
    role: str
    kind: str
    #: Plugin-token scopes, verbatim from the `Principal` this route used to
    #: return. Empty for every human. Kept because dropping it was a silent
    #: subtraction from a response somebody outside this repository may read, and
    #: an empty list costs nothing.
    scopes: list[str] = []
    display_name: str = ""
    #: The caller's sign-in address, from the token's `email` claim or the
    #: member row. `null` when neither has one.
    email: str | None = None
    #: `null` only for a principal that cannot stand in a department at all (a
    #: plugin token). Every operator has one from their first request on, which is
    #: also what keeps `approval_request.decided_by` from being NULL.
    member_id: str | None = None
    views_all_departments: bool = False
    #: SIGNS OFF everywhere, which is not the same person as `viewsAllDepartments`
    #: and must not be folded into it. `authz/scope.py` keeps the two apart for
    #: one holder -- the `auditor`, who is unrestricted through
    #: `approval:view_any` and holds `approval:decide` nowhere -- and the screen
    #: could not see the distinction, so it drew Approve and Reject on every row
    #: for a role the backend 403s on every click.
    decides_all_departments: bool = False
    seats: list[SeatDTO] = []
    #: Drives the frontend's /welcome redirect. None only for a principal
    #: with no member/scope at all (the existing PermissionError branch in
    #: `me()`) -- never a human admin, so the redirect check never sees it.
    onboarding_status: str | None = None
    #: The caller's own first-run welcome ('pending'/'completed'/'skipped'),
    #: read by an edition that greets members. None only for a principal with
    #: no member row at all (a plugin token).
    member_onboarding_status: str | None = None
    #: The organisation's IANA timezone (UTC when unset or unknown): what a new
    #: schedule is read in unless the editor names another.
    organisation_timezone: str = "UTC"


class IntegrationDTO(CamelModel):
    id: str
    name: str
    category: str
    connected: bool
    used_by: list[str] = []
    desc: str
    hue: int


class ModelDTO(CamelModel):
    id: str
    provider: str
    name: str
    status: str  # healthy | degraded | error | unknown
    cost_tier: str
    latency: str
    assigned_to: list[str] = []
    note: str
    model: str = ""
    locality: str = "cloud"
    display_name: str | None = None
    context_window: int | None = None
    #: The completion budget resolve_params falls back to when the agent
    #: sets none of its own (modelrouter/sampling.py). None means "framework
    #: default" (1536), not "unlimited".
    max_tokens: int | None = None
    supports_vision: bool = False
    #: Forwarded to the provider verbatim; see ModelConfigWrite.effort.
    effort: str | None = None
    #: Free-form raw parameters forwarded verbatim; see ModelConfigWrite.extra.
    extra: dict[str, Any] | None = None
    used_by_copilot: bool = False
    #: Whether members may pick this model in a chat (`oc8.chat.model_choice`).
    chat_enabled: bool = True
    #: chat | speech_to_text | text_to_speech | decision (`oc8.modelrouter.speech`).
    capability: str = "chat"
    #: Whether this is the organisation's decision model (`oc8.decide`).
    used_for_decisions: bool = False
    #: Whether this model can think; gates the chat's reasoning-level control.
    supports_reasoning: bool = False
    credential_id: str | None = None
    #: Set only when `status` is "error"/"unknown" -- the real reason from
    #: the last POST /models/{id}/test check (see catalog.py).
    health_error: str | None = None
    health_checked_at: str | None = None
    #: Auto-router (`provider="auto"`): tier → concrete ModelConfig id.
    auto_tiers: dict[str, str] | None = None
    auto_shadow_only: bool = False
    auto_decision_shadow: bool = True
    auto_cascade_verify: bool = False
    auto_preference_router: bool = False
    auto_preference_examples: list[dict[str, Any]] | None = None


class ModelDiscoverResponse(CamelModel):
    models: list[str]


class ReasoningSupportDTO(CamelModel):
    """The model form's "Can think" suggestion for a provider and model."""

    supports_reasoning: bool


class ModelPriceDTO(CamelModel):
    id: str
    provider: str
    model_pattern: str
    price_in_usd_per_1m: float
    price_out_usd_per_1m: float
    effective_from: str
    active: bool


class ReconciliationDTO(CamelModel):
    provider: str
    report_date: str
    oc8_calculated_cost_micros: int
    provider_reported_cost_micros: int | None
    fetched_at: str


class SkillDTO(CamelModel):
    id: str
    name: str
    description: str
    category: str
    origin: str
    version: str
    author: str
    tools: list[str]
    knowledge: list[str] = []
    guardrails: list[str]
    instructions: str
    used_by_agents: int
    #: Live assignments (any scope) across every version -- what a content edit
    #: can move. `used_by_agents` is a seeded display figure, not this.
    assignment_count: int = 0
    installs: int | None = None
    price: str | float | None = None
    updated_at: str
    current_version_id: str | None = None
    deleted_at: str | None = None
    #: Set once an admin changed a shipped (store) skill's content in place.
    customized_at: str | None = None
    #: Changed away from its shipped content (`oc8.skills.shipped.is_customized`):
    #: flagged, or no longer on the shipped version. What the badge and Reset use.
    customized: bool = False
    #: A newer shipped version arrived for this customised skill and was kept
    #: aside; resetting the skill takes it.
    shipped_update_available: bool = False
    name_translations: dict[str, str] = {}
    description_translations: dict[str, str] = {}
    instructions_translations: dict[str, str] = {}
    guardrails_translations: dict[str, list[str]] = {}


class HiddenAccessDTO(CamelModel):
    #: `site_group` | `site_user_without_id` | `permission_read_failed` |
    #: `other` (as the connector counts them) | `access_missing`.
    reason: str
    count: int


class AccessReportDTO(CamelModel):
    """A following source's access lists (`oc8.knowledge.access_report`)."""

    #: Documents with a complete stored access list.
    with_access: int
    #: Of those, the ones the whole organisation may open.
    org_wide: int
    #: Live documents nobody may open now: no complete stored list.
    hidden_total: int = 0
    #: Why, as the newest finished run counted it (it counts only what it read).
    hidden: list[HiddenAccessDTO] = []
    #: That run: `sync` | `sweep`, and when it finished.
    reasons_from: str | None = None
    reasons_at: str | None = None


class DataSourceDTO(CamelModel):
    id: str
    kind: str
    name: str
    connected: bool
    last_sync: str | None = None
    doc_count: int | None = None
    schedule: str | None = None
    sensitivity: str | None = None
    scope: str | None = None
    connector_type: str
    #: `ok` | `held`. A hold nothing can see is a hold nobody acts on: core
    #: refused an attested listing as implausible and is doing nothing about this
    #: source until a human looks, and the API is the only place an operator
    #: could learn that. The note says why in words, and names the endpoint that
    #: clears it -- "held" on its own sends an operator hunting for a bug in the
    #: sweep.
    reconcile_state: str | None = None
    reconcile_note: str | None = None
    #: `ok` | `failed` | null (never synced yet). Separate from `connected`
    #: (transport/credentials reachable), which a failed sync does not move.
    last_sync_status: str | None = None
    #: Set only while `last_sync_status == "failed"`.
    last_sync_error: str | None = None
    #: Documents the last finished sync left out, by reason (`unsupported_type`,
    #: `too_large`, `url_document`, or whatever the connector reported). Null
    #: when nothing was skipped or the source has not synced yet.
    last_sync_skipped: dict[str, int] | None = None
    #: Note codes the last finished sync recorded (e.g. `api_key_recommended`).
    last_sync_notes: list[str] | None = None
    #: The newest sync job of any state (`queued` | `running` | `succeeded` |
    #: `partial` | `failed`), or null before the first. The page reads a
    #: sync's progress from here, so it is right however the sync was started
    #: and after the page was left.
    latest_job_id: str | None = None
    latest_job_status: str | None = None
    deleted_at: str | None = None
    #: Non-secret connector config only (e.g. `bucket`, `prefix`, and a
    #: `credential`-typed property's CREDENTIAL ID -- never a resolved
    #: secret value; a credential-typed key only ever holds an id, per the
    #: Unified Credentials Framework's own write-only-secrets discipline).
    #: Lets the edit UI show/change which credential a source uses without
    #: reopening its full config for editing.
    config: dict[str, Any] = {}
    #: When content syncs run on their own (a cron expression), and when a
    #: source that follows access has its lists swept (null: nightly).
    schedule_cron: str | None = None
    access_schedule_cron: str | None = None
    #: Whether retrieval shows this source's documents only to the people the
    #: source itself lets read them.
    follow_source_access: bool = False
    #: Whether its organisation-wide documents reach everyone in oc8 and runs
    #: without a person; off, only people whose own login at the source
    #: confirms them as members of the organisation.
    org_wide_without_sign_in: bool = False
    #: When the access schedule last fired, and how its newest sweep job is
    #: doing (`queued` | `running` | `succeeded` | `failed`; null before the first).
    last_access_sweep_at: str | None = None
    last_access_sweep_status: str | None = None
    #: What the stored access lists come to; null unless the source follows
    #: access and its connector carries access lists.
    access_report: AccessReportDTO | None = None


class SourceAccessHintDTO(CamelModel):
    """The caller sees only organisation-wide documents of a source in view
    because their own login there is missing: connecting `connect_provider`
    would show them what is shared with them."""

    plugin: str
    connect_provider: str


class KnowledgeDocumentDTO(CamelModel):
    """One document of a knowledge base. A document is a group of chunks sharing
    a `(dataSourceId, sourceUri)`, not a row, so this has no id of its own --
    `sourceUri` is what the delete and restore routes take."""

    source_uri: str
    data_source_id: str | None = None
    kb_id: str
    chunks: int
    created_at: str | None = None
    deleted_at: str | None = None
    deleted_reason: str | None = None
    reduced_at: str | None = None


class KbChunkDTO(CamelModel):
    id: str
    kb_id: str
    source_uri: str
    content: str
    classification: str
    chunk_metadata: dict[str, Any]
    created_at: str


class KbChunkPageDTO(Page[KbChunkDTO]):
    """The chunk list, plus how many live chunks of the base the caller may
    not open at the source."""

    hidden_by_source_access: int = 0
    #: Set when the caller lacks their own login at a source in view that
    #: follows access (`oc8.knowledge.access.source_access_hint`).
    source_access_hint: SourceAccessHintDTO | None = None


class SimilarChunkDTO(CamelModel):
    id: str
    kb_id: str
    source_uri: str
    content: str
    classification: str
    chunk_metadata: dict[str, Any]
    created_at: str
    similarity: float


class DocumentRemovalDTO(CamelModel):
    """The receipt for erasing one document.

    `auditSeq` addresses the ledger entry that names the digest of what was
    destroyed, so "prove it" is a lookup rather than a support ticket, and
    `sourcesTouched` reports the blast radius of an omitted `dataSourceId`
    rather than hiding it.
    """

    source_uri: str
    sources_touched: int
    documents: int
    chunks: int
    sha256: str | None = None
    audit_seq: int | None = None


class DocumentRestoreDTO(CamelModel):
    """What came back. No digest and no `auditSeq` of a destruction, because a
    restorable tombstone is one where nothing was destroyed."""

    source_uri: str
    chunks: int


class SourceRemovalDTO(CamelModel):
    """The same receipt for a whole source or base. The digest is over the sorted
    distinct URI list, not over content -- see `tombstone._reduce_scope`."""

    source_id: str
    documents: int
    chunks: int
    sha256: str | None = None
    audit_seq: int | None = None


class BaseRemovalDTO(CamelModel):
    """A base delete's receipt. Its own type rather than `SourceRemovalDTO` with
    a kb id in `sourceId`: a field that names the wrong kind of object is how a
    caller ends up passing it back to the wrong endpoint."""

    kb_id: str
    documents: int
    chunks: int
    sha256: str | None = None
    audit_seq: int | None = None


class SourceUnlinkedFromBaseDTO(CamelModel):
    """A source-from-base unlink's receipt -- narrower than either removal
    above: neither the source nor the base was deleted, only their content
    together in this one pairing."""

    kb_id: str
    data_source_id: str
    documents: int
    chunks: int
    sha256: str | None = None
    audit_seq: int | None = None


class KnowledgeBaseDTO(CamelModel):
    id: str
    name: str
    description: str
    source_ids: list[str] = []
    docs: int
    chunks: int
    embedding_model: str
    sensitivity: str
    updated: str
    status: str  # current | updating | error
    linked_departments: list[str] = []
    linked_agents: list[str] = []
    roles: list[str] = []
    local_only: bool = False
    deleted_at: str | None = None
    name_translations: dict[str, str] = {}
    description_translations: dict[str, str] = {}
    index_type: str = "internal"
    index_config: dict[str, Any] = {}
    credential_id: str | None = None


class GrantDTO(CamelModel):
    id: str
    kb_id: str
    grantee_type: str
    grantee_id: str


class IngestionJobDTO(CamelModel):
    id: str
    status: str
    stats: dict[str, Any] = {}


class SyncRunDTO(CamelModel):
    """One ingestion job as a row of a source's or base's run log."""

    id: str
    data_source_id: str
    data_source_name: str
    #: None for an access sweep: it covers every base the source feeds.
    kb_id: str | None = None
    kb_name: str | None = None
    #: `sync` or `access_sweep`.
    kind: str
    #: `scheduled`, `manual` or `access_sweep`; None on a job from before 0.74.0.
    trigger: str | None = None
    status: str
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    #: The job's numeric counters (fetched, ingested, chunks, swept, ...).
    counts: dict[str, int] = {}
    #: The stored error text, as the job recorded it, cut at
    #: `SYNC_RUN_ERROR_LIMIT` characters ...
    error: str | None = None
    #: ... and how many characters were cut off (0 when none were).
    error_omitted: int = 0


class SyncRunPageDTO(Page[SyncRunDTO]):
    #: When the content schedule fires next (organisation time, as UTC); None
    #: when the source has no schedule or the schedule cannot run.
    next_run_at: datetime | None = None
    #: When the access sweep fires next; None when the source does not sweep.
    next_access_sweep_at: datetime | None = None


class ConditionDTO(CamelModel):
    """Read-side mirror of `authz.pdp.Condition`, one entry of
    `ToolPolicyDTO.conditions` -- see `ConditionWriteDTO` (departments.py) for
    the write-side counterpart this is deliberately kept field-for-field
    identical to.
    """

    attribute: str
    datatype: str
    operator: str
    value: Any = None
    then: str


class UsageLimitDTO(CamelModel):
    """ "At most `max` calls of `tools` per UTC `per`" --
    `authz.pdp.UsageLimit`, as stored in a policy's `limits` and declared by a
    guardrail preset. Counted per agent and tool key by the core."""

    tools: list[str]
    max: int
    per: str = "day"


class ToolUsageDTO(CamelModel):
    """How much of one usage limit an agent has used in the current window
    (`GET /agents/{id}/tool-usage`)."""

    tool_key: str
    tools: list[str]
    per: str
    used: int
    resets_at: datetime


class ToolPolicyDTO(CamelModel):
    enabled: bool
    read: bool
    modify: bool
    approval_eur: int | None = None
    # Both default empty/None rather than being required: `**ToolPolicy.to_json()`
    # (agent_tools_dto's frame path) and the raw frame JSON dict (this DTO's
    # narrowing/effective-tools path) both always carry them, but a caller
    # constructing one by hand for a test should not have to.
    approval_actions: list[str] = []
    only: list[str] | None = None
    connection_id: str | None = None
    #: Generic "with limits" rules -- see `ConditionDTO`. Silently dropped by
    #: pydantic's default extra="ignore" until this field existed, even
    #: though `ToolPolicy.to_json()` always emits the key -- callers building
    #: `**ToolPolicy.to_json()` need this present or `conditions` never
    #: reaches the frontend at all.
    conditions: list[ConditionDTO] = []
    limits: list[UsageLimitDTO] = []


class AgentDetailDTO(AgentDTO):
    mission: str = ""
    #: True when this reader sees a personal agent's metadata only (spec
    #: decision 3): the content fields are blank because they are not theirs
    #: to see, not because the agent has none.
    content_hidden: bool = False
    department_name: str | None = None
    effective_tools: dict[str, ToolPolicyDTO] = {}
    department_frame_tools: dict[str, ToolPolicyDTO] = {}
    #: The agent's own `narrowing["tools"]` row, verbatim -- NOT intersected
    #: with `role_rights` the way `effective_tools` is. The Configuration and
    #: Guardrails tabs must resave whichever fields they don't own (read/
    #: write/send/approval_eur/approval_actions/only) from THIS, never from
    #: `effective_tools`: a role_rights dip (a bad role reference, a role
    #: mid-edit) would otherwise get silently baked into the agent's stored
    #: narrowing forever the next time either tab saves, since a save always
    #: rewrites the full `tools` payload including fields it isn't editing.
    narrowing_tools: dict[str, ToolPolicyDTO] = {}
    #: Tool keys this agent has deliberately overridden via its own
    #: `PUT /agents/{id}/narrowing` save -- the ONLY writer of this set (see
    #: `agents_write.py`'s `set_narrowing`). Mere presence in `narrowing_tools`
    #: is NOT the same signal: every save rewrites every currently-relevant
    #: key, touched or not, so a key can appear there without ever having been
    #: deliberately changed. This is the authoritative "has this agent
    #: diverged from the department default for this tool" answer -- the same
    #: one `departments/frames.py`'s `deviation_counts` (§ Abweichungen) uses.
    narrowing_overridden_keys: list[str] = []
    #: Per-`effective_tools` key, which level actually produced that key's
    #: current value -- "agent" / "department" / "capa_default" (see
    #: `authz.pdp.tool_policy_source`; guardrails UX Source column). A key
    #: absent here (should not happen for anything present in
    #: `effective_tools`) has no known provenance rather than a guessed one.
    tool_policy_sources: dict[str, str] = {}
    runtime_ref: str | None = None
    #: The run this agent is on right now, whoever started it. Without it the
    #: detail screen can only show a live log for a run started in that same
    #: browser tab, so a scheduled run happens invisibly.
    current_run_id: str | None = None
    #: That run's state (`queued`, `running`, `waiting_for_approval`, ...), so
    #: the header shows it on the first render. Metadata: kept for a reader
    #: who sees a personal agent's metadata only (R2).
    current_run_state: str | None = None
    #: Per-agent sampling overrides (agent.definition["model_params"]),
    #: narrowest-first ahead of the assigned ModelConfig's own defaults --
    #: see modelrouter/sampling.py's resolve_params(). None means "inherit
    #: the model's value", not "use a framework default directly".
    temperature: float | None = None
    max_tokens: int | None = None
    effort: str | None = None
    extra: dict[str, Any] | None = None
    #: Per-agent override of the run-loop step budget (agent.definition
    #: ["max_steps"], a top-level key -- see engine._max_steps). None means
    #: "inherit settings.agent_max_steps", not a framework default value.
    max_steps: int | None = None
    #: Token limit of one run (agent.definition["max_run_tokens"], see
    #: oc8.agent.run_limits). None means "inherit settings.agent_max_run_tokens".
    max_run_tokens: int | None = None
    #: `definition["web_search"]` of the working copy: the agent's own "Web
    #: search" switch, on unless it was switched off
    #: (`oc8.websearch.service.agent_switch`). Whether a run then searches
    #: also takes a provider for the organisation. See
    #: `PUT /agents/{id}/web-search`. (The tenant Assistant has no such
    #: switch -- its web search is per message -- and no agent page either.)
    web_search: bool = True
    #: `agent.shared_as_template`: offered to the organisation as a template.
    #: Not versioned. See `PUT /agents/{id}/template-sharing`.
    shared_as_template: bool = False
    #: `agent.learn_from_outcomes`: the agent's "Aus Ergebnissen lernen"
    #: switch. Not versioned. See `PUT /agents/{id}/learning`.
    learn_from_outcomes: bool = True
    #: The version that actually runs. The thin shape `lib/skills.ts` already
    #: uses for skills -- an id plus the number, and no client-side version
    #: state machine. Whether the working copy has DRIFTED from it is a separate
    #: question with its own endpoint (`GET /agents/{id}/draft-status`), because
    #: it changes on a different schedule: thirteen write endpoints move it and
    #: a publish clears it, while the rest of this payload is stable.
    #:
    #: Null only for a row written outside `create_agent` -- a fixture, a
    #: restore, a psql insert. Every hired agent has a v1 from birth.
    current_version_id: str | None = None
    current_version_no: int | None = None
    #: Last successful Auto-router tier for this agent
    #: (``definition["auto_router_affinity"]["tier"]``): fast | balanced | strong.
    auto_router_affinity_tier: str | None = None


class AgentInstructionRevisionDTO(CamelModel):
    """One `agent.instructions.updated` audit_event, reshaped for the agent
    detail page's Instructions tab -- paperclip's `agent_config_revisions`
    pattern, but read off the existing tamper-evident audit chain instead of
    a dedicated table (oc8 already has one generic append-only log; adding a
    second, narrower one would just be two places to keep in sync)."""

    ts: str
    before: str
    after: str
    by: str | None = None


class AgentInstructionHistoryDTO(CamelModel):
    revisions: list[AgentInstructionRevisionDTO] = []
    #: Total revisions across every page -- lets the Instructions tab number
    #: versions by true position (vN downwards) without loading all of them.
    total_count: int = 0
    #: Cursor for the next older page (an audit_event.seq); null once the
    #: oldest revision has been returned.
    next_before_seq: int | None = None


class TestSummaryDTO(CamelModel):
    """The tests of one version, as its Versions row shows them: the suite
    linked to it (`agent_test_suite_run.agent_version_id`)."""

    #: queued | running | done | failed
    state: str
    passed: int = 0
    failed: int = 0
    errored: int = 0


class AgentVersionSummaryDTO(CamelModel):
    """One published agent version, as the Versions list renders it.

    The list deliberately does NOT carry `payload`: a tenant with a hundred
    versions of an agent whose `definition` is a grab-bag would ship a hundred
    full configurations to render ten rows. `GET /agents/{id}/versions/{n}`
    returns the payload for the one row somebody opened.
    """

    id: str
    version_no: int
    note: str | None = None
    #: The `org_member.id` of whoever published it, or null for a version
    #: written by something other than a person -- `create_agent`'s v1 when the
    #: caller is a system principal, and the migration's backfilled v1 for
    #: every agent that predates versioning.
    published_by: str | None = None
    published_at: str
    is_current: bool = False
    #: Set when this version was produced by a rollback, naming the version it
    #: copied. Read out of the payload's reserved `_meta` key
    #: (`agents.versioning.version_meta`), not out of a column -- a rollback is
    #: rare and a column for it would be null on almost every row.
    rolled_back_from: int | None = None
    #: Null for a version no suite was linked to: published before tests
    #: existed, by the system or a rollback, or with no test cases.
    test_summary: TestSummaryDTO | None = None


class AgentVersionDTO(AgentVersionSummaryDTO):
    """One version including its full configuration snapshot."""

    payload: dict[str, Any] = {}
    #: Hex, not bytes and not base64: JSON has no bytes type, and hex is the
    #: spelling an operator can compare against `digest()` output in psql.
    payload_hash: str = ""


class AgentTestResultDTO(CamelModel):
    """One case's outcome in one suite. `answer` and `tool_calls` are read
    off the rehearsal run the way the run detail reads them, and are filled
    in a suite's detail only; a case's `last_result` leaves them empty.
    Without run reach, see `details_hidden`."""

    suite_id: str
    case_id: str
    title: str
    #: pending | pass | fail | error
    verdict: str
    reason: str | None = None
    run_id: str | None = None
    answer: str | None = None
    #: The run's tool calls verbatim, simulated ones marked `simulated` and,
    #: for a human wait, `wouldAsk`. With `details_hidden`, each call is cut
    #: to `{tool, state, step, simulated, wouldAsk}` (the keys it has).
    tool_calls: list[dict[str, object]] = []
    #: True when the caller may not read this agent's runs (`run:view` where
    #: the agent is): `answer` and `reason` are null and the tool calls carry
    #: no arguments or results -- a rehearsal reads live systems, and its
    #: transcript is a run's transcript.
    details_hidden: bool = False


class AgentTestCaseDTO(CamelModel):
    id: str
    title: str
    input: str
    expectation: str
    #: manual | feedback
    source: str
    #: The case's result in the newest suite that ran it.
    last_result: AgentTestResultDTO | None = None


class AgentTestSuiteDTO(CamelModel):
    id: str
    #: The version the suite is linked to; null for a draft suite not (yet)
    #: published.
    agent_version_id: str | None = None
    #: manual | publish
    trigger: str
    #: queued | running | done | failed
    state: str
    passed: int = 0
    failed: int = 0
    errored: int = 0
    #: Cases in the suite, graded or not.
    total: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    started_by: str | None = None
    started_at: str
    finished_at: str | None = None
    #: Filled by `GET /agents/{id}/test-suites/{suite_id}` only.
    results: list[AgentTestResultDTO] = []


class AgentTestsDTO(CamelModel):
    """The Tests tab of one agent (`GET /agents/{id}/tests`)."""

    #: False when the agent's runtime cannot rehearse: no suite can start.
    available: bool
    #: warn | block
    gate: str
    may_change_gate: bool = False
    cases: list[AgentTestCaseDTO] = []
    latest_suite: AgentTestSuiteDTO | None = None
    #: The newest suite of the current draft's configuration (same payload
    #: hash), which is what a publish now would be checked against.
    draft_suite: AgentTestSuiteDTO | None = None
    #: Whether a person may publish the current draft now, and if not, why --
    #: the publish hook's own decision (`agent_tests.gate.evaluate_block`).
    #: Only a `block` gate ever refuses: under `warn` this is always True.
    publish_allowed: bool = True
    block_reason: str | None = None


class AgentVersionFieldDiffDTO(CamelModel):
    """One changed field. `field` is either a payload key (`mission`) or a
    key one level inside a JSONB one (`narrowing.odoo`, `definition.max_steps`)
    -- see `agents.versioning.diff_payloads` for why one level and no more."""

    field: str
    before: Any = None
    after: Any = None


class AgentVersionDiffDTO(CamelModel):
    to_version_no: int | None = None
    from_version_no: int
    entries: list[AgentVersionFieldDiffDTO] = []


class AgentDraftStatusDTO(CamelModel):
    """The working copy versus the current version (spec §4).

    `dirty` comes from the payload HASH and `changed_fields` from the diff, and
    the boolean is the authority -- the publish endpoint's no-op 409 compares
    hashes too, so a `dirty` derived from the field list could show a publish
    bar for a publish the API would refuse.
    """

    dirty: bool = False
    changed_fields: list[str] = []
    current_version_no: int | None = None


class MemoryRecordDTO(CamelModel):
    """One `memory_record` row, for the agent Memory tab (§10;
    `GET /agents/{id}/memory`). `status` "pending" marks a proposed lesson
    (a control lesson waiting for a person to accept or reject it);
    rejected records are not listed. `origin` says who put it there
    ("agent", "learned", "manual"); a learned one carries why (`reason`) and
    the run it came from (`source_run_id`). `archived`: retired -- shown
    under "Archiviert", recalled by no run, restorable. `edited`: a person
    changed its wording. `local_model_only`: it may hold restricted content, and the agent
    is not set to a local model: only a run on one is given it."""

    id: str
    content: str
    status: str
    created_at: str
    written_by: str
    origin: str = "agent"
    reason: str | None = None
    source_run_id: str | None = None
    archived: bool = False
    archived_at: str | None = None
    last_used_at: str | None = None
    use_count: int = 0
    edited: bool = False
    edited_at: str | None = None
    local_model_only: bool = False


class MemoryListDTO(CamelModel):
    records: list[MemoryRecordDTO] = []


class PrincipalUsageDTO(CamelModel):
    group: str
    tokens_in: int
    tokens_out: int
    provider_cost_micros: int
    saved_tokens_in: int
    saved_tokens_out: int
    saved_cost_micros: int
    #: The parts of `tokens_in` read from / written to the provider's prompt
    #: cache; `provider_cost_micros` already bills them at the cache rates.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    #: Tokens (in + out) of models that have no price, so
    #: `provider_cost_micros` leaves them out, and those models as
    #: "provider/model". A report that only summed known prices showed a cost
    #: far below the provider's bill without saying why.
    unpriced_tokens: int = 0
    unpriced_models: list[str] = []
    #: The group's display name (the agent's or the department's), and for an
    #: agent row its department. Metadata an admin keeps (R2) even where the
    #: agent and department lists leave a member's personal ones out, so the
    #: Costs page names every row without a second lookup. `None` for the
    #: "unassigned" bucket.
    name: str | None = None
    department_id: str | None = None
    department_name: str | None = None


class UsageSeriesDTO(CamelModel):
    """One person's tokens (in + out) per bucket of a `UsageTimeseriesDTO`.

    `key` is the member's uuid, `"none"` for usage no person is attached to
    (everything recorded before member attribution existed) or `"others"` for
    the members beyond the top ten, summed. `name` is the display name (kept
    for a removed member), else the email for a caller holding `member:view`,
    else None -- the screen then says "Unknown person" rather than printing a
    raw uuid."""

    key: str
    member_id: uuid.UUID | None
    name: str | None
    total: int
    #: Aligned index for index with `UsageTimeseriesDTO.buckets`.
    points: list[int]


class UsageTimeseriesDTO(CamelModel):
    """`GET /usage/timeseries`: token usage per person over a recent range,
    bucketed on the organisation's clock. `buckets` are the bucket starts with
    the zone's offset at that instant, so the two 02:00 hours of an autumn
    clock change stay two distinct labels."""

    range: Literal["24h", "7d", "30d"]
    bucket: Literal["hour", "day"]
    timezone: str
    buckets: list[datetime]
    series: list[UsageSeriesDTO]


class TokenUsageExportRowDTO(CamelModel):
    """One `token_usage_record` row for `GET /usage/export` -- one row per
    metered request, unlike `PrincipalUsageDTO`'s per-day/per-group rollup.
    `cost_micros` is computed at render time from the versioned `ModelPrice`
    table (see `metering/pricing.py`); cost is deliberately not stored on the
    record itself."""

    ts: str
    agent_id: str | None
    agent_name: str | None
    department_id: str | None
    department_name: str | None
    #: The person the request was spent for; None for usage recorded before
    #: member attribution existed or made on nobody's behalf.
    member_id: str | None
    member_name: str | None
    model: str
    provider: str
    #: The counted tokens, what the budget sums.
    tokens_in: int
    tokens_out: int
    #: What the provider counted, what `cost_micros` is priced on. The same as
    #: the counted tokens unless a token weight applied to the call.
    raw_tokens_in: int
    raw_tokens_out: int
    cache_hit: bool
    saved_tokens_in: int
    saved_tokens_out: int
    platform_units: int
    cost_micros: int | None
    skill_id: str | None
    request_id: str


class GuardrailPresetDTO(CamelModel):
    """A named permission set the connection's plugin ships (§ guardrail
    presets). Data only, mirroring `oc8.capas.manifest.GuardrailPreset` --
    the picker offers it as a ceiling, the operator still applies it as an
    ordinary policy."""

    key: str
    label: str
    #: Every translation of `label` this connection's plugin ships, keyed by
    #: locale (design: capa-i18n). Missing a locale means the browser falls
    #: back to `label` itself for that locale, never a stale copy.
    label_translations: dict[str, str] = {}
    summary: str
    summary_translations: dict[str, str] = {}
    recommended: bool
    read: bool
    modify: bool
    approval_actions: list[str] = []
    approval_eur: int | None = None
    #: The ONLY tool names this preset puts within reach; empty means all of
    #: them. NOT optional decoration: `autonomous_with_limit` is safe precisely
    #: because it withholds `delete_record`, whose deletions carry no amount and
    #: so can never meet its euro threshold. A DTO that dropped this would hand
    #: the browser a preset that applies as "read+write+send above EUR 1000,
    #: everything reachable" -- the unattended-deletion configuration, under a
    #: name promising a limit.
    only: list[str] = []
    #: Usage limits applying the preset writes into the stored policy.
    limits: list[UsageLimitDTO] = []


class GuardrailAdjustableDTO(CamelModel):
    """One number on a `GuardrailDTO` the wizard lets an operator change
    before applying it. Mirrors `oc8.capas.guardrails.GuardrailAdjustable`
    field-for-field -- a read-only projection, not a reuse of the
    plugin-internal model, so the API contract stays independent of the
    manifest's on-disk shape."""

    field: str
    label: str
    label_translations: dict[str, str] = {}
    unit: str | None = None
    min: float | int | None = None
    max: float | int | None = None


class GuardrailDTO(CamelModel):
    """One named, documented ERP scenario from a plugin's `guardrails/*.toml`
    library entries (design §3-4). Mirrors `oc8.capas.guardrails.Guardrail`
    field-for-field, same reasoning as `GuardrailAdjustableDTO` above."""

    key: str
    label: str
    label_translations: dict[str, str] = {}
    summary: str
    summary_translations: dict[str, str] = {}
    use_case: str
    read: bool = False
    modify: bool = False
    approval_eur: float | None = None
    approval_actions: list[str] = []
    #: The ONLY tool names this guardrail puts within reach; empty means all
    #: of the connection's tools. See `GuardrailPresetDTO.only` for the full
    #: rationale (a euro threshold cannot gate a deletion).
    only: list[str] = []
    limits: list[UsageLimitDTO] = []
    adjustable: list[GuardrailAdjustableDTO] = []


class GuardrailAttributeDTO(CamelModel):
    """One named, typed value a connection's tools expose for a "with limits"
    Condition -- mirrors `oc8.capas.manifest.GuardrailAttribute`. The
    Conditions editor may only ever build a rule against an attribute
    listed here for the tool being edited; it never invents a field name."""

    key: str
    label: str
    label_translations: dict[str, str] = {}
    datatype: str = "number"
    enum_values: list[str] = []
    tools: list[str] = []


class McpLoginDTO(CamelModel):
    """A Credential-backed McpConnection -- name, department_id (None for a
    tenant-wide login, set when the login is scoped to one department),
    scopes, and connection health, never the credential's own field values
    (those are visible via GET /credentials, per that framework's own
    write-only-secrets discipline)."""

    id: str
    name: str
    credential_id: str
    department_id: str | None = None
    connected: bool
    scopes: list[str] | dict[str, object]
    health: dict[str, object] = {}


class McpConnectionDTO(CamelModel):
    id: str
    name: str
    transport: str
    server_url: str
    command: str = ""
    args: list[str] = []
    department_id: str | None = None
    #: In no department, and no run reaches it until it gets one
    #: (`connections.usable.needs_department`).
    needs_department: bool = False
    connected: bool
    scopes: list[str] = []
    health: dict[str, object] = {}
    #: Presets the connection's plugin ships, resolved from its manifest on
    #: disk -- empty for a connection whose plugin ships none or is no longer
    #: installed. Carried here so the browser learns them from the response it
    #: already fetches, not a second round trip.
    guardrail_presets: list[GuardrailPresetDTO] = []
    #: The connection's plugin's own `guardrails/*.toml` library (design §3-4),
    #: resolved from disk exactly as `guardrail_presets` is -- `None` for a
    #: plugin that ships no such folder (the common case) or is no longer
    #: installed, never an empty list standing in for "none". Additive to
    #: `guardrail_presets`, which keeps serialising unchanged as the
    #: connection's fallback generic presets.
    guardrail_library: list[GuardrailDTO] | None = None
    #: Whether the manifest connection declares a `value_spec`. Only then can
    #: a euro-threshold field in a preset ever affect a decision; the spec
    #: itself stays server-side.
    has_value_spec: bool = False
    #: The tools that reach people outside the organisation (the connection's
    #: `outward_tools` seam). Even an autonomous agent asks before these
    #: unless it was granted the outward tier, so a preset allowing them
    #: unasked only works on such an agent.
    outward_tools: list[str] = []
    #: Named, typed attributes this connection's tools expose for "with
    #: limits" Conditions, resolved from the manifest exactly like
    #: `guardrail_presets` -- empty for a connection whose plugin declares
    #: none (predates the generic condition model) or is no longer installed.
    guardrail_attributes: list[GuardrailAttributeDTO] = []
    #: The plugin this connection was created from (the same `_plugin_name`
    #: stamp `materialise.py` writes at enable time), or None for a connection
    #: an operator created by hand via "Add connection" rather than through a
    #: plugin's setup flow.
    plugin_name: str | None = None
    #: Which credential_types/*.toml entry a login for this connection must be
    #: (`ToolPackConnection.credential_type`, resolved from the manifest on
    #: disk exactly like `guardrail_presets`) -- lets a "New login" flow pick
    #: the right credential type automatically instead of asking the operator
    #: to choose from every registered type, most of which are irrelevant to
    #: this tool. None for a connection whose plugin doesn't declare one yet
    #: (predates the Unified Credentials Framework) or is no longer installed.
    credential_type: str | None = None


class HttpTestCallResultDTO(CamelModel):
    """One test call of an HTTP API tool; `excerpt` never carries a secret.
    `content_withheld`: the API answered, and the caller may not see what
    (`excerpt` is empty for that reason)."""

    ok: bool
    status: int | None = None
    duration_ms: int = 0
    excerpt: str = ""
    truncated: bool = False
    error_class: Literal["auth", "token", "blocked", "unreachable", "http"] | None = None
    message: str = ""
    content_withheld: bool = False


class HttpToolDTO(CamelModel):
    name: str
    description: str = ""
    method: str = "GET"
    url_template: str = ""
    param_schema: dict[str, Any] = Field(default_factory=dict)
    param_locations: dict[str, str] = Field(default_factory=dict)
    body_param: str | None = None
    group: str = ""


class HttpToolScopesDTO(CamelModel):
    read: list[str] = Field(default_factory=list)
    modify: list[str] = Field(default_factory=list)


class HttpLoginShapeDTO(CamelModel):
    """A connection's login without its secret."""

    kind: str
    location: str | None = Field(default=None, alias="in")
    name: str | None = None
    username: str | None = None
    token_url: str | None = None
    client_id: str | None = None
    scope: str | None = None


class ImportMetadataDTO(CamelModel):
    source_url: str | None = None
    fingerprint: str = ""
    imported_at: str = ""
    title: str = ""
    version: str = ""


class HttpToolsSnapshotDTO(CamelModel):
    connection_id: str
    name: str
    base_url: str
    http_tools: list[HttpToolDTO]
    scopes: HttpToolScopesDTO
    auth: HttpLoginShapeDTO | None = None
    openapi: ImportMetadataDTO | None = None


class ConnectionToolNamesDTO(CamelModel):
    names: list[str] = []
    #: Same names split by `authz.pdp.required_right`'s classification, so a
    #: guardrail editor can show the one checkbox (Read xor Modify) that
    #: actually applies to a given tool instead of both -- a tool is never
    #: both at once (`required_right` fails closed to "modify" for anything
    #: unlisted in the connection's `scopes`, so `read` here is a strict
    #: subset of `names`, never the other way around).
    read: list[str] = []
    modify: list[str] = []


class ToolLabelDTO(CamelModel):
    """One tool's human label, resolved for the browser.

    English source strings plus every translation the pack's own `i18n/*.po`
    catalogs carry, the same `<field>Translations` arrangement
    `GuardrailPresetDTO` uses -- the frontend picks a locale with
    `resolveTranslation()` and never parses a manifest or a catalog itself.
    """

    tool: str
    verb: str
    object: str = ""
    running: str = ""
    verb_translations: dict[str, str] = {}
    object_translations: dict[str, str] = {}
    running_translations: dict[str, str] = {}


class ModelLabelDTO(CamelModel):
    """One entity value's human plural, e.g. `crm.lead` -> "deals"."""

    key: str
    label: str
    label_translations: dict[str, str] = {}


class ConnectionToolLabelsDTO(CamelModel):
    """Everything the step timeline needs to write one row's sentence without
    knowing anything about the connected software.

    `read`/`modify` are carried alongside the labels on purpose: they are the
    SECOND tier of the label resolution order (a tool with no declared label
    still becomes "Read from odoo" / "Changed something in odoo"), and
    fetching them from a second endpoint would let a timeline render raw tool
    names for as long as that request was in flight.
    """

    connection: str
    labels: list[ToolLabelDTO] = []
    model_labels: list[ModelLabelDTO] = []
    read: list[str] = []
    modify: list[str] = []


class RenderedComponentDTO(CamelModel):
    """One render_component call's durable record -- the raw dict stored in
    `agent_run.context["rendered_components"]` / `chat_message.
    rendered_components` (control_tools.py's `ControlOutcome.
    rendered_component`) is `{"component_key": ..., "props": ...}`, plain
    Python, not itself a CamelModel. Typing every consumer's field as THIS
    model (instead of a raw `dict[str, object]`) is what makes
    `component_key` actually reach the wire as `componentKey` -- a field
    typed as a bare dict bypasses CamelModel's alias generator entirely, so
    the frontend's `c.componentKey` lookup silently read `undefined` and
    rendered nothing, on every durable (non-live-WS) path."""

    component_key: str
    props: dict[str, object] = {}


class TodoDTO(CamelModel):
    """One item from the agent's most recent `todo_write` call (control_tools.py's
    `ControlOutcome.todos`). The list is whole-list-replace, not append-only --
    this is always the agent's current full todo list, not a history of edits."""

    content: str
    status: str


class AgentToStartDTO(CamelModel):
    """An agent the caller may start (`POST /agents/{id}/run`)."""

    id: uuid.UUID
    name: str
    role_title: str
    status: str
    department_id: uuid.UUID
    department_name: str
    #: A watch of theirs on the company overview may start it, which takes more: it goes on
    #: while they are away.
    by_watch: bool


class RunDTO(CamelModel):
    id: str
    agent_id: str
    state: str
    #: Of a run started from a thing of the company overview, what the agent got of it when
    #: it last began to work: `nothing` where it is hidden from the person or the agent, or
    #: gone, which is not told apart; `not_read` where a system did not answer. None before
    #: that, and for every other run.
    thing: Literal["given", "nothing", "not_read"] | None = None
    phase: str | None = None
    output: str | None = None
    #: Why a `failed` run failed, in words an operator can act on (see
    #: `oc8.api.v1.run.failure_reason`). None for every other state, and for a
    #: failed run that recorded no reason.
    failure_reason: str | None = None
    steps: int = 0
    tool_calls: list[dict[str, object]] = []
    task_id: str | None = None
    question: str | None = None
    # AgentRun.updated_at, i.e. the run's heartbeat (see runtime/reconcile.py's
    # HEARTBEAT_SECONDS/ABANDONED_AFTER) -- lets the frontend tell a run that's
    # genuinely wedged from one that's just doing a slow step.
    updated_at: str
    # Durable copy of every render_component call this run made (agent/engine.py's
    # RunResult.rendered_components / internal_agent.py's ctx["rendered_components"]).
    # Unlike the live-only `run.component_rendered` WS event, this survives a page
    # reload or an unattended run nobody watched live.
    rendered_components: list[RenderedComponentDTO] = []
    # Same durability reasoning as rendered_components, for the agent's most
    # recent todo_write call (agent/engine.py's RunResult.todos / internal_agent
    # .py's ctx["todos"]). Empty means either the agent never called todo_write,
    # or it cleared the list on its last call -- both render as "no todos".
    todos: list[TodoDTO] = []
    #: The version this run is pinned to (`agent_run.agent_version_id`), by
    #: NUMBER rather than id -- that is what the Versions tab shows and what
    #: `GET /agents/{id}/versions/{n}` is addressed by, so a transcript can link
    #: straight to the configuration that produced it.
    #:
    #: Null for a run created before version pinning existed. Migration 0099
    #: deliberately did not backfill those: inventing a version for a historical
    #: run is a claim about the past nothing can support, and the runtimes
    #: already treat null as "read the live row".
    agent_version_no: int | None = None
    # One entry per model step (oc8.runtime.step_record), in step order:
    # {"step", "modelWaitMs", "ttftMs", "toolWaitMs", "stepWallMs"}. Unlike
    # tool_calls above, this is NOT a verbatim pass-through: the stored JSONB
    # (context["stepTimings"]) keeps the snake_case keys
    # oc8.agent.harness.step_timing writes (model_wait_ms, ttft_ms, etc) --
    # that format must never change, since the eval CLI and that module's own
    # latency_lines() read it directly. run_to_dto translates each entry to
    # the camelCase shape above via oc8.runtime.step_record.step_timing_dto
    # before it ever reaches this field.
    #
    # Empty for a run older than this field, and for a run whose runtime
    # never recorded one: the timeline renders a missing duration as nothing
    # at all rather than as zero.
    step_timings: list[dict[str, object]] = []
    #: What this reader may do with the run now, so the app offers nothing its
    #: routes refuse (`oc8.api.v1.run.reader_doors`): answer what it asks, now
    #: or later (`POST /runs/{id}/answer`), and the route that stops it for them
    #: (`/cancel` or `/stop`). Filled where ONE run is read and for what Oscar
    #: delegated, not on other lists.
    may_answer: bool = False
    stop_via: Literal["cancel", "stop"] | None = None
    #: The run asks as this reader: a login they connect is the one a data-rights
    #: refusal misses (`connection_required`). Filled like the two above.
    login_is_yours: bool = False
    #: Why a tool call could not run: `{integration, provider, label, reason}`
    #: (connections design). The chat and the run history show a "connect"
    #: call to action for it.
    connection_required: dict[str, Any] | None = None
    #: Tools a listing skipped for an admin's configuration error (an
    #: incomplete or ambiguous login): `[{tool, integration, label, reason,
    #: missing}]`. Non-blocking; the chat shows a quiet line for each.
    tool_notices: list[dict[str, Any]] = []
    #: A tool call the department frame (or the agent's own guardrails)
    #: withholds: `{connection, tool, label, right, reason, scope,
    #: departmentId, agentId}` (oc8.connections.tool_denied). The chat and the
    #: run history say which tool and where an admin allows it.
    tool_denied: dict[str, Any] | None = None
    #: Data rights blocked a tool call, and there is no login to connect for it
    #: (`oc8.data_rights.decide.ACCESS_REFUSED`). Never says for what.
    access_refused: bool = False
    #: A call a person approved was not made: its system was renamed or removed
    #: since (`oc8.approvals.changed_system`). Filled by `reader_doors`, for a
    #: reader who may see the card.
    system_changed: bool = False
    #: A stop asked of the run while it is still going (`Wird gestoppt …`):
    #: when (the run_cancellation row), and whether it was forced. None once
    #: the run has ended, and for a run nobody stopped.
    stop_requested_at: str | None = None
    force_requested: bool = False
    #: The run read data the caller may not see (`data_rights.results`): what it
    #: made of it is left out, its state, times and cost are not.
    content_hidden: bool = False


class StoppedRunDTO(RunDTO):
    """What `POST /runs/{id}/cancel` answers: the run as it is now, and whether
    it is still on its way to its end (`Wird gestoppt …`) -- false once it has
    ended, as a stop of a parked or ownerless run may do at once."""

    stopping: bool


class RunSummaryDTO(CamelModel):
    """One row of an agent's run history (`GET /agents/{id}/runs`).

    Deliberately NOT a `RunDTO`: that one carries every tool call and every
    step's reasoning, which is what the detail view fetches for the ONE run an
    operator opens (`GET /runs/{id}`), not what a page of twenty rows needs.
    """

    id: str
    agent_id: str
    state: str
    #: What started the run: manual, cron, event, webhook, delegation,
    #: decision, handoff or chat (`agent_run.source`).
    source: str
    created_at: str
    #: The first transition into `running`; None for a run that never started.
    started_at: str | None = None
    #: The transition into a terminal state; None while the run is still open.
    finished_at: str | None = None
    #: finished_at - started_at, or None while either is missing.
    duration_ms: int | None = None
    steps: int = 0
    #: The first characters of the task / answer, never the whole text.
    task_excerpt: str | None = None
    output_excerpt: str | None = None
    failure_reason: str | None = None
    #: As on `RunDTO`.
    content_hidden: bool = False


class ActiveRunDTO(CamelModel):
    run_id: str
    reply_to_id: str | None = None
    state: str
    #: A stop asked of it (`Wird gestoppt …`), as on `RunDTO`.
    stop_requested_at: str | None = None
    force_requested: bool = False


class ContextRefViewDTO(CamelModel):
    """A pinned ref as the caller sees it now. `available` is False when the
    caller can no longer see it; the label is then the one stored at pin time.
    Of a `thing` none is stored, so it is empty then; `not_read` says that it
    could not be looked up just now, and may be there all the same."""

    kind: str
    id: str
    label: str
    available: bool
    not_read: bool = False


class ChatSessionDTO(CamelModel):
    id: str
    agent_id: str
    title: str
    created_at: str
    last_message_at: str | None = None
    model_override_id: str | None = None
    kind: str = "chat"
    active_runs: list[ActiveRunDTO] = []
    #: True when the caller sees this chat through a read-only share (C5).
    read_only: bool = False
    #: The question this chat's active run is parked on, if any (spec §4.1).
    pending_question: PendingQuestionDTO | None = None
    task_id: str | None = None
    #: The chat's pinned context, re-checked for the caller. Filled on the
    #: single-chat routes; the list leaves it empty.
    pinned_refs: list[ContextRefViewDTO] = []
    project_id: str | None = None
    #: Pinned chats list first.
    pinned: bool = False
    #: The sticky mode this chat is in ("agent"), or None.
    mode: str | None = None
    #: The reasoning level kept on this chat, or None for the default.
    effort: ReasoningLevel | None = None
    #: The last message of the branch the person reads (spec §5.3); None for
    #: a chat without a tree.
    current_leaf_id: str | None = None
    #: A chat that is not kept (spec §5.6): no feedback, pin, project or
    #: export, deleted when the person leaves it.
    temporary: bool = False
    #: The member's one lasting conversation with Oscar: first in the list,
    #: never deleted or renamed.
    main: bool = False


class BuilderChoiceDTO(CamelModel):
    id: str
    label: str


class BuilderTriggerSettingDTO(CamelModel):
    """One setting a proposed event trigger names, with the event's label for
    it when an enabled capa declares it (the key otherwise)."""

    key: str
    label: str
    label_translations: dict[str, str] = {}
    value: str


class BuilderTriggerDTO(CamelModel):
    kind: str  # cron | event
    cron_expression: str | None = None
    #: The zone the schedule will be read in (cron only).
    timezone: str | None = None
    event_source: str | None = None
    event_type: str | None = None
    task_text: str = ""
    #: A polled event's settings (`eventConfig`), in the order proposed.
    settings: list[BuilderTriggerSettingDTO] = []
    #: "Only start if ...": free text, shown like the task.
    precondition: str | None = None


class BuilderRuleReadingDTO(CamelModel):
    """How a rule a proposal replaces reads today."""

    text: str | None = None
    understood_as: dict[str, str] | None = None


class BuilderCheckPathDTO(CamelModel):
    """How a proposed record condition is checked: read with `read_tool`
    (`read_tool_label` as the system names it), comparing `field`."""

    read_tool: str
    read_tool_label: str
    field: str


class BuilderRuleDTO(CamelModel):
    """One rule a Copilot proposal sets, as the card shows it: its status
    (`pending` ⏳, `checkable` ✅, `uncheckable` ⚠️) and what it was
    understood as, worded from the rule itself."""

    id: str
    connection: str | None = None
    tool: str | None = None
    kind: str | None = None
    state: str | None = None
    #: What the person or the Copilot wrote, for a rule read from text.
    text: str | None = None
    #: "Verstanden als …": {"de": …, "en": …}; None while it is not understood.
    understood_as: dict[str, str] | None = None
    check: str = "pending"
    #: Why it is not ✅ yet, e.g. "not_understood".
    reason: str | None = None
    #: "Ersetzt": the rule of the same id it replaces, as it reads today.
    replaces: BuilderRuleReadingDTO | None = None
    #: A `never` of the same proposal outranks it (the builder's "changes stay
    #: off" rule on a system the department's frame does not list).
    overridden: bool = False
    #: The own action it is scoped to (its id), when it is.
    own_action: str | None = None
    #: How oc8 checks each record condition: the read tool (and its label)
    #: and the whole field it compares. Never a value of the record.
    check_paths: list[BuilderCheckPathDTO] = []
    #: Why it is not ✅ yet, in plain words ({"de": …, "en": …}).
    reason_words: dict[str, str] | None = None


class BuilderOwnActionDTO(CamelModel):
    """An own action a Copilot proposal adds, as the card shows it: what it
    is recognised by and its check. The person's click adds it."""

    id: str
    label: str
    connection: str
    tool: str
    match: dict[str, Any] = {}
    check: str = "pending"
    reason: str | None = None
    reason_words: dict[str, str] | None = None
    understood_as: dict[str, str] | None = None


class BuilderAgentDTO(CamelModel):
    id: str
    name: str
    status: str


class BuilderFieldDTO(CamelModel):
    key: str
    label: str
    type: str
    currency: str | None = None


class BuilderDatasetDTO(CamelModel):
    key: str
    label: str
    grain: str
    field_count: int
    fields: list[BuilderFieldDTO] = []


class BuilderBlockDTO(CamelModel):
    """One block of a proposed dashboard."""

    type: str
    title: str | None = None
    #: The datasets and fields it is made of, as "dataset.field" or "dataset".
    shows: list[str] = []
    #: What an artifact block shows.
    artifact_ref: str | None = None


class BuilderBoardDTO(CamelModel):
    """The dashboard a builder proposal creates or changes."""

    #: The board changed, or once applied the board created; None before.
    board_id: str | None = None
    mode: Literal["create", "update"]
    title: str = ""
    #: None where the proposal leaves it as it is. Free text, like the mission.
    description: str | None = None
    datasets: list[BuilderDatasetDTO] = []
    block_count: int = 0
    #: Empty for a reader who does not get the words.
    blocks: list[BuilderBlockDTO] = []
    #: The earlier version a change brings back.
    restores_version: int | None = None


class BuilderNarrowedDTO(CamelModel):
    """Something of what the new agent may use, beside its systems."""

    key: str
    value: str


class AgentBuilderDTO(CamelModel):
    """One "Agent anlegen" card (Copilot Agent Builder §3.3). The mission is
    the member's own content in their own chat: the owner and the approver
    deciding about exactly that text read it; any other reader gets it blank.

    The owner sends it to that approver, so the card has a place for every text of the
    proposal (`tests/copilot/test_builder_shown.py`), and is sent as `revision` shows it."""

    id: str
    #: What is shown, for `POST /copilot/builder/{id}/request`.
    revision: int
    status: str  # draft | awaiting_approval | applied | rejected | expired | superseded
    session_id: str | None = None
    #: None while the agent goes into a department the proposal creates
    #: (`new_department`); once applied, the department it was created in.
    department_id: str | None = None
    department_name: str = ""
    #: The proposal creates `department_name` for its agent.
    new_department: bool = False
    #: Of the department it creates.
    department_goal: str = ""
    department_icon: str = ""
    name: str
    role_title: str = ""
    mission: str = ""
    #: Missions the same proposal sets before that one.
    earlier_missions: list[str] = []
    model: BuilderChoiceDTO | None = None
    skills: list[BuilderChoiceDTO] = []
    triggers: list[BuilderTriggerDTO] = []
    systems: list[str] = []
    narrowed: list[BuilderNarrowedDTO] = []
    #: The agent's basic setting, when the proposal sets one.
    basic: str | None = None
    rules: list[BuilderRuleDTO] = []
    #: "Wird entfernt": every rule the proposal removes, as it reads today.
    removed_rules: list[BuilderRuleDTO] = []
    #: The own actions the proposal adds, each with its check.
    own_actions: list[BuilderOwnActionDTO] = []
    expires_at: str | None = None
    #: The caller may press "Anlegen" now.
    may_create: bool = False
    #: The caller may press "Zur Freigabe senden" now.
    may_request: bool = False
    #: The caller is not the owner (an approver or reviewer reading it).
    read_only: bool = False
    #: Why the last apply was refused (`agent_builder` code), and at which step.
    refusal: str | None = None
    failed_step: int | None = None
    #: Why that step failed (`InvalidOperation.reason` code), when it said.
    failed_reason: str | None = None
    rejected_reason: str | None = None
    agent: BuilderAgentDTO | None = None
    #: "board" for a board-only proposal: no new agent, so `name`, `role_title`
    #: and `mission` are empty and the department is the board's (or its
    #: producing agent's).
    kind: Literal["agent", "board"] = "agent"
    #: Fixed codes for what was left out on apply and what the person does
    #: next, e.g. "trigger_needs_login": a polled event's trigger skipped
    #: because the new agent had no login to listen on yet.
    notices: list[str] = []
    board: BuilderBoardDTO | None = None
    #: The others, where the proposal has more than one.
    more_boards: list[BuilderBoardDTO] = []
    #: "blocked" while an administrator blocks a system the proposal was worded from: none of
    #: its words are here, for nobody, and it is neither sent nor applied.
    hidden_because: Literal["blocked"] | None = None


class BuilderRequestDTO(CamelModel):
    """ "Zur Freigabe senden": the `revision` of the card the person has before them."""

    revision: int | None = None


class ContextSearchItemDTO(CamelModel):
    """One `#` search hit. The member's own picker, not the model's context:
    restricted items may appear here."""

    kind: str
    id: str
    label: str
    hint: str | None = None
    #: False for a data source that is not connected.
    connected: bool = True


class BrowseEntryDTO(CamelModel):
    id: str
    name: str
    is_folder: bool
    size: int | None = None
    content_type: str | None = None
    kind: str | None = None
    note: str | None = None
    #: An app entry's name in every locale its capa's `i18n/*.po` translates
    #: it into. Empty for any other entry: a folder's name is the user's own.
    name_translations: dict[str, str] = {}


class BrowseListingDTO(CamelModel):
    entries: list[BrowseEntryDTO]
    #: True when the source holds more entries than are listed.
    truncated: bool


class ChatProjectDTO(CamelModel):
    id: str
    name: str
    instructions: str
    pinned_refs: list[ContextRefViewDTO]
    created_at: str


class ChatModelOptionDTO(CamelModel):
    id: str | None
    label: str
    provider: str
    locality: str
    is_default: bool
    #: Whether this model can think; the composer shows the reasoning-level
    #: control only then. For "Auto", the agent's default model's value.
    supports_reasoning: bool = False
    #: The level that applies without a chat pick, or "custom" for a
    #: configured value that maps to no level.
    default_effort: str = "balanced"


class FileAttachmentDTO(CamelModel):
    id: str
    filename: str
    content_type: str
    size_bytes: int
    is_image: bool
    created_at: str
    #: An audio chat file's transcription: 'transcribing', 'done' or
    #: 'failed'; None for any other file.
    transcription: str | None = None
    #: Why a failed one has no transcript: a code the UI words itself, and
    #: oc8's own sentence as the fallback.
    transcription_note_code: str | None = None
    transcription_note: str | None = None


class ChatContextRefDTO(CamelModel):
    kind: str
    id: str
    label: str


class ChatModeDTO(CamelModel):
    """One slash command the composer may offer (§5.2). Served from
    `oc8.chat.modes` so the picker and the enforcement cannot disagree about
    which commands exist.

    `summary` is ENGLISH -- backend strings are. The frontend translates a key
    it knows and falls back to this text for one it does not, so a mode added
    later is readable without a frontend release.
    """

    key: str
    summary: str
    allows_tools: bool
    allows_writes: bool
    #: Stays on the chat after the turn that set it (`PUT .../mode` keeps it).
    sticky: bool = False


class ChatMessageDTO(CamelModel):
    id: str
    session_id: str
    role: str
    content: str
    run_id: str | None = None
    rendered_components: list[RenderedComponentDTO] = []
    created_at: str
    attachments: list[FileAttachmentDTO] = []
    #: How this turn was asked -- see `oc8.chat.modes`. Null for an ordinary
    #: message. The composer renders it as a badge on the sent turn.
    mode: str | None = None
    context_refs: list[ChatContextRefDTO] = []
    author_member_id: str | None = None
    author_name: str | None = None
    reply_to_id: str | None = None
    #: The message this one follows in the tree; None for the first one.
    parent_id: str | None = None
    #: Typed parts (e.g. `{"type": "answers", "questions": [...], "answers":
    #: {...}}` for an answered question card). Null for plain-text turns.
    parts: list[dict[str, Any]] | None = None
    #: One-click replies from the `suggest_replies` part, derived for convenience.
    suggestions: list[str] = []
    #: The run read restricted data (`ChatMessage.restricted`). The chat shows
    #: such an answer's HTML previews without scripts.
    restricted: bool = False
    #: The reader may not see what the answer was made from (`chat.told`): its
    #: content, parts, components and suggestions are left out.
    content_hidden: bool = False
    #: Why, in the reader's own chat: `"blocked"`, from a system an administrator blocked.
    #: None: nothing is hidden, or there is another reason, which is not told.
    hidden_because: Literal["blocked"] | None = None


class ReportDTO(CamelModel):
    """One finished run that rendered at least one component -- the "My
    work" Reports list reads this, not `RunDTO` directly, since a report is
    read across MANY agents/runs at once rather than one run in focus."""

    run_id: str
    agent_id: str
    agent_name: str
    created_at: str
    rendered_components: list[RenderedComponentDTO] = []


class WorkspaceFileDTO(CamelModel):
    id: str
    filename: str
    content_type: str
    size_bytes: int
    run_id: str
    created_at: str


class WorkspaceFilesDTO(CamelModel):
    files: list[WorkspaceFileDTO] = []


class BudgetDTO(CamelModel):
    id: str
    department_id: str | None
    soft_limit_tokens: int | None
    hard_limit_tokens: int | None
    dollar_budget_usd: float | None = None
    dollar_reference_provider: str | None = None
    dollar_reference_model: str | None = None


class BudgetStatusDTO(CamelModel):
    scope: str  # "tenant" | "department"
    department_id: str | None
    soft_limit_tokens: int | None
    hard_limit_tokens: int | None
    current_tokens: int
    soft_exceeded: bool
    hard_exceeded: bool


class TriggerPollStatusDTO(CamelModel):
    """How polling goes for a trigger on a polled event (its
    `event_source_cursor` row). `last_error` names the exception and its
    message with the login's secrets removed (`oc8.events.sources`)."""

    last_polled_at: str | None = None
    last_ok_at: str | None = None
    last_error: str | None = None
    last_error_at: str | None = None
    #: Why the source last left an event out, and when (`PollResult.skipped`).
    last_skipped: str | None = None
    last_skipped_at: str | None = None


class TriggerEventConfigOptionDTO(CamelModel):
    value: str
    label: str
    label_translations: dict[str, str] = {}


class TriggerEventConfigFieldDTO(CamelModel):
    """A setting a trigger on the event takes (`TriggerConfigField`)."""

    key: str
    label: str
    #: The capa's translations of `label`, by locale.
    label_translations: dict[str, str] = {}
    #: text | boolean | select | list: what `eventConfig` holds under `key`
    #: (a string, a boolean, a string, a list of strings).
    kind: str = "text"
    #: As the manifest writes it: "true"/"false" for a boolean, comma
    #: separated for a list.
    default: str = ""
    #: Filled from this key of the login's connection setup when left empty.
    default_from: str = ""
    help: str = ""
    help_translations: dict[str, str] = {}
    required: bool = False
    #: The static choices of a select or a list.
    options: list[TriggerEventConfigOptionDTO] = []
    #: Set when the choices come from the connection: the editor asks
    #: GET /agents/{id}/trigger-events/{source}/{type}/options/{key}.
    options_from: str = ""
    #: A list's size limit; 0 for every other kind.
    max_items: int = 0


class TriggerSettingOptionDTO(CamelModel):
    value: str
    label: str


class TriggerSettingOptionsDTO(CamelModel):
    """The choices of a trigger setting, read from the connection."""

    options: list[TriggerSettingOptionDTO] = []
    #: False: they could not be read; the editor takes a typed value.
    available: bool = True
    truncated: bool = False


class TriggerEventDTO(CamelModel):
    """An event a trigger may listen on (`oc8.automation.catalogue`)."""

    source: str
    type: str
    label: str
    label_translations: dict[str, str] = {}
    description: str = ""
    description_translations: dict[str, str] = {}
    #: Core polls an outside system for it; the trigger editor gives it a tab.
    polled: bool = False
    #: Pushed to the capa's webhook instead of polled (`polled` is true too):
    #: the status line speaks of messages, not checks.
    pushed: bool = False
    #: For a polled event: the tool key whose fixed login the trigger listens
    #: on (`AgentToolAccess.tool_key`); None otherwise.
    tool_key: str | None = None
    config: list[TriggerEventConfigFieldDTO] = []
    #: The trigger editor's name for its tab; the editor falls back to `label`.
    editor_label: str = ""
    editor_label_translations: dict[str, str] = {}
    #: The task text the editor suggests for a new trigger on it.
    task_default: str = ""
    task_default_translations: dict[str, str] = {}
    #: The display name of the capa it comes from (its name when it has none),
    #: to tell two events with the same tab name apart.
    source_label: str = ""
    source_label_translations: dict[str, str] = {}
    #: Only a flow's trigger may listen on it (a finished-event); an agent's
    #: trigger editor leaves it out.
    flow_only: bool = False


class TriggerDTO(CamelModel):
    id: str
    agent_id: str
    kind: str  # cron | event | webhook
    task_text: str
    #: What a person calls it; None for one never named.
    name: str | None = None
    enabled: bool
    cron_expression: str | None = None
    #: The zone the cron expression is read in; None = UTC (saved before
    #: triggers carried a zone).
    timezone: str | None = None
    next_run_at: str | None = None
    last_run_at: str | None = None
    event_source: str | None = None
    event_type: str | None = None
    created_by_member_id: str | None = None
    #: The owner's display name, for showing whose trigger it is.
    created_by_name: str | None = None
    acts_for_creator: bool = False
    #: kind='webhook' only: it delivers what people outside wrote.
    carries_messages: bool = False
    #: Shown to its creator only: the agent changed since they last saved this
    #: trigger, so it no longer acts through their own account until they save
    #: it again (connection_required "schedule_needs_confirmation").
    needs_confirmation: bool = False
    #: Its agent is in a department with an owner: what changed there is
    #: confirmed on the owner's confirmation card, not by saving the trigger
    #: again -- a save confirms nothing it did not hold before (Ruling FR-C1).
    owner_confirms: bool = False
    #: kind='webhook' only -- the full POST /webhooks/{token} URL, built
    #: server-side from the same base URL external OAuth redirects use
    #: (oauth_redirect_base_url). Not one-time-reveal: unlike a password, an
    #: operator needs to come back and re-copy this into the external
    #: system's config, possibly more than once.
    webhook_url: str | None = None
    #: A polled event's trigger: the organisation login it listens on (the
    #: agent's fixed login for the event capa's tools) and its settings.
    event_target_credential_id: str | None = None
    #: The same when that login is an OAuth connection (never both).
    event_target_oauth_connection_id: str | None = None
    event_config: dict[str, Any] = {}
    #: An event trigger's "Only start if ..." text; None for none.
    precondition: str | None = None
    #: A polled event's trigger only; None for every other trigger.
    poll_status: TriggerPollStatusDTO | None = None
    #: Why the system last switched it off or skipped it, e.g.
    #: "event_target_changed" when the agent's login for it changed.
    last_skip_reason: str | None = None


class AuthConfig(CamelModel):
    mode: str  # "dev" | "community"
    #: "external" when the deployment registered a member inviter
    #: (oc8.workspace.inviter): invitations then ask for a role and no password.
    member_invites: str = "local"
    auth_server_url: str
    realm: str
    client_id: str
    #: Whether this instance already has an administrator, so the browser can
    #: show the login form instead of the first-run setup form. Without it the
    #: login page had to guess, guessed "not initialized" every time, and an
    #: operator whose session expired was asked to create an account that
    #: already existed -- discovering the truth only from the 422 that
    #: followed. Only meaningful for `community`; `false` for `dev`, which
    #: does not have a setup form at all.
    initialized: bool = False
    #: True when `OC8_DEMO=true`: the ACME showcase seed (bilingual mock data)
    #: is what this instance is for. The UI can show a Demo badge; it does not
    #: by itself enable unauthenticated login -- that still needs `mode=dev`.
    demo: bool = False
    #: The identity provider's external SSO logout endpoint (RP-initiated
    #: logout), if it has one. None for the dev/community provider, which has
    #: no external session to terminate.
    sso_logout_url: str | None = None
    #: Where a person manages their own sign-in email and password at the
    #: identity provider (for example Keycloak's account console), from
    #: `OC8_ACCOUNT_MANAGEMENT_URL`. None when not configured; the screen then
    #: only says those details are managed elsewhere.
    account_management_url: str | None = None
    #: True when this deployment keeps people signed in on a device (the
    #: Community password provider with `OC8_REMEMBER_SESSION_DAYS` above 0).
    #: The profile's "Signed-in devices" panel shows only then.
    remember_sessions: bool = False


class SecretDTO(CamelModel):
    """Secret metadata only — the plaintext value is never serialized or returned."""

    id: str
    name: str
    kind: str
    key_version: str
    created_at: str


class ConnectionUsedByDTO(CamelModel):
    """What a credential is used by: departments enabled for it or wired to
    it, agents that chose it, and data sources that read it."""

    departments: list[str] = []
    agents: list[str] = []
    #: Names of the data sources that read it (a deletion never overrides
    #: them, not even forced).
    data_sources: list[str] = []


class CredentialDTO(CamelModel):
    """Credential metadata -- never the secret field values. Non-secret
    field values ARE included (they were never secret in the first place;
    an S3 credential's region is not sensitive)."""

    id: str
    name: str
    credential_type: str
    field_values: dict[str, Any]
    last_tested_at: str | None
    last_test_ok: bool | None
    created_at: str
    updated_at: str
    #: The departments this login is enabled for, or all of them.
    department_ids: list[str] = []
    all_departments: bool = False
    #: The agents it is granted to alone ("only this agent"): offered to
    #: no other agent while it is enabled for no department.
    agent_ids: list[str] = []
    #: Required field keys without a value.
    incomplete: list[str] = []
    used_by: ConnectionUsedByDTO = ConnectionUsedByDTO()


class CredentialTypeDTO(CamelModel):
    name: str
    display_name: str
    display_name_translations: dict[str, str] = {}
    fields: list[dict[str, Any]]


class AuditEventDTO(CamelModel):
    id: str
    seq: int
    ts: str
    actor_type: str
    actor_id: str | None = None
    category: str
    action: str
    resource: dict[str, Any]
    decision: str | None = None
    reason: str | None = None
    responsible_type: str | None = None
    responsible_id: str | None = None
    hash: str
    prev_hash: str


class AuditPageDTO(CamelModel):
    events: list[AuditEventDTO]
    next_before_seq: int | None = None


class AuditIntegrityDTO(CamelModel):
    status: str  # ok | broken | unverifiable | never
    verified_through_seq: int
    head_hash: str | None = None
    verified_at: str | None = None
    broken_at_seq: int | None = None
    # hash_mismatch | truncation, None unless status is "broken". The two need
    # different operator advice: a full re-verification is the remedy path for
    # a hash mismatch after a legitimate restore, but it can never clear a
    # truncation -- only the missing rows coming back does that.
    break_kind: str | None = None
    # Write-once residue: when a break was FIRST observed. Survives a later
    # successful full verification (which may legitimately set status back to
    # "ok"), so the operator screen can keep showing that integrity was once
    # in doubt.
    first_break_at: str | None = None
    # COUNT, not a seq. A seq range implies a claim about WHICH entries are
    # gone -- true for a head/trailing truncation, false for a deletion in the
    # middle of the chain (broken_at_seq there is just "the last verified
    # position", not "everything after this is missing"). The count is exact
    # either way: verified_count minus how many of those rows are still
    # present. None unless break_kind is "truncation".
    missing_count: int | None = None
    event_count: int


class OAuthStartDTO(CamelModel):
    authorization_url: str


class AdminConsentUrlDTO(CamelModel):
    url: str


class OAuthConnectionDTO(CamelModel):
    """Connection metadata only — token material is never serialized."""

    id: str
    provider: str
    account_label: str
    scopes: list[str]
    status: str
    client_source: str
    expires_at: str | None = None
    created_at: str
    grant_type: str = "authorization_code"
    #: Only for a connection that signs in with a certificate: the PUBLIC
    #: certificate to register with the identity provider, its SHA-1
    #: thumbprint as admin portals list it (upper-case hex), its SHA-256
    #: thumbprint (base64url, the `x5t#S256` value) and when it expires. The
    #: private key never leaves the secret store.
    certificate_pem: str | None = None
    certificate_thumbprint: str | None = None
    certificate_thumbprint_s256: str | None = None
    certificate_expires_at: str | None = None


class ConnectableIntegrationDTO(CamelModel):
    """An installed plugin a person or an admin can connect (connections design)."""

    name: str
    label: str
    summary: str
    tool_key: str
    kind: str  # "oauth" | "credential"
    provider: str | None = None
    credential_type: str | None = None
    #: The credential type's fields (label/help/placeholder plus translations),
    #: for the form; secrets are never pre-filled.
    credential_fields: list[dict[str, Any]] = []
    available: bool
    capa_id: str
    #: What making it available grants (the plugin's requested permissions).
    permissions: list[str] = []
    #: Opt-in permissions a person may switch on when connecting their own
    #: account: `{key, label, help, scopes}` (`StartOAuthRequest.scope_options`).
    scope_options: list[dict[str, Any]] = []
    #: An administrator allows no login of a person's own to it (`connections.blocked`).
    blocked: bool = False
    #: The names in the administrators' list that block it, where they are not its own.
    blocked_as: list[str] = []


class SystemDTO(CamelModel):
    """A system the "System verbinden" window can offer, installed or not
    (`GET /systems`). `scopes` says per scope whether this caller may connect it
    there (`None`) or why not (a refusal code), so the window never offers an
    option that would fail."""

    name: str
    label: str
    summary: str
    summary_translations: dict[str, str] = {}
    category: str | None = None
    kind: str  # "oauth" | "credential"
    tool_key: str
    credential_type: str | None = None
    #: The credential type's fields (label/help/placeholder plus translations).
    credential_fields: list[dict[str, Any]] = []
    installed: bool
    enabled: bool
    capa_id: str | None = None
    #: "window": the window connects it; "oauth": a person signs in (the existing
    #: flow); "admin": an administrator must make it available first.
    connect_via: Literal["window", "oauth", "admin"]
    scopes: dict[str, str | None]
    #: The login the asked-for context would use, and at which scope.
    connected_scope: str | None = None
    connected_credential_id: str | None = None
    #: Its records can be taken into the map (`[connections.world]`).
    world: bool = False


class ConnectionDTO(CamelModel):
    """One OAuth connection or credential as the Connections page shows it --
    metadata only, never a token, a secret ref or a secret value."""

    id: str
    kind: str  # "oauth" | "credential"
    integration: str | None = None
    provider: str | None = None
    credential_type: str | None = None
    account_label: str
    owner: str  # "me" | "organisation" | "member"
    owner_member_id: str | None = None
    owner_name: str | None = None
    status: str
    grant_type: str | None = None
    created_at: str
    created_by_name: str | None = None
    last_tested_at: str | None = None
    last_test_ok: bool | None = None
    #: A credential only: the departments it is enabled for, or all of them.
    department_ids: list[str] = []
    all_departments: bool = False
    #: A credential only: required field keys without a value.
    incomplete: list[str] = []
    used_by: ConnectionUsedByDTO = ConnectionUsedByDTO()
    #: A sign-in only: the permissions it was granted (names, not tokens), so
    #: a reconnect can keep the optional ones already switched on. Empty for
    #: another member's sign-in: that is not said, and not that it has none.
    scopes: list[str] = []


class CredentialCheckDTO(CamelModel):
    ok: bool
    #: "auth" | "unreachable" | "address_refused" | "nothing_allowed" |
    #: "invalid"; None when ok.
    reason: str | None = None
    detail: str | None = None
    #: When ok and the login's validator said who it is (a bot's or an
    #: account's name): one short line, the far system's own word.
    label: str | None = None


class SystemConnectResultDTO(CamelModel):
    """What `POST /systems/connect` made: the tool, its connection row, the
    new login, the server's own test of it and whether the system was
    installed by this connect."""

    tool_key: str
    connection_id: str | None
    credential: ConnectionDTO
    check: CredentialCheckDTO
    installed_now: bool
    scope: str


class AgentToolAccessDTO(CamelModel):
    """The account one agent uses for one connectable tool."""

    tool_key: str
    integration: str
    label: str
    kind: str  # "oauth" | "credential"
    mode: str  # "default" | "user" | "fixed"
    default_mode: str  # "user" | "organisation"
    oauth_connection_id: str | None = None
    credential_id: str | None = None
    target_label: str | None = None
    target_owner_name: str | None = None
    #: A fixed binding whose connection or credential was removed.
    target_missing: bool = False
    #: A fixed binding the runtime refuses until its owner or an
    #: administrator saves it again (`binding_needs_confirmation`).
    needs_confirmation: bool = False
    #: "not_confirmed" | "agent_changed" when `needs_confirmation`.
    confirmation_reason: str | None = None
    #: Saving it again would not confirm it: the department's owner confirms
    #: on their card (`connections.confirmation.only_the_card_confirms`).
    owner_confirms: bool = False


class EffectiveLoginDTO(CamelModel):
    """The login an agent's tool uses for the person looking (their own
    chat), and where it comes from -- or why there is none."""

    #: The login's id (a credential, or for a sign-in tool the account).
    credential_id: str | None = None
    credential_name: str | None = None
    #: "agent" | "own" | "department" | "organisation" | "legacy"
    source: str | None = None
    #: None | "not_configured" | "ambiguous" | "incomplete" | "not_connected"
    #: | "login_unusable"
    reason: str | None = None
    #: `incomplete`: the required field keys the login leaves empty.
    missing: list[str] = []


class AccessOptionDTO(CamelModel):
    kind: str  # "user" | "oauth" | "credential"
    id: str | None = None
    label: str
    owner: str | None = None  # "organisation" | "me" | "member"
    owner_name: str | None = None


class DeviceLoginStartDTO(CamelModel):
    """What `POST /models/chatgpt-subscription/device/start` hands the
    frontend to show the user-facing code and start polling (Task 12).
    `expires_in` is used client-side to compute the `expiresAt` deadline
    echoed back on every `/device/poll` call -- see `DeviceLoginPollDTO`."""

    device_auth_id: str
    user_code: str
    verification_uri: str
    expires_in: int
    interval: int


class DeviceLoginPollDTO(CamelModel):
    """One poll attempt's outcome. Stateless on this end -- see
    `poll_chatgpt_device_login`'s docstring in catalog.py for why the
    `expired` deadline lives entirely on the request, not here."""

    status: Literal["pending", "complete", "expired", "error"]
    #: Set only when status == "complete".
    credential_id: str | None = None
    #: Set only when status == "error".
    error: str | None = None


class PermissionInfoDTO(CamelModel):
    """One right, in words the person ticking the box can act on.

    The refused ones are RETURNED with their reason rather than filtered out. A
    hidden control produces a support ticket asking where the setting went;
    a disabled one with a sentence beside it answers the question on the screen
    where it was asked.
    """

    permission: str
    label: str
    description: str = ""
    label_de: str = ""
    description_de: str = ""
    delegatable: bool
    #: Why a tenant-defined role may not hold it. Empty when it may.
    reason: str = ""


class RoleHolderDTO(CamelModel):
    """One person holding a role -- the blast radius of an edit, by name."""

    member_id: str
    subject: str
    display_name: str = ""


class RoleSummaryDTO(CamelModel):
    """A role on the list screen.

    `id` is null for a built-in role this tenant has no `role` row for. Both
    spellings exist in the wild -- provisioning writes five rows and Globex has
    one -- and the built-in ladder is identical either way because it is compiled
    in, so the list is built from code and the id is carried through only when
    there happens to be a row to address.
    """

    id: str | None = None
    name: str
    description: str = ""
    kind: str = "human"
    builtin: bool = False
    #: False for every built-in: their grants come from code, so an editor over
    #: one would save cleanly and change nothing at any gate.
    can_edit: bool = True
    #: How many people this edit would change. Shown BEFORE Save.
    holder_count: int = 0
    permissions: list[str] = []


class RoleDetailDTO(RoleSummaryDTO):
    """A role and the people holding it, which is what an edit is about.

    `holders` is a PREVIEW and `holder_count` is exact, and the asymmetry is the
    point: "how many people does this change" is the number an administrator is
    asked to decide on, and "which of them" is a list somebody reads. This DTO is
    the response model of `POST /roles`, `PUT /roles/{id}`, `DELETE /roles/{id}`
    and `PUT /members/{id}/role`, so an unbounded list put four hundred names into
    the body of every O(1) write on the five-hundred-person tenant, and four
    hundred chips on the screen. The cap is `api/v1/roles.HOLDER_PREVIEW`; the
    screen says how many it is showing whenever the two differ.
    """

    holders: list[RoleHolderDTO] = []


class RuntimeOptionDTO(CamelModel):
    """One entry in the runtime picker `GET /runtimes` returns.

    `id` is null for the built-in default -- there is no plugin row to name --
    and that entry is ALWAYS present and ALWAYS `available`, so a tenant that
    has installed no runtime plugin at all still has something to hire an
    agent onto. A plugin whose implementation cannot be loaded stays in the
    list with `available=False` rather than being dropped, so an
    administrator who installed it can see it and learn why it does not work
    instead of wondering where it went.
    """

    id: str | None
    name: str
    label: str
    summary: str
    capabilities: list[str]
    is_default: bool
    available: bool
    unavailable_reason: str | None = None


class VapidPublicKeyDTO(CamelModel):
    public_key: str


class WidgetInstanceDTO(CamelModel):
    """Write-path shape (`PutDashboardLayoutRequest`, the dashboard
    templates below): `type` is validated against the currently known
    widget types, so `PUT /dashboard/layout` correctly rejects an
    unknown/misspelled one outright. See `WidgetInstanceReadDTO` for the
    read-path counterpart, which deliberately does NOT share this
    constraint.
    """

    id: str
    type: Literal[
        "chat", "approvals", "reports", "budget", "activity", "tasks", "needs-me", "data_board"
    ]
    x: int = Field(ge=0, le=12)
    y: int = Field(ge=0, le=10000)
    w: int = Field(ge=1, le=12)
    h: int = Field(ge=1, le=1000)
    config: dict[str, Any] = Field(default_factory=dict)


class WidgetInstanceReadDTO(CamelModel):
    """Read-path shape for a stored widget instance: `type` is a plain
    `str`, not the write path's `Literal`. A widget instance can outlive its
    own type's registration -- a type renamed or retired while a member
    still has a tile of it stored -- and a `Literal` here would turn
    `GET /dashboard/layout` into a permanent 500 for that member, with no
    way to even load the dashboard to remove the offending tile. The
    frontend already renders a neutral fallback for an unrecognized type
    (`widget-frame.tsx`); this is what lets that fallback ever run.
    """

    id: str
    type: str
    x: int
    y: int
    w: int
    h: int
    config: dict[str, Any] = Field(default_factory=dict)


class DashboardLayoutDTO(CamelModel):
    widgets: list[WidgetInstanceReadDTO] = Field(max_length=50)
    template_id: str | None = None


class DashboardTemplateDTO(CamelModel):
    id: str
    name: dict[str, str]
    widgets: list[WidgetInstanceDTO]


class DashboardPresetDTO(CamelModel):
    id: str
    name: str
    widgets: list[WidgetInstanceReadDTO]
    scope: Literal["personal", "tenant"]
    #: Whether the CALLER is this preset's creator -- lets the frontend show a
    #: delete control without a second round trip. Deliberately not "may
    #: delete": a tenant-scoped preset is also deletable by anyone holding
    #: `settings:manage`, which the frontend already knows from `/governance`
    #: and can combine with this locally.
    mine: bool


class CoreLocaleDTO(CamelModel):
    locale: str
    native_name: str
    flag: str
    translations: dict[str, str]


class CoreI18nCatalogDTO(CamelModel):
    #: Every non-English locale a `.po` catalog exists for. English itself
    #: is never a key here -- it is the `msgid` source text the frontend
    #: already has inline, needing no lookup at all.
    locales: list[CoreLocaleDTO]


class CopilotProfileDTO(CamelModel):
    display_name: str
    avatar: dict[str, Any]
    paused_at: datetime | None = None
    status: str
    active_count: int
    agent_id: str
    #: The messenger chosen for notices and approvals; None: the last used.
    channel: str | None = None
    #: What its capa calls it, also when it is no longer linked.
    channel_label: str | None = None
    #: The member's own time zone; None: the organisation's.
    timezone: str | None = None


class CopilotOrganisationSkillDTO(CamelModel):
    """An organisation skill as the calling member's Copilot stands to it."""

    skill_id: str
    name: str
    description: str
    #: The systems the skill's procedure calls.
    systems: list[str]
    #: "everyone": an admin switched it on for all (not the member's to
    #: change); "mine": the member did; "off".
    state: Literal["everyone", "mine", "off"]


class CopilotOwnSkillDTO(CamelModel):
    """A skill the calling member wrote for their own Copilot."""

    id: str
    name: str
    description: str
    instructions: str
    enabled: bool
    updated_at: datetime


class CopilotMySkillsDTO(CamelModel):
    organisation: list[CopilotOrganisationSkillDTO]
    own: list[CopilotOwnSkillDTO]
    #: How many skills of their own a member may keep.
    max_own: int


class CopilotPersonalSkillOwnerDTO(CamelModel):
    """What an admin sees of a member's own skill: whose, and its name."""

    member_id: str
    member_name: str
    name: str
    enabled: bool


class ResponsibilityDTO(CamelModel):
    id: str
    title: str
    goal: str
    state: str
    next_step: str
    notify_rule: str
    origin_channel: str | None = None
    last_update_at: datetime | None = None
    created_at: datetime
    chat_session_id: str
    #: Set, with its words left out, while a system they come from is blocked.
    hidden_because: Literal["blocked"] | None = None


class FollowupDTO(CamelModel):
    id: str
    responsibility_id: str
    responsibility_title: str
    kind: str
    cron_expression: str | None = None
    timezone: str | None = None
    next_run_at: datetime | None = None
    ends_at: datetime | None = None
    enabled: bool
    last_skip_reason: str | None = None
    #: As of its responsibility, whose title it bears.
    hidden_because: Literal["blocked"] | None = None


class CopilotNoteDTO(CamelModel):
    id: str
    content: str
    created_at: datetime
    #: "pending": a lesson the Copilot proposes for the member to accept or
    #: reject; "approved" otherwise (rejected ones are not listed).
    status: str = "approved"
    #: "agent" (noted), "learned" (drawn from an outcome) or "manual".
    origin: str = "agent"
    #: Retired: recalled by no run, restorable (`POST .../restore`).
    archived: bool = False
    #: "always": Oscar has it in full in every conversation; "lookup": its title.
    kind: str = "lookup"
    #: The first line of a note without a title of its own.
    title: str = ""
    #: From then on Oscar is no longer given it, and the last day before it where the
    #: organisation is.
    expires_at: datetime | None = None
    last_day: str | None = None
    #: Written or reworded by the member: Oscar replaces it only when they agree.
    written_by_me: bool = False
    #: From protected knowledge: no conversation starts with it, whatever `kind` says;
    #: Oscar reads it when a question fits it.
    only_when_needed: bool = False
    #: It may hold restricted content, and Oscar is not set to a local model: only a turn on
    #: one is given it, whatever `kind` says.
    local_model_only: bool = False
    #: Why its text is kept back (`title` and `content` are empty then). "blocked": it is
    #: from a system an administrator has blocked for people's own logins since. It can
    #: still be deleted.
    hidden: str | None = None


class RunInputDTO(CamelModel):
    """A message written to a running run (spec §3.2)."""

    id: str
    text: str
    author_name: str
    created_at: str
    consumed_at: str | None = None
    consumed_step: int | None = None
    #: `steer` (read at the run's next step) or `next_turn` (queued: becomes
    #: the chat's next turn when the run ends, spec §5.5).
    delivery: Literal["steer", "next_turn"] = "steer"
    #: A `next_turn` input's "Web" switch: the turn it becomes may search the
    #: web (spec §10). Always false for `steer`.
    web: bool = False


class QueuedTurnDTO(CamelModel):
    """A chat send while an answer is still running (spec §5.5): not a turn
    yet, but a `next_turn` input on that run (`run_id`), which becomes the
    next turn when it ends."""

    queued: Literal[True] = True
    run_id: str
    input: RunInputDTO


class RunSteeringDTO(CamelModel):
    """What the composer under a running run may do: write to it (`may_write`
    -- still running, and the reader's to steer), and whether its runtime takes
    messages at all (`accepts_inputs`; when not, the composer offers Stop
    instead). `may_stop` alone: the reader's run, but not theirs to write to."""

    may_write: bool
    may_stop: bool
    accepts_inputs: bool
    inputs: list[RunInputDTO] = []


class LiveTriggerDTO(CamelModel):
    """The run's trigger line: `kind` is its source, `label` the name beside
    it ("Delegated by <label>", "From <label>")."""

    kind: str
    label: str | None = None
    #: A schedule's zone (IANA), so the client can say when it differs.
    timezone: str | None = None
    #: A delegation handed over by the tenant Assistant (Oscar): the client
    #: draws the octopus beside "Delegated by Oscar".
    delegator_is_assistant: bool = False


class LiveRunDTO(CamelModel):
    """A run on the Live timeline (spec §3.1). Deliberately no `task` and no
    `context`: for a colleague's chat run that would be their message text.
    For a colleague's run (under "All runs") `tool_calls`/`step_timings` are
    cut to step labels (Ruling 15, `api/v1/chat_live.py`). Its `output`, the
    final result, is kept and may quote their message -- deliberate: the spec
    gives managers that run's result."""

    id: str
    state: str
    source: str
    #: As on `RunDTO`.
    thing: Literal["given", "nothing", "not_read"] | None = None
    created_at: str
    trigger: LiveTriggerDTO
    output: str | None = None
    steps: int = 0
    tool_calls: list[dict[str, Any]] = []
    step_timings: list[dict[str, Any]] = []
    started_by: str | None = None
    #: A colleague's run under "All runs", cut to step labels (Ruling 15) --
    #: the client shows it as labels only and never watches it live.
    redacted: bool = False
    #: The cards the run rendered (`context["rendered_components"]`), so they
    #: outlive the live socket. Always empty for a `redacted` run.
    rendered_components: list[RenderedComponentDTO] = []
    #: A stop asked of the run while it is still going (`Wird gestoppt …`),
    #: as on `RunDTO`.
    stop_requested_at: str | None = None
    force_requested: bool = False
    #: As on `RunDTO`.
    content_hidden: bool = False


class LiveItemDTO(CamelModel):
    kind: str
    at: str
    message: ChatMessageDTO | None = None
    run: LiveRunDTO | None = None


class LiveTimelineDTO(CamelModel):
    """`next_before` is the cursor for the next older page, `None` at the
    start of the timeline."""

    session_id: str
    items: list[LiveItemDTO]
    next_before: str | None = None
    may_view_all_runs: bool


class CompleteOAuthDTO(CamelModel):
    connected: str
    connection: ConnectionDTO


class LocalizedTextDTO(CamelModel):
    en: str
    de: str


class NotificationDTO(CamelModel):
    id: uuid.UUID
    kind: str
    subject_id: uuid.UUID | None
    title: LocalizedTextDTO
    body: LocalizedTextDTO
    link: str
    created_at: datetime
    read: bool


class NotificationPageDTO(Page[NotificationDTO]):
    """`Page` plus the keyset cursor of the next page (None on the last)."""

    next_cursor: str | None = None


class UnreadCountDTO(CamelModel):
    count: int


class NotificationSettingDTO(CamelModel):
    kind: Literal[
        "board.available",
        "run.failed",
        "approval.decided",
        "agent.message",
        "batch.finished",
        "flow.finished",
        "approval.created",
        "clarification.created",
        "agent_learned",
        "agent_lesson_proposed",
        "agent_rule_suggested",
        "trigger.paused",
        "data_rights.review",
        "world.source_stopped",
        "world.own_stopped",
        "directory.changed_over",
        "world.watch",
        "messenger.link_ended",
    ]
    push_enabled: bool = True
    messenger_enabled: bool = True


class SolutionStageDTO(CamelModel):
    """One stage of a solution's flow, for the card's compact list."""

    id: str
    kind: str
    title: str | None = None
    #: Who the stage asks: the agent's name (a new agent's too), the
    #: approving department's, or the handoff's type and receiving department;
    #: "other_department" for a department the reader may not see.
    target: str = ""
    #: A handoff stage's type.
    handoff_type: str | None = None


class SolutionFlowDiffDTO(CamelModel):
    """What an edit does to the flow's version it was planned on, by stage id."""

    added: list[str] = []
    changed: list[str] = []
    removed: list[str] = []


class SolutionFlowTriggerDTO(CamelModel):
    """One trigger of a solution's flow, for the card: what starts the flow,
    whether it can be created, and -- once applied -- what became of it.
    Every one is created switched off."""

    index: int
    #: cron | webhook | event
    kind: str | None = None
    name: str | None = None
    cron_expression: str | None = None
    timezone: str | None = None
    event_source: str | None = None
    event_type: str | None = None
    #: A capa event's listening agent, by name (a new agent's planned name).
    listener: str | None = None
    #: A finished-event's source agent or flow, by name.
    source: str | None = None
    #: Why it cannot be created (checked when proposed); None when it can.
    refusal: str | None = None
    #: The right the reader lacks to create it, as "needs someone with X".
    needs: str | None = None
    message: str | None = None
    #: After apply: created | on_publish | refused | skipped.
    status: str | None = None
    reason: str | None = None


class ChangeLineDTO(CamelModel):
    """One field of a proposed change: which (a code the page words) and its new value in full."""

    field: str
    value: str


class ChangeDTO(CamelModel):
    """What one operation of a proposal changes, for who confirms it (`api.v1._changes`)."""

    #: None for a kind no list was made for: the card says that it does not show it.
    lines: list[ChangeLineDTO] | None = None
    #: The rules it sets, each with its status and "Verstanden als ..." (and what it
    #: replaces), every rule it removes, as read, and the own actions it adds.
    rules: list[BuilderRuleDTO] = []
    removed: list[BuilderRuleDTO] = []
    own_actions: list[BuilderOwnActionDTO] = []


class SolutionPartDTO(CamelModel):
    """One part of a Copilot solution card, with the reader's verdict: may
    they apply it, and if not, what it needs."""

    key: str
    #: department | agent | change | flow
    kind: str
    #: The department's or agent's name, the changed agent's, the flow's id.
    title: str = ""
    #: The goal, the role title, the change's operation, the stage count.
    detail: str = ""
    department_id: str | None = None
    department_name: str | None = None
    #: The department part an agent goes into, when the solution creates it.
    new_department: str | None = None
    allowed: bool = False
    needs: str | None = None
    message: str | None = None
    depends_on: list[str] = []
    blocked_by: list[str] = []
    #: A change the reader may make but not publish: applied to the working
    #: copy ("saved as draft, needs someone who may publish").
    unpublished: bool = False
    #: A new agent's model, skills and triggers (agent parts).
    model: str | None = None
    skills: list[str] = []
    triggers: list[BuilderTriggerDTO] = []
    #: All that a department, agent or change part does, step by step.
    changes: list[ChangeDTO] = []
    #: What applying a new agent will leave to do, as fixed codes:
    #: "hire_approval" (the hire gate holds it), "trigger_needs_login" (a
    #: trigger on a polled event is left out until it has a login).
    warnings: list[str] = []
    #: The flow part: the flow it edits (none for a new flow), its stages,
    #: what the edit changes, and whether a newer version was published since.
    #: The flow part edits an existing flow (`flow_id` says which, to who
    #: may see flows).
    edits_flow: bool = False
    flow_id: str | None = None
    stages: list[SolutionStageDTO] = []
    diff: SolutionFlowDiffDTO | None = None
    stale: bool = False
    #: The flow part's triggers, created switched off.
    flow_triggers: list[SolutionFlowTriggerDTO] = []


class SolutionIssueDTO(CamelModel):
    code: str
    message: str
    part: str | None = None
    step: int | None = None
    stage_id: str | None = None


class SolutionSkippedDTO(CamelModel):
    """A part apply left out, and why."""

    part: str
    kind: str
    needs: str | None = None
    department_id: str | None = None
    department_name: str | None = None
    blocked_by: list[str] = []
    message: str | None = None


class SolutionUnpublishedDTO(CamelModel):
    """A change applied to the agent's working copy, not published."""

    part: str
    needs: str
    message: str


class SolutionCreatedDTO(CamelModel):
    departments: dict[str, str] = {}
    agents: dict[str, str] = {}
    changes: list[str] = []


class SolutionDTO(CamelModel):
    """One Copilot solution card: its parts, what applying them did, and why
    the last apply was refused."""

    id: str
    status: str
    session_id: str | None = None
    summary: str = ""
    rationale: str = ""
    expires_at: str | None = None
    parts: list[SolutionPartDTO] = []
    #: The reader may apply at least one part now.
    may_apply: bool = False
    created: SolutionCreatedDTO | None = None
    skipped: list[SolutionSkippedDTO] = []
    unpublished: list[SolutionUnpublishedDTO] = []
    #: The stored flow draft (`GET /copilot/flow-drafts/{id}`), once applied.
    flow_draft_id: str | None = None
    refusal: str | None = None
    failed_part: str | None = None
    failed_step: int | None = None
    failed_reason: str | None = None
    issues: list[SolutionIssueDTO] = []
    #: Fixed codes per part for what apply left to do, e.g.
    #: `{"flow": ["flow_agent_awaiting_hire"]}`.
    notices: dict[str, list[str]] = {}
    #: Set, with nothing of its content beside it, while a system it was worded from is blocked.
    hidden_because: Literal["blocked"] | None = None


class FlowDraftDTO(CamelModel):
    """A solution's flow draft for the editor: resolved real agent ids, never
    a placeholder. Not published -- the person publishes it from the editor."""

    id: str
    spec: dict[str, Any]
    layout: dict[str, Any] | None = None
    flow_id: str | None = None
    base_semver: str | None = None
    expires_at: str | None = None
    #: The triggers the draft's first publish creates, switched off
    #: (`POST /flows` with `copilotDraftId`).
    triggers: list[SolutionFlowTriggerDTO] = []


class AgentIdeaDTO(CamelModel):
    """One agent idea for the empty Copilot chat. Both languages travel: the
    texts are catalogue data, not UI strings the frontend's t() knows."""

    key: str
    title: LocalizedTextDTO
    subtitle: LocalizedTextDTO
    prompt: LocalizedTextDTO


class BoardSummaryDTO(CamelModel):
    """One dashboard in a list. `stale` = no producing agent any more (banner
    "no longer updated"). `may_run` = the viewer may start the producing agent
    now (POST /agents/{agent_id}/run would admit them)."""

    id: str
    title: str
    description: str
    department_id: str
    agent_id: str | None
    agent_name: str | None
    stale: bool
    record_count: int
    last_recorded_at: str | None
    may_delete: bool
    may_run: bool
    #: May share and unshare: the same rule as `may_delete`.
    may_share: bool
    #: Visible to the caller only through a share, not through their own reach.
    shared_with_me: bool


class BoardShareDTO(CamelModel):
    """One share of a board: exactly one of member and department is set."""

    id: str
    member_id: str | None = None
    member_name: str | None = None
    department_id: str | None = None
    department_name: str | None = None
    created_at: str


class ShareTargetDTO(CamelModel):
    id: str
    name: str


class ShareTargetsDTO(CamelModel):
    """Who a board can be shared with, matching the search (at most 20 of each)."""

    members: list[ShareTargetDTO]
    departments: list[ShareTargetDTO]


class DataBoardDTO(BoardSummaryDTO):
    """A dashboard with its spec. Named `DataBoard...` because `BoardDTO` is the
    department task board."""

    spec: dict[str, Any]
    spec_version: int


class AgentBatchCountsDTO(CamelModel):
    queued: int = 0
    running: int = 0
    waiting: int = 0
    done: int = 0
    failed: int = 0
    skipped: int = 0


class AgentBatchCreatorDTO(CamelModel):
    id: str
    name: str


class AgentBatchDTO(CamelModel):
    id: str
    agent_id: str
    name: str
    status: Literal[
        "draft", "rehearsing", "ready", "running", "paused", "completed", "cancelled", "failed"
    ]
    pause_reason: Literal["manual", "token_cap", "tenant_inactive", "agent_paused"] | None = None
    error: str | None = None
    instruction: str
    columns: list[str]
    result_columns: list[dict[str, Any]]
    token_cap: int
    tokens_used: int
    rehearsal_tokens: int
    counts: AgentBatchCountsDTO
    row_count: int
    #: Version the batch is frozen to (null until rehearsed or started) and the
    #: agent's current one.
    version_no: int | None = None
    current_version_no: int | None = None
    created_by: AgentBatchCreatorDTO
    #: Pause and cancel: the creator, or anyone whose run:control reach
    #: admits the agent.
    may_control: bool
    #: Resume, retry: the creator inside their run:start reach, the agent
    #: not archived (rows start, acting as the creator).
    may_resume: bool
    may_edit: bool
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    #: The first rows of the sheet; filled on upload and on the detail.
    preview: list[dict[str, str]] = []
    #: The flow run a flow's batch belongs to: it runs by itself, so it can
    #: only be cancelled (no pause, resume, retry or cap edit).
    flow_run_id: str | None = None
    #: Whether a file was uploaded for it ("Original file"); a flow's batch
    #: has none.
    has_source: bool = True


class AgentBatchesDTO(CamelModel):
    available: bool
    unavailable_reason: Literal["runtime", "unpublished", "paused"] | None = None
    may_start: bool
    batches: list[AgentBatchDTO]


class AgentBatchRowDTO(CamelModel):
    #: 1-based position in the sheet.
    index: int
    status: Literal["queued", "running", "waiting", "done", "failed", "skipped"]
    input: dict[str, str]
    result: dict[str, Any] | None = None
    error: str | None = None
    run_id: str | None = None
    waiting_for: Literal["approval", "input"] | None = None
    #: The pending approval or open question a waiting row's run waits on,
    #: so the Batch tab opens that item itself.
    waiting_on_id: str | None = None
    attempts: int
    tokens: int
    #: As on `RunDTO`, for the run that worked the row.
    content_hidden: bool = False


# -- guardrail rules ("Was darf er?") ----------------------------------------------


class CheckPathDTO(CamelModel):
    """How a record field is read before a call (`guardrails.model.
    CheckPath`). The keys of `from_call`, `fixed` and `call_guard` are
    argument names and go over the wire unchanged."""

    read_tool: str
    from_call: dict[str, str]
    id_arg: str
    fixed: dict[str, Any] = {}
    call_guard: dict[str, Any] = {}
    response_id: str
    field: str


class GuardrailFieldRefDTO(CamelModel):
    source: str
    path: str | None = None
    key: str | None = None
    check_path: CheckPathDTO | None = None


class OwnActionDTO(CamelModel):
    """An own action (`guardrails.model.OwnAction`): the calls of `tool` on
    `connection` carrying every `match` value (dotted argument path ->
    scalar; the paths go over the wire unchanged)."""

    id: str
    label: str
    connection: str
    tool: str
    match: dict[str, Any]


class GuardrailScopeDTO(CamelModel):
    connection: str | None = None
    tool: str | None = None
    kind: str | None = None
    except_tools: list[str] = []
    own_action: str | None = None


class GuardrailConditionDTO(CamelModel):
    field: GuardrailFieldRefDTO
    type: str
    op: str
    value: Any = None
    then: str | None = None


class GuardrailLimitDTO(CamelModel):
    max: int
    per: str
    tools: list[str] | None = None


class RuleEvidenceDTO(CamelModel):
    """What a passed real-example test read for one record condition: the
    condition's `index`, the read tool, the example's id, the compared value
    and when -- nothing else of the record. Id and value are None for an
    editor who may not see that record."""

    index: int
    read_tool: str
    example_id: str | int | None = None
    #: The entity the example was read as (the person's for a check path
    #: that takes it from the call), at most 64 characters.
    entity: str | None = None
    value: str | int | float | bool | None = None
    tested_at: str | None = None


class RuleStatusInfoDTO(CamelModel):
    """A rule's check status for its current version. `in_effect`: accepted,
    checkable and in the published version. `needs_reconfirm`: a migrated
    condition the strict check refuses (⚠️ until someone edits it)."""

    check: str
    detail: dict[str, Any] = {}
    interpretation: dict[str, Any] | None = None
    in_effect: bool = False
    needs_reconfirm: bool = False
    #: The real-example test's evidence (the status row's `check_path`), per
    #: record condition; only for a caller who may edit the agent (the
    #: compared value is the record's); None until a test passed.
    check_path: list[RuleEvidenceDTO] | None = None
    #: A record condition's check path takes its entity from each call (the
    #: seam's entity argument): a test needs the person's entity (`retest`).
    entity_from_call: bool = False


class RuleDTO(CamelModel):
    """One rule as `agent.guardrails` stores it, plus its status. `locked`:
    the admin's (a personal frame's limit copied by migration 0164)."""

    id: str
    scope: GuardrailScopeDTO
    state: str | None = None
    conditions: list[GuardrailConditionDTO] = []
    limit: GuardrailLimitDTO | None = None
    text: str | None = None
    understood_as: str | None = None
    accepted: bool = False
    origin: str = "user"
    risk_acknowledged: bool = False
    yields_to_conditions: bool = False
    status: RuleStatusInfoDTO
    locked: bool = False


class FieldOptionDTO(CamelModel):
    ref: GuardrailFieldRefDTO
    label: str
    type: str
    ops: list[str]
    enum_values: list[str] = []
    #: The value is an amount of money: the browser shows it in euros.
    money: bool = False


class ActionDTO(CamelModel):
    """One action of a connection and the state it has now. `state_source`:
    `basic`, `row`, `rule`, `admin`, `strict`, or `shared_name` (a rule allows
    it, but another system has the connection's name too). An own action's row carries
    its id (`own_action_id`) and label, with its tool's kind, tier and
    right. `skipped_tier`: the tier some calls of it have instead of `tier`
    (`guardrails.catalog.ActionEntry`)."""

    tool: str
    label: str
    kind: str
    tier: str
    right: str
    state: str
    state_source: str
    rule_count: int = 0
    locked: bool = False
    fields: list[FieldOptionDTO] = []
    own_action_id: str | None = None
    skipped_tier: str | None = None


class SuggestionDTO(CamelModel):
    """Rules a connection proposes for "Selbstständig"
    (`guardrails.catalog.Suggestion`): `state` on each of `tools`."""

    key: str
    state: str
    tools: list[str]
    reason_en: str
    reason_de: str


class ConnectionActionsDTO(CamelModel):
    connection: str
    label: str
    actions: list[ActionDTO] = []
    connection_fields: list[FieldOptionDTO] = []
    schema_known: bool = False
    #: A capa created the connection; on a generic one a check path pairs
    #: the read with the call by argument name only.
    capa: bool = False
    #: Rules proposed when a person picks "Selbstständig".
    selbststaendig_suggestions: list[SuggestionDTO] = []


class AdminRowDTO(CamelModel):
    """A row "Vom Admin festgelegt": the personal frame's limit, locked."""

    connection: str
    tool: str | None = None
    kind: str | None = None
    state: str
    note: str


class AgentGuardrailsDTO(CamelModel):
    basic: str
    rules: list[RuleDTO] = []
    own_actions: list[OwnActionDTO] = []
    actions: list[ConnectionActionsDTO] = []
    admin_rows: list[AdminRowDTO] = []
    may_edit: bool = False
    internal_domains: list[str] = []


class GuardrailCatalogDTO(CamelModel):
    actions: list[ConnectionActionsDTO] = []
    internal_domains: list[str] = []


class GuardrailDraftDTO(CamelModel):
    """A rule read from free text (`POST /guardrails/interpret`), never
    accepted: `understood_as` is "Verstanden als …" (`de`, `en`), `via`
    `instant` or `model`, `hints` codes the browser words
    (`exact_address_deny`)."""

    draft: RuleDTO
    understood_as: dict[str, str]
    via: str
    hints: list[str] = []


class RuleStatusDTO(CamelModel):
    """A rule's check (`POST /guardrails/check`): stateless, so no row and
    no test evidence."""

    id: str
    check: str
    detail: dict[str, Any] = {}


class SampleFieldDTO(CamelModel):
    """A field name of the example record (a dotted path) and its type
    (None when the value does not say). Never a value (owner decision D1)."""

    path: str
    type: str | None = None


class RecordValueDTO(CamelModel):
    """The chosen field of the example record and nothing else; `value`
    None when it is doubt."""

    path: str
    #: None when the value is doubt.
    type: str | None = None
    value: str | int | float | bool | None = None


class OwnActionDraftDTO(CamelModel):
    """An own action read from free text (`POST .../guardrails/own-action`),
    never saved: `understood_as` "Verstanden als …" (`de`, `en`), `check`
    its static check against the agent's catalog."""

    action: OwnActionDTO
    understood_as: dict[str, str]
    check: RuleStatusInfoDTO


# Data rights as administrators see them (`/data-rights`). Names and yes/no
# only: never a record, a chat, a run or the name of a login.


class NamedDTO(CamelModel):
    id: uuid.UUID
    name: str


class ReleasedAreaDTO(CamelModel):
    area: str
    released: bool


class DataSystemDTO(CamelModel):
    tool_key: str
    label: str
    #: Several systems have the name, so no release under it applies.
    name_shared: bool


class DepartmentSystemDTO(DataSystemDTO):
    areas: list[ReleasedAreaDTO]


class DepartmentDataRightsDTO(NamedDTO):
    systems: list[DepartmentSystemDTO]


class MemberAreaDTO(CamelModel):
    area: str
    #: The person's departments it is released to.
    departments: list[NamedDTO]


class ReachedAreaDTO(CamelModel):
    area: str
    reason: str


class ReachingAgentDTO(NamedDTO):
    #: The organisation's assistant.
    is_assistant: bool
    areas: list[ReachedAreaDTO]
    #: Why it also answers with what no area lists; None: it does not.
    everything_reason: str | None
    #: It shows more than the person's own departments and login do.
    further: bool


class MemberSystemDTO(DataSystemDTO):
    own_login: bool
    areas: list[MemberAreaDTO]
    agents: list[ReachingAgentDTO]


class MemberDataRightsDTO(NamedDTO):
    systems: list[MemberSystemDTO]


class AgentReleaseDTO(CamelModel):
    areas: list[str]
    department_ids: list[uuid.UUID]
    conversations: bool


class ReviewedSystemDTO(DataSystemDTO):
    areas: list[str]
    release: AgentReleaseDTO


class AskingDepartmentDTO(NamedDTO):
    #: How many of its `members` can open a chat with the agent.
    can_ask: int
    members: int


class UnmarkedWebhookDTO(CamelModel):
    """An enabled webhook without `carriesMessages`: what comes in there is
    automatic work, which neither a release nor the end of the review limits."""

    id: uuid.UUID
    name: str | None
    #: The flow it starts, which runs the agent. None: the agent's own.
    flow: NamedDTO | None


class AgentDataRightsDTO(NamedDTO):
    department: NamedDTO | None
    #: None: no review runs.
    review_until: datetime | None
    systems: list[ReviewedSystemDTO]
    departments: list[AskingDepartmentDTO]
    #: How many people in no department can ask it.
    without_department: int
    #: It answers people outside the organisation.
    outside: bool
    webhooks: list[UnmarkedWebhookDTO]


class ReleasedDepartmentDTO(NamedDTO):
    areas: list[str]


class ReleasedAgentDTO(NamedDTO):
    areas: list[str]
    departments: list[NamedDTO]
    #: Also the outside people it talks to.
    conversations: bool


class SystemReleasesDTO(DataSystemDTO):
    departments: list[ReleasedDepartmentDTO]
    agents: list[ReleasedAgentDTO]
    #: Whether they go when the connection asked about is deleted. None: none was.
    lost_on_delete: bool | None = None
    #: Its setup may point it at another server, and then they go as well. Not
    #: a shipped capa's, which stays the system it is.
    target_may_change: bool


# The map of connected systems (`oc8.world`), for administrators. None of these
# carries a record or a text of the system.


class WorldKindPreviewDTO(CamelModel):
    #: The system's own name of the kind, and what it is to oc8.
    entity: str
    kind: str
    fields: list[str]
    #: At most so many. None: see `problem`.
    count: int | None
    #: `kind_not_readable`: the login does not open this kind. An administrator
    #: can add it to the login; the others are read all the same. `no_answer`:
    #: not in time, which says nothing about the kind.
    problem: Problem | None


class WorldAreaPreviewDTO(CamelModel):
    area: str
    kinds: list[WorldKindPreviewDTO]
    #: Whose people see it now, without a login of their own.
    departments: list[NamedDTO]


class WorldPreviewDTO(CamelModel):
    areas: list[WorldAreaPreviewDTO]
    #: Several systems have the name, so no release under it applies.
    name_shared: bool
    #: The map holds records of the system from another address or database than
    #: this login leads to: with it they are removed and read anew.
    elsewhere: bool
    #: The map only reads: a login that cannot do more is the better one.
    advice: Literal["read_only_login"] = "read_only_login"


class WorldSourceDTO(CamelModel):
    id: uuid.UUID
    connection_id: uuid.UUID
    name: str
    #: Exactly one, or neither once the login was removed.
    credential_id: uuid.UUID | None
    oauth_connection_id: uuid.UUID | None
    login: str | None
    state: Literal["filling", "live", "paused", "failed"]
    problem: Problem | None
    #: The first fill, over all kinds. `total` None: not known yet.
    done: int
    total: int | None
    #: Everything is at least as new as this. None: not all was read yet.
    updated_at: datetime | None


# What a person sees of it (`oc8.world.read`): their own answer, never to be kept for
# another one.


class WorldCardDTO(CamelModel):
    """A record of a system. `ref_id` is the address of the thing it is of."""

    ref_id: uuid.UUID
    system: str
    #: Its id in the system, and the link to it there.
    record: str
    url: str | None
    kind: str
    name: str
    status: str | None
    #: The status in words, English as the capa writes it; the status itself where the
    #: capa has none for it.
    status_label: str | None
    status_label_translations: dict[str, str]
    is_open: bool | None
    archived: bool
    due_on: date | None
    changed_at: datetime


class WorldFactDTO(CamelModel):
    """A field of a record. The labels are English, as the capa writes them; without one
    `label` is the `key`."""

    key: str
    label: str
    label_translations: dict[str, str]
    #: `date`: `value` is a day, or a time in UTC, in ISO 8601.
    type: Literal["text", "date", "money", "number"]
    value: Any
    #: Of a choice, what this value is called. None: show `value`.
    value_label: str | None
    value_label_translations: dict[str, str]
    #: Of `money`, as the system calls it. None: not known.
    currency: str | None


class WorldRecordDTO(WorldCardDTO):
    #: Without the empty ones.
    facts: list[WorldFactDTO]
    created_at: datetime | None


class WorldLinkDTO(CamelModel):
    kind: Literal["works_at", "part_of", "belongs_to", "concerns"]
    #: The thing names the record; else the record names the thing.
    outward: bool
    record: WorldCardDTO


class WorldLineDTO(CamelModel):
    """Something that happened. The names are None where there is none, or none the
    person may know."""

    record: WorldCardDTO
    what: str
    at: datetime
    by_agent: bool
    agent: str | None
    person: str | None
    reason: str | None
    #: Of a decision. None: what came of it is not known, and is to be left out.
    outcome: str | None
    #: What changed, by the system's own names. The labels are English, as the capa writes
    #: them. Without a word of it `field_label` is the `field`, and that of a value None:
    #: show the value.
    field: str | None
    field_label: str | None
    field_label_translations: dict[str, str]
    old: Any
    old_label: str | None
    old_label_translations: dict[str, str]
    new: Any
    new_label: str | None
    new_label_translations: dict[str, str]


class WorldNoteDTO(CamelModel):
    """What a person or an agent wrote at a record of the thing: their word, never a fact
    of the system."""

    id: uuid.UUID
    #: The record it is at.
    ref_id: uuid.UUID
    text: str
    at: datetime
    by_agent: bool
    #: Who wrote it, where that is still known and the person may know the name.
    person: str | None
    agent: str | None
    mine: bool
    #: They shared it out of their own appointments, mails or chats: the kind of entry.
    shared_from: Literal["appointment", "mail", "chat"] | None = None
    #: `DELETE /world/notes/{id}`: whoever wrote it, whom the run that wrote it was for, or
    #: who may correct the map.
    may_delete: bool = False


class WorldSharedNoteDTO(CamelModel):
    """Taken back by `DELETE /world/notes/{id}`."""

    id: uuid.UUID
    text: str
    shared_from: Literal["appointment", "mail", "chat"]
    created_at: datetime
    #: None: hidden from the person now, or gone. Which of them is not said.
    thing: WorldCardDTO | None


class WorldSharedNotesDTO(CamelModel):
    """What the person shared out of their own, for them alone."""

    notes: list[WorldSharedNoteDTO]
    cursor: str | None = None


class WorldCorrectionDTO(CamelModel):
    """Can be taken back: `DELETE /world/corrections` with `ref_id` and the other."""

    ref_id: uuid.UUID
    other: WorldCardDTO
    verdict: Literal["same", "different"]


class WorldSuggestionDTO(CamelModel):
    a: WorldCardDTO
    b: WorldCardDTO
    #: What they have in common, not its value.
    reason: Literal["vat", "mail", "domain", "person"]


class WorldWaitingDTO(CamelModel):
    """Only that something waits: what is to be done is on the approval's own page, as it
    may be about records the person does not see here."""

    approval_id: uuid.UUID
    agent_id: uuid.UUID
    agent_name: str
    asks: Literal["read", "change"]
    #: The tool by its own name, as `GET /mcp/connections/{name}/tool-labels` has it.
    tool: str
    system: str
    since: datetime


class WorldThingDTO(CamelModel):
    ref_id: uuid.UUID
    kind: str
    name: str
    roles: list[str]
    records: list[WorldRecordDTO]
    links: list[WorldLinkDTO]
    #: The kinds of which there are more records than `links` has, or may be, and the
    #: cursors that `GET /world/things/{refId}/links` goes on with. A kind without one has
    #: more only in its system (`WorldLinksDTO.more`).
    more_of: list[str]
    link_cursors: dict[str, str] = {}
    history: list[WorldLineDTO]
    more_history: bool
    #: What `GET /world/things/{refId}/history` goes on with.
    history_cursor: str | None = None
    #: The open ones of all that is linked, the soonest due first: at most twenty.
    open: list[WorldCardDTO]
    #: There may be more open ones: more than twenty, more than the person's own login was
    #: asked for, or it may not read what is open.
    more_open: bool
    #: What waits for a yes at the thing, the longest first: at most twenty, of those that
    #: `GET /approvals` shows the person.
    waiting: list[WorldWaitingDTO] = []
    #: There may be more that waits.
    more_waiting: bool = False
    #: The newest twenty, the newest first, and whether the person may see more.
    notes: list[WorldNoteDTO]
    more_notes: bool
    corrections: list[WorldCorrectionDTO]
    #: What may be the same thing: `a` is a record of this one, `b` the other.
    suggestions: list[WorldSuggestionDTO]
    #: Systems the person has a login to that did not answer: something may be
    #: missing. It says so whether anything is.
    silent: list[str]
    #: The person's own login decided what is here, and not everything there is may be
    #: shown. Said with every answer to them alike: it tells nothing of this one.
    by_own_login: bool


class WorldHitDTO(CamelModel):
    record: WorldCardDTO
    systems: list[str]


class WorldFoundDTO(CamelModel):
    hits: list[WorldHitDTO]
    more: bool
    silent: list[str]
    by_own_login: bool


class WorldListedDTO(CamelModel):
    """A page of the things of a kind. It may have fewer than were asked for: the end is
    where there is no `cursor`."""

    hits: list[WorldHitDTO]
    cursor: str | None = None
    #: There may be more. Also at the end: an own login is asked for the records that
    #: changed last (of open ones for the open ones), and no further.
    more: bool
    silent: list[str]
    by_own_login: bool


class WorldLinksDTO(CamelModel):
    links: list[WorldLinkDTO]
    cursor: str | None = None
    #: As in `WorldListedDTO`. The open ones are asked for apart, so that these are here.
    more: bool
    silent: list[str]
    by_own_login: bool


class WorldHistoryDTO(CamelModel):
    lines: list[WorldLineDTO]
    cursor: str | None = None
    silent: list[str]
    by_own_login: bool


class WorldChangesDTO(CamelModel):
    lines: list[WorldLineDTO]
    more: bool
    silent: list[str]
    by_own_login: bool


class WorldStepDTO(CamelModel):
    record: WorldCardDTO
    #: How the step before leads to it; None for the first.
    link: Literal["works_at", "part_of", "belongs_to", "concerns"] | None
    outward: bool | None


class WorldWayDTO(CamelModel):
    steps: list[WorldStepDTO]
    by_own_login: bool


class WorldSuggestedDTO(CamelModel):
    pairs: list[WorldSuggestionDTO]
    silent: list[str]
    by_own_login: bool


class WorldWatchEventDTO(CamelModel):
    """What happens to a record of this kind. For a thing that is one linked to it as well:
    a ticket of a customer."""

    kind: Kind
    what: EventCode


class WorldWatchLinkDTO(CamelModel):
    """Only while something of this kind is linked: `open`, only an open one."""

    kind: Kind
    open: bool


class WorldWatchOnDTO(CamelModel):
    """A thing or a list. A thing has no `record` where the person finds nothing: it looks
    the same whether it is hidden from them or gone."""

    kind: Literal["thing", "list"]
    record: WorldCardDTO | None
    list_kind: str | None


class WorldWatchAgentDTO(CamelModel):
    """Without a `name` the list of the agents does not show it to the person any more."""

    id: uuid.UUID
    name: str | None


class WorldWatchDTO(CamelModel):
    """What the person who asks watches. Nobody else is shown it."""

    id: uuid.UUID
    on: WorldWatchOnDTO
    #: Sorted, each once.
    events: list[WorldWatchEventDTO]
    open_only: bool
    link: WorldWatchLinkDTO | None
    #: In their own words.
    name: str | None
    #: Their own login may be asked while they are away.
    own_login: bool
    #: A system it is about does not take that login, which is not tried again until it is
    #: changed or checked: until then they are told nothing that only it shows.
    own_login_refused: bool = False
    state: Literal["on", "nothing_found", "ended"]
    #: Something they were told of and have not looked at yet, and since when.
    new_since: datetime | None
    #: Whom it starts. None: it tells them.
    agent: WorldWatchAgentDTO | None
    #: False: the agent may see nothing at this entry, so it is not started. None: none is,
    #: or the person may not start it.
    agent_finds: bool | None = None
    #: Why nothing starts it now: their right to set its triggers or to start it is gone, its
    #: model may serve only what a person starts, or it is paused. What happens meanwhile is
    #: not caught up.
    agent_rests: Literal["not_allowed", "only_by_hand", "paused"] | None = None


class WorldWatchCreateDTO(CamelModel):
    """On the thing of `ref_id`, or on the list of `list_kind`."""

    ref_id: uuid.UUID | None = None
    list_kind: Kind | None = None
    #: On a list all of its kind.
    events: list[WorldWatchEventDTO] = Field(min_length=1)
    open_only: bool = False
    link: WorldWatchLinkDTO | None = None
    name: str | None = Field(default=None, min_length=1, max_length=200)
    own_login: bool = False
    #: The agent to start, and what it is told, which whoever may read its
    #: runs reads.
    agent_id: uuid.UUID | None = None
    task: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _is_one_watch(self) -> WorldWatchCreateDTO:
        if (self.ref_id is None) == (self.list_kind is None):
            raise ValueError("is on one thing or on one list")
        if self.open_only and self.list_kind is None:
            raise ValueError("only a list can be of the open ones")
        if self.list_kind is not None and any(one.kind != self.list_kind for one in self.events):
            raise ValueError("on a list only something of its kind can happen")
        if (self.agent_id is None) != (self.task is None):
            raise ValueError("an agent is started with a task")
        if self.own_login and self.agent_id is not None:
            raise ValueError("an agent is never started by what the own login shows")
        for words in (self.name, self.task):
            if words is not None and ("\0" in words or not words.strip()):
                raise ValueError("a name and a task have words")
        return self


class WorldWatchEventChoiceDTO(CamelModel):
    kind: str
    what: list[EventCode]


class WorldWatchLinkChoiceDTO(CamelModel):
    kind: str
    #: Its records can be open, as its system declares.
    has_open: bool


class WorldWatchChoicesDTO(CamelModel):
    """What can be watched at a thing or on a list, of the kinds the person may see. Never
    whether there is anything of these."""

    events: list[WorldWatchEventChoiceDTO]
    #: What can be linked, for a watch that holds only while something is.
    links: list[WorldWatchLinkChoiceDTO]


class WorldStateDTO(CamelModel):
    """What the menu and the empty page need. No system is asked for it."""

    #: The map shows the person something, if there is anything. Off also where it has only
    #: what they may not see: that there is a map is not said then.
    on: bool
    #: Whether they may say that two records are the same, of those they see.
    may_correct: bool
    #: The kinds they may see records of, not those there are any of.
    kinds: list[str]
    #: Those of them whose records are open or closed.
    open_kinds: list[str]
    #: They have calendars, mails or chats of their own here (`/world/own`), seen by nobody else.
    own: bool
    #: `/directory` opens to them. False also for who may not see it while it is on.
    directory: bool


#: Why something of one's own is not read, by what helps: to sign in again, to agree to
#: more while doing so, to choose another account; `no_service` is no fault, the account
#: just has none; the rest is tried again.
OwnTrouble = Literal[
    "login_refused",
    "scope_missing",
    "no_mailbox",
    "no_service",
    "not_reachable",
    "failed",
]


class OwnSourceDTO(CamelModel):
    """One calendar, mailbox or list of chats of the person who asks."""

    id: uuid.UUID
    feed: str
    account: str
    state: Literal["offered", "filling", "live", "paused", "off"]
    problem: OwnTrouble | None
    #: Its login, as `/connections/mine` has it, and what that is a login to.
    connection_id: uuid.UUID | None
    integration: str | None
    #: When it was last read: the entries may be others since.
    read_at: datetime | None


class OwnSwitchedOnDTO(OwnSourceDTO):
    #: It is due now, or being read. False where it was read a moment ago: it is read
    #: again once that may be, without another word.
    reading: bool


class OwnLookDTO(CamelModel):
    #: One of what is read only when its member looks is due now, or being read. False also
    #: where they have none.
    reading: bool


class OwnPersonDTO(CamelModel):
    name: str | None
    mail: str | None
    role: Literal["from", "to", "with"]


class OwnThingDTO(CamelModel):
    ref_id: uuid.UUID
    name: str
    kind: str


class OwnEntryDTO(CamelModel):
    """An appointment, a mail or a chat of the person who asks: its headers, never a text
    of it."""

    id: uuid.UUID
    kind: Literal["appointment", "mail", "chat"]
    title: str
    #: Of a chat the time of its last message.
    #: Of an all-day one midnight UTC of its first day and of the day after its last.
    starts_at: datetime
    ends_at: datetime | None
    all_day: bool
    place: str | None
    outgoing: bool
    url: str | None
    account: str
    people: list[OwnPersonDTO]
    #: Records they see that have to do with somebody of `people`.
    things: list[OwnThingDTO]


class OwnEntriesDTO(CamelModel):
    entries: list[OwnEntryDTO]
    cursor: str | None = None


class WorldReadingAgentDTO(CamelModel):
    id: uuid.UUID
    name: str
    #: To whom it may tell of the record: people of these departments, and outside people.
    departments: list[NamedDTO]
    outside: bool


class WorldRecordReadersDTO(CamelModel):
    record: WorldCardDTO
    departments: list[NamedDTO]
    agents: list[WorldReadingAgentDTO]


class WorldReadersDTO(CamelModel):
    """To whom releases show the records of a thing, as far as the asker sees these. A private
    person they see only where another record they see names them."""

    records: list[WorldRecordReadersDTO]
    #: Whoever has a login of their own to the system may see them too. Said always, and
    #: never of whom.
    also: Literal["own_logins"] = "own_logins"


class WorldSystemDTO(CamelModel):
    """What a system can hold, not what a login opens there."""

    system: str
    #: Empty where the system says no more of its data than the areas.
    holds_kinds: list[str]
    holds_areas: list[str]
    #: The kinds the map has of it.
    on_map: list[str]
    #: The person's own login decides, and may open less.
    by_own_login: bool


class WorldSystemsDTO(CamelModel):
    systems: list[WorldSystemDTO]
    by_own_login: bool


class WorldQueryDTO(CamelModel):
    """A question about a record that its system answers live."""

    key: str
    #: English, as the capa writes it.
    label: str
    label_translations: dict[str, str]
    #: What it finds.
    kind: str


class WorldQueriesDTO(CamelModel):
    queries: list[WorldQueryDTO]
    silent: list[str]
    by_own_login: bool


class WorldColumnDTO(CamelModel):
    """A field of what a query finds, as `WorldFactDTO` has one."""

    key: str
    label: str
    label_translations: dict[str, str]
    type: Literal["text", "date", "money", "number"]


class WorldCellDTO(CamelModel):
    """As in `WorldFactDTO`; an empty one has the value None."""

    value: Any
    value_label: str | None
    value_label_translations: dict[str, str]
    currency: str | None


class WorldRowDTO(CamelModel):
    #: Its id in the system.
    record: str
    url: str | None
    #: One for each column, in their order.
    cells: list[WorldCellDTO]


class WorldAnswerDTO(CamelModel):
    system: str
    kind: str
    columns: list[WorldColumnDTO]
    rows: list[WorldRowDTO]
    #: There are more than these.
    more: bool
    #: The record has more addresses and people than were asked about.
    capped: bool
    #: Why there is no answer: then `rows` says nothing.
    problem: Problem | None
    silent: list[str]
    by_own_login: bool


class ColleagueDTO(CamelModel):
    """All that is ever told of a colleague."""

    id: uuid.UUID
    name: str
    department: str | None
    job_title: str | None


class ColleaguesDTO(CamelModel):
    items: list[ColleagueDTO]
    cursor: str | None


class DirectorySourceDTO(CamelModel):
    """Where people are fetched from: how far that is, in numbers alone."""

    #: `waiting`: never read, or due. `ready`: the last reading was taken over.
    #: `needs_consent`: the organisation has to grant the right to read it. `asks`: it had
    #: fewer than half of the people known before, and is not taken over unless an
    #: administrator says so. `failed`: it is tried again by itself. `not_enabled`: the
    #: capa that read it is switched off; the list stays as it was read last.
    state: Literal["waiting", "reading", "ready", "needs_consent", "asks", "failed", "not_enabled"]
    #: The last one that was taken over.
    read_at: datetime | None
    people: int
    #: Only with `asks`: how many the last reading had.
    found: int | None


class DirectorySettingsDTO(CamelModel):
    enabled: bool
    #: None: there is no login that could read a directory.
    source: DirectorySourceDTO | None


class DirectoryEntryDTO(CamelModel):
    """For who manages the directory. No address, and not that a member is linked."""

    id: uuid.UUID
    #: None: a hidden person of whom no entry is left, typed or fetched. Only that they are
    #: hidden is kept, so that they can be shown again.
    name: str | None
    department: str | None
    job_title: str | None
    hidden: bool
    source: Literal["hand", "fetched"]


class DirectoryEntriesDTO(CamelModel):
    items: list[DirectoryEntryDTO]
    cursor: str | None
