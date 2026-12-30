import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/governance-hooks", () => ({ useMay: () => () => true }));

const { toastSuccess, toastInfo } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastInfo: vi.fn(),
}));
vi.mock("sonner", () => ({
  toast: { success: toastSuccess, info: toastInfo, warning: vi.fn(), error: vi.fn() },
}));

import { ApprovalPane } from "@/components/dashboard/widgets/approvals-widget";
import type { Approval } from "@/lib/hooks";
import { LanguageProvider } from "@/lib/i18n";
import { UP_TO_SUGGESTION } from "./guardrail-fixtures";

const HELD: Approval = {
  id: "a1",
  agentId: "agent-1",
  agentName: "Nora",
  title: "Nora wants to call mail_draft",
  detail: "",
  amount: null,
  time: "",
  status: "pending",
  actionType: "tool_send",
  toolName: "mail_draft",
  toolArguments: { to: "x@kunde.de" },
};

function renderPane(approval: Approval, onDecide = vi.fn()) {
  render(
    <ApprovalPane
      approval={approval}
      mayAct
      viewOnlyBecause="seat"
      busy={false}
      onDecide={onDecide}
    />,
  );
  return onDecide;
}

describe('"Immer erlauben" as a rule on the agent', () => {
  it("offers it when the server says it adds a rule, and sends it with the approval", () => {
    const onDecide = renderPane({ ...HELD, alwaysAllowOffered: true, alwaysAllowAsRule: true });
    const toggle = screen.getByRole("button", { name: /always allow/i });
    expect(toggle).toHaveAttribute("title", expect.stringMatching(/rule to Nora/i));
    fireEvent.click(toggle);
    fireEvent.click(screen.getByRole("button", { name: /^approve$/i }));
    fireEvent.click(screen.getByRole("button", { name: /yes, approve/i }));
    expect(onDecide).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: "a1" }),
      "approve",
      "",
      null,
      true,
    );
  });

  it("offers nothing when the server does not", () => {
    renderPane({ ...HELD, alwaysAllowOffered: false, alwaysAllowAsRule: false });
    expect(screen.queryByRole("button", { name: /always allow/i })).toBeNull();
  });
});

describe("a card the person's rule no longer answers", () => {
  const LINE = "Answered by your rule three times already, the call repeats.";

  it("says so beside the reason", () => {
    renderPane({
      ...HELD,
      reasonContext: { code: "guardrail_strict" },
      ruleLimitReached: true,
    });
    expect(screen.getByText(/has not been checked yet/)).toBeInTheDocument();
    expect(screen.getByText(LINE)).toBeInTheDocument();
  });

  it("says so beside the server's own words, and not on any other card", () => {
    renderPane({ ...HELD, detail: "Waits for you", ruleLimitReached: true });
    expect(screen.getByText("Waits for you")).toBeInTheDocument();
    expect(screen.getByText(LINE)).toBeInTheDocument();
    renderPane({ ...HELD, id: "a2" });
    expect(screen.getAllByText(LINE)).toHaveLength(1);
  });
});

describe("a rule suggestion in the inbox", () => {
  async function renderGerman(approval: Approval, onDecide = vi.fn()) {
    const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
    window.localStorage.setItem("oc8-lang", "de");
    const view = render(
      <QueryClientProvider client={new QueryClient()}>
        <LanguageProvider>
          <ApprovalPane
            approval={approval}
            mayAct
            viewOnlyBecause="seat"
            busy={false}
            onDecide={onDecide}
          />
        </LanguageProvider>
      </QueryClientProvider>,
    );
    return { view, onDecide };
  }
  const offered = { ...HELD, alwaysAllowOffered: true, alwaysAllowAsRule: true };

  it("replaces Immer erlauben with the suggestion for that action", async () => {
    const { view, onDecide } = await renderGerman({
      ...offered,
      ruleSuggestion: UP_TO_SUGGESTION,
    });
    expect(screen.queryByRole("button", { name: "Immer erlauben" })).toBeNull();
    const accept = screen.getByRole("button", { name: "Übernehmen" });
    const approve = screen.getByRole("button", { name: "Zustimmen" });
    // Below Approve/Reject, as an action of its own.
    expect(approve.compareDocumentPosition(accept) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const proposal = screen.getByText("→ Künftig bis 1.900 € selbstständig, darüber mit Freigabe?");
    const evidence = screen.getByText("Das wird oft freigegeben: 4× bis 1.940 €");
    expect(
      evidence.compareDocumentPosition(proposal) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(evidence.parentElement?.querySelector("[aria-hidden=true]")).toHaveTextContent("💡");
    expect(screen.queryByText("💡 Vorschlag aus deinen Freigaben")).toBeNull();
    expect(
      screen.getByRole("group", { name: "💡 Vorschlag aus deinen Freigaben" }),
    ).toContainElement(accept);
    // Approving decides the card only: no always-allow, no rule.
    fireEvent.click(approve);
    fireEvent.click(screen.getByRole("button", { name: "Ja, zustimmen" }));
    expect(onDecide).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: "a1" }),
      "approve",
      "",
      null,
      false,
    );
    view.unmount();
  });

  it("keeps Immer erlauben without a suggestion", async () => {
    const { view } = await renderGerman({ ...offered, ruleSuggestion: null });
    expect(screen.getByRole("button", { name: "Immer erlauben" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Übernehmen" })).toBeNull();
    view.unmount();
  });
});

describe("the inbox asks for the agent rule explicitly", () => {
  async function decideWith(
    approval: Approval,
    response: Record<string, unknown> = { resumed: true },
  ) {
    const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
    const { ApprovalsWidget } = await import("@/components/dashboard/widgets/approvals-widget");
    const hooks = await import("@/lib/hooks");
    const mutateAsync = vi.fn().mockResolvedValue(response);
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [{ ...approval, departmentId: "d1", createdAt: new Date().toISOString() }],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [{ departmentId: "d1", seatRole: "dept_approver" }],
      decidesEverywhere: true,
      unrestricted: true,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({
      isPending: false,
      mutateAsync,
    } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(
      <QueryClientProvider client={qc}>
        <ApprovalsWidget config={{}} onConfigChange={vi.fn()} />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByText(approval.title));
    fireEvent.click(await screen.findByRole("button", { name: /always allow/i }));
    fireEvent.click(screen.getByRole("button", { name: /^approve$/i }));
    fireEvent.click(screen.getByRole("button", { name: /yes, approve/i }));
    await vi.waitFor(() => expect(mutateAsync).toHaveBeenCalled());
    view.unmount();
    vi.restoreAllMocks();
    return mutateAsync.mock.calls[0][0] as Record<string, unknown>;
  }

  it("sends asRule only when the server offered the rule", async () => {
    const asRule = await decideWith({
      ...HELD,
      alwaysAllowOffered: true,
      alwaysAllowAsRule: true,
    });
    expect(asRule).toMatchObject({ alwaysAllow: true, asRule: true });

    const web = await decideWith({
      ...HELD,
      id: "a2",
      alwaysAllowOffered: true,
      alwaysAllowAsRule: false,
      scope: "example.com",
    });
    expect(web).toMatchObject({ alwaysAllow: true });
    expect(web).not.toHaveProperty("asRule");
  });

  it("says so when the rule asked for became a personal approval", async () => {
    toastInfo.mockReset();
    // An agent rule answers rulePending true/false; a personal approval none.
    await decideWith(
      { ...HELD, alwaysAllowOffered: true, alwaysAllowAsRule: true },
      { resumed: true, rulePending: null },
    );
    expect(toastInfo).toHaveBeenCalledWith(
      "Saved as a personal approval – this action already has a rule",
    );
  });

  it("says nothing extra when the rule was added", async () => {
    toastInfo.mockReset();
    await decideWith(
      { ...HELD, id: "a3", alwaysAllowOffered: true, alwaysAllowAsRule: true },
      { resumed: true, rulePending: false },
    );
    expect(toastInfo).not.toHaveBeenCalled();
  });
});
