import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ActionList } from "@/components/guardrails/action-list";
import { LanguageProvider } from "@/lib/i18n";
import type { ConnectionActions, GuardrailSet } from "@/lib/guardrail-rules";
import { MAIL, ODOO, rule } from "./guardrail-fixtures";

function renderList(
  props: Partial<React.ComponentProps<typeof ActionList>> & { set?: GuardrailSet } = {},
) {
  const onSetRow = vi.fn();
  const onDescribe = vi.fn();
  render(
    <LanguageProvider>
      <ActionList
        set={props.set ?? { basic: "ausgewogen", rules: [] }}
        catalog={props.catalog ?? [MAIL, ODOO]}
        readonly={props.readonly ?? false}
        onSetRow={props.onSetRow ?? onSetRow}
        onDescribe={props.onDescribe ?? onDescribe}
      />
    </LanguageProvider>,
  );
  return { onSetRow, onDescribe };
}

describe("ActionList", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
  });

  it("groups the actions by connection and counts all of them, reads collapsed", async () => {
    renderList();
    const mail = await screen.findByTestId("action-group-email");
    expect(within(mail).getByText("E-Mail")).toBeInTheDocument();
    expect(within(mail).getByText("4 Aktionen")).toBeInTheDocument();
    expect(within(mail).getByText("Mail senden")).toBeInTheDocument();
    expect(within(mail).queryByText("Mail lesen")).toBeNull();
    fireEvent.click(within(mail).getByRole("button", { name: "Lesende Aktionen anzeigen (1)" }));
    const read = within(mail).getByTestId("action-row-email-mail_read");
    expect(within(read).getByRole("radio", { name: /Nie/ })).toBeInTheDocument();
    const odoo = screen.getByTestId("action-group-odoo");
    expect(within(odoo).getByText("Rechnung senden")).toBeInTheDocument();
  });

  it("shows the first rows of a large system and 'Alle N anzeigen' for the rest", async () => {
    const big: ConnectionActions = {
      ...MAIL,
      connection: "big",
      label: "Groß",
      actions: Array.from({ length: 15 }, (_, i) => ({
        tool: `w${String(i).padStart(2, "0")}`,
        label: `Schreiben ${i}`,
        kind: "write" as const,
        tier: "write" as const,
        right: "modify",
        fields: [],
      })),
    };
    renderList({ catalog: [big] });
    const group = await screen.findByTestId("action-group-big");
    expect(within(group).getByText("15 Aktionen")).toBeInTheDocument();
    expect(within(group).queryByTestId("action-row-big-w14")).toBeNull();
    fireEvent.click(within(group).getByRole("button", { name: "Alle 15 anzeigen" }));
    expect(within(group).getByTestId("action-row-big-w14")).toBeInTheDocument();
  });

  it("leaves out 'Alle N anzeigen' when every changing action shows already", async () => {
    const big: ConnectionActions = {
      ...MAIL,
      connection: "big",
      label: "Groß",
      actions: Array.from({ length: 14 }, (_, i) => ({
        tool: `w${String(i).padStart(2, "0")}`,
        label: `Schreiben ${i}`,
        kind: "write" as const,
        tier: "write" as const,
        right: "modify",
        fields: [],
      })),
    };
    renderList({
      catalog: [big],
      set: {
        basic: "ausgewogen",
        rules: ["w12", "w13"].map((tool) =>
          rule({ id: tool, scope: { connection: "big", tool }, state: "never" }),
        ),
      },
    });
    const group = await screen.findByTestId("action-group-big");
    expect(within(group).getByTestId("action-row-big-w13")).toBeInTheDocument();
    expect(within(group).queryByRole("button", { name: /anzeigen/ })).toBeNull();
  });

  it("shows a read row once a rule names it", async () => {
    renderList({
      set: {
        basic: "ausgewogen",
        rules: [rule({ scope: { connection: "email", tool: "mail_read" }, state: "never" })],
      },
    });
    expect(await screen.findByTestId("action-row-email-mail_read")).toHaveAttribute(
      "data-row-state",
      "never",
    );
  });

  it("counts the other rules on a row", async () => {
    renderList({
      set: {
        basic: "ausgewogen",
        rules: [rule({ scope: { connection: "email", kind: "outward" }, state: "never" })],
      },
    });
    const send = await screen.findByTestId("action-row-email-mail_send");
    expect(within(send).getByText("· 1 Regel")).toBeInTheDocument();
  });

  it("+ Aktion lists the functions not shown yet, searchable, and reveals one", async () => {
    renderList();
    fireEvent.click(screen.getByRole("button", { name: "Aktion" }));
    expect(await screen.findByText("Aus den Funktionen von E-Mail wählen")).toBeInTheDocument();
    expect(screen.getByText("Aus den Funktionen von Odoo wählen")).toBeInTheDocument();
    expect(screen.queryByRole("option")).toBeNull();
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(screen.queryByRole("button", { name: /Mail senden/ })).toBeNull();
    fireEvent.change(screen.getByPlaceholderText("Funktion suchen …"), {
      target: { value: "kontakt" },
    });
    expect(screen.queryByRole("button", { name: /Mail lesen/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Kontakt lesen/ }));
    expect(await screen.findByTestId("action-row-odoo-partner_read")).toBeInTheDocument();
  });

  it("'In eigenen Worten beschreiben' hands over to the free text", async () => {
    const { onDescribe } = renderList({ catalog: [MAIL] });
    fireEvent.click(screen.getByRole("button", { name: "Aktion" }));
    fireEvent.click(await screen.findByRole("button", { name: /In eigenen Worten beschreiben/ }));
    expect(onDescribe).toHaveBeenCalledWith({ connection: "email" });
  });

  it("shows an action the admin withholds as locked", async () => {
    const locked: ConnectionActions = {
      ...MAIL,
      actions: MAIL.actions.map((a) =>
        a.tool === "mail_send" ? { ...a, state: "never", stateSource: "admin", locked: true } : a,
      ),
    };
    renderList({ catalog: [locked] });
    const send = await screen.findByTestId("action-row-email-mail_send");
    expect(within(send).getByText("Vom Admin festgelegt")).toBeInTheDocument();
    expect(within(send).queryAllByRole("radio")).toHaveLength(0);
  });

  it("readonly shows states without controls", async () => {
    renderList({ readonly: true });
    const send = await screen.findByTestId("action-row-email-mail_send");
    expect(within(send).getByText("Mit Freigabe")).toBeInTheDocument();
    expect(screen.queryAllByRole("radio")).toHaveLength(0);
    expect(screen.queryAllByRole("button")).toHaveLength(0);
  });

  it("clicking the shown state of a row that follows the tile fixes it", async () => {
    const { onSetRow } = renderList();
    const send = await screen.findByTestId("action-row-email-mail_send");
    fireEvent.click(within(send).getByRole("radio", { name: /Mit Freigabe/ }));
    expect(onSetRow).toHaveBeenCalledWith(
      "email",
      expect.objectContaining({ tool: "mail_send" }),
      "approval",
    );
  });
});
