import { describe, expect, it } from "vitest";

import { formatReasonContext } from "@/lib/approval-reason";

const en = (text: string) => text;
const de = (_: string, text: string) => text;
const rule = { code: "guardrail_approval" };

describe("formatReasonContext", () => {
  it("says how many records a bulk call changes, and what they are worth", () => {
    const context = { ...rule, effects: { records: 3, total: 900, partial: false } };
    expect(formatReasonContext(context, en)).toBe(
      "The agent's guardrails require approval for this action. " +
        "This one call changes 3 records with a total value of 900.",
    );
    expect(formatReasonContext(context, de)).toContain(
      "Dieser eine Aufruf ändert 3 Datensätze mit einem Gesamtwert von 900.",
    );
  });

  it("does not present a partly known value as the whole one", () => {
    const effects = { records: 2, total: 900, partial: true };
    expect(formatReasonContext({ ...rule, effects }, en)).toContain("at least 900.");
  });

  it("says that linked records will be deleted", () => {
    const context = { ...rule, effects: { deletes_linked: true } };
    expect(formatReasonContext(context, en)).toMatch(/It also deletes linked records\.$/);
    expect(formatReasonContext({ ...rule, effects: { records: 1 } }, en)).toMatch(
      /This one call changes 1 record\.$/,
    );
  });

  it("says how many linked records will be deleted, where that is known", () => {
    const told = (count: number, t: typeof en) =>
      formatReasonContext({ ...rule, effects: { deletes_linked: true, deletes_count: count } }, t);
    expect(told(1, en)).toMatch(/It also deletes 1 linked record\.$/);
    expect(told(3, en)).toMatch(/It also deletes 3 linked records\.$/);
    expect(told(1, de)).toMatch(/Dabei wird auch 1 verknüpfter Datensatz gelöscht\.$/);
    expect(told(3, de)).toMatch(/Dabei werden auch 3 verknüpfte Datensätze gelöscht\.$/);
  });

  it("says that a rule was held because another system has the name too", () => {
    const context = { ...rule, guardrail: { source: "shared_name", rule_id: "r1" } };
    expect(formatReasonContext(context, en)).toBe(
      "Another system has the same name as the one the agent's guardrails allow this for, " +
        "so it needs approval. Once one of them has another name, the rule applies again.",
    );
    expect(formatReasonContext(context, de)).toContain("Ein anderes System heißt genauso");
  });

  it("says that words from a messenger are why a read asks", () => {
    const context = { code: "messenger_words", right: "read" };
    expect(formatReasonContext(context, en)).toContain("written in a messenger");
    expect(formatReasonContext(context, de)).toContain("in einem Messenger geschrieben");
  });

  it("leaves every other call's reason as it was, and an unknown one to the detail", () => {
    expect(formatReasonContext(rule, en)).toBe(
      "The agent's guardrails require approval for this action.",
    );
    expect(formatReasonContext({ code: "new", effects: { records: 2 } }, en)).toBeNull();
  });
});
