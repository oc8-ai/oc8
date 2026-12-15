import { describe, expect, it } from "vitest";
import type { RuleSuggestion } from "@/lib/guardrails-api";
import { boundText, parseBound, suggestionText } from "@/lib/rule-suggestion-words";

const t_de = (_en: string, de: string) => de;
const t_en = (en: string) => en;

const UP_TO: RuleSuggestion = {
  id: "s-1",
  agentId: "a-1",
  connection: "odoo",
  connectionLabel: "Odoo",
  tool: "invoice_send",
  toolLabel: "Rechnung versenden",
  ownAction: null,
  ownActionLabel: null,
  tier: "write",
  pattern: "up_to",
  change: "new_rule",
  bound: 1900,
  oldBound: null,
  valueKind: "eur",
  fieldLabel: "Betrag",
  approved: 4,
  rejected: 1,
  highestApproved: 1940,
  lowestRejected: 8500,
  approvers: [
    { name: "Anna", you: false, count: 3 },
    { name: null, you: true, count: 1 },
  ],
  others: 0,
  domains: [],
  acceptedDomains: [],
  domainCounts: [],
  irreversibleSend: false,
  state: "open",
  ruleId: null,
  published: null,
  createdAt: "2026-12-12T09:00:00Z",
};

const ALWAYS: RuleSuggestion = {
  ...UP_TO,
  pattern: "always",
  bound: null,
  valueKind: "number",
  fieldLabel: null,
  approved: 6,
  rejected: 0,
  highestApproved: null,
  lowestRejected: null,
};

const DOMAINS: RuleSuggestion = {
  ...ALWAYS,
  connection: "mail",
  connectionLabel: "Mail",
  tool: "mail_send",
  toolLabel: "E-Mail senden",
  tier: "outward",
  pattern: "domains",
  approved: 12,
  rejected: 0,
  domains: ["kunde.de", "partner.de"],
  domainCounts: [
    { domain: "kunde.de", approved: 5 },
    { domain: "partner.de", approved: 7 },
  ],
};

describe("suggestionText", () => {
  it("words a domains suggestion", () => {
    const de = suggestionText(DOMAINS, t_de, "de");
    expect(de.evidence).toBe(
      "„E-Mail senden“ (nach außen) (Mail): 7× an @partner.de, 5× an @kunde.de freigegeben, nie abgelehnt",
    );
    expect(de.proposal).toBe(
      "→ Künftig an @kunde.de und @partner.de selbstständig, an alle anderen mit Freigabe?",
    );
    expect(de.shortEvidence).toBe("Das wird oft freigegeben: 7× an @partner.de, nie abgelehnt");
    const en = suggestionText({ ...DOMAINS, toolLabel: "Send mail" }, t_en, "en");
    expect(en.evidence).toBe(
      "“Send mail” (outward) (Mail): approved 7× to @partner.de, 5× to @kunde.de, never rejected",
    );
    expect(en.proposal).toBe(
      "→ From now on on its own to @kunde.de and @partner.de, to everyone else with approval?",
    );
    expect(en.shortEvidence).toBe("Often approved: 7× to @partner.de, never rejected");
  });

  it("names the domains already on their own", () => {
    const s = {
      ...DOMAINS,
      acceptedDomains: ["partner.de"],
      domainCounts: [DOMAINS.domainCounts[0]],
    };
    expect(suggestionText(s, t_de, "de").evidence).toBe(
      "„E-Mail senden“ (nach außen) (Mail): 5× an @kunde.de freigegeben, nie abgelehnt (schon selbstständig: @partner.de)",
    );
    expect(suggestionText(s, t_en, "en").evidence).toBe(
      "“E-Mail senden” (outward) (Mail): approved 5× to @kunde.de, never rejected (already on its own: @partner.de)",
    );
  });

  it("never names an address in a domains suggestion (D1)", () => {
    const words = suggestionText(DOMAINS, t_de, "de");
    for (const text of Object.values(words)) expect(text).not.toMatch(/\w@\w/);
  });

  it("words the card's short evidence, without the bulb (the card hides it from readers)", () => {
    expect(suggestionText(UP_TO, t_de, "de").shortEvidence).toBe(
      "Das wird oft freigegeben: 4× bis 1.940 €",
    );
    expect(suggestionText(UP_TO, t_en, "en").shortEvidence).toBe("Often approved: 4× up to €1,940");
    expect(suggestionText(ALWAYS, t_de, "de").shortEvidence).toBe(
      "Das wird oft freigegeben: 6×, nie abgelehnt",
    );
    expect(suggestionText(ALWAYS, t_en, "en").shortEvidence).toBe(
      "Often approved: 6×, never rejected",
    );
  });

  it("words the spec's example in German", () => {
    const s = suggestionText(UP_TO, t_de, "de");
    expect(s.heading).toBe("💡 Vorschlag aus deinen Freigaben");
    expect(s.evidence).toBe(
      "„Rechnung versenden“ (Odoo): 4× freigegeben, alle bis 1.940 € – 1× abgelehnt bei 8.500 €",
    );
    expect(s.proposal).toBe("→ Künftig bis 1.900 € selbstständig, darüber mit Freigabe?");
    expect(s.approvers).toBe("Freigegeben von: Anna (3×), du (1×)");
  });

  it("words the example in English", () => {
    const s = suggestionText(UP_TO, t_en, "en");
    expect(s.evidence).toBe(
      "“Rechnung versenden” (Odoo): approved 4×, all up to €1,940 – rejected 1× at €8,500",
    );
    expect(s.proposal).toBe("→ From now on on its own up to €1,900, above that with approval?");
    expect(s.approvers).toBe("Approved by: Anna (3×), you (1×)");
  });

  it("counts unnamed approvers as weitere", () => {
    const s = suggestionText({ ...UP_TO, others: 2 }, t_de, "de");
    expect(s.approvers).toBe("Freigegeben von: Anna (3×), du (1×), weitere (2×)");
  });

  it("names the viewer du even when the viewer is named", () => {
    const s = suggestionText(
      { ...UP_TO, approvers: [{ name: "Jana", you: true, count: 2 }] },
      t_de,
      "de",
    );
    expect(s.approvers).toBe("Freigegeben von: du (2×)");
  });

  it("shows record values as plain numbers", () => {
    const s = suggestionText({ ...UP_TO, valueKind: "number" }, t_de, "de");
    expect(s.proposal).toBe("→ Künftig bis 1.900 selbstständig, darüber mit Freigabe?");
    expect(s.evidence).not.toContain("€");
    expect(s.evidence).toContain("alle bis 1.940 – 1× abgelehnt bei 8.500");
  });

  it("words a raised bound old to new", () => {
    const s = suggestionText({ ...UP_TO, change: "raise_bound", oldBound: 500 }, t_de, "de");
    expect(s.proposal).toBe("→ Grenze von 500 € auf 1.900 € anheben?");
    const en = suggestionText({ ...UP_TO, change: "raise_bound", oldBound: 500 }, t_en, "en");
    expect(en.proposal).toBe("→ Raise the limit from €500 to €1,900?");
  });

  it("words always approved", () => {
    const s = suggestionText(ALWAYS, t_de, "de");
    expect(s.evidence).toBe("„Rechnung versenden“ (Odoo): 6× freigegeben, nie abgelehnt");
    expect(s.proposal).toBe("→ Künftig selbstständig?");
  });

  it("marks an outward action after the tool", () => {
    const s = suggestionText({ ...ALWAYS, tier: "outward" }, t_de, "de");
    expect(s.evidence).toBe(
      "„Rechnung versenden“ (nach außen) (Odoo): 6× freigegeben, nie abgelehnt",
    );
  });

  it("names an own action by its label", () => {
    const s = suggestionText(
      { ...ALWAYS, ownAction: "oa-1", ownActionLabel: "Mahnung schicken" },
      t_de,
      "de",
    );
    expect(s.evidence.startsWith("„Mahnung schicken“ (Odoo)")).toBe(true);
  });

  it("keeps cents of a bound that has them", () => {
    const s = suggestionText({ ...UP_TO, bound: 19.5 }, t_de, "de");
    expect(s.proposal).toBe("→ Künftig bis 19,50 € selbstständig, darüber mit Freigabe?");
  });
});

describe("parseBound", () => {
  it("takes any positive number", () => {
    expect(parseBound("5000")).toBe("5000");
    expect(parseBound(" 19.50 ")).toBe("19.5");
    expect(parseBound("007")).toBe("7");
    expect(parseBound("0.25")).toBe("0.25");
  });

  it("keeps a long bound exact, as a string", () => {
    expect(parseBound("9".repeat(28))).toBe("9".repeat(28));
    expect(parseBound("12345678901234567890")).toBe("12345678901234567890");
  });

  it("refuses zero, negatives, words and more than 28 integer digits", () => {
    for (const text of ["0", "0.00", "-5", "", "abc", "1e5", "1" + "0".repeat(28)]) {
      expect(parseBound(text)).toBe("invalid");
    }
  });
});

describe("boundText", () => {
  it("writes a bound without an exponent", () => {
    expect(boundText(1900)).toBe("1900");
    expect(boundText(19.5)).toBe("19.5");
    expect(boundText(1e27)).toBe("1" + "0".repeat(27));
    expect(boundText(1e27)).not.toContain("e");
    expect(boundText(null)).toBe("");
  });
});
