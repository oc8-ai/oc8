import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const post = vi.fn();
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, post: (...a: unknown[]) => post(...a) } };
});

import { WasDarfErSection } from "@/components/guardrails/was-darf-er-section";
import { LanguageProvider } from "@/lib/i18n";
import type {
  AdminRow,
  ConnectionActions,
  GuardrailSet,
  RuleDraft,
  RuleScope,
  RuleStatus,
} from "@/lib/guardrail-rules";
import { MAIL, MAIL_WITH_CALENDAR, ODOO, rule } from "./guardrail-fixtures";

type Interpret = (text: string, scopeHint?: RuleScope) => Promise<RuleDraft | null>;

interface HarnessProps {
  initial: GuardrailSet;
  catalog?: ConnectionActions[];
  statuses?: Record<string, RuleStatus>;
  adminRows?: AdminRow[];
  mode?: "edit" | "compact" | "readonly";
  mayEdit?: boolean;
  onInterpret?: Interpret;
  onChange?: (next: GuardrailSet) => void;
  agentId?: string;
}

/** Statuses as the GET hands them over: each with the rule content it was
 *  computed for -- here the initial rule, unless the test names another. */
function withRules(
  statuses: Record<string, RuleStatus>,
  initial: GuardrailSet,
): Record<string, RuleStatus> {
  return Object.fromEntries(
    Object.entries(statuses).map(([id, status]) => [
      id,
      status.rule ? status : { ...status, rule: initial.rules.find((r) => r.id === id) },
    ]),
  );
}

function Harness({
  initial,
  catalog = [MAIL],
  statuses = {},
  adminRows = [],
  mode = "edit",
  mayEdit = true,
  onInterpret = vi.fn(async () => null),
  onChange,
  agentId,
}: HarnessProps) {
  const [value, setValue] = useState(initial);
  return (
    <WasDarfErSection
      value={value}
      onChange={(next) => {
        onChange?.(next);
        setValue(next);
      }}
      catalog={catalog}
      statuses={withRules(statuses, initial)}
      adminRows={adminRows}
      mode={mode}
      mayEdit={mayEdit}
      onInterpret={onInterpret}
      internalDomains={["firma.de"]}
      agentId={agentId}
    />
  );
}

function withLang(node: React.ReactNode) {
  return (
    <QueryClientProvider client={new QueryClient()}>
      <LanguageProvider>{node}</LanguageProvider>
    </QueryClientProvider>
  );
}

function renderSection(props: HarnessProps) {
  return render(withLang(<Harness {...props} />));
}

function row(tool: string): HTMLElement {
  return screen.getByTestId(`action-row-email-${tool}`);
}

function lastSet(spy: ReturnType<typeof vi.fn>): GuardrailSet {
  return spy.mock.calls.at(-1)![0] as GuardrailSet;
}

async function typeRule(text: string) {
  const box = screen.getByRole("textbox", { name: /Was soll er dürfen/ });
  fireEvent.change(box, { target: { value: text } });
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 200));
  });
  return box;
}

describe("WasDarfErSection", () => {
  beforeEach(() => {
    // jsdom has none; Radix Select scrolls its options into view.
    Element.prototype.scrollIntoView ??= () => {};
    window.localStorage.setItem("oc8-lang", "de");
  });

  it("all strings render in German with locale de", async () => {
    renderSection({ initial: { basic: "ausgewogen", rules: [] } });
    expect(await screen.findByText("Was darf er?")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Für alles, was etwas verändert, legst du fest: allein, nur mit Freigabe oder nie. Lesen ist immer erlaubt.",
      ),
    ).toBeInTheDocument();
    const tiles = screen.getByRole("radiogroup", { name: "Ausgangspunkt" });
    for (const tile of ["Vorsichtig", "Ausgewogen", "Selbstständig"]) {
      expect(within(tiles).getByRole("radio", { name: new RegExp(tile) })).toBeInTheDocument();
    }
    expect(within(tiles).getByRole("radio", { name: /Ausgewogen/ })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(
      screen.getByPlaceholderText("Was soll er dürfen – oder nicht? In eigenen Worten …"),
    ).toBeInTheDocument();
    for (const chip of ["bis … €", "nur interne Empfänger", "höchstens … pro Tag"]) {
      expect(screen.getByRole("button", { name: chip })).toBeInTheDocument();
    }
    expect(screen.getByText("Lesen ist immer erlaubt")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Aktion" })).toBeInTheDocument();
  });

  it("renders in English with locale en", async () => {
    window.localStorage.setItem("oc8-lang", "en");
    renderSection({ initial: { basic: "ausgewogen", rules: [] } });
    expect(await screen.findByText("What may it do?")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: /Balanced/ })).toBeInTheDocument();
  });

  it("shows 'aus Grundeinstellung' on rows without an explicit state", async () => {
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({ id: "row", scope: { connection: "email", tool: "mail_send" }, state: "never" }),
        ],
      },
    });
    await screen.findByText("Was darf er?");
    expect(within(row("draft_save")).getByText("aus Grundeinstellung")).toBeInTheDocument();
    expect(within(row("mail_send")).queryByText("aus Grundeinstellung")).toBeNull();
    expect(
      within(row("mail_send")).getByRole("button", { name: "wie Grundeinstellung" }),
    ).toBeInTheDocument();
  });

  it("changing the tile changes every row that follows it but not explicit rows", async () => {
    const onChange = vi.fn();
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({ id: "row", scope: { connection: "email", tool: "mail_send" }, state: "never" }),
        ],
      },
      onChange,
    });
    await screen.findByText("Was darf er?");
    expect(row("draft_save")).toHaveAttribute("data-row-state", "auto");
    expect(row("draft_save")).toHaveAttribute("data-row-source", "basic");
    expect(row("mail_send")).toHaveAttribute("data-row-state", "never");

    fireEvent.click(screen.getByRole("radio", { name: /Vorsichtig/ }));

    expect(lastSet(onChange).basic).toBe("vorsichtig");
    expect(row("draft_save")).toHaveAttribute("data-row-state", "approval");
    expect(row("mail_send")).toHaveAttribute("data-row-state", "never");
    expect(row("mail_send")).toHaveAttribute("data-row-source", "row");
  });

  it("clicking a state writes an accepted action rule; 'wie Grundeinstellung' removes it", async () => {
    const onChange = vi.fn();
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, onChange });
    await screen.findByText("Was darf er?");
    fireEvent.click(within(row("mail_send")).getByRole("radio", { name: /Nie/ }));
    const written = lastSet(onChange).rules;
    expect(written).toHaveLength(1);
    expect(written[0]).toMatchObject({
      scope: { connection: "email", tool: "mail_send" },
      state: "never",
      origin: "user",
      accepted: true,
    });
    fireEvent.click(within(row("mail_send")).getByRole("button", { name: "wie Grundeinstellung" }));
    expect(lastSet(onChange).rules).toHaveLength(0);
  });

  it("read rows offer only 'Nie'", async () => {
    renderSection({ initial: { basic: "ausgewogen", rules: [] } });
    await screen.findByText("Was darf er?");
    fireEvent.click(screen.getByRole("button", { name: "Aktion" }));
    fireEvent.click(await screen.findByRole("button", { name: /Mail lesen/ }));
    const read = row("mail_read");
    expect(within(read).getByRole("radio", { name: /Nie/ })).toBeInTheDocument();
    expect(within(read).queryByRole("radio", { name: /Selbstständig/ })).toBeNull();
    expect(within(read).queryByRole("radio", { name: /Mit Freigabe/ })).toBeNull();
  });

  it("shows a migrated read row with approval as it is, and resets it", async () => {
    const onChange = vi.fn();
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({
            id: "mig",
            scope: { connection: "email", tool: "mail_read" },
            state: "approval",
            origin: "migrated",
          }),
        ],
      },
      onChange,
    });
    await screen.findByText("Was darf er?");
    const read = row("mail_read");
    expect(read).toHaveAttribute("data-row-state", "approval");
    fireEvent.click(within(read).getByRole("button", { name: "wie Grundeinstellung" }));
    expect(lastSet(onChange).rules).toHaveLength(0);
  });

  it("delete row needs the warning before Selbstständig", async () => {
    const onChange = vi.fn();
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, onChange });
    await screen.findByText("Was darf er?");
    fireEvent.click(within(row("mail_delete")).getByRole("radio", { name: /Selbstständig/ }));
    expect(
      await screen.findByText(
        "Diese Aktion löscht oder ist nicht umkehrbar. Wirklich ohne Freigabe?",
      ),
    ).toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Ja, ohne Freigabe" }));
    expect(lastSet(onChange).rules[0]).toMatchObject({
      scope: { connection: "email", tool: "mail_delete" },
      state: "auto",
      riskAcknowledged: true,
    });
  });

  it("cancelling the warning writes nothing", async () => {
    const onChange = vi.fn();
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, onChange });
    await screen.findByText("Was darf er?");
    fireEvent.click(within(row("mail_delete")).getByRole("radio", { name: /Selbstständig/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Abbrechen" }));
    expect(onChange).not.toHaveBeenCalled();
  });

  it("instant pattern shows 'Verstanden als' without calling onInterpret", async () => {
    const onInterpret = vi.fn(async () => null);
    const onChange = vi.fn();
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, onInterpret, onChange });
    await screen.findByText("Was darf er?");
    await typeRule("nie an @konkurrenz.de");
    expect(screen.getByText(/Verstanden als/)).toBeInTheDocument();
    expect(screen.getByText(/endet auf @konkurrenz\.de: nie/)).toBeInTheDocument();
    expect(onInterpret).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    expect(onInterpret).not.toHaveBeenCalled();
    expect(lastSet(onChange).rules[0]).toMatchObject({
      state: null,
      accepted: true,
      text: "nie an @konkurrenz.de",
      conditions: [{ op: "ends_with", value: "@konkurrenz.de", then: "never" }],
    });
  });

  it("unknown text calls onInterpret, shows ⏳ and adds an unaccepted text-only rule at once", async () => {
    let resolve: (d: RuleDraft | null) => void = () => {};
    const onInterpret = vi.fn(() => new Promise<RuleDraft | null>((r) => (resolve = r)));
    const onChange = vi.fn();
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, onInterpret, onChange });
    await screen.findByText("Was darf er?");
    const box = await typeRule("Keine Mails an Neukunden");
    expect(screen.queryByText(/Verstanden als/)).toBeNull();
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onInterpret).toHaveBeenCalledWith("Keine Mails an Neukunden", undefined);
    expect(lastSet(onChange).rules[0]).toMatchObject({
      state: null,
      conditions: [],
      text: "Keine Mails an Neukunden",
      accepted: false,
    });
    expect(screen.getByText(/wird übersetzt/)).toBeInTheDocument();
    expect(box).toHaveValue("");
    await act(async () => resolve(null));
  });

  it("Übernehmen accepts the rule", async () => {
    const draft: RuleDraft = {
      rule: rule({
        id: "r-model",
        scope: { connection: "email", tool: "mail_send" },
        state: "approval",
        accepted: false,
      }),
      understoodAsDe: "Mail senden (E-Mail): mit Freigabe",
      understoodAsEn: "Mail senden (E-Mail): with approval",
      via: "model",
      hints: [],
    };
    const onInterpret = vi.fn(async () => draft);
    const onChange = vi.fn();
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, onInterpret, onChange });
    await screen.findByText("Was darf er?");
    const box = await typeRule("Mails an Neukunden nur nach Rücksprache");
    fireEvent.keyDown(box, { key: "Enter" });
    const textRuleId = lastSet(onChange).rules[0].id;
    expect(await screen.findByText("Mail senden (E-Mail): mit Freigabe")).toBeInTheDocument();
    expect(lastSet(onChange).rules[0].accepted).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    expect(lastSet(onChange).rules).toHaveLength(1);
    expect(lastSet(onChange).rules[0]).toMatchObject({
      id: textRuleId,
      scope: { connection: "email", tool: "mail_send" },
      state: "approval",
      accepted: true,
      text: "Mails an Neukunden nur nach Rücksprache",
    });
  });

  it("refuses a proposal wider than the picked scope", async () => {
    const draft: RuleDraft = {
      rule: rule({ id: "r-wide", scope: {}, state: "never", accepted: false }),
      understoodAsDe: "Alle Aktionen: nie",
      understoodAsEn: "Every action: never",
      via: "model",
      hints: [],
    };
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({ id: "t1", scope: { connection: "email" }, text: "nur werktags", accepted: false }),
        ],
      },
      statuses: {
        t1: {
          check: "pending",
          detail: {},
          interpretation: {
            rule: { ...draft.rule, scope: {} },
            understood_as_de: draft.understoodAsDe,
            understood_as_en: draft.understoodAsEn,
            via: "model",
            hints: [],
          },
        },
      },
    });
    await screen.findByText("Was darf er?");
    expect(screen.queryByRole("button", { name: "Übernehmen" })).toBeNull();
    expect(screen.getByText(/geht über „Gilt für“ hinaus/)).toBeInTheDocument();
  });

  it("text not understood says so, and 'ändern' puts the words back into the field", async () => {
    const onInterpret = vi.fn(async () => null);
    const onChange = vi.fn();
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, onInterpret, onChange });
    await screen.findByText("Was darf er?");
    const box = await typeRule("Keine Mails an Neukunden");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(
      await screen.findByText("konnte nicht übersetzt werden → dort immer mit Freigabe"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "ändern" }));
    expect(lastSet(onChange).rules).toHaveLength(0);
    await waitFor(() => expect(box).toHaveValue("Keine Mails an Neukunden"));
  });

  it("an edited rule is checked again until a new status arrives", async () => {
    const statuses: Record<string, RuleStatus> = { x: { check: "checkable", detail: {} } };
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({
            id: "x",
            scope: { connection: "email", kind: "outward" },
            state: "never",
            text: "x",
          }),
        ],
      },
      statuses,
    });
    const card = await screen.findByTestId("rule-card-x");
    expect(within(card).getByText(/prüfbar/)).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: "Bearbeiten" }));
    fireEvent.click(within(card).getByRole("radio", { name: /Mit Freigabe/ }));
    fireEvent.click(within(card).getByRole("button", { name: "Fertig" }));
    expect(within(screen.getByTestId("rule-card-x")).getByText(/wird geprüft/)).toBeInTheDocument();
  });

  it("a new status computed for the old content still says 'wird geprüft'", async () => {
    const old = rule({
      id: "x",
      scope: { connection: "email", kind: "outward" },
      state: "never",
      text: "x",
    });
    const props: HarnessProps = {
      initial: { basic: "ausgewogen", rules: [old] },
      statuses: { x: { check: "checkable", detail: {}, rule: old } },
    };
    const { rerender } = renderSection(props);
    const card = await screen.findByTestId("rule-card-x");
    fireEvent.click(within(card).getByRole("button", { name: "Bearbeiten" }));
    fireEvent.click(within(card).getByRole("radio", { name: /Mit Freigabe/ }));
    fireEvent.click(within(card).getByRole("button", { name: "Fertig" }));
    // A poll computed before the save: a new map, about the old rule.
    rerender(
      withLang(
        <Harness
          {...props}
          statuses={{ x: { check: "checkable", detail: {}, rule: { ...old } } }}
        />,
      ),
    );
    const after = screen.getByTestId("rule-card-x");
    expect(within(after).getByText(/wird geprüft/)).toBeInTheDocument();
    expect(within(after).queryByText(/prüfbar/)).toBeNull();
  });

  it("a new status computed for the current content shows its status", async () => {
    const old = rule({
      id: "x",
      scope: { connection: "email", kind: "outward" },
      state: "never",
      text: "x",
    });
    const props: HarnessProps = {
      initial: { basic: "ausgewogen", rules: [old] },
      statuses: { x: { check: "checkable", detail: {}, rule: old } },
    };
    const { rerender } = renderSection(props);
    const card = await screen.findByTestId("rule-card-x");
    fireEvent.click(within(card).getByRole("button", { name: "Bearbeiten" }));
    fireEvent.click(within(card).getByRole("radio", { name: /Mit Freigabe/ }));
    fireEvent.click(within(card).getByRole("button", { name: "Fertig" }));
    expect(within(screen.getByTestId("rule-card-x")).getByText(/wird geprüft/)).toBeInTheDocument();
    // The save's answer: about the rule as it is now (origin and wording
    // are no content).
    const saved = { ...old, state: "approval" as const, origin: "copilot" as const };
    rerender(
      withLang(
        <Harness {...props} statuses={{ x: { check: "uncheckable", detail: {}, rule: saved } }} />,
      ),
    );
    const after = screen.getByTestId("rule-card-x");
    expect(within(after).queryByText(/wird geprüft/)).toBeNull();
    expect(within(after).getByText(/nicht prüfbar/)).toBeInTheDocument();
  });

  it("ignores a proposal for other words or another scope", async () => {
    const asked = rule({ id: "t1", scope: {}, text: "nur werktags", accepted: false });
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [{ ...asked, scope: { connection: "email" } }],
      },
      statuses: {
        t1: {
          check: "pending",
          detail: {},
          rule: asked,
          interpretation: {
            rule: { id: "r", scope: { connection: "email" }, state: "never", conditions: [] },
            understood_as_de: "E-Mail: nie",
            understood_as_en: "E-Mail: never",
            via: "model",
            hints: [],
          },
        },
      },
    });
    const card = await screen.findByTestId("rule-card-t1");
    expect(within(card).queryByRole("button", { name: "Übernehmen" })).toBeNull();
    expect(within(card).getByText(/wird übersetzt/)).toBeInTheDocument();
  });

  it("changing a rule's scope makes it the person's own", async () => {
    const onChange = vi.fn();
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({
            id: "c",
            scope: { connection: "email", kind: "outward" },
            state: "approval",
            origin: "copilot",
          }),
        ],
      },
      onChange,
    });
    const card = await screen.findByTestId("rule-card-c");
    const scope = within(card).getByRole("combobox", { name: "Gilt für" });
    scope.focus();
    fireEvent.keyDown(scope, { key: "ArrowDown" });
    fireEvent.click(await screen.findByRole("option", { name: "Alles, was löscht" }));
    expect(lastSet(onChange).rules[0]).toMatchObject({
      scope: { connection: "email", kind: "delete" },
      origin: "user",
    });
  });

  it("editing a migrated rule makes it the person's own", async () => {
    const onChange = vi.fn();
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({
            id: "m",
            scope: { connection: "email", kind: "outward" },
            state: "never",
            origin: "migrated",
          }),
        ],
      },
      onChange,
    });
    const card = await screen.findByTestId("rule-card-m");
    fireEvent.click(within(card).getByRole("button", { name: "Bearbeiten" }));
    fireEvent.click(within(card).getByRole("radio", { name: /Mit Freigabe/ }));
    fireEvent.click(within(card).getByRole("button", { name: "Fertig" }));
    expect(lastSet(onChange).rules[0]).toMatchObject({ state: "approval", origin: "user" });
  });

  it("accepting a rule or changing its scope makes it the person's own", async () => {
    const onChange = vi.fn();
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({
            id: "c",
            scope: { connection: "email", kind: "outward" },
            state: "approval",
            origin: "copilot",
            accepted: false,
          }),
        ],
      },
      onChange,
    });
    const card = await screen.findByTestId("rule-card-c");
    fireEvent.click(within(card).getByRole("button", { name: "Übernehmen" }));
    expect(lastSet(onChange).rules[0]).toMatchObject({ accepted: true, origin: "user" });
  });

  it("accepting a proposal for an approval-card rule makes it the person's own", async () => {
    const onChange = vi.fn();
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({
            id: "t1",
            scope: { connection: "email" },
            text: "nur werktags",
            accepted: false,
            origin: "approval_card",
          }),
        ],
      },
      statuses: {
        t1: {
          check: "pending",
          detail: {},
          interpretation: {
            rule: {
              id: "r-x",
              scope: { connection: "email", tool: "mail_send" },
              state: "approval",
              conditions: [],
              accepted: false,
              origin: "approval_card",
            },
            understood_as_de: "Mail senden (E-Mail): mit Freigabe",
            understood_as_en: "Mail senden (E-Mail): with approval",
            via: "model",
            hints: [],
          },
        },
      },
      onChange,
    });
    fireEvent.click(await screen.findByRole("button", { name: "Übernehmen" }));
    expect(lastSet(onChange).rules[0]).toMatchObject({
      id: "t1",
      state: "approval",
      accepted: true,
      origin: "user",
    });
  });

  it("a proposal never brings its own risk acknowledgement", async () => {
    const onChange = vi.fn();
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({ id: "t1", scope: { connection: "email" }, text: "löschen ok", accepted: false }),
        ],
      },
      statuses: {
        t1: {
          check: "pending",
          detail: {},
          interpretation: {
            rule: {
              id: "r-x",
              scope: { connection: "email", tool: "mail_delete" },
              state: "auto",
              conditions: [],
              accepted: false,
              origin: "user",
              risk_acknowledged: true,
            },
            understood_as_de: "Mail löschen (E-Mail): selbstständig",
            understood_as_en: "Mail löschen (E-Mail): on its own",
            via: "model",
            hints: [],
          },
        },
      },
      onChange,
    });
    fireEvent.click(await screen.findByRole("button", { name: "Übernehmen" }));
    expect(
      await screen.findByText(
        "Diese Aktion löscht oder ist nicht umkehrbar. Wirklich ohne Freigabe?",
      ),
    ).toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("a change confirmed in the warning is checked again", async () => {
    const onChange = vi.fn();
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({
            id: "d",
            scope: { connection: "email", tool: "mail_delete" },
            state: "never",
            text: "d",
          }),
        ],
      },
      statuses: { d: { check: "checkable", detail: {} } },
      onChange,
    });
    const card = await screen.findByTestId("rule-card-d");
    fireEvent.click(within(card).getByRole("button", { name: "Bearbeiten" }));
    fireEvent.click(within(card).getByRole("radio", { name: /Selbstständig/ }));
    fireEvent.click(within(card).getByRole("button", { name: "Fertig" }));
    fireEvent.click(await screen.findByRole("button", { name: "Ja, ohne Freigabe" }));
    expect(lastSet(onChange).rules[0]).toMatchObject({ state: "auto", riskAcknowledged: true });
    expect(within(screen.getByTestId("rule-card-d")).getByText(/wird geprüft/)).toBeInTheDocument();
  });

  it("the tiles move with the arrow keys", async () => {
    const onChange = vi.fn();
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, onChange });
    const tiles = await screen.findByRole("radiogroup", { name: "Ausgangspunkt" });
    const balanced = within(tiles).getByRole("radio", { name: /Ausgewogen/ });
    expect(balanced).toHaveAttribute("tabindex", "0");
    expect(within(tiles).getByRole("radio", { name: /Vorsichtig/ })).toHaveAttribute(
      "tabindex",
      "-1",
    );
    fireEvent.keyDown(balanced, { key: "ArrowRight" });
    expect(lastSet(onChange).basic).toBe("selbststaendig");
    expect(within(tiles).getByRole("radio", { name: /Selbstständig/ })).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: "ArrowRight" });
    expect(lastSet(onChange).basic).toBe("vorsichtig");
  });

  it("an unread scoped rule says the system needs approval for everything", async () => {
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({ id: "t1", scope: { connection: "email" }, text: "nur werktags", accepted: false }),
        ],
      },
      statuses: { t1: { check: "pending", detail: {} } },
    });
    expect(
      await screen.findByText("Bis es geklärt ist, braucht E-Mail für alles eine Freigabe"),
    ).toBeInTheDocument();
  });

  it("shows each status: checking, checkable with its test, uncheckable with 'ändern'", async () => {
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({
            id: "a",
            scope: { connection: "email", kind: "outward" },
            state: "never",
            text: "a",
          }),
          rule({
            id: "b",
            scope: { connection: "email", kind: "delete" },
            state: "never",
            text: "b",
          }),
          rule({
            id: "c",
            scope: { connection: "email", kind: "write" },
            state: "never",
            text: "c",
          }),
        ],
      },
      statuses: {
        a: { check: "pending", detail: {} },
        b: {
          check: "checkable",
          detail: { how: "Gilt für jeden Aufruf", test: "Test an RE-1: 3.240,00 €" },
        },
        c: { check: "uncheckable", detail: { reason: "field_not_offered" } },
      },
    });
    const a = await screen.findByTestId("rule-card-a");
    expect(within(a).getByText(/wird geprüft/)).toBeInTheDocument();
    const b = screen.getByTestId("rule-card-b");
    expect(within(b).getByText(/prüfbar/)).toBeInTheDocument();
    expect(within(b).getByText("Test an RE-1: 3.240,00 €")).toBeInTheDocument();
    const c = screen.getByTestId("rule-card-c");
    expect(within(c).getByText(/nicht prüfbar → dort immer mit Freigabe/)).toBeInTheDocument();
    fireEvent.click(within(c).getByRole("button", { name: "ändern" }));
    expect(within(c).getByRole("button", { name: "Fertig" })).toBeInTheDocument();
  });

  it("hints that blocking a domain is the robust form of an exact-address deny", async () => {
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({
            id: "d",
            scope: { connection: "email", tool: "mail_send" },
            state: null,
            conditions: [
              {
                field: { source: "arg", path: "to" },
                type: "text",
                op: "eq",
                value: "ceo@x.de",
                then: "never",
              },
            ],
          }),
        ],
      },
    });
    expect(await screen.findByText(/eine ganze Domain zu sperren/)).toBeInTheDocument();
  });

  it("admin rows are locked and labelled 'Vom Admin festgelegt'", async () => {
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [],
      },
      catalog: [MAIL, ODOO],
      adminRows: [
        {
          connection: "odoo",
          tool: null,
          kind: null,
          state: "approval",
          note: "approval_from_eur:500",
        },
      ],
    });
    const admin = await screen.findByTestId("admin-row-0");
    expect(within(admin).getByText("Vom Admin festgelegt")).toBeInTheDocument();
    expect(within(admin).getByText(/Freigabe ab 500 €/)).toBeInTheDocument();
    expect(within(admin).queryAllByRole("button")).toHaveLength(0);
    expect(within(admin).queryAllByRole("radio")).toHaveLength(0);
  });

  it("a locked admin rule has no edit and no delete", async () => {
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          {
            ...rule({
              id: "lim",
              scope: { connection: "email" },
              limit: { max: 20, per: "day" },
              origin: "migrated",
            }),
            locked: true,
          } as never,
        ],
      },
    });
    const card = await screen.findByTestId("rule-card-lim");
    expect(within(card).getByText("Vom Admin festgelegt")).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: "Bearbeiten" })).toBeNull();
    expect(within(card).queryByRole("button", { name: /Löschen/ })).toBeNull();
  });

  it("readonly mode renders no controls", async () => {
    renderSection({
      initial: {
        basic: "ausgewogen",
        rules: [
          rule({ id: "x", scope: { connection: "email", tool: "mail_send" }, state: "never" }),
        ],
      },
      mode: "readonly",
    });
    await screen.findByText("Was darf er?");
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    expect(screen.queryAllByRole("textbox")).toHaveLength(0);
    expect(screen.queryAllByRole("radio")).toHaveLength(0);
    expect(screen.queryAllByRole("combobox")).toHaveLength(0);
  });

  it("without the right to edit, renders as readonly", async () => {
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, mayEdit: false });
    await screen.findByText("Was darf er?");
    expect(screen.queryAllByRole("textbox")).toHaveLength(0);
    expect(screen.queryAllByRole("radio")).toHaveLength(0);
  });

  it("compact mode leaves the action list out", async () => {
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, mode: "compact" });
    await screen.findByText("Was darf er?");
    expect(screen.queryByTestId("action-row-email-mail_send")).toBeNull();
    expect(screen.getByRole("textbox", { name: /Was soll er dürfen/ })).toBeInTheDocument();
  });

  it("'In eigenen Worten beschreiben' focuses the free text for that system", async () => {
    renderSection({ initial: { basic: "ausgewogen", rules: [] } });
    await screen.findByText("Was darf er?");
    fireEvent.click(screen.getByRole("button", { name: "Aktion" }));
    fireEvent.click(await screen.findByRole("button", { name: /In eigenen Worten beschreiben/ }));
    await waitFor(() =>
      expect(screen.getByRole("textbox", { name: /Was soll er dürfen/ })).toHaveFocus(),
    );
    expect(screen.getByRole("combobox", { name: "Gilt für" })).toHaveTextContent(
      "Alle Aktionen von E-Mail",
    );
  });
});

describe("WasDarfErSection: what 'Selbstständig' proposes", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView ??= () => {};
    window.localStorage.setItem("oc8-lang", "de");
  });

  const REASON = "Damit er Fremden keine Termin- oder Kontaktdaten verrät";

  async function tile(name: RegExp): Promise<HTMLElement> {
    const tiles = await screen.findByRole("radiogroup", { name: "Ausgangspunkt" });
    return within(tiles).getByRole("radio", { name });
  }

  it("adds the connection's suggestions as rules the person keeps or deletes", async () => {
    const onChange = vi.fn();
    renderSection({
      initial: { basic: "ausgewogen", rules: [] },
      catalog: [MAIL_WITH_CALENDAR],
      onChange,
    });
    fireEvent.click(await tile(/Selbstständig/));
    const next = lastSet(onChange);
    expect(next.basic).toBe("selbststaendig");
    // One never per listed tool; free/busy stays usable, an unlisted tool is skipped.
    expect(next.rules.map((r) => [r.scope, r.state, r.accepted, r.text])).toEqual([
      [{ connection: "email", tool: "calendar_get_event" }, "never", false, REASON],
      [{ connection: "email", tool: "contacts_get" }, "never", false, REASON],
    ]);
    // Visible, not yet accepted: each card offers "Übernehmen".
    const [first, second] = next.rules;
    const card = await screen.findByTestId(`rule-card-${first.id}`);
    expect(within(card).getByText(new RegExp(REASON))).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: "Übernehmen" }));
    expect(lastSet(onChange).rules.find((r) => r.id === first.id)?.accepted).toBe(true);
    // And deletable.
    const other = screen.getByTestId(`rule-card-${second.id}`);
    fireEvent.click(within(other).getByRole("button", { name: "Regel löschen" }));
    expect(lastSet(onChange).rules.map((r) => r.id)).toEqual([first.id]);
  });

  it("leaves a tool the person already decided and adds nothing for another tile", async () => {
    const onChange = vi.fn();
    const own = rule({
      id: "r-own",
      scope: { connection: "email", tool: "contacts_get" },
      state: "approval",
    });
    renderSection({
      initial: { basic: "ausgewogen", rules: [own] },
      catalog: [MAIL_WITH_CALENDAR],
      onChange,
    });
    fireEvent.click(await tile(/Vorsichtig/));
    expect(lastSet(onChange).rules).toEqual([own]);
    fireEvent.click(await tile(/Selbstständig/));
    const rules = lastSet(onChange).rules;
    expect(rules[0]).toEqual(own);
    expect(rules.slice(1).map((r) => r.scope.tool)).toEqual(["calendar_get_event"]);
  });

  it("proposes nothing on a connection without suggestions", async () => {
    const onChange = vi.fn();
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, catalog: [MAIL], onChange });
    fireEvent.click(await tile(/Selbstständig/));
    expect(lastSet(onChange)).toEqual({ basic: "selbststaendig", rules: [] });
  });
});

describe("WasDarfErSection, own actions", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
    post.mockReset();
  });

  it("adds an own action and the row rule that gives it its state", async () => {
    const action = {
      id: "oa_1",
      label: "Bezahlte Rechnung senden",
      connection: "odoo",
      tool: "invoice_send",
      match: { paid: true },
    };
    post.mockResolvedValue({
      action,
      understoodAs: { de: "Eigene Aktion „Bezahlte Rechnung senden“", en: "Own action" },
      check: { check: "checkable", detail: {} },
    });
    const onChange = vi.fn();
    renderSection({
      initial: { basic: "ausgewogen", rules: [] },
      catalog: [ODOO],
      onChange,
      agentId: "ag-1",
    });
    fireEvent.click(screen.getByRole("button", { name: "Aktion" }));
    fireEvent.click(await screen.findByRole("button", { name: /Eigene Aktion anlegen/ }));
    fireEvent.change(await screen.findByLabelText("Welche Aktion?"), {
      target: { value: "bezahlte Rechnungen senden" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Verstehen" }));
    fireEvent.click(await screen.findByRole("button", { name: "Übernehmen" }));
    const set = lastSet(onChange);
    expect(set.ownActions).toEqual([action]);
    expect(set.rules).toEqual([
      expect.objectContaining({
        scope: { connection: "odoo", tool: "invoice_send", ownAction: "oa_1" },
        state: "approval",
        accepted: true,
      }),
    ]);
  });

  it("before hire offers neither a record field nor an own action", async () => {
    renderSection({ initial: { basic: "ausgewogen", rules: [] }, catalog: [ODOO] });
    fireEvent.click(screen.getByRole("button", { name: "Aktion" }));
    expect(
      await screen.findByText("Nach dem Einstellen auf der Agent-Seite einrichten"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Eigene Aktion anlegen/ })).toBeNull();
  });
});
