// An agent's rules ("Was darf er?") in the browser: the types the API speaks
// (`AgentGuardrailsDTO`, `RuleDTO`, ... -- camelCase on the wire), the basic
// setting's table, what one action row shows, and the pure catalog helpers
// the instant parser (`guardrail-instant-parse.ts`) and the rule form share.
//
// Mirrors backend `oc8.guardrails.model`, `.catalog` (`scope_actions`,
// `scope_fields`), `.evaluate` (`basic_state`, `kinds_of`, `rule_applies`),
// `.status.check_rule` and `.instant` (`understood_as`, `draft_hints`). The
// backend stays the authority: everything here is for display and for
// drafting, and every rule is checked again on save.

export type State = "auto" | "approval" | "never";
export type BasicSetting = "vorsichtig" | "ausgewogen" | "selbststaendig";
export type ActionKind = "read" | "change" | "write" | "outward" | "delete";
export type RiskTier = "read" | "write" | "outward" | "destructive" | "irreversible";
export type FieldType = "number" | "text" | "choice" | "date" | "boolean";
export type Op =
  | "gt"
  | "gte"
  | "lt"
  | "lte"
  | "between"
  | "eq"
  | "neq"
  | "ends_with"
  | "contains"
  | "one_of"
  | "not_one_of"
  | "before"
  | "after"
  | "within_days"
  | "all_in_domains";
export type RuleCheck = "pending" | "checkable" | "uncheckable";

/** How a record field is read before a call (`CheckPath`): call `readTool`
 *  with arguments taken from the call (`fromCall`: read argument -> dotted
 *  path in the call) plus `fixed` ones, only when the call carries the
 *  `callGuard` values; the response's `responseId` must be the id the call
 *  named (`idArg`); `field` is the compared value's full dotted path. The
 *  keys of `fromCall`, `fixed` and `callGuard` are argument names. */
export interface CheckPath {
  readTool: string;
  fromCall: Record<string, string>;
  idArg: string;
  fixed?: Record<string, unknown>;
  callGuard?: Record<string, unknown>;
  responseId: string;
  field: string;
}

/** Where a condition's value comes from (`FieldRef`). Only the keys that are
 *  set; the API may send the others as null. `recipients` is every
 *  recipient of the call, compared by domain (`all_in_domains`): it carries
 *  no path or key. */
export interface FieldRef {
  source: "arg" | "capa" | "record" | "recipients";
  path?: string | null;
  key?: string | null;
  checkPath?: CheckPath | null;
}

/** An own action (`OwnAction`): the calls of `tool` on `connection` that
 *  carry every `match` value (dotted argument path -> scalar). Its id is the
 *  server's, derived from that signature. */
export interface OwnAction {
  id: string;
  label: string;
  connection: string;
  tool: string;
  match: Record<string, unknown>;
}

/** A field name of an example record and its type (`SampleFieldDTO`):
 *  never a value. `type` null when the value does not say. */
export interface SampleField {
  path: string;
  type: FieldType | null;
}

/** The chosen field of the example record and nothing else
 *  (`RecordValueDTO`); `type` and `value` null when it is doubt. */
export interface RecordValue {
  path: string;
  type: FieldType | null;
  value: string | number | boolean | null;
}

/** What a passed real-example test read for one record condition
 *  (`RuleEvidenceDTO`): the condition's `index`, the read tool, the
 *  example's id, the compared value and when. */
export interface RecordTestEvidence {
  index: number;
  readTool: string;
  /** Null, like `value`, for somebody who may not see the record. */
  exampleId?: string | number | null;
  /** The kind of record the example was read as. */
  entity?: string | null;
  value?: string | number | boolean | null;
  testedAt?: string | null;
}

export interface RuleCondition {
  field: FieldRef;
  type: FieldType;
  op: Op;
  value: unknown;
  /** The state when the condition matches; null inherits the rule's state. */
  then?: State | null;
}

export interface RuleLimit {
  max: number;
  per: "day" | "hour";
  tools?: string[] | null;
}

export interface RuleScope {
  connection?: string | null;
  tool?: string | null;
  kind?: ActionKind | null;
  exceptTools?: string[];
  ownAction?: string | null;
}

export type RuleOrigin = "user" | "copilot" | "migrated" | "approval_card" | "learned";

/** One rule as `agent.guardrails` stores it (camelCase, as `PUT` takes it). */
export interface GuardrailRule {
  id: string;
  scope: RuleScope;
  state: State | null;
  conditions: RuleCondition[];
  limit?: RuleLimit | null;
  text?: string | null;
  understoodAs?: string | null;
  accepted: boolean;
  origin: RuleOrigin;
  riskAcknowledged?: boolean;
  yieldsToConditions?: boolean;
}

export interface GuardrailSet {
  schemaVersion?: 1;
  basic: BasicSetting;
  rules: GuardrailRule[];
  /** The own actions its rules may name. */
  ownActions?: OwnAction[];
}

/** A rule's status (`RuleStatusInfoDTO`); `interpretation` is the background
 *  interpreter's proposal for a text-only rule, in the stored snake_case form
 *  (`status._draft_json`). */
export interface RuleStatus {
  check: RuleCheck;
  detail: Record<string, unknown>;
  interpretation?: Record<string, unknown> | null;
  inEffect?: boolean;
  needsReconfirm?: boolean;
  /** A record condition's check path takes its entity from each call: a
   *  retest asks for the kind of record ("Datensatz-Art") to test on. */
  entityFromCall?: boolean;
  /** The real-example test's evidence per record condition; only for an
   *  editor (null for a viewer, and until a test passed). */
  checkPath?: RecordTestEvidence[] | null;
  /** The rule as it was when this status was computed. A status holds only
   *  for that content (`sameContent`): after an edit it is about an earlier
   *  version, whatever map it arrives in. */
  rule?: GuardrailRule;
}

export interface RuleWithStatus extends GuardrailRule {
  status: RuleStatus;
  /** The admin's (a personal frame's limit copied by migration 0164). */
  locked?: boolean;
}

export interface FieldOption {
  ref: FieldRef;
  label: string;
  type: FieldType;
  ops: Op[];
  enumValues?: string[];
  /** The value is an amount of money (a schema's monetary field). */
  money?: boolean;
}

export interface ActionEntry {
  tool: string;
  label: string;
  kind: ActionKind;
  tier: RiskTier;
  right: string;
  /** The tier some calls of the action have instead of `tier`, depending on
   *  their arguments (`catalog.ActionEntry.skipped_tier`). */
  skippedTier?: RiskTier | null;
  fields: FieldOption[];
  /** From the API: the state the action has now, and why. `shared_name`: a
   *  rule allows it, but another system has the connection's name too. */
  state?: State;
  stateSource?: string;
  ruleCount?: number;
  /** The admin withholds it. */
  locked?: boolean;
  /** The row of an own action (a call of `tool`): its id. */
  ownActionId?: string | null;
}

/** Rules a connection proposes when a person picks "Selbstständig"
 *  (`catalog.Suggestion`, from its manifest's `selbststaendig_suggestions`):
 *  `state` on each of `tools`, with the reason in both languages. */
export interface SelbststaendigSuggestion {
  key: string;
  state: "never" | "approval";
  tools: string[];
  reasonEn: string;
  reasonDe: string;
}

export interface ConnectionActions {
  connection: string;
  label: string;
  actions: ActionEntry[];
  connectionFields: FieldOption[];
  schemaKnown: boolean;
  /** A capa created the connection. On a generic one a check path pairs
   *  the read with the call by argument name only. */
  capa?: boolean;
  selbststaendigSuggestions?: SelbststaendigSuggestion[];
}

export interface AdminRow {
  connection: string;
  tool?: string | null;
  kind?: ActionKind | null;
  state: State;
  /** A short code: `off`, `no_read`, `no_change`, `only:<tools>`,
   *  `approval_from_eur:<n>`, `approval`, `condition`, `limit:<max>/<per>`. */
  note: string;
}

export interface AgentGuardrails {
  basic: BasicSetting;
  rules: RuleWithStatus[];
  ownActions?: OwnAction[];
  actions: ConnectionActions[];
  adminRows: AdminRow[];
  mayEdit: boolean;
  internalDomains: string[];
}

/** A rule read from free text, never accepted, with what it was understood
 *  as (`instant.RuleDraft`). `hints` are codes the browser words. */
export interface RuleDraft {
  rule: GuardrailRule;
  understoodAsDe: string;
  understoodAsEn: string;
  via: "instant" | "model";
  hints: string[];
}

/** The hint on a deny of a whole address (decision 7). */
export const EXACT_ADDRESS_DENY = "exact_address_deny";

// -- the basic setting ----------------------------------------------------------

const AUTO_TIERS: Record<BasicSetting, ReadonlySet<RiskTier>> = {
  vorsichtig: new Set(["read"]),
  ausgewogen: new Set(["read", "write"]),
  selbststaendig: new Set(["read", "write", "outward"]),
};

/** What an action of `tier` does under the basic setting alone
 *  (`evaluate.basic_state`): never `never`, and never `auto` for deleting or
 *  irreversible actions. */
export function basicState(basic: BasicSetting, tier: RiskTier): State {
  return AUTO_TIERS[basic].has(tier) ? "auto" : "approval";
}

export const STATE_RANK: Record<State, number> = { auto: 0, approval: 1, never: 2 };

// -- comparisons ----------------------------------------------------------------

/** Which comparisons a condition may use on a field of each type
 *  (`model.OPS_BY_TYPE`). */
export const OPS_BY_TYPE: Record<FieldType, readonly Op[]> = {
  number: ["gt", "gte", "lt", "lte", "between", "eq", "neq"],
  text: ["eq", "neq", "ends_with", "contains", "one_of", "not_one_of", "all_in_domains"],
  choice: ["eq", "neq", "one_of", "not_one_of"],
  date: ["before", "after", "between", "within_days"],
  boolean: ["eq", "neq"],
};

/** The comparisons the rule form offers (`model.UI_OPS_BY_TYPE`), in the
 *  order the form lists them. */
export const UI_OPS_BY_TYPE: Record<FieldType, readonly Op[]> = {
  number: ["gt", "lt", "between"],
  text: ["eq", "ends_with", "contains"],
  choice: ["one_of"],
  date: ["before", "after", "within_days"],
  boolean: ["eq"],
};

type T = (en: string, de: string) => string;

/** A comparison in words ("über", "endet auf"). */
export function opLabel(op: Op, t: T): string {
  switch (op) {
    case "gt":
      return t("over", "über");
    case "gte":
      return t("from", "ab");
    case "lt":
      return t("under", "unter");
    case "lte":
      return t("up to", "bis");
    case "between":
      return t("between", "zwischen");
    case "eq":
      return t("is", "ist");
    case "neq":
      return t("is not", "ist nicht");
    case "ends_with":
      return t("ends with", "endet auf");
    case "contains":
      return t("contains", "enthält");
    case "one_of":
      return t("is one of", "ist einer von");
    case "not_one_of":
      return t("is none of", "ist keiner von");
    case "before":
      return t("before", "vor");
    case "after":
      return t("after", "nach");
    case "within_days":
      return t("within … days", "innerhalb von … Tagen");
    case "all_in_domains":
      return t("every recipient at", "jeder Empfänger bei");
  }
}

/** The arg names the instant parser reads as recipients
 *  (`recipients.RECIPIENT_PATHS`). Where a capa's tool really carries its
 *  recipients is the capa's own declaration (`recipient_fields`), which only
 *  the server reads: it offers "Empfänger (alle)" on exactly those tools. */
export const RECIPIENT_PATHS: ReadonlySet<string> = new Set([
  "to",
  "recipient",
  "recipients",
  "email",
  "cc",
  "bcc",
]);

/** Whether `field` holds mail addresses: a recipient argument or the capa's
 *  recipient domain. */
export function isAddressField(field: FieldOption | FieldRef): boolean {
  const ref = "ref" in field ? field.ref : field;
  if (ref.source === "arg") return RECIPIENT_PATHS.has((ref.path ?? "").toLowerCase());
  return ref.source === "capa" && ref.key === "recipient_domain";
}

/** Whether a condition's `then` would loosen its rule
 *  (`evaluate._loosens`). */
export function loosens(then: State | null | undefined, ruleState: State | null): boolean {
  if (then == null) return false;
  return then === "auto" || (ruleState !== null && STATE_RANK[then] < STATE_RANK[ruleState]);
}

/** The most domains one domain condition may list (`recipients.MAX_DOMAINS`). */
export const MAX_DOMAINS = 50;

const LDH_LABEL = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?";
const DOMAIN = new RegExp(`^${LDH_LABEL}(?:\\.${LDH_LABEL})+$`);

/** `raw` as a bare, comparable domain (one leading `@` and one trailing dot
 *  dropped, A-Z lowercased), or null when it is not a domain of at least two
 *  LDH labels (`recipients.canonical_domain`). */
export function canonicalDomain(raw: string): string | null {
  let d = raw.trim().replace(/[A-Z]/g, (c) => c.toLowerCase());
  if (d.startsWith("@")) d = d.slice(1);
  if (d.endsWith(".")) d = d.slice(0, -1);
  return DOMAIN.test(d) ? d : null;
}

/** The comparisons the form offers for `field` in a condition whose match
 *  says `then` on a rule whose base state is `ruleState`: `UI_OPS_BY_TYPE`,
 *  never `contains` where a match would loosen the rule on an address (any
 *  address with the text in it would pass). Every recipient has its one
 *  comparison, `all_in_domains`. */
export function offeredOps(
  field: FieldOption,
  then: State | null | undefined,
  ruleState: State | null,
): Op[] {
  if (field.ref.source === "recipients") return ["all_in_domains"];
  const ops = [...UI_OPS_BY_TYPE[field.type]];
  if (isAddressField(field) && loosens(then ?? ruleState, ruleState)) {
    return ops.filter((op) => op !== "contains");
  }
  return ops;
}

// -- the catalog ------------------------------------------------------------------

const TIER_KIND: Partial<Record<RiskTier, ActionKind>> = {
  write: "write",
  outward: "outward",
  destructive: "delete",
  irreversible: "delete",
};

/** The kinds an action of `tier` and `right` has (`evaluate.kinds_of`). */
export function kindsOf(tier: RiskTier, right: string): Set<ActionKind> {
  const kinds = new Set<ActionKind>([right === "read" ? "read" : "change"]);
  const tierKind = TIER_KIND[tier];
  if (tierKind) kinds.add(tierKind);
  return kinds;
}

type Tiered = Pick<ActionEntry, "tier" | "skippedTier" | "right">;

/** Every tier a call of the action can have (`ActionEntry.tiers`). */
function tiersOf(action: Tiered): RiskTier[] {
  return action.skippedTier ? [action.tier, action.skippedTier] : [action.tier];
}

/** Whether some call of the action is of `kind` (`ActionEntry.has_kind`). */
function hasKind(action: Tiered, kind: ActionKind): boolean {
  return tiersOf(action).some((tier) => kindsOf(tier, action.right).has(kind));
}

/** Whether every call of it is (`ActionEntry.always_has_kind`). */
function alwaysHasKind(action: Tiered, kind: ActionKind): boolean {
  return tiersOf(action).every((tier) => kindsOf(tier, action.right).has(kind));
}

/** The calls a rule on `scope` covers, as action and tier. */
function scopeCalls(scope: RuleScope, conn: ConnectionActions): string[] {
  return scopeActions(scope, conn).flatMap((action) =>
    tiersOf(action)
      .filter((tier) => scope.kind == null || kindsOf(tier, action.right).has(scope.kind))
      .map((tier) => `${action.tool}\u0000${tier}`),
  );
}

/** The actions of `conn` a rule on `scope` covers, all their calls or those
 *  of its kind (`catalog.scope_actions`). */
export function scopeActions(scope: RuleScope, conn: ConnectionActions): ActionEntry[] {
  const except = scope.exceptTools ?? [];
  return conn.actions.filter((action) => {
    if (scope.tool != null && action.tool !== scope.tool) return false;
    if (except.includes(action.tool)) return false;
    if (scope.kind != null && !hasKind(action, scope.kind)) return false;
    return true;
  });
}

/** The key a field's value is stored under (`facts.field_key`): a record
 *  field by its whole check path, as sorted-key JSON like the server's. */
export function fieldKey(ref: FieldRef): string {
  if (ref.source === "arg") return `arg\u0000${ref.path ?? ""}`;
  if (ref.source === "capa") return `capa\u0000${ref.key ?? ""}`;
  if (ref.source === "recipients") return "recipients\u0000";
  return `record\u0000${JSON.stringify(canonical(keyedCheckPath(ref.checkPath)))}`;
}

/** A check path as its key reads it: an empty `fixed` or `callGuard` is
 *  the same as none (the server leaves them out of the stored form). */
function keyedCheckPath(cp: CheckPath | null | undefined): Record<string, unknown> | null {
  if (!cp) return null;
  const out: Record<string, unknown> = { ...cp };
  for (const k of ["fixed", "callGuard"] as const) {
    const v = cp[k];
    if (v == null || Object.keys(v).length === 0) delete out[k];
  }
  return out;
}

/** Whether `scope` is one tool of a connection, with or without its kind
 *  or an own action of it (`status._tool_scoped`): what a recipients
 *  condition may be on. */
export function isToolScoped(scope: RuleScope): boolean {
  return scope.connection != null && scope.tool != null && (scope.exceptTools ?? []).length === 0;
}

/** Whether `scope` is exactly one action: one tool, or one own action
 *  (`status._one_tool`). Only such a rule can compare a record field. */
export function isOneTool(scope: RuleScope): boolean {
  return (
    scope.connection != null &&
    scope.tool != null &&
    scope.kind == null &&
    (scope.exceptTools ?? []).length === 0
  );
}

function offered(scope: RuleScope, conn: ConnectionActions): Map<string, FieldOption> {
  const out = new Map<string, FieldOption>();
  if (scope.tool == null) {
    for (const f of conn.connectionFields) out.set(fieldKey(f.ref), f);
  }
  for (const action of scopeActions(scope, conn)) {
    for (const option of action.fields) {
      // Every recipient is one tool's declared paths only.
      if (option.ref.source === "recipients" && scope.tool == null) continue;
      const key = fieldKey(option.ref);
      if (!out.has(key)) out.set(key, option);
    }
  }
  return out;
}

/** The condition fields a rule on `scope` can use (`catalog.scope_fields`):
 *  on one action its fields; on a connection or a kind of its actions, the
 *  connection's own fields and those of every action in scope; without a
 *  connection only the fields every connection in scope offers. */
export function scopeFields(
  scope: RuleScope,
  catalog: readonly ConnectionActions[],
): FieldOption[] {
  if (scope.connection != null) {
    const conn = catalog.find((c) => c.connection === scope.connection);
    return conn ? [...offered(scope, conn).values()] : [];
  }
  const inScope = catalog.filter(
    (c) => c.actions.length === 0 || scopeActions(scope, c).length > 0,
  );
  if (inScope.length === 0) return [];
  const offers = inScope.map((c) => offered(scope, c));
  const [first, ...rest] = offers;
  return [...first.entries()]
    .filter(([key, option]) => rest.every((other) => other.get(key)?.type === option.type))
    .map(([, option]) => option);
}

/** Whether `rule` applies to some call of an action (`evaluate.rule_applies`). */
export function ruleApplies(
  rule: GuardrailRule,
  connection: string,
  action: Pick<ActionEntry, "tool"> & Tiered,
): boolean {
  const scope = rule.scope;
  if (scope.connection != null && scope.connection !== connection) return false;
  if (scope.tool != null && scope.tool !== action.tool) return false;
  if (scope.kind != null && !hasKind(action, scope.kind)) return false;
  return !(scope.exceptTools ?? []).includes(action.tool);
}

/** Only the person's words so far: no state, conditions or limit. */
export function isTextOnly(rule: GuardrailRule): boolean {
  return rule.state === null && rule.conditions.length === 0 && rule.limit == null;
}

/** Whether `rule` is the unconditional row of exactly one action. */
export function isRowRule(rule: GuardrailRule, connection: string, tool: string): boolean {
  const s = rule.scope;
  return (
    s.connection === connection &&
    s.tool === tool &&
    s.kind == null &&
    (s.exceptTools ?? []).length === 0 &&
    s.ownAction == null &&
    rule.state !== null &&
    rule.conditions.length === 0 &&
    rule.limit == null
  );
}

/** Whether `rule` is the unconditional row of own action `ownActionId`. */
export function isOwnRowRule(rule: GuardrailRule, ownActionId: string): boolean {
  return (
    rule.scope.ownAction === ownActionId &&
    rule.state !== null &&
    rule.conditions.length === 0 &&
    rule.limit == null
  );
}

/** What an action's row shows (display only: the row's own unconditional
 *  rule, else the basic setting); `ruleCount` the other rules that apply.
 *  An own action's row counts only the rules on that own action. */
export function rowState(
  set: GuardrailSet,
  conn: string,
  action: ActionEntry,
): { state: State; source: "basic" | "row"; ruleCount: number } {
  const own = action.ownActionId;
  const row = set.rules.find((r) => (own ? isOwnRowRule(r, own) : isRowRule(r, conn, action.tool)));
  const ruleCount = set.rules.filter(
    (r) =>
      r !== row &&
      (own ? r.scope.ownAction === own : r.scope.ownAction == null && ruleApplies(r, conn, action)),
  ).length;
  if (row && row.state) return { state: row.state, source: "row", ruleCount };
  return { state: basicState(set.basic, action.tier), source: "basic", ruleCount };
}

/** Whether `inner` is no wider than `outer`: every action `inner` covers is
 *  one `outer` covers too. The interpreter's proposal must stay within the
 *  scope the person picked. */
export function scopeWithin(
  inner: RuleScope,
  outer: RuleScope,
  catalog: readonly ConnectionActions[],
): boolean {
  if (outer.ownAction != null || inner.ownAction != null) return false;
  if (outer.connection != null && inner.connection !== outer.connection) return false;
  const conns = catalog.filter(
    (c) => inner.connection == null || c.connection === inner.connection,
  );
  if (conns.some((c) => c.actions.length === 0)) {
    // Unknown actions: only a literally narrower scope is within.
    return (
      (outer.tool == null || inner.tool === outer.tool) &&
      (outer.kind == null || inner.kind === outer.kind) &&
      (outer.exceptTools ?? []).every(
        (t) => (inner.exceptTools ?? []).includes(t) || inner.tool != null,
      )
    );
  }
  for (const conn of conns) {
    const outerCalls = new Set(
      outer.connection == null || outer.connection === conn.connection
        ? scopeCalls(outer, conn)
        : [],
    );
    if (scopeCalls(inner, conn).some((call) => !outerCalls.has(call))) return false;
  }
  return true;
}

// -- the check ----------------------------------------------------------------------

const VALUE_EUR = "value_eur";

function how(option: FieldOption): [string, string] {
  if (option.ref.source === "recipients") {
    // `status._how_recipients` without the declared paths, which only the
    // server reads: its status names them.
    return [
      "Jeder Empfänger aus dem Aufruf (An, Cc, Bcc), jede Adresse einzeln. Adressen in " +
        "Text oder Betreff zählen nicht als Empfänger; eine Adresse in einem anderen Feld " +
        "macht den Aufruf unklar",
      "Every recipient of the call (to, cc, bcc), each address on its own. Addresses in " +
        "the body or subject don't count as recipients; an address in any other field " +
        "makes the call unclear",
    ];
  }
  if (option.ref.source === "arg") {
    return [`Feld '${option.label}' aus dem Aufruf`, `Field '${option.label}' from the call`];
  }
  if (option.ref.key === VALUE_EUR) {
    return [
      `'${option.label}', wie die Verbindung ihn aus dem Aufruf berechnet`,
      `'${option.label}', as the connection computes it from the call`,
    ];
  }
  return [
    `Wert '${option.label}', den die Verbindung aus dem Aufruf liest`,
    `Value '${option.label}' the connection reads from the call`,
  ];
}

function listingMissing(scope: RuleScope, catalog: readonly ConnectionActions[]): boolean {
  if (scope.connection != null) {
    return catalog.some((c) => c.connection === scope.connection && !c.schemaKnown);
  }
  return catalog.some((c) => !c.schemaKnown);
}

function parent(path: string): string {
  const at = path.lastIndexOf(".");
  return at < 0 ? "" : path.slice(0, at);
}

/** "'update_record' mit model = "sale.order"" (`own_actions._signature_text`). */
function signatureText(action: OwnAction, joiner: string): string {
  const pairs = Object.keys(action.match)
    .sort()
    .map((path) => `${path} = ${JSON.stringify(action.match[path])}`)
    .join(", ");
  return `'${action.tool}' ${joiner} ${pairs}`;
}

/** An own action's check (`own_actions.check`) without the tool schemas the
 *  browser does not have: a known listing is trusted, the server checks the
 *  match paths against the schema on save. */
export function checkOwnAction(
  action: OwnAction,
  catalog: readonly ConnectionActions[],
): { check: RuleCheck; detail: Record<string, unknown> } {
  const conn = catalog.find((c) => c.connection === action.connection);
  if (catalog.length === 0 || (conn && conn.actions.length === 0)) {
    return { check: "pending", detail: { reason: "catalog_unknown" } };
  }
  if (!conn) {
    return {
      check: "uncheckable",
      detail: { reason: "unknown_tool", connection: action.connection },
    };
  }
  if (!conn.actions.some((a) => a.tool === action.tool)) {
    return { check: "uncheckable", detail: { reason: "unknown_tool", tool: action.tool } };
  }
  if (!conn.schemaKnown) return { check: "pending", detail: { reason: "schema_unknown" } };
  return {
    check: "checkable",
    detail: {
      how: `Erkannt am Aufruf ${signatureText(action, "mit")}`,
      how_en: `Recognised by the call ${signatureText(action, "with")}`,
    },
  };
}

/** The rule's check status against `catalog` and the own actions its rules
 *  may name (`status.check_rule`, without the hash, the capa seam and the
 *  tool schemas): a record condition waits for its real-example test
 *  (`pending` `test_pending`), which only the server runs. */
export function checkRule(
  rule: GuardrailRule,
  catalog: readonly ConnectionActions[],
  ownActions: readonly OwnAction[] = [],
): { check: RuleCheck; detail: Record<string, unknown> } {
  const scope = rule.scope;
  const howDe: string[] = [];
  const howEn: string[] = [];
  if (scope.ownAction != null) {
    if (rule.limit != null) {
      return { check: "uncheckable", detail: { reason: "limit_scope_unsupported" } };
    }
    const action = ownActions.find((a) => a.id === scope.ownAction);
    if (!action || action.connection !== scope.connection || action.tool !== scope.tool) {
      return {
        check: "uncheckable",
        detail: { reason: "unknown_own_action", own_action: scope.ownAction },
      };
    }
    const found = checkOwnAction(action, catalog);
    if (found.check !== "checkable") return found;
    howDe.push(String(found.detail.how));
    howEn.push(String(found.detail.how_en));
  }
  const records = rule.conditions.filter((c) => c.field.source === "record");
  if (records.length > 0 && !isOneTool(scope)) {
    return { check: "uncheckable", detail: { reason: "record_scope_unsupported" } };
  }
  if (rule.conditions.some((c) => c.field.source === "recipients") && !isToolScoped(scope)) {
    return { check: "uncheckable", detail: { reason: "recipients_scope_unsupported" } };
  }
  if (isTextOnly(rule)) return { check: "pending", detail: {} };
  if (catalog.length === 0) return { check: "pending", detail: { reason: "catalog_unknown" } };
  const conn = catalog.find((c) => c.connection === scope.connection);
  if (scope.connection != null && !conn) {
    return {
      check: "uncheckable",
      detail: { reason: "unknown_tool", connection: scope.connection },
    };
  }
  const inScope = conn ? [conn] : [...catalog];
  if (inScope.some((c) => c.actions.length === 0)) {
    return { check: "pending", detail: { reason: "catalog_unknown" } };
  }
  if (conn) {
    const offeredTools = new Set(conn.actions.map((a) => a.tool));
    const named = [...(scope.tool ? [scope.tool] : []), ...(scope.exceptTools ?? [])];
    if (rule.limit?.tools) named.push(...rule.limit.tools);
    const missing = named.filter((t) => !offeredTools.has(t));
    if (missing.length > 0) {
      return { check: "uncheckable", detail: { reason: "unknown_tool", tool: missing[0] } };
    }
    const own = conn.actions.find((a) => a.tool === scope.tool);
    if (own && scope.kind != null && !hasKind(own, scope.kind)) {
      return { check: "uncheckable", detail: { reason: "kind_not_of_tool" } };
    }
  }
  if (rule.limit != null && (scope.connection == null || scope.kind != null)) {
    return { check: "uncheckable", detail: { reason: "limit_scope_unsupported" } };
  }
  let undecided = false;
  if (rule.conditions.length > 0) {
    const fields = new Map(scopeFields(scope, catalog).map((f) => [fieldKey(f.ref), f]));
    for (const cond of rule.conditions) {
      if (cond.field.source === "record") continue;
      const option = fields.get(fieldKey(cond.field));
      if (!option || option.type !== cond.type) {
        if (cond.field.source === "arg" && listingMissing(scope, catalog)) {
          undecided = true;
          continue;
        }
        return { check: "uncheckable", detail: { reason: "field_not_offered" } };
      }
      const [de, en] = how(option);
      if (!howDe.includes(de)) {
        howDe.push(de);
        howEn.push(en);
      }
    }
  }
  for (const cond of records) {
    const cp = cond.field.checkPath;
    const read = cp ? conn?.actions.find((a) => a.tool === cp.readTool) : undefined;
    if (!cp || !read || read.tier !== "read" || read.right !== "read") {
      return {
        check: "uncheckable",
        detail: { reason: "read_tool_not_offered", read_tool: cp?.readTool },
      };
    }
    if (parent(cp.field) !== parent(cp.responseId)) {
      return { check: "uncheckable", detail: { reason: "record_path_mismatch", field: cp.field } };
    }
    if (!conn?.schemaKnown) undecided = true;
  }
  if (undecided) return { check: "pending", detail: { reason: "schema_unknown" } };
  if (records.length > 0) return { check: "pending", detail: { reason: "test_pending" } };
  if (rule.limit != null) {
    const per = rule.limit.per === "day" ? ["Tag", "day"] : ["Stunde", "hour"];
    howDe.push(`Zählt die Aufrufe pro ${per[0]}`);
    howEn.push(`Counts the calls per ${per[1]}`);
  }
  if (howDe.length === 0) {
    howDe.push("Gilt für jeden Aufruf, ohne Bedingung");
    howEn.push("Applies to every call, unconditionally");
  }
  return { check: "checkable", detail: { how: howDe.join("; "), how_en: howEn.join("; ") } };
}

// -- how a record condition is checked ----------------------------------------------

/** One check path as a line shows it. */
export interface CheckPathLine {
  readTool: string;
  /** The read action's label; its tool name when there is none. */
  readToolLabel?: string;
  field: string;
}

/** The check paths of `rule`'s record conditions, each once, with the read
 *  action's label from `catalog`. */
export function recordCheckPaths(
  rule: GuardrailRule,
  catalog: readonly ConnectionActions[],
): CheckPathLine[] {
  const conn = catalog.find((c) => c.connection === rule.scope.connection);
  const out: CheckPathLine[] = [];
  for (const cond of rule.conditions) {
    const cp = cond.field.source === "record" ? cond.field.checkPath : null;
    if (!cp) continue;
    if (out.some((l) => l.readTool === cp.readTool && l.field === cp.field)) continue;
    const label = conn?.actions.find((a) => a.tool === cp.readTool && !a.ownActionId)?.label;
    out.push({ readTool: cp.readTool, readToolLabel: label, field: cp.field });
  }
  return out;
}

// -- the real-example test ----------------------------------------------------------

/** A number in the person's language: grouped, at most two decimals
 *  ("3.240", "1.234,57"); in euros when it is `money` ("3.240,00 €"). */
export function formatNumber(value: number, lang: "de" | "en", money = false): string {
  return new Intl.NumberFormat(
    lang === "de" ? "de-DE" : "en-US",
    money ? { style: "currency", currency: "EUR" } : { maximumFractionDigits: 2 },
  )
    .format(value)
    .replace(/\u00a0/g, " ");
}

/** One value of a record in the person's language: a number as
 *  `formatNumber`, yes/no in words, anything else as it is. */
export function formatValue(
  value: string | number | boolean | null | undefined,
  lang: "de" | "en",
  money = false,
): string {
  if (typeof value === "number") return formatNumber(value, lang, money);
  if (value === true) return lang === "de" ? "ja" : "yes";
  if (value === false) return lang === "de" ? "nein" : "no";
  return String(value ?? "");
}

/** One test's evidence in words: "Test an RE-2026-0412: 3.240" /
 *  "Tested on RE-2026-0412: 3,240"; in euros ("3.240,00 €", "€3,240.00")
 *  only when the field is known to be `money`. */
export function formatTestEvidence(
  e: RecordTestEvidence,
  lang: "de" | "en",
  type: FieldType,
  money = false,
): string {
  const value = formatValue(e.value, lang, money && type === "number");
  const example = String(e.exampleId ?? "");
  if (!example) return lang === "de" ? "Getestet" : "Tested";
  const tested = lang === "de" ? `Test an ${example}` : `Tested on ${example}`;
  // No value: the record's was empty.
  return value ? `${tested}: ${value}` : tested;
}

/** Whether a condition's field holds money: the capa's amount (`value_eur`)
 *  or a field an offered option marks as money. */
export function isMoneyField(ref: FieldRef, options: readonly FieldOption[] = []): boolean {
  if (ref.source === "capa" && ref.key === VALUE_EUR) return true;
  const key = fieldKey(ref);
  return options.some((o) => o.money === true && fieldKey(o.ref) === key);
}

// -- reading a rule back ----------------------------------------------------------

const STATE_DE: Record<State, string> = {
  auto: "selbstständig",
  approval: "mit Freigabe",
  never: "nie",
};
const STATE_EN: Record<State, string> = {
  auto: "on its own",
  approval: "with approval",
  never: "never",
};
const OP_DE: Partial<Record<Op, string>> = {
  gt: "über",
  gte: "ab",
  lt: "unter",
  lte: "bis",
  eq: "ist",
  neq: "ist nicht",
  ends_with: "endet auf",
  contains: "enthält",
  one_of: "ist einer von",
  not_one_of: "ist keiner von",
  before: "vor",
  after: "nach",
};
const OP_EN: Partial<Record<Op, string>> = {
  gt: "over",
  gte: "from",
  lt: "under",
  lte: "up to",
  eq: "is",
  neq: "is not",
  ends_with: "ends with",
  contains: "contains",
  one_of: "is one of",
  not_one_of: "is none of",
  before: "before",
  after: "after",
};
const KIND_DE: Record<ActionKind, string> = {
  read: "Alles, was liest",
  change: "Alles, was etwas ändert",
  write: "Alles, was schreibt",
  outward: "Alles, was nach außen geht",
  delete: "Alles, was löscht",
};
const KIND_EN: Record<ActionKind, string> = {
  read: "Everything that reads",
  change: "Everything that changes something",
  write: "Everything that writes",
  outward: "Everything that goes outward",
  delete: "Everything that deletes",
};
/** Beside an action whose calls are not all of the rule's kind. */
const ONLY_DE: Record<ActionKind, string> = {
  read: "nur was liest",
  change: "nur was etwas ändert",
  write: "nur was schreibt",
  outward: "nur was nach außen geht",
  delete: "nur was löscht",
};
const ONLY_EN: Record<ActionKind, string> = {
  read: "only what reads",
  change: "only what changes something",
  write: "only what writes",
  outward: "only what goes outward",
  delete: "only what deletes",
};

function isNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

/** An amount as `instant._euro` writes it: "5.000 €" or "€5,000". */
export function euro(value: unknown, de: boolean): string {
  if (!isNumber(value)) return String(value);
  const whole = Number.isInteger(value);
  const text = value.toLocaleString("en-US", {
    minimumFractionDigits: whole ? 0 : 2,
    maximumFractionDigits: whole ? 0 : 2,
  });
  if (de) {
    return `${text.replace(/,/g, "_").replace(/\./g, ",").replace(/_/g, ".")} €`;
  }
  return `€${text}`;
}

/** An `all_in_domains` condition (`instant._domains_text`): its domains
 *  with `@`, in rule order. A loosening one needs every recipient in them;
 *  a holding one any one, or a subdomain, so it says that. */
function domainsText(cond: RuleCondition, ruleState: State | null, de: boolean): string {
  const domains = Array.isArray(cond.value)
    ? cond.value.map((d) => `@${String(d)}`)
    : [String(cond.value)];
  const last = de ? " oder " : " or ";
  const listed =
    domains.length > 1
      ? domains.slice(0, -1).join(", ") + last + domains[domains.length - 1]
      : domains.join("");
  if (loosens(cond.then, ruleState)) {
    return de ? `jeder Empfänger bei ${listed} ist` : `every recipient is at ${listed}`;
  }
  return de
    ? `ein Empfänger bei ${listed} ist (auch Subdomains)`
    : `any recipient is at ${listed} (subdomains too)`;
}

function conditionValue(cond: RuleCondition, de: boolean): string {
  const isEuro = cond.field.source === "capa" && cond.field.key === VALUE_EUR;
  const one = (v: unknown) => (isEuro ? euro(v, de) : String(v));
  if (cond.op === "between" && Array.isArray(cond.value) && cond.value.length === 2) {
    const low = one(cond.value[0]);
    const high = one(cond.value[1]);
    return de ? `zwischen ${low} und ${high}` : `between ${low} and ${high}`;
  }
  if (cond.op === "within_days") {
    return de ? `innerhalb von ${String(cond.value)} Tagen` : `within ${String(cond.value)} days`;
  }
  const listed = Array.isArray(cond.value) ? cond.value.map(one).join(", ") : one(cond.value);
  const word = (de ? OP_DE : OP_EN)[cond.op] ?? cond.op;
  return `${word} ${listed}`;
}

/** The scope in words ("Alle Aktionen von Odoo", "Rechnung senden (Odoo)"). */
export function scopeText(
  scope: RuleScope,
  catalog: readonly ConnectionActions[],
  de: boolean,
): string {
  const conn = catalog.find((c) => c.connection === scope.connection);
  const connLabel = conn ? conn.label : (scope.connection ?? "");
  let text: string;
  if (scope.tool != null) {
    const action =
      (scope.ownAction != null
        ? conn?.actions.find((a) => a.ownActionId === scope.ownAction)
        : undefined) ?? conn?.actions.find((a) => a.tool === scope.tool && !a.ownActionId);
    text = `${action ? action.label : scope.tool} (${connLabel})`;
    if (scope.kind == null || (action && alwaysHasKind(action, scope.kind))) return text;
    return `${text}, ${(de ? ONLY_DE : ONLY_EN)[scope.kind]}`;
  }
  if (scope.kind != null) {
    const kind = (de ? KIND_DE : KIND_EN)[scope.kind];
    text = scope.connection ? `${kind} (${connLabel})` : kind;
  } else if (scope.connection != null) {
    text = de ? `Alle Aktionen von ${connLabel}` : `Every action of ${connLabel}`;
  } else {
    text = de ? "Alle Aktionen" : "Every action";
  }
  if ((scope.exceptTools ?? []).length > 0) {
    text += (de ? " außer " : " except ") + (scope.exceptTools ?? []).join(", ");
  }
  return text;
}

/** What `rule` does, in German and in English (`instant.understood_as`),
 *  worded from the rule itself. */
export function understoodAs(
  rule: GuardrailRule,
  catalog: readonly ConnectionActions[],
): [string, string] {
  const labels = new Map(scopeFields(rule.scope, catalog).map((f) => [fieldKey(f.ref), f.label]));
  const out: string[] = [];
  for (const de of [true, false]) {
    const states = de ? STATE_DE : STATE_EN;
    const parts: string[] = [];
    for (const cond of rule.conditions) {
      const then = cond.then ?? rule.state;
      const said = then != null ? states[then] : de ? "wie bisher" : "as before";
      if (cond.op === "all_in_domains") {
        parts.push(`${de ? "wenn" : "if"} ${domainsText(cond, rule.state, de)}: ${said}`);
        continue;
      }
      const label =
        labels.get(fieldKey(cond.field)) ??
        cond.field.path ??
        cond.field.key ??
        cond.field.checkPath?.field ??
        "?";
      parts.push(`${de ? "wenn" : "if"} ${label} ${conditionValue(cond, de)}: ${said}`);
    }
    if (rule.limit != null) {
      const per = rule.limit.per === "day" ? ["Tag", "day"] : ["Stunde", "hour"];
      const tools = rule.limit.tools?.length ? ` (${rule.limit.tools.join(", ")})` : "";
      parts.push(
        de
          ? `höchstens ${rule.limit.max} pro ${per[0]}${tools}`
          : `at most ${rule.limit.max} per ${per[1]}${tools}`,
      );
    }
    if (rule.state != null) {
      parts.push(
        rule.conditions.length > 0
          ? `${de ? "sonst" : "otherwise"} ${states[rule.state]}`
          : states[rule.state],
      );
    }
    out.push(`${scopeText(rule.scope, catalog, de)}: ${parts.join("; ")}`);
  }
  return [out[0], out[1]];
}

/** The hints a draft carries (`instant.draft_hints`): a deny of a whole
 *  address catches only its `+tag` subaddresses. */
export function draftHints(rule: GuardrailRule): string[] {
  for (const cond of rule.conditions) {
    const then = cond.then ?? rule.state;
    const values = Array.isArray(cond.value) ? cond.value : [cond.value];
    if (
      then === "never" &&
      (cond.op === "eq" || cond.op === "one_of") &&
      values.some((v) => typeof v === "string" && v.includes("@") && !v.startsWith("@"))
    ) {
      return [EXACT_ADDRESS_DENY];
    }
  }
  return [];
}

// -- what a rule does -------------------------------------------------------------

function canonical(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonical);
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.keys(value as Record<string, unknown>)
        .sort()
        .map((k) => [k, canonical((value as Record<string, unknown>)[k])]),
    );
  }
  return value;
}

function cleanFieldRef(ref: FieldRef): Record<string, unknown> {
  const out: Record<string, unknown> = { source: ref.source };
  if (ref.path != null) out.path = ref.path;
  if (ref.key != null) out.key = ref.key;
  if (ref.checkPath != null) out.checkPath = ref.checkPath;
  return out;
}

/** What a rule does, canonically: the fields `model.rule_hash` covers
 *  (scope, state, conditions, limit, the two behaviour flags, and the text
 *  of a text-only rule) -- never its id, wording, acceptance or origin. */
export function ruleContent(rule: GuardrailRule): string {
  const s = rule.scope;
  const content: Record<string, unknown> = {
    scope: {
      connection: s.connection ?? null,
      tool: s.tool ?? null,
      kind: s.kind ?? null,
      exceptTools: s.exceptTools ?? [],
      ownAction: s.ownAction ?? null,
    },
    state: rule.state ?? null,
    conditions: (rule.conditions ?? []).map((c) => ({
      field: cleanFieldRef(c.field),
      type: c.type,
      op: c.op,
      value: c.value ?? null,
      then: c.then ?? null,
    })),
    limit:
      rule.limit == null
        ? null
        : { max: rule.limit.max, per: rule.limit.per, tools: rule.limit.tools ?? null },
    riskAcknowledged: Boolean(rule.riskAcknowledged),
    yieldsToConditions: Boolean(rule.yieldsToConditions),
  };
  if (isTextOnly(rule)) content.text = rule.text ?? null;
  return JSON.stringify(canonical(content));
}

/** Whether two rules do the same. */
export function sameContent(a: GuardrailRule, b: GuardrailRule): boolean {
  return ruleContent(a) === ruleContent(b);
}

/** `status` when it was computed for what `rule` does now, else undefined
 *  (it is about an earlier version, or does not say which). */
export function currentStatus(
  rule: GuardrailRule,
  status: RuleStatus | undefined,
): RuleStatus | undefined {
  return status?.rule && sameContent(status.rule, rule) ? status : undefined;
}

/** The statuses of the rules the API returned, each with the rule content
 *  it belongs to: what `WasDarfErSection` takes as `statuses`. */
export function statusesOf(rules: readonly RuleWithStatus[]): Record<string, RuleStatus> {
  return Object.fromEntries(rules.map((r) => [r.id, { ...r.status, rule: ruleForSave(r) }]));
}

// -- the stored (snake_case) form -------------------------------------------------

function obj(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function fieldRefFromAny(raw: unknown): FieldRef {
  const r = obj(raw);
  const ref: FieldRef = { source: r.source as FieldRef["source"] };
  if (typeof r.path === "string") ref.path = r.path;
  if (typeof r.key === "string") ref.key = r.key;
  const checkPath = r.checkPath ?? r.check_path;
  if (checkPath != null) ref.checkPath = checkPathFromAny(checkPath);
  return ref;
}

/** A check path from its stored snake_case form (or the camelCase one);
 *  the argument names inside stay as they are. */
export function checkPathFromAny(raw: unknown): CheckPath {
  const c = obj(raw);
  const out: CheckPath = {
    readTool: String(c.readTool ?? c.read_tool ?? ""),
    fromCall: obj(c.fromCall ?? c.from_call) as Record<string, string>,
    idArg: String(c.idArg ?? c.id_arg ?? ""),
    responseId: String(c.responseId ?? c.response_id ?? ""),
    field: String(c.field ?? ""),
  };
  const fixed = obj(c.fixed);
  if (Object.keys(fixed).length > 0) out.fixed = fixed;
  const guard = obj(c.callGuard ?? c.call_guard);
  if (Object.keys(guard).length > 0) out.callGuard = guard;
  return out;
}

/** A rule from its stored snake_case form (or the camelCase one): the
 *  background interpreter's proposal (`status.interpretation.rule`). */
export function ruleFromAny(raw: unknown): GuardrailRule {
  const r = obj(raw);
  const s = obj(r.scope);
  const scope: RuleScope = {};
  if (typeof s.connection === "string") scope.connection = s.connection;
  if (typeof s.tool === "string") scope.tool = s.tool;
  if (typeof s.kind === "string") scope.kind = s.kind as ActionKind;
  const except = s.exceptTools ?? s.except_tools;
  if (Array.isArray(except) && except.length > 0) scope.exceptTools = except as string[];
  const ownAction = s.ownAction ?? s.own_action;
  if (typeof ownAction === "string") scope.ownAction = ownAction;
  const limit = r.limit == null ? null : obj(r.limit);
  return {
    id: String(r.id ?? ""),
    scope,
    state: (r.state as State | null | undefined) ?? null,
    conditions: (Array.isArray(r.conditions) ? r.conditions : []).map((c) => {
      const cond = obj(c);
      return {
        field: fieldRefFromAny(cond.field),
        type: cond.type as FieldType,
        op: cond.op as Op,
        value: cond.value,
        then: (cond.then as State | null | undefined) ?? null,
      };
    }),
    limit: limit
      ? {
          max: Number(limit.max),
          per: limit.per as RuleLimit["per"],
          tools: Array.isArray(limit.tools) ? (limit.tools as string[]) : null,
        }
      : null,
    text: typeof r.text === "string" ? r.text : null,
    understoodAs:
      typeof (r.understoodAs ?? r.understood_as) === "string"
        ? String(r.understoodAs ?? r.understood_as)
        : null,
    accepted: Boolean(r.accepted),
    origin: ((r.origin as RuleOrigin | undefined) ?? "user") as RuleOrigin,
    riskAcknowledged: Boolean(r.riskAcknowledged ?? r.risk_acknowledged),
    yieldsToConditions: Boolean(r.yieldsToConditions ?? r.yields_to_conditions),
  };
}

/** The interpreter's stored proposal for a text-only rule
 *  (`status.interpretation`), or null. */
export function draftFromInterpretation(raw: unknown): RuleDraft | null {
  const r = obj(raw);
  if (!r.rule) return null;
  return {
    rule: ruleFromAny(r.rule),
    understoodAsDe: String(r.understood_as_de ?? r.understoodAsDe ?? ""),
    understoodAsEn: String(r.understood_as_en ?? r.understoodAsEn ?? ""),
    via: r.via === "instant" ? "instant" : "model",
    hints: Array.isArray(r.hints) ? (r.hints as string[]) : [],
  };
}

/** A rule as `PUT` takes it: no status, no lock, no nulls the strict
 *  request would read as values. */
export function ruleForSave(rule: GuardrailRule | RuleWithStatus): GuardrailRule {
  const out: GuardrailRule = {
    id: rule.id,
    scope: rule.scope,
    state: rule.state,
    conditions: rule.conditions,
    accepted: rule.accepted,
    origin: rule.origin,
  };
  if (rule.limit != null) out.limit = rule.limit;
  if (rule.text != null) out.text = rule.text;
  if (rule.understoodAs != null) out.understoodAs = rule.understoodAs;
  if (rule.riskAcknowledged) out.riskAcknowledged = true;
  if (rule.yieldsToConditions) out.yieldsToConditions = true;
  return out;
}

/** `set` with the rules its connections propose for "Selbstständig" added
 *  at the end, NOT accepted: the person sees each as a rule card, keeps it
 *  ("Übernehmen") or deletes it; until then it counts strictly. One rule
 *  per suggested tool the catalog lists, its reason (`reason`) as its
 *  words. A tool a rule already covers on exactly that scope is left to
 *  that rule. The same set when nothing is added. */
export function withSelbststaendigSuggestions(
  set: GuardrailSet,
  catalog: readonly ConnectionActions[],
  reason: (suggestion: SelbststaendigSuggestion) => string,
): GuardrailSet {
  const key = (connection: string, tool: string) => `${connection}\u0000${tool}`;
  const taken = new Set(
    set.rules
      .filter(
        (r) =>
          r.scope.connection != null &&
          r.scope.tool != null &&
          r.scope.kind == null &&
          (r.scope.exceptTools ?? []).length === 0 &&
          r.scope.ownAction == null,
      )
      .map((r) => key(r.scope.connection as string, r.scope.tool as string)),
  );
  const added: GuardrailRule[] = [];
  for (const conn of catalog) {
    for (const suggestion of conn.selbststaendigSuggestions ?? []) {
      for (const tool of suggestion.tools) {
        if (!conn.actions.some((a) => a.tool === tool)) continue;
        if (taken.has(key(conn.connection, tool))) continue;
        taken.add(key(conn.connection, tool));
        added.push({
          id: newRuleId(),
          scope: { connection: conn.connection, tool },
          state: suggestion.state,
          conditions: [],
          text: reason(suggestion),
          accepted: false,
          origin: "user",
        });
      }
    }
  }
  return added.length === 0 ? set : { ...set, rules: [...set.rules, ...added] };
}

/** A new rule id, as the backend writes them (`r-<12 hex>`). */
export function newRuleId(): string {
  const bytes = new Uint8Array(6);
  globalThis.crypto.getRandomValues(bytes);
  return `r-${[...bytes].map((b) => b.toString(16).padStart(2, "0")).join("")}`;
}
