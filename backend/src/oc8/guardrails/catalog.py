"""What "Was darf er?" offers: each connection's actions and the fields a
condition can compare, plus the admin's locked rows.

`action_catalog` reads, per connection, the manifest the tenant installed:

- the tools and their right from the manifest's `scopes`
  (`connections.limit_tools.connection_tool_names`, `pdp.required_right`),
  plus any tool a warm session lists, labelled by the pack's `ToolLabel`;
- the risk tier as the gate tiers a call without arguments
  (`classify_tier`, with the listing's annotations when the connection is
  warm in this process, else none);
- the condition fields: the capa's `guardrail_attributes` first, then the
  amount (`capa:value_eur`, "Betrag (€)") where the connection declares a
  value spec (the connection's own config, which the runtime extracts it
  by), then the input schema's top-level string, number, integer,
  boolean and enum properties -- only when a listing is at hand
  (`schema_known`); without one the form offers only the capa fields.
  Each listed action keeps its input schema (`ActionEntry.input_schema`),
  which the check of a record condition's check path reads.
- whether a capa created the connection (`capa`), the capa's `record_lookup`
  seam read live from its manifest (`record_source.lookup_spec`), and the
  connection's `focus_spec` (a capa's from its manifest, not the row): on a
  capa connection a record condition reads
  only with the declared read, paired with the call's entity
  (`record_source.seam_problem`).
- the capa's declared recipient paths per tool (`recipient_fields`, read
  live from its manifest, `recipients.recipient_fields_spec`; None on a
  generic connection): a recipients condition reads only on a declared
  tool, and is doubt anywhere else (`facts`). A tool declared with at least
  one path ends its fields with "Empfänger (alle)" (`RECIPIENTS_FIELD`,
  every recipient compared by domain, `all_in_domains`), with or without a
  listing: the declaration is the manifest's. It is never a connection
  field, and a scope offers it only on one tool (`scope_fields`).

What a rule on a scope can compare (`scope_fields`), shared by the check
(`status.check_rule`) and the instant parser: on one action, its fields; on
a connection (or a kind of its actions), the connection's own fields and
those of every action in scope but every recipient (which reads one tool's
declared paths); on a scope without a connection, only the
fields every connection in scope offers -- strict, so a rule wider than a
connection never silently does nothing where a field is missing.

Suggestions (`suggestions`): the rules a connection's manifest proposes
when a person picks "Selbstständig" (`selbststaendig_suggestions`, e.g. the
email capa's free/busy-only), each with the tools of it this connection
lists. The browser and the Copilot add them as visible rules; nothing here
enforces them.

Admin rows (`admin_rows`) are a personal agent's closed department frame,
shown locked as "Vom Admin festgelegt": the floor no agent rule loosens
(`evaluate.floor_verdict`). Each row's `note` is a short code the browser
words: `off`, `no_read`, `no_change`, `only:<tools>`, `approval_from_eur:<n>`,
`approval`, `condition`, `limit:<max>/<per>`.

Migrated admin rules. Migration 0164 copied a personal frame's usage
limits into the agent's rules (`origin="migrated"`) without marking them
as the admin's. They are told apart by where they came from
(`admin_rule_ids`): a migrated limit rule on a connection whose closed
frame holds a limit on the same tools and window. The agent API refuses
to change or drop one (`validate.RuleRefused("admin_rule_locked")`); the
floor counts the frame's limit anyway (`runtime.usage_limits`).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.bulk_calls import stands_for
from oc8.agent.harness.stages.b_risk_tier import RiskTier, classify_tier
from oc8.authz import pdp
from oc8.guardrails.addresses import is_free_mail
from oc8.guardrails.evaluate import kinds_of
from oc8.guardrails.facts import VALUE_EUR, field_key
from oc8.guardrails.model import (
    UI_OPS_BY_TYPE,
    ActionKind,
    FieldRef,
    FieldType,
    GuardrailSet,
    Op,
    RuleScope,
    State,
)
from oc8.learning.rule_patterns import Pattern

if TYPE_CHECKING:
    from oc8.guardrails.record_source import RecordLookupSpec

#: The amount field's label, as the spec words it.
VALUE_EUR_LABEL = "Betrag (€)"
#: Every recipient of a call, compared by domain (`all_in_domains`).
RECIPIENTS_LABEL: Final = "Empfänger (alle)"

_TIER_KIND: dict[RiskTier, ActionKind] = {
    "read": "read",
    "write": "write",
    "outward": "outward",
    "destructive": "delete",
    "irreversible": "delete",
}

_CAPA_TYPES: dict[str, FieldType] = {
    "number": "number",
    "string": "text",
    "enum": "choice",
    "boolean": "boolean",
}

_SCHEMA_TYPES: dict[str, FieldType] = {
    "string": "text",
    "number": "number",
    "integer": "number",
    "boolean": "boolean",
}


@dataclass(frozen=True)
class FieldOption:
    ref: FieldRef
    label: str
    type: FieldType
    ops: tuple[Op, ...]
    enum_values: tuple[str, ...] = ()
    #: The value is an amount of money (a schema's monetary field).
    money: bool = False


@dataclass(frozen=True)
class ActionEntry:
    tool: str
    label: str
    kind: ActionKind
    tier: RiskTier
    right: str
    fields: tuple[FieldOption, ...]
    #: The tool's input schema from the warm listing; None without one. A
    #: record condition's check path is checked against it (`status`).
    input_schema: Mapping[str, Any] | None = field(default=None, hash=False)
    #: The single-record tool a bulk tool stands for: its rules hold too.
    single: str | None = None
    #: The tier of the calls the connection's `outward_skip_spec` takes out
    #: of the outward tier (`tier`), when it can; None: every call is `tier`.
    skipped_tier: RiskTier | None = None

    @property
    def tiers(self) -> tuple[RiskTier, ...]:
        """Every tier a call of the action can have."""
        return (self.tier,) if self.skipped_tier is None else (self.tier, self.skipped_tier)

    def has_kind(self, kind: ActionKind) -> bool:
        """Whether some call of the action is of `kind`."""
        return any(kind in kinds_of(tier, self.right) for tier in self.tiers)

    def always_has_kind(self, kind: ActionKind) -> bool:
        """Whether every call is: then the kind says nothing beside the action."""
        return all(kind in kinds_of(tier, self.right) for tier in self.tiers)


@dataclass(frozen=True)
class Suggestion:
    """Rules proposed for "Selbstständig": `state` on each of `tools`."""

    key: str
    state: State
    tools: tuple[str, ...]
    reason_en: str
    reason_de: str


@dataclass(frozen=True)
class ConnectionActions:
    connection: str
    label: str
    actions: tuple[ActionEntry, ...]
    connection_fields: tuple[FieldOption, ...]
    schema_known: bool
    suggestions: tuple[Suggestion, ...] = ()
    #: A capa created the connection (its config names the plugin).
    capa: bool = False
    #: The capa's `record_lookup` seam; None without a valid one.
    record_lookup: RecordLookupSpec | None = field(default=None, hash=False)
    #: The connection's `focus_spec` (which argument names the entity).
    focus_spec: Mapping[str, Any] | None = field(default=None, hash=False)
    #: The capa's declared recipient paths per tool; None: none declared.
    recipient_fields: Mapping[str, tuple[str, ...]] | None = field(default=None, hash=False)


@dataclass(frozen=True)
class AdminRow:
    connection: str
    tool: str | None
    kind: ActionKind | None
    state: State
    note: str


def _ops(field_type: FieldType) -> tuple[Op, ...]:
    return tuple(sorted(UI_OPS_BY_TYPE[field_type]))


#: "Empfänger (alle)": offered on a tool its capa declares recipients for.
RECIPIENTS_FIELD: Final = FieldOption(
    ref=FieldRef(source="recipients"),
    label=RECIPIENTS_LABEL,
    type="text",
    ops=("all_in_domains",),
)


def _recipients_field(
    tool: str, recipient_fields: Mapping[str, tuple[str, ...]] | None
) -> list[FieldOption]:
    """`RECIPIENTS_FIELD` when the capa declares at least one recipient path
    for `tool`: only there can a domain condition ever loosen (`facts`)."""
    return [RECIPIENTS_FIELD] if recipient_fields and recipient_fields.get(tool) else []


def _get(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _capa_field(attr: Any) -> FieldOption | None:
    field_type = _CAPA_TYPES.get(str(_get(attr, "datatype") or "number"))
    key = _get(attr, "key")
    if field_type is None or not key:
        return None
    return FieldOption(
        ref=FieldRef(source="capa", key=str(key)),
        label=str(_get(attr, "label") or key),
        type=field_type,
        ops=_ops(field_type),
        enum_values=tuple(str(v) for v in (_get(attr, "enum_values") or ())),
    )


def _value_eur_field() -> FieldOption:
    return FieldOption(
        ref=FieldRef(source="capa", key=VALUE_EUR),
        label=VALUE_EUR_LABEL,
        type="number",
        ops=_ops("number"),
    )


def _schema_fields(schema: Mapping[str, Any] | None) -> list[FieldOption]:
    props = (schema or {}).get("properties")
    if not isinstance(props, Mapping):
        return []
    out: list[FieldOption] = []
    for name, spec in props.items():
        if not isinstance(spec, Mapping):
            continue
        label = str(spec.get("title") or name)
        enum = spec.get("enum")
        if isinstance(enum, list) and enum and all(isinstance(v, str | int) for v in enum):
            out.append(
                FieldOption(
                    ref=FieldRef(source="arg", path=str(name)),
                    label=label,
                    type="choice",
                    ops=_ops("choice"),
                    enum_values=tuple(str(v) for v in enum),
                )
            )
            continue
        raw_type = spec.get("type")
        field_type = _SCHEMA_TYPES.get(raw_type) if isinstance(raw_type, str) else None
        if field_type is None:
            continue
        if field_type == "text" and spec.get("format") in ("date", "date-time"):
            field_type = "date"
        out.append(
            FieldOption(
                ref=FieldRef(source="arg", path=str(name)),
                label=label,
                type=field_type,
                ops=_ops(field_type),
            )
        )
    return out


def _without_skip(config: Mapping[str, Any], tool: str) -> dict[str, Any] | None:
    """The config a call of `tool` that the `outward_skip_spec` skips is
    tiered with; None when it skips none (`agent.outward.is_outward_skipped`:
    the spec's entry for the tool is a mapping)."""
    skip = config.get("outward_skip_spec")
    outward = config.get("outward_tools") or []
    if tool not in outward or not isinstance(skip, Mapping):
        return None
    if not isinstance(skip.get(tool), Mapping):
        return None
    return {
        **{k: v for k, v in config.items() if k != "outward_skip_spec"},
        "outward_tools": [t for t in outward if t != tool],
    }


_PLACEHOLDER = re.compile(r"\{[^}]*\}")


def _label(tool: str, tool_labels: Mapping[str, Any]) -> str:
    """The pack's label for the tool ("Created quotation"), or the tool name
    in words when the label needs the call's arguments to read."""
    found = tool_labels.get(tool)
    if found is not None:
        text = " ".join(
            part
            for part in (str(_get(found, "verb") or ""), str(_get(found, "object") or ""))
            if part
        )
        if text and not _PLACEHOLDER.search(text):
            return text
    return tool.replace("_", " ")


def build_connection_actions(
    connection: str,
    *,
    label: str,
    scopes: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    tool_labels: Mapping[str, Any],
    guardrail_attributes: Sequence[Any],
    value_spec: bool,
    listing: Sequence[Any] | None,
    suggestions: Sequence[Any] = (),
    capa: bool = False,
    record_lookup: RecordLookupSpec | None = None,
    focus_spec: Mapping[str, Any] | None = None,
    recipient_fields: Mapping[str, tuple[str, ...]] | None = None,
) -> ConnectionActions:
    """One connection's actions (pure); see the module docstring. `listing`
    is a warm session's tool listing (objects with `name`, `parameters`,
    `annotations`), or None. `suggestions`: the manifest's
    `selbststaendig_suggestions`."""
    names: set[str] = set()
    if isinstance(scopes, Mapping):
        for right in pdp.RIGHTS:
            raw = scopes.get(right)
            if isinstance(raw, list | tuple):
                names.update(str(t) for t in raw)
    listed = {str(_get(t, "name")): t for t in listing or () if _get(t, "name")}
    names.update(listed)
    capa_fields = [f for f in (_capa_field(a) for a in guardrail_attributes) if f is not None]
    capa_tools = {
        str(_get(a, "key")): [str(t) for t in (_get(a, "tools") or [])]
        for a in guardrail_attributes
    }
    actions: list[ActionEntry] = []
    for tool in sorted(names):
        offered = listed.get(tool)
        annotations = _get(offered, "annotations") if offered is not None else None

        def _tier(cfg: Mapping[str, Any], tool: str = tool, annotations: Any = annotations) -> Any:
            return classify_tier(
                tool,
                scopes=dict(scopes) if isinstance(scopes, Mapping) else None,
                config=dict(cfg),
                annotations=dict(annotations) if isinstance(annotations, Mapping) else None,
                arguments=None,
                core=False,
            )

        tier: RiskTier = _tier(config or {})
        skipped = _without_skip(config or {}, tool)
        skipped_tier: RiskTier | None = _tier(skipped) if skipped is not None else None
        fields = [
            f
            for f in capa_fields
            if not capa_tools.get(f.ref.key or "") or tool in capa_tools[f.ref.key or ""]
        ]
        if value_spec:
            fields.append(_value_eur_field())
        raw_schema = _get(offered, "parameters") if offered is not None else None
        schema = raw_schema if listing is not None and isinstance(raw_schema, Mapping) else None
        fields += _schema_fields(schema)
        fields += _recipients_field(tool, recipient_fields)
        actions.append(
            ActionEntry(
                tool=tool,
                label=_label(tool, tool_labels),
                kind=_TIER_KIND[tier],
                tier=tier,
                right=pdp.required_right(tool, scopes),
                fields=tuple(fields),
                input_schema=schema,
                single=stands_for(config, tool),
                skipped_tier=skipped_tier if skipped_tier != tier else None,
            )
        )
    connection_fields = [f for f in capa_fields if not capa_tools.get(f.ref.key or "")]
    if value_spec:
        connection_fields.append(_value_eur_field())
    offered = []
    for raw in suggestions:
        tools = tuple(t for t in (str(x) for x in _get(raw, "tools") or ()) if t in names)
        if tools:
            offered.append(
                Suggestion(
                    key=str(_get(raw, "key")),
                    state="approval" if _get(raw, "state") == "approval" else "never",
                    tools=tools,
                    reason_en=str(_get(raw, "reason_en") or ""),
                    reason_de=str(_get(raw, "reason_de") or ""),
                )
            )
    return ConnectionActions(
        connection=connection,
        label=label,
        actions=tuple(actions),
        connection_fields=tuple(connection_fields),
        schema_known=listing is not None,
        suggestions=tuple(offered),
        capa=capa,
        record_lookup=record_lookup,
        focus_spec=focus_spec,
        recipient_fields=recipient_fields,
    )


def scope_actions(scope: RuleScope, conn: ConnectionActions) -> list[ActionEntry]:
    """The actions of `conn` a rule on `scope` covers, all their calls or
    those of its kind (pure)."""
    out: list[ActionEntry] = []
    for action in conn.actions:
        if scope.tool is not None and action.tool != scope.tool:
            continue
        if action.tool in scope.except_tools:
            continue
        if scope.kind is not None and not action.has_kind(scope.kind):
            continue
        out.append(action)
    return out


def _offered(scope: RuleScope, conn: ConnectionActions) -> dict[tuple[str, str], FieldOption]:
    actions = scope_actions(scope, conn)
    out: dict[tuple[str, str], FieldOption] = {}
    if scope.tool is None:
        out.update((field_key(f.ref), f) for f in conn.connection_fields)
    for action in actions:
        for option in action.fields:
            if option.ref.source == "recipients" and scope.tool is None:
                continue  # one tool's declared paths only
            out.setdefault(field_key(option.ref), option)
    return out


def scope_fields(scope: RuleScope, catalog: Sequence[ConnectionActions]) -> list[FieldOption]:
    """The condition fields a rule on `scope` can use (module docstring);
    none when the catalog does not know the scope."""
    if scope.connection is not None:
        conn = next((c for c in catalog if c.connection == scope.connection), None)
        return list(_offered(scope, conn).values()) if conn is not None else []
    # A connection whose actions are unknown may hold some in scope: it counts.
    in_scope = [c for c in catalog if not c.actions or scope_actions(scope, c)]
    if not in_scope:
        return []
    offers = [_offered(scope, c) for c in in_scope]
    first = offers[0]
    return [
        option
        for key, option in first.items()
        if all(other.get(key) is not None and other[key].type == option.type for other in offers)
    ]


async def _manifest_row(
    db: AsyncSession, tenant_id: uuid.UUID, name: str
) -> m.McpConnection | None:
    from oc8.connections.tool_connection import not_retired

    # `credential_id.is_(None)`: the manifest row, never a login sharing the name.
    return (
        await db.execute(
            select(m.McpConnection)
            .where(
                m.McpConnection.tenant_id == tenant_id,
                m.McpConnection.name == name,
                m.McpConnection.credential_id.is_(None),
                not_retired(),
            )
            .order_by(m.McpConnection.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()


def _scopes_of(row: m.McpConnection | None, manifest: Any) -> Mapping[str, Any] | None:
    """A connection's scopes: its capa manifest's, else the row's."""
    if manifest is not None and isinstance(manifest.scopes, dict):
        return cast(Mapping[str, Any], manifest.scopes)
    if row is not None and isinstance(row.scopes, dict):
        return row.scopes
    return None


async def action_catalog(
    db: AsyncSession, *, tenant_id: uuid.UUID, connections: Sequence[str]
) -> list[ConnectionActions]:
    """Each named connection's actions, in the order given (each once). A
    connection the tenant does not have comes back without actions."""
    from oc8.agent.mcp_pool import warm_tools
    from oc8.capas.discovery import resolve_tool_pack_connection
    from oc8.guardrails.recipients import recipient_fields_spec
    from oc8.guardrails.record_source import lookup_spec

    out: list[ConnectionActions] = []
    for name in dict.fromkeys(connections):
        row = await _manifest_row(db, tenant_id, name)
        cfg: Mapping[str, Any] = (
            row.config if row is not None and isinstance(row.config, dict) else {}
        )
        manifest = resolve_tool_pack_connection(
            str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
        )
        scopes = _scopes_of(row, manifest)
        capa = bool(cfg.get("_plugin_name"))
        # A capa's declarations are read live off its manifest, never the
        # row (copied at install, possibly stale or edited).
        if capa:
            focus = manifest.config.get("focus_spec") if manifest is not None else None
        else:
            focus = cfg.get("focus_spec")
        out.append(
            build_connection_actions(
                name,
                label=manifest.name if manifest is not None else name,
                scopes=scopes,
                config=cfg,
                tool_labels=manifest.tool_labels if manifest is not None else {},
                guardrail_attributes=manifest.guardrail_attributes if manifest is not None else [],
                # What the runtime extracts the amount by (`agent.mcp_auth`).
                value_spec=bool(cfg.get("value_spec")),
                listing=warm_tools(row.id) if row is not None else None,
                suggestions=manifest.selbststaendig_suggestions if manifest is not None else (),
                capa=capa,
                record_lookup=lookup_spec(manifest.config) if manifest is not None else None,
                focus_spec=focus if isinstance(focus, Mapping) else None,
                recipient_fields=(
                    recipient_fields_spec(manifest.config)
                    if capa and manifest is not None
                    else None
                ),
            )
        )
    return out


#: The tiers a learned suggestion is never made on a tool for.
NO_SUGGESTION_TIERS: Final = frozenset({"destructive", "irreversible"})


def tiers_refuse_suggestion(tiers: frozenset[str], *, tier: str) -> bool:
    """Whether `tool_tiers` rules out learning at `tier` on the tool: a tier
    of `NO_SUGGESTION_TIERS` is among them, or the key is outward and they
    are empty (a cold or unknown listing). Outward ranks above destructive,
    so an outward call can hide a deleting tool (`destructiveHint`) that
    only a warm listing shows: fail closed. A write key keeps learning with
    an empty set (kind-scoped only, `raise_targets` raises nothing).

    The gate of the `always` and `up_to` patterns, with `deletes_or_
    irreversible`; `refuses_suggestion` combines them per pattern."""
    return bool(tiers & NO_SUGGESTION_TIERS) or (tier == "outward" and not tiers)


async def tool_tiers(
    db: AsyncSession, *, tenant_id: uuid.UUID, connection: str, tool: str
) -> frozenset[str]:
    """The tiers the runtimes can tier a call of the connection's tool at,
    as `classify_tier` does: with the tool's annotations from the warm
    listing, the connection's config, and -- for an outward tool its
    `outward_skip_spec` can skip (`agent.outward.is_outward_skipped`: the
    spec's entry for the tool is a mapping) -- both the outward tier and the
    tier of a skipped call.

    Empty when that cannot be vouched for: the connection is unknown, its
    listing is cold, or the tool is not in it (its annotations, which can
    raise it to destructive, are unknown). A set holding a tier of
    `NO_SUGGESTION_TIERS` means no suggestion for the tool at all; callers
    of `learned_rule.suggestion_fits` must refuse it, and every tool
    `deletes_or_irreversible` finds too (the outward rank hides those here)."""
    from oc8.agent.mcp_pool import warm_tools
    from oc8.capas.discovery import resolve_tool_pack_connection

    row = await _manifest_row(db, tenant_id, connection)
    if row is None:
        return frozenset()
    listing = warm_tools(row.id)
    listed = next((t for t in listing or () if str(_get(t, "name")) == tool), None)
    if listed is None:
        return frozenset()
    raw_annotations = _get(listed, "annotations")
    annotations = dict(raw_annotations) if isinstance(raw_annotations, Mapping) else None
    cfg: dict[str, Any] = dict(row.config) if isinstance(row.config, dict) else {}
    manifest = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    scopes = _scopes_of(row, manifest)

    def _tier(config: Mapping[str, Any]) -> str:
        return classify_tier(
            tool,
            scopes=dict(scopes) if scopes is not None else None,
            config=dict(config),
            annotations=annotations,
            arguments=None,
            core=False,
        )

    # Tiered without the skip: an argument-less call is never "skipped".
    tiers = {_tier({k: v for k, v in cfg.items() if k != "outward_skip_spec"})}
    skipped = _without_skip(cfg, tool)
    if skipped is not None:
        tiers.add(_tier(skipped))
    return frozenset(tiers)


async def deletes_or_irreversible(
    db: AsyncSession, *, tenant_id: uuid.UUID, connection: str, tool: str
) -> bool:
    """Whether the connection's tool deletes or cannot be undone, whatever
    tier its calls end up at: its config's `destructive_tools` or
    `irreversible_tools` names it, or its listed annotations say
    `destructiveHint`. Independent of the tier ranking, under which outward
    hides a deleting tier. The config needs no warm listing; with a cold one
    only the config is read. No src code calls it any more: `tool_harm`
    tells the classes apart (for the `domains` pattern's exception, decision
    4) and the suggestion path reads that. It is kept as the test oracle for
    `tool_harm != 'none'` (`test_tool_tiers`)."""
    from oc8.agent.mcp_pool import warm_tools

    row = await _manifest_row(db, tenant_id, connection)
    if row is None:
        return False
    cfg = row.config if isinstance(row.config, dict) else {}
    for key in ("destructive_tools", "irreversible_tools"):
        if _named(cfg, key, tool):
            return True
    for listed in warm_tools(row.id) or ():
        if str(_get(listed, "name")) == tool:
            annotations = _get(listed, "annotations")
            # Truthy, as `classify_tier` reads it.
            return isinstance(annotations, Mapping) and bool(annotations.get("destructiveHint"))
    return False


#: What a tool can do that cannot be taken back (`tool_harm`).
ToolHarm = Literal["none", "irreversible_send", "irreversible", "deletes"]


def _named(cfg: Mapping[str, Any], key: str, tool: str) -> bool:
    """Whether the config's `key` list names `tool`. A present value that is
    no list names every tool (fail closed: a malformed `destructive_tools`
    or `irreversible_tools` never lets a suggestion through)."""
    named = cfg.get(key)
    if named is None:
        return False
    return tool in named if isinstance(named, list | tuple) else True


def _malformed(cfg: Mapping[str, Any], key: str) -> bool:
    named = cfg.get(key)
    return named is not None and not isinstance(named, list | tuple)


async def tool_harm(
    db: AsyncSession, *, tenant_id: uuid.UUID, connection: str, tool: str
) -> ToolHarm:
    """The connection's tool's harm class, from the same config and warm
    listing `deletes_or_irreversible` reads (owner decision 4):

    - `"deletes"`: the config's `destructive_tools` names it, or its listed
      annotations say `destructiveHint` (truthy, as `classify_tier` reads
      it; `classify_tier` reaches the destructive tier only so);
    - `"irreversible_send"`: not deleting, and named in both
      `irreversible_tools` and `outward_tools` -- it sends, and a sent
      message cannot be taken back;
    - `"irreversible"`: not deleting, in `irreversible_tools` only;
    - `"none"`: anything else, and an unknown connection (as
      `deletes_or_irreversible` treats it).

    A `destructive_tools` or `irreversible_tools` value that is present but
    no list names every tool (fail closed), and a malformed one is never an
    irreversible send. `harm != "none"` exactly when
    `deletes_or_irreversible` holds. A cold listing leaves only the config:
    the hint is unknown then, which `tiers_refuse_suggestion` covers for an
    outward key and `refuses_suggestion` for an irreversible send at any
    tier."""
    from oc8.agent.mcp_pool import warm_tools

    row = await _manifest_row(db, tenant_id, connection)
    if row is None:
        return "none"
    cfg: Mapping[str, Any] = row.config if isinstance(row.config, dict) else {}
    hinted = False
    for listed in warm_tools(row.id) or ():
        if str(_get(listed, "name")) == tool:
            annotations = _get(listed, "annotations")
            hinted = isinstance(annotations, Mapping) and bool(annotations.get("destructiveHint"))
            break
    if hinted or _named(cfg, "destructive_tools", tool):
        return "deletes"
    if _named(cfg, "irreversible_tools", tool):
        # Only a well-formed pair makes the exception: a malformed list on
        # either side stays irreversible (no suggestion at all).
        outward = cfg.get("outward_tools")
        sends = isinstance(outward, list | tuple) and tool in outward
        if sends and not _malformed(cfg, "irreversible_tools"):
            return "irreversible_send"
        return "irreversible"
    return "none"


def refuses_suggestion(
    tiers: frozenset[str], harm: ToolHarm, *, tier: str, pattern: Pattern
) -> bool:
    """Whether no suggestion of `pattern` may be made (or counted) on a tool
    with `tool_tiers` `tiers` and `tool_harm` `harm`, for a key at `tier`.

    `always` and `up_to` keep today's gate exactly: `tiers_refuse_suggestion`
    or any harm, so never on a tool that deletes or cannot be undone.

    `domains` is also allowed on an irreversible-send tool (decision 4): it
    is refused when the tool deletes or is irreversible without sending,
    when the tiers say destructive, when they say irreversible while the
    harm is not an irreversible send (the tiers keep the gate closed should
    they and `tool_harm` ever disagree), on an outward key with no tiers
    (a cold listing may hide a delete), or on an irreversible send with no
    tiers at any key (its `destructiveHint` is unknown then)."""
    if pattern != "domains":
        return tiers_refuse_suggestion(tiers, tier=tier) or harm != "none"
    return (
        harm in ("deletes", "irreversible")
        or "destructive" in tiers
        or ("irreversible" in tiers and harm != "irreversible_send")
        or (not tiers and (tier == "outward" or harm == "irreversible_send"))
    )


def admin_frame_of(dept: m.Department | None) -> Mapping[str, Any] | None:
    """The department's frame when it is closed -- the admin's, whose limit
    rules are locked (`admin_rule_ids`); None otherwise. Any closed frame
    counts: locking more raises less (fail closed)."""
    if dept is None:
        return None
    frame = dict(dept.frame or {})
    return frame if _closed(frame) else None


async def internal_domains(db: AsyncSession, *, tenant_id: uuid.UUID) -> list[str]:
    """The e-mail domains of the tenant's members, sorted, without public
    mail providers (`addresses.is_free_mail`): what "nur interne Empfänger"
    means."""
    domain = func.lower(func.split_part(m.OrgMember.email, "@", 2))
    rows = (
        await db.execute(
            select(domain)
            .where(
                m.OrgMember.tenant_id == tenant_id,
                m.OrgMember.deleted_at.is_(None),
                m.OrgMember.email.is_not(None),
            )
            .distinct()
        )
    ).scalars()
    return sorted(
        {d.strip() for d in rows if isinstance(d, str) and d.strip() and not is_free_mail(d)}
    )


# -- the admin's rows ------------------------------------------------------------


def _frame_tools(frame: Mapping[str, Any] | None) -> Mapping[str, Any]:
    tools = (frame or {}).get("tools")
    return tools if isinstance(tools, Mapping) else {}


def _closed(frame: Mapping[str, Any] | None) -> bool:
    return frame is not None and pdp.frame_is_closed(dict(frame))


def admin_rows(admin_frame: Mapping[str, Any] | None) -> list[AdminRow]:
    """The locked rows of a closed (personal) frame, in connection order;
    none for no frame or an open one. See the module docstring for `note`."""
    if not _closed(admin_frame):
        return []
    rows: list[AdminRow] = []
    for key, raw in sorted(_frame_tools(admin_frame).items()):
        policy = pdp.ToolPolicy.from_json(raw if isinstance(raw, dict) else None)
        if not policy.enabled:
            rows.append(AdminRow(key, None, None, "never", "off"))
            continue
        if not policy.read:
            rows.append(AdminRow(key, None, "read", "never", "no_read"))
        if not policy.modify:
            rows.append(AdminRow(key, None, "change", "never", "no_change"))
        if policy.only is not None:
            rows.append(AdminRow(key, None, None, "never", "only:" + ",".join(sorted(policy.only))))
        if policy.approval_eur is not None:
            rows.append(
                AdminRow(key, None, None, "approval", f"approval_from_eur:{policy.approval_eur}")
            )
        for action in sorted(policy.approval_actions):
            if action in pdp.RIGHTS:
                kind: ActionKind = "read" if action == "read" else "change"
                rows.append(AdminRow(key, None, kind, "approval", "approval"))
            else:
                rows.append(AdminRow(key, action, None, "approval", "approval"))
        if policy.conditions:
            rows.append(AdminRow(key, None, None, "approval", "condition"))
        for lim in policy.limits:
            tool = lim.tools[0] if len(lim.tools) == 1 else None
            rows.append(AdminRow(key, tool, None, "never", f"limit:{lim.max}/{lim.per}"))
    return rows


def admin_rule_ids(gs: GuardrailSet, admin_frame: Mapping[str, Any] | None) -> frozenset[str]:
    """The rules that are the admin's: migrated limit rules a closed frame's
    limits were copied into (module docstring)."""
    if not _closed(admin_frame):
        return frozenset()
    windows: set[tuple[str, str, str]] = set()
    for key, raw in _frame_tools(admin_frame).items():
        policy = pdp.ToolPolicy.from_json(raw if isinstance(raw, dict) else None)
        for lim in policy.limits:
            windows.add((str(key), lim.key, lim.per))
    found: set[str] = set()
    for rule in gs.rules:
        if rule.origin != "migrated" or rule.limit is None or rule.scope.connection is None:
            continue
        tools = rule.limit.tools or ([rule.scope.tool] if rule.scope.tool else [])
        window = (rule.scope.connection, "/".join(sorted(tools)), rule.limit.per)
        if window in windows:
            found.add(rule.id)
    return frozenset(found)
