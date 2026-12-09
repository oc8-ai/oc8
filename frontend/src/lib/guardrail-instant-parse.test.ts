// @vitest-environment node
// The browser's instant parser against the test vectors it shares with the
// backend (`backend/tests/guardrails/fixtures/instant_parse_cases.json`),
// read from the backend's own file so the two parsers cannot drift. Each
// case's `expected` is the backend test's `dump` of the draft: the rule's
// scope, state, conditions and limit in the stored snake_case form.
import fs from "node:fs";
import { describe, expect, it } from "vitest";
import { parseInstant } from "@/lib/guardrail-instant-parse";
import type {
  ConnectionActions,
  FieldOption,
  GuardrailRule,
  RuleDraft,
  RuleScope,
} from "@/lib/guardrail-rules";

type Json = Record<string, unknown>;

interface Case {
  text: string;
  scope_hint: Json | null;
  catalog_ref: string;
  internal_domains: string[];
  expected: Json | null;
  hints?: string[];
  note?: string;
}

const FIXTURE = new URL(
  "../../../backend/tests/guardrails/fixtures/instant_parse_cases.json",
  import.meta.url,
);
const data = JSON.parse(fs.readFileSync(FIXTURE, "utf8")) as {
  catalogs: Record<string, Json[]>;
  cases: Case[];
};

function field(raw: Json): FieldOption {
  const ref = raw.ref as Json;
  return {
    ref: {
      source: ref.source as FieldOption["ref"]["source"],
      ...(ref.path != null ? { path: ref.path as string } : {}),
      ...(ref.key != null ? { key: ref.key as string } : {}),
    },
    label: raw.label as string,
    type: raw.type as FieldOption["type"],
    ops: raw.ops as FieldOption["ops"],
    enumValues: (raw.enum_values as string[] | undefined) ?? [],
  };
}

/** ConnectionActions from their JSON form (the fixture's `catalogs`), as
 *  the API sends them (camelCase). */
function catalog(name: string): ConnectionActions[] {
  return data.catalogs[name].map((c) => ({
    connection: c.connection as string,
    label: c.label as string,
    actions: (c.actions as Json[]).map((a) => ({
      tool: a.tool as string,
      label: a.label as string,
      kind: a.kind as ConnectionActions["actions"][number]["kind"],
      tier: a.tier as ConnectionActions["actions"][number]["tier"],
      right: a.right as string,
      fields: (a.fields as Json[]).map(field),
    })),
    connectionFields: (c.connection_fields as Json[]).map(field),
    schemaKnown: c.schema_known as boolean,
  }));
}

function hint(raw: Json | null): RuleScope | undefined {
  if (raw === null) return undefined;
  const scope: RuleScope = {};
  if (raw.connection != null) scope.connection = raw.connection as string;
  if (raw.tool != null) scope.tool = raw.tool as string;
  if (raw.kind != null) scope.kind = raw.kind as RuleScope["kind"];
  if (raw.except_tools != null) scope.exceptTools = raw.except_tools as string[];
  if (raw.own_action != null) scope.ownAction = raw.own_action as string;
  return scope;
}

/** The fixture's `expected` form of a rule (the backend test's `dump`). */
function dump(rule: GuardrailRule): Json {
  const scope: Json = {};
  const s = rule.scope;
  if (s.connection != null) scope.connection = s.connection;
  if (s.tool != null) scope.tool = s.tool;
  if (s.kind != null) scope.kind = s.kind;
  if ((s.exceptTools ?? []).length > 0) scope.except_tools = s.exceptTools;
  if (s.ownAction != null) scope.own_action = s.ownAction;
  return {
    scope,
    state: rule.state,
    conditions: rule.conditions.map((c) => {
      const ref: Json = { source: c.field.source };
      if (c.field.path != null) ref.path = c.field.path;
      if (c.field.key != null) ref.key = c.field.key;
      if (c.field.checkPath != null) ref.check_path = c.field.checkPath;
      const out: Json = { field: ref, type: c.type, op: c.op, value: c.value };
      if (c.then != null) out.then = c.then;
      return out;
    }),
    limit:
      rule.limit == null
        ? null
        : {
            max: rule.limit.max,
            per: rule.limit.per,
            ...(rule.limit.tools != null ? { tools: rule.limit.tools } : {}),
          },
  };
}

function parse(c: Case): RuleDraft | null {
  return parseInstant(c.text, {
    catalog: catalog(c.catalog_ref),
    scopeHint: hint(c.scope_hint),
    internalDomains: c.internal_domains,
  });
}

const cases = data.cases.map(
  (c, i) => [`${String(i).padStart(2, "0")} ${c.text.trim().slice(0, 40)}`, c] as const,
);

describe("parseInstant", () => {
  it("runs every backend case", () => {
    expect(data.cases).toHaveLength(190);
  });

  it.each(cases)("parses %s like the backend", (_name, c) => {
    const draft = parse(c);
    expect(draft === null ? null : dump(draft.rule)).toEqual(c.expected);
    if (draft !== null) expect(draft.hints).toEqual(c.hints ?? []);
  });

  it.each(cases)("drafts %s unaccepted, with what it does", (_name, c) => {
    const draft = parse(c);
    if (draft === null) return;
    expect(draft.via).toBe("instant");
    expect(draft.rule.accepted).toBe(false);
    expect(draft.rule.origin).toBe("user");
    expect(draft.rule.text).toBe(c.text.trim());
    expect(draft.understoodAsDe).not.toBe("");
    expect(draft.understoodAsEn).not.toBe("");
    expect(draft.rule.understoodAs).toBe(draft.understoodAsDe);
  });

  it("words an amount rule as the backend does", () => {
    const draft = parseInstant("bis 5.000 €", {
      catalog: catalog("odoo"),
      scopeHint: { connection: "odoo" },
      internalDomains: [],
    });
    expect(draft?.understoodAsDe).toMatch(/bis 5\.000 €: selbstständig; sonst mit Freigabe$/);
    expect(draft?.understoodAsEn).toMatch(/up to €5,000: on its own; otherwise with approval$/);
  });
});
