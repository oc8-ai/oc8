"""Plugin manifest v2 (§13.3): generalizes the agent-module manifest with a
plugin type, trust level, permissions, capabilities, entry points and hook
bindings. Backward compatible — old agent-module manifests parse unchanged."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from oc8.authz.pdp import UsageLimit
from oc8.connections.names import LONGEST_NAME
from oc8.credentials.access_list import MAX_ENTRY_LENGTH, parse_access_list
from oc8.data_rights.areas import Area
from oc8.net.outbound import LOGIN_IN_BASE_URL, base_url_has_login, tool_origin
from oc8.world.contract import WorldDecl

logger = logging.getLogger(__name__)

PluginType = Literal[
    "skill",
    "flow_template",
    "agent_template",
    "department_template",
    "connector",
    "vector_index",
    "model_adapter",
    "runtime_adapter",
    "tool_pack",
    "approval_channel",
    "core_extension",
]
TrustLevel = Literal["first_party", "verified", "community"]
SourceFormat = Literal["oc8", "claude", "hybrid"]

#: Permissions a Claude-format hook may require. Derived at discovery from
#: ``claude_hooks`` when not declared explicitly in ``plugin.toml``.
CLAUDE_HOOK_PERMISSIONS = {
    "command": "hooks:claude:command",
    "http": "hooks:claude:http",
    "mcp_tool": "hooks:claude:mcp",
}

#: The only permissions a capa may defer (`Manifest.deferred_permissions`).
#: Each one gates a single kind of contribution that stays off until it is
#: granted; a permission off this list is always consented to at enable.
#: `oc8.capas.lifecycle.deferred_permissions` applies it to stored manifests
#: too, so a stale or edited row cannot widen it.
DEFERRABLE_PERMISSIONS: frozenset[str] = frozenset({"knowledge:write"})


#: The names of oc8's own rights a capa asks for in `permissions`. Some read like an
#: assignment ("secrets:use"), so the credential check (`copilot.redaction`) knows them.
KNOWN_PERMISSIONS: Final = frozenset(
    {
        "approvals:notify",
        "channel.channel:register",
        "connector.connector:register",
        "events.source:register",
        "knowledge:view",
        "knowledge:write",
        "mcp:connect",
        "own:register",
        "runtime.runtime:register",
        "sandbox:run",
        "secrets:use",
        "vector_index.index:register",
        *CLAUDE_HOOK_PERMISSIONS.values(),
    }
)


class ManifestError(ValueError):
    """A manifest failed schema validation."""

    def reason(self) -> str:
        """What is wrong, for whoever sent it. Its text repeats what was sent, where an address
        may hold a password."""
        cause = self.__cause__
        if not isinstance(cause, ValidationError):
            return str(self)
        return "; ".join(
            ": ".join(filter(None, (".".join(map(str, one["loc"])), one["msg"])))
            for one in cause.errors(include_url=False, include_context=False, include_input=False)
        )


class HookBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    point: str
    priority: int = 50
    replace: bool = False


class ClaudeHookAction(BaseModel):
    """One action inside a Claude hooks.json matcher (command, http, …)."""

    model_config = ConfigDict(extra="allow")
    type: str
    command: str = ""
    url: str = ""
    server: str = ""
    tool: str = ""
    prompt: str = ""
    agent: str = ""


class ClaudeHookMatcher(BaseModel):
    """Event matcher block from Claude ``hooks/hooks.json``."""

    model_config = ConfigDict(extra="allow")
    matcher: str = ""
    hooks: list[ClaudeHookAction] = []


class ClaudeHooksSpec(BaseModel):
    """Normalised Claude hooks — separate from oc8 ``handles`` entry points."""

    model_config = ConfigDict(extra="forbid")
    events: dict[str, list[ClaudeHookMatcher]] = {}
    #: Component paths Claude declared unsupported in oc8 v1 (themes, lsp, …).
    unsupported: list[str] = []


class SandboxManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: str | None = None
    build: str | None = None
    services: list[str] = []
    # Setup-field key whose credential authenticates a pull of `image`.
    # Empty means a missing image is pulled anonymously. The credential
    # never becomes a container environment variable.
    registry_credential: str = ""


def check_policy_limits(policies: dict[str, Any]) -> dict[str, Any]:
    """A template's frame or narrowing is an untyped dict, so nothing else
    reads its `limits` before a run does. Checked on install and discovery
    (`check_manifest_limits`), never on every parse of a stored version: a
    stored manifest must keep parsing, and the runtime closes a bad policy
    for its own tool key (`ToolPolicy.from_json`)."""
    # Deferred: `oc8.agent` imports the capas.
    from oc8.agent.blast_radius import LIMITS_KEY, RECORDS_PER_RUN, own_records_per_run

    if isinstance(policies, dict) and LIMITS_KEY in policies:
        limits = policies[LIMITS_KEY]
        if not isinstance(limits, dict) or (
            RECORDS_PER_RUN in limits and own_records_per_run(policies) is None
        ):
            raise ValueError(f"{LIMITS_KEY}.{RECORDS_PER_RUN} must be a whole number from 0")
    tools = policies.get("tools") if isinstance(policies, dict) else None
    if not isinstance(tools, dict):
        return policies
    for key, raw in tools.items():
        if not isinstance(raw, dict) or "limits" not in raw:
            continue
        try:
            parse_usage_limits(raw["limits"])
        except ValueError as exc:
            raise ValueError(f"tool '{key}' has a malformed usage limit: {exc}") from exc
    return policies


class TemplateAgentTrigger(BaseModel):
    """A cron schedule an agent template ships. The ONLY trigger kind an
    agent inside a department template may declare -- a webhook trigger's
    token is a secret and an event trigger names a source that may not exist
    in the target tenant, so neither survives an export/install round trip
    (design's Non-Goals). An agent template lifts the event half of that
    (`TemplateAgentEventTrigger`, `TemplateAgent.triggers`): its source is a
    connection the template itself declares."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["cron"] = "cron"
    cron_expression: str
    task_text: str


class TemplateAgentEventTrigger(BaseModel):
    """An event trigger an agent template ships. `source` names one of the
    template's own `connections_any` / `connections_optional` entries, so it
    always resolves in the hiring tenant (A6). `config` are the settings the
    trigger starts with, each written as a string ("true", "a, b"); the
    person hiring may change them (`capas.service.instantiate_agent`)."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["event"]
    source: str
    event_type: str
    task_text: str
    config: dict[str, str] = {}


#: The most triggers one template may ship.
MAX_TEMPLATE_TRIGGERS = 10


class TemplateAgent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    role_title: str = ""
    mission: str = ""
    is_team_lead: bool = False
    reports_to: str | None = None
    skills: list[str] = []
    persona: str = ""
    narrowing: dict[str, Any] = {}

    # Per-agent step budget (0 = framework default). Lets an agent plugin give a
    # long, multi-record workflow more room without touching the core.
    max_steps: int = 0
    # Per-agent cron schedule a template ships (Capa-Exporter design,
    # Component 3). None = no trigger, the same as every pre-existing
    # manifest that predates this field.
    trigger: TemplateAgentTrigger | None = None
    # Setup-field key holding how many copies of this agent hire creates.
    # Empty means one agent, the historical behavior. The value is a whole
    # number; the core clamps the upper bound so a setup form cannot hire
    # an unbounded team. `{{n}}` in the name (and in the texts hire already
    # substitutes) is the copy's index, starting at 1.
    repeat_from_setup: str = ""
    # Plugin name of a runtime_adapter to assign at hire. Empty leaves
    # runtime_ref unset, the same as every template written before this field.
    runtime: str = ""
    #: Opening questions this agent's composer offers on an empty conversation
    #: (§5.3 of the AI workplace design). Content, like `mission` and `skills`
    #: -- the pack author knows what this agent is good for, and a generic
    #: "What can you do?" teaches nobody anything.
    #:
    #: Capped at six because the composer shows at most three and a picker is
    #: not a manual; each one capped at 120 characters because a starter that
    #: wraps twice is not a starter.
    prompt_starters: list[str] = Field(default_factory=list, max_length=6)
    #: Where this template may be hired: a standard department, or a member's
    #: personal one. A6 adds more.
    scope: Literal["department", "personal"] = "department"
    #: Agent templates only (A6, Ruling 6): connections of which the person
    #: hiring needs at least one, and connections the agent can use but does
    #: not need. A personal template binds the member's own login for each, a
    #: department one an organisation login enabled for the department.
    connections_any: list[str] = []
    connections_optional: list[str] = []
    #: The person hiring may choose more than one of `connections_any` (a bot
    #: on two chat platforms); without it they choose exactly one.
    connections_several: bool = False
    #: Agent templates only: cron and event triggers, in place of the single
    #: `trigger`. A plain union; `extra="forbid"` and `kind` tell the two apart.
    triggers: list[TemplateAgentTrigger | TemplateAgentEventTrigger] = []

    def hire_declarations(self) -> list[str]:
        """The fields set that only a hire of an agent template can honour:
        it binds logins and creates the triggers on them, which instantiating
        a whole department does not."""
        return [
            name
            for name, value in (
                ("connections_any", self.connections_any),
                ("connections_optional", self.connections_optional),
                ("triggers", self.triggers),
            )
            if value
        ]

    # No trust gate on connections or event triggers, for either scope. What
    # `trust` gates is code: only a first_party/verified capa's entry points
    # are imported (`capas.loader`). A template carries none -- a community
    # one could always ship a mission, skills, a narrowing and a schedule, and
    # a personal one connections and event triggers. Like those, these do
    # nothing until an administrator installs and enables the capa and
    # someone who may hire names a login the department may use; the frame
    # stays the ceiling of what the agent is granted.
    @model_validator(mode="after")
    def _connections_and_triggers(self) -> TemplateAgent:
        if self.trigger is not None and self.triggers:
            raise ValueError(f"agent {self.name!r} sets `trigger` or `triggers`, not both")
        if self.connections_several and not self.connections_any:
            raise ValueError(
                f"agent {self.name!r} sets connections_several without connections_any"
            )
        names = [*self.connections_any, *self.connections_optional]
        if any(not n.strip() for n in names):
            raise ValueError(f"agent {self.name!r} lists an empty connection name")
        if len(set(names)) != len(names):
            both = set(self.connections_any) & set(self.connections_optional)
            if both:
                raise ValueError(
                    f"agent {self.name!r}: connection {sorted(both)[0]!r} is in both "
                    "connections_any and connections_optional"
                )
            raise ValueError(f"agent {self.name!r} lists a connection twice")
        if len(self.triggers) > MAX_TEMPLATE_TRIGGERS:
            raise ValueError(f"agent {self.name!r} has more than {MAX_TEMPLATE_TRIGGERS} triggers")
        for trig in self.triggers:
            if isinstance(trig, TemplateAgentEventTrigger) and trig.source not in names:
                raise ValueError(
                    f"agent {self.name!r}: event trigger source {trig.source!r} is not "
                    "in connections_any or connections_optional"
                )
        return self

    @field_validator("prompt_starters")
    @classmethod
    def _starters_are_short_and_non_empty(cls, v: list[str]) -> list[str]:
        cleaned = [s.strip() for s in v if s.strip()]
        too_long = [s for s in cleaned if len(s) > 120]
        if too_long:
            raise ValueError(f"prompt starter is longer than 120 characters: {too_long[0]!r}")
        return cleaned


class DepartmentTemplateSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    frame: dict[str, Any] = {}
    agents: list[TemplateAgent] = []
    starter_tasks: list[dict[str, Any]] = []  # reserved; not instantiated in v1

    @model_validator(mode="after")
    def _agents_are_department_scoped(self) -> DepartmentTemplateSpec:
        # A department template creates a standard department, and binds no
        # login: its agents get their tools from the frame.
        for agent in self.agents:
            declared = agent.hire_declarations()
            if declared:
                raise ValueError(
                    f"agent {agent.name!r} sets {', '.join(declared)}; "
                    "only an agent template may, not an agent of a department template"
                )
            if agent.scope == "personal":
                raise ValueError(
                    f"agent {agent.name!r} has scope 'personal'; "
                    "a department template cannot carry a personal agent"
                )
        return self


#: `SkillTemplateSpec.source_id`: a path-like id of the shared source, e.g.
#: ``office-skills/xlsx``.
SOURCE_ID_PATTERN: Final = r"^([a-z0-9][a-z0-9_./-]{0,127})?$"
#: One `SkillTemplateSpec.requires_runtime` token, e.g. ``office``.
RUNTIME_FEATURE_RE: Final = re.compile(r"[a-z][a-z0-9_-]{0,31}")


class SkillTemplateSpec(BaseModel):
    """A skill a plugin ships. Data only -- no code loading involved."""

    model_config = ConfigDict(extra="forbid")
    name: str
    description: str = ""
    category: str = ""
    instruction: str = ""
    requires_tools: list[str] = []
    requires_kbs: list[str] = []
    guardrails: list[str] = []
    #: Names this skill shipped under before. A shipped skill is found again by
    #: its name, so a rename would otherwise leave the old row -- and every
    #: assignment on it -- behind and create a second one.
    previous_names: list[str] = []
    #: Where this skill's own `references/`/`assets/`/`scripts/` directories
    #: live, relative to the CAPA root -- "" for a skill whose SKILL.md sits at
    #: the capa root itself, "skills/<slug>" for one nested under skills/, and
    #: None for a skill with no on-disk directory at all (a `skills/*.toml`
    #: native skill, or an inline command). None is exactly the case with
    #: nothing for `read_reference_file` (agent/control_tools.py) to serve.
    reference_root: str | None = None
    #: Applied by itself to every agent that can use it -- the capa enabled,
    #: the tools in `requires_tools` granted, a runtime with a shell -- without
    #: an assignment (`oc8.skills.runtime.auto_assigned_skills`). Needs
    #: `requires_tools`: a skill that needs no tool would reach every agent.
    auto_assign: bool = False
    #: The shared source this skill is a copy of, when several capas ship the
    #: same skill (each with its own name and `requires_tools`): an agent that
    #: could use more than one copy gets ONE of them by itself.
    source_id: str = Field(default="", pattern=SOURCE_ID_PATTERN)
    #: What the agent runtime's image must offer for this skill to reach an
    #: agent by itself (`auto_assign`): short lowercase tokens, each one in
    #: `Settings.agent_runtime_features` (e.g. `office`). An explicit
    #: assignment is not gated by it -- an admin chose that skill.
    requires_runtime: list[str] = []

    @field_validator("requires_runtime")
    @classmethod
    def _runtime_tokens(cls, value: list[str]) -> list[str]:
        for token in value:
            if not RUNTIME_FEATURE_RE.fullmatch(token):
                raise ValueError(f"requires_runtime entry {token!r} is not a short lowercase token")
        return value

    @model_validator(mode="after")
    def _auto_assign_needs_tools(self) -> SkillTemplateSpec:
        if self.auto_assign and not self.requires_tools:
            raise ValueError(f"skill {self.name!r}: auto_assign needs requires_tools")
        return self


class SkillPackSpec(BaseModel):
    """SEVERAL skills in one plugin.

    A `skill` plugin could ship exactly one, so a standard set for a company
    meant one plugin per skill -- installed, consented to and enabled one at a
    time. That is friction with no purpose: the skills in a set are chosen
    together, and an operator wants to turn the SET on.

    `skill_template` stays for the plugins that already use it; a manifest may
    carry either, or both.
    """

    model_config = ConfigDict(extra="forbid")
    skills: list[SkillTemplateSpec] = []


class FlowTemplateSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    spec: dict[str, Any] = {}


def parse_usage_limits(value: Any) -> list[UsageLimit]:
    """A guardrail's `limits = [{ tools = [...], max = 50, per = "day" }]`,
    parsed into the shape the stored policy uses (`authz.pdp.UsageLimit`)."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("limits is a list of { tools, max, per }")
    return [lim if isinstance(lim, UsageLimit) else UsageLimit.from_json(lim) for lim in value]


def check_limits_within_only(key: str, limits: list[UsageLimit], only: Any) -> None:
    """A limit may only count tools the guardrail puts within reach: counting a
    tool `only` withholds promises a budget for something never callable."""
    if not only:
        return
    for limit in limits:
        outside = sorted(set(limit.tools) - set(only))
        if outside:
            raise ValueError(
                f"guardrail '{key}' limits tool(s) its `only` does not reach: {', '.join(outside)}"
            )


class GuardrailPreset(BaseModel):
    """A named permission set a tool-pack plugin ships for one connection.

    Data only -- applying one just writes an ordinary policy into the
    department frame. `authz/pdp.py` never sees this model.
    """

    model_config = ConfigDict(extra="forbid")
    key: str
    label: str
    summary: str
    recommended: bool = False
    read: bool = False
    modify: bool = False
    #: Rights ("modify") and/or tool keys of this connection that always need
    #: a person: a right gates every tool granting it, a tool key just that
    #: tool. Tool keys are checked against the connection's scopes.
    approval_actions: list[str] = []
    approval_eur: int | None = None
    #: The ONLY tool names this preset puts within reach; empty means all of the
    #: connection's tools. Maps onto `ToolPolicy.only`, which already enforces a
    #: surface as well as a set of rights.
    #:
    #: Needed because rights are coarser than consequences. Odoo classifies
    #: `delete_record` as a `send`, and a deletion carries no monetary value --
    #: so a preset offering "autonomous, approval above EUR 1000" would let
    #: deletions through unattended, since an unreadable value counts as zero
    #: and never meets the threshold. Naming the reachable tools is how a
    #: connection-level preset can say "work freely, but not that" without
    #: needing per-tool policies.
    only: list[str] = []
    #: Usage limits ("at most 50 mails a day", `authz.pdp.UsageLimit`), written
    #: into the stored policy with the rest of the preset and counted by core.
    limits: list[UsageLimit] = []

    @field_validator("limits", mode="before")
    @classmethod
    def _parse_limits(cls, v: Any) -> list[UsageLimit]:
        return parse_usage_limits(v)

    @model_validator(mode="after")
    def _limits_count_reachable_tools(self) -> GuardrailPreset:
        check_limits_within_only(self.key, self.limits, self.only)
        return self

    @field_validator("approval_eur", mode="before")
    @classmethod
    def _empty_string_means_no_threshold(cls, v: Any) -> Any:
        # TOML has no null; manifests use "" for "no threshold".
        if v == "":
            return None
        return v

    @field_validator("approval_actions")
    @classmethod
    def _actions_are_not_blank(cls, v: list[str]) -> list[str]:
        # A right ("modify") or a tool key ("wordpress_publish_post"). Which
        # tool keys are real only the connection knows, so
        # `ToolPackConnection._validate_guardrail_presets` checks those.
        if any(not isinstance(a, str) or not a.strip() for a in v):
            raise ValueError("guardrail preset approval_actions may not contain a blank entry")
        return v


def parse_guardrail_preset(data: dict[str, Any]) -> GuardrailPreset:
    """Parse one `guardrails/<key>.toml` file's content (with `kind` and
    `connection` already stripped by the caller) into a `GuardrailPreset`.
    Raises `ManifestError` on any validation failure."""
    try:
        return GuardrailPreset.model_validate(data)
    except ValidationError as exc:
        raise ManifestError(str(exc)) from exc


class SelbststaendigSuggestion(BaseModel):
    """Rules a connection proposes when a person gives an agent that has it
    the "Selbstständig" basic setting ("Was darf er?"): one rule per tool
    in `tools`, scoped to that tool, with `state`. The hire wizard and the
    agent page add them as visible rules the person accepts or deletes,
    and the Copilot adds them to a proposal that sets Selbstständig
    (`copilot.guardrail_rules.selbststaendig_rules`). Ordinary rules:
    nothing enforces them beyond what the person keeps. `reason_en` /
    `reason_de` say why, in the rule's words."""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=40, pattern=r"^[a-z0-9_]+$")
    state: Literal["never", "approval"] = "never"
    tools: list[str] = Field(min_length=1)
    reason_en: str = Field(min_length=1, max_length=200)
    reason_de: str = Field(min_length=1, max_length=200)


class GuardrailAttribute(BaseModel):
    """One named, typed value a tool-pack plugin declares as technically
    extractable from a call to one of its tools -- the generalisation of
    `value_spec` (which only ever extracted one anonymous number) into a
    named catalog a "with limits" Condition (`authz/pdp.py`) can reference.

    The PDP knows nothing about order values, domains or environments; it
    only evaluates `Condition.attribute` against whatever `attributes` dict
    it is handed. This model is how a plugin says which attribute *names*
    exist for a given tool and how to pull each one out of a real call's
    arguments -- the UI's Conditions editor may only ever offer attributes
    declared here for the tool being edited.
    """

    model_config = ConfigDict(extra="forbid")
    key: str
    label: str
    datatype: Literal["number", "string", "boolean", "enum"] = "number"
    #: Only meaningful when datatype == "enum": the values a user may compare
    #: against, e.g. ["staging", "production"].
    enum_values: list[str] = []
    #: Tool names this attribute applies to. Empty means every tool on the
    #: connection may expose it (extraction simply yields nothing for a call
    #: whose arguments don't match the spec).
    tools: list[str] = []
    #: Opaque, datatype-dependent extraction spec, interpreted by
    #: `agent/tool_semantics.py:extract_attributes` -- same `direct_fields`/
    #: `line_items` shape `value_spec` already uses for `datatype == "number"`;
    #: a plain `{"field": "..."}` path lookup for string/boolean/enum.
    extract: dict[str, Any] = {}

    @model_validator(mode="after")
    def _enum_needs_values(self) -> GuardrailAttribute:
        if self.datatype == "enum" and not self.enum_values:
            raise ValueError(f"attribute {self.key!r} has datatype='enum' but no enum_values")
        return self


class ToolLabel(BaseModel):
    """How one of this connection's tools reads to an end user.

    `search_records` is what the model calls; "Looked up deals" is what a
    salesperson should see. The pack declares this because core has no idea
    what a deal is -- the same reason guardrail presets and guardrail
    attributes live here rather than in `authz/` or in the frontend.

    Every string is ENGLISH, like every other capa-authored string in this
    file. German (and any other locale) comes from the plugin's own
    `i18n/*.po` catalog, resolved through `oc8.capas.i18n.translations_for`
    exactly as `GuardrailPreset.label` already is -- a `verb_de` field would
    buy German and nothing else, and would be the only place in the codebase
    where a translation lives outside a catalog.

    Placeholders are `{name}`, filled from the CALL: `{model_label}` (the
    `model_labels` entry for whatever the call's `model` argument says) plus
    any top-level argument by its own name (`{id}`, `{subtype}`, ...). A
    placeholder that cannot be filled makes the whole label fall back to the
    right-derived one ("Read from odoo") rather than rendering a literal
    `{count}` on somebody's screen -- see the frontend's `tool-labels.ts`.
    """

    model_config = ConfigDict(extra="forbid")
    #: Past tense, because a timeline row describes something that happened:
    #: "Looked up", "Created", "Replied to".
    verb: str
    #: What the verb acted on, e.g. "{model_label}" or "ticket {id}". Empty
    #: for a tool whose verb says everything ("Listed the available models").
    object: str = ""
    #: Present participle shown while the call is still in flight, e.g.
    #: "Looking up {model_label}". Empty means the timeline shows the verb
    #: form while running too, which reads oddly but is never wrong.
    running: str = ""


RECORD_URL_BUILTIN_PLACEHOLDERS: frozenset[str] = frozenset({"base_url", "model", "id"})
_PLACEHOLDER_KINDS = ("arg:", "item:", "config:")


class RecordUrlTemplate(BaseModel):
    """Where ONE record lives in the system behind this connection (§6 of the
    AI workplace design).

    The only vendor-specific thing in the whole approval-link feature, and it
    lives here for the same reason `guardrail_presets` does: an approval that
    says "wants to create a quotation for EUR 4,200" should link to that
    quotation, and core must not learn a single URL shape to make that happen.

    Core substitutes exactly three names and validates that up front:

    * `{base_url}` -- read out of the CONNECTION's own `config` at
      `base_url_path` (e.g. `["env", "ODOO_URL"]`). Not declared as a literal
      here, because it is per-installation: the same pack points at a
      customer's own host.
    * `{model}` -- `models[entity]`, where `entity` is what `focus_spec`
      already resolves a call's record to (`agent/tool_semantics.py::
      record_identity`). Only listed entities produce a link; anything else
      resolves to None, the same "only listed entities are surfaced" rule
      `focus_spec.labels` already uses.
    * `{id}` -- that record's reference, likewise from `record_identity`.

    Declared at the connection's TOP LEVEL rather than inside `config`
    deliberately: `capas/materialise.py::_refresh_declared_seams` only carries
    the five `DECLARED_SEAMS` config keys onto an already-installed row, and
    only on a re-enable, so a `config` entry would be frozen at whatever
    version created the connection. Read live off the manifest instead, like
    `scopes` and `guardrail_presets`.

    Beyond the three built-in names a pack may declare its own placeholders
    (`placeholders`), each with an ordered list of sources -- `arg:<dot.path>`
    into the call's arguments, `item:<dot.path>` into the record inside the
    result, `config:<dot.path>` into the connection config. A per-entity
    `templates` override covers systems whose kinds live under different
    paths (GitHub issues vs pulls). `native_url_fields` names fields in a
    result record that already hold the system's own link, preferred over the
    template. `related_fields` maps an argument path of a CREATE to the entity
    it references, so an approval for a not-yet-existing record still links
    its context (the customer of a new quotation).
    """

    model_config = ConfigDict(extra="forbid")
    #: e.g. "{base_url}/odoo/{model}/{id}"
    template: str = ""
    #: Path into the connection's own `config` holding the installation's base
    #: URL, e.g. `["env", "ODOO_URL"]`. Same "a path is a list of keys" shape
    #: `value_spec.line_items.path` already uses.
    base_url_path: list[str] = []
    #: focus entity -> the segment that goes in `{model}`. An entity absent
    #: from this map gets no link.
    models: dict[str, str] = {}
    #: Per-entity template overrides for systems with different URL patterns
    templates: dict[str, str] = {}
    #: Custom placeholder names and their source paths
    placeholders: dict[str, list[str]] = {}
    #: Native URL fields in result records that hold the system's own link
    native_url_fields: list[str] = []
    #: Hosts a native URL may point at besides the base URL's own: an exact host
    #: or "*.suffix" (any subdomain of suffix, not suffix itself), or
    #: "host/path-prefix" for a shared host trusted on one path only. A tool result
    #: is untrusted text, so a native URL elsewhere is ignored, never issued.
    native_url_hosts: list[str] = []
    #: Maps argument paths to entity models for CREATE context linking
    related_fields: dict[str, str] = {}

    def templates_for(self, entity: str) -> str:
        """The template for `entity`: its override, else the shared one."""
        return self.templates.get(entity) or self.template

    @model_validator(mode="after")
    def _only_known_placeholders(self) -> RecordUrlTemplate:
        from string import Formatter

        all_templates = [t for t in [self.template, *self.templates.values()] if t]
        if not all_templates and not self.native_url_fields:
            raise ValueError(
                "record_url declares neither a template nor native_url_fields, "
                "so it can never produce a link"
            )
        if self.native_url_fields and not (self.native_url_hosts or self.base_url_path):
            raise ValueError(
                "native_url_fields need native_url_hosts or a base_url_path to bound their hosts"
            )
        for entry in self.native_url_hosts:
            if not entry.strip() or entry.startswith("/"):
                raise ValueError(f"native_url_hosts entry {entry!r} must start with a host")
        known = RECORD_URL_BUILTIN_PLACEHOLDERS | set(self.placeholders)
        for tpl in all_templates:
            fields = {name for _lit, name, _spec, _conv in Formatter().parse(tpl) if name}
            unknown = sorted(fields - known)
            if unknown:
                raise ValueError(
                    f"record_url template has undeclared placeholder(s): {', '.join(unknown)} "
                    "-- declare a source for each under record_url.placeholders"
                )
            if not (tpl.startswith("{base_url}") or tpl.startswith(("https://", "http://"))):
                raise ValueError(
                    "record_url template must start with {base_url} or https:// -- a "
                    "relative link is useless to an approver reading it on a phone"
                )
            if "base_url" in fields and not self.base_url_path:
                raise ValueError(
                    "record_url template references {base_url} but declares no "
                    "base_url_path to read it from"
                )
        for name, sources in self.placeholders.items():
            if not sources or not all(s.startswith(_PLACEHOLDER_KINDS) for s in sources):
                raise ValueError(
                    f"record_url placeholder {name!r} needs sources starting with "
                    "arg:, item: or config:"
                )
        if all_templates and not self.models:
            raise ValueError(
                "record_url declares a template but no models, so it can never produce a link"
            )
        stray = sorted(set(self.templates) - set(self.models))
        if stray:
            raise ValueError(f"record_url templates name unlisted models: {', '.join(stray)}")
        stray = sorted(set(self.related_fields.values()) - set(self.models))
        if stray:
            raise ValueError(f"record_url related_fields name unlisted models: {', '.join(stray)}")
        return self


class ConversationToolSpec(BaseModel):
    """A tool that sends a message into a conversation
    (`[connections.config] conversation_tools`): the names of its arguments
    holding the conversation's key (the recipient) and the text logged for
    it. A call of it that ran is logged as an outgoing message
    (`conversations.outbound`)."""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1)
    text: str = Field(min_length=1)


#: The connection config keys the next two classes describe
#: (`agent.bulk_calls` reads them).
BULK_TOOLS: Final = "bulk_tools"
LINKED_DELETES: Final = "linked_deletes"


class BulkTool(BaseModel):
    """`bulk_tools.<tool>`: the single tool it stands for, and how one of its
    records becomes that tool's arguments. `items` is the argument holding
    the list. An item is either one argument of the single tool (`item_as`)
    or an object whose keys are (`item_fields`: item key -> argument).
    `ids`, where the tool takes it, is the other form: a list of ids, each
    of them `id_as` beside the call's remaining arguments."""

    model_config = ConfigDict(extra="forbid")
    single: str = Field(min_length=1)
    items: str = Field(min_length=1)
    item_as: str = ""
    item_fields: dict[str, str] = {}
    ids: str = ""
    id_as: str = ""

    @model_validator(mode="after")
    def _says_how_to_read_a_record(self) -> BulkTool:
        if bool(self.item_as) == bool(self.item_fields):
            raise ValueError("a bulk tool needs either item_as or item_fields")
        if bool(self.ids) != bool(self.id_as):
            raise ValueError("a bulk tool's ids and id_as go together")
        return self


class LinkedDeletes(BaseModel):
    """`linked_deletes`: how values delete linked records, and the tool whose
    rules that meets.

    `arguments` names the argument holding the values, per tool. A linked
    list is changed by commands, `[code, id, extra]`: the codes in `delete`
    delete, the ones in `unlink` take a record out of the list (which deletes
    it where it cannot exist alone), the ones in `nested` carry values of
    their own as their third part, and the ones in `plain` do neither. Any
    other code counts as a delete, and so does a plain list of ids, which
    replaces the list. `names_one`: the codes that delete exactly the record
    they name, so that a person can be told how many a call deletes.

    Nothing in a call says what kind a field is. `list_fields` are the name
    patterns of fields that hold linked records, where an empty value empties
    the list, per entity (`*`: every one). Values nested in a command belong
    to an entity the call does not name: every pattern counts there.
    `link_only` are the fields, per entity and as dotted paths from it, whose
    records are only linked: taking one out deletes nothing."""

    model_config = ConfigDict(extra="forbid")
    tool: str = Field(min_length=1)
    arguments: dict[str, str] = Field(min_length=1)
    delete: list[int]
    unlink: list[int]
    nested: list[int]
    plain: list[int]
    names_one: list[int] = []
    list_fields: dict[str, list[str]] = {}
    link_only: dict[str, list[str]] = {}


def _omit_defaults(model: BaseModel, dumped: dict[str, Any], names: tuple[str, ...]) -> None:
    """Take the attributes `names` out of `dumped` where `model` has their
    default. A manifest is stored and hashed as it dumps, and models here
    refuse unknown keys: a release that does not know an attribute could read
    no stored manifest at all once every dump carried it. For attributes added
    after 0.84.0, whose stored manifests had to stay as they were."""
    fields = type(model).model_fields
    for name in names:
        if getattr(model, name) == fields[name].get_default(call_default_factory=True):
            dumped.pop(name, None)


class ToolPackConnection(BaseModel):
    """An MCP server a tool pack describes. It is materialised DISCONNECTED --
    a manifest may describe a server, but only an operator may declare it
    reachable."""

    model_config = ConfigDict(extra="forbid")
    key: str = "default"
    name: str
    server_url: str
    transport: str = "stdio"
    # Either a flat list, or the classification dict {"read":[...], "write":[...],
    # "send":[...]} the runtime uses to map each tool to a right. A plugin that
    # needs value-gated approval on writes supplies the dict form.
    scopes: list[str] | dict[str, Any] = []
    config: dict[str, Any] = {}
    # The credential_type (from this Capa's own credential_types/*.toml, per
    # the Unified Credentials Framework) a login for this connection must be.
    # Empty for a connection that predates this design (OAuth/department-
    # scoped tool packs) -- those are untouched and never set this.
    credential_type: str = ""
    # env var name -> the credential_type's own field key, mirroring
    # PluginSetupSpec.mcp.secret_env_fields' existing convention exactly.
    credential_env_fields: dict[str, str] = {}
    #: Login field key -> the values only this connection's own launch (the
    #: `command` and `args` in `config`) understands. A row that starts
    #: anything else -- what an earlier version shipped, or a launch set by
    #: hand -- is refused with such a login until the capa is updated, instead
    #: of running a server that ignores the value (connections/own_launch.py).
    credential_launch_values: dict[str, list[str]] = {}
    #: How many calls one session of this connection's server may run at
    #: once. MCP matches answers to requests by id and the SDK's server runs
    #: each request in a task of its own, so a server that shares no unsafe
    #: client or state between calls may take several. 1 (the default) keeps
    #: one call per session; declare more only for a server checked for it.
    #: Holds for the launch in `config`: a stdio connection with another
    #: command or arguments gets 1.
    concurrent_calls: int = Field(default=1, ge=1, le=16)
    #: Named permission sets this connection's plugin author recommends.
    #: Offered as a choice by the picker; free configuration stays available.
    guardrail_presets: list[GuardrailPreset] = []
    #: Named, typed attributes this connection's tools expose for "with
    #: limits" Conditions (see `GuardrailAttribute`). Empty for a connection
    #: that predates the generic condition model or has nothing to gate on.
    guardrail_attributes: list[GuardrailAttribute] = []
    #: Rules proposed when a person picks "Selbstständig" for an agent with
    #: this connection (see `SelbststaendigSuggestion`).
    selbststaendig_suggestions: list[SelbststaendigSuggestion] = []
    #: Where one of this connection's records lives, for the deep link on an
    #: approval (§6). None for a pack that has no answer -- which degrades to
    #: exactly today's behaviour: no link, no error.
    record_url: RecordUrlTemplate | None = None
    #: How this connection's tools read to an end user, keyed by tool name
    #: (see `ToolLabel`). Empty for a pack that has not written any, which is
    #: every pack but odoo_mcp today -- the consumer then falls back to the
    #: tool's own right ("Read from <connection>"), never to the raw name.
    tool_labels: dict[str, ToolLabel] = {}
    #: English plural nouns for the entity values this connection's calls
    #: carry, keyed by the raw value (e.g. "crm.lead" -> "deals"). Referenced
    #: from a `ToolLabel` as `{model_label}`. A value absent here has no
    #: label, and a label needing one falls back rather than printing the raw
    #: vendor identifier at a user.
    model_labels: dict[str, str] = {}
    #: Which data area (`oc8.data_rights.areas.Area`) the records of an entity
    #: belong to, keyed by the value `focus_spec` resolves for a call. Empty:
    #: the whole system is the one area "all". Otherwise an entity not listed
    #: here cannot be placed, and a call on it is blocked.
    data_areas: dict[str, Area] = {}
    #: Tools that return no records, so they touch no area.
    metadata_tools: list[str] = []
    #: Tools whose arguments never say what they reach (a file says nothing of
    #: the area it belongs to): no call of one can be placed.
    unplaceable_tools: list[str] = []
    #: Per mapped entity, the fields a right on its area covers ("id" always
    #: is). A call naming any other field cannot be placed.
    data_fields: dict[str, list[str]] = {}
    #: Arguments that name fields (filters, field lists, sorting, grouping,
    #: aggregates), and arguments that are objects of written values. Only
    #: these are checked against `data_fields`, so a mapping pack must list
    #: every such argument.
    path_arguments: list[str] = []
    value_arguments: list[str] = []
    #: Read tools that must name their fields, by the argument that does (a
    #: member of `path_arguments`): without it the server picks them itself.
    field_list_arguments: dict[str, str] = {}
    #: Per mapped entity, the listed fields that point to another record. A
    #: filter compares them with ids only, and they cannot be sorted by.
    relation_fields: dict[str, list[str]] = {}
    #: Of those, the ones to many records. Read, never written: any value,
    #: `false` included, changes or removes the related records.
    to_many_fields: dict[str, list[str]] = {}
    #: Per mapped entity, listed fields that hold another area's data (contact
    #: details copied onto a record): naming one needs that area too.
    field_areas: dict[str, dict[str, Area]] = {}
    #: Members of `path_arguments` that are filters. Only they take conditions
    #: and filter operators.
    filter_arguments: list[str] = []
    #: Members of `path_arguments` that order the result.
    sort_arguments: list[str] = []
    #: Per tool, arguments that make a call unplaceable unless empty.
    refused_arguments: dict[str, list[str]] = {}
    #: Arguments that name no field and reach no other record. With
    #: `data_areas`, an argument in none of these lists cannot be placed.
    plain_arguments: list[str] = []
    #: How this connection's records translate to the map (`oc8.world`). None:
    #: they do not come into it.
    world: WorldDecl | None = None

    @property
    def served_tools(self) -> set[str]:
        """The tool names `scopes` lists, classified or flat."""
        if not isinstance(self.scopes, dict):
            return set(self.scopes)
        return {
            name
            for names in self.scopes.values()
            if isinstance(names, list)
            for name in names
            if isinstance(name, str)
        }

    @model_serializer(mode="wrap")
    def _dump_as_before(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        out: dict[str, Any] = handler(self)
        _omit_defaults(
            self,
            out,
            (
                "credential_launch_values",
                "data_areas",
                "metadata_tools",
                "unplaceable_tools",
                "data_fields",
                "path_arguments",
                "value_arguments",
                "field_list_arguments",
                "relation_fields",
                "to_many_fields",
                "field_areas",
                "filter_arguments",
                "sort_arguments",
                "refused_arguments",
                "plain_arguments",
                "world",
            ),
        )
        return out

    @property
    def conversation_tools(self) -> dict[str, ConversationToolSpec]:
        """The tools of this connection that send into a conversation
        (`config.conversation_tools`), checked at parse."""
        raw = self.config.get("conversation_tools")
        if not isinstance(raw, Mapping):
            return {}
        return {str(tool): ConversationToolSpec.model_validate(spec) for tool, spec in raw.items()}

    @model_validator(mode="after")
    def _data_mapping_is_complete(self) -> ToolPackConnection:
        """Every mapped entity lists its fields, and no typo leaves a read
        unchecked."""
        unlisted = sorted(e for e in self.data_areas if not self.data_fields.get(e))
        if unlisted:
            raise ValueError(f"connection '{self.key}' lists no data_fields for: {unlisted}")
        unmapped = sorted(set(self.data_fields) - set(self.data_areas))
        if unmapped:
            raise ValueError(f"connection '{self.key}' data_fields without data_areas: {unmapped}")
        bad = sorted(
            name
            for names in self.data_fields.values()
            for name in names
            if not name.isidentifier() or name.startswith("__")
        )
        if bad:
            raise ValueError(f"connection '{self.key}' data_fields are not field names: {bad}")
        for label, fields, within in (
            ("relation_fields", self.relation_fields, self.data_fields),
            ("to_many_fields", self.to_many_fields, self.relation_fields),
            ("field_areas", self.field_areas, self.data_fields),
        ):
            unknown = sorted(
                f"{entity}.{name}"
                for entity, names in fields.items()
                for name in names
                if name not in within.get(entity, ())
            )
            if unknown:
                raise ValueError(f"connection '{self.key}' {label} of unlisted fields: {unknown}")
        if set(self.sort_arguments + self.filter_arguments) - set(self.path_arguments):
            raise ValueError(
                f"connection '{self.key}' sort and filter arguments must be path_arguments"
            )
        if self.unplaceable_tools and not self.data_areas:
            raise ValueError(
                f"connection '{self.key}' unplaceable_tools without data_areas: the whole "
                f"system is one area then, and they would not be held back"
            )
        by_name = {*self.metadata_tools, *self.unplaceable_tools}
        if unknown := sorted(by_name - self.served_tools):
            raise ValueError(
                f"connection '{self.key}' metadata_tools or unplaceable_tools it does not "
                f"serve: {unknown}"
            )
        if both := sorted(set(self.metadata_tools) & set(self.unplaceable_tools)):
            raise ValueError(
                f"connection '{self.key}' metadata_tools that are unplaceable_tools: {both}"
            )
        if unserved := sorted(set(self.refused_arguments) - self.served_tools):
            raise ValueError(
                f"connection '{self.key}' refused_arguments for tools it does not serve: {unserved}"
            )
        for tool, argument in self.field_list_arguments.items():
            if tool not in self.served_tools or argument not in self.path_arguments:
                raise ValueError(
                    f"connection '{self.key}' field_list_arguments '{tool}' = '{argument}' needs "
                    "a tool it serves and one of its path_arguments"
                )
        return self

    @model_validator(mode="after")
    def _calls_that_stand_for_others(self) -> ToolPackConnection:
        """`bulk_tools` and `linked_deletes` (`agent.bulk_calls`) are read in
        full and name only tools this connection serves: a typo would
        otherwise leave a bulk call unreadable, or a delete unnoticed."""
        served = self.served_tools
        outward = self.config.get("outward_tools") or []
        named: set[str] = set()
        bulk = self.config.get(BULK_TOOLS, {})
        if not isinstance(bulk, Mapping):
            raise ValueError(f"connection '{self.key}' {BULK_TOOLS} must be a table of tools")
        for tool, raw in bulk.items():
            single = BulkTool.model_validate(raw).single
            named |= {str(tool), single}
            if single in bulk:
                raise ValueError(
                    f"connection '{self.key}' {BULK_TOOLS} entry '{tool}' stands for "
                    f"'{single}', which is a bulk tool itself"
                )
            if single in outward and tool not in outward:
                raise ValueError(
                    f"connection '{self.key}' {BULK_TOOLS} entry '{tool}' must be one of "
                    f"outward_tools, as '{single}' is"
                )
        if LINKED_DELETES in self.config:
            deletes = LinkedDeletes.model_validate(self.config[LINKED_DELETES])
            named |= {deletes.tool, *deletes.arguments}
        unknown = sorted(named - served)
        if unknown:
            raise ValueError(
                f"connection '{self.key}' declares {BULK_TOOLS} or {LINKED_DELETES} for "
                f"tool(s) it does not serve: {', '.join(unknown)}"
            )
        return self

    @model_validator(mode="after")
    def _launch_values_can_be_checked(self) -> ToolPackConnection:
        """A field nobody maps, or a connection without a launch, would turn
        the refusal off without a word."""
        if not self.credential_launch_values:
            return self
        unknown = sorted(
            set(self.credential_launch_values) - set(self.credential_env_fields.values())
        )
        if unknown:
            raise ValueError(
                f"connection '{self.key}' credential_launch_values names field(s) that "
                f"credential_env_fields does not map: {', '.join(unknown)}"
            )
        if not all(values and all(values) for values in self.credential_launch_values.values()):
            raise ValueError(
                f"connection '{self.key}' credential_launch_values needs at least one "
                "value, none of them empty, for each field"
            )
        if (
            self.transport != "stdio"
            or not isinstance(self.config.get("command"), str)
            or not isinstance(self.config.get("args"), list)
        ):
            raise ValueError(
                f"connection '{self.key}' credential_launch_values needs a stdio connection "
                "with command and args in config"
            )
        return self

    @model_validator(mode="after")
    def _conversation_tools_are_served(self) -> ToolPackConnection:
        """Every `conversation_tools` entry names a tool this connection
        serves (its scopes) and both argument names: a typo would otherwise
        silently log nothing."""
        raw = self.config.get("conversation_tools")
        if raw is None:
            return self
        if not isinstance(raw, Mapping):
            raise ValueError(f"connection '{self.key}' conversation_tools must be a table of tools")
        unknown = sorted(str(tool) for tool in raw if tool not in self.served_tools)
        if unknown:
            raise ValueError(
                f"connection '{self.key}' declares conversation_tools for tool(s) it does "
                f"not serve: {', '.join(unknown)}"
            )
        for tool, spec in raw.items():
            try:
                ConversationToolSpec.model_validate(spec)
            except ValidationError as exc:
                raise ValueError(
                    f"connection '{self.key}' conversation_tools entry '{tool}' needs the "
                    f"argument names 'key' and 'text': {exc.errors()[0]['msg']}"
                ) from None
        return self

    @model_validator(mode="after")
    def _http_api_classification(self) -> ToolPackConnection:
        """An HTTP API's read/modify classification, held at install (and at
        every later parse) to the rules `PATCH /mcp/connections/{id}/http-tools`
        enforces -- normalised fail-closed rather than refused, so a stored
        manifest always still parses: a tool in both lists is `modify`, and a
        name that is no declared tool is dropped (it classifies nothing; an
        unlisted tool is `modify` anyway)."""
        if self.transport != "manual_http" or not isinstance(self.scopes, dict):
            return self
        tools = self.config.get("http_tools")
        known = (
            {t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)}
            if isinstance(tools, list)
            else None
        )

        def names(key: str) -> list[str]:
            value = self.scopes.get(key)
            listed = value if isinstance(value, list) else []
            out: list[str] = []
            for name in listed:
                if isinstance(name, str) and name not in out and (known is None or name in known):
                    out.append(name)
            return out

        modify = names("modify")
        read = [name for name in names("read") if name not in modify]
        if "read" in self.scopes or read:
            self.scopes["read"] = read
        if "modify" in self.scopes or modify:
            self.scopes["modify"] = modify
        return self

    def _check_preset_approval_actions(self) -> None:
        """Each preset `approval_actions` entry is a right (approval for every
        tool granting it) or a tool key this connection serves (approval for
        that one tool, `guardrails.legacy._connection_rules`). Anything else
        would silently gate nothing."""
        from oc8.authz.pdp import RIGHTS

        served: set[str] = set()
        if isinstance(self.scopes, dict):
            for right in ("read", "modify"):
                names = self.scopes.get(right)
                if isinstance(names, list):
                    served.update(n for n in names if isinstance(n, str))
        for preset in self.guardrail_presets:
            unknown = [a for a in preset.approval_actions if a not in RIGHTS and a not in served]
            if unknown:
                raise ValueError(
                    f"guardrail preset '{preset.key}' on connection '{self.key}' "
                    f"approval_actions names unknown action(s): {unknown} -- each entry must "
                    f"be a right ({', '.join(RIGHTS)}) or a tool in this connection's "
                    "scopes.read or scopes.modify"
                )

    @model_validator(mode="after")
    def _validate_guardrail_presets(self) -> ToolPackConnection:
        keys = [p.key for p in self.guardrail_presets]
        seen: set[str] = set()
        dupes: set[str] = set()
        for k in keys:
            if k in seen:
                dupes.add(k)
            seen.add(k)
        if dupes:
            names = ", ".join(sorted(dupes))
            msg = f"connection '{self.key}' has duplicate guardrail preset key(s): {names}"
            raise ValueError(msg)
        attr_keys = [a.key for a in self.guardrail_attributes]
        attr_dupes = {k for k in attr_keys if attr_keys.count(k) > 1}
        if attr_dupes:
            names = ", ".join(sorted(attr_dupes))
            msg = f"connection '{self.key}' has duplicate guardrail attribute key(s): {names}"
            raise ValueError(msg)
        recommended = [p.key for p in self.guardrail_presets if p.recommended]
        if len(recommended) > 1:
            raise ValueError(
                f"connection '{self.key}' has more than one recommended guardrail preset: "
                f"{', '.join(recommended)}"
            )
        self._check_preset_approval_actions()
        has_value_spec = "value_spec" in self.config
        if not has_value_spec:
            for preset in self.guardrail_presets:
                if preset.approval_eur is not None:
                    logger.warning(
                        "guardrail preset '%s' on connection '%s' sets approval_eur but the "
                        "connection has no value_spec; dropping the threshold",
                        preset.key,
                        self.key,
                    )
                    preset.approval_eur = None
        # A label keyed by a tool this connection does not have is a typo that
        # would otherwise show up as "the label just doesn't appear", which is
        # indistinguishable from "the pack ships no labels". The design spec
        # itself demonstrated the failure mode -- its example named
        # `search_read`, which is not one of this pack's nine tools.
        # Same for a limit: counting a tool the connection does not have would
        # silently count nothing.
        if isinstance(self.scopes, dict):
            known_tools = {
                name for names in self.scopes.values() if isinstance(names, list) for name in names
            }
            for preset in self.guardrail_presets:
                for limit in preset.limits:
                    unknown_tools = sorted(set(limit.tools) - known_tools)
                    if unknown_tools:
                        raise ValueError(
                            f"guardrail preset '{preset.key}' on connection '{self.key}' "
                            f"limits unknown tool(s): {', '.join(unknown_tools)}"
                        )
        suggestion_keys = [s.key for s in self.selbststaendig_suggestions]
        if len(suggestion_keys) != len(set(suggestion_keys)):
            raise ValueError(f"connection '{self.key}' has duplicate selbststaendig_suggestions")
        if self.selbststaendig_suggestions and isinstance(self.scopes, dict):
            known = {
                name for names in self.scopes.values() if isinstance(names, list) for name in names
            }
            for suggestion in self.selbststaendig_suggestions:
                unknown = sorted(set(suggestion.tools) - known)
                if unknown:
                    raise ValueError(
                        f"selbststaendig suggestion '{suggestion.key}' on connection "
                        f"'{self.key}' names unknown tool(s): {', '.join(unknown)}"
                    )
        if self.tool_labels and isinstance(self.scopes, dict):
            known = {name for names in self.scopes.values() for name in names}
            unknown = sorted(set(self.tool_labels) - known)
            if unknown:
                raise ValueError(
                    f"connection '{self.key}' declares tool_labels for unknown tool(s): "
                    f"{', '.join(unknown)}"
                )
        return self

    # Last: it relies on what the validators above have checked.
    @model_validator(mode="after")
    def _world_stays_within_the_data_rights(self) -> ToolPackConnection:
        if self.world is not None:
            self.world.check(self)
        return self


class ToolPackSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    connections: list[ToolPackConnection] = []


class ShownWhen(BaseModel):
    """A field's visibility condition: shown only while a select field of the
    same form has one of the listed values."""

    model_config = ConfigDict(extra="forbid")
    # Key of a select field declared earlier in the same form.
    field: str
    # The field is shown when that field's value is one of these.
    any_of: list[str] = Field(min_length=1)


class FieldChoice(BaseModel):
    """A level of an `access_list` field: the value stored, the text shown."""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1)
    label: str


class AccessEntry(BaseModel):
    """An entry of an `access_list` field a person gives a level to."""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=MAX_ENTRY_LENGTH)
    label: str
    help: str = ""


class SetupFieldSpec(BaseModel):
    """One input rendered by the generic plugin setup surface."""

    model_config = ConfigDict(extra="forbid")
    key: str
    label: str
    kind: Literal[
        "text", "url", "password", "department", "credential", "select", "access_list"
    ] = "text"
    required: bool = True
    default: str = ""
    placeholder: str = ""
    help: str = ""
    # A `url` field whose service answers at its root: only scheme, host and
    # port are kept, so an address copied from the browser bar (with a page
    # path and query behind it) still reaches the service.
    origin_only: bool = False
    # Where a `password`-kind value is stored. Empty means the default
    # `plugin:{manifest.name}:{key}` convention (what an MCP tool pack uses);
    # a plugin whose OWN code already reads a fixed name -- an approval
    # channel's `[plugin.config].secret_ref`, resolved by channels/registry.py
    # -- names it here instead, so the wizard writes to where the plugin reads.
    secret_ref: str = ""
    # Only meaningful when kind == "credential": names the credential_type
    # this field must resolve to (e.g. "s3_api", "telegram_bot"). Renders as
    # <CredentialPicker credentialType={...}> instead of a raw input --
    # configure_plugin then treats the submitted value as a credential id,
    # not a plaintext value (unified credentials framework design, §7).
    credential_type: str = ""
    # Only meaningful when kind == "select": the fixed choices rendered as a
    # <select>, in order. The submitted value is one of these verbatim;
    # `option_labels` may give an option a text to show instead.
    options: list[str] = []
    option_labels: dict[str, str] = {}
    # Only for kind == "access_list" (credential types only): the entries a
    # person may give one of the `levels` each. The value is stored as
    # `oc8.credentials.access_list` reads it. Never required: an empty list is
    # an answer, it allows nothing.
    levels: list[FieldChoice] = []
    entries: list[AccessEntry] = []
    # What a form for a NEW login starts with. Never applied by the server and
    # never by an edit: `default` stays the meaning of a missing value, so a
    # select with both is complete without a stored value.
    preselect: str = ""
    # False for a field that does not say which account the login reaches: a
    # changed value neither asks for the stored secret again nor makes what
    # listens on the login start afresh.
    names_account: bool = True
    # Hide this field unless a select field declared before it has one of the
    # listed values. A hidden field counts as not required, is not handed to a
    # validator and is not guarded; a value stored for it is kept.
    shown_when: ShownWhen | None = None

    @model_serializer(mode="wrap")
    def _dump_as_before(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        out: dict[str, Any] = handler(self)
        _omit_defaults(
            self, out, ("option_labels", "levels", "entries", "preselect", "names_account")
        )
        return out

    @model_validator(mode="after")
    def _credential_kind_needs_a_type(self) -> SetupFieldSpec:
        if self.kind == "credential" and not self.credential_type:
            raise ValueError(
                f"field {self.key!r} has kind='credential' but no credential_type -- "
                "name which credential_types entry it must resolve to"
            )
        if self.kind != "credential" and self.credential_type:
            raise ValueError(
                f"field {self.key!r} sets credential_type but kind is {self.kind!r}, "
                "not 'credential' -- credential_type is only read for kind='credential'"
            )
        return self

    @model_validator(mode="after")
    def _select_kind_needs_options(self) -> SetupFieldSpec:
        if self.kind == "select" and not self.options:
            raise ValueError(
                f"field {self.key!r} has kind='select' but no options -- "
                "name the choices it must render"
            )
        if self.kind != "select" and self.options:
            raise ValueError(
                f"field {self.key!r} sets options but kind is {self.kind!r}, "
                "not 'select' -- options is only read for kind='select'"
            )
        if self.kind == "select" and self.default and self.default not in self.options:
            raise ValueError(
                f"field {self.key!r} defaults to {self.default!r}, which is not one of "
                f"its own options {self.options!r}"
            )
        if self.kind == "select" and self.preselect and self.preselect not in self.options:
            raise ValueError(
                f"field {self.key!r} preselects {self.preselect!r}, which is not one of "
                f"its own options {self.options!r}"
            )
        unknown = sorted(set(self.option_labels) - set(self.options))
        if unknown:
            raise ValueError(f"field {self.key!r} has option_labels for no option: {unknown}")
        return self

    @model_validator(mode="after")
    def _access_list_has_entries_and_levels(self) -> SetupFieldSpec:
        if self.kind != "access_list":
            if self.levels or self.entries:
                raise ValueError(
                    f"field {self.key!r} sets levels or entries but kind is {self.kind!r}, "
                    "not 'access_list'"
                )
            return self
        for name, keys in (
            ("levels", [level.key for level in self.levels]),
            ("entries", [entry.key for entry in self.entries]),
        ):
            if not keys:
                raise ValueError(f"field {self.key!r} has kind='access_list' but no {name}")
            if len(set(keys)) != len(keys):
                raise ValueError(f"field {self.key!r} names a key twice in {name}")
        if self.default:
            raise ValueError(
                f"field {self.key!r}: an access_list takes no default, a missing list "
                "allows nothing -- use preselect for what a new login starts with"
            )
        if self.required and "required" in self.model_fields_set:
            raise ValueError(
                f"field {self.key!r}: an access_list cannot be required, an empty list "
                "is a complete answer"
            )
        self.required = False
        parse_access_list(self, self.preselect)
        return self

    @model_validator(mode="after")
    def _secrets_and_addresses_name_the_account(self) -> SetupFieldSpec:
        # Otherwise a stored secret could be sent to a new address without
        # being typed again. Known as an address: a `url` field, and a field
        # keyed `host` or `..._host`. Any other key is the author's to judge.
        if not self.names_account and (
            self.kind in ("password", "url") or self.key == "host" or self.key.endswith("_host")
        ):
            raise ValueError(
                f"field {self.key!r} sets names_account = false, which a password or an "
                "address may not"
            )
        return self


def field_shown(
    field: SetupFieldSpec, values: Mapping[str, str], fields: Sequence[SetupFieldSpec]
) -> bool:
    """Whether `field` is shown for `values`. The controlling field's value is
    the one given, else its default."""
    cond = field.shown_when
    if cond is None:
        return True
    controller = next((f for f in fields if f.key == cond.field), None)
    value = (values.get(cond.field) or "").strip() or (controller.default if controller else "")
    return value in cond.any_of


def _check_shown_when(fields: Sequence[SetupFieldSpec]) -> None:
    """Each `shown_when` must name a select field declared earlier."""
    earlier: dict[str, SetupFieldSpec] = {}
    for field in fields:
        cond = field.shown_when
        if cond is not None:
            controller = earlier.get(cond.field)
            if controller is None:
                raise ValueError(
                    f"field {field.key!r} has shown_when on {cond.field!r}, which is not "
                    "a field declared earlier in the same form -- or is missing"
                )
            if controller.shown_when is not None:
                raise ValueError(
                    f"field {field.key!r} has shown_when on {cond.field!r}, which has a "
                    "shown_when of its own -- a condition cannot depend on a conditional field"
                )
            if controller.kind != "select":
                raise ValueError(
                    f"field {field.key!r} has shown_when on {cond.field!r}, which is not "
                    "a select field"
                )
            if field.names_account and not controller.names_account:
                # Switching the controller alone would bring up another stored
                # address and send the stored secret there unasked.
                raise ValueError(
                    f"field {field.key!r} names the account but has shown_when on "
                    f"{cond.field!r}, which sets names_account = false"
                )
        earlier[field.key] = field


class SetupMcpSpec(BaseModel):
    """Declarative mapping from setup fields into one MCP connection."""

    model_config = ConfigDict(extra="forbid")
    connection_key: str = "default"
    name: str
    # Empty for a remote-MCP or manual-HTTP connection -- `configure_plugin`
    # (api/v1/capas.py) still writes this verbatim into the connection's
    # `config["command"]`, but nothing reads that key for a non-stdio
    # transport (see agent/mcp_client.py's `open_tool_session`).
    command: str = ""
    args: list[str] = []
    scopes: list[str] = []
    env: dict[str, str] = {}
    env_fields: dict[str, str] = {}
    secret_env_fields: dict[str, str] = {}
    department_field: str | None = None


#: What an opt-in scope option's key looks like: in a manifest
#: (`optional_scopes`) and in a connect request (`scope_options`).
SCOPE_OPTION_KEY_PATTERN: Final = r"^[a-z][a-z0-9_]{0,39}$"
_SCOPE_OPTION_KEY = re.compile(SCOPE_OPTION_KEY_PATTERN)
_SCOPE_TOKEN = re.compile(r"^[A-Za-z0-9._:/\-]{1,200}$")


class OAuthScopeOption(BaseModel):
    """Permissions a person may add, when they connect their own account of
    the capa's provider, by switching this option on. Off by default: the
    provider's tool scopes alone are what every connect asks for. The capa's
    declaration is the allow-list; nothing else can be added."""

    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=120)
    help: str = Field(default="", max_length=600)
    #: The label and help in other languages, by language code ("de").
    label_translations: dict[str, str] = {}
    help_translations: dict[str, str] = {}
    scopes: list[str] = Field(min_length=1, max_length=20)

    @field_validator("scopes")
    @classmethod
    def _scopes_are_tokens(cls, v: list[str]) -> list[str]:
        bad = [s for s in v if not _SCOPE_TOKEN.match(s)]
        if bad:
            raise ValueError(f"oauth scope option names an invalid scope: {bad[0]!r}")
        return v


class SetupOAuthProvision(BaseModel):
    """Declares that submitting this plugin's setup form must also provision an
    OAuthConnection, through core's existing provider registry rather than
    vendor logic baked into the setup endpoint.

    `provider` names an entry in `oc8.oauth.provisioning.PROVISIONERS`, which is
    keyed exactly like `oc8.oauth.providers` -- so a manifest can ask for a
    connection core already knows how to mint, and nothing more.

    `connector_type` + `site_ids_field` are the optional second half: when the
    form also collects a comma-separated list of source ids, a DataSource of
    that connector_type is created against the same OAuth connection, so the
    knowledge side of a combined tool-pack/connector plugin does not need a
    second form.
    """

    model_config = ConfigDict(extra="forbid")
    provider: str
    connector_type: str = ""
    site_ids_field: str = ""
    # The DataSource config key `_provision_from_setup` writes the parsed
    # site_ids_field values under. Defaults to "siteIds" (Microsoft 365's own
    # connector config key, unaffected). google_workspace's connector
    # requires "sharedDriveIds" instead -- without this field,
    # `_provision_from_setup` would hardcode "siteIds" regardless of what the
    # connector actually expects, and every Shared-Drive-naming setup
    # submission would 422 with "knowledge source rejected" (the connector's
    # own validate() sees no `sharedDriveIds` key at all).
    source_ids_config_key: str = "siteIds"
    # Optional second id list, independent of site_ids_field -- microsoft365's
    # connector indexes SharePoint sites AND OneDrive drives in one DataSource,
    # under two separate config keys (`siteIds`/`driveIds`), so the form needs
    # two fields rather than one. Always written under the connector's own
    # "driveIds" key -- unlike source_ids_config_key there is no per-connector
    # override, since only microsoft365 declares this field at all. Left empty
    # (the default), `_provision_from_setup` behaves exactly as before this
    # existed: single id list, single config key.
    drive_ids_field: str = ""
    # Domain-wide-delegation-style setup: a comma-separated setup field naming
    # one or more identities this connection should mint a SEPARATE, per-identity
    # delegated token for (agent/mcp_env.py's "oauth-delegated:" convention,
    # resolved fresh per MCP-bridge launch, cached per (connection, subject) --
    # unlike the single self-identity "oauth:" token every plugin can already
    # use). Left empty, this whole mechanism is a no-op -- a plugin with a
    # single, non-delegating identity (Microsoft 365's client_credentials app,
    # for instance) never sets these fields.
    delegated_identities_field: str = ""
    delegated_identities_env: str = ""
    delegated_token_env_prefix: str = ""
    # The OAuth scope string `mint_delegated_token` is called with for every
    # identity this connection delegates to -- manifest-declared, never a
    # Python default baked into `oauth/tokens.py` or `mcp_env.py`, so a future
    # plugin needing delegated identities for a different scope set never has
    # to edit shared core code to get its own scope.
    delegated_scope: str = ""
    # Opt-in permissions for a person's own connect of `provider`, keyed by a
    # short option name (oc8.api.v1.oauth.start_oauth). Empty: every connect
    # asks for the provider's tool scopes only.
    optional_scopes: dict[str, OAuthScopeOption] = {}

    @field_validator("optional_scopes")
    @classmethod
    def _option_keys(cls, v: dict[str, OAuthScopeOption]) -> dict[str, OAuthScopeOption]:
        bad = [k for k in v if not _SCOPE_OPTION_KEY.match(k)]
        if bad:
            raise ValueError(f"invalid oauth scope option key: {bad[0]!r}")
        return v


class SetupValidationSpec(BaseModel):
    """Generic cross-field validation supplied by a plugin manifest.

    Each ``any_of`` alternative lists fields that must all be present. This
    covers common credential alternatives without teaching OC8 about a vendor.
    """

    model_config = ConfigDict(extra="forbid")
    any_of: list[list[str]] = []


class CredentialTypeSpec(BaseModel):
    """A reusable, named credential SHAPE a Capa (or core) declares -- the
    unified credentials framework's equivalent of n8n's `ICredentialType`.

    One of these, assembled from a `credential_types/<name>.toml` file
    (design §2), describes what a `Credential` row of this `credential_type`
    holds: which fields, which of them are secret. `validate_entry_point`
    (same convention as `PluginSetupSpec`'s) proves a submitted credential
    actually works.
    """

    model_config = ConfigDict(extra="forbid")
    name: str
    display_name: str
    fields: list[SetupFieldSpec] = []
    validate_entry_point: str = ""

    @field_validator("fields")
    @classmethod
    def _shown_when_names_a_select(cls, v: list[SetupFieldSpec]) -> list[SetupFieldSpec]:
        _check_shown_when(v)
        return v

    @field_validator("fields")
    @classmethod
    def _no_field_is_itself_a_credential(cls, v: list[SetupFieldSpec]) -> list[SetupFieldSpec]:
        # A credential type's OWN fields describe what IT stores (region,
        # access_key, ...) -- none of them can in turn point at ANOTHER
        # credential_type. That indirection has no defined resolution order
        # and no consumer needs it; reject it at parse time rather than let
        # it silently do nothing at test/resolve time.
        nested = [f.key for f in v if f.kind == "credential"]
        if nested:
            raise ValueError(
                f"credential_types field(s) {nested} have kind='credential' -- "
                "a credential type's own fields may not reference another credential type"
            )
        return v


class PersonalSettingsSpec(BaseModel):
    """A capa's own contributed row for a setting a PERSON manages for
    themselves -- distinct from `setup` above (an admin's one-time,
    tenant-wide configuration) the same way a `credential_type` is distinct
    from a plain setup field: this is the generalizable slot, `setup` is the
    admin-only one.

    `location` names WHERE this gets rendered -- a stable key the location
    itself owns and interprets, not a route core validates. Today exactly one
    location listens: the Profile page's "Approval channels" panel
    (`frontend/src/routes/profile.tsx`), keyed to `"approval_channels"`. A
    capa author is free to name a new location string; it simply renders
    nowhere until something claims it, the same non-failure a `surfaces` entry
    with no matching UI tab already tolerates.

    This proves the pattern with ONE real consumer (telegram_approvals,
    whatsapp_approvals: linking a person's own chat) rather than building a
    generic settings-panel plugin SDK nothing uses yet.
    """

    model_config = ConfigDict(extra="forbid")
    label: str
    location: str = "approval_channels"


class PluginSetupSpec(BaseModel):
    """A data-only setup contract interpreted by OC8's generic renderer.

    `mcp` is optional: a tool_pack plugin sets it up because a value here BECOMES
    an McpConnection. An approval_channel plugin has no connection to create --
    it just needs a credential resolved by channels/registry.py -- so its setup
    ends at "values stored", not "connection materialised". Whether a
    `setup_validate` entry point exists (checked against the SAME manifest, not
    declared here) decides whether "stored" was also proven to work.
    """

    model_config = ConfigDict(extra="forbid")
    title: str
    description: str = ""
    submit_label: str = "Save & test"
    fields: list[SetupFieldSpec] = []

    @field_validator("fields")
    @classmethod
    def _shown_when_names_a_select(cls, v: list[SetupFieldSpec]) -> list[SetupFieldSpec]:
        _check_shown_when(v)
        return v

    @field_validator("fields")
    @classmethod
    def _no_access_list(cls, v: list[SetupFieldSpec]) -> list[SetupFieldSpec]:
        lists = [f.key for f in v if f.kind == "access_list"]
        if lists:
            raise ValueError(
                f"setup field(s) {lists} have kind='access_list' -- only a credential "
                "type's own fields may"
            )
        return v

    validation: SetupValidationSpec = SetupValidationSpec()
    mcp: SetupMcpSpec | None = None
    # Optional, like `mcp` above: only a plugin whose credentials ARE an OAuth
    # app registration (Microsoft 365's client_credentials app) declares this.
    oauth_provision: SetupOAuthProvision | None = None
    # `module:attr`, called with the submitted values once they pass generic
    # validation but before anything is committed. Deliberately NOT one of
    # `entry_points` above: those are all "import me once at enable time and
    # call register(contrib)" -- a different signature and a different moment
    # -- and load_plugin iterates that whole dict, so anything placed there
    # gets called as register(contrib) too, silently and wrongly.
    validate_entry_point: str = ""

    @model_validator(mode="after")
    def _oauth_provision_needs_mcp(self) -> PluginSetupSpec:
        """`oauth_provision` without `mcp` would be silently ignored.

        `configure_plugin` returns early into `_configure_without_connection`
        when `setup.mcp is None`, and the provisioning block sits after that
        return, inside the MCP-connection branch. A connector-only manifest
        declaring `oauth_provision` alone would therefore get HTTP 200, no
        OAuthConnection, no DataSource and no error at all. Rejecting the
        manifest at parse time says so at the moment it is fixable, rather than
        restructuring the endpoint around a combination nothing ships yet.
        """
        if self.oauth_provision is not None and self.mcp is None:
            raise ValueError(
                "[plugin.setup.oauth_provision] requires [plugin.setup.mcp]: "
                "provisioning runs on the MCP-connection path of the setup "
                "endpoint, so declaring it without `mcp` would be ignored"
            )
        return self


#: The longest value a trigger setting (`Trigger.event_config`) may hold.
TRIGGER_CONFIG_VALUE_MAX = 200
#: The setup field kinds a trigger setting's `default_from` may read: plain
#: values, never a secret, a login or a department reference.
PLAIN_SETUP_FIELD_KINDS: frozenset[str] = frozenset({"text", "url", "select"})


#: The longest value in a `list` trigger setting.
TRIGGER_LIST_ITEM_MAX = 100
#: How many values a `list` trigger setting holds unless it says otherwise,
#: and the most it may ask for.
TRIGGER_LIST_DEFAULT_ITEMS = 20
TRIGGER_LIST_MAX_ITEMS = 50
#: The most options a setting may declare, and the most an option source
#: (`options_from`) may offer.
TRIGGER_OPTIONS_MAX = 100
_LIST_SPLIT = re.compile(r"[,;\n]+")


def split_list_setting(value: str) -> list[str]:
    """A list setting written as one string (a manifest `default`, a value a
    template or the Copilot hands over): comma, semicolon or line separated,
    trimmed, without empties or repeats, in order."""
    return list(dict.fromkeys(part.strip() for part in _LIST_SPLIT.split(value) if part.strip()))


class TriggerConfigOption(BaseModel):
    """One choice of a `select` or `list` trigger setting. `label` is shown
    (translated through the capa's catalogs); the value is, when empty."""

    model_config = ConfigDict(extra="forbid")
    value: str = Field(min_length=1, max_length=TRIGGER_CONFIG_VALUE_MAX)
    label: str = Field(default="", max_length=200)


class TriggerConfigField(BaseModel):
    """One setting of a trigger on a polled event, shown in the trigger editor
    and handed to the poller in `event_config`. `kind` says what it holds:

    * `text` -- a string. A missing value is filled from `default`, or, with
      `default_from`, from that key of the setup of the connection its login
      belongs to (e.g. `default_user`).
    * `boolean` -- true or false; `default` is "true" or "false" (false when
      empty).
    * `select` -- one string out of `options`, or, with `options_from`, any
      short text: the editor offers what the connection lists and still takes
      a typed value, since that list can fail or be cut.
    * `list` -- several short strings (at most `max_items`, each at most
      `TRIGGER_LIST_ITEM_MAX` characters); with `options`, only those.
      `default` is written comma separated.

    `options_from` names an option source the capa registers from its
    `event_sources` entry point (`contrib.add_trigger_options`); core calls it
    with the trigger's login while the trigger is edited
    (`oc8.triggers.options`). `oc8.triggers.settings` checks every value
    against this declaration on save and again before every poll. A manifest
    written before kinds existed declares text settings and is unchanged."""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    label: str = Field(min_length=1, max_length=200)
    kind: Literal["text", "boolean", "select", "list"] = "text"
    #: A sentence under the field in the editor.
    help: str = Field(default="", max_length=500)
    #: Saving without a value is refused.
    required: bool = False
    default: str = Field(default="", max_length=TRIGGER_CONFIG_VALUE_MAX)
    default_from: str = Field(default="", max_length=64)
    #: A plain setup field holding a list (comma, newline or space separated):
    #: when the login's setup lists anything there, the setting only takes one
    #: of those values (compared case-insensitively), on save and before
    #: every poll (`oc8.events.sources.refused_setting`).
    allowed_from: str = Field(default="", max_length=64)
    #: The login acts as this setting's value: a login that delegates
    #: (domain-wide delegation) is handed a token for it rather than its own.
    #: Needs `allowed_from`; for such a login an empty list allows nobody.
    acts_as: bool = False
    options: list[TriggerConfigOption] = Field(default_factory=list, max_length=TRIGGER_OPTIONS_MAX)
    options_from: str = Field(default="", pattern=r"^([a-z][a-z0-9_]{0,63})?$")
    max_items: int | None = Field(default=None, ge=1, le=TRIGGER_LIST_MAX_ITEMS)

    @model_validator(mode="after")
    def _fits_its_kind(self) -> TriggerConfigField:
        name = f"trigger setting {self.key!r}"
        choices = self.kind in ("select", "list")
        if (self.options or self.options_from) and not choices:
            raise ValueError(f"{name}: only a select or a list has options")
        if self.kind != "text" and (self.default_from or self.allowed_from or self.acts_as):
            raise ValueError(
                f"{name}: default_from, allowed_from and acts_as are for a text setting"
            )
        values = [option.value for option in self.options]
        if len(values) != len(set(values)):
            raise ValueError(f"{name}: an option is declared twice")
        if self.kind == "boolean" and self.default not in ("", "true", "false"):
            raise ValueError(f'{name}: a boolean\'s default is "true" or "false"')
        if self.kind == "select":
            if not self.options and not self.options_from:
                raise ValueError(f"{name}: a select needs options or options_from")
            if self.options and self.default and self.default not in values:
                raise ValueError(f"{name}: the default is not one of the options")
        if self.kind == "list":
            if self.max_items is None:
                self.max_items = TRIGGER_LIST_DEFAULT_ITEMS
            items = split_list_setting(self.default)
            if len(items) > self.max_items:
                raise ValueError(f"{name}: the default holds more than max_items values")
            if any(len(item) > TRIGGER_LIST_ITEM_MAX for item in items) or any(
                len(value) > TRIGGER_LIST_ITEM_MAX for value in values
            ):
                raise ValueError(
                    f"{name}: a list value is at most {TRIGGER_LIST_ITEM_MAX} characters"
                )
            if self.options and any(item not in values for item in items):
                raise ValueError(f"{name}: the default is not among the options")
        elif self.max_items is not None:
            raise ValueError(f"{name}: max_items is for a list")
        return self


#: The most settings one trigger declares.
MAX_TRIGGER_CONFIG_FIELDS = 16


class ConversationCall(BaseModel):
    """One call that stays within the message an event delivered
    (`MessageConversation.calls`). Every argument the tool takes belongs in one
    of the lists; a call with one that is in none is an ordinary call."""

    model_config = ConfigDict(extra="forbid")
    tool: str = Field(min_length=1)
    #: `reply` answers the message or marks it, and returns nothing of it.
    #: `read` returns the message or something attached to it: the run is noted
    #: as having read the system.
    does: Literal["reply", "read"]
    #: Argument -> the event field it must equal, all of one message.
    match: dict[str, str] = Field(min_length=1)
    #: Arguments that may say anything, being text or a plain value.
    free: list[str] = []
    #: Arguments that must be left out, empty or false: a further recipient, a
    #: file, an id nothing can be compared with.
    absent: list[str] = []

    #: Those the tool takes as a list. Of `match`: one that holds the field's
    #: value alone counts too. Of `free`: one of texts and plain values does.
    lists: list[str] = []

    @model_validator(mode="after")
    def _lists_each_argument_once(self) -> ConversationCall:
        if not set(self.lists) <= {*self.match, *self.free}:
            raise ValueError(
                f"conversation call {self.tool!r}: `lists` names what is neither matched nor free"
            )
        listed = [*self.match, *self.free, *self.absent]
        if len(listed) != len(set(listed)):
            raise ValueError(f"conversation call {self.tool!r} lists an argument twice")
        return self


#: A field of an event's payload, or `list.field` of the objects in a list.
_EVENT_FIELD = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)?")


class MessageConversation(BaseModel):
    """What an agent may do in the conversation of the message that started it
    without anybody releasing the system to people outside: answer the message
    and read it (`oc8.data_rights.conversation`). Narrow on purpose: no other
    recipient, no other message, no search."""

    model_config = ConfigDict(extra="forbid")
    #: The payload fields calls are compared with; core keeps them on the run.
    fields: list[str] = Field(min_length=1)
    #: One tool may be listed more than once, for messages of different shapes.
    calls: list[ConversationCall] = Field(min_length=1)

    @model_validator(mode="after")
    def _calls_name_listed_fields(self) -> MessageConversation:
        for name in self.fields:
            if not _EVENT_FIELD.fullmatch(name):
                raise ValueError(f"conversation field {name!r} is no payload field")
        used = {name for call in self.calls for name in call.match.values()}
        if used != set(self.fields) or len(self.fields) != len(set(self.fields)):
            raise ValueError(
                "conversation fields must be exactly the ones its calls match, each once; "
                f"differing: {sorted(used ^ set(self.fields))}"
            )
        return self


class TriggerDecl(BaseModel):
    """An event a capa declares as a table: how it is shown in the trigger
    editor and whether core polls for it. `polled` events need a poller the
    capa registers through its `event_sources` entry point
    (`oc8.events.sources`); a plain string entry in `triggers` is an event
    pushed to core and keeps its old meaning. `webhook` events are pushed by
    the outside system to `POST /api/v1/events/{capa}/webhook/{tenant_id}`
    instead, through a source the capa registers with
    `contrib.add_webhook_source` (`oc8.events.webhooks`); a trigger on one
    listens on a login exactly like a polled one. `config` declares the
    settings a trigger on it takes; nothing else is accepted in its
    `event_config`."""

    model_config = ConfigDict(extra="forbid")
    type: str = Field(min_length=1)
    label: str = ""
    description: str = ""
    polled: bool = False
    webhook: bool = False
    #: The event delivers a message a person wrote (a mail, a chat message),
    #: so the runs it starts answer to somebody outside, never to nobody
    #: (`oc8.data_rights`). False for a record change or a technical event.
    person_message: bool = False
    #: The calls that stay in the conversation of that message.
    conversation: MessageConversation | None = None
    config: list[TriggerConfigField] = Field(
        default_factory=list, max_length=MAX_TRIGGER_CONFIG_FIELDS
    )
    #: How the trigger editor names its tab (e.g. "On a new item"); `label`
    #: when empty. Translated through the capa's own catalogs like `label`.
    editor_label: str = Field(default="", max_length=200)
    #: The task text the editor suggests for a new trigger on it ("Read the
    #: new message and answer it."); translated like `label`.
    task_default: str = Field(default="", max_length=1000)

    @model_serializer(mode="wrap")
    def _dump_as_before(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        out: dict[str, Any] = handler(self)
        _omit_defaults(self, out, ("person_message", "conversation"))
        return out

    @model_validator(mode="after")
    def _unique_config_keys(self) -> TriggerDecl:
        if self.polled and self.webhook:
            raise ValueError(f"trigger {self.type!r} is either polled or a webhook, not both")
        if self.conversation is not None and not self.person_message:
            raise ValueError(f"trigger {self.type!r}: conversation needs person_message")
        keys = [field.key for field in self.config]
        if len(keys) != len(set(keys)):
            raise ValueError(f"trigger {self.type!r} declares a setting twice")
        acted = [field for field in self.config if field.acts_as]
        if len(acted) > 1:
            raise ValueError(f"trigger {self.type!r}: at most one setting is acts_as")
        if acted and not acted[0].allowed_from:
            raise ValueError(
                f"trigger {self.type!r} setting {acted[0].key!r}: acts_as needs allowed_from, "
                "the setup's list of whom the login may act as"
            )
        return self


def connection_env_fields(manifest: Manifest) -> dict[str, str]:
    """Setup field key -> the env name its connection keeps the value under:
    `[plugin.setup.mcp] env_fields`, and the OAuth setup's delegated
    identities (`delegated_identities_field` -> `delegated_identities_env`)."""
    setup = manifest.setup
    if setup is None or setup.mcp is None:
        return {}
    kept = {key: env for env, key in setup.mcp.env_fields.items()}
    provision = setup.oauth_provision
    if (
        provision is not None
        and provision.delegated_identities_field
        and provision.delegated_identities_env
    ):
        kept[provision.delegated_identities_field] = provision.delegated_identities_env
    return kept


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    name: str
    version: str
    type: PluginType = "agent_template"
    core_compat: str = ""
    trust: TrustLevel = "first_party"
    # Human-readable one-liner shown in the "available plugins" UI.
    summary: str = ""
    # Optional display label for runtime picker UIs (e.g., "nanoclaw" instead of "nanoclaw_runtime")
    label: str = ""
    # A filename (or relative path -- no `..` segments) to an image file
    # inside this plugin's OWN folder, e.g. "icon.svg", served by
    # GET /plugins/{plugin_id}/icon for the Capas UI. None (the default)
    # means the UI falls back to a generic icon for `type`.
    icon: str | None = None
    # Which chip the "System verbinden" gallery files a tool pack under. A fixed
    # vocabulary (the frontend owns the labels); None goes under "Weitere".
    category: Literal["erp", "crm", "communication", "office", "development", "content"] | None = (
        None
    )
    permissions: list[str] = []
    # The subset of `permissions` a tenant grants later, when it first uses
    # the contribution that needs it (e.g. `knowledge:write` for a capa's
    # knowledge connectors) -- not at enable. Enabling, and an update that only
    # adds a deferred permission, never ask for it; what it gates stays off
    # until POST /capas/{id}/grant records it.
    deferred_permissions: list[str] = []
    capabilities: list[str] = []
    provides: list[str] = []
    entry_points: dict[str, str] = {}
    handles: list[HookBinding] = []
    # retained agent-module fields (backward compatible)
    depends: list[str] = []
    # Plugin *names* (folder name = manifest name) that must be installed
    # before this plugin can be, auto-resolved recursively by
    # `install_from_disk` (api/v1/capas.py) -- NOT the same thing as
    # `depends` above, which names abstract capability strings a tenant's
    # install must already satisfy and is never auto-resolved. Presence-only,
    # no version constraint syntax (design §9).
    plugin_depends: list[str] = []
    # PEP 508 requirement strings this plugin's IN-PROCESS code needs already
    # importable in core's own environment. Checked by `loader.py` immediately
    # before import (Task 10) -- refuses to load with a clear, specific error
    # naming exactly what is missing, rather than a raw ModuleNotFoundError
    # deep in an import traceback (design §10.2). A plugin whose ONLY code is
    # an MCP subprocess bridge declares its requirements in `tool_pack.toml`
    # instead (design §10.1) -- these two lists are never the same list.
    requirements: list[str] = []
    model: dict[str, Any] = {}
    sandbox: SandboxManifest | None = None
    # Single-agent hire template. Optional for backward compatibility with
    # legacy manifests that defaulted to type=agent_template with no body;
    # new capas should always set it -- instantiate_agent reads it.
    agent_template: TemplateAgent | None = None
    department_template: DepartmentTemplateSpec | None = None
    skill_template: SkillTemplateSpec | None = None
    skill_pack: SkillPackSpec | None = None
    flow_template: FlowTemplateSpec | None = None
    tool_pack: ToolPackSpec | None = None
    setup: PluginSetupSpec | None = None
    # Credential SHAPES this Capa contributes (design §2) -- distinct from
    # `setup` above, which is one Capa's own per-installation configuration
    # form. A credential_type is named, reusable across every Capa/source
    # that declares a field of kind="credential" with this name -- never
    # scoped to just this one Capa's own setup.
    credential_types: list[CredentialTypeSpec] = []
    # Optional -- a capa's own contributed row for a PERSONAL setting (see
    # PersonalSettingsSpec's own docstring for what distinguishes this from
    # `setup` above).
    personal_settings: PersonalSettingsSpec | None = None
    # Plain settings a code-carrying plugin needs to build itself: an approval
    # channel's classification ceiling, the NAME of the secret holding its
    # credential. Never the credential -- a manifest is read from disk by
    # anybody who can list the plugins folder, and `setup` above is the path for
    # values an operator supplies per tenant.
    config: dict[str, Any] = {}
    tools: list[str] = []
    mcp: list[dict[str, Any]] = []
    skills: list[str] = []
    triggers: list[str | TriggerDecl] = []
    policy: dict[str, Any] = {}
    io: dict[str, Any] = {}
    phases: list[dict[str, Any]] = []
    hooks: dict[str, Any] = {}
    #: Claude Agent SDK ``hooks/hooks.json`` (event-based), bridged at runtime.
    claude_hooks: ClaudeHooksSpec | None = None
    #: How this capa was assembled on disk — metadata for UI and debugging.
    source_format: SourceFormat = "oc8"

    @model_validator(mode="after")
    def _trigger_defaults_read_plain_setup_fields(self) -> Manifest:
        """A trigger setting's `default_from` names a plain setup field the
        connection keeps in its env (`env_fields`), never one that is or
        carries a secret: its value is stored on the trigger and shown."""
        setup = self.setup
        fields = {f.key: f for f in setup.fields} if setup is not None else {}
        kept = connection_env_fields(self)
        mcp = setup.mcp if setup is not None else None
        secret = set(mcp.secret_env_fields.values()) if mcp is not None else set()
        for decl in self.triggers:
            if not isinstance(decl, TriggerDecl):
                continue
            for item in decl.config:
                for attr in ("default_from", "allowed_from"):
                    key = getattr(item, attr)
                    if not key:
                        continue
                    field = fields.get(key)
                    if (
                        field is None
                        or field.kind not in PLAIN_SETUP_FIELD_KINDS
                        or key not in kept
                        or key in secret
                    ):
                        raise ValueError(
                            f"trigger {decl.type!r} setting {item.key!r}: {attr} {key!r} must "
                            f"name a plain ({', '.join(sorted(PLAIN_SETUP_FIELD_KINDS))}) setup "
                            "field the connection keeps in its env (env_fields, or the OAuth "
                            "setup's delegated identities) and not in secret_env_fields"
                        )
        return self

    @model_validator(mode="after")
    def _conversation_calls_are_served(self) -> Manifest:
        connections = self.tool_pack.connections if self.tool_pack is not None else []
        served = {tool for connection in connections for tool in connection.served_tools}
        for decl in self.triggers:
            if isinstance(decl, TriggerDecl) and decl.conversation is not None:
                missing = sorted({call.tool for call in decl.conversation.calls} - served)
                if missing:
                    raise ValueError(
                        f"trigger {decl.type!r}: conversation calls {', '.join(missing)}, "
                        "which no connection of the capa serves"
                    )
        return self

    @model_validator(mode="after")
    def _world_says_where_a_login_leads(self) -> Manifest:
        for connection in self.tool_pack.connections if self.tool_pack is not None else []:
            if connection.world is not None:
                connection.world.check_place(connection, self.credential_types)
        return self

    @model_validator(mode="after")
    def _deferred_permissions_are_declared(self) -> Manifest:
        not_deferrable = sorted(set(self.deferred_permissions) - DEFERRABLE_PERMISSIONS)
        if not_deferrable:
            raise ValueError(
                f"deferred_permissions {not_deferrable} cannot be deferred; "
                f"only {sorted(DEFERRABLE_PERMISSIONS)} can"
            )
        undeclared = sorted(set(self.deferred_permissions) - set(self.permissions))
        if undeclared:
            raise ValueError(
                f"deferred_permissions {undeclared} must also be listed in permissions"
            )
        return self


def claude_hook_permissions(spec: ClaudeHooksSpec | None) -> list[str]:
    """Derive consent permissions from declared Claude hook action types."""
    if spec is None:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for matchers in spec.events.values():
        for matcher in matchers:
            for action in matcher.hooks:
                perm = CLAUDE_HOOK_PERMISSIONS.get(action.type)
                if perm and perm not in seen:
                    seen.add(perm)
                    out.append(perm)
    return out


def server_address_problem(manifest: Manifest) -> str | None:
    """Why a remote connection's address is refused, or None: a login in an
    HTTP API's base URL, a server without a host, a tool that calls another
    one. The address itself is never repeated."""
    for conn in manifest.tool_pack.connections if manifest.tool_pack else []:
        if conn.transport not in ("http", "manual_http"):
            continue
        if conn.transport == "manual_http" and base_url_has_login(conn.server_url):
            return f"{conn.name}: {LOGIN_IN_BASE_URL}"
        if tool_origin(conn.server_url) is None:
            return f"{conn.name}: the server URL needs http:// or https:// and a host"
        tools = conn.config.get("http_tools") if conn.transport == "manual_http" else None
        for tool in tools if isinstance(tools, list) else []:
            if isinstance(tool, dict) and tool_origin(
                conn.server_url, str(tool.get("url_template", ""))
            ) != tool_origin(conn.server_url):
                return f"{conn.name}: the path of {tool.get('name')!r} leads to another server"
    return None


def connection_names(manifest: Manifest) -> set[str]:
    """How a manifest calls its connections."""
    named = {conn.name for conn in manifest.tool_pack.connections} if manifest.tool_pack else set()
    if manifest.setup is not None and manifest.setup.mcp is not None:
        named.add(manifest.setup.mcp.name)
    return named


def check_connection_names(manifest: Manifest, *, before: Manifest | None) -> None:
    """Install-time check of how the connections are called. A name the version `before` has
    stays as it is: connections, frames and releases know the system by it. Raises
    `ManifestError`."""
    for name in connection_names(manifest) - (connection_names(before) if before else set()):
        if not 1 <= len(name) <= LONGEST_NAME or name != name.strip():
            raise ManifestError(
                f"a connection's name must have 1 to {LONGEST_NAME} characters, "
                "without a blank at either end"
            )


def check_manifest_limits(manifest: Manifest) -> None:
    """Install- and discovery-time check of the usage limits in a manifest's
    untyped template frames and narrowings. Raises `ManifestError`."""
    policies: list[dict[str, Any]] = []
    if manifest.agent_template is not None:
        policies.append(manifest.agent_template.narrowing)
    if manifest.department_template is not None:
        policies.append(manifest.department_template.frame)
        policies.extend(agent.narrowing for agent in manifest.department_template.agents)
    for policy in policies:
        try:
            check_policy_limits(policy)
        except ValueError as exc:
            raise ManifestError(str(exc)) from exc


def parse_manifest(data: dict[str, Any]) -> Manifest:
    try:
        return Manifest.model_validate(data)
    except ValidationError as exc:
        raise ManifestError(str(exc)) from exc
