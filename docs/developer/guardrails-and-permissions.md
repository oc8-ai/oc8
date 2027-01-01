# Guardrails & Permissions

What an agent may do is decided by **its own rules** ("Was darf er?" in the
UI): per action *on its own* (`auto`), *with approval* (`approval`) or
*never* (`never`), plus a basic setting and conditions on the call's values.
Rules are stored on the agent, versioned and published with it, and enforced
before every connection call by one deterministic evaluator. No model sits
in the enforcement path.

This page covers the rule model and its enforcement first, then the capa
`guardrails/` files, which no longer decide anything for an agent directly.
The user-facing side is described in
[Governance and approvals](../user/governance-and-approvals.md#what-may-this-agent-do-was-darf-er).

## The rule model

The code lives in `backend/src/oc8/guardrails/`; `model.py` holds the
types. An agent's `guardrails` column (and the same key in every version
payload) is a `GuardrailSet`:

```json
{
  "schema_version": 1,
  "basic": "ausgewogen",
  "rules": [
    {
      "id": "r-invoices",
      "scope": {"connection": "odoo", "tool": "send_invoice"},
      "state": "approval",
      "conditions": [
        {
          "field": {"source": "capa", "key": "value_eur"},
          "type": "number",
          "op": "lte",
          "value": 5000,
          "then": "auto"
        }
      ],
      "text": "Rechnungen bis 5.000 € selbstständig, darüber fragen",
      "understood_as": "Rechnung senden: bis 5.000 € selbstständig, sonst mit Freigabe",
      "accepted": true,
      "origin": "user"
    },
    {
      "id": "r-cap",
      "scope": {"connection": "email"},
      "state": null,
      "limit": {"max": 50, "per": "day", "tools": ["send_mail"]},
      "accepted": true
    }
  ]
}
```

- **`basic`**: `vorsichtig`, `ausgewogen` (the default for a new agent) or
  `selbststaendig`. It decides every call no rule decides, by risk tier:

  | `basic` | read | write | outward | destructive / irreversible |
  |---------|------|-------|---------|----------------------------|
  | `vorsichtig` | auto | approval | approval | approval |
  | `ausgewogen` | auto | auto | approval | approval |
  | `selbststaendig` | auto | auto | auto | approval |

- **`scope`**: a `connection`, a `tool` of it, a `kind` (`read`, `change`,
  `write`, `outward`, `delete`), a connection with a kind, or nothing (every
  action). `except_tools` leaves tools out of a whole-connection scope.
- **`state`**: the base state; `null` inherits from the wider scope, so
  conditions or a limit must say something.
- **`conditions`**: `field` + `type` + `op` + `value`, and the state
  (`then`) when it matches. Field types and their comparisons are in
  `OPS_BY_TYPE` (`UI_OPS_BY_TYPE` is the subset the form offers).
- **`limit`**: a usage cap `max` per `day` or `hour`, optionally over a
  subset of `tools`. Limits on a kind or on every action are not supported
  (the check marks them uncheckable).
- **`origin`**: `user`, `copilot`, `migrated`, `approval_card` or
  `learned`. `migrated`, `approval_card` and `learned` are reserved
  (`validate._RESERVED_ORIGINS`): `approval_card` for the "Immer erlauben"
  path (`card_rule.py`), `learned` for an accepted rule suggestion
  (`learned_rule.py`, see [Learning from approvals](#learning-from-approvals));
  `validate.parse_for_save` refuses a reserved origin on a new or changed
  rule. Agent copies keep `user`, `copilot`, `approval_card` and `learned`
  rules (`save._COPIED_ORIGINS`).
- **`yields_to_conditions`**: set on rules from an approval card, so they
  never lift a condition. **`risk_acknowledged`**: the only way a delete or
  irreversible action can be `auto`, on a single tool row.
- A rule with only `text` is what a person typed before it was understood:
  valid, never in effect.

`parse_guardrails(raw, strict=True)` is for writes and raises on anything
invalid. `strict=False` is for reading what is stored and never raises:
invalid rules are dropped (a `never` among them is kept as an unconditional
`never`), and the set is marked `broken`, which needs approval for every
call, reads included, unless a kept `never` applies. `rule_hash` covers only
what a rule does, not its text or acceptance.

### Where condition fields come from

oc8 only offers fields it can check (`catalog.py`, `facts.py`):

1. **Capa-declared fields first**: the capa's `guardrail_attributes`, and
   the amount (`capa:value_eur`, "Betrag (€)") where the connection declares
   a `value_spec`. This is the main way a capa makes its tools governable by
   content; see [Manifest Reference](manifest-reference.md).
2. **The call's own arguments**, from the tool's input schema (top-level
   string, number, integer, boolean and enum properties), when a listing is
   at hand.

`call_facts` resolves every field a set names, once per call. A field that
does not apply to the tool never matches. A field that applies but has no
readable value is **doubt**: a condition in doubt that would loosen counts
as not matched, one that would tighten counts as matched. Address values are
compared as lowercase ASCII addr-specs (`addresses.py`, `compare.py`);
anything else about an address is doubt.

### The recipients field

On a tool whose capa declares its recipient paths, the catalog also offers
"Empfänger (alle)": `FieldRef(source="recipients")` with the op
`all_in_domains` (`type` `"text"`; the two only ever appear together). Its
value is a non-empty list of at most `MAX_DOMAINS` (50) distinct lowercase
ASCII domains. `recipients.py` is the one reader for the condition and for
the learning signal (`recipient_read`); it keeps domains, never addresses.

- **Capa-declared `recipient_fields` (ruling R1).** A capa lists, per tool,
  every argument that can carry an address, in its `tool_pack.toml` (see
  [Manifest Reference](manifest-reference.md#recipient_fields-which-arguments-carry-an-address)).
  Core reads them live from the manifest (`recipient_fields_spec`). A path
  is dotted and maps over lists (`message.toRecipients.emailAddress.address`).
  `[]` says the tool reaches nobody.
- **Undeclared means unknown.** A tool the capa leaves out, and every tool of
  a connection without the table (generic MCP connections included), is
  undeclared. The catalog does not offer the field there, the interpreter
  refuses it, no domains suggestion is made, and a loosening domain
  condition is doubt: it never lets a call run on its own. A *tightening*
  one holds an undeclared tool, except that an undeclared tool with
  `right=read` is not applicable (ruling R1c: a read cannot send, and an
  unclassified tool resolves to write, so it is still held).
- **No other address may hide (R1).** On a declared tool the read is unclear
  (doubt) when any other string of the arguments looks like an address, or a
  key does, at any depth. **Free text is ignored (R1b):** a string that is
  itself the value of `body`, `content`, `text`, `html`, `message`,
  `subject` or `note` is skipped, because signatures and quoted mail would
  hold every call; an address there is not a recipient. An object or list
  under such a name is still scanned. Also unclear: an address that does not
  parse, a `+tag`, `%` or `!` routing local part, a value that is not a
  string or list of strings, and nesting deeper than `facts._MAX_DEPTH`.
- **Semantics.** Loosening (`then` loosens): matches only when every
  recipient's domain *equals* one of the set; a subdomain never matches, so a
  rule written for `partner.de` does not open `mail.partner.de`. Tightening:
  matches when any recipient is at, or below, one of the domains (the same as
  `ends_with "@dom"`). Doubt (an unclear recipient, no recipient, an
  unreadable value, more than `MAX_DOMAINS` recipient domains in one call)
  never loosens.
- **Interpreter.** The rule interpreter puts into a loosening domain set
  (`evaluate.condition_loosens`) only domains the person named in the text;
  an unnamed internal domain is taken only into a tightening one.
- **Parity.** A held card carries the term `guardrail["recipients"]`; the
  engine, `/tool`, the held re-run and the gateway read the declared fields
  through the same `declared_recipient_fields`. `test_guardrail_runtime_parity`
  covers it.

### Record lookups

`FieldRef.source = "record"` is a value read from the record the call is
about, for example "send invoice 123" judged by the invoice's total. The
rule stores a `CheckPath`: the read tool, the arguments taken from the call
(the record id) and the field of the response to compare. It is found once,
at setup, and is part of the rule hash; editing it is a new rule version and
a new test. No model runs at run time.

- **Where the field list comes from.** Odoo, through the capa's
  `record_lookup` seam (Odoo capa 1.12.0; reinstall or upgrade the capa to
  get record fields on an existing connection), and connections whose schema
  lists record fields. Other capas refuse record conditions until they
  declare a seam. A generic connection without a listed schema shows "not
  available". On a generic connection the record a check path reads is
  paired with the action's record by argument name only; the UI asks the
  person to confirm.
- **Setup reads** (`setup_read.py`, `setup_audit.py`) run on the agent's own
  connection with `SETUP_TIMEOUT_S` = 10 s, under the identity its runs use:
  the launch environment comes from `runtime_env.run_mcp_env` for a run
  that acts for nobody (a fixed access, the login the department chose, the
  row's copied login, the organisation's single login). An agent whose
  access is "user" (each person's own login) has no one identity to test
  with: the read is refused as `personal_login`. The picker gets field names and
  types, and only the chosen field's value; examples are shown by id, never
  by label. For somebody who may not see the record nothing is read, and the
  answer is `no_data_access` whichever record they name: field names then come
  from the capa's schema resource only, or the person types the field. Test evidence (the compared value) goes only to people who may
  edit the agent. Every setup read is audited (`agent.guardrail_setup_read`:
  who, connection, tool, entity, field; never values nor the example id), and a
  retest as `agent.guardrail_rule.retested`. Setup reads are rate-limited
  per agent: `SETUP_READS_PER_WINDOW` = 20 per `SETUP_READ_WINDOW_S` = 60 s,
  one budget shared by every API process (a Redis sliding window,
  `oc8:setup_reads:{tenant_id}:{agent_id}`); when Redis fails, each process
  falls back to a window of its own, still limited.
- **Testing.** A record rule waits in `test_pending` until a real record
  proves the path (`agent.guardrail_rule.tested`). A check path whose record
  type comes from each call ("entity from call") is tested on the record
  type the person names with the retest ("Datensatz-Art", `entity`, kept on
  the status row beside the example id, editors only). Each passed test adds
  its entity to the row's `tested_entities` (evidence items carry `entity`);
  a rule edit (a new hash) starts over. Without one the test fails as
  `entity_from_call` and the rule stays out of effect. The "how" shown to
  editors ends with "gilt nur für die getesteten Datensatz-Arten: ...".
- **Tested-entity scope** (`lookup.planned`, every runtime alike: engine,
  isolated `/tool`, held re-run, gateway). A check path that takes its
  entity from the call is read only on a call whose entity is one of the
  rule's `tested_entities`; when rules share the check path, each of them
  must have tested it. On any other entity (or none) nothing is read and
  the field is doubt: a loosening condition does not match, a tightening
  one holds. Residual risk: a field of the same name may mean something
  else on another tested entity too; when that matters, pin the entity
  (`fixed` plus `call_guard`).
- **Run time** (`lookup.py`). Per call, one read per distinct request,
  before `authorize`, on the agent's own connection and only for rules in
  effect: `LOOKUP_TIMEOUT_S` = 4 s per read, `LOOKUP_BUDGET_S` = 8 s per call,
  `MAX_LOOKUPS_PER_CALL` = 3. Reads count against usage limits on the read
  tool. Every failure is doubt (never loosens). Nothing a lookup reads goes
  to the model; `audit_lookups` writes one `agent.guardrail.lookup` event per
  lookup (read tool, record id, rule ids, status, duration, and the compared
  value only when the read succeeded).
- **TOCTOU residual risk (owner decision).** oc8 reads the record once,
  immediately before the call, and checks that the response is the
  requested record (`response_id`). It does not read again right before
  dispatching, so the far system can still change the field in between (a
  window of the gate time plus at most `LOOKUP_BUDGET_S` = 8 s). A rule that
  must hold against concurrent edits needs the target system's own
  permissions as the backstop.
- Odoo record values show as plain numbers, not as currency.

#### Known limits

- A tightening record condition does not fire when the call's `call_guard`
  value differs from the check path's: for example a differently spelled
  entity on a generic connection whose far system accepts both spellings.
  The lookup is then not for this call, so the condition does not apply.
  Odoo model names are exact, so Odoo is not affected.

### Own actions

`RuleScope.own_action` names an action the person defines: one exact call
signature on a generic tool (`OwnAction` in `GuardrailSet.own_actions`),
found once at setup and checked against the tool's schema
(`match_not_in_schema`); it is not tested on a real call. Its id derives from the
signature, so editing it makes a new id. It is the most specific scope
(5, above a tool at 4). The evaluator matches the call's signature exactly;
a call that merely looks similar is not that own action.

An own-action "Nie" is not a robust ban: a slightly different call shape is
not that own action. For a real ban, use "Nie" on the tool or the
connection.

Rollback to 0.66.0 or earlier (no earlier release knows `own_actions`):
those releases do not know the stored key `own_actions` (in
`agent.guardrails`, and in `guardrails` of `agent_version.payload` and
`agent_test_suite_run.payload`). They read a set that has it as broken:
every call needs approval, and a `never` rule needs approval instead of
refusing. Optional pre-rollback strip, for operators who want them to keep
their other rules:

```sql
UPDATE agent SET guardrails = guardrails - 'own_actions' WHERE guardrails ? 'own_actions';
UPDATE agent_version SET payload = payload #- '{guardrails,own_actions}' WHERE payload->'guardrails' ? 'own_actions';
UPDATE agent_test_suite_run SET payload = payload #- '{guardrails,own_actions}' WHERE payload->'guardrails' ? 'own_actions';
```

After the strip, a rule scoped to an own action stays behind and floors its
whole generic tool on 0.65: a "Nie" rule refuses every call of that tool,
any other rule holds every call for approval. Stripping the payloads changes
the content their stored `payload_hash` was computed from, so suite-gate
matches break; that is the stricter outcome.

## Statuses

A rule takes effect only when it is `accepted` **and** its status row in
`agent_guardrail_rule_status` (keyed by agent, rule id and `rule_hash`) is
`checkable`. Until then it counts strictly: `never` if it says never
anywhere, otherwise `approval`. `status.py`:

- `check_rule` is deterministic and has no model. `uncheckable` reasons:
  `stage_not_available`, `unknown_tool`, `limit_scope_unsupported`,
  `kind_not_of_tool` (the rule names an action and a kind that no call of it has, whatever its
  arguments),
  `field_not_offered` (any condition's field is not one the scope offers).
  `pending` while the catalog or the tool schema is not known.
- Saving never waits: `upsert_statuses` writes a row at once, and
  `schedule_refresh` runs `refresh_statuses` after the commit. It reads
  text-only rules (`instant.parse_instant`, else the interpreter
  `copilot.guardrail_interpret.interpret_rule_text`, 10 s timeout), stores
  the proposal as `interpretation`, and checks every rule not yet
  `checkable`.
- An accepted rule of the **published** version whose check passes later
  gets `effective_since` and an `agent.guardrail_rule.took_effect` audit
  event, without a republish.

Audit events: `agent.guardrails.updated`, `agent.guardrails.set` (Oscar),
`agent.guardrails.rule_from_approval`, `agent.guardrail_rule.took_effect`.

## The evaluator

`evaluate.py` is pure (no database, no I/O). Precedence:

1. `never` always wins, from any applicable rule, in effect or not.
2. The most specific rule wins: own action 5, tool 4, connection with kind 3, connection
   or kind 2, every action 1, the basic setting 0.
3. A matched condition beats a base state of the same or a narrower scope.
4. A broader matched condition against a narrower row's explicit state: the
   stricter wins.
5. Equal specificity goes to the stricter state; ties are broken
   deterministically (source, then rule id), never by rule order.
6. Doubt never loosens (see above). A rule not in effect that could tighten
   floors the result at `approval` (or `never`) at any specificity; one that
   could only loosen counts as `approval` at its own specificity.

On a destructive or irreversible call no rule says `auto` unless it is a
tool row with `risk_acknowledged`; the basic setting never does.

A `recipients` condition is evaluated by `compare.py` from `CallFacts.recipients`
(see "The recipients field"); doubt never loosens it.

`floor_verdict` is the outer floor no rule loosens: a closed (personal)
admin frame and the active skills' `value_threshold`s. `combine` takes the
stricter of rules and floor.

### Layers at run time

`runtime.py` is the only place a runtime asks. `load_guardrail_context`
builds a `GuardrailContext` once per run (or held-call resolution): the
rules of the run's **pinned, published** payload (`legacy.guardrails_of`
converts a payload from before rules), the status row per rule whose hash
matches that payload, the admin floor, the assignment, and the tenant's
time zone for date comparisons. Then, outermost first:

1. **Assignment** (`assigned_policies`): which connections the agent has.
   A shared department frame is not a ceiling any more; a connection it
   switched off stays off for every agent. A personal department's closed
   frame is still intersected.
2. **The rules** (`evaluate_rules`), the basic setting included.
3. **The floor** (`floor_verdict`), and the closed frame's usage limits
   (`usage_limits`).

### Runtime parity

The in-process engine (`agent/engine.py`, through the harness's
`b_authorize` stage), the isolated runtime (`api/v1/internal_agent.py`, its
`/tool` and its held-call re-run) and the tool gateway
(`api/mcp_gateway.py`) all decide, offer and count through
`decide_connection_call`, `offers` and `usage_limits`. Control tools that no
rule decides use `basic_posture`, so the gateway applies the basic setting
too. `tests/agent/test_guardrail_runtime_parity.py` runs the same agent
through each path and asserts the same effect, offer and usage limit. Any
new runtime path must go through `runtime.py` and be added there. Record lookups
(`resolve_record_facts`) run in every one of these paths before `authorize`,
and the parity test covers a record rule and an own action too.

## Confirmation grants

A person's confirmation of a connection (`connections/confirmation.py`)
stores the rules it was given on as the grant's `rules` part. It keeps
holding while the rules are at least as strict (`authz/tightening.py`,
`guardrails/tightening.py`); anyone but the confirming person making them
looser breaks it. The grant judges **rule content only**: both sides are
evaluated as if every accepted rule were in effect, so a status flip (a
check passing later) is not an edit and never breaks a confirmation.
Anything it cannot prove counts as looser.

## Learning from approvals

oc8 suggests a rule when people keep approving the same held call. A
suggestion is **never applied by itself**: only a person who may edit the
agent (`card_rule.may_edit_agent`) accepts it, through the same checks as a
hand-made rule. There are no tightening suggestions, and no model (LLM)
takes part in finding a pattern.

### Signals

`learning/rule_signals.py` writes one `agent_rule_signal` row per decision
on a held call's card: the action (`ActionKey`: agent, connection, tool, own
action, tier), approved or rejected, who and when, the kind of hold (`plain`
or `condition`), and the **one** value the call was compared on
(`payload["guardrail"]["compared"]`), never another argument or record
value.

- **When:** after the decision commits, in the background
  (`learning.background.after_commit`), on a session of its own, never in the
  decision's transaction or a SAVEPOINT of it. A rolled-back decision
  records nothing; a failure is logged and never raised into the decision.
- **Switch:** nothing is recorded while `agent.learn_from_outcomes` or the
  tenant's `learn_from_outcomes` setting is off (`calls.learning_switched_on`),
  for the tenant's Assistant, or for a deleted agent. Rehearsals and
  temporary chats teach nothing (`outcomes.teaches`).
- **Not a signal:**
  - a decision a personal "Immer erlauben" rule made (`via="always_allow"`);
  - a decision made through Oscar (`via="copilot"`): the model must
    not manufacture the evidence that loosens rules;
  - the person's stage of a call a department decides afterwards (only the
    final stage counts, once per root card);
  - expired cards, flow approvals, decisions, budget incidents and any other
    card that is not a held call (`tool_send`);
  - core tools without a connection;
  - the read, delete and irreversible tiers (`LEARNED_TIERS` is `write` and
    `outward` only);
  - a tool that deletes or cannot be undone, at whatever tier the call was
    (`catalog.deletes_or_irreversible`: the config's destructive or
    irreversible tools, or a `destructiveHint`), or that the runtimes can
    tier so (`catalog.tool_tiers` holds a tier of `NO_SUGGESTION_TIERS`);
  - an outward call while `catalog.tool_tiers` is empty (a cold listing, or
    one without the tool): outward ranks above destructive, so only a warm
    listing shows a `destructiveHint` (`catalog.tiers_refuse_suggestion`);
  - holds a suggestion must not route around: doubt, a strict basic
    setting's hold, an admin limit, a skill threshold, the risk floor, a
    broken set, a web host's ask. Only plain holds (`LEARNABLE_SOURCES`:
    `card_rule.ELIGIBLE_SOURCES` plus `own_action`) and a condition count;
  - a call that is several own actions at once;
  - a card held under older rules (see the marker below).
- **Values:** a condition hold keeps its rule and value only when the
  condition is the person's own bound on that value that a suggestion may
  raise (`raise_targets`). Only a positive, finite value is kept. On a card
  whose message was edited before approval, the value is kept only for an
  argument no edit may change (`approval_resume.EDITABLE_KEYS`).
- **Retention:** signals older than `rule_patterns.SIGNAL_RETENTION` (90
  days) are pruned in the daily learning housekeeping
  (`rule_signals.prune_rule_signals`, from `learning.archive`).

### The marker

`learned_rule.action_marker` fingerprints everything that bears on one
action: the basic setting, whether the set is broken, every rule that could
apply to it (its hash and acceptance) and the own action's signature. A
signal is recorded only when the marker of the run's **pinned** version
equals the marker of the **published** rules, and the patterns count only
signals under the published marker. A publish that changes the action
starts the count afresh; a draft save resets nothing. No pinned or
published version means no signal (fail closed).

### Tables

Migration **0174** (`0174_rule_suggestions.py`) adds `agent_rule_signal`
and `agent_rule_suggestion`, both tenant-isolated like `run_outcome` (RLS
policy `tenant_isolation`, grants to `oc8_app`). The partial unique index
`ux_agent_rule_suggestion_open` keeps at most one `open` suggestion per
agent, connection, tool, own action and tier; `refresh_suggestion` also
takes a transaction advisory lock on the action, so two decisions
committing at once leave one open row. A suggestion is `open`, `accepted`,
`declined` or `superseded`. Suggestions never become memory lessons.

### Patterns and thresholds

`learning/rule_patterns.py` holds the thresholds as constants:

- **Pattern 1, "always approved":** at least `PATTERN1_MIN_APPROVALS` (5)
  approvals within `PATTERN1_WINDOW` (30 days) and no rejection there. It
  suggests `auto`.
- **Pattern 2, "up to X":** at least `PATTERN2_MIN_APPROVALS` (3) approvals
  with a positive value within `PATTERN2_WINDOW` (90 days). The bound is the
  highest approved value rounded down to two significant digits (1,940 →
  1,900) and strictly below the lowest rejected value; a rejection below the
  highest approved value makes the pattern ambiguous, and nothing is
  suggested. Pattern 2 wins when both fit.
- **Pattern 3, "domains":** a domain is proposed when it appears in at least
  `PATTERN3_MIN_APPROVALS` (5) approvals within `PATTERN3_WINDOW` (30 days)
  under the current marker, counting only approvals of **plain** holds whose
  every recipient's domain lies outside R, the set of every domain of a
  rejection in the window. A domain in R is never proposed. Several domains
  can be proposed together when each reaches the threshold on its own. It
  suggests `auto` for calls whose every recipient is in the set.
  - **Fail closed:** a rejection in the window whose `recipient_domains` is
    not a clear domain set (unclear, or none) blocks pattern 3 for the
    action. An unclear approval counts for no domain.
  - **Never proposed:** free mail (`addresses.is_free_mail`), the tenant's
    internal domains (`catalog.internal_domains`), a tool that deletes, and
    any tool whose capa declares no `recipient_fields`.
  - **Precedence:** up to > domains > always. Declines are per pattern: a
    declined domains suggestion never blocks the others, and a declined or
    removed domain is never proposed again. Declining a union declines only
    its new domains, not the accepted ones it kept. No "always" is offered on a
    recipient-bearing action (`DomainContext.recipient_bearing`): a declared
    non-empty `recipient_fields`, or an undeclared tool whose schema has a
    recipient-named field, or an outward key on a cold listing.
  - **Union:** after an accept, a later suggestion proposes the learned
    rule's accepted domains minus any now in R, plus the new ones. The
    never-proposed filters (declined, free mail, internal) apply to the new
    domains only, so an accepted domain the person chose stays. It is
    offered only when at least one is new and the union lists at most `recipients.MAX_DOMAINS` (50) domains.
- **Declines:** a declined suggestion is kept with its pattern and bound
  (`rule_patterns.blocked`) and not offered again, except an "up to" whose
  bound differs from the declined one by at least `REOFFER_FACTOR` (2).

`learning/rule_suggestions.py` keeps the row in step: `refresh_suggestion`
after each new signal (in the signal job, in a SAVEPOINT) and
`after_publish` at every publish (in the publish's transaction, in a
SAVEPOINT; a failure never fails the publish). It makes no suggestion, and
supersedes an open one, when the tool deletes or cannot be undone, the key
is outward and `tool_tiers` is empty (`tiers_refuse_suggestion`), the
published set is broken, no pattern fits or it no longer fits the rules
(`suggestion_fits`), an own action's tool is not at the key's tier (an
own-action scope carries no kind), a decline blocks it, or an accepted
suggestion on the same marker still waits to be published. Fresher evidence
is written only to a row still open. A refresh racing a publish that has not
committed yet can open a row on the old marker; the accept re-reads the
marker and refuses it as `stale`. While learning
is switched off, open suggestions are hidden on read, not superseded:
switching it back on restores them.

### The learned rule

`learned_rule.learned_rule` builds the rule: a stable id per action and tier
(a later suggestion replaces the earlier learned rule), scope `{connection,
tool, kind: tier}` (or the own action itself), `state="auto"`, for "up to X"
one condition `value > X → approval` on the compared field (the bound a
plain JSON number), `accepted`, origin `learned`, `yields_to_conditions`, no
`risk_acknowledged`. So it never lifts anything stricter: a matched
condition of another rule still holds, a `write` rule never lets the same
tool's outward calls run, the risk floor still holds deletes, and a `never`
and the admin floor win.

A domains rule (`learned_rule(..., domains=)`) has one condition
`{field: {source: recipients}, type: text, op: all_in_domains, value:
<sorted domains>, then: auto}`, `state=None`, and the same scope, id and
origin. Calls to other recipients are decided by the other rules and the basic
setting exactly as before. "Domains ändern" can only remove: the result must
be a non-empty subset of the proposal (`domains_invalid` otherwise), and
removed domains are recorded as declined.

**Decision 5, raising a bound.** When the held calls were held by the
person's own number condition (`gt`/`gte` → approval) on the compared
value, on an accepted rule scoped exactly to the action and not
admin-locked, the suggestion raises that bound (old → new) instead of adding
a rule (`raise_targets`, `with_raised_bound`). A tool rule qualifies when
its `kind` is the key's tier, or when it has no kind and the tool is only
ever called at that one tier (`tool_tiers == {tier}`). A kindless rule on a
tool called at several tiers is never raised, and no suggestion is made on
that action at all. A raised `migrated` or `approval_card` rule becomes
`user`, as a hand edit makes it.

### Accepting and declining

`accept_suggestion` and `decline_suggestion` (`POST
/api/v1/agents/{id}/rule-suggestions/{sid}/accept` and `/decline`; `GET
/api/v1/agents/{id}/rule-suggestions` lists the open ones) lock the agent
row first, then the suggestion. Accepting needs:

- the suggestion still `open`, learning on, and still fitting (the
  published marker is the row's, the tool's tiers unchanged in the ways
  that matter, and for an outward row a warm listing: an empty `tool_tiers`
  is refused). Otherwise the row is superseded and the accept refused as
  `stale`; the route commits that supersede before answering 409;
- for an `outward` suggestion, the person's tick ("Der Agent schickt das
  dann ohne Rückfrage nach außen.", request flag `acknowledgeOutward`). The
  tick gates the accept only and is **never** stored as
  `risk_acknowledged`; outward rules set by hand are unchanged;
- a changed bound ("Grenze ändern") only on an "up to": any positive number
  of at most `MAX_BOUND_DIGITS` (28) integer digits, above the suggested one
  too, sent as an exact decimal string. An accept that would change nothing
  is refused (`bound_invalid`).

**Irreversible-send exception (decision 4).** `catalog.tool_harm` sorts every
tool into `deletes`, `irreversible_send` (named in both `irreversible_tools`
and `outward_tools`, not deleting), `irreversible` or `none`. `domains`
suggestions are allowed on `none` and `irreversible_send`; `always` and
`up_to` keep the old gate, so never on any irreversible tool, and nothing
is ever suggested on a deleting tool. On an irreversible-send tool only
pattern 3 runs (`DomainContext.domains_only`), but its signals are recorded.
The accept replaces the outward tick by the stronger
`acknowledgeIrreversible` ("Der Agent schickt E-Mails an diese Domains dann
ohne Rückfrage — das kann nicht zurückgeholt werden."); without it the
accept is refused as `irreversible_not_acknowledged`. The rule is then
stored with `risk_acknowledged=True` (what a hand-made tool row on such a
tool needs), and runs inside its domains while other recipients hold. The
tool's class is re-read at accept; a changed class supersedes the row as
`stale`.

**Fail-closed rules.** A malformed `destructive_tools` or `irreversible_tools`
config (not a list) counts as deleting. A cold listing refuses a domains
suggestion on an irreversible-send tool whatever the tier. A malformed
`recipient_fields` table is ignored with a warning, so every tool is
undeclared and nothing loosens. A signal that carries both domains and
`unclear` counts for no domain as an approval, and as a rejection it blocks
pattern 3.

The write is its own path, not a save (`parse_for_save` refuses `learned`),
with the save's checks: a converted, readable working copy, no other rule
of the person's naming the action (`rule_exists`), the raised rule
unchanged, then the rule's strict parse, `rule_misfits`,
`own_action_problems`, `validate_for_agent` and `status.upsert_statuses`.
The row is marked `accepted` (rule id and hash, `published=False`) and
flushed before any publish; `after_publish` is the only writer of
`published=True`. When the working copy had no other unpublished change and
the person may publish (`agent_version:publish`), the version is published
as the owner's change (`card_rule.publish_owners_change`, note "Vorschlag
aus Freigaben"), which also breaks another person's confirmation the rules
loosen. Otherwise the rule waits in the working copy and the suggestion
reads "noch nicht veröffentlicht".

### Surfaces

- **Agent page:** the banner in "Was darf er?" (`rule-suggestion.tsx`),
  with "Übernehmen", "Grenze ändern" and "Nein, nicht vorschlagen".
- **Approval card and inbox:** `held-call-card.tsx` and `ApprovalPane`
  carry the suggestion the card reached (`ApprovalDTO.ruleSuggestion`, from
  `api/v1/rule_suggestions.suggestion_offers`), for editors of the agent, in place
  of "Immer erlauben".
- **Oscar:** `copilot.guardrail_rules.copilot_suggestion_lines` gives the
  model one read-only line per open suggestion, to editors only, with no
  names, no ids and no values. Oscar can never write `learned`.
- **Notification and Telegram:** a new suggestion notifies the agent's
  editors (kind `agent_rule_suggested`, once per window) and is announced
  live (`agent.rule_suggestion`, ids only). Telegram approval messages to an
  editor carry a hint and a link to the agent (`channels.dispatch`,
  `telegram_approvals` capa 1.4.0), never a button.
- **Approver names (ruling G6):** shown when the viewer holds `member:view`
  tenant-wide or the approver belongs to the agent's department; the
  viewer's own approvals read "du"; everyone else is summed into "weitere
  (n×)".

### Runtime terms and parity

A held call's card stores the learning terms in `payload["guardrail"]`
(`runtime.py`): `compared` (the field and value the deciding rule compared)
and `own_actions` (the own actions the call matched). The engine, the
isolated runtime's `/tool`, the held re-run and the tool gateway store the
same terms; the gateway and held re-run cards now also carry `risk_tier`,
`connection_id` and `guardrail` like the engine's, so "Immer erlauben" is
offered on them alike. `tests/agent/test_guardrail_runtime_parity.py`
covers it.

### Audit

- `agent.guardrails.suggestion_created` (by the system) and
  `agent.guardrails.suggestion_superseded` (`reason` `evidence` or
  `rules_changed`), from `rule_suggestions.py`;
- `agent.guardrails.suggestion_accepted` and
  `agent.guardrails.suggestion_declined`, from `learned_rule.py`, by the
  person.

They carry no member names, no compared values and no record data. Only the
accepted event names a bound or domains: those of the rule the person made.
The other three name neither, as they come from what the runs read. Setup reads keep their own
event, `agent.guardrail_setup_read` (`setup_audit.SETUP_READ_AUDIT`).

### Known limits

- A learned "up to" rule runs **without its bound** when the compared field
  does not apply to a call (the condition is skipped), the same as a
  hand-made rule with that condition.
- A kindless rule raised in place on a single-tier tool stays raised if the
  tool later gains a second tier (a rare catalog change). A publish then
  blocks further raises of it.
- No suggestion is made for tools that delete or cannot be undone, or for a
  kindless rule on a mixed-tier tool. While a tool's annotations are unknown
  (a cold listing gives empty `tool_tiers`), nothing is raised in place and
  outward calls give no signal, suggestion or accept; write-tier calls still
  get kind-scoped suggestions. Outward suggestions appear only once the
  connection's listing is warm in that process.
- Decisions made through Oscar are not counted.
- A decided card older than the newest 100 cards of its status
  (`approvals.repo.DEFAULT_LIMIT`) cannot show the suggestion its decision
  reached; the agent-page banner still does.
- A visible approver who was soft-deleted keeps their name on suggestions
  (history, as in the audit).
- A stale `last_token_role` can keep lesson notices for a demoted SSO user until
  their next login, and the hint on a messenger for 30 days after they were last
  here (`authz.off_request`). Accepting re-checks the rights.

## The instant parser and its shared fixture

`instant.parse_instant` reads the shapes people type most (amounts and
ranges, recipient domains, "höchstens N pro Tag", the plain state words) in
German and English; anything else returns `None` and goes to the
interpreter. The browser runs a port, `frontend/src/lib/guardrail-instant-parse.ts`.

Both parsers must pass the same vectors,
`backend/tests/guardrails/fixtures/instant_parse_cases.json` (read by
`backend/tests/guardrails/test_instant.py` and
`frontend/src/lib/guardrail-instant-parse.test.ts` from the same file).
Change the grammar in both, and add a case to the fixture, never to one
side only. The parser is deliberately conservative: every word outside the
recognised shape must be on an allowlist, so a word that might restrict or
narrow sends the text to the interpreter instead of being dropped.

## Migrations

- **0163** (`0163_guardrail_rules.py`) adds `agent.guardrails` (versioned
  with the agent) and `agent_guardrail_rule_status`.
- **0164** (`0164_guardrail_rules_backfill.py`) converts every agent's old
  settings (department frame, narrowing, thresholds, conditions, `only`
  lists, usage limits, autonomy and `b5_grants`, its own
  `approval_value_eur`) into rules that are at least as strict
  (`legacy.rules_from_legacy`), for the agent row, every version payload
  and every test-suite payload, and recomputes their hashes. Each migrated
  rule is accepted and `checkable`.
- **0165** (`0165_guardrail_legacy_strip.py`) reduces the narrowing to
  assignment and drops `autonomy` and `b5_grants`, after a backup of every
  changed row into `agent_guardrail_legacy`. It also adds the `rules` part
  to every confirmation stamp. **Never prune `agent_guardrail_legacy`**:
  confirmation fingerprints read old rows through `legacy_view`, and the
  downgrade needs it.
- **0166** (`0166_guardrail_write_send_modify.py`) types the old template
  `write`/`send` (CRM and helpdesk departments instantiated before the
  frame was typed) into `modify` wherever `modify` is absent, on department
  frames, `frame_capa_defaults` and narrowings, and lifts the migrated
  `never` change rules that the old reading alone caused, where they are
  still exactly what 0164 wrote. It backs up every changed row into
  `guardrail_modify_legacy` (**never prune it** either):
  `legacy_view.department_view` and `modify_legacy_view` let confirmation
  fingerprints read the frame and narrowing as they were, while the
  grant's `rules` part reads the lifted rules, so a lift breaks the
  confirmation and the person confirms the loosening.
- **0174** (`0174_rule_suggestions.py`) adds `agent_rule_signal` and
  `agent_rule_suggestion` for [learning from approvals](#learning-from-approvals);
  catalogue-only, no existing rows touched.

`legacy.py` is **frozen**: 0164 imports it. Change it only together with a
new migration. `tests/guardrails/test_legacy_at_least_as_strict.py` proves
the conversion never loosens, against a frozen copy of the old posture
(`legacy_oracle.py`). The one owner-approved exception: migrated text,
choice and address comparisons ignore case, surrounding spaces and address
form.

## Suggestions for "Selbstständig"

A tool-pack connection may declare `selbststaendig_suggestions` in its
manifest (`capas.manifest.SelbststaendigSuggestion`: `key`, `state`
`never` or `approval`, `tools`, `reason_en`, `reason_de`). The catalog
(`catalog.Suggestion`, `ConnectionActionsDTO.selbststaendigSuggestions`)
carries them with the tools the connection lists. When a person picks the
Selbstständig tile, "Was darf er?" adds one unaccepted rule per tool
(`withSelbststaendigSuggestions`), which counts strictly until the person
accepts or deletes it; a tool a rule already covers on exactly that scope
is left alone. Oscar adds the same rules to a proposal that sets
Selbstständig (`copilot.guardrail_rules.with_selbststaendig_rules`), saved
on the person's click like its other rules. Nothing enforces them beyond
what the person keeps. The email capa declares `free_busy_only`.

## Skills

A skill's `value_threshold` stays outside the rule model: it is enforced in
`floor_verdict` with its old semantics and is not shown in "Was darf er?".
`prose_guardrails` are prompt text only and are not enforced. Both are an
outer layer the rules cannot loosen.

## Capa guardrail files

A capa's `guardrails/` folder (one file per entry) describes ready-made
permission levels and documented scenarios. Since the rule model they no
longer decide what an agent may do: the hire wizard and the agent page do
not offer them. They are still read for the admin's editor of a member's
personal department frame (the outer limit on that member's personal
agents), and agents that carried a preset before the upgrade had it copied
into their rules by migration 0164.

### Two shapes, one folder

Guardrail files come in two genuinely different pydantic models, and every
file declares which one it is with a required `kind` discriminator:

#### `kind = "preset"` — a fixed ceiling on one connection

A `GuardrailPreset` is one of a capa's ready-made permission levels,
offered as a pick-list an operator can choose instead of hand-deriving one
from a raw tool list. `microsoft365/guardrails/read_only.toml`:

```toml
kind = "preset"
connection = "primary"
key = "read_only"
label = "Read only"
summary = "Can read and search, but change nothing."
recommended = false
read = true
write = false
send = false
approval_actions = []
approval_eur = ""
```

`approval_actions` holds rights, tool keys, or both. A right (`"modify"`)
puts every tool granting it on approval. A tool key puts only that tool on
approval and leaves its siblings free. Each key must be a tool in the
connection's `scopes.read` or `scopes.modify`, and anything else is a
discovery error. `wordpress/guardrails/content_drafts.toml` uses this:
drafts are free, while publishing and deleting wait for a person.

```toml
read = true
modify = true
approval_actions = ["wordpress_publish_post", "wordpress_delete_post"]
```

`connection` names which `tool_pack.toml` connection the preset belongs
to. **When omitted, the preset binds to the capa's sole connection** —
whatever that connection's real `key` is, never the literal string
`"primary"`. Only set `connection` explicitly once a capa declares two
or more connections.

#### `kind = "library"` — a documented use-case scenario

A `Guardrail` is a named, documented scenario (`use_case: str`, required)
attached to the capa as a whole rather than to one connection, with an
`adjustable` list of parameters an operator is expected to tune.
`odoo_mcp/guardrails/cross_never_deletes.toml` (one of its 28 entries):

```toml
kind = "library"
key = "cross_never_deletes"
label = "Never delete, across every area"
summary = "Creates, updates and sends records, but delete_record is never available ..."
use_case = "cross_cutting"
read = true
write = false
send = true
approval_eur = ""
approval_actions = []
only = ["search_records", "get_record", "list_models"]
```

### German prose comes from `i18n/`, not a second field

`label` and `summary` are the only prose fields either model carries — there
is no `label_de`/`summary_de` pair to keep in sync. A capa that wants German
copy adds a `de.po` catalog next to its manifest:

```
capas/<name>/i18n/
    de.po
```

```po
msgid "Read only"
msgstr "Nur lesen"
```

`msgid` is the literal `label`/`summary` string, verbatim — not an invented
key. The backend resolves every locale present in a capa's catalogs into a
`<field>Translations` map on the DTO it sends the frontend, which switches
locale client-side without a refetch; a string with no matching `msgid` (or a
capa that ships no `i18n/` at all) just falls back to the English `label`.
See `backend/src/oc8/capas/i18n.py` (`translations_for`) for the resolver
itself.

### The one rule that isn't optional

**The filename (minus `.toml`) must equal the guardrail's own `key`
field**, regardless of `kind`. A mismatch is a hard discovery error, not a
silent rename — this is the same "folder name must equal manifest `name`"
consistency check applied one level deeper, and it exists for the same
reason: a renamed file silently pointing at the wrong config is worse than
a capa that refuses to load.

### `only` is not decoration

`only` is the list of tool names a preset or library entry actually puts
within reach — empty means every tool the connection has. It's what makes
a preset like `autonomous_with_limit` (write+send above a euro threshold)
actually safe: the threshold only protects the tools that carry a monetary
value. A deletion carries no amount and could never meet the threshold —
*unless* the preset also reaches a delete tool, in which case the
threshold means nothing for that action. Every guardrail-consuming code
path (the manifest model, the DTO, the frontend picker) has to carry
`only` through unmodified; dropping it anywhere turns "autonomous with a
limit" back into "everything reachable above €1000," under a name that
promises otherwise.

### Order is cosmetic, not semantic

Because each guardrail is its own file, discovery reads a capa's
`guardrails/` folder as a sorted directory glob — the order presets and
library entries appear in is alphabetical by key, not the order you wrote
the files in. Nothing in core reads guardrail order as meaningful (the one
UI component that lists presets sorts `recommended` first regardless), so
this is a cosmetic detail, not something to work around by choosing
filenames carefully.

## Next

- [Setup Forms & OAuth](setup-forms-and-oauth.md) — where a connection's
  fields, and any per-field validation, live.
- [Manifest Reference](manifest-reference.md) for the surrounding
  `tool_pack.toml` shape a preset's `connection` field points at.
