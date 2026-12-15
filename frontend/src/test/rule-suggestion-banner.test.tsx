// The banner under "Was darf er?": a rule the agent's approvals suggest,
// for whoever may edit the agent (GET /agents/{id}/rule-suggestions),
// accepted, changed or declined in place.
import "./setup";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentGuardrails } from "@/lib/guardrail-rules";
import type { RuleSuggestion } from "@/lib/guardrails-api";
import { DOMAINS_SUGGESTION, MAIL } from "./guardrail-fixtures";

const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn() }));
vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get: api.get, post: api.post, put: api.put, patch: vi.fn(), delete: vi.fn() },
  };
});
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() } }));

import { AgentRulesPanel } from "@/components/guardrails/agent-rules-panel";
import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";

const AGENT_ID = "a-1";
const LIST = `/agents/${AGENT_ID}/rule-suggestions`;

const RULES: AgentGuardrails = {
  basic: "ausgewogen",
  rules: [],
  actions: [MAIL],
  adminRows: [],
  mayEdit: true,
  internalDomains: [],
};

const UP_TO: RuleSuggestion = {
  id: "s-1",
  agentId: AGENT_ID,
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
  id: "s-2",
  pattern: "always",
  bound: null,
  approved: 6,
  rejected: 0,
  highestApproved: null,
  lowestRejected: null,
};

let suggestions: RuleSuggestion[] = [];

function serve(guardrails: AgentGuardrails = RULES) {
  api.get.mockImplementation((path: string) => {
    if (path === `/agents/${AGENT_ID}/guardrails`) return Promise.resolve(guardrails);
    if (path === LIST) return Promise.resolve(suggestions);
    return Promise.resolve([]);
  });
}

/** The accept answers with the row as decided, and the list no longer
 *  carries it. */
function acceptAnswers(published: boolean) {
  api.post.mockImplementation((path: string) => {
    const s = suggestions.find((x) => path.includes(x.id))!;
    suggestions = suggestions.filter((x) => x.id !== s.id);
    if (path.endsWith("/decline")) return Promise.resolve({ ...s, state: "declined" });
    return Promise.resolve({ ...s, state: "accepted", ruleId: "r-new", published });
  });
}

function show(mayManage = true) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={qc}>
      <LanguageProvider>{children}</LanguageProvider>
    </QueryClientProvider>
  );
  render(<AgentRulesPanel agentId={AGENT_ID} mayManage={mayManage} />, { wrapper });
  return qc;
}

beforeEach(() => {
  api.get.mockReset();
  api.post.mockReset();
  api.put.mockReset();
  window.localStorage.setItem("oc8-lang", "de");
  suggestions = [UP_TO];
  serve();
});

const banner = () => screen.findByText("💡 Vorschlag aus deinen Freigaben");

describe("RuleSuggestionBanner", () => {
  it("shows the spec's example", async () => {
    show();
    await banner();
    expect(
      screen.getByText(
        "„Rechnung versenden“ (Odoo): 4× freigegeben, alle bis 1.940 € – 1× abgelehnt bei 8.500 €",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("→ Künftig bis 1.900 € selbstständig, darüber mit Freigabe?"),
    ).toBeInTheDocument();
    expect(screen.getByText("Freigegeben von: Anna (3×), du (1×)")).toBeInTheDocument();
  });

  it("shows the banner to editors only", async () => {
    serve({ ...RULES, mayEdit: false });
    show();
    await screen.findByText("Was darf er?");
    expect(screen.queryByText("💡 Vorschlag aus deinen Freigaben")).toBeNull();
    expect(api.get).not.toHaveBeenCalledWith(LIST);
  });

  it("asks nothing of someone who may not manage the agent", async () => {
    show(false);
    await screen.findByText("Was darf er?");
    expect(screen.queryByText("💡 Vorschlag aus deinen Freigaben")).toBeNull();
    expect(api.get).not.toHaveBeenCalledWith(LIST);
  });

  it("shows nothing without a suggestion", async () => {
    suggestions = [];
    show();
    await screen.findByText("Was darf er?");
    await waitFor(() => expect(api.get).toHaveBeenCalledWith(LIST));
    expect(screen.queryByText("💡 Vorschlag aus deinen Freigaben")).toBeNull();
  });

  it("accepts with one click", async () => {
    acceptAnswers(true);
    const qc = show();
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() => expect(api.post).toHaveBeenCalledWith(`${LIST}/s-1/accept`, {}));
    const status = await screen.findByText("Übernommen");
    expect(status.closest("[role=status]")).not.toBeNull();
    expect(document.activeElement).toBe(status);
    expect(screen.queryByRole("button", { name: "Übernehmen" })).toBeNull();
    const keys = invalidate.mock.calls.map((c) => JSON.stringify(c[0]?.queryKey));
    expect(keys).toEqual(
      expect.arrayContaining([
        JSON.stringify(["agents", AGENT_ID, "rule-suggestions"]),
        JSON.stringify(["agents", AGENT_ID, "guardrails"]),
        JSON.stringify(["agents", AGENT_ID, "draft-status"]),
        JSON.stringify(["approvals"]),
      ]),
    );
  });

  it("says when the rule waits for publishing", async () => {
    acceptAnswers(false);
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    expect(await screen.findByText(/noch nicht veröffentlicht/)).toBeInTheDocument();
  });

  it("changes the bound to any value", async () => {
    acceptAnswers(true);
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Grenze ändern" }));
    const input = screen.getByLabelText("Neue Grenze");
    expect(input).toHaveValue(1900);
    expect(document.activeElement).toBe(input);
    fireEvent.change(input, { target: { value: "5000" } });
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-1/accept`, { bound: "5000" }),
    );
  });

  it("sends a long bound exactly", async () => {
    acceptAnswers(true);
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Grenze ändern" }));
    const input = screen.getByLabelText("Neue Grenze");
    fireEvent.change(input, { target: { value: "9".repeat(28) } });
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-1/accept`, { bound: "9".repeat(28) }),
    );
  });

  it("round-trips a 20-digit bound", async () => {
    acceptAnswers(true);
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Grenze ändern" }));
    fireEvent.change(screen.getByLabelText("Neue Grenze"), {
      target: { value: "12345678901234567890" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-1/accept`, {
        bound: "12345678901234567890",
      }),
    );
  });

  it("prefills a large bound without an exponent", async () => {
    suggestions = [{ ...UP_TO, bound: 1e27 }];
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Grenze ändern" }));
    const input = screen.getByLabelText("Neue Grenze") as HTMLInputElement;
    expect(input.value).toBe("1" + "0".repeat(27));
    expect(input.value).not.toContain("e");
  });

  it("says Übernommen only once the rules are fetched again", async () => {
    acceptAnswers(true);
    show();
    await banner();
    let release: (v: AgentGuardrails) => void = () => undefined;
    api.get.mockImplementation((path: string) => {
      if (path === `/agents/${AGENT_ID}/guardrails`)
        return new Promise<AgentGuardrails>((resolve) => (release = resolve));
      if (path === LIST) return Promise.resolve(suggestions);
      return Promise.resolve([]);
    });
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByText("Übernommen")).toBeNull();
    release(RULES);
    expect(await screen.findByText("Übernommen")).toBeInTheDocument();
  });

  it("words a refused rule without its position", async () => {
    api.post.mockRejectedValue(
      new ApiError("refused", 422, { detail: { error: "admin_rule_locked", index: 3 } }),
    );
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    const said = await screen.findByText(/Vorgaben des Admins/);
    expect(said.textContent).not.toMatch(/Regel 4/);
  });

  it("refuses a bound that is not a positive number", async () => {
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Grenze ändern" }));
    const input = screen.getByLabelText("Neue Grenze");
    fireEvent.change(input, { target: { value: "0" } });
    expect(screen.getByRole("button", { name: "Übernehmen" })).toBeDisabled();
    expect(screen.getByText(/positive Zahl/)).toBeInTheDocument();
    fireEvent.change(input, { target: { value: "1" + "0".repeat(28) } });
    expect(screen.getByRole("button", { name: "Übernehmen" })).toBeDisabled();
    expect(api.post).not.toHaveBeenCalled();
  });

  it("says why the server refused the bound", async () => {
    api.post.mockRejectedValue(new ApiError("refused", 422, { detail: { code: "bound_invalid" } }));
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Grenze ändern" }));
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    const message = await screen.findByText(/Diese Grenze geht nicht/);
    expect(message.closest("[role=status]")).not.toBeNull();
    expect(screen.getByRole("button", { name: "Übernehmen" })).toBeInTheDocument();
  });

  it("needs the outward tick before accepting", async () => {
    suggestions = [{ ...UP_TO, tier: "outward" }];
    acceptAnswers(true);
    show();
    await banner();
    const accept = screen.getByRole("button", { name: "Übernehmen" });
    expect(accept).toBeDisabled();
    fireEvent.click(screen.getByLabelText("Der Agent schickt das dann ohne Rückfrage nach außen."));
    expect(accept).toBeEnabled();
    fireEvent.click(accept);
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-1/accept`, { acknowledgeOutward: true }),
    );
  });

  it("declines and disappears", async () => {
    acceptAnswers(true);
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Nein, nicht vorschlagen" }));
    await waitFor(() => expect(api.post).toHaveBeenCalledWith(`${LIST}/s-1/decline`));
    await waitFor(() => expect(screen.queryByText("💡 Vorschlag aus deinen Freigaben")).toBeNull());
    const said = await screen.findByText(/wird nicht wieder vorgeschlagen/);
    expect(said.closest("[role=status]")).not.toBeNull();
    expect(screen.getAllByText(/wird nicht wieder vorgeschlagen/)).toHaveLength(1);
    expect(document.activeElement).toBe(said.closest("[tabindex='-1']"));
  });

  it("offers no bound change for always", async () => {
    suggestions = [ALWAYS];
    show();
    await banner();
    expect(screen.getByText("→ Künftig selbstständig?")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Übernehmen" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Grenze ändern" })).toBeNull();
  });

  it("says a stale suggestion is no longer current and fetches again", async () => {
    api.post.mockImplementation(() => {
      suggestions = [];
      return Promise.reject(new ApiError("stale", 409, { detail: { code: "stale" } }));
    });
    show();
    await banner();
    const lists = () => api.get.mock.calls.filter((c) => c[0] === LIST).length;
    const before = lists();
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    expect(await screen.findByText("Dieser Vorschlag ist nicht mehr aktuell.")).toBeInTheDocument();
    await waitFor(() => expect(lists()).toBeGreaterThan(before));
    expect(screen.queryByRole("button", { name: "Übernehmen" })).toBeNull();
  });

  it("says when another rule now covers the action", async () => {
    api.post.mockRejectedValue(new ApiError("exists", 409, { detail: { code: "rule_exists" } }));
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    expect(
      await screen.findByText("Für diese Aktion gibt es inzwischen eine andere Regel."),
    ).toBeInTheDocument();
  });

  it("waits for unsaved edits of the rules before accepting", async () => {
    show();
    await banner();
    fireEvent.click(screen.getByRole("radio", { name: /Vorsichtig/ }));
    expect(screen.getByRole("button", { name: "Übernehmen" })).toBeDisabled();
    expect(screen.getByText(/Speichere oder verwirf zuerst/)).toBeInTheDocument();
  });
});

describe("RuleSuggestionBanner: domains", () => {
  const DOMAINS: RuleSuggestion = { ...DOMAINS_SUGGESTION, agentId: AGENT_ID };
  const OUTWARD_TICK = "Der Agent schickt das dann ohne Rückfrage nach außen.";
  const IRREVERSIBLE =
    "Der Agent schickt E-Mails an diese Domains dann ohne Rückfrage — das kann nicht zurückgeholt werden.";

  beforeEach(() => {
    suggestions = [DOMAINS];
  });

  it("shows the proposed domains with their counts, never an address", async () => {
    show();
    await banner();
    expect(
      screen.getByText(
        "→ Künftig an @kunde.de und @partner.de selbstständig, an alle anderen mit Freigabe?",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Grenze ändern" })).toBeNull();
    expect(document.body.textContent).not.toMatch(/\w@\w/);
  });

  it("lets the person remove domains, never add", async () => {
    acceptAnswers(true);
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Domains ändern" }));
    const boxes = screen.getAllByRole("checkbox", { name: /@(kunde|partner)\.de/ });
    expect(boxes).toHaveLength(2);
    for (const box of boxes) expect(box).toBeChecked();
    expect(screen.getByLabelText("@kunde.de (5×)")).toBeInTheDocument();
    expect(screen.getByLabelText("@partner.de (7×)")).toBeInTheDocument();
    const region = screen.getByRole("region", { name: "💡 Vorschlag aus deinen Freigaben" });
    expect(within(region).queryByRole("textbox")).toBeNull();
    expect(within(region).queryByRole("spinbutton")).toBeNull();
    fireEvent.click(screen.getByLabelText("@kunde.de (5×)"));
    fireEvent.click(screen.getByLabelText(OUTWARD_TICK));
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-d/accept`, {
        domains: ["partner.de"],
        acknowledgeOutward: true,
      }),
    );
  });

  it("sends no domains when none was removed", async () => {
    acceptAnswers(true);
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Domains ändern" }));
    fireEvent.click(screen.getByLabelText(OUTWARD_TICK));
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-d/accept`, { acknowledgeOutward: true }),
    );
  });

  it("forgets removed domains when the list closes", async () => {
    acceptAnswers(true);
    show();
    await banner();
    const change = screen.getByRole("button", { name: "Domains ändern" });
    fireEvent.click(change);
    fireEvent.click(screen.getByLabelText("@kunde.de (5×)"));
    fireEvent.click(change);
    expect(screen.queryByLabelText("@kunde.de (5×)")).toBeNull();
    expect(
      screen.getByText(
        "→ Künftig an @kunde.de und @partner.de selbstständig, an alle anderen mit Freigabe?",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(OUTWARD_TICK));
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-d/accept`, { acknowledgeOutward: true }),
    );
  });

  it("words the proposal by the domains kept while the list is open", async () => {
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Domains ändern" }));
    fireEvent.click(screen.getByLabelText("@kunde.de (5×)"));
    expect(
      screen.getByText("→ Künftig an @partner.de selbstständig, an alle anderen mit Freigabe?"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        "→ Künftig an @kunde.de und @partner.de selbstständig, an alle anderen mit Freigabe?",
      ),
    ).toBeNull();
  });

  it("says what removing an already accepted domain costs", async () => {
    suggestions = [
      {
        ...DOMAINS,
        acceptedDomains: ["partner.de"],
        domainCounts: [{ domain: "kunde.de", approved: 5 }],
      },
    ];
    acceptAnswers(true);
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Domains ändern" }));
    const hint = "@partner.de wird aus der Regel genommen und nicht mehr vorgeschlagen.";
    expect(screen.queryByText(hint)).toBeNull();
    fireEvent.click(screen.getByLabelText("@partner.de (schon selbstständig)"));
    expect(screen.getByText(hint)).toBeInTheDocument();
    // Removing a new domain costs nothing beyond this suggestion.
    fireEvent.click(screen.getByLabelText("@partner.de (schon selbstständig)"));
    fireEvent.click(screen.getByLabelText("@kunde.de (5×)"));
    expect(screen.queryByText(/aus der Regel genommen/)).toBeNull();
    fireEvent.click(screen.getByLabelText("@kunde.de (5×)"));
    fireEvent.click(screen.getByLabelText("@partner.de (schon selbstständig)"));
    fireEvent.click(screen.getByLabelText(OUTWARD_TICK));
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-d/accept`, {
        domains: ["kunde.de"],
        acknowledgeOutward: true,
      }),
    );
  });

  it("sends the kept domains with the stronger acknowledgement", async () => {
    suggestions = [{ ...DOMAINS, irreversibleSend: true }];
    acceptAnswers(true);
    show();
    await banner();
    fireEvent.click(screen.getByRole("button", { name: "Domains ändern" }));
    fireEvent.click(screen.getByLabelText("@kunde.de (5×)"));
    fireEvent.click(screen.getByLabelText(IRREVERSIBLE));
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-d/accept`, {
        domains: ["partner.de"],
        acknowledgeIrreversible: true,
      }),
    );
  });

  it("disables accept with no domain left", async () => {
    show();
    await banner();
    fireEvent.click(screen.getByLabelText(OUTWARD_TICK));
    fireEvent.click(screen.getByRole("button", { name: "Domains ändern" }));
    fireEvent.click(screen.getByLabelText("@kunde.de (5×)"));
    fireEvent.click(screen.getByLabelText("@partner.de (7×)"));
    expect(screen.getByRole("button", { name: "Übernehmen" })).toBeDisabled();
    expect(screen.getByText(/mindestens eine/)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("@partner.de (7×)"));
    expect(screen.getByRole("button", { name: "Übernehmen" })).toBeEnabled();
  });

  it("needs the outward tick for a domains suggestion", async () => {
    acceptAnswers(true);
    show();
    await banner();
    const accept = screen.getByRole("button", { name: "Übernehmen" });
    expect(accept).toBeDisabled();
    fireEvent.click(screen.getByLabelText(OUTWARD_TICK));
    expect(accept).toBeEnabled();
    fireEvent.click(accept);
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-d/accept`, { acknowledgeOutward: true }),
    );
  });

  it("asks the stronger acknowledgement instead of the outward tick on an irreversible send", async () => {
    suggestions = [{ ...DOMAINS, irreversibleSend: true }];
    acceptAnswers(true);
    show();
    await banner();
    expect(screen.queryByLabelText(OUTWARD_TICK)).toBeNull();
    const accept = screen.getByRole("button", { name: "Übernehmen" });
    expect(accept).toBeDisabled();
    fireEvent.click(screen.getByLabelText(IRREVERSIBLE));
    expect(accept).toBeEnabled();
    fireEvent.click(accept);
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${LIST}/s-d/accept`, {
        acknowledgeIrreversible: true,
      }),
    );
  });

  it("says what the new refusals mean", async () => {
    for (const [code, words] of [
      [
        "irreversible_not_acknowledged",
        "Bestätige zuerst, dass der Agent dann ohne Rückfrage schickt.",
      ],
      ["domains_invalid", "Behalte mindestens eine der vorgeschlagenen Domains."],
      ["domains_not_allowed", "Bei diesem Vorschlag lassen sich keine Domains ändern."],
    ] as const) {
      api.post.mockReset().mockRejectedValue(new ApiError("refused", 422, { detail: { code } }));
      const view = show();
      await banner();
      fireEvent.click(screen.getByLabelText(OUTWARD_TICK));
      fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
      const said = await screen.findByText(words);
      expect(said.closest("[role=status]")).not.toBeNull();
      view.clear();
      cleanup();
    }
  });

  it("reads the request's own domains validation as domains_invalid", async () => {
    api.post.mockRejectedValue(
      new ApiError("invalid", 422, {
        detail: [{ loc: ["body", "domains"], msg: "too short", type: "too_short" }],
      }),
    );
    show();
    await banner();
    fireEvent.click(screen.getByLabelText(OUTWARD_TICK));
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    expect(
      await screen.findByText("Behalte mindestens eine der vorgeschlagenen Domains."),
    ).toBeInTheDocument();
  });
});
