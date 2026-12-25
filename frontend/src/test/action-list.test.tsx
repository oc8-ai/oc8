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
  const { unmount } = render(
    <LanguageProvider>
      <ActionList
        set={props.set ?? { basic: "ausgewogen", rules: [] }}
        catalog={props.catalog ?? [MAIL, ODOO]}
        readonly={props.readonly ?? false}
        onSetRow={props.onSetRow ?? onSetRow}
        onDescribe={props.onDescribe ?? onDescribe}
        onCreateOwnAction={props.onCreateOwnAction}
      />
    </LanguageProvider>,
  );
  return { onSetRow, onDescribe, unmount };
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

  it("says why an allowed action still asks when another system has the name too", async () => {
    const shared: ConnectionActions = {
      ...MAIL,
      actions: MAIL.actions.map((a) =>
        a.tool === "mail_send" ? { ...a, state: "approval", stateSource: "shared_name" } : a,
      ),
    };
    const allowed = (state: "auto" | "never"): GuardrailSet => ({
      basic: "ausgewogen",
      rules: [rule({ scope: { connection: "email", tool: "mail_send" }, state })],
    });
    const why = /Ein anderes System heißt ebenfalls „email“/;
    const { unmount } = renderList({ catalog: [shared], set: allowed("auto") });
    const send = await screen.findByTestId("action-row-email-mail_send");
    expect(within(send).getByText(why)).toBeInTheDocument();
    expect(screen.getAllByText(why)).toHaveLength(1);
    unmount();

    renderList({ catalog: [shared], set: allowed("auto"), readonly: true });
    const read = await screen.findByTestId("action-row-email-mail_send");
    // What happens, not what the rule says.
    expect(within(read).getByText("Mit Freigabe")).toBeInTheDocument();
    expect(within(read).getByText(why)).toBeInTheDocument();
  });

  it("says nothing of the shared name once the row is set to never", async () => {
    const shared: ConnectionActions = {
      ...MAIL,
      actions: MAIL.actions.map((a) => ({ ...a, state: "approval", stateSource: "shared_name" })),
    };
    const rules = MAIL.actions.map((a) =>
      rule({ id: a.tool, scope: { connection: "email", tool: a.tool }, state: "never" }),
    );
    renderList({ catalog: [shared], set: { basic: "ausgewogen", rules } });
    await screen.findByTestId("action-row-email-mail_send");
    expect(screen.queryByText(/heißt ebenfalls/)).toBeNull();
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

describe("ActionList, own actions", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
  });

  const WITH_OWN: ConnectionActions = {
    ...ODOO,
    actions: [
      ...ODOO.actions,
      {
        tool: "invoice_send",
        label: "Bezahlte Rechnung senden",
        kind: "outward",
        tier: "outward",
        right: "modify",
        fields: [],
        ownActionId: "oa_1",
      },
    ],
  };

  it("lists own actions with their badge and state", async () => {
    const set: GuardrailSet = {
      basic: "ausgewogen",
      rules: [
        rule({
          id: "own",
          scope: { connection: "odoo", tool: "invoice_send", ownAction: "oa_1" },
          state: "never",
        }),
      ],
    };
    const { onSetRow } = renderList({ set, catalog: [WITH_OWN] });
    const row = await screen.findByTestId("action-row-odoo-own-oa_1");
    expect(within(row).getByText("Bezahlte Rechnung senden")).toBeInTheDocument();
    expect(within(row).getByText("Eigene Aktion")).toBeInTheDocument();
    expect(row).toHaveAttribute("data-row-state", "never");
    // The generic row keeps following the tile: the own action's rule is its own.
    expect(screen.getByTestId("action-row-odoo-invoice_send")).toHaveAttribute(
      "data-row-source",
      "basic",
    );
    expect(
      within(screen.getByTestId("action-group-odoo")).getByText("2 Aktionen"),
    ).toBeInTheDocument();
    fireEvent.click(within(row).getByRole("radio", { name: /Mit Freigabe/ }));
    expect(onSetRow).toHaveBeenCalledWith(
      "odoo",
      expect.objectContaining({ ownActionId: "oa_1" }),
      "approval",
    );
  });

  it("+ Aktion offers Eigene Aktion anlegen", async () => {
    const onCreateOwnAction = vi.fn();
    renderList({ onCreateOwnAction });
    fireEvent.click(screen.getByRole("button", { name: "Aktion" }));
    fireEvent.click(await screen.findByRole("button", { name: /Eigene Aktion anlegen/ }));
    expect(onCreateOwnAction).toHaveBeenCalled();
  });

  it("before hire says where to create an own action", async () => {
    renderList();
    fireEvent.click(screen.getByRole("button", { name: "Aktion" }));
    expect(
      await screen.findByText("Nach dem Einstellen auf der Agent-Seite einrichten"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Eigene Aktion anlegen/ })).toBeNull();
  });
});

describe("own-action scope words", () => {
  it("names an own action by its own label and keeps it apart from its tool", async () => {
    const { scopeKey, scopeLabel } = await import("@/components/guardrails/state-words");
    const t = (_en: string, de: string) => de;
    const catalog: ConnectionActions[] = [
      {
        ...ODOO,
        actions: [
          ...ODOO.actions,
          { ...ODOO.actions[0], label: "Bezahlte Rechnung senden", ownActionId: "oa_1" },
        ],
      },
    ];
    const own = { connection: "odoo", tool: "invoice_send", ownAction: "oa_1" };
    expect(scopeLabel(own, catalog, t)).toBe("Bezahlte Rechnung senden");
    expect(scopeLabel({ connection: "odoo", tool: "invoice_send" }, catalog, t)).toBe(
      "Rechnung senden",
    );
    expect(scopeKey(own)).not.toBe(scopeKey({ connection: "odoo", tool: "invoice_send" }));
  });
});
