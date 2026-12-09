import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RuleEditForm } from "@/components/guardrails/rule-edit-form";
import { LanguageProvider } from "@/lib/i18n";
import type { GuardrailRule, RuleStatus } from "@/lib/guardrail-rules";
import { MAIL, ODOO, rule } from "./guardrail-fixtures";

function renderForm(initial: GuardrailRule, status?: RuleStatus) {
  const onDone = vi.fn();
  const onCancel = vi.fn();
  render(
    <LanguageProvider>
      <RuleEditForm
        rule={initial}
        catalog={[MAIL, ODOO]}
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

  it("keeps an unchanged legacy comparison, but not a changed one back to it", async () => {
    const { onDone } = renderForm(AMOUNT_RULE);
    fireEvent.click(screen.getByRole("button", { name: "Fertig" }));
    expect((onDone.mock.calls[0][0] as GuardrailRule).conditions[0].op).toBe("lte");
  });

  it("offers only the checkable fields of the scope", async () => {
    renderForm(AMOUNT_RULE);
    open("Feld");
    expect(options()).toEqual(["Betrag (€)", "Bezahlt", "Fällig am"]);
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
