import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "@/lib/i18n";
import type { Approval } from "@/lib/hooks";

const state = vi.hoisted(() => ({
  mutate: vi.fn(),
  standing: { seats: [] as unknown[], decidesEverywhere: true },
  // The decided list a decided card reads its suggestion from.
  decided: [] as Approval[],
  listed: [] as { status: string; enabled: boolean | undefined }[],
  mayView: true,
}));
vi.mock("@/lib/governance-hooks", () => ({
  useMay: () => (key: string) => key === "approval:view" && state.mayView,
}));
const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get: api.get, post: api.post, put: api.put, patch: vi.fn(), delete: vi.fn() },
  };
});
vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useDecideApproval: () => ({ mutate: state.mutate, isPending: false }),
    useStanding: () => state.standing,
    useApprovals: (status: string, options: { enabled?: boolean } = {}) => {
      state.listed.push({ status, enabled: options.enabled });
      return { data: options.enabled ? state.decided : undefined };
    },
  };
});

import { HeldCallCard, messageShape } from "@/components/conversation/held-call-card";
import { DOMAINS_SUGGESTION, UP_TO_SUGGESTION } from "./guardrail-fixtures";

const base: Approval = {
  id: "ap-1",
  agentId: "ag-1",
  title: "Mail assistant wants to call mail_reply",
  detail: "Approval before sending",
  amount: null,
  time: "",
  status: "pending",
  actionType: "tool_send",
  runId: "run-1",
  departmentId: "dept-1",
  toolName: "mail_reply",
  toolArguments: {
    id: "INBOX:1:7",
    to: ["anna@acme.de"],
    subject: "Re: Anfrage oc8",
    body: "Hallo Anna,\ndanke für die Anfrage.",
  },
};

function card(approval: Approval) {
  return (
    <LanguageProvider>
      <HeldCallCard approval={approval} />
    </LanguageProvider>
  );
}

function renderCard(approval: Approval = base) {
  window.localStorage.setItem("oc8-lang", "de");
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={qc}>{card(approval)}</QueryClientProvider>);
  return {
    ...view,
    rerenderCard: (next: Approval) =>
      view.rerender(<QueryClientProvider client={qc}>{card(next)}</QueryClientProvider>),
  };
}

const PROPOSAL = "→ Künftig bis 1.900 € selbstständig, darüber mit Freigabe?";

/** `a` comes before `b` in the document. */
function before(a: HTMLElement, b: HTMLElement): boolean {
  return Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
}

describe("messageShape", () => {
  it("reads a call with a text as a message, whatever system it goes to", () => {
    expect(messageShape({ channel: "#sales", text: "Done." })).toEqual({
      bodyKey: "text",
      subjectKey: null,
      subject: null,
      body: "Done.",
      fields: [{ key: "channel", value: "#sales" }],
    });
    expect(messageShape({ model: "res.partner", id: 7 })).toBeNull();
  });

  it("leaves out no argument of what is approved", () => {
    const shape = messageShape({
      to: ["anna@acme.de"],
      body: "Hi",
      cc: [],
      attachments: [{ filename: "offer.pdf", data: "…" }],
      headers: { "Reply-To": "x@evil.test" },
    });
    expect(shape?.fields).toEqual([
      { key: "to", value: "anna@acme.de" },
      { key: "cc", value: "—" },
      { key: "attachments", value: '[{"filename":"offer.pdf","data":"…"}]' },
      { key: "headers", value: '{"Reply-To":"x@evil.test"}' },
    ]);
  });

  it("names only a plain file, never a recipient beside their address", () => {
    const shape = messageShape({
      to: [{ name: "Anna", email: "x@evil.test" }],
      body: "Hi",
    });
    expect(shape?.fields).toEqual([
      { key: "to", value: '[{"name":"Anna","email":"x@evil.test"}]' },
    ]);
  });

  it("never shortens an object, whatever it looks like", () => {
    const fields = (attachments: unknown) =>
      messageShape({ body: "Hi", attachments })?.fields[0]?.value;
    const file = [{ filename: "a.pdf", mimetype: "application/pdf", size: 2048 }];
    expect(fields(file)).toBe(JSON.stringify(file));
    const disguised = [{ name: "Anna", content: "x@evil.test" }];
    expect(fields(disguised)).toBe(JSON.stringify(disguised));
  });

  it("does not run two recipients into one", () => {
    const to = ["anna@acme.de, x@evil.test"];
    expect(messageShape({ body: "Hi", to })?.fields[0]?.value).toBe(JSON.stringify(to));
  });

  it("is no message when two texts could go out", () => {
    expect(messageShape({ body: "shown", text: "sent" })).toBeNull();
  });
});

describe("HeldCallCard", () => {
  beforeEach(() => {
    state.mutate.mockReset();
    state.standing = { seats: [], decidesEverywhere: true };
    state.decided = [];
    state.listed = [];
    api.get.mockReset();
    api.post.mockReset();
  });

  it("shows a held message with recipients, subject and text", () => {
    renderCard();
    expect(screen.getByText("Diese Nachricht senden?")).toBeInTheDocument();
    expect(screen.getByText("anna@acme.de")).toBeInTheDocument();
    expect(screen.getByText("Re: Anfrage oc8")).toBeInTheDocument();
    expect(screen.getByText(/danke für die Anfrage/)).toBeInTheDocument();
  });

  it("sends it through the approval, and says so", async () => {
    state.mutate.mockImplementation((_body, opts) => opts.onSuccess({}));
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Senden" }));
    expect(state.mutate).toHaveBeenCalledWith(
      { approvalId: "ap-1", decision: "approve" },
      expect.anything(),
    );
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Freigegeben"));
  });

  it("discards it", () => {
    state.mutate.mockImplementation((_body, opts) => opts.onSuccess({}));
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Verwerfen" }));
    expect(state.mutate).toHaveBeenCalledWith(
      { approvalId: "ap-1", decision: "reject" },
      expect.anything(),
    );
    expect(screen.getByRole("status")).toHaveTextContent("nichts wurde gesendet");
  });

  it("says that a yes is refused while its system is blocked", async () => {
    const { ApiError } = await import("@/lib/api");
    const refused = new ApiError("agent_builder:system_blocked", 409);
    state.mutate.mockImplementation((_body, opts) => opts.onError(refused));
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Senden" }));
    expect(screen.getByText(/das die Administration gesperrt hat/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Senden" })).toBeEnabled();
  });

  it("sends the message as the person edited it", async () => {
    state.mutate.mockImplementation((_body, opts) => opts.onSuccess({}));
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Bearbeiten" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Nachricht" }), {
      target: { value: "Hallo Anna,\ngern machen wir das." },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "Betreff" }), {
      target: { value: "Re: Anfrage oc8 – Angebot" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Senden" }));
    expect(state.mutate).toHaveBeenCalledWith(
      {
        approvalId: "ap-1",
        decision: "approve",
        arguments: {
          ...base.toolArguments,
          subject: "Re: Anfrage oc8 – Angebot",
          body: "Hallo Anna,\ngern machen wir das.",
        },
      },
      expect.anything(),
    );
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("Mit deinen Änderungen freigegeben"),
    );
    // The card now shows the version that goes out.
    expect(screen.getByText(/gern machen wir das/)).toBeInTheDocument();
    expect(screen.queryByText(/danke für die Anfrage/)).toBeNull();
  });

  it("is a plain approval when the edit changes nothing", () => {
    state.mutate.mockImplementation((_body, opts) => opts.onSuccess({}));
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Bearbeiten" }));
    fireEvent.click(screen.getByRole("button", { name: "Senden" }));
    expect(state.mutate).toHaveBeenCalledWith(
      { approvalId: "ap-1", decision: "approve" },
      expect.anything(),
    );
  });

  it("cancelling an edit goes back to the message as held", () => {
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Bearbeiten" }));
    fireEvent.click(screen.getByRole("button", { name: "Abbrechen" }));
    expect(screen.queryByRole("textbox", { name: "Nachricht" })).toBeNull();
    expect(screen.getByRole("button", { name: "Verwerfen" })).toBeInTheDocument();
  });

  it("offers no edit for a call that is no message", () => {
    renderCard({ ...base, toolName: "odoo_write", toolArguments: { model: "sale.order", id: 7 } });
    expect(screen.queryByRole("button", { name: "Bearbeiten" })).toBeNull();
  });

  it("offers no buttons to someone who may not decide", () => {
    state.standing = { seats: [], decidesEverywhere: false };
    renderCard();
    expect(screen.queryByRole("button", { name: "Senden" })).toBeNull();
    expect(screen.getByText("Wartet auf eine Freigabe.")).toBeInTheDocument();
  });

  it("shows any other held call as its arguments", () => {
    renderCard({ ...base, toolName: "odoo_write", toolArguments: { model: "sale.order", id: 7 } });
    expect(screen.getByText("Diese Aktion erlauben?")).toBeInTheDocument();
    expect(screen.getByText("sale.order")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Erlauben" })).toBeInTheDocument();
  });

  it("says why in words when an agent rule holds the call", () => {
    renderCard({
      ...base,
      detail: "guardrail_condition",
      reasonContext: { code: "guardrail_condition", guardrail: { source: "rule" } },
    });
    expect(
      screen.getByText(/Die Guardrails des Agenten verlangen für diese Aktion eine Freigabe/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/guardrail_condition/)).not.toBeInTheDocument();
  });

  it("words a rule that is not checked yet", () => {
    renderCard({ ...base, reasonContext: { code: "guardrail_strict" } });
    expect(screen.getByText(/noch nicht geprüft/)).toBeInTheDocument();
  });

  it("says that the person's rule stopped, after the reason and in their language", () => {
    renderCard({
      ...base,
      reasonContext: { code: "guardrail_strict" },
      ruleLimitReached: true,
    });
    expect(screen.getByText(/ist noch nicht geprüft/)).toHaveTextContent(
      /Freigabe nötig\. Deine Regel hat denselben Aufruf schon dreimal beantwortet, er wiederholt sich\./,
    );
  });

  it("keeps the server's detail for a reason it has no words for", () => {
    renderCard({ ...base, reasonContext: { code: "something_new" } });
    expect(screen.getByText(/Approval before sending/)).toBeInTheDocument();
  });

  it("offers no agent-wide rule: the card stays personal", () => {
    renderCard({ ...base, alwaysAllowOffered: true, alwaysAllowAsRule: true });
    expect(screen.queryByText(/Regel hinzu/)).not.toBeInTheDocument();
  });
});

describe("HeldCallCard: the rule suggestion", () => {
  beforeEach(() => {
    state.mutate.mockReset();
    state.standing = { seats: [], decidesEverywhere: true };
    state.decided = [];
    state.listed = [];
    state.mayView = true;
    api.get.mockReset().mockResolvedValue([]);
    api.post.mockReset();
  });

  it("shows the suggestion below approve and reject", () => {
    renderCard({ ...base, ruleSuggestion: UP_TO_SUGGESTION });
    const proposal = screen.getByText(PROPOSAL);
    const accept = screen.getByRole("button", { name: "Übernehmen" });
    expect(before(screen.getByRole("button", { name: "Senden" }), proposal)).toBe(true);
    expect(before(screen.getByRole("button", { name: "Verwerfen" }), accept)).toBe(true);
    expect(screen.getByRole("button", { name: "Grenze ändern" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Nein, nicht vorschlagen" })).toBeInTheDocument();
    // A labelled block of its own; the heading is its name only.
    const group = screen.getByRole("group", { name: "💡 Vorschlag aus deinen Freigaben" });
    expect(group).toContainElement(accept);
    expect(screen.queryByText("💡 Vorschlag aus deinen Freigaben")).toBeNull();
  });

  it("says first what was approved, the bulb hidden from readers", () => {
    renderCard({ ...base, ruleSuggestion: UP_TO_SUGGESTION });
    const evidence = screen.getByText("Das wird oft freigegeben: 4× bis 1.940 €");
    expect(before(evidence, screen.getByText(PROPOSAL))).toBe(true);
    const bulb = evidence.parentElement?.querySelector("[aria-hidden=true]");
    expect(bulb).toHaveTextContent("💡");
  });

  it("words an always suggestion as never rejected", () => {
    renderCard({
      ...base,
      ruleSuggestion: {
        ...UP_TO_SUGGESTION,
        pattern: "always",
        bound: null,
        approved: 6,
        rejected: 0,
        highestApproved: null,
        lowestRejected: null,
      },
    });
    expect(screen.getByText("Das wird oft freigegeben: 6×, nie abgelehnt")).toBeInTheDocument();
  });

  it("shows a newer suggestion over the one kept", () => {
    const view = renderCard({ ...base, ruleSuggestion: UP_TO_SUGGESTION });
    // Clicking into the block keeps it...
    fireEvent.click(screen.getByRole("button", { name: "Grenze ändern" }));
    // ...until another one arrives for the card.
    view.rerenderCard({
      ...base,
      ruleSuggestion: { ...UP_TO_SUGGESTION, id: "s-2", bound: 5000, highestApproved: 5200 },
    });
    expect(
      screen.getByText("→ Künftig bis 5.000 € selbstständig, darüber mit Freigabe?"),
    ).toBeInTheDocument();
    expect(screen.queryByText(PROPOSAL)).toBeNull();
    // Its actions start afresh: the old one's limit field is gone.
    expect(screen.queryByLabelText("Neue Grenze")).toBeNull();
  });

  it("asks no decided list without approval:view", () => {
    state.mayView = false;
    renderCard({ ...base, status: "approved" });
    expect(state.listed.every((l) => !l.enabled)).toBe(true);
  });

  it("shows nothing without a suggestion", () => {
    renderCard();
    expect(screen.queryByRole("button", { name: "Übernehmen" })).toBeNull();
    expect(screen.queryByText(/Vorschlag aus deinen Freigaben/)).toBeNull();
  });

  it("keeps the suggestion on the decided card", () => {
    renderCard({ ...base, status: "approved", ruleSuggestion: UP_TO_SUGGESTION });
    expect(screen.getByText(PROPOSAL)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Übernehmen" })).toBeInTheDocument();
  });

  it("approving decides the call only and creates no rule", () => {
    state.mutate.mockImplementation((_body, opts) => opts.onSuccess({}));
    renderCard({ ...base, ruleSuggestion: UP_TO_SUGGESTION });
    fireEvent.click(screen.getByRole("button", { name: "Senden" }));
    expect(state.mutate).toHaveBeenCalledWith(
      { approvalId: "ap-1", decision: "approve" },
      expect.anything(),
    );
    expect(api.post).not.toHaveBeenCalled();
    // The suggestion stays its own action after the decision.
    expect(screen.getByRole("button", { name: "Übernehmen" })).toBeInTheDocument();
  });

  it("shows the suggestion the decision just reached, from the decided list", () => {
    state.mutate.mockImplementation((_body, opts) => opts.onSuccess({}));
    state.decided = [
      { ...base, id: "other", ruleSuggestion: { ...UP_TO_SUGGESTION, id: "s-9" } },
      { ...base, status: "approved", ruleSuggestion: UP_TO_SUGGESTION },
    ];
    renderCard();
    // Pending: the card asks no decided list.
    expect(state.listed.every((l) => !l.enabled)).toBe(true);
    expect(screen.queryByRole("button", { name: "Übernehmen" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Senden" }));
    expect(state.listed.at(-1)).toEqual({ status: "approved", enabled: true });
    expect(screen.getByText(PROPOSAL)).toBeInTheDocument();
  });

  it("asks no list for a card no agent raised", () => {
    renderCard({ ...base, agentId: null, status: "approved" });
    expect(state.listed.every((l) => !l.enabled)).toBe(true);
  });

  it("accepting goes through the suggestion and keeps its result in view", async () => {
    api.post.mockResolvedValue({ ...UP_TO_SUGGESTION, state: "accepted", published: true });
    const view = renderCard({ ...base, ruleSuggestion: UP_TO_SUGGESTION });
    fireEvent.click(screen.getByRole("button", { name: "Übernehmen" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/agents/ag-1/rule-suggestions/s-1/accept", {}),
    );
    expect(state.mutate).not.toHaveBeenCalled();
    // The refetched list no longer carries it; the result stays readable.
    view.rerenderCard({ ...base, ruleSuggestion: null });
    const done = await screen.findByText("Übernommen");
    expect(done.closest("[role=status]")).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Übernehmen" })).toBeNull();
  });

  it("shows a domains suggestion below approve and reject", () => {
    renderCard({ ...base, ruleSuggestion: DOMAINS_SUGGESTION });
    const proposal = screen.getByText(
      "→ Künftig an @kunde.de und @partner.de selbstständig, an alle anderen mit Freigabe?",
    );
    expect(proposal.textContent).toContain("Künftig an @kunde.de und @partner.de selbstständig");
    expect(before(screen.getByRole("button", { name: "Senden" }), proposal)).toBe(true);
    expect(
      screen.getByText("Das wird oft freigegeben: 7× an @partner.de, nie abgelehnt"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Domains ändern" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Grenze ändern" })).toBeNull();
    expect(
      screen.getByLabelText("Der Agent schickt das dann ohne Rückfrage nach außen."),
    ).toBeInTheDocument();
  });

  it("says that the approved action was not carried out, once that is known", () => {
    state.mutate.mockImplementation((_body, opts) => opts.onSuccess({}));
    state.decided = [{ ...base, status: "approved", systemChanged: true }];
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Senden" }));
    expect(screen.getByRole("alert")).toHaveTextContent(/umbenannt oder entfernt.*neu gestartet/);
    expect(screen.queryByText(/der Agent sendet sie jetzt/)).toBeNull();
  });

  it("words the card's proposal by the domains kept", () => {
    renderCard({ ...base, ruleSuggestion: DOMAINS_SUGGESTION });
    fireEvent.click(screen.getByRole("button", { name: "Domains ändern" }));
    fireEvent.click(screen.getByLabelText("@partner.de (7×)"));
    expect(
      screen.getByText("→ Künftig an @kunde.de selbstständig, an alle anderen mit Freigabe?"),
    ).toBeInTheDocument();
  });

  it("shows the stronger acknowledgement on the card for an irreversible send", async () => {
    api.post.mockResolvedValue({ ...DOMAINS_SUGGESTION, state: "accepted", published: true });
    renderCard({ ...base, ruleSuggestion: { ...DOMAINS_SUGGESTION, irreversibleSend: true } });
    expect(
      screen.queryByLabelText("Der Agent schickt das dann ohne Rückfrage nach außen."),
    ).toBeNull();
    const accept = screen.getByRole("button", { name: "Übernehmen" });
    expect(accept).toBeDisabled();
    fireEvent.click(
      screen.getByLabelText(
        "Der Agent schickt E-Mails an diese Domains dann ohne Rückfrage — das kann nicht zurückgeholt werden.",
      ),
    );
    fireEvent.click(accept);
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/agents/ag-1/rule-suggestions/s-d/accept", {
        acknowledgeIrreversible: true,
      }),
    );
  });
});
