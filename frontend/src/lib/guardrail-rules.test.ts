import { describe, expect, it } from "vitest";
import {
  basicState,
  offeredOps,
  OPS_BY_TYPE,
  opLabel,
  rowState,
  ruleFromAny,
  ruleForSave,
  scopeWithin,
  currentStatus,
  sameContent,
  statusesOf,
  UI_OPS_BY_TYPE,
  type ActionEntry,
  type BasicSetting,
  type ConnectionActions,
  type FieldOption,
  type GuardrailRule,
  type RiskTier,
  type State,
} from "@/lib/guardrail-rules";

// The backend's table (`evaluate._AUTO_TIERS`): read always runs, deleting
// and irreversible actions never run on their own from the tile alone.
const TILE_TABLE: [BasicSetting, RiskTier, State][] = [
  ["vorsichtig", "read", "auto"],
  ["vorsichtig", "write", "approval"],
  ["vorsichtig", "outward", "approval"],
  ["vorsichtig", "destructive", "approval"],
  ["vorsichtig", "irreversible", "approval"],
  ["ausgewogen", "read", "auto"],
  ["ausgewogen", "write", "auto"],
  ["ausgewogen", "outward", "approval"],
  ["ausgewogen", "destructive", "approval"],
  ["ausgewogen", "irreversible", "approval"],
  ["selbststaendig", "read", "auto"],
  ["selbststaendig", "write", "auto"],
  ["selbststaendig", "outward", "auto"],
  ["selbststaendig", "destructive", "approval"],
  ["selbststaendig", "irreversible", "approval"],
];

const SEND: ActionEntry = {
  tool: "mail_send",
  label: "Mail senden",
  kind: "outward",
  tier: "outward",
  right: "modify",
  fields: [],
};
const DELETE: ActionEntry = {
  tool: "mail_delete",
  label: "Mail löschen",
  kind: "delete",
  tier: "destructive",
  right: "modify",
  fields: [],
};
const MAIL: ConnectionActions = {
  connection: "email",
  label: "E-Mail",
  actions: [SEND, DELETE],
  connectionFields: [],
  schemaKnown: true,
};

function rule(partial: Partial<GuardrailRule>): GuardrailRule {
  return {
    id: "r-1",
    scope: {},
    state: null,
    conditions: [],
    accepted: true,
    origin: "user",
    ...partial,
  };
}

describe("basicState", () => {
  it.each(TILE_TABLE)("basicState(%s, %s) = %s", (basic, tier, state) => {
    expect(basicState(basic, tier)).toBe(state);
  });

  it("tiles never make delete auto", () => {
    expect(basicState("selbststaendig", "destructive")).toBe("approval");
    expect(basicState("selbststaendig", "irreversible")).toBe("approval");
  });
});

describe("rowState", () => {
  it("follows the tile while the row is not set", () => {
    const set = { basic: "ausgewogen" as const, rules: [] };
    expect(rowState(set, "email", SEND)).toEqual({
      state: "approval",
      source: "basic",
      ruleCount: 0,
    });
    expect(rowState({ ...set, basic: "selbststaendig" }, "email", SEND).state).toBe("auto");
  });

  it("keeps an explicit row and counts the other rules that apply", () => {
    const set = {
      basic: "selbststaendig" as const,
      rules: [
        rule({ id: "row", scope: { connection: "email", tool: "mail_send" }, state: "never" }),
        rule({ id: "wide", scope: { kind: "outward" }, state: "approval" }),
        rule({ id: "other", scope: { connection: "odoo" }, state: "never" }),
      ],
    };
    expect(rowState(set, "email", SEND)).toEqual({ state: "never", source: "row", ruleCount: 1 });
  });

  it("does not read a conditional rule on the action as its row", () => {
    const set = {
      basic: "ausgewogen" as const,
      rules: [
        rule({
          scope: { connection: "email", tool: "mail_send" },
          state: "approval",
          conditions: [
            {
              field: { source: "arg", path: "to" },
              type: "text",
              op: "ends_with",
              value: "@a.de",
              then: "auto",
            },
          ],
        }),
      ],
    };
    expect(rowState(set, "email", SEND)).toEqual({
      state: "approval",
      source: "basic",
      ruleCount: 1,
    });
  });
});

describe("comparisons", () => {
  it("mirrors the backend's op tables", () => {
    expect(OPS_BY_TYPE.number).toEqual(["gt", "gte", "lt", "lte", "between", "eq", "neq"]);
    expect([...UI_OPS_BY_TYPE.number].sort()).toEqual(["between", "gt", "lt"]);
    expect([...UI_OPS_BY_TYPE.text].sort()).toEqual(["contains", "ends_with", "eq"]);
    expect(UI_OPS_BY_TYPE.choice).toEqual(["one_of"]);
    expect([...UI_OPS_BY_TYPE.date].sort()).toEqual(["after", "before", "within_days"]);
    expect(UI_OPS_BY_TYPE.boolean).toEqual(["eq"]);
  });

  it("never offers contains where a match on an address loosens the rule", () => {
    const to: FieldOption = {
      ref: { source: "arg", path: "to" },
      label: "Empfänger",
      type: "text",
      ops: ["contains", "ends_with", "eq"],
    };
    const subject: FieldOption = {
      ...to,
      ref: { source: "arg", path: "subject" },
      label: "Betreff",
    };
    expect(offeredOps(to, "auto", "approval")).not.toContain("contains");
    expect(offeredOps(to, null, "auto")).not.toContain("contains");
    expect(offeredOps(to, "never", "approval")).toContain("contains");
    expect(offeredOps(subject, "auto", "approval")).toContain("contains");
  });

  it("words each comparison in both languages", () => {
    const de = (_en: string, de: string) => de;
    const en = (en: string) => en;
    expect(opLabel("gt", de)).toBe("über");
    expect(opLabel("ends_with", de)).toBe("endet auf");
    expect(opLabel("gt", en)).toBe("over");
  });
});

describe("scopeWithin", () => {
  it("keeps a proposal inside the picked scope", () => {
    expect(
      scopeWithin({ connection: "email", tool: "mail_send" }, { connection: "email" }, [MAIL]),
    ).toBe(true);
    expect(
      scopeWithin({ connection: "email" }, { connection: "email", tool: "mail_send" }, [MAIL]),
    ).toBe(false);
    expect(scopeWithin({}, { connection: "email" }, [MAIL])).toBe(false);
    expect(
      scopeWithin(
        { connection: "email", kind: "delete" },
        { connection: "email", tool: "mail_delete" },
        [MAIL],
      ),
    ).toBe(true);
  });
});

describe("the stored form", () => {
  it("reads the interpreter's snake_case proposal", () => {
    const read = ruleFromAny({
      id: "r-x",
      scope: { connection: "email", tool: null, kind: null, except_tools: [], own_action: null },
      state: "never",
      conditions: [
        {
          field: { source: "arg", path: "to", key: null, check_path: null },
          type: "text",
          op: "ends_with",
          value: "@x.de",
          then: null,
        },
      ],
      limit: null,
      text: "nie an @x.de",
      understood_as: null,
      accepted: false,
      origin: "user",
      risk_acknowledged: false,
      yields_to_conditions: false,
    });
    expect(read.scope).toEqual({ connection: "email" });
    expect(read.conditions[0].field).toEqual({ source: "arg", path: "to" });
    expect(read.text).toBe("nie an @x.de");
  });

  it("saves a rule without its status or lock", () => {
    const saved = ruleForSave({
      ...rule({ state: "never" }),
      status: { check: "checkable", detail: {} },
      locked: false,
    });
    expect(saved).not.toHaveProperty("status");
    expect(saved).not.toHaveProperty("locked");
  });
});

describe("what a rule does", () => {
  const base = rule({ scope: { connection: "email" }, state: "never", text: "nie" });

  it("ignores id, wording, acceptance and origin, and null versus missing", () => {
    expect(
      sameContent(base, {
        ...base,
        id: "other",
        text: "anders gesagt",
        understoodAs: "x",
        accepted: false,
        origin: "migrated",
        scope: { connection: "email", tool: null, exceptTools: [] },
      }),
    ).toBe(true);
  });

  it("tells apart what it does, and a text-only rule's words", () => {
    expect(sameContent(base, { ...base, state: "approval" })).toBe(false);
    expect(sameContent(base, { ...base, riskAcknowledged: true })).toBe(false);
    const asked = rule({ state: null, text: "nur werktags" });
    expect(sameContent(asked, { ...asked, text: "nur nachts" })).toBe(false);
  });

  it("hands a status on only for the content it was computed for", () => {
    const [entry] = Object.values(
      statusesOf([{ ...base, status: { check: "checkable", detail: {} } }]),
    );
    expect(currentStatus(base, entry)).toBe(entry);
    expect(currentStatus({ ...base, state: "approval" }, entry)).toBeUndefined();
    expect(currentStatus(base, { check: "checkable", detail: {} })).toBeUndefined();
  });
});
