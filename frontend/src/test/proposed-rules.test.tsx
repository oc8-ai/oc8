import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ProposedRules } from "@/components/conversation/proposed-rules";
import type { BuilderOwnActionDTO, BuilderRuleDTO } from "@/lib/agent-builder-api";

const RECORD_RULE: BuilderRuleDTO = {
  id: "big",
  connection: "odoo",
  tool: "update_record",
  kind: null,
  state: null,
  text: null,
  understoodAs: {
    de: "Datensatz ändern (odoo): wenn record.amount_total größer als 1000: mit Freigabe",
    en: "Update record (odoo): if record.amount_total greater than 1000: with approval",
  },
  check: "pending",
  reason: "test_pending",
  checkPaths: [
    { readTool: "get_record", readToolLabel: "Datensatz lesen", field: "record.amount_total" },
  ],
  reasonWords: {
    de: "Wird getestet … an einem echten Datensatz; bis dahin braucht es eine Freigabe",
    en: "Being tested … on a real record; until then it needs approval",
  },
};

const OWN: BuilderOwnActionDTO = {
  id: "oa_123",
  label: "Angebote bestätigen",
  connection: "odoo",
  tool: "update_record",
  match: { model: "sale.order", "values.state": "sale" },
  check: "checkable",
  reason: null,
  reasonWords: null,
  understoodAs: {
    de: 'Angebote bestätigen: update_record mit model = "sale.order"',
    en: 'Angebote bestätigen: update_record with model = "sale.order"',
  },
};

describe("ProposedRules", () => {
  it("shows how a record rule is checked and that it waits for its test", () => {
    render(<ProposedRules rules={[RECORD_RULE]} />);
    const list = screen.getByRole("list", { name: "Proposed rules" });
    expect(
      within(list).getByText(
        "How oc8 checks it: reads “record.amount_total” with Datensatz lesen before the call",
      ),
    ).toBeInTheDocument();
    expect(
      within(list).getAllByText("Being tested … on a real record; until then it needs approval")
        .length,
    ).toBeGreaterThan(0);
    expect(within(list).getByRole("img").textContent).toBe("⏳");
  });

  it("lists the own actions a proposal adds with their check", () => {
    render(<ProposedRules rules={[]} ownActions={[OWN]} />);
    const list = screen.getByRole("list", { name: "Own actions" });
    expect(within(list).getByText("Own action: Angebote bestätigen")).toBeInTheDocument();
    expect(within(list).getByRole("img", { name: "oc8 recognises this call" }).textContent).toBe(
      "✅",
    );
    expect(
      within(list).getByText(
        'Understood as Angebote bestätigen: update_record with model = "sale.order"',
      ),
    ).toBeInTheDocument();
  });
});
