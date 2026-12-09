import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "@/lib/i18n";
import type { Approval } from "@/lib/hooks";

const state = vi.hoisted(() => ({
  mutate: vi.fn(),
  standing: { seats: [] as unknown[], decidesEverywhere: true },
}));
vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useDecideApproval: () => ({ mutate: state.mutate, isPending: false }),
    useStanding: () => state.standing,
  };
});

import { HeldCallCard, messageShape } from "@/components/conversation/held-call-card";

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

function renderCard(approval: Approval = base) {
  window.localStorage.setItem("oc8-lang", "de");
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <LanguageProvider>
        <HeldCallCard approval={approval} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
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

  it("keeps the server's detail for a reason it has no words for", () => {
    renderCard({ ...base, reasonContext: { code: "something_new" } });
    expect(screen.getByText(/Approval before sending/)).toBeInTheDocument();
  });

  it("offers no agent-wide rule: the card stays personal", () => {
    renderCard({ ...base, alwaysAllowOffered: true, alwaysAllowAsRule: true });
    expect(screen.queryByText(/Regel hinzu/)).not.toBeInTheDocument();
  });
});
