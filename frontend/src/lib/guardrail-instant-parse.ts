// Free text to a rule, at once and without a model ("Verstanden als …"):
// the browser's port of backend `oc8.guardrails.instant.parse_instant`.
//
// Both parsers run the same test vectors
// (`backend/tests/guardrails/fixtures/instant_parse_cases.json`), so they
// cannot drift. Read the backend module's docstring for the grammar; this
// file follows it line by line. Anything the parser does not read returns
// null and goes to the interpreter.
//
// Python's `re` differs from JavaScript's in ways that matter here, so the
// patterns are written out with those differences spelled out:
// - `\b`, `\w`, `\d` and `\s` are Unicode-aware in Python ("über" starts at a
//   word boundary); in JavaScript they are ASCII-only, so
//   `B`, `W`, `D` and `S` below say what Python means; a digit outside ASCII
//   makes both parsers return None (`MAX_LIMIT` caps a count the same way),
//   and so does a dotless or dotted I, which the two fold apart;
// - `re.IGNORECASE` folds Unicode case; the `iu` flags do the same;
// - indices count code units here and code points there, which only matters
//   for the length cap (`MAX_TEXT`).

import {
  checkRule,
  draftHints,
  kindsOf,
  scopeActions,
  scopeFields,
  STATE_RANK,
  understoodAs,
  newRuleId,
  type ActionKind,
  type ConnectionActions,
  type FieldOption,
  type FieldRef,
  type GuardrailRule,
  type Op,
  type RuleCondition,
  type RuleDraft,
  type RuleLimit,
  type RuleScope,
  type State,
} from "@/lib/guardrail-rules";

export type { RuleDraft } from "@/lib/guardrail-rules";

/** The largest amount a rule names; above it is no amount but a typo. */
export const MAX_AMOUNT = 1e12;

/** The largest count a usage limit names, per day or hour (`MAX_LIMIT`). */
export const MAX_LIMIT = 1_000_000;

/** The longest text the parser reads (in code points). */
const MAX_TEXT = 500;

// -- Python's character classes ------------------------------------------------------

/** Python's `\w` (inside a class). */
const W = "\\p{L}\\p{N}_";
/** Python's `\d` (inside a class). */
const D = "\\p{Nd}";
/** Python's `\s` (inside a class): `str.isspace`. */
const S =
  "\\t\\n\\x0b\\x0c\\r\\x1c-\\x1f \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
/** Python's `\b`. */
const B = `(?:(?<=[${W}])(?![${W}])|(?<![${W}])(?=[${W}]))`;
const SP = `[${S}]`;

function re(source: string, flags = ""): RegExp {
  return new RegExp(source, `iu${flags}`);
}

function all(pattern: RegExp, text: string): RegExpMatchArray[] {
  const global = new RegExp(
    pattern.source,
    pattern.flags.includes("g") ? pattern.flags : `${pattern.flags}g`,
  );
  return [...text.matchAll(global)];
}

function sub(pattern: RegExp, text: string, by: string): string {
  return text.replace(new RegExp(pattern.source, `${pattern.flags}g`), by);
}

/** Python's `str.strip()`. */
function pyStrip(text: string): string {
  return text.replace(new RegExp(`^${SP}+|${SP}+$`, "gu"), "");
}

/** Lowercase A-Z only (`addresses.ascii_lower`). */
export function asciiLower(text: string): string {
  return text.replace(/[A-Z]/g, (c) => c.toLowerCase());
}

// -- addresses (`oc8.guardrails.addresses`) ----------------------------------------

const LABEL = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?";
const DOMAIN = new RegExp(`^${LABEL}(?:\\.${LABEL})+$`);
const ATOM = "[a-z0-9!#$%&'*+/=?^_`{|}~-]+";
const LOCAL = new RegExp(`^${ATOM}(?:\\.${ATOM})*$`);

/** Whether `text` holds a character other than `@` that normalises to one. */
export function hasAtLookalike(text: string): boolean {
  for (const c of text) {
    if (c !== "@" && c.codePointAt(0)! > 127 && c.normalize("NFKC").includes("@")) return true;
  }
  return false;
}

/** One address, comparably, or null (`addresses.normalised_address`). */
export function normalisedAddress(raw: string): string | null {
  const text = pyStrip(raw);
  if (!text || [...text].some((c) => c.codePointAt(0)! > 127) || new RegExp(SP, "u").test(text)) {
    return null;
  }
  const address = asciiLower(text);
  if (address.split("@").length !== 2) return null;
  const at = address.indexOf("@");
  const local = address.slice(0, at);
  let domain = address.slice(at + 1);
  if (domain.endsWith(".")) domain = domain.slice(0, -1);
  if (!LOCAL.test(local) || !DOMAIN.test(domain)) return null;
  return `${local}@${domain}`;
}

const FREE_MAIL_EXACT = new Set([
  "gmail.com",
  "googlemail.com",
  "outlook.com",
  "live.com",
  "web.de",
  "t-online.de",
  "icloud.com",
  "me.com",
  "proton.me",
  "protonmail.com",
]);
const FREE_MAIL_PREFIXES = ["hotmail.", "yahoo.", "gmx."];

/** Whether `domain` belongs to a public mail provider. */
export function isFreeMail(domain: string): boolean {
  let d = asciiLower(pyStrip(domain));
  if (d.startsWith("@")) d = d.slice(1);
  if (d.endsWith(".")) d = d.slice(0, -1);
  return FREE_MAIL_EXACT.has(d) || FREE_MAIL_PREFIXES.some((p) => d.startsWith(p));
}

// -- the words ---------------------------------------------------------------------

const NUM = `${D}{1,3}(?:\\.${D}{3})+(?:,${D}{1,2})?|${D}{1,3}(?:,${D}{3})+(?:\\.${D}{1,2})?|${D}+(?:[.,]${D}{1,2})?`;
const CUR = `(?:€|${B}euros?${B}|${B}eur${B})`;
const AMT = `(?:${CUR}${SP}?)?(?<![${D}.,])(?:${NUM})(?![${D}])(?:${SP}?${CUR})?`;
const CUR_RE = re(CUR);

const UPPER = re(
  `${B}(?<w>bis zu|bis|up to|höchstens|hoechstens|maximal|max\\.?|at most|unter|below|under|` +
    `less than|weniger als)${SP}+(?<a>${AMT})`,
);
const LOWER = re(`${B}(?<w>über|ueber|ab|above|over|from|more than|mehr als)${SP}+(?<a>${AMT})`);
const BETWEEN = re(
  `${B}(?:zwischen|between)${SP}+(?<a>${AMT})${SP}+(?:und|and|-)${SP}+(?<b>${AMT})`,
);
const LIMIT = re(
  `${B}(?:höchstens|hoechstens|maximal|max\\.?|at most|no more than|up to|bis zu)${SP}+` +
    `(?<n>${D}+)${SP}+(?:(?<what>[^${S}${D}]+)${SP}+)?(?:pro|per|je|am|a|an|each)${SP}+` +
    `(?<per>tag|stunde|day|hour)${B}`,
);
const INTERNAL = re(
  `${B}(?:nur${SP}+(?:an${SP}+)?interne${SP}+empfänger|nur${SP}+intern${B}|` +
    `only${SP}+(?:to${SP}+)?internal${SP}+recipients|internal${SP}+recipients${SP}+only|internal${SP}+only)`,
);
const LDH = "[a-z0-9](?:[a-z0-9-]*[a-z0-9])?";
const TARGET =
  `(?<![${W}"'.+\\-@])(?:[a-z0-9!#$%&*+/=?^_\`{|}~-]+(?:\\.[a-z0-9!#$%&*+/=?^_\`{|}~-]+)*` +
  `@${LDH}(?:\\.${LDH})+|@${LDH}(?:\\.${LDH})+|${LDH}(?:\\.${LDH})*\\.[a-z]{2,})(?![${W}@\\-])`;
const TARGETS = `${TARGET}(?:${SP}*(?:,|${B}und${B}|${B}and${B}|${B}oder${B}|${B}or${B})${SP}*${TARGET})*`;
const RECIPIENT = re(
  `(?:${B}(?<only>nur|only|ausschließlich|ausschliesslich|exclusively)${SP}+)?` +
    `(?:${B}(?<to>an|to|nach)${SP}+)?(?<t>${TARGETS})`,
);
const ONE_TARGET = re(TARGET);
const UNSUPPORTED = re(
  `${B}(?:außer|ausser|except|unless|es sei denn|sofern nicht|insgesamt|in total|in summe|` +
    `total|summe|sum)${B}`,
);
const PER_PERIOD = re(
  `${B}(?:pro|per|je|im|in the|a|an|each)${SP}+(?:tag|stunde|woche|monat|jahr|day|hour|week|` +
    `month|year)${B}`,
);
const APPROVAL_PHRASES = re(
  `${B}(?:(?:nicht|nie|niemals) ohne (?:freigabe|zu fragen)|(?:not|never) without ` +
    `(?:approval|asking)|nur mit freigabe|only with approval|always ask|immer fragen|` +
    `mit freigabe|with approval)${B}`,
);
const NEGATED_AUTO = re(
  `${B}(?:nicht|nie|niemals|not|never)${SP}+(?:selbstständig|selbständig|selbststaendig|` +
    `selbstaendig|selbst|allein|alleine|automatisch|on its own|by itself|automatically)${B}`,
);
const AUTO_PHRASES = re(
  `${B}(?:ohne freigabe|without approval|ohne (?:zu )?(?:nach)?fragen|without asking|on its own|` +
    `by itself)${B}`,
);
const NEVER_WORDS = re(`${B}(?:nie|niemals|never)${B}`);
const NEGATIONS = re(`${B}(?:nicht|not|kein|keine|keinen|keinem|keiner|keines|no)${B}`);
const OTHERWISE = re(
  `${B}(?:darüber|darueber|drüber|sonst|ansonsten|andernfalls|otherwise|above that|else)${B}`,
);
const APPROVAL_WORDS = re(
  `${B}(?:freigabe|fragen|frag|nachfragen|rückfrage|ask|approval|genehmigung)${B}`,
);
const AUTO_WORDS = re(
  `${B}(?:selbstständig|selbständig|selbststaendig|selbstaendig|selbst|allein|alleine|` +
    `automatisch|automatically)${B}`,
);
const TOKEN = new RegExp(`[^${S},.;:!?()"„“”'‚‘’–—/]+`, "gu");

function tokens(text: string): string[] {
  return text.match(TOKEN) ?? [];
}

const RECIPIENT_DOMAIN_KEY = "recipient_domain";
const VALUE_EUR = "value_eur";

/** Shapes that let a call run on its own under a condition. */
const ALLOW_SHAPES = new Set(["upper", "between", "allow", "internal"]);

type ShapeKind = "upper" | "lower" | "between" | "allow" | "deny" | "internal" | "limit";

interface Shape {
  kind: ShapeKind;
  start: number;
  end: number;
  op: Op | null;
  values: unknown[];
  /** Words inside the shape's span that must be filler too. */
  words: string[];
}

function shape(
  kind: ShapeKind,
  start: number,
  end: number,
  op: Op | null = null,
  values: unknown[] = [],
  words: string[] = [],
): Shape {
  return { kind, start, end, op, values, words };
}

function sameShape(a: Shape, b: Shape): boolean {
  return (
    a.kind === b.kind &&
    a.start === b.start &&
    a.end === b.end &&
    a.op === b.op &&
    JSON.stringify(a.values) === JSON.stringify(b.values) &&
    JSON.stringify(a.words) === JSON.stringify(b.words)
  );
}

/** Words that only German or only English uses, to read "1.500" / "1,500". */
// prettier-ignore
const GERMAN_WORDS = new Set([
  "bis", "über", "ueber", "ab", "unter", "zwischen", "und", "höchstens", "hoechstens",
  "maximal", "weniger", "mehr", "als", "nur", "nie", "niemals", "nicht", "kein", "keine",
  "ohne", "mit", "freigabe", "fragen", "frag", "selbst", "selbstständig", "selbständig",
  "selbststaendig", "selbstaendig", "allein", "alleine", "automatisch", "sonst",
  "ansonsten", "darüber", "darueber", "drüber", "andernfalls", "darf", "er", "ist",
  "pro", "tag", "stunde", "für", "die", "der", "das", "den", "dem", "rechnungen",
  "rechnung", "zahlungen", "zahlung", "nachrichten", "nachricht", "immer",
]);
// prettier-ignore
const ENGLISH_WORDS = new Set([
  "up", "to", "above", "over", "from", "below", "under", "less", "more", "than",
  "between", "and", "at", "most", "only", "never", "not", "no", "without", "with",
  "approval", "ask", "always", "on", "its", "own", "by", "itself", "automatically",
  "otherwise", "else", "may", "can", "for", "the", "per", "day", "hour", "each",
  "invoices", "invoice", "payments", "payment", "messages", "message",
]);

type Lang = "de" | "en" | null;

function language(text: string): Lang {
  const found = new Set(tokens(text.toLowerCase()));
  const de = [...found].some((t) => GERMAN_WORDS.has(t));
  const en = [...found].some((t) => ENGLISH_WORDS.has(t));
  if (de === en) return null;
  return de ? "de" : "en";
}

const SINGLE_SEPARATOR = new RegExp(`^${D}{1,3}([.,])${D}{3}$`, "u");
const DOT_GROUPS = new RegExp(`^${D}{1,3}(?:\\.${D}{3})+(?:,${D}{1,2})?$`, "u");
const COMMA_GROUPS = new RegExp(`^${D}{1,3}(?:,${D}{3})+(?:\\.${D}{1,2})?$`, "u");

/** An amount as German or English writes it (`instant._number`). */
function number(raw: string, lang: Lang): number | null {
  let text = pyStrip(raw);
  const single = SINGLE_SEPARATOR.exec(text);
  if (single !== null && single[1] !== (lang === "de" ? "." : lang === "en" ? "," : undefined)) {
    return null;
  }
  if (DOT_GROUPS.test(text)) {
    text = text.replace(/\./g, "").replace(/,/g, ".");
  } else if (COMMA_GROUPS.test(text)) {
    text = text.replace(/,/g, "");
  } else {
    text = text.replace(/,/g, ".");
  }
  if (!/^[0-9]+(?:\.[0-9]+)?$/.test(text)) return null;
  const value = Number(text);
  if (!(value <= MAX_AMOUNT)) return null;
  return value;
}

const AMOUNT_NUMBER = re(`(?<![${D}.,])(?:${NUM})(?![${D}])`);

/** The number of an amount phrase that names its currency, else null. */
function amount(raw: string, lang: Lang): number | null {
  if (!CUR_RE.test(raw)) return null;
  const found = AMOUNT_NUMBER.exec(raw);
  return found ? number(found[0], lang) : null;
}

/** Each address or domain of a target list as a condition value; null when
 *  one does not parse. */
function targets(raw: string): string[] | null {
  const out: string[] = [];
  for (const found of all(ONE_TARGET, raw)) {
    const token = asciiLower(found[0]);
    let value: string;
    if (token.includes("@") && !token.startsWith("@")) {
      const address = normalisedAddress(token);
      if (address === null) return null;
      value = address;
    } else {
      const domain = token.startsWith("@") ? token.slice(1) : token;
      if (normalisedAddress(`x@${domain}`) === null) return null;
      value = `@${domain}`;
    }
    if (!out.includes(value)) out.push(value);
  }
  return out.length > 0 ? out : null;
}

/** Every shape the text holds, or null when one of them is malformed. */
function shapes(text: string): Shape[] | null {
  const lang = language(text);
  const found: Shape[] = [];
  for (const m of all(LIMIT, text)) {
    if (CUR_RE.test(m[0])) continue; // an amount over time, not a count
    const g = m.groups!;
    if (parseInt(g.n, 10) > MAX_LIMIT) return null; // no real count
    const per = g.per.toLowerCase();
    found.push(
      shape(
        "limit",
        m.index!,
        m.index! + m[0].length,
        null,
        [parseInt(g.n, 10), per === "tag" || per === "day" ? "day" : "hour"],
        g.what ? [g.what] : [],
      ),
    );
  }
  for (const m of all(BETWEEN, text)) {
    const a = m.groups!.a;
    const b = m.groups!.b;
    if (!CUR_RE.test(`${a} ${b}`)) continue;
    const low = number(sub(CUR_RE, a, ""), lang);
    const high = number(sub(CUR_RE, b, ""), lang);
    if (low === null || high === null || !(low < high)) return null;
    found.push(shape("between", m.index!, m.index! + m[0].length, "between", [low, high]));
  }
  for (const [pattern, kind] of [
    [UPPER, "upper"],
    [LOWER, "lower"],
  ] as const) {
    for (const m of all(pattern, text)) {
      const value = amount(m.groups!.a, lang);
      if (value === null) continue;
      const word = m.groups!.w.toLowerCase();
      let op: Op;
      if (kind === "upper") {
        op = ["unter", "below", "under", "less than", "weniger als"].includes(word) ? "lt" : "lte";
      } else {
        op = word === "ab" || word === "from" ? "gte" : "gt";
      }
      found.push(shape(kind, m.index!, m.index! + m[0].length, op, [value]));
    }
  }
  for (const m of all(INTERNAL, text)) {
    found.push(shape("internal", m.index!, m.index! + m[0].length));
  }
  for (const m of all(RECIPIENT, text)) {
    const raw = m.groups!.t;
    if (m.groups!.to === undefined && !raw.includes("@")) continue; // a bare domain needs "an" / "to"
    const listed = targets(raw);
    if (listed === null) return null;
    found.push(
      shape(m.groups!.only ? "allow" : "deny", m.index!, m.index! + m[0].length, null, listed),
    );
  }
  // A shape inside another one's span is part of it (the between's bounds).
  const kept = found.filter(
    (s) => !found.some((o) => o !== s && o.start <= s.start && s.end <= o.end && !sameShape(o, s)),
  );
  return kept.sort((x, y) => x.start - y.start);
}

function without(text: string, s: Shape | null): string {
  if (s === null) return text;
  return `${text.slice(0, s.start)} ${text.slice(s.end)}`;
}

const CONFLICT = "conflict" as const;

interface States {
  never: boolean;
  approval: boolean;
  auto: boolean;
  /** A bare "nicht", "keine", "not", "no" the phrases did not take up. */
  negation: boolean;
}

/** The one state named: a `State`, null for none, `CONFLICT`. */
function one(states: States, negationIsNever = false): State | null | typeof CONFLICT {
  const never = states.never || (negationIsNever && states.negation);
  const named = (
    [
      ["never", never],
      ["approval", states.approval],
      ["auto", states.auto],
    ] as const
  )
    .filter(([, on]) => on)
    .map(([state]) => state);
  if (named.length > 1) return CONFLICT;
  return named[0] ?? null;
}

/** Words that say nothing about the state or the scope, on any scope. */
const FILLER_TOKENS: readonly string[] = [
  // who may
  "darf",
  "er",
  "may",
  "can",
  // "ist ok"
  "ist",
  "ok",
  "okay",
  // articles and prepositions
  "an",
  "to",
  "für",
  "for",
  "die",
  "der",
  "das",
  "den",
  "dem",
  "the",
  "a",
  // the currency
  "€",
  "eur",
  "euro",
  "euros",
];
/** What an action is about, one group per object; filler only on a scope of
 *  exactly one action whose label names its object. */
const OBJECT_NOUNS: readonly ReadonlySet<string>[] = [
  new Set(["rechnung", "rechnungen", "invoice", "invoices"]),
  new Set(["zahlung", "zahlungen", "payment", "payments"]),
  // prettier-ignore
  new Set([
    "mail", "mails", "e-mail", "e-mails", "email", "emails",
    "nachricht", "nachrichten", "message", "messages",
  ]),
];
/** "on its own" and its kin: the only state an allow shape's own words say. */
// prettier-ignore
const AUTO_TOKENS = [
  "selbst", "selbstständig", "selbständig", "selbststaendig", "selbstaendig",
  "on", "its", "own", "automatically", "allein", "alleine",
];
/** The single words that name a state after an otherwise-marker. */
// prettier-ignore
const STATE_WORDS: ReadonlySet<string> = new Set([
  ...AUTO_TOKENS.filter((t) => !["on", "its", "own"].includes(t)),
  "nie", "niemals", "never", "nicht", "not", "no", "kein", "keine",
  "fragen", "frag", "nachfragen", "ask", "approval", "freigabe",
]);
// prettier-ignore
const NEGATION_TOKENS: ReadonlySet<string> = new Set([
  "nicht", "not", "kein", "keine", "keinen", "no", "nie", "niemals", "never",
]);

/** The filler words for a rule on `scope` (`instant._filler`). */
function filler(catalog: readonly ConnectionActions[], scope: RuleScope): Set<string> {
  const words = new Set(FILLER_TOKENS);
  const conn = catalog.find((c) => c.connection === (scope.connection ?? null));
  if (!conn) return words;
  words.add(conn.connection.toLowerCase());
  const label = tokens(conn.label.toLowerCase());
  if (label.length === 1) words.add(label[0]);
  if (scope.tool != null) {
    const action = conn.actions.find((a) => a.tool === scope.tool);
    if (action) {
      const named = new Set(tokens(action.label.toLowerCase()));
      for (const w of named) words.add(w);
      for (const nouns of OBJECT_NOUNS) {
        if ([...nouns].some((n) => named.has(n))) for (const n of nouns) words.add(n);
      }
    }
  }
  return words;
}

/** How many states `segment` names, or null when a word is neither a state
 *  nor filler. */
function stateCount(
  segment: string,
  fill: ReadonlySet<string>,
  singles: ReadonlySet<string>,
): number | null {
  let count = 0;
  let rest = segment;
  for (const phrase of [APPROVAL_PHRASES, NEGATED_AUTO, AUTO_PHRASES]) {
    count += all(phrase, rest).length;
    rest = sub(phrase, rest, " ");
  }
  for (const token of tokens(rest.toLowerCase())) {
    if (singles.has(token)) count += 1;
    else if (!fill.has(token)) return null;
  }
  return count;
}

function oneState(segment: string, fill: ReadonlySet<string>, singles: ReadonlySet<string>) {
  return stateCount(segment, fill, singles) === 1;
}

function atMostOneState(segment: string, fill: ReadonlySet<string>): boolean {
  const n = stateCount(segment, fill, STATE_WORDS);
  return n === 0 || n === 1;
}

function splitOtherwise(rest: string): [string, string | null] {
  const found = OTHERWISE.exec(rest);
  if (found === null) return [rest, null];
  return [rest.slice(0, found.index), rest.slice(found.index + found[0].length)];
}

function statesOf(text: string): States {
  let rest = text;
  const approval = APPROVAL_PHRASES.test(rest);
  rest = sub(APPROVAL_PHRASES, rest, " ");
  const negatedAuto = NEGATED_AUTO.test(rest);
  rest = sub(NEGATED_AUTO, rest, " ");
  const auto = AUTO_PHRASES.test(rest);
  rest = sub(AUTO_PHRASES, rest, " ");
  return {
    never: NEVER_WORDS.test(rest),
    approval: approval || negatedAuto || APPROVAL_WORDS.test(rest),
    auto: auto || AUTO_WORDS.test(rest),
    negation: NEGATIONS.test(rest),
  };
}

// -- scope and fields ----------------------------------------------------------------

/** A literal for a pattern (no `\-`: the `u` flag refuses needless escapes). */
function escape(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&");
}

function names(text: string, conn: ConnectionActions): boolean {
  for (const name of new Set([conn.label, conn.connection])) {
    if (name && re(`(?<![${W}-])${escape(asciiLower(name))}(?![${W}-])`).test(text)) return true;
  }
  return false;
}

/** The one connection the text names; `{}` for none, null for several. */
function namedScope(text: string, catalog: readonly ConnectionActions[]): RuleScope | null {
  const named = catalog.filter((c) => names(text, c));
  if (named.length > 1) return null;
  return named.length === 1 ? { connection: named[0].connection } : {};
}

function limitScope(
  text: string,
  catalog: readonly ConnectionActions[],
  hint: RuleScope | null,
): [RuleScope, string[] | null] | null {
  if (hint === null) {
    const named = namedScope(text, catalog);
    if (named === null || named.connection == null) return null;
    return [named, null];
  }
  if (hint.connection == null) return null;
  const scope: RuleScope = { connection: hint.connection };
  if (hint.tool != null) return [scope, [hint.tool]];
  if (hint.kind == null && (hint.exceptTools ?? []).length === 0) return [scope, null];
  const conn = catalog.find((c) => c.connection === hint.connection);
  // A limit counts every call of a tool (`instant._limit_scope`).
  const tools = (conn ? scopeActions(hint, conn) : [])
    .filter((a) => hint.kind == null || kindsOf(a.tier, a.right).has(hint.kind))
    .map((a) => a.tool);
  return tools.length > 0 ? [scope, tools] : null;
}

function amountField(fields: readonly FieldOption[]): FieldOption | null {
  const numbers = fields.filter((f) => f.type === "number" && f.ref.source === "capa");
  const eur = numbers.filter((f) => f.ref.key === VALUE_EUR);
  if (eur.length > 0) return eur[0];
  return numbers.length === 1 ? numbers[0] : null;
}

function recipientFields(fields: readonly FieldOption[]): FieldOption[] | null {
  const out: FieldOption[] = [];
  for (const f of fields) {
    if (f.ref.source === "capa" && f.ref.key === RECIPIENT_DOMAIN_KEY) return null;
    if (
      f.ref.source === "arg" &&
      ["to", "recipient", "recipients", "email", "cc", "bcc"].includes(
        (f.ref.path ?? "").toLowerCase(),
      )
    ) {
      if (f.type !== "text") return null;
      out.push(f);
    }
  }
  return out;
}

/** A field locator with only the keys that are set. */
function cleanRef(ref: FieldRef): FieldRef {
  const out: FieldRef = { source: ref.source };
  if (ref.path != null) out.path = ref.path;
  if (ref.key != null) out.key = ref.key;
  if (ref.checkPath != null) out.checkPath = ref.checkPath;
  return out;
}

// -- the parser ----------------------------------------------------------------------

function conditionsFor(
  s: Shape,
  fields: readonly FieldOption[],
  then: State,
  internalDomains: readonly string[],
): RuleCondition[] | null {
  if (s.kind === "upper" || s.kind === "lower" || s.kind === "between") {
    const amt = amountField(fields);
    if (amt === null || s.op === null) return null;
    const value = s.op === "between" ? [...s.values] : s.values[0];
    return [{ field: cleanRef(amt.ref), type: "number", op: s.op, value, then }];
  }
  const recipients = recipientFields(fields);
  if (!recipients || recipients.length === 0) return null;
  let values: string[];
  if (s.kind === "internal") {
    values = [];
    for (const domain of internalDomains) {
      let clean = asciiLower(pyStrip(domain));
      if (clean.startsWith("@")) clean = clean.slice(1);
      if (isFreeMail(clean)) continue; // a public provider is never internal
      if (normalisedAddress(`x@${clean}`) === null) return null;
      if (!values.includes(`@${clean}`)) values.push(`@${clean}`);
    }
    if (values.length === 0) return null;
  } else {
    values = s.values.map(String);
  }
  if ((s.kind === "allow" || s.kind === "internal") && recipients.length !== 1) return null;
  return recipients.flatMap((f) =>
    values.map(
      (v): RuleCondition => ({
        field: cleanRef(f.ref),
        type: "text",
        op: v.startsWith("@") ? "ends_with" : "eq",
        value: v,
        then,
      }),
    ),
  );
}

export interface InstantContext {
  catalog: ConnectionActions[];
  scopeHint?: RuleScope;
  internalDomains: string[];
}

/** `text` as a rule draft, or null for the interpreter. */
export function parseInstant(text: string, ctx: InstantContext): RuleDraft | null {
  const { catalog, internalDomains } = ctx;
  const scopeHint: RuleScope | null = ctx.scopeHint ?? null;
  const raw = pyStrip(text);
  if (!raw || [...raw].length > MAX_TEXT || hasAtLookalike(raw)) return null;
  // Digits of another script: the two parsers cannot read them alike.
  if (/[^0-9]/u.test((raw.match(/\p{Nd}/gu) ?? []).join(""))) return null;
  // Dotless and dotted I: Python's IGNORECASE folds them to i, `iu` does not.
  if (/[\u0131\u0130]/u.test(raw)) return null;
  const norm = asciiLower(raw.normalize("NFC"));
  if (UNSUPPORTED.test(norm)) return null;
  const found = shapes(norm);
  if (found === null || found.length > 1) return null;
  const s = found[0] ?? null;
  const rest = without(norm, s);
  if (CUR_RE.test(rest) || rest.includes("@") || PER_PERIOD.test(rest)) return null;
  const [head, tail] = splitOtherwise(rest);
  if (tail !== null && s !== null && head.length < s.start) return null;
  let first = statesOf(head);
  const other = tail !== null ? statesOf(tail) : null;
  // The filler words belong to the scope the rule is on.
  const on = scopeHint !== null ? scopeHint : namedScope(norm, catalog);
  if (on === null) return null;
  const words = filler(catalog, on);
  if (s !== null && !s.words.every((w) => words.has(w.toLowerCase()))) return null;
  if (tail !== null && !oneState(tail, words, STATE_WORDS)) return null;
  if (s === null) {
    if (!oneState(head, words, STATE_WORDS)) return null;
  } else if (s.kind === "deny") {
    if (!oneState(head, words, NEGATION_TOKENS)) return null;
    first = { ...first, never: true, negation: false };
  } else if (!atMostOneState(head, words)) {
    return null;
  }
  if (first.negation || (other !== null && other.negation && s === null)) return null;

  let scope: RuleScope | null;
  let limit: RuleLimit | null = null;
  let conditions: RuleCondition[] = [];
  let state: State | null;
  if (s === null || s.kind === "limit") {
    if (other !== null) return null;
    const said = one(first);
    if (said === CONFLICT) return null;
    if (s === null) {
      if (said === null) return null;
      scope = scopeHint !== null ? scopeHint : namedScope(norm, catalog);
      if (scope === null) return null;
      state = said;
    } else {
      if (
        said !== null &&
        scopeHint !== null &&
        (scopeHint.tool != null ||
          scopeHint.kind != null ||
          (scopeHint.exceptTools ?? []).length > 0)
      ) {
        return null; // the limit's state would hold wider than the hint
      }
      const limited = limitScope(norm, catalog, scopeHint);
      if (limited === null) return null;
      const [limitedScope, tools] = limited;
      scope = limitedScope;
      limit = { max: s.values[0] as number, per: s.values[1] as RuleLimit["per"] };
      if (tools !== null) limit.tools = tools;
      state = said;
    }
  } else {
    scope = scopeHint !== null ? scopeHint : namedScope(norm, catalog);
    if (scope === null) return null;
    const fields = scopeFields(scope, catalog);
    const otherwise = other !== null ? one(other, true) : null;
    if (otherwise === CONFLICT) return null;
    let then: State;
    if (ALLOW_SHAPES.has(s.kind)) {
      if (first.never || first.approval) return null;
      if (otherwise === "auto") return null;
      state = otherwise ?? "approval";
      then = "auto";
    } else {
      const said = one(first);
      if (said === CONFLICT || said === "auto") return null;
      if (s.kind === "deny" && said !== "never") return null;
      then = said ?? "approval";
      if (otherwise !== null && STATE_RANK[otherwise] >= STATE_RANK[then]) return null;
      state = otherwise;
    }
    const conds = conditionsFor(s, fields, then, internalDomains);
    if (conds === null) return null;
    conditions = conds;
  }
  if (scopeHint === null && (state === "auto" || conditions.some((c) => c.then === "auto"))) {
    return null; // never "on its own" for a scope the person did not pick
  }
  const rule: GuardrailRule = {
    id: newRuleId(),
    scope: cleanScope(scope),
    state,
    conditions,
    limit,
    text: raw,
    accepted: false,
    origin: "user",
  };
  if (!validRule(rule)) return null;
  if (checkRule(rule, catalog).check !== "checkable") return null;
  const [de, en] = understoodAs(rule, catalog);
  return {
    rule: { ...rule, understoodAs: de },
    understoodAsDe: de,
    understoodAsEn: en,
    via: "instant",
    hints: draftHints(rule),
  };
}

function cleanScope(scope: RuleScope): RuleScope {
  const out: RuleScope = {};
  if (scope.connection != null) out.connection = scope.connection;
  if (scope.tool != null) out.tool = scope.tool;
  if (scope.kind != null) out.kind = scope.kind as ActionKind;
  if ((scope.exceptTools ?? []).length > 0) out.exceptTools = [...(scope.exceptTools ?? [])];
  if (scope.ownAction != null) out.ownAction = scope.ownAction;
  return out;
}

/** What the backend's model validators refuse (`RuleScope._shape`, a limit's
 *  `max >= 0`). */
function validRule(rule: GuardrailRule): boolean {
  const s = rule.scope;
  const except = s.exceptTools ?? [];
  if (s.tool != null && s.connection == null) return false;
  if (except.length > 0 && (s.tool != null || s.connection == null)) return false;
  if (rule.limit != null && !(rule.limit.max >= 0)) return false;
  return true;
}
