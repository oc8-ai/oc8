"""Request bodies for mutating endpoints."""

from __future__ import annotations

import json
import uuid
from collections import Counter
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

import jsonschema
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from oc8.capas.manifest import SCOPE_OPTION_KEY_PATTERN
from oc8.chat.context.manifest import MAX_MESSAGE_REFS, MAX_PINNED_REFS
from oc8.connections.names import SystemName
from oc8.directory.texts import has_address, one_line
from oc8.guardrails.model import ENTITY_PATTERN
from oc8.modelrouter.types import ReasoningLevel
from oc8.schemas.base import CamelModel
from oc8.schemas.dto import WidgetInstanceDTO
from oc8.triggers.zones import valid_timezone


def _normalized_address(value: str) -> str:
    """One spelling per person: trimmed, lowercased.

    `org_member.subject` IS the sign-in identity, and every comparison it takes
    part in is exact -- the no-op check and the uniqueness check in
    `change_own_email`, `subject_uuid_for` (which the messenger door resolves
    people by), the login lookup. Left as typed, `Ada@x.com` and `ada@x.com`
    are two accounts for one person, each able to hold the unique
    `(tenant_id, subject)` row the other one wanted. Addresses are
    case-insensitive in practice at every provider anybody self-hosts against,
    so the value that reaches the database is canonicalised once, here, rather
    than at each of the four places that compare it.
    """
    return value.strip().lower()


class CreateChatSessionRequest(CamelModel):
    agent_id: uuid.UUID
    #: A chat that is not kept (spec §5.6, `oc8.chat.temporary`).
    temporary: bool = False


class ChatContextRefRequest(CamelModel):
    """One thing attached to a message with `#` or the + menu (§5.1).

    Any kind the context registry knows; resolved and authorised server-side
    against the sending member (`chat.context`), and an unknown kind or an id
    the member may not see is dropped. The label is NOT taken from the client
    -- it is read off the row, so a client cannot make a turn's transcript
    claim it consulted something else (and an extra field is refused).
    """

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(min_length=1, max_length=40)
    #: A source file's id is `<source uuid>:<connector file id>`.
    id: str = Field(min_length=1, max_length=400)


class SendChatMessageRequest(CamelModel):
    message: str = Field(min_length=1, max_length=20_000)
    attachment_ids: list[uuid.UUID] = []
    #: `#` is for pointing at sources, and a turn that names more than this
    #: is a search, not a reference.
    context_refs: list[ChatContextRefRequest] = Field(
        default_factory=list, max_length=MAX_MESSAGE_REFS
    )
    #: The composer's "Web" switch: this turn may search the web.
    web: bool = False


class PinRefsRequest(CamelModel):
    """Replace a chat's pinned context. Labels come from the rows, not the client."""

    refs: list[ChatContextRefRequest] = Field(max_length=MAX_PINNED_REFS)


class ChatProjectRequest(CamelModel):
    name: str = Field(min_length=1, max_length=120)
    instructions: str = Field(default="", max_length=8000)
    pinned_refs: list[ChatContextRefRequest] = Field(
        default_factory=list, max_length=MAX_PINNED_REFS
    )


class SetProjectRequest(CamelModel):
    #: None takes the chat out of its project.
    project_id: uuid.UUID | None


class SetPinnedRequest(CamelModel):
    pinned: bool


class RenameChatSessionRequest(CamelModel):
    title: str = Field(min_length=1, max_length=200)


class EditChatMessageRequest(CamelModel):
    #: The rewritten turn; same bounds as a sent one.
    content: str = Field(min_length=1, max_length=20_000)
    #: The composer's "Web" switch, as for a sent turn.
    web: bool = False


class RegenerateRequest(CamelModel):
    #: The composer's "Web" switch as it stands now, as for a sent turn.
    web: bool = False


class SetLeafRequest(CamelModel):
    #: Any message of the chat; the server continues to the newest one below.
    message_id: uuid.UUID


class MessageFeedbackRequest(CamelModel):
    rating: Literal["up", "down"]
    note: str = Field(default="", max_length=500)


class SetChatModelRequest(CamelModel):
    #: None selects "Auto" (the agent's own model).
    model_config_id: uuid.UUID | None = None


class SetChatModeRequest(CamelModel):
    #: A sticky mode's key, or None to leave the mode.
    mode: str | None = Field(default=None, max_length=32)


class SetChatEffortRequest(CamelModel):
    #: A reasoning level, or None for the agent's or model's default. Anything
    #: else is a 422 (spec 2026-11-11 §9).
    effort: ReasoningLevel | None = None


class CreateAgentRequest(CamelModel):
    name: str
    department_id: uuid.UUID
    role_title: str = ""
    mission: str = ""
    model_config_id: uuid.UUID | None = None
    is_team_lead: bool = False
    narrowing: dict[str, Any] = {}
    # Display fields for the office/agent views (llm, provider, tools, guardrails, ...).
    presentation: dict[str, Any] = {}
    #: Optional at hire time -- omitted or null both leave the agent on the
    #: default runtime, exactly like today. A plain string, not a uuid: names
    #: either a Capa's id (a plugin runtime) or one of the two built-in
    #: sentinels (BUILTIN_IN_PROCESS_RUNTIME_REF / BUILTIN_ISOLATED_RUNTIME_REF,
    #: oc8.runtime.registry), which have no Capa row. Validated by the same
    #: `assign_runtime` helper `PUT /agents/{id}/runtime` uses, so hiring with
    #: a bad value fails the same way changing it later would.
    runtime_plugin_id: str | None = None
    #: The new agent's rules ("Was darf er?"). Omitted: the default set; an
    #: agent never starts without one (it would fall back to its
    #: department's dormant frame).
    guardrails: GuardrailSetRequest | None = None
    #: Systems to connect as part of the hire ("System verbinden"): each login
    #: is created, tested and bound to the new agent in the hire's own
    #: transaction. A failed test hires nobody.
    connect: list[SystemConnectItem] = Field(default_factory=list, max_length=20)


class NarrowingRequest(CamelModel):
    narrowing: dict[str, Any] = {}


class ModelConfigRequest(CamelModel):
    model_config_id: uuid.UUID
    #: Per-agent sampling overrides, written into agent.definition["model_params"]
    #: (modelrouter/sampling.py's resolve_params reads this as its narrowest-first
    #: source). None/absent on a field means "inherit the assigned ModelConfig's
    #: own value" -- these four are independent, matching ModelConfigWrite's own
    #: per-field semantics, not "unset the whole override on any partial save".
    temperature: float | None = None
    max_tokens: int | None = None
    effort: str | None = None
    #: Free-form raw parameters merged into model_params["extra"] (resolve_params,
    #: each adapter's payload builder). None/absent leaves the agent's existing
    #: raw overrides untouched; an empty dict clears them back to inheriting the
    #: assigned ModelConfig's own extra params.
    extra: dict[str, Any] | None = None
    #: Per-agent override of the run-loop step budget (agent.engine._max_steps),
    #: written to agent.definition["max_steps"] -- a top-level key, unlike the
    #: four sampling fields above, which live under definition["model_params"].
    #: None/absent leaves the agent's existing override untouched; 0 or a
    #: negative number clears it back to inheriting settings.agent_max_steps.
    max_steps: int | None = None
    #: Per-agent token limit for one run (input + output over every step, read
    #: by oc8.agent.run_limits), written to agent.definition["max_run_tokens"].
    #: Same convention as max_steps: absent leaves it, 0 or less clears it back
    #: to settings.agent_max_run_tokens.
    max_run_tokens: int | None = None


class AgentWebSearchRequest(CamelModel):
    """An agent's own "Web search" switch (`agent.definition["web_search"]`,
    read by `oc8.websearch.service.wanted`): whether its runs are offered
    `web_search` when the organisation has a search provider."""

    enabled: bool


class AgentTemplateSharingRequest(CamelModel):
    """Whether the organisation may start a copy from this agent
    (`agent.shared_as_template`)."""

    enabled: bool


class AgentLearningRequest(CamelModel):
    """Whether the agent learns from the outcomes of its runs
    (`agent.learn_from_outcomes`)."""

    enabled: bool


class AcceptRuleSuggestionRequest(CamelModel):
    """Accepting a rule suggestion (`guardrails.learned_rule.
    accept_suggestion`): `bound` is "Grenze ändern" (an "up to" only; any
    positive number of at most 28 integer digits, above the suggested one
    too); `acknowledge_outward` the extra tick an outward one needs ("Der
    Agent schickt das dann ohne Rückfrage nach außen."), never stored;
    `domains` is "Domains ändern" (a "domains" one only: the domains kept, a
    non-empty subset of the proposal); `acknowledge_irreversible` the
    stronger acknowledgement that replaces the outward tick on a tool that
    sends irreversibly, never stored as such (the server decides whether it
    is needed; the accepted rule records it as `risk_acknowledged`)."""

    #: Exact: a JSON number is read as a decimal, never through a float.
    bound: Decimal | None = Field(default=None, gt=0, lt=Decimal("1e28"), allow_inf_nan=False)
    acknowledge_outward: bool = False
    domains: list[StrictStr] | None = Field(default=None, min_length=1, max_length=50)
    acknowledge_irreversible: StrictBool = False


class MemoryRecordUpdateRequest(CamelModel):
    """A person's new wording of a memory record."""

    content: str = Field(min_length=1, max_length=4000)

    @field_validator("content")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class _CopilotNoteFields(CamelModel):
    kind: Literal["always", "lookup"] | None = None
    #: None or blank: the first line of the content.
    title: str | None = Field(default=None, max_length=80)
    #: The last day it holds, where the organisation is. None: no end.
    last_day: date | None = None


class CopilotNoteCreateRequest(_CopilotNoteFields, MemoryRecordUpdateRequest):
    """A note the member writes in Oscar's memory of them."""

    #: Notes of theirs it takes the place of.
    replaces: list[uuid.UUID] = Field(default=[], max_length=50)
    #: Save it although there are similar ones.
    keep_both: bool = False


class CopilotNoteUpdateRequest(_CopilotNoteFields):
    """What the member changes about a note of theirs; a field not sent stays."""

    content: str | None = Field(default=None, max_length=4000)

    @field_validator("content")
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class InstructionsRequest(CamelModel):
    instructions: str = ""


class AgentTestCaseCreateRequest(CamelModel):
    """Body of `POST /agents/{id}/tests`. `source_message_id` names the chat
    message a case made from feedback started from."""

    title: str = Field(min_length=1, max_length=200)
    input: str = Field(min_length=1, max_length=20_000)
    expectation: str = Field(min_length=1, max_length=5_000)
    source: Literal["manual", "feedback"] = "manual"
    source_message_id: uuid.UUID | None = None


class AgentTestCaseUpdateRequest(CamelModel):
    """Body of `PATCH /agents/{id}/tests/{case_id}`: only the fields given
    change."""

    title: str | None = Field(default=None, min_length=1, max_length=200)
    input: str | None = Field(default=None, min_length=1, max_length=20_000)
    expectation: str | None = Field(default=None, min_length=1, max_length=5_000)


class AgentTestGateRequest(CamelModel):
    gate: Literal["warn", "block"]


class AgentRenameRequest(CamelModel):
    name: str = Field(min_length=1, max_length=200)


class PublishAgentVersionRequest(CamelModel):
    """Body of `POST /agents/{id}/versions`.

    `expected_current_version_no` is REQUIRED, and null only for an agent that
    has never been published. Optional would mean a client could omit it and
    lose the optimistic check silently, which is worse than not having one: the
    UI would still look like two editors could not overwrite each other.

    There is no `rollback` counterpart. A rollback names its target in the path
    and generates its own note, so it has no body at all -- an optional body on
    a POST is a shape FastAPI expresses awkwardly, for a note nobody was going
    to type.
    """

    note: str | None = Field(default=None, max_length=500)
    #: What the client believed was current when it rendered the publish bar.
    #: A mismatch is a 409 (spec §2.7): two editors share one draft, and this
    #: is the check that makes the second one find out.
    expected_current_version_no: int | None


class ModelConfigWrite(CamelModel):
    provider: str
    model: str
    locality: str = "cloud"
    display_name: str | None = None
    #: How much this model can hold, in tokens. Recorded rather than discovered:
    #: the endpoints oc8 speaks to do not publish it -- /v1/models answers with
    #: ids and nothing else -- and without it every size question has to fall
    #: back to a conservative guess. 0 or None means "not recorded".
    context_window: int | None = None
    #: The completion budget resolve_params falls back to for any agent on
    #: this model that sets no per-agent override (modelrouter/sampling.py).
    #: 0 or None means "use the framework default" (1536), not "unlimited" --
    #: a reasoning-heavy model can spend that whole budget on hidden
    #: reasoning tokens before writing anything visible, which reads as the
    #: run failing outright on a large task, not as a slow one.
    max_tokens: int | None = None
    #: Gates whether chat image attachments are sent to this model at all.
    #: None/absent leaves it unchanged on update, matching max_tokens's own
    #: None-means-"don't touch" semantics.
    supports_vision: bool | None = None
    #: Forwarded to the provider verbatim (modelrouter/sampling.py's
    #: resolve_params, modelrouter/adapters/anthropic.py). Not validated
    #: against a fixed set of values -- the provider owns what it accepts,
    #: and that changes on the provider's own schedule. Blank clears it.
    effort: str | None = None
    #: Free-form top-level request fields forwarded verbatim after every named
    #: field (modelrouter/sampling.py's resolve_params, each adapter's payload
    #: builder) -- e.g. OpenRouter's `provider`/`top_p`. None leaves the
    #: model's existing raw params untouched on update; {} clears them.
    extra: dict[str, Any] | None = None
    used_by_copilot: bool | None = None
    #: Whether members may pick this model in a chat. None leaves it unchanged.
    chat_enabled: bool | None = None
    #: What the model is for: a chat model, a speech model (dictation /
    #: reading answers aloud, `oc8.modelrouter.speech`) or a decision model
    #: (`oc8.decide`, a decision provider only). Neither of the last two is
    #: ever offered to a chat. On create None means "chat"; on update None
    #: leaves it unchanged.
    capability: Literal["chat", "speech_to_text", "text_to_speech", "decision"] | None = None
    #: Decision models only: true makes this the organisation's decision
    #: model, false clears that when it is this one. None leaves it unchanged.
    used_for_decisions: bool | None = None
    #: Whether this model can think, so a reasoning level is sent to it at all.
    #: On create, None takes the provider's declaration (`ProviderEntry.
    #: supports_reasoning`); on update, None leaves it unchanged.
    supports_reasoning: bool | None = None
    #: A specific Credential to bind to this ModelConfig (id as string). None
    #: leaves the tenant-wide "first credential of this provider's type"
    #: convention as the fallback (resolve_model_key/resolve_model_base_url).
    credential_id: str | None = None
    #: Auto-router only (`provider="auto"`): map tier name → concrete
    #: ModelConfig id. Keys: fast | balanced | strong.
    auto_tiers: dict[str, str] | None = None
    #: Auto-router: log the complexity choice but always enforce balanced
    #: (or latched) until operators trust the policy.
    auto_shadow_only: bool | None = None
    #: Auto-router: with a decision model, score each turn with it but route on
    #: the keyword estimate and only record the decided tier. New Auto
    #: configs start with it on.
    auto_decision_shadow: bool | None = None
    #: Auto-router phase-2: after a cheap final answer, escalate once if the
    #: text looks uncertain / too short.
    auto_cascade_verify: bool | None = None
    #: Auto-router phase-3: blend heuristic with preference_examples overlap.
    auto_preference_router: bool | None = None
    #: Labeled snippets for the preference router:
    #: ``[{"text": "...", "needs_strong": true}, ...]``.
    auto_preference_examples: list[dict[str, Any]] | None = None


class ModelDiscoverRequest(CamelModel):
    provider: str
    #: Same optional per-credential override resolve_model_key/
    #: resolve_model_base_url take -- lets discovery use the credential the
    #: wizard has selected (possibly just-created, not yet saved onto any
    #: ModelConfig) instead of only the tenant-wide bound one.
    credential_id: str | None = None


class ModelPriceWrite(CamelModel):
    provider: str
    model_pattern: str
    price_in_usd_per_1m: float
    price_out_usd_per_1m: float


class AssignSkillRequest(CamelModel):
    skill_version_id: uuid.UUID
    #: False switches the skill OFF for this agent: an assignment that keeps a
    #: skill the agent would otherwise have by itself
    #: (`skills.runtime.auto_assigned_skills`) away from it.
    enabled: bool = True


class CreateKnowledgeBaseRequest(CamelModel):
    name: str
    description: str = ""
    #: None means the deployment default (OC8_DEFAULT_EMBEDDING_MODEL).
    embedding_model: str | None = None
    #: ``internal`` (default) or a capa vector-index ``type_id``.
    index_type: str = "internal"
    #: Non-secret mapping (collection, table, field keys). Never secrets.
    index_config: dict[str, Any] = {}
    #: Required when ``index_type`` is not ``internal``.
    credential_id: uuid.UUID | None = None
    classification: str = "internal"


class UpdateKnowledgeBaseRequest(CamelModel):
    """Edit a knowledge base's editable metadata (Design System Consistency
    plan, Task 5). All fields optional and applied only when present, same
    tri-state-adjacent shape as `UpdateSourceRequest`.

    Changing `embedding_model` on a base that already holds content clears
    its vectors and re-embeds them with the new model (an internal base
    only; an external index's vectors live outside oc8 and refuse the
    change), so old and new models' vectors never sit side by side."""

    name: str | None = None
    description: str | None = None
    embedding_model: str | None = None


class IngestDocumentRequest(CamelModel):
    filename: str
    content_type: str
    content: str


class CreateGrantRequest(CamelModel):
    kb_id: uuid.UUID
    grantee_type: Literal["department", "agent"]
    grantee_id: uuid.UUID


class CreateSourceRequest(CamelModel):
    connector_type: str
    name: str
    config: dict[str, Any] = {}
    kb_id: uuid.UUID
    classification: str = "internal"
    oauth_connection_id: uuid.UUID | None = None


class SyncSourceRequest(CamelModel):
    kb_id: uuid.UUID


class UpdateSourceRequest(CamelModel):
    """Edit a data source's editable metadata (Design System Consistency plan,
    Task 4). Deliberately narrow: `connector_type` and `config` are not here --
    changing what a source connects to is a different, riskier operation than
    renaming it or reclassifying it, and belongs in a dedicated flow (or
    delete-and-recreate) if it is ever added. All fields optional and applied
    only when present, so a client editing just the name does not clobber the
    others."""

    name: str | None = None
    classification: str | None = None
    #: A cron expression, read in the organisation's timezone; "" clears it.
    schedule_cron: str | None = None
    #: When a source that follows access has its lists swept; "" clears it
    #: (nightly at 03:00 then).
    access_schedule_cron: str | None = None
    #: Show the source's documents only to the people it lets read them. Can be
    #: turned on only for a connector that carries access lists.
    follow_source_access: bool | None = None
    #: Show the source's organisation-wide documents to everyone in oc8 and to
    #: runs without a person, not only to people whose own login at the source
    #: confirms them as members. Like `follow_source_access`, only for a
    #: connector that carries access lists.
    org_wide_without_sign_in: bool | None = None
    # Deliberately narrower than a full config replace: when present, this is
    # MERGED onto the existing config (never overwrites keys the caller didn't
    # send), so a client can change just e.g. `credential` without knowing or
    # resending `bucket`/`prefix`. Whether a given key is safe to change this
    # way is enforced by the connector's own config_schema on the frontend
    # (only credentialType-marked properties get an editable picker here);
    # nothing server-side currently blocks changing a non-credential key too.
    config: dict[str, Any] | None = None


class RuntimeAssignRequest(CamelModel):
    """Assign a runtime, or clear it with an explicit null.

    Strict on both counts, because an absent id MEANS "clear": with a default and
    ignored extras, a misspelt field name (`runtimeRef`) did the opposite of what
    the caller asked -- it unassigned the runtime and audited that as deliberate,
    while the agent silently fell back to the default runtime. Now the field must
    be present and no other may be, so the only way to clear is to say so.
    """

    model_config = ConfigDict(extra="forbid")

    #: A plain string, not a uuid -- see CreateAgentRequest.runtime_plugin_id's
    #: docstring for why (built-in sentinels have no Capa row).
    runtime_plugin_id: str | None


class LifecycleRequest(CamelModel):
    action: str  # start | pause | stop


class ApprovalDecisionRequest(CamelModel):
    decision: str  # approve | reject
    reason: str = ""
    #: The key of one of the agent's proposed options, when it offered any.
    #: `reason` stays free text and travels either way, so an operator can pick
    #: an option, write an instruction, or do both.
    option: str | None = None
    #: On a direct-access offer: run this one of the card's agents instead of
    #: the direct grant. Only `decision="approve"` reads it.
    agent_id: uuid.UUID | None = None
    #: "Always allow for me": with `decision="approve"` on the person's own
    #: write-tier card, also let this tool run for them without asking again
    #: (`approvals.allow_rules`). Refused (400) on any other card.
    always_allow: bool = False
    #: With `always_allow`: add it as a rule on the agent, visible in its
    #: list (`guardrails.card_rule`), when the caller may edit the agent.
    #: Only a client that shows that wording sends it (the inbox pane, from
    #: `alwaysAllowAsRule`); without it "always allow" stays the caller's own
    #: standing approval.
    as_rule: bool = False
    #: A held call's arguments as the person edited them before approving it
    #: ("edit, then send"): only the text of a message may differ
    #: (`checked_edit`). Only `decision="approve"` reads it.
    arguments: dict[str, Any] | None = None


class CreateMcpLoginRequest(CamelModel):
    """A login: a Credential paired with a McpConnection, tenant-global by
    default (agent tool login selection design). Distinct from
    `CreateMcpConnectionRequest` below, which stays department-scoped and
    untouched for the OAuth/legacy tool packs that still use it.

    Either `field_values` creates a brand-new Credential, or `credential_id`
    reuses one that already exists -- e.g. one a capa's own setup form
    created (Odoo's bundled "system" field) -- so the operator is not asked
    to retype values already sitting in the credential store. When
    `credential_id` is set, `field_values` is ignored.

    `department_id` is `None` by default, which creates a tenant-wide login
    (the only shape that existed before this field). Setting it scopes the
    login to one department, letting a second login share the same `name`
    (tool key) as long as it belongs to a different department -- e.g. two
    distinct Odoo logins for two different departments."""

    name: str
    credential_type: str
    field_values: dict[str, Any] = {}
    credential_id: uuid.UUID | None = None
    scopes: list[str] | dict[str, Any] = []
    department_id: uuid.UUID | None = None
    #: The agent this login is chosen for (the new-agent dialog): it becomes
    #: the agent's fixed access for the tool `name`, never a further
    #: connection row.
    agent_id: uuid.UUID | None = None


class CreateMcpConnectionRequest(CamelModel):
    name: SystemName
    transport: str = "stdio"  # stdio | sse | http
    server_url: str = ""
    command: str = ""
    args: list[str] = []
    department_id: uuid.UUID | None = None
    scopes: list[str] = []
    # Environment values are split deliberately: ordinary connection settings
    # (for example a host name) may be stored here, while secret_env only
    # stores secret *names*. Values are resolved inside the backend at launch.
    env: dict[str, str] = {}
    secret_env: dict[str, str] = {}
    #: Names another system had and rules still use (409 `system_name_in_use`):
    #: the person says that those rules are meant for this one.
    confirmed_names: list[str] = []


class UpdateMcpConnectionRequest(CamelModel):
    """Operator-only update for an existing MCP connection.

    Optional fields let a plugin materialise an unconfigured connection and
    later complete it in a guided setup without creating a duplicate.
    """

    name: SystemName | None = None
    command: str | None = None
    args: list[str] | None = None
    department_id: uuid.UUID | None = None
    scopes: list[str] | None = None
    env: dict[str, str] | None = None
    secret_env: dict[str, str] | None = None
    #: As on `CreateMcpConnectionRequest`.
    confirmed_names: list[str] = []


class HttpTestCallRequest(CamelModel):
    """One real call of one declared tool of an HTTP API connection."""

    tool: str = Field(min_length=1, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)


_HTTP_TOOL_NAME = r"^[A-Za-z0-9_-]{1,64}$"
#: Bounds on one tool's parameter schema, checked before it is walked by the
#: JSON Schema meta-validator (which recurses) or forwarded to a model.
#: Measured as compact UTF-8 JSON bytes, the way the frontend measures it
#: (`lib/http-tools.ts`, PARAM_SCHEMA_MAX_BYTES), so both refuse the same schema.
PARAM_SCHEMA_MAX_BYTES = 64_000
#: The most one edit of an HTTP API's tools may hold, all tools together
#: (compact UTF-8 JSON): it is validated whole and written to every
#: department's connection and to the capa's manifest.
HTTP_TOOLS_MAX_BYTES = 2_000_000
_PARAM_SCHEMA_MAX_DEPTH = 32


def _schema_shape_problem(value: Any) -> str | None:
    """Why a parameter schema is too deep or refers outside itself, or None.

    Walked iteratively, so a hostile nesting cannot exhaust the stack here.
    Only a local `$ref` ("#/...") is allowed: a remote one would be handed to
    model providers as part of the tool's input schema."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > _PARAM_SCHEMA_MAX_DEPTH:
            return f"param_schema is nested deeper than {_PARAM_SCHEMA_MAX_DEPTH} levels"
        if isinstance(node, dict):
            ref = node.get("$ref")
            if ref is not None and not (isinstance(ref, str) and ref.startswith("#")):
                return "param_schema may only use a local $ref (starting with '#')"
            stack.extend((child, depth + 1) for child in node.values())
        elif isinstance(node, list):
            stack.extend((child, depth + 1) for child in node)
    return None


class HttpToolSpec(CamelModel):
    """One endpoint of an HTTP API connection, as the tools editor saves it."""

    name: str = Field(pattern=_HTTP_TOOL_NAME)
    description: str = Field(default="", max_length=4000)
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]
    url_template: str = Field(min_length=1, max_length=2000)
    param_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    param_locations: dict[str, Literal["path", "query", "header", "body"]] = Field(
        default_factory=dict
    )
    body_param: str | None = Field(default=None, max_length=200)
    #: A label the editor groups endpoints by (e.g. an API's tag).
    group: str = Field(default="", max_length=120)

    @field_validator("url_template")
    @classmethod
    def _a_path_below_the_base_url(cls, value: str) -> str:
        if not value.startswith("/") or value.startswith("//") or "://" in value:
            raise ValueError("url_template must be a path below the base URL, starting with '/'")
        return value

    @field_validator("param_schema")
    @classmethod
    def _an_object_json_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        problem = _schema_shape_problem(value)
        if problem:
            raise ValueError(problem)
        size = len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())
        if size > PARAM_SCHEMA_MAX_BYTES:
            raise ValueError(f"param_schema is larger than {PARAM_SCHEMA_MAX_BYTES} bytes")
        try:
            jsonschema.validators.validator_for(value).check_schema(value)
        except jsonschema.SchemaError as exc:
            raise ValueError(f"param_schema is not a valid JSON Schema: {exc.message}") from exc
        except RecursionError as exc:
            raise ValueError("param_schema is nested too deeply") from exc
        if value.get("type", "object") != "object":
            raise ValueError("param_schema must describe an object (type: object)")
        return value


class HttpToolScopesSpec(CamelModel):
    read: list[str] = Field(default_factory=list)
    modify: list[str] = Field(default_factory=list)


class ImportMetadataSpec(CamelModel):
    """Where a connection's tools were imported from, for re-reading later."""

    source_url: str | None = Field(default=None, max_length=2000)
    fingerprint: str = Field(max_length=128)
    imported_at: str = Field(max_length=64)
    title: str = Field(default="", max_length=300)
    version: str = Field(default="", max_length=100)


class UpdateHttpToolsRequest(CamelModel):
    """Replace an HTTP API connection's tools and their read/modify
    classification. A tool in neither list stays `modify` (fail-closed).
    `openapi` omitted keeps the stored import metadata; null removes it."""

    http_tools: list[HttpToolSpec] = Field(max_length=2000)
    scopes: HttpToolScopesSpec
    openapi: ImportMetadataSpec | None = None

    @model_validator(mode="after")
    def _consistent(self) -> UpdateHttpToolsRequest:
        counts = Counter(t.name for t in self.http_tools)
        dupes = sorted(name for name, n in counts.items() if n > 1)
        if dupes:
            raise ValueError(f"tool names must be unique: {', '.join(dupes)}")
        unknown = sorted((set(self.scopes.read) | set(self.scopes.modify)) - set(counts))
        if unknown:
            raise ValueError(f"scopes name unknown tools: {', '.join(unknown)}")
        both = sorted(set(self.scopes.read) & set(self.scopes.modify))
        if both:
            raise ValueError(f"a tool is either read or modify, not both: {', '.join(both)}")
        tools = [t.model_dump(mode="json") for t in self.http_tools]
        size = len(json.dumps(tools, separators=(",", ":"), ensure_ascii=False).encode())
        if size > HTTP_TOOLS_MAX_BYTES:
            raise ValueError(
                f"the tools are larger than {HTTP_TOOLS_MAX_BYTES} bytes together; "
                "split the API or leave out endpoints"
            )
        return self


class RunAgentRequest(CamelModel):
    task: str
    mcp_connection_id: uuid.UUID | None = None
    #: The thing of the company overview the run is started from: only which one. What the
    #: agent is told of it the server looks up (`oc8.world.given`).
    thing_ref_id: uuid.UUID | None = None


class SetBudgetRequest(CamelModel):
    department_id: uuid.UUID | None = None
    soft_limit_tokens: int | None = None
    hard_limit_tokens: int | None = None
    dollar_budget_usd: float | None = None


class CreateTriggerRequest(CamelModel):
    kind: Literal["cron", "event", "webhook"]
    task_text: str
    cron_expression: str | None = None
    #: IANA zone the cron expression is read in; the organisation's when omitted.
    timezone: str | None = Field(default=None, max_length=64)
    event_source: str | None = None
    event_type: str | None = None
    acts_for_creator: bool = False
    #: A webhook only: it delivers what people outside wrote, so its runs
    #: answer to an outsider instead of running as automatic work.
    carries_messages: bool = False
    #: A polled event only: the login it listens on, which must be the agent's
    #: fixed login for the event capa's tools -- filled in from it when omitted.
    event_target_credential_id: uuid.UUID | None = None
    #: The same for a login that is an OAuth connection; at most one of the two.
    event_target_oauth_connection_id: uuid.UUID | None = None
    #: A polled event only: its declared settings (`TriggerDecl.config`).
    event_config: dict[str, Any] | None = Field(default=None, max_length=16)
    #: What a person calls it, to tell several triggers on one event apart.
    name: str | None = Field(default=None, max_length=200)
    #: An event a capa polls or pushes only: "Only start if ...", checked on
    #: each event's summary. At most 1,000 characters once stripped
    #: (`triggers.service.clean_precondition`, a 422 past it); the raw text
    #: at most 4,000.
    precondition: str | None = Field(default=None, max_length=4000)


class UpdateTriggerRequest(CamelModel):
    task_text: str | None = None
    enabled: bool | None = None
    cron_expression: str | None = None
    #: A new zone for the schedule; omitted keeps the one it has.
    timezone: str | None = Field(default=None, max_length=64)
    acts_for_creator: bool | None = None
    carries_messages: bool | None = None
    #: A polled event only: new settings, or the agent's new fixed login.
    #: Either change starts a fresh baseline.
    event_config: dict[str, Any] | None = Field(default=None, max_length=16)
    event_target_credential_id: uuid.UUID | None = None
    event_target_oauth_connection_id: uuid.UUID | None = None
    #: A new name; empty removes it, omitted keeps it.
    name: str | None = Field(default=None, max_length=200)
    #: A new precondition; empty removes it, omitted keeps it.
    precondition: str | None = Field(default=None, max_length=4000)


class CreateSecretRequest(CamelModel):
    name: str
    value: str
    kind: str = "generic"


class CreateCredentialRequest(CamelModel):
    name: str
    credential_type: str
    field_values: dict[str, Any] = {}


class UpdateCredentialRequest(CamelModel):
    name: str | None = None
    field_values: dict[str, Any] | None = None


class UpdatePolicyRequest(CamelModel):
    """Partial update for a SupervisionPolicy (§8.6): all fields optional.

    Only fields present in the request body (``model_dump(exclude_unset=True)``)
    are applied — omitted fields leave the stored policy untouched.
    """

    checkpoint_every: dict[str, Any] | None = None
    drift_thresholds: dict[str, Any] | None = None
    allowed_interventions: list[Literal["steer", "rewind", "pause_escalate", "reassign"]] | None = (
        None
    )
    judge_model_config_id: uuid.UUID | None = None
    sampling_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    judge_rubric: dict[str, Any] | None = None


class CompleteOAuthRequest(CamelModel):
    pending: str


class StartOAuthRequest(CamelModel):
    """`owner`: whose account the result is -- the caller's own ("me") or the
    organisation's (needs integration:manage). `scopes` overrides the tool
    scope set and is accepted for an organisation connection only."""

    scope_set: Literal["tools"] = "tools"
    owner: Literal["me", "organisation"] = "me"
    scopes: list[str] | None = None
    #: Opt-in permission sets switched on for this connect, by the key an
    #: installed capa declares for the provider (`optional_scopes`).
    scope_options: list[Annotated[str, Field(pattern=SCOPE_OPTION_KEY_PATTERN)]] = Field(
        default_factory=list, max_length=10
    )


class CreateConnectionCredentialRequest(CamelModel):
    """Connect Odoo/HubSpot/Jira with a form (connections design)."""

    integration: str
    owner: Literal["me", "organisation"] = "me"
    name: str | None = None
    field_values: dict[str, Any]


class SetCredentialDepartmentsRequest(CamelModel):
    """Enable an organisation login for these departments, or for all."""

    department_ids: list[uuid.UUID] = Field(default_factory=list, max_length=1000)
    all_departments: bool = False


class CheckConnectionCredentialRequest(CamelModel):
    integration: str
    field_values: dict[str, Any]
    #: The stored login these values edit: a field left out, or a secret
    #: left blank, is checked with its stored value.
    credential_id: uuid.UUID | None = None


class SystemCheckRequest(CamelModel):
    """Test the values of a system that may not be installed yet. Deliberately
    no credential id: a stored secret must never be part of this check."""

    model_config = ConfigDict(extra="forbid")

    capa: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    field_values: dict[str, Any]


class SystemConnectItem(CamelModel):
    """One system to connect: its values (tested on the server once more) and
    who may use the login. The connect window's form, also part of a hire."""

    model_config = ConfigDict(extra="forbid")

    capa: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    field_values: dict[str, Any]
    scope: Literal["agent", "department", "org"]
    #: The login's name; the system's label when left out.
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = None


class SystemConnectRequest(SystemConnectItem):
    """`POST /systems/connect`: the agent to bind (needed for scope `agent`),
    or the department (scope `department` without an agent)."""

    agent_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None


class DevicePollRequest(CamelModel):
    """Body for `POST /models/chatgpt-subscription/device/poll`.

    Deliberately stateless on the server: `expires_at` is computed
    client-side from `device/start`'s `expiresIn` and echoed back on every
    call, so the endpoint can answer "expired" before ever calling OpenAI --
    see `poll_chatgpt_device_login`'s docstring in catalog.py.
    """

    device_auth_id: str
    user_code: str
    #: A real datetime, not a string parsed by hand in the handler: a
    #: malformed value used to raise `ValueError` and a timezone-naive one
    #: `TypeError` (comparing it to an aware `now()`), each a bare 500 on an
    #: authenticated endpoint. `AwareDatetime` rejects both at validation time
    #: with a 422. The frontend already sends `new Date(...).toISOString()`,
    #: which is aware ("...Z") and needs no change.
    expires_at: AwareDatetime


class CreateServiceConnectionRequest(CamelModel):
    """A non-interactive credential a tenant admin submits directly -- no
    redirect, no consent screen. `tenant_id` here is the customer's OWN Azure
    AD tenant, not oc8's tenant concept; kept as its own field name
    (`azure_tenant_id`) on the wire so nobody misreads it as oc8's principal.tenant_id."""

    azure_tenant_id: str
    client_id: str
    client_secret: str


class CreateGoogleServiceConnectionRequest(CamelModel):
    """A non-interactive credential a tenant admin submits directly for
    Google's service-account JWT-bearer grant -- no redirect, no consent
    screen. `service_account_key_json` is the whole downloaded key file
    (JSON), not just the private key, so the provisioner can read
    `client_email` out of it too."""

    service_account_key_json: str
    shared_drive_ids: str = ""
    delegated_mailboxes: str = ""
    default_mailbox: str = ""


class CreateMemberRequest(CamelModel):
    """Enrol a person this tenant has not seen yet (§5).

    `subject` is the token's `sub`, verbatim -- the same string the IdP will send
    when they first sign in, which is what makes this an upsert on
    `(tenant_id, subject)` rather than a second row for the same human.
    """

    subject: str = Field(min_length=1)
    display_name: str = ""
    #: Built-in role for an invitation through an external inviter (see
    #: oc8.workspace.inviter). Ignored for local invitations, whose role is set
    #: afterwards with PUT /members/{id}/role.
    role: str | None = None
    #: TRI-STATE, and that is the fix for a silent 200: `None` means "leave it as
    #: it is", `true` grants, `false` REVOKES.
    #:
    #: It defaulted to `False`, and `upsert_member` only ever widened, so
    #: `{"subject": …, "allDepartments": false}` returned 200 with the flag still
    #: set -- an administrator taking company-wide decide authority away from a
    #: demoted CEO was told it worked and nothing had happened. The design calls
    #: this grant "durable, audited and revocable" (§2) and `models/identity.py`
    #: repeats "revocable"; nothing in `src/` wrote `False` anywhere.
    #:
    #: Tri-state rather than a plain `bool` because the two failure modes are
    #: symmetrical: with a `False` default, a POST that only meant to set a
    #: display name would silently strip a CEO of his company-wide view.
    all_departments: bool | None = None
    #: Optional so a person who will sign in through the IdP still enrols with
    #: no local credential at all. When given, hashed and written to
    #: `password_hash` in the same request that creates the row, so an
    #: administrator who types a password here does not need a second call
    #: to `PUT /members/{id}/password` before the person can sign in.
    password: str | None = Field(default=None, min_length=8, max_length=1024)
    #: Whether somebody without a password gets an invite link. Left out: whoever is new
    #: here, and whoever is named again with nothing about them changed.
    invite: bool | None = None


class SetMemberPasswordRequest(CamelModel):
    """Set or reset a member's local password (§5). Admin-only.

    Mirrors `PasswordSetupRequest`'s bounds exactly -- the same password that
    would be accepted at first-run setup must be accepted here, or an
    administrator hits a rule this form never explained.
    """

    password: str = Field(..., min_length=8, max_length=1024)


class RenameMemberSubjectRequest(CamelModel):
    """Change a member's sign-in identity (§5).

    Safe because Community's local password login is the only identity
    provider this edition ships: `subject` is the member's own email, an
    administrator-owned value with nothing external it has to keep matching
    on every request.
    """

    subject: str = Field(..., min_length=1, max_length=255)


class UpdateDisplayNameRequest(CamelModel):
    """Self-service display-name change (`PUT /auth/me/display-name`).

    No password confirmation: a display name is cosmetic and carries no
    authority, which mirrors `CreateMemberRequest` accepting `display_name`
    with no extra gate. The two requests that DO move the sign-in identity
    (`ChangeOwnPasswordRequest`, `ChangeOwnEmailRequest`) demand the current
    password instead.
    """

    display_name: str = Field(..., min_length=1, max_length=255)


class ChangeOwnPasswordRequest(CamelModel):
    """Self-service password change (`PUT /auth/me/password`).

    `current_password` is mandatory and is the whole difference from the
    admin-only `SetMemberPasswordRequest`: a caller here proves they still
    know the OLD password before setting a new one, so a borrowed session
    cannot silently lock the real owner out of their own account.

    `new_password` mirrors `SetMemberPasswordRequest`/`PasswordSetupRequest`
    bounds exactly -- a password accepted at first-run setup must be accepted
    here too.
    """

    current_password: str = Field(..., min_length=1, max_length=1024)
    new_password: str = Field(..., min_length=8, max_length=1024)


class ChangeOwnEmailRequest(CamelModel):
    """Self-service email (sign-in identity) change (`PUT /auth/me/email`).

    Same current-password gate as `ChangeOwnPasswordRequest`, for a sharper
    reason: the email IS the login, so an unguarded change would let whoever
    holds a session move the account to an address they control. Whether the
    new address applies at once or only after a confirmation link depends on
    whether the tenant has a mail server configured -- see the endpoint.

    `new_email` is an `EmailStr`, not a length-checked `str`. On the
    no-mail-server branch this value is written straight into
    `org_member.subject` and committed, so "nonsense" was a valid new LOGIN --
    and one nobody can mail a correction to. It is lowercased on the way in;
    see `_normalized_address`.
    """

    current_password: str = Field(..., min_length=1, max_length=1024)
    new_email: EmailStr = Field(..., max_length=255)

    _normalize_new_email = field_validator("new_email")(_normalized_address)


class ConfirmEmailChangeRequest(CamelModel):
    """The mailed link coming back (`POST /auth/email/confirm`).

    One field, and no `email` beside it on purpose: the address to move to is
    read off the stored token row, never off the request. A body that also
    carried the target address would let whoever holds a link redirect it
    somewhere else, which is the entire thing the confirmation exists to stop.

    No bearer token accompanies this: the link is the credential, and it is
    proof the caller reads the address the change is moving TO.
    """

    token: str = Field(..., min_length=1, max_length=512)


class ForgotPasswordRequest(CamelModel):
    """Ask for a reset link (`POST /auth/password/forgot`).

    Deliberately the same shape as `PasswordLoginRequest` minus the password:
    email only, no tenant field, because Community is single-instance and the
    organization is resolved server-side by `_get_singleton_organization`.

    Validated and lowercased like `ChangeOwnEmailRequest.new_email`, so the
    same person typing the same address two different ways reaches the same
    account. A malformed address is a 422 -- that is a fact about the request,
    not about who has an account here, so it leaks nothing the generic 202 was
    protecting.
    """

    email: EmailStr = Field(..., max_length=255)

    _normalize_email = field_validator("email")(_normalized_address)


class ResetPasswordRequest(CamelModel):
    """Spend a reset link on a new password (`POST /auth/password/reset`).

    No `current_password` -- there is none to know; possession of the mailed
    token IS the proof, which is why the token is single-use and short-lived.
    `new_password` mirrors `PasswordSetupRequest`/`ChangeOwnPasswordRequest`
    bounds exactly: a password accepted at first-run setup must be accepted
    here, or somebody locked out of their account meets a rule for the first
    time at the worst possible moment.
    """

    token: str = Field(..., min_length=1, max_length=512)
    new_password: str = Field(..., min_length=8, max_length=1024)


class GrantSeatRequest(CamelModel):
    """Put somebody in a department, at one of exactly two seat roles.

    `seat_role` is validated against `SEAT_PERMISSIONS` in the route rather than
    typed as a Literal here, so the closed vocabulary lives in one place -- the
    day a third seat role is added, it is added there and to the CHECK
    constraint, and this body needs no edit to stay in step.
    """

    seat_role: str
    #: Tri-state, and the tri-state is load-bearing. `None` means "leave
    #: unchanged" -- a plain `bool = False` default would make an ordinary,
    #: unrelated seat_role promotion/demotion silently STRIP an already-granted
    #: toggle the moment the caller omits the field. See `grant_seat`.
    agent_manage: bool | None = None
    #: The flow twin of `agent_manage`, tri-state for the same reason.
    flow_manage: bool | None = None


class AnswerClarificationRequest(CamelModel):
    """The answer the agent is waiting for: a sentence, or the picked options of
    the structured questions it asked (spec §4.1).

    At least one of the two is required, because an empty answer resumes the run
    with nothing to act on: the agent asked because it could not proceed, and ""
    is not an answer, it is the same question again with a person's time spent on
    it. Free text keeps working for structured questions too -- it is read like a
    messenger reply (`1,3`, `1: 2; 2: yes`) by `parse_messenger_answer` -- but on
    a run parked on SEVERAL questions any prose collapses onto the first one, so
    the inbox's question card sends `answers` instead.
    """

    answer: Annotated[str, StringConstraints(min_length=1)] | None = None
    #: `{question id: [option keys] | free text}`, same shape as ChatAnswerRequest.
    answers: (
        dict[
            Annotated[str, StringConstraints(min_length=1, max_length=64)],
            Annotated[
                list[Annotated[str, StringConstraints(min_length=1, max_length=64)]],
                Field(max_length=8),
            ]
            | Annotated[str, StringConstraints(max_length=2000)],
        ]
        | None
    ) = Field(default=None, max_length=6)

    @model_validator(mode="after")
    def _one_of_the_two(self) -> AnswerClarificationRequest:
        if self.answer is None and not self.answers:
            raise ValueError("an answer is required")
        return self


class ChatAnswerRequest(CamelModel):
    """The member's answer to a question the chat's run parked on (spec §4.1).

    `answers` is `{question id: [option keys] | free text}` for structured
    questions; `text` is a written answer (a plain question, or a messenger-style
    reply like `1,3`). One of the two -- checked in the route, since which one
    fits depends on what was asked.
    """

    model_config = ConfigDict(extra="forbid")

    #: At most `MAX_QUESTIONS` entries, each id and option key at most 64 chars,
    #: at most `MAX_OPTIONS` keys per answer, a written answer at most 2000
    #: chars. Ids and keys the question did not offer are refused in
    #: `validate_answers`; these caps bound the request before it gets there.
    answers: (
        dict[
            Annotated[str, StringConstraints(min_length=1, max_length=64)],
            Annotated[
                list[Annotated[str, StringConstraints(min_length=1, max_length=64)]],
                Field(max_length=8),
            ]
            | Annotated[str, StringConstraints(max_length=2000)],
        ]
        | None
    ) = Field(default=None, max_length=6)
    text: str | None = Field(default=None, max_length=2000)


class CreateTaskRequest(CamelModel):
    """A member putting new work directly on a department's team lead, from
    the My Work task board rather than a chat session.
    """

    department_id: str
    instructions: str = Field(min_length=1)
    title: str | None = None


class CreateRoleRequest(CamelModel):
    """Compose a tenant-defined role: a NAME and a SET of permission strings.

    Nothing else. No parent, no inheritance, no per-object grant, no constraint
    expression -- the stored artefact is always a flat set, and the two columns
    that would allow anything else are pinned shut by CHECK constraints rather
    than by a comment.

    `based_on` pre-ticks the boxes in the UI and is deliberately NOT STORED.
    Storing it would make it a parent, and a parent is inheritance: the day
    somebody edits `operator` in code, every role "based on" it would change
    underneath its author without an audit event naming the change.

    There is no `kind` field, and sending one changes nothing. Tenant-defined
    AGENT roles are deferred (`agent:manage`, a second editor); until then there
    must be no path from this form into the population whose vocabulary is
    `tool:read|write|send`, including by adding a key to the JSON.
    """

    name: str = Field(min_length=1)
    description: str = ""
    permissions: list[str] = Field(default_factory=list)
    based_on: str | None = None


class UpdateRoleRequest(CamelModel):
    """FULL replacement of what a role grants, and of the sentence describing it.

    Replacement rather than a patch, because a role IS its set: a PATCH shape
    ("add these, remove those") makes the screen's Save button send a diff
    against a version it read some seconds ago, and two administrators editing
    one role would each land half an edit with no way to notice.

    That last sentence was true of this shape as well until the write took a row
    lock: the replacement is a DELETE and then INSERTs, and two of them under
    READ COMMITTED merged into their union -- each administrator landing half an
    edit, exactly as promised here, through the transaction rather than through
    the wire format. See `roles/service.load_role`'s `for_update`.

    `name` is absent on purpose -- renaming is refused. The name is what the
    audit trail says, and a rename would retroactively change what every earlier
    entry appears to be about. Delete-and-recreate is the sanctioned path, and
    the unique index is unconditional so the old name is never handed on.

    **Both fields are REQUIRED, and that is the difference between a replacement
    and a default.** They carried `= ""` and `= Field(default_factory=list)`, so
    a body that simply omitted `permissions` -- a client bug, a hand-written
    curl, a proxy dropping a key -- was indistinguishable on the wire from "take
    all twenty-one grants away from forty people", and was answered 200 with an
    audit event recording the revocation as intended. Full replacement is the
    right shape; full replacement of a field the caller never named is not.
    """

    description: str
    permissions: list[str]


class SetMemberRoleRequest(CamelModel):
    """Give one person a role, or take the override away.

    `None` is not "no permissions": it clears `org_member.role_id`, and the
    person resolves through their token exactly as they did before this feature
    existed. That is the difference between demoting somebody and un-demoting
    them, and it is why the column is nullable rather than defaulted.
    """

    role_id: uuid.UUID | None = None


class BulkAssignRoleRequest(CamelModel):
    """The same role for many people, in ONE transaction.

    The five-hundred-person tenant's onboarding shape. One transaction because a
    commit per person inside `tenant_session` would unbind `app.tenant_id` and
    every assignment after the first would silently affect zero rows -- and one
    audit event per assignment regardless, because "40 people were given a role"
    is not an answer to "when did Anna get this".
    """

    member_ids: list[uuid.UUID] = Field(min_length=1)
    role_id: uuid.UUID | None = None


class PushSubscriptionKeys(CamelModel):
    p256dh: str
    auth: str


class PushSubscribeRequest(CamelModel):
    endpoint: str
    keys: PushSubscriptionKeys


class PutDashboardLayoutRequest(CamelModel):
    widgets: list[WidgetInstanceDTO] = Field(max_length=50)
    template_id: str | None = None


class CreateDashboardPresetRequest(CamelModel):
    name: str = Field(min_length=1, max_length=80)
    widgets: list[WidgetInstanceDTO] = Field(max_length=50)
    scope: Literal["personal", "tenant"] = "personal"

    @field_validator("name")
    @classmethod
    def non_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class UpdateCopilotProfileRequest(CamelModel):
    """What a member sets of their own. What is not sent stays; null takes it back.
    Oscar's name and look are fixed: a client still sending `displayName` or `avatar`
    gets a 422 for the unknown field instead of a 200 that silently changed nothing."""

    model_config = ConfigDict(extra="forbid")

    #: Where notices and approvals go: a messenger the member has linked. Null: the last used.
    channel: str | None = Field(default=None, max_length=200)
    #: An IANA name. Null: the organisation's.
    timezone: str | None = Field(default=None, max_length=64)

    @field_validator("timezone")
    @classmethod
    def _a_known_zone(cls, value: str | None) -> str | None:
        return valid_timezone(value) if value is not None else None


class CopilotSkillChoiceRequest(CamelModel):
    enabled: bool


class CreateCopilotOwnSkillRequest(CamelModel):
    """Lengths are checked by `oc8.copilot.member_skills`, which answers
    with a reason a person can act on."""

    name: str
    description: str = ""
    instructions: str


class UpdateCopilotOwnSkillRequest(CamelModel):
    name: str | None = None
    description: str | None = None
    instructions: str | None = None
    enabled: bool | None = None


class UpdateResponsibilityRequest(CamelModel):
    state: Literal["active", "paused", "done", "cancelled"]
    reason: str = ""


class StopRunRequest(CamelModel):
    """The body of `POST /runs/{id}/stop` and `/runs/{id}/cancel`, optional.

    `force` (`Stopp erzwingen`): abort the call in flight instead of waiting
    for the run's next step boundary; a run nothing owns any more is closed at
    once. The same permission as the plain stop."""

    force: bool = False


class RunInputRequest(CamelModel):
    """Mirrors `ck_run_input_text` (migration 0112) and MAX_INPUT_CHARS."""

    text: str = Field(min_length=1, max_length=4000)
    #: `steer`: read at the run's next step. `next_turn`: the chat's next turn
    #: once the run ends (spec §5.5).
    delivery: Literal["steer", "next_turn"] = "steer"
    #: The "Web" switch for the turn a `next_turn` input becomes (spec §10);
    #: ignored for `steer`.
    web: bool = False


class EditRunInputRequest(CamelModel):
    """A waiting `next_turn` input's new text; same bounds as `RunInputRequest`."""

    text: str = Field(min_length=1, max_length=4000)
    #: The new "Web" switch; None keeps it.
    web: bool | None = None


class SetAgentToolAccessRequest(CamelModel):
    mode: Literal["user", "fixed"]
    oauth_connection_id: uuid.UUID | None = None
    credential_id: uuid.UUID | None = None
    #: Required when the target is the caller's own account.
    confirm_share: bool = False


class VerifyRecordLinksRequest(CamelModel):
    message_id: uuid.UUID
    #: One chat answer's worth of links; the URL cap matches what `enrich` issues.
    urls: list[Annotated[str, StringConstraints(max_length=2000)]] = Field(max_length=100)


class BoardShareRequest(CamelModel):
    """`POST /boards/{id}/shares`: exactly one of the two (checked by the service,
    which answers 422 for neither, both, or a target that is not live)."""

    member_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None


MAX_BATCH_TOKEN_CAP = 100_000_000


class AgentBatchUpdateRequest(CamelModel):
    """Only the fields sent change (`model_fields_set`). The route decides
    which ones the batch's state still allows."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    instruction: str | None = Field(default=None, max_length=20_000)
    result_columns: list[dict[str, Any]] | None = Field(default=None, max_length=50)
    token_cap: int | None = Field(default=None, ge=1_000, le=MAX_BATCH_TOKEN_CAP)


class AgentBatchStartRequest(CamelModel):
    keep_rehearsed_version: bool = False


class _StrictCamel(CamelModel):
    model_config = ConfigDict(
        alias_generator=CamelModel.model_config.get("alias_generator"),
        populate_by_name=True,
        extra="forbid",
    )


class CheckPathIn(_StrictCamel):
    """A submitted check path, camelCase on the wire (`readTool`,
    `fromCall`, `idArg`, `fixed`, `callGuard`, `responseId`, `field`), stored
    snake_case. The keys inside `fromCall`, `fixed` and `callGuard` are
    argument names and pass through unchanged. Loosely typed like a rule:
    the strict parse refuses it."""

    read_tool: Any = None
    from_call: Any = None
    id_arg: Any = None
    fixed: Any = None
    call_guard: Any = None
    response_id: Any = None
    field: Any = None


class GuardrailFieldRefIn(_StrictCamel):
    source: Any = None
    path: Any = None
    key: Any = None
    check_path: CheckPathIn | None = None


class OwnActionIn(_StrictCamel):
    """A submitted own action; the paths in `match` pass through unchanged.
    Loosely typed: the strict parse refuses it."""

    id: Any = None
    label: Any = None
    connection: Any = None
    tool: Any = None
    match: Any = None


class GuardrailScopeIn(_StrictCamel):
    connection: Any = None
    tool: Any = None
    kind: Any = None
    except_tools: Any = None
    own_action: Any = None


class GuardrailConditionIn(_StrictCamel):
    field: GuardrailFieldRefIn
    type: Any = None
    op: Any = None
    value: Any = None
    then: Any = None


class GuardrailLimitIn(_StrictCamel):
    max: Any = None
    per: Any = None
    tools: Any = None


class GuardrailRuleIn(_StrictCamel):
    """One submitted rule. Loosely typed on purpose: the strict rule parse
    (`guardrails.validate.parse_for_save`) refuses it with the rule's index."""

    id: Any = None
    scope: GuardrailScopeIn
    state: Any = None
    conditions: list[GuardrailConditionIn] | None = None
    limit: GuardrailLimitIn | None = None
    text: Any = None
    understood_as: Any = None
    accepted: Any = None
    origin: Any = None
    risk_acknowledged: Any = None
    yields_to_conditions: Any = None


class GuardrailSetRequest(_StrictCamel):
    schema_version: Any = None
    basic: Any = None
    rules: list[GuardrailRuleIn] = []
    own_actions: list[OwnActionIn] = Field(default_factory=list, max_length=100)

    def to_storage(self) -> dict[str, Any]:
        """The set in the stored (snake_case) form, without what was left out."""
        return self.model_dump(by_alias=False, exclude_unset=True)


class GuardrailCatalogRequest(CamelModel):
    """The connections to list, for the agent being edited (`agent_id`) or
    the department a new one is hired into (`department_id`): one of the
    two, which the caller must be allowed to write an agent in."""

    connections: list[str] = Field(default_factory=list, max_length=100)
    department_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None


class GuardrailCheckRequest(GuardrailCatalogRequest):
    """Rules to check; `own_actions` the ones they may name (with an agent,
    its working copy's and published version's count too)."""

    rules: list[GuardrailRuleIn] = []
    own_actions: list[OwnActionIn] = Field(default_factory=list, max_length=100)


class GuardrailInterpretRequest(GuardrailCatalogRequest):
    """Free text to read as a rule (`POST /guardrails/interpret`), for the
    agent or the department `GuardrailCatalogRequest` names; `scope_hint`
    the scope the person is editing ("Gilt für")."""

    text: str = Field(min_length=1, max_length=1000)
    scope_hint: GuardrailScopeIn | None = None


#: An example record's id as a setup read names it: a 64-bit integer or a
#: text of 1 to 64 characters (`record_source`, `status.retest`).
ExampleId = (
    Annotated[int, Field(strict=True, gt=-(2**63), lt=2**63)]
    | Annotated[str, StringConstraints(min_length=1, max_length=64)]
)


class GuardrailRecordFieldsRequest(CamelModel):
    """`POST /agents/{id}/guardrails/record-fields`: the record fields a rule
    on `tool` of `connection` can compare, for `entity` when the system
    names one."""

    connection: str = Field(min_length=1, max_length=200)
    tool: str = Field(min_length=1, max_length=200)
    entity: str | None = Field(default=None, min_length=1, max_length=200)


class GuardrailRecordCheckPathRequest(CamelModel):
    """`POST /agents/{id}/guardrails/record-check-path`: the check path that
    reads the record a call of `tool` on `connection` acts on, for `entity`
    (a plain name such as `account.move`) when the system needs one, and
    `field` (a key path of the sample, e.g. `record.amount_total`) once the
    person chose one. Nothing is read."""

    connection: str = Field(min_length=1, max_length=200)
    tool: str = Field(min_length=1, max_length=200)
    entity: str | None = Field(default=None, pattern=ENTITY_PATTERN.pattern)
    field: str | None = Field(default=None, min_length=1, max_length=500)


class GuardrailRecordReadRequest(CamelModel):
    """`POST /agents/{id}/guardrails/record-sample` and `record-value`: read
    record `example_id` as `check_path` reads it. `check_path.field` may be
    empty for the sample; the value needs it."""

    connection: str = Field(min_length=1, max_length=200)
    check_path: CheckPathIn
    example_id: ExampleId


class GuardrailRecordValueRequest(GuardrailRecordReadRequest):
    """`POST /agents/{id}/guardrails/record-value`; `boolean` when a boolean
    condition reads the field (an empty Odoo field is then `false`, not
    doubt)."""

    boolean: bool = False


class GuardrailOwnActionRequest(CamelModel):
    """`POST /agents/{id}/guardrails/own-action`: a person's words for one
    specific action, on `connection` when given."""

    text: str = Field(min_length=1, max_length=1000)
    connection: str | None = Field(default=None, min_length=1, max_length=200)


class GuardrailRetestRequest(CamelModel):
    """`POST /agents/{id}/guardrails/rules/{rule_id}/retest`: the example
    and, for a check path whose entity comes from each call, the entity the
    person chose, if any (kept on the status row, never in the rule).
    Checked by `status.retest`, which the route answers with 422
    `invalid_example_id` / `invalid_entity`."""

    example_id: Any = None
    entity: Any = None


class SetDepartmentAreasRequest(CamelModel):
    """`PUT /data-rights/departments/{id}/{toolKey}`: the areas the
    department's people see without a login of their own; empty withdraws. `seen`: those switched
    on when the person looked; 409 `changed` when others are by now."""

    areas: list[str] = Field(max_length=100)
    seen: list[str] = Field(max_length=100)


class SeenAgentRelease(CamelModel):
    """The agent's release for the system, and whether its review ran, when
    the person looked."""

    areas: list[str] = Field(max_length=100)
    department_ids: list[uuid.UUID] = Field(max_length=1000)
    conversations: bool
    in_review: bool


class SetAgentReleaseRequest(CamelModel):
    """`PUT /data-rights/agents/{id}/{toolKey}`: the areas the agent answers
    with, and whom: departments and, with `conversations`, outside people.
    409 `changed` or `review_ended` when `seen` is not how it is by now."""

    areas: list[str] = Field(max_length=100)
    department_ids: list[uuid.UUID] = Field(max_length=1000)
    conversations: bool
    seen: SeenAgentRelease


class WorldLoginChoice(CamelModel):
    """The organisation's login a system is read with into the map."""

    credential_id: uuid.UUID | None = None
    oauth_connection_id: uuid.UUID | None = None


class SwitchOnWorldSourceRequest(WorldLoginChoice):
    connection_id: uuid.UUID

    @model_validator(mode="after")
    def _one_login(self) -> SwitchOnWorldSourceRequest:
        if (self.credential_id is None) == (self.oauth_connection_id is None):
            raise ValueError("name exactly one login")
        return self


class ChangeWorldSourceRequest(WorldLoginChoice):
    """Another login, or `paused`: true stops the fetching, false goes on with
    it, also after a problem. Or `confirm_gone`: the many records missing there
    (`many_gone`) may go here too."""

    paused: bool | None = None
    confirm_gone: Literal[True] | None = None

    @model_validator(mode="after")
    def _one_change(self) -> ChangeWorldSourceRequest:
        asked = [self.credential_id, self.oauth_connection_id, self.paused, self.confirm_gone]
        if sum(value is not None for value in asked) != 1:
            raise ValueError("name one login, or whether it is paused, or confirm what is gone")
        return self


class WriteWorldNoteRequest(CamelModel):
    """A note at a record of the map. What it may hold says `world.notes.cleaned`."""

    text: str
    #: The kind of the person's own entry it is shared out of. Which one is not said, and
    #: anything else that is sent of it is not taken.
    shared_from: Literal["appointment", "mail", "chat"] | None = None


class ChangeWorldWatchRequest(CamelModel):
    """Taking back that the own login may be asked for it. Allowed it is when it is made."""

    model_config = ConfigDict(extra="forbid")

    own_login: Literal[False]


class CorrectWorldRequest(CamelModel):
    """Two records of the map are the same thing, or are not."""

    a: uuid.UUID
    b: uuid.UUID
    verdict: Literal["same", "different"]


class DirectorySettingsRequest(CamelModel):
    enabled: StrictBool


class AcceptDirectoryReadingRequest(CamelModel):
    """`found`: how many people the reading had that is asked about. Not 0: a company
    without anybody is not taken over, the directory is switched off instead."""

    model_config = ConfigDict(extra="forbid")

    found: Annotated[StrictInt, Field(ge=1, le=2_000_000_000)]


def _one_line(value: object) -> object:
    """What nobody can read is nothing."""
    if not isinstance(value, str):
        return value
    if "\0" in value:
        raise ValueError("no NUL character is possible")
    return one_line(value)


def _no_address(value: str) -> str:
    """Everybody sees these texts, and an address nobody."""
    if has_address(value):
        raise ValueError("no address, as everybody sees this")
    return value


_PersonName = Annotated[
    str, BeforeValidator(_one_line), Field(max_length=200), AfterValidator(_no_address)
]
_PersonText = Annotated[
    Annotated[str, Field(max_length=200), AfterValidator(_no_address)] | None,
    BeforeValidator(_one_line),
]


class AddDirectoryEntryRequest(CamelModel):
    """A colleague, typed by hand. `memberId` says who of oc8 it is, and is not given out
    again. A member has one such entry at most."""

    model_config = ConfigDict(extra="forbid")

    name: _PersonName
    department: _PersonText = None
    job_title: _PersonText = None
    member_id: uuid.UUID | None = None
    hidden: StrictBool = False


class ChangeDirectoryEntryRequest(CamelModel):
    """What is left out stays. A fetched entry can only be hidden, or shown again."""

    model_config = ConfigDict(extra="forbid")

    name: _PersonName = ""
    department: _PersonText = None
    job_title: _PersonText = None
    member_id: uuid.UUID | None = None
    hidden: StrictBool = False
