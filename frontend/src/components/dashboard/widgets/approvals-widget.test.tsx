// frontend/src/components/dashboard/widgets/approvals-widget.test.tsx
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { ApprovalsWidget, ApprovalsWidgetBody } from "./approvals-widget";
import * as governance from "@/lib/governance-hooks";
import * as hooks from "@/lib/hooks";

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

describe("ApprovalsWidget", () => {
  it("shows the empty state when nothing is waiting", () => {
    vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [],
      decidesEverywhere: true,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    expect(screen.getByText(/nothing is waiting for you/i)).toBeInTheDocument();
  });

  it("opens the detail dialog for a row on click", async () => {
    const approval = {
      id: "a1",
      title: "Refund a customer",
      agentId: "agent-1",
      agentName: "Agent One",
      departmentId: "dept-1",
      departmentName: "Sales",
      amount: "€50",
      createdAt: new Date().toISOString(),
      toolArguments: {},
      options: [],
      recommendation: null,
      actionType: "tool_send",
      detail: null,
      taskTitle: null,
      toolName: null,
    };
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [approval],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [{ departmentId: "dept-1", seatRole: "dept_approver" }],
      decidesEverywhere: false,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    fireEvent.click(screen.getByText("Refund a customer"));
    await waitFor(() => expect(screen.getByText("Approve")).toBeInTheDocument());
  });

  it("renders a flow's question, which no agent asked, in the list and the dialog", async () => {
    const approval = {
      id: "a-flow",
      title: "Flow 'Deals': Approve 500 EUR",
      agentId: null,
      agentName: "",
      departmentId: "dept-1",
      departmentName: "Finance",
      amount: null,
      createdAt: new Date().toISOString(),
      toolArguments: {},
      options: [],
      recommendation: null,
      actionType: "flow_approval",
      detail: "For ACME",
      taskTitle: "",
      toolName: null,
    };
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [approval],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [{ departmentId: "dept-1", seatRole: "dept_approver" }],
      decidesEverywhere: false,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    fireEvent.click(screen.getByText("Flow 'Deals': Approve 500 EUR"));
    await waitFor(() => expect(screen.getByText("Approve")).toBeInTheDocument());
    expect(screen.getAllByText("Flow").length).toBeGreaterThan(0);
  });

  it("shows the file a held upload sends, and its preview state", async () => {
    const approval = {
      id: "a-up",
      title: "Upload the deck",
      agentId: "agent-1",
      agentName: "Agent One",
      departmentId: "dept-1",
      departmentName: "Sales",
      amount: null,
      createdAt: new Date().toISOString(),
      toolArguments: { itemId: "01ABC", file: "f-1" },
      options: [],
      recommendation: null,
      actionType: "tool_send",
      detail: null,
      taskTitle: null,
      toolName: "files_update_content",
      heldFiles: [
        {
          resolved: true,
          fileId: "f-1",
          reference: "",
          name: "deck.pptx",
          size: 4096,
          mimeType: "application/pdf",
          previews: [],
          previewNote: "Previews are switched off.",
        },
      ],
      heldTarget: "itemId: 01ABC",
    };
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [approval],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [{ departmentId: "dept-1", seatRole: "dept_approver" }],
      decidesEverywhere: false,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    fireEvent.click(screen.getByText("Upload the deck"));
    await waitFor(() => expect(screen.getByText("deck.pptx")).toBeInTheDocument());
    expect(screen.getByText("4.0 KB")).toBeInTheDocument();
    expect(screen.getByText("Target: itemId: 01ABC")).toBeInTheDocument();
    expect(
      screen.getByText("Preview not available — Previews are switched off."),
    ).toBeInTheDocument();
  });

  it("opens a row in place of the list when inline, and goes back", async () => {
    const approval = {
      id: "a1",
      title: "Refund a customer",
      agentId: "agent-1",
      agentName: "Agent One",
      departmentId: "dept-1",
      departmentName: "Sales",
      amount: "€50",
      createdAt: new Date().toISOString(),
      toolArguments: {},
      options: [],
      recommendation: null,
      actionType: "tool_send",
      detail: null,
      taskTitle: null,
      toolName: null,
    };
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [approval],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [{ departmentId: "dept-1", seatRole: "dept_approver" }],
      decidesEverywhere: false,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidgetBody config={{}} onConfigChange={vi.fn()} inline />, { wrapper });
    fireEvent.click(screen.getByText("Refund a customer"));
    await waitFor(() => expect(screen.getByText("Approve")).toBeInTheDocument());
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Back to the list" }));
    expect(screen.queryByText("Approve")).not.toBeInTheDocument();
    expect(screen.getByText("Refund a customer")).toBeInTheDocument();
  });

  it("filters the queue by kind and by department", () => {
    const approval = {
      id: "a1",
      title: "Refund a customer",
      agentId: "agent-1",
      agentName: "Agent One",
      departmentId: "dept-1",
      departmentName: "Sales",
      amount: "€50",
      createdAt: new Date().toISOString(),
      toolArguments: {},
      options: [],
      recommendation: null,
      actionType: "tool_send",
      detail: null,
      taskTitle: null,
      toolName: null,
    };
    const clarification = {
      id: "c1",
      runId: "run-1",
      agentId: "agent-2",
      agentName: "Agent Two",
      departmentId: "dept-2",
      departmentName: "Support",
      question: "Which invoice?",
      mayAnswer: true,
      status: "pending",
      createdAt: new Date().toISOString(),
    };
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [approval],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({
      data: [clarification],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [],
      decidesEverywhere: true,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });

    expect(screen.getByText("Refund a customer")).toBeInTheDocument();
    expect(screen.getByText("Which invoice?")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Questions"));
    expect(screen.queryByText("Refund a customer")).not.toBeInTheDocument();
    expect(screen.getByText("Which invoice?")).toBeInTheDocument();

    fireEvent.click(screen.getByText("All"));
    fireEvent.click(screen.getByRole("button", { name: "Sales" }));
    expect(screen.getByText("Refund a customer")).toBeInTheDocument();
    expect(screen.queryByText("Which invoice?")).not.toBeInTheDocument();
  });

  it("lists an answered clarification under Decided by you", async () => {
    const clarification = {
      id: "c1",
      runId: "run-1",
      agentId: "agent-2",
      agentName: "Agent Two",
      departmentId: "dept-2",
      departmentName: "Support",
      question: "Which invoice?",
      mayAnswer: true,
      status: "pending",
      createdAt: new Date().toISOString(),
    };
    vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({
      data: [clarification],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [{ departmentId: "dept-2", seatRole: "dept_approver" }],
      decidesEverywhere: false,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    const answerMutateAsync = vi.fn().mockResolvedValue({});
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({
      isPending: false,
      mutateAsync: answerMutateAsync,
    } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    fireEvent.click(screen.getByText("Which invoice?"));
    const textarea = await screen.findByLabelText(/your answer/i);
    fireEvent.change(textarea, { target: { value: "Invoice #42" } });
    fireEvent.click(screen.getByRole("button", { name: /answer/i }));

    await waitFor(() => expect(answerMutateAsync).toHaveBeenCalled());
    expect(await screen.findByText("Decided by you")).toBeInTheDocument();
    expect(screen.getByText("Which invoice?")).toBeInTheDocument();
  });

  it("shows the unassigned state instead of an empty queue for a member with no seats", () => {
    vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [],
      decidesEverywhere: false,
      unrestricted: false,
      unassigned: true,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    expect(screen.getByText(/not assigned to a department/i)).toBeInTheDocument();
    expect(screen.queryByText(/nothing is waiting for you/i)).not.toBeInTheDocument();
  });

  it("renders a structured reason sentence from reasonContext instead of the raw detail string", async () => {
    const approval = {
      id: "a1",
      title: "Vera wants to send a quote",
      agentId: "agent-1",
      agentName: "Vera",
      departmentId: "dept-1",
      departmentName: "Sales",
      amount: "€7,400",
      createdAt: new Date().toISOString(),
      toolArguments: {},
      options: [],
      recommendation: null,
      actionType: "tool_send",
      detail: "condition 'order_value >= 5000' matched",
      taskTitle: null,
      toolName: null,
      reasonContext: {
        code: "condition_matched",
        attribute: "order_value",
        operator: ">=",
        threshold: 5000,
        actual: 7400,
      },
    };
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [approval],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [{ departmentId: "dept-1", seatRole: "dept_approver" }],
      decidesEverywhere: false,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    fireEvent.click(screen.getByText("Vera wants to send a quote"));
    expect(await screen.findByText(/Order Value ≥/)).toBeInTheDocument();
    expect(screen.getByText(/this one is/)).toBeInTheDocument();
    expect(screen.queryByText("condition 'order_value >= 5000' matched")).not.toBeInTheDocument();
  });

  it.each([
    [
      {
        code: "guardrail_approval",
        guardrail: { source: "basic", rule_id: null, state: "approval" },
      },
      /basic setting asks for approval/,
    ],
    [
      {
        code: "guardrail_approval",
        guardrail: { source: "row", rule_id: "m-1", state: "approval" },
      },
      /guardrails require approval for this action/,
    ],
    [
      {
        code: "guardrail_strict",
        guardrail: { source: "strict", rule_id: "m-1", state: "approval" },
      },
      /not been checked yet/,
    ],
    [
      {
        code: "guardrail_doubt",
        guardrail: { source: "doubt", rule_id: "m-1", state: "approval" },
      },
      /could not be checked for this call/,
    ],
    [
      { code: "guardrail_never", guardrail: { source: "row", rule_id: "m-1", state: "never" } },
      /never allow this action/,
    ],
  ])("explains a guardrail rule's hold in a sentence (%o)", async (reasonContext, sentence) => {
    const approval = {
      id: "a1",
      title: "Vera wants to send a mail",
      agentId: "agent-1",
      agentName: "Vera",
      departmentId: "dept-1",
      departmentName: "Sales",
      amount: null,
      createdAt: new Date().toISOString(),
      toolArguments: {},
      options: [],
      recommendation: null,
      actionType: "tool_send",
      detail: "'mail_send' on 'mail' needs approval (the agent's guardrails)",
      taskTitle: null,
      toolName: null,
      reasonContext,
    };
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [approval],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [{ departmentId: "dept-1", seatRole: "dept_approver" }],
      decidesEverywhere: false,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    fireEvent.click(screen.getByText("Vera wants to send a mail"));
    expect(await screen.findByText(sentence)).toBeInTheDocument();
    // The internal rule id is never shown.
    expect(screen.queryByText(/m-1/)).not.toBeInTheDocument();
  });

  it("shows the underlying error message when the queue fails to load", () => {
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: undefined,
      error: new Error("network unreachable"),
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [],
      decidesEverywhere: true,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    expect(screen.getByText("network unreachable")).toBeInTheDocument();
  });

  it("draws its own title as the first line", () => {
    vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [],
      decidesEverywhere: true,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);
    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    // The filter pill row also says "Approvals"; the title is the non-button one.
    const titles = screen.getAllByText("Approvals").filter((el) => !el.closest("button"));
    expect(titles).toHaveLength(1);
  });

  it("offers to always allow one web host or web search when the card is scoped", async () => {
    const base = {
      id: "a1",
      title: "Open a web page",
      agentId: "agent-1",
      agentName: "Agent One",
      departmentId: "dept-1",
      departmentName: "Sales",
      amount: null,
      createdAt: new Date().toISOString(),
      toolArguments: {},
      options: [],
      recommendation: null,
      actionType: "tool_send",
      detail: null,
      taskTitle: null,
      toolName: "fetch_url",
      alwaysAllowOffered: true,
      scope: "example.com",
    };
    const mutateAsync = vi.fn().mockResolvedValue({ resumed: true });
    vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: [base], isPending: false } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [{ departmentId: "dept-1", seatRole: "dept_approver" }],
      decidesEverywhere: false,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({
      isPending: false,
      mutateAsync,
    } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    const { unmount } = render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, {
      wrapper,
    });
    fireEvent.click(screen.getByText("Open a web page"));
    const button = await screen.findByRole("button", { name: "Always allow example.com" });
    fireEvent.click(button);
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    fireEvent.click(await screen.findByRole("button", { name: "Yes, approve" }));
    await waitFor(() =>
      expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({ alwaysAllow: true })),
    );
    unmount();

    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [{ ...base, scope: "search:web" }],
      isPending: false,
    } as never);
    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    fireEvent.click(screen.getByText("Open a web page"));
    expect(
      await screen.findByRole("button", { name: "Always allow web search" }),
    ).toBeInTheDocument();
  });
});

describe("ApprovalsWidget decision feedback", () => {
  it("says of what the person approved that its system changed, and nothing was sent", async () => {
    const held = {
      id: "a-held",
      title: "Post the entry",
      agentId: "agent-1",
      agentName: "Agent One",
      departmentId: "dept-1",
      departmentName: "Sales",
      amount: null,
      createdAt: new Date().toISOString(),
      toolArguments: {},
      options: [],
      recommendation: null,
      actionType: "note",
      detail: null,
    };
    vi.spyOn(governance, "useMay").mockReturnValue(() => true);
    vi.spyOn(hooks, "useApprovals").mockImplementation(
      (status) =>
        ({
          data: [status === "approved" ? { ...held, status, systemChanged: true } : held],
          isPending: false,
        }) as never,
    );
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [],
      decidesEverywhere: true,
      unrestricted: true,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({
      isPending: false,
      mutateAsync: vi.fn().mockResolvedValue({ resumed: true }),
    } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);
    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    fireEvent.click(screen.getByText("Post the entry"));
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    expect(await screen.findByText(/renamed or removed since. Nothing was sent/)).toBeVisible();
  });

  it("draws a check on the decided row and buzzes, once the decision is recorded", async () => {
    const vibrate = vi.fn(() => true);
    vi.stubGlobal("navigator", { ...navigator, vibrate });
    const approval = {
      id: "a-check",
      title: "Pay the invoice",
      agentId: "agent-1",
      agentName: "Agent One",
      departmentId: "dept-1",
      departmentName: "Sales",
      amount: null,
      createdAt: new Date().toISOString(),
      toolArguments: {},
      options: [],
      recommendation: null,
      actionType: "note",
      detail: null,
      taskTitle: null,
      toolName: null,
    };
    const newer = {
      ...approval,
      id: "a-new",
      title: "Newer item",
      createdAt: new Date(Date.now() + 60000).toISOString(),
    };
    const mutateAsync = vi.fn().mockResolvedValue({ resumed: true });
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [newer, approval],
      isPending: false,
    } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
    vi.spyOn(hooks, "useStanding").mockReturnValue({
      seats: [],
      decidesEverywhere: true,
      unrestricted: false,
      unassigned: false,
      pending: false,
    } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({
      isPending: false,
      mutateAsync,
    } as never);
    vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);

    render(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />, { wrapper });
    fireEvent.click(screen.getByText("Pay the invoice"));
    const approve = await screen.findByRole("button", { name: /^approve$/i });
    expect(screen.queryByTestId("decision-mark")).not.toBeInTheDocument();
    fireEvent.click(approve);
    // The mutation went out at once; the check shows on the row afterwards.
    expect(mutateAsync).toHaveBeenCalledTimes(1);
    expect(await screen.findByTestId("decision-mark")).toBeInTheDocument();
    expect(vibrate).toHaveBeenCalledWith([12, 40, 12]);
    // The check sits on the decided row, in its original second place.
    const row = screen.getByTestId("decision-mark").closest("button")!;
    expect(row).toHaveTextContent("Pay the invoice");
    expect(row.previousElementSibling).toHaveTextContent("Newer item");
    vi.unstubAllGlobals();
  });
});
