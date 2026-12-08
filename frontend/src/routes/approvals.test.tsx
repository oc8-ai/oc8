import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as hooks from "@/lib/hooks";

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    createFileRoute: () => (opts: unknown) => opts,
  };
});

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

const PENDING_ID = "6f1c2a52-8a4e-4c55-9d6e-2f0b1a7c3e11";

const approval = {
  id: PENDING_ID,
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

function mockQueue({ pending = false }: { pending?: boolean } = {}) {
  vi.spyOn(hooks, "useApprovals").mockReturnValue({
    data: pending ? undefined : [approval],
    isPending: pending,
  } as never);
  vi.spyOn(hooks, "useClarifications").mockReturnValue({
    data: pending ? undefined : [],
    isPending: pending,
  } as never);
}

beforeEach(() => {
  vi.spyOn(hooks, "useStanding").mockReturnValue({
    seats: [{ departmentId: "dept-1", seatRole: "dept_approver" }],
    decidesEverywhere: false,
    unrestricted: false,
    unassigned: false,
    pending: false,
  } as never);
  vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
  vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);
});

afterEach(() => vi.restoreAllMocks());

const HANDLED = /this approval has already been handled/i;

describe("/approvals", () => {
  it("opens the linked approval in place of the list", async () => {
    mockQueue();
    const { ApprovalsPage } = await import("./approvals");
    render(<ApprovalsPage approval={PENDING_ID} />, { wrapper });
    expect(screen.getByText("Approve")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /back to the list/i })).toBeInTheDocument();
    expect(screen.queryByText(HANDLED)).not.toBeInTheDocument();
  });

  it("shows the list and says so when the linked approval is already handled", async () => {
    mockQueue();
    const { ApprovalsPage } = await import("./approvals");
    render(<ApprovalsPage approval="0a0a0a0a-0000-4000-8000-000000000000" />, { wrapper });
    expect(screen.getByText(HANDLED)).toBeInTheDocument();
    expect(screen.getByText("Refund a customer")).toBeInTheDocument();
  });

  it("says the question was handled when a linked question is already gone", async () => {
    mockQueue();
    const { ApprovalsPage } = await import("./approvals");
    render(<ApprovalsPage approval="0a0a0a0a-0000-4000-8000-000000000000" isQuestion />, {
      wrapper,
    });
    expect(screen.getByText(/this question has already been handled/i)).toBeInTheDocument();
    expect(screen.queryByText(HANDLED)).not.toBeInTheDocument();
  });

  it("says nothing about the linked approval while the queue is loading", async () => {
    mockQueue({ pending: true });
    const { ApprovalsPage } = await import("./approvals");
    render(<ApprovalsPage approval="0a0a0a0a-0000-4000-8000-000000000000" />, { wrapper });
    expect(screen.queryByText(HANDLED)).not.toBeInTheDocument();
  });

  it("shows the list without a linked approval", async () => {
    mockQueue();
    const { ApprovalsPage } = await import("./approvals");
    render(<ApprovalsPage />, { wrapper });
    expect(screen.getByText("Refund a customer")).toBeInTheDocument();
    expect(screen.queryByText("Approve")).not.toBeInTheDocument();
    expect(screen.queryByText(HANDLED)).not.toBeInTheDocument();
  });

  it("keeps a string approval search param and drops anything else", async () => {
    const { Route } = await import("./approvals");
    const validate = (
      Route as unknown as { validateSearch: (s: Record<string, unknown>) => unknown }
    ).validateSearch;
    expect(validate({ approval: PENDING_ID })).toEqual({ approval: PENDING_ID });
    expect(validate({ approval: 42 })).toEqual({});
    expect(validate({ approval: "../../members/x" })).toEqual({});
    expect(validate({ approval: ["a"] })).toEqual({});
    expect(validate({})).toEqual({});
  });

  it("keeps a question search param the same way", async () => {
    const { Route } = await import("./approvals");
    const validate = (
      Route as unknown as { validateSearch: (s: Record<string, unknown>) => unknown }
    ).validateSearch;
    expect(validate({ question: PENDING_ID })).toEqual({ question: PENDING_ID });
    expect(validate({ question: "../../members/x" })).toEqual({});
    expect(validate({ question: 42 })).toEqual({});
  });
});
