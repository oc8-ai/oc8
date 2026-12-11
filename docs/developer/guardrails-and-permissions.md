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
- **`origin`**: `user`, `copilot`, `migrated` or `approval_card`.
  `approval_card` is reserved for the "Immer erlauben" path
  (`card_rule.py`); `validate.parse_for_save` refuses it on a new rule.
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
  by label. Test evidence (the compared value) goes only to people who may
  edit the agent. Every setup read is audited (`agent.guardrail_setup_read`:
  who, connection, tool, entity, field, example id; never values), and a
  retest as `agent.guardrail_rule.retested`. Setup reads are rate-limited
  per agent: `SETUP_READS_PER_WINDOW` = 20 per `SETUP_READ_WINDOW_S` = 60 s,
  per API process.
- **Testing.** A record rule waits in `test_pending` until a real record
  proves the path (`agent.guardrail_rule.tested`). A check path whose record
  type comes from each call ("entity from call") cannot be tested yet
  (`entity_from_call`), so it stays out of effect.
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

Learning from approvals is not implemented (Stage 3).

## Statuses

A rule takes effect only when it is `accepted` **and** its status row in
`agent_guardrail_rule_status` (keyed by agent, rule id and `rule_hash`) is
`checkable`. Until then it counts strictly: `never` if it says never
anywhere, otherwise `approval`. `status.py`:

- `check_rule` is deterministic and has no model. `uncheckable` reasons:
  `stage_not_available`, `unknown_tool`, `limit_scope_unsupported`,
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

Audit events: `agent.guardrails.updated`, `agent.guardrails.set` (Copilot),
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
is left alone. The Copilot adds the same rules to a proposal that sets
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
