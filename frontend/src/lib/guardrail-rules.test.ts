import { describe, expect, it } from "vitest";
import {
  basicState,
  canonicalDomain,
  fieldKey,
  offeredOps,
  OPS_BY_TYPE,
  opLabel,
  rowState,
  ruleContent,
  ruleFromAny,
  ruleForSave,
  scopeFields,
  scopeWithin,
  currentStatus,
  sameContent,
  statusesOf,
  UI_OPS_BY_TYPE,
  understoodAs,
  type ActionEntry,
  type ActionKind,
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

// -- stage 2: record conditions, own actions, the test's evidence ----------------

import {
  checkRule,
  fieldKey as stage2FieldKey,
  formatTestEvidence,
  type CheckPath,
  type OwnAction,
} from "@/lib/guardrail-rules";
import { ODOO as ODOO_FIXTURE } from "@/test/guardrail-fixtures";

const RECORD_CP: CheckPath = {
  readTool: "partner_read",
  fromCall: { record_id: "record_id" },
  idArg: "record_id",
  fixed: { model: "account.move" },
  callGuard: { model: "account.move" },
  responseId: "record.id",
  field: "record.amount_total",
};

const RECORD_RULE = {
  id: "rec",
  scope: { connection: "odoo", tool: "invoice_send" },
  state: null,
  conditions: [
    {
      field: { source: "record" as const, checkPath: RECORD_CP },
      type: "number" as const,
      op: "gt" as const,
      value: 1000,
      then: "approval" as const,
    },
  ],
  accepted: true,
  origin: "user" as const,
};

const CONFIRM: OwnAction = {
  id: "oa_1",
  label: "Rechnung als bezahlt senden",
  connection: "odoo",
  tool: "invoice_send",
  match: { paid: true },
};

describe("stage 2 in the browser", () => {
  it("checkRule waits for the test of a record condition", () => {
    const found = checkRule(RECORD_RULE, [ODOO_FIXTURE]);
    expect(found).toEqual({ check: "pending", detail: { reason: "test_pending" } });
  });

  it("never answers stage_not_available any more", () => {
    const own = { ...RECORD_RULE, id: "own", conditions: [], state: "auto" as const };
    own.scope = { ...own.scope, ownAction: "oa_1" } as typeof own.scope;
    expect(JSON.stringify(checkRule(own, [ODOO_FIXTURE], [CONFIRM]))).not.toContain(
      "stage_not_available",
    );
  });

  it("refuses a record condition on more than one action", () => {
    const wide = { ...RECORD_RULE, scope: { connection: "odoo" } };
    expect(checkRule(wide, [ODOO_FIXTURE]).detail.reason).toBe("record_scope_unsupported");
  });

  it("says that a rule on an action that is not of its kind never applies", () => {
    const of = (kind: ActionKind) => ({
      ...RECORD_RULE,
      state: "never" as const,
      conditions: [],
      scope: { connection: "odoo", tool: "invoice_send", kind },
    });
    expect(checkRule(of("outward"), [ODOO_FIXTURE]).check).toBe("checkable");
    expect(checkRule(of("delete"), [ODOO_FIXTURE])).toEqual({
      check: "uncheckable",
      detail: { reason: "kind_not_of_tool" },
    });
  });

  it("knows the kinds an action has depending on its arguments", () => {
    const conn = {
      ...ODOO_FIXTURE,
      actions: ODOO_FIXTURE.actions.map((a) =>
        a.tool === "invoice_send" ? { ...a, skippedTier: "write" as const } : a,
      ),
    };
    const of = (kind: ActionKind | null) => ({
      ...RECORD_RULE,
      state: "auto" as const,
      conditions: [],
      scope: { connection: "odoo", tool: "invoice_send", kind },
    });
    expect(checkRule(of("write"), [conn]).check).toBe("checkable");
    expect(checkRule(of("outward"), [conn]).check).toBe("checkable");
    expect(checkRule(of("delete"), [conn]).detail.reason).toBe("kind_not_of_tool");
    // The whole action is wider than what of it goes outward.
    const whole = { connection: "odoo", tool: "invoice_send" };
    expect(scopeWithin(whole, { connection: "odoo", kind: "outward" }, [conn])).toBe(false);
    expect(scopeWithin(whole, { connection: "odoo", kind: "change" }, [conn])).toBe(true);
    expect(scopeWithin(whole, { connection: "odoo", kind: "outward" }, [ODOO_FIXTURE])).toBe(true);
    // The words name the part of the action the rule is for, and only then.
    expect(understoodAs(of("write"), [conn])[0]).toContain("nur was schreibt");
    expect(understoodAs(of("write"), [conn])[1]).toContain("only what writes");
    expect(understoodAs(of("change"), [conn])[0]).not.toContain("nur");
    expect(understoodAs(of("outward"), [ODOO_FIXTURE])[0]).not.toContain("nur");
  });

  it("refuses a read action the connection does not offer as a read", () => {
    const rule = {
      ...RECORD_RULE,
      conditions: [
        {
          ...RECORD_RULE.conditions[0],
          field: {
            source: "record" as const,
            checkPath: { ...RECORD_CP, readTool: "invoice_send" },
          },
        },
      ],
    };
    expect(checkRule(rule, [ODOO_FIXTURE]).detail.reason).toBe("read_tool_not_offered");
  });

  it("checks an own-action rule like own_actions.check, without schemas", () => {
    const rule = {
      ...RECORD_RULE,
      id: "own",
      state: "auto" as const,
      conditions: [],
      scope: { connection: "odoo", tool: "invoice_send", ownAction: "oa_1" },
    };
    expect(checkRule(rule, [ODOO_FIXTURE], []).detail.reason).toBe("unknown_own_action");
    const ok = checkRule(rule, [ODOO_FIXTURE], [CONFIRM]);
    expect(ok.check).toBe("checkable");
    expect(ok.detail.how).toBe("Erkannt am Aufruf 'invoice_send' mit paid = true");
    const unlisted = { ...ODOO_FIXTURE, schemaKnown: false };
    expect(checkRule(rule, [unlisted], [CONFIRM])).toEqual({
      check: "pending",
      detail: { reason: "schema_unknown" },
    });
    expect(
      checkRule({ ...rule, limit: { max: 3, per: "day" } }, [ODOO_FIXTURE], [CONFIRM]),
    ).toEqual({ check: "uncheckable", detail: { reason: "limit_scope_unsupported" } });
  });

  it("keys a check path the same with or without empty fixed and guard", () => {
    const bare: CheckPath = { ...RECORD_CP };
    delete bare.fixed;
    delete bare.callGuard;
    expect(stage2FieldKey({ source: "record", checkPath: bare })).toBe(
      stage2FieldKey({ source: "record", checkPath: { ...bare, fixed: {}, callGuard: {} } }),
    );
  });

  it("keys a record field by its sorted-key check path, like the server", () => {
    const shuffled = Object.fromEntries(Object.entries(RECORD_CP).reverse()) as CheckPath;
    const a = stage2FieldKey({ source: "record", checkPath: RECORD_CP });
    const b = stage2FieldKey({ source: "record", checkPath: shuffled });
    expect(a).toBe(b);
    expect(a.split("\u0000")[1].startsWith('{"callGuard"')).toBe(true);
  });

  it("formats the test evidence like the spec", () => {
    const e = { index: 0, readTool: "get_record", exampleId: "RE-2026-0412", value: 3240 };
    expect(formatTestEvidence(e, "de", "number", true)).toBe("Test an RE-2026-0412: 3.240,00 €");
    expect(formatTestEvidence(e, "en", "number", true)).toBe("Tested on RE-2026-0412: €3,240.00");
    // A number not known to be money is a plain number.
    expect(formatTestEvidence({ ...e, value: 5 }, "de", "number")).toBe("Test an RE-2026-0412: 5");
    expect(formatTestEvidence(e, "de", "number")).toBe("Test an RE-2026-0412: 3.240");
    expect(formatTestEvidence({ ...e, value: 1234.567 }, "en", "number")).toBe(
      "Tested on RE-2026-0412: 1,234.57",
    );
    expect(formatTestEvidence({ ...e, value: "draft" }, "de", "text")).toBe(
      "Test an RE-2026-0412: draft",
    );
    // Somebody who may not see the record gets neither its number nor its value.
    const hidden = { ...e, exampleId: null, value: null };
    expect(formatTestEvidence(hidden, "de", "number")).toBe("Getestet");
    expect(formatTestEvidence(hidden, "en", "number")).toBe("Tested");
  });

  it("shows an own action's row by its own rule only", () => {
    const ownRow = {
      tool: "invoice_send",
      label: "Rechnung als bezahlt senden",
      kind: "outward" as const,
      tier: "outward" as const,
      right: "modify",
      fields: [],
      ownActionId: "oa_1",
    };
    const set = {
      basic: "ausgewogen" as const,
      rules: [
        {
          id: "g",
          scope: { connection: "odoo", tool: "invoice_send" },
          state: "never" as const,
          conditions: [],
          accepted: true,
          origin: "user" as const,
        },
        {
          id: "o",
          scope: { connection: "odoo", tool: "invoice_send", ownAction: "oa_1" },
          state: "auto" as const,
          conditions: [],
          accepted: true,
          origin: "user" as const,
        },
      ],
    };
    expect(rowState(set, "odoo", ownRow)).toEqual({ state: "auto", source: "row", ruleCount: 0 });
    const generic = { ...ownRow, ownActionId: undefined, label: "Rechnung senden" };
    expect(rowState(set, "odoo", generic)).toEqual({ state: "never", source: "row", ruleCount: 0 });
  });

  it("reads a stored snake_case check path back in camelCase", () => {
    const back = ruleFromAny({
      id: "x",
      scope: { connection: "odoo", tool: "invoice_send" },
      conditions: [
        {
          field: {
            source: "record",
            check_path: {
              read_tool: "get_record",
              from_call: { record_id: "record_id" },
              id_arg: "record_id",
              fixed: { model: "account.move" },
              call_guard: { model: "account.move" },
              response_id: "record.id",
              field: "record.amount_total",
            },
          },
          type: "number",
          op: "gt",
          value: 1,
        },
      ],
    });
    expect(back.conditions[0].field.checkPath).toEqual({ ...RECORD_CP, readTool: "get_record" });
  });
});

// -- every recipient ("Empfänger (alle)") -------------------------------------------

const RECIPIENTS: FieldOption = {
  ref: { source: "recipients" },
  label: "Empfänger (alle)",
  type: "text",
  ops: ["all_in_domains"],
};
const MAIL_SEND: ActionEntry = {
  tool: "mail_send",
  label: "E-Mail senden",
  kind: "outward",
  tier: "outward",
  right: "modify",
  fields: [RECIPIENTS],
};
const MAIL_RECIPIENTS: ConnectionActions = {
  connection: "mail",
  label: "Mail",
  actions: [MAIL_SEND],
  connectionFields: [],
  schemaKnown: false,
};

function domainsRule(
  domains: string[],
  then: State = "auto",
  state: State | null = null,
  scope: GuardrailRule["scope"] = { connection: "mail", tool: "mail_send", kind: "outward" },
): GuardrailRule {
  return rule({
    id: "learned",
    scope,
    state,
    origin: "learned",
    yieldsToConditions: true,
    conditions: [
      { field: { source: "recipients" }, type: "text", op: "all_in_domains", value: domains, then },
    ],
  });
}

const LEARNED_DOMAINS_2 = domainsRule(["kunde.de", "partner.de"]);

describe("every recipient", () => {
  it("words a domain rule like the server", () => {
    expect(understoodAs(LEARNED_DOMAINS_2, [MAIL_RECIPIENTS])).toEqual([
      "E-Mail senden (Mail): wenn jeder Empfänger bei @kunde.de oder @partner.de ist: selbstständig",
      "E-Mail senden (Mail): if every recipient is at @kunde.de or @partner.de: on its own",
    ]);
    const three = domainsRule(["partner.de", "kunde.de", "b.de"]);
    expect(understoodAs(three, [MAIL_RECIPIENTS])[0]).toBe(
      "E-Mail senden (Mail): wenn jeder Empfänger bei @partner.de, @kunde.de oder @b.de ist: selbstständig",
    );
    expect(understoodAs(domainsRule(["partner.de"]), [MAIL_RECIPIENTS])[1]).toBe(
      "E-Mail senden (Mail): if every recipient is at @partner.de: on its own",
    );
  });

  it("words a tightening domain rule as any recipient, subdomains too", () => {
    const deny = domainsRule(["konkurrenz.de", "b.de"], "never", "auto");
    expect(understoodAs(deny, [MAIL_RECIPIENTS])).toEqual([
      "E-Mail senden (Mail): wenn ein Empfänger bei @konkurrenz.de oder @b.de ist " +
        "(auch Subdomains): nie; sonst selbstständig",
      "E-Mail senden (Mail): if any recipient is at @konkurrenz.de or @b.de " +
        "(subdomains too): never; otherwise on its own",
    ]);
  });

  it("checks a domain rule only on one tool", () => {
    for (const scope of [
      { connection: "mail" },
      { connection: "mail", kind: "outward" as const },
      {},
    ]) {
      expect(checkRule(domainsRule(["kunde.de"], "auto", null, scope), [MAIL_RECIPIENTS])).toEqual({
        check: "uncheckable",
        detail: { reason: "recipients_scope_unsupported" },
      });
    }
    const excepting = domainsRule(["kunde.de"], "auto", null, {
      connection: "mail",
      tool: "mail_send",
      exceptTools: ["x"],
    });
    expect(checkRule(excepting, [MAIL_RECIPIENTS]).detail.reason).toBe(
      "recipients_scope_unsupported",
    );
  });

  it("says how it checks a domain rule, without waiting for the listing", () => {
    expect(checkRule(LEARNED_DOMAINS_2, [MAIL_RECIPIENTS])).toEqual({
      check: "checkable",
      detail: {
        how:
          "Jeder Empfänger aus dem Aufruf (An, Cc, Bcc), jede Adresse einzeln. Adressen in " +
          "Text oder Betreff zählen nicht als Empfänger; eine Adresse in einem anderen Feld " +
          "macht den Aufruf unklar",
        how_en:
          "Every recipient of the call (to, cc, bcc), each address on its own. Addresses in " +
          "the body or subject don't count as recipients; an address in any other field " +
          "makes the call unclear",
      },
    });
  });

  it("offers every recipient only on one tool, with its one comparison", () => {
    const fields = (scope: GuardrailRule["scope"]) =>
      scopeFields(scope, [MAIL_RECIPIENTS]).map((f) => f.label);
    expect(fields({ connection: "mail", tool: "mail_send" })).toEqual(["Empfänger (alle)"]);
    expect(fields({ connection: "mail" })).toEqual([]);
    expect(fields({ connection: "mail", kind: "outward" })).toEqual([]);
    expect(offeredOps(RECIPIENTS, "auto", "approval")).toEqual(["all_in_domains"]);
    expect(offeredOps(RECIPIENTS, "never", "auto")).toEqual(["all_in_domains"]);
    expect(OPS_BY_TYPE.text).toContain("all_in_domains");
    expect(UI_OPS_BY_TYPE.text).not.toContain("all_in_domains");
    expect(opLabel("all_in_domains", (_en, de) => de)).toBe("jeder Empfänger bei");
    expect(opLabel("all_in_domains", (en) => en)).toBe("every recipient at");
  });

  it("canonicalises domains", () => {
    expect(canonicalDomain("@Partner.DE.")).toBe("partner.de");
    expect(canonicalDomain(" partner.de ")).toBe("partner.de");
    expect(canonicalDomain("xn--bcher-kva.de")).toBe("xn--bcher-kva.de");
    expect(canonicalDomain("a@b.de")).toBeNull();
    expect(canonicalDomain("bücher.de")).toBeNull();
    expect(canonicalDomain("localhost")).toBeNull();
    expect(canonicalDomain("")).toBeNull();
    expect(canonicalDomain("partner.de..")).toBeNull();
    expect(canonicalDomain("-a.de")).toBeNull();
    expect(canonicalDomain("@@a.de")).toBeNull();
  });

  it("hashes a recipients field like the server", () => {
    const sent = domainsRule(["kunde.de"]);
    sent.conditions[0].field = { source: "recipients", path: null, key: null, checkPath: null };
    const content = ruleContent(sent);
    expect(content).toContain('"field":{"source":"recipients"}');
    expect(sameContent(sent, domainsRule(["kunde.de"]))).toBe(true);
    expect(fieldKey({ source: "recipients" })).toBe("recipients\u0000");
  });

  it("reads a stored recipients condition back", () => {
    const back = ruleFromAny({
      id: "learned",
      scope: { connection: "mail", tool: "mail_send" },
      state: null,
      conditions: [
        {
          field: { source: "recipients" },
          type: "text",
          op: "all_in_domains",
          value: ["kunde.de"],
          then: "auto",
        },
      ],
    });
    expect(back.conditions[0].field).toEqual({ source: "recipients" });
  });
});
