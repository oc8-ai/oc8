import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RuleEditForm } from "@/components/guardrails/rule-edit-form";
import { LanguageProvider } from "@/lib/i18n";
import type { ConnectionActions, GuardrailRule, RuleStatus } from "@/lib/guardrail-rules";
import { MAIL, ODOO, rule } from "./guardrail-fixtures";

function renderForm(
  initial: GuardrailRule,
  status?: RuleStatus,
  catalog: readonly ConnectionActions[] = [MAIL, ODOO],
) {
  const onDone = vi.fn();
  const onCancel = vi.fn();
  render(
    <LanguageProvider>
      <RuleEditForm
        rule={initial}
        catalog={catalog}
        status={status}
        onDone={onDone}
        onCancel={onCancel}
      />
    </LanguageProvider>,
  );
  return { onDone, onCancel };
}

function open(name: string, index = 0) {
  const trigger = screen.getAllByRole("combobox", { name })[index];
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
}

function options(): string[] {
  return screen.getAllByRole("option").map((o) => o.textContent ?? "");
}

const AMOUNT_RULE = rule({
  id: "inv",
  scope: { connection: "odoo", tool: "invoice_send" },
  state: "approval",
  conditions: [
    {
      field: { source: "capa", key: "value_eur" },
      type: "number",
      op: "lte",
      value: 5000,
      then: "auto",
    },
  ],
  text: "Rechnungen bis 5000 € darf er selbst senden, darüber fragen",
});

describe("RuleEditForm", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
  });

  it("offers only comparisons allowed for the field type", async () => {
    renderForm(AMOUNT_RULE);
    open("Vergleich");
    expect(options()).toEqual(["über", "unter", "zwischen"]);
  });

  it("offers ist / endet auf / enthält on a text field, without enthält where it loosens", async () => {
    renderForm(
      rule({
        id: "m",
        scope: { connection: "email", tool: "mail_send" },
        state: "approval",
        conditions: [
          {
            field: { source: "arg", path: "subject" },
            type: "text",
            op: "eq",
            value: "x",
            then: "auto",
          },
          {
            field: { source: "arg", path: "to" },
            type: "text",
            op: "ends_with",
            value: "@firma.de",
            then: "auto",
          },
        ],
      }),
    );
    open("Vergleich", 0);
    expect(options()).toEqual(["ist", "endet auf", "enthält"]);
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    open("Vergleich", 1);
    expect(options()).toEqual(["ist", "endet auf"]);
  });

  it("blocks Fertig when a stricter base state makes 'enthält' on an address loosen", async () => {
    renderForm(
      rule({
        id: "c",
        scope: { connection: "email", tool: "mail_send" },
        state: "auto",
        conditions: [
          {
            field: { source: "arg", path: "to" },
            type: "text",
            op: "contains",
            value: "firma",
            then: "approval",
          },
        ],
      }),
    );
    expect(screen.getByRole("button", { name: "Fertig" })).toBeEnabled();
    fireEvent.click(screen.getByRole("radio", { name: /Nie/ }));
    expect(screen.getByRole("button", { name: "Fertig" })).toBeDisabled();
    open("Vergleich");
    expect(options()).toEqual(["ist", "endet auf"]);
  });

  it("keeps an unchanged legacy comparison the form does not offer", async () => {
    const { onDone } = renderForm(AMOUNT_RULE);
    fireEvent.click(screen.getByRole("button", { name: "Fertig" }));
    expect((onDone.mock.calls[0][0] as GuardrailRule).conditions[0].op).toBe("lte");
  });

  it("offers only the checkable fields of the scope", async () => {
    renderForm(AMOUNT_RULE);
    open("Feld");
    // On one action, before hire, the record field says where it is set up.
    expect(options()).toEqual([
      "Betrag (€)",
      "Bezahlt",
      "Fällig am",
      "Nach dem Einstellen auf der Agent-Seite einrichten",
    ]);
  });

  it("offers vor / nach / innerhalb von … Tagen on a date and ist on a yes/no field", async () => {
    renderForm(
      rule({
        id: "d",
        scope: { connection: "odoo", tool: "invoice_send" },
        state: "approval",
        conditions: [
          {
            field: { source: "arg", path: "due" },
            type: "date",
            op: "before",
            value: "2026-12-31",
            then: "never",
          },
          {
            field: { source: "arg", path: "paid" },
            type: "boolean",
            op: "eq",
            value: true,
            then: "auto",
          },
        ],
      }),
    );
    open("Vergleich", 0);
    expect(options()).toEqual(["vor", "nach", "innerhalb von … Tagen"]);
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    open("Vergleich", 1);
    expect(options()).toEqual(["ist"]);
  });

  it("+ weitere Bedingung adds a row", async () => {
    renderForm(AMOUNT_RULE);
    expect(screen.getAllByTestId("condition-row")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: /weitere Bedingung/ }));
    expect(screen.getAllByTestId("condition-row")).toHaveLength(2);
  });

  it("shows 'So prüft oc8 das' from the status", async () => {
    renderForm(AMOUNT_RULE, {
      check: "checkable",
      detail: { how: "'Betrag (€)', wie die Verbindung ihn aus dem Aufruf berechnet", how_en: "x" },
    });
    expect(screen.getByText("So prüft oc8 das")).toBeInTheDocument();
    expect(
      screen.getByText("'Betrag (€)', wie die Verbindung ihn aus dem Aufruf berechnet"),
    ).toBeInTheDocument();
  });

  it("Fertig hands back the edited, accepted rule", async () => {
    const { onDone } = renderForm({ ...AMOUNT_RULE, accepted: false });
    const row = screen.getByTestId("condition-row");
    fireEvent.change(within(row).getByRole("spinbutton", { name: "Wert" }), {
      target: { value: "2000" },
    });
    fireEvent.click(screen.getByRole("radio", { name: /Nie/ }));
    fireEvent.click(screen.getByRole("button", { name: "Fertig" }));
    const done = onDone.mock.calls[0][0] as GuardrailRule;
    expect(done).toMatchObject({
      id: "inv",
      state: "never",
      accepted: true,
      conditions: [
        { field: { source: "capa", key: "value_eur" }, op: "lte", value: 2000, then: "auto" },
      ],
    });
  });

  it("Abbrechen changes nothing", async () => {
    const { onDone, onCancel } = renderForm(AMOUNT_RULE);
    fireEvent.click(screen.getByRole("button", { name: "Abbrechen" }));
    expect(onCancel).toHaveBeenCalled();
    expect(onDone).not.toHaveBeenCalled();
  });

  it("refuses Fertig while a value is missing", async () => {
    renderForm(AMOUNT_RULE);
    fireEvent.click(screen.getByRole("button", { name: /weitere Bedingung/ }));
    expect(screen.getByRole("button", { name: "Fertig" })).toBeDisabled();
  });
});

// -- every recipient ("Empfänger (alle)") -----------------------------------------

const RECIPIENTS_FIELD = {
  ref: { source: "recipients" as const },
  label: "Empfänger (alle)",
  type: "text" as const,
  ops: ["all_in_domains" as const],
};
const MAIL_RECIPIENTS: ConnectionActions = {
  ...MAIL,
  actions: MAIL.actions.map((a) =>
    a.tool === "mail_send" ? { ...a, fields: [...a.fields, RECIPIENTS_FIELD] } : a,
  ),
};
const DOMAINS_RULE = rule({
  id: "dom",
  scope: { connection: "email", tool: "mail_send" },
  state: null,
  conditions: [
    {
      field: { source: "recipients" },
      type: "text",
      op: "all_in_domains",
      value: ["kunde.de", "partner.de"],
      then: "auto",
    },
  ],
});

function typeDomains(text: string) {
  const row = screen.getByTestId("condition-row");
  fireEvent.change(within(row).getByRole("textbox", { name: "Wert" }), {
    target: { value: text },
  });
}

describe("RuleEditForm, every recipient", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
  });

  it("offers every recipient on an action with recipients", async () => {
    renderForm(DOMAINS_RULE, undefined, [MAIL_RECIPIENTS, ODOO]);
    open("Feld");
    expect(options()).toContain("Empfänger (alle)");
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    open("Vergleich");
    expect(options()).toEqual(["jeder Empfänger bei"]);
  });

  it("shows the stored domains without @, with the hint", () => {
    renderForm(DOMAINS_RULE, undefined, [MAIL_RECIPIENTS, ODOO]);
    const input = within(screen.getByTestId("condition-row")).getByRole("textbox", {
      name: "Wert",
    });
    expect(input).toHaveValue("kunde.de, partner.de");
    expect(input).toHaveAttribute("placeholder", "partner.de, kunde.de");
    expect(screen.getByText("Nur genau diese Domains, keine Subdomains")).toBeInTheDocument();
  });

  it("keeps a stored domain rule as it is", () => {
    const { onDone } = renderForm(DOMAINS_RULE, undefined, [MAIL_RECIPIENTS, ODOO]);
    expect(screen.getByRole("button", { name: "Fertig" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Fertig" }));
    expect((onDone.mock.calls[0][0] as GuardrailRule).conditions).toEqual(DOMAINS_RULE.conditions);
  });

  it("saves the typed domains canonically", () => {
    const { onDone } = renderForm(DOMAINS_RULE, undefined, [MAIL_RECIPIENTS, ODOO]);
    typeDomains("@Partner.de, kunde.de  partner.de.");
    fireEvent.click(screen.getByRole("button", { name: "Fertig" }));
    const done = onDone.mock.calls[0][0] as GuardrailRule;
    expect(done.conditions).toEqual([
      {
        field: { source: "recipients" },
        type: "text",
        op: "all_in_domains",
        value: ["partner.de", "kunde.de"],
        then: "auto",
      },
    ]);
    expect(done.understoodAs).toBe(
      "Mail senden (E-Mail): wenn jeder Empfänger bei @partner.de oder @kunde.de ist: selbstständig",
    );
  });

  it("refuses a full address as a domain", () => {
    renderForm(DOMAINS_RULE, undefined, [MAIL_RECIPIENTS, ODOO]);
    typeDomains("a@b.de");
    expect(screen.getByRole("button", { name: "Fertig" })).toBeDisabled();
    typeDomains("kunde.de, a@b.de");
    expect(screen.getByRole("button", { name: "Fertig" })).toBeDisabled();
    typeDomains(" , ");
    expect(screen.getByRole("button", { name: "Fertig" })).toBeDisabled();
  });

  it("says a tightening domain condition also holds subdomains", () => {
    renderForm(
      rule({
        ...DOMAINS_RULE,
        state: "auto",
        conditions: [{ ...DOMAINS_RULE.conditions[0], then: "never" }],
      }),
      undefined,
      [MAIL_RECIPIENTS, ODOO],
    );
    expect(screen.getByText("Auch ihre Subdomains")).toBeInTheDocument();
    expect(screen.queryByText("Nur genau diese Domains, keine Subdomains")).toBeNull();
  });

  it("splits typed domains on semicolons too", () => {
    const { onDone } = renderForm(DOMAINS_RULE, undefined, [MAIL_RECIPIENTS, ODOO]);
    typeDomains("partner.de;kunde.de; b.de");
    fireEvent.click(screen.getByRole("button", { name: "Fertig" }));
    expect((onDone.mock.calls[0][0] as GuardrailRule).conditions[0].value).toEqual([
      "partner.de",
      "kunde.de",
      "b.de",
    ]);
  });

  it("switches the comparison to every recipient with the field", () => {
    renderForm(
      rule({
        id: "s",
        scope: { connection: "email", tool: "mail_send" },
        state: "approval",
        conditions: [
          {
            field: { source: "arg", path: "subject" },
            type: "text",
            op: "eq",
            value: "x",
            then: "auto",
          },
        ],
      }),
      undefined,
      [MAIL_RECIPIENTS, ODOO],
    );
    open("Feld");
    fireEvent.click(screen.getByRole("option", { name: "Empfänger (alle)" }));
    expect(screen.getByRole("combobox", { name: "Vergleich" })).toHaveTextContent(
      "jeder Empfänger bei",
    );
  });

  it("refuses more than 50 domains", () => {
    renderForm(DOMAINS_RULE, undefined, [MAIL_RECIPIENTS, ODOO]);
    typeDomains(Array.from({ length: 51 }, (_, i) => `d${i}.de`).join(", "));
    expect(screen.getByRole("button", { name: "Fertig" })).toBeDisabled();
    typeDomains(Array.from({ length: 50 }, (_, i) => `d${i}.de`).join(", "));
    expect(screen.getByRole("button", { name: "Fertig" })).toBeEnabled();
  });
});

// -- record conditions: picker, "So prüft oc8 das", retest -------------------------

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError } from "@/lib/api";

const retestPost = vi.fn();
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, post: (...a: unknown[]) => retestPost(...a) } };
});

const RECORD_RULE = rule({
  id: "rec",
  scope: { connection: "odoo", tool: "invoice_send" },
  state: null,
  conditions: [
    {
      field: {
        source: "record",
        checkPath: {
          readTool: "partner_read",
          fromCall: { record_id: "record_id" },
          idArg: "record_id",
          responseId: "record.id",
          field: "record.amount_total",
        },
      },
      type: "number",
      op: "gt",
      value: 1000,
      then: "approval",
    },
  ],
});

function renderWithAgent(initial: GuardrailRule, status?: RuleStatus, agentId?: string) {
  const onDone = vi.fn();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <LanguageProvider>
        <RuleEditForm
          rule={initial}
          catalog={[MAIL, ODOO]}
          status={status}
          agentId={agentId}
          onDone={onDone}
          onCancel={vi.fn()}
        />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  return { onDone };
}

describe("RuleEditForm, record conditions", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
    retestPost.mockReset();
  });

  it("shows So prüft oc8 das with the test result", () => {
    renderWithAgent(
      RECORD_RULE,
      {
        check: "checkable",
        detail: {
          how: "Feld 'amount_total' aus dem Datensatz, vor dem Aufruf gelesen mit 'Kontakt lesen'",
        },
        checkPath: [
          { index: 0, readTool: "partner_read", exampleId: "RE-2026-0412", value: 3240 },
          { index: 1, readTool: "partner_read", exampleId: "RE-7", value: 5 },
        ],
      },
      "ag-1",
    );
    expect(screen.getByText("So prüft oc8 das")).toBeInTheDocument();
    // Not known to be money: plain numbers, a count as a count.
    expect(screen.getByText(/Test an RE-2026-0412: 3\.240$/)).toBeInTheDocument();
    expect(screen.getByText(/Test an RE-7: 5$/)).toBeInTheDocument();
    expect(screen.getByText(/aus dem Datensatz, vor dem Aufruf gelesen/)).toBeInTheDocument();
  });

  it("keeps the rule's record field as a field it can save", () => {
    const { onDone } = renderWithAgent(RECORD_RULE, undefined, "ag-1");
    expect(screen.getByRole("combobox", { name: "Feld" })).toHaveTextContent("record.amount_total");
    fireEvent.click(screen.getByRole("button", { name: /Fertig/ }));
    expect(onDone.mock.calls[0][0].conditions[0].field).toEqual(RECORD_RULE.conditions[0].field);
  });

  it("offers Erneut testen after a failed test", async () => {
    retestPost.mockResolvedValue(undefined);
    renderWithAgent(
      RECORD_RULE,
      { check: "uncheckable", detail: { reason: "test_failed", failure: "missing" } },
      "ag-1",
    );
    expect(
      screen.getByText(
        "Der Test an einem echten Datensatz hat nicht geklappt: das Feld fehlt im Datensatz",
      ),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Beispiel-Nummer"), { target: { value: "412" } });
    fireEvent.click(screen.getByRole("button", { name: /Erneut testen/ }));
    expect(await screen.findByText("Wird getestet …")).toBeInTheDocument();
    expect(retestPost).toHaveBeenCalledWith("/agents/ag-1/guardrails/rules/rec/retest", {
      exampleId: 412,
    });
    // The check path fixes its entity: no record type to name.
    expect(screen.queryByLabelText("Datensatz-Art")).not.toBeInTheDocument();
  });

  it("asks for the Datensatz-Art when the check path takes it from the call", async () => {
    retestPost.mockResolvedValue(undefined);
    renderWithAgent(
      RECORD_RULE,
      {
        check: "uncheckable",
        detail: { reason: "test_failed", failure: "entity_from_call" },
        entityFromCall: true,
      },
      "ag-1",
    );
    fireEvent.change(screen.getByLabelText("Datensatz-Art"), {
      target: { value: " account.move " },
    });
    fireEvent.change(screen.getByLabelText("Beispiel-Nummer"), { target: { value: "412" } });
    fireEvent.click(screen.getByRole("button", { name: /Erneut testen/ }));
    expect(await screen.findByText("Wird getestet …")).toBeInTheDocument();
    expect(retestPost).toHaveBeenCalledWith("/agents/ag-1/guardrails/rules/rec/retest", {
      exampleId: 412,
      entity: "account.move",
    });
  });

  it("names the wait of a refused retest", async () => {
    const err = new ApiError("x", 429, { detail: { error: "too_many_reads" } });
    err.retryAfter = 41;
    retestPost.mockRejectedValue(err);
    renderWithAgent(
      RECORD_RULE,
      { check: "uncheckable", detail: { reason: "test_failed", failure: "missing" } },
      "ag-1",
    );
    fireEvent.click(screen.getByRole("button", { name: /Erneut testen/ }));
    expect(
      await screen.findByText("Zu viele Leseversuche, bitte in 41 Sekunden erneut"),
    ).toBeInTheDocument();
  });

  it("words a refused entity", async () => {
    retestPost.mockRejectedValue(new ApiError("x", 422, { detail: { error: "invalid_entity" } }));
    renderWithAgent(
      RECORD_RULE,
      {
        check: "uncheckable",
        detail: { reason: "test_failed", failure: "entity_from_call" },
        entityFromCall: true,
      },
      "ag-1",
    );
    fireEvent.change(screen.getByLabelText("Datensatz-Art"), { target: { value: "1 x" } });
    fireEvent.click(screen.getByRole("button", { name: /Erneut testen/ }));
    expect(await screen.findByText(/Die Datensatz-Art passt nicht/)).toBeInTheDocument();
  });

  it("words a refused retest", async () => {
    retestPost.mockRejectedValue(
      new ApiError("x", 422, { detail: { error: "invalid_example_id" } }),
    );
    renderWithAgent(
      RECORD_RULE,
      { check: "uncheckable", detail: { reason: "test_failed", failure: "no_example" } },
      "ag-1",
    );
    fireEvent.click(screen.getByRole("button", { name: /Erneut testen/ }));
    expect(await screen.findByText(/Die Beispiel-Nummer passt nicht/)).toBeInTheDocument();
  });

  it("offers Feld aus dem Datensatz on one action with an agent", () => {
    renderWithAgent(
      rule({
        id: "x",
        scope: { connection: "odoo", tool: "invoice_send" },
        state: "approval",
        conditions: [],
      }),
      undefined,
      "ag-1",
    );
    expect(screen.getByRole("button", { name: /Feld aus dem Datensatz/ })).toBeInTheDocument();
  });

  it("before hire says where to set up a record field instead", () => {
    renderWithAgent(AMOUNT_RULE);
    expect(screen.queryByRole("button", { name: /Feld aus dem Datensatz/ })).toBeNull();
    open("Feld");
    expect(options()).toContain("Nach dem Einstellen auf der Agent-Seite einrichten");
    expect(options().join(" ")).not.toContain("Feld aus dem Datensatz");
  });
});

describe("RuleEditForm, picking a field of an example record", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
    retestPost.mockReset();
  });

  it("keeps the picker open with the chosen value, replaces it, and closes with Feld übernehmen", async () => {
    const base = {
      readTool: "partner_read",
      fromCall: { record_id: "record_id" },
      idArg: "record_id",
      responseId: "record.id",
      field: "record",
    };
    retestPost.mockImplementation(async (url: string, body: Record<string, unknown>) => {
      if (url.endsWith("/record-fields")) return [];
      if (url.endsWith("/record-check-path")) return { ...base, field: body.field ?? "record" };
      if (url.endsWith("/record-sample")) {
        return [
          { path: "record.amount_total", type: "number" },
          { path: "record.ref", type: "text" },
        ];
      }
      if (url.endsWith("/record-value")) {
        const field = (body.checkPath as { field: string }).field;
        return field === "record.ref"
          ? { path: field, type: "text", value: "INV/77" }
          : { path: field, type: "number", value: 3240 };
      }
      throw new Error(url);
    });
    render(
      <QueryClientProvider client={new QueryClient()}>
        <LanguageProvider>
          <RuleEditForm
            rule={rule({
              id: "x",
              scope: { connection: "odoo", tool: "invoice_send" },
              state: "approval",
              conditions: [],
            })}
            catalog={[MAIL, { ...ODOO, capa: true }]}
            agentId="ag-1"
            onDone={vi.fn()}
            onCancel={vi.fn()}
          />
        </LanguageProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: /Feld aus dem Datensatz/ }));
    const picker = await screen.findByRole("region", { name: "Feld aus dem Datensatz" });
    fireEvent.change(await within(picker).findByLabelText("Beispiel-Nummer"), {
      target: { value: "412" },
    });
    fireEvent.click(within(picker).getByRole("button", { name: "Beispiel lesen" }));
    fireEvent.click(await within(picker).findByRole("button", { name: "record.amount_total" }));
    expect(await within(picker).findByTestId("record-value")).toHaveTextContent(
      /^Wert im Beispiel: 3\.240$/,
    );
    fireEvent.click(within(picker).getByRole("button", { name: "record.ref" }));
    expect(await within(picker).findByText("Wert im Beispiel: INV/77")).toBeInTheDocument();
    expect(within(picker).queryByText(/3\.240/)).toBeNull();
    // One condition row, now on the second key.
    expect(screen.getAllByTestId("condition-row")).toHaveLength(1);
    expect(screen.getByRole("combobox", { name: "Feld" })).toHaveTextContent("record.ref");
    // Not "Fertig": that is the whole rule's button.
    expect(within(picker).queryByRole("button", { name: "Fertig" })).toBeNull();
    fireEvent.click(within(picker).getByRole("button", { name: "Feld übernehmen" }));
    expect(screen.queryByRole("region", { name: "Feld aus dem Datensatz" })).toBeNull();
  });
});
