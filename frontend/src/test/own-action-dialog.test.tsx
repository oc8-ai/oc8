import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const post = vi.fn();
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, post: (...a: unknown[]) => post(...a) } };
});

import { ApiError } from "@/lib/api";
import { OwnActionDialog } from "@/components/guardrails/own-action-dialog";
import { LanguageProvider } from "@/lib/i18n";
import type { ConnectionActions } from "@/lib/guardrail-rules";

const ODOO: ConnectionActions = {
  connection: "odoo",
  label: "Odoo",
  schemaKnown: true,
  capa: true,
  connectionFields: [],
  actions: [
    {
      tool: "call_method",
      label: "Methode aufrufen",
      kind: "write",
      tier: "write",
      right: "modify",
      fields: [],
    },
  ],
};

const DRAFT = {
  action: {
    id: "oa_3f2a",
    label: "Angebote bestätigen",
    connection: "odoo",
    tool: "call_method",
    match: { model: "sale.order", method: "action_confirm" },
  },
  understoodAs: {
    de: "Eigene Aktion „Angebote bestätigen“: Methode aufrufen mit model = sale.order",
    en: "Own action “Confirm quotations”",
  },
  check: {
    check: "checkable",
    detail: {
      how: 'Erkannt am Aufruf \'call_method\' mit method = "action_confirm", model = "sale.order"',
    },
  },
};

function renderDialog() {
  const onAdd = vi.fn();
  const onOpenChange = vi.fn();
  const qc = new QueryClient();
  render(
    <QueryClientProvider client={qc}>
      <LanguageProvider>
        <OwnActionDialog
          agentId="ag-1"
          connections={[ODOO]}
          open
          onOpenChange={onOpenChange}
          onAdd={onAdd}
        />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  return { onAdd, onOpenChange };
}

function describeIt(text: string) {
  fireEvent.change(screen.getByLabelText("Welche Aktion?"), { target: { value: text } });
  fireEvent.click(screen.getByRole("button", { name: "Verstehen" }));
}

describe("OwnActionDialog", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
    post.mockReset();
  });

  it("shows the resolved call and adds it", async () => {
    post.mockResolvedValue(DRAFT);
    const { onAdd, onOpenChange } = renderDialog();
    describeIt("Angebote bestätigen");
    expect(await screen.findByText(/Verstanden als/)).toBeInTheDocument();
    expect(screen.getByText("call_method")).toBeInTheDocument();
    const call = screen.getByRole("group", { name: "Der Aufruf" });
    expect(within(call).getByText('model = "sale.order"')).toBeInTheDocument();
    expect(within(call).getByText('method = "action_confirm"')).toBeInTheDocument();
    expect(screen.getByText(/oc8 erkennt diesen Aufruf/)).toBeInTheDocument();
    expect(post).toHaveBeenCalledWith("/agents/ag-1/guardrails/own-action", {
      text: "Angebote bestätigen",
      connection: "odoo",
    });
    fireEvent.click(screen.getByRole("radio", { name: /Nie/ }));
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    expect(onAdd).toHaveBeenCalledWith(DRAFT.action, "never");
    expect(onAdd.mock.calls[0][0].id).toMatch(/^oa_/);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("shows not understood without adding", async () => {
    post.mockRejectedValue(new ApiError("x", 422, { detail: { error: "not_understood" } }));
    const { onAdd } = renderDialog();
    describeIt("irgendwas mit Zahlen");
    expect(await screen.findByText(/oc8 hat das nicht verstanden/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Übernehmen" })).toBeNull();
    expect(onAdd).not.toHaveBeenCalled();
  });

  it("words a draft it cannot recognise and does not take it", async () => {
    post.mockResolvedValue({
      ...DRAFT,
      check: {
        check: "uncheckable",
        detail: { reason: "match_not_in_schema", path: "methd", problem: "not_declared" },
      },
    });
    renderDialog();
    describeIt("Angebote bestätigen");
    expect(
      await screen.findByText(
        "Die eigene Aktion kann so nie erkannt werden: Die Aktion kennt kein Feld „methd“",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Übernehmen" })).toBeDisabled();
  });
});
