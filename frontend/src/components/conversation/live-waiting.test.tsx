// frontend/src/components/conversation/live-waiting.test.tsx
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import * as governance from "@/lib/governance-hooks";
import * as hooks from "@/lib/hooks";
import type { Approval, Clarification } from "@/lib/hooks";

vi.mock("@/components/my-work-sheet", () => ({
  MyWorkSheet: ({ open, selectedId }: { open: boolean; selectedId?: string }) =>
    open ? <div data-testid="my-work-sheet">{selectedId ?? "list"}</div> : null,
}));

import { LiveWaiting } from "./live-waiting";
import { waitingItems } from "./live-waiting-items";

function approval(over: Partial<Approval>): Approval {
  return {
    id: "a1",
    agentId: "agent-1",
    title: "Send the offer",
    detail: "",
    amount: null,
    time: "",
    status: "pending",
    actionType: "tool_send",
    runId: "run-sched",
    createdAt: "2026-12-21T09:00:00Z",
    ...over,
  };
}

function question(over: Partial<Clarification>): Clarification {
  return {
    id: "q1",
    runId: "run-sched",
    agentId: "agent-1",
    agentName: "Agent One",
    departmentId: "d1",
    departmentName: "Sales",
    question: "Which customer?",
    status: "open",
    createdAt: "2026-12-21T08:00:00Z",
    ...over,
  };
}

const NONE = new Set<string>();

describe("waitingItems", () => {
  it("keeps only this agent's items, oldest first", () => {
    const items = waitingItems(
      "agent-1",
      [approval({}), approval({ id: "a2", agentId: "agent-2" })],
      [question({}), question({ id: "q2", agentId: "agent-2" })],
      NONE,
    );
    expect(items.map((i) => [i.kind, i.id])).toEqual([
      ["question", "q1"],
      ["approval", "a1"],
    ]);
  });

  it("shows every kind of approval of a run that is no chat turn", () => {
    const items = waitingItems(
      "agent-1",
      [
        approval({ id: "send", actionType: "tool_send" }),
        approval({ id: "decide", actionType: "decision" }),
        approval({ id: "budget", actionType: "budget" }),
      ],
      [],
      NONE,
    );
    expect(items.map((i) => i.id).sort()).toEqual(["budget", "decide", "send"]);
  });

  it("leaves out what a chat turn answers with its own cards", () => {
    const chat = new Set(["run-chat"]);
    const items = waitingItems(
      "agent-1",
      [
        approval({ id: "send", actionType: "tool_send", runId: "run-chat" }),
        approval({ id: "decide", actionType: "decision", runId: "run-chat" }),
        approval({ id: "other", actionType: "budget", runId: "run-chat" }),
      ],
      [question({ runId: "run-chat" })],
      chat,
    );
    expect(items.map((i) => i.id)).toEqual(["other"]);
  });

  it("never shows the Copilot's direct access or a decided approval", () => {
    const items = waitingItems(
      "agent-1",
      [
        approval({ id: "da", directAccess: {} as never }),
        approval({ id: "done", status: "approved" }),
      ],
      [],
      NONE,
    );
    expect(items).toEqual([]);
  });
});

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

describe("LiveWaiting", () => {
  afterEach(() => vi.restoreAllMocks());

  function mock(approvals: Approval[], clarifications: Clarification[]) {
    vi.spyOn(governance, "useMay").mockReturnValue(() => true);
    vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: approvals } as never);
    vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: clarifications } as never);
  }

  it("renders nothing while the agent waits on nobody", () => {
    mock([], []);
    render(<LiveWaiting agentId="agent-1" chatRunIds={NONE} />, { wrapper });
    expect(screen.queryByTestId("live-waiting")).toBeNull();
  });

  it("opens My work on the item that was clicked", () => {
    mock([approval({})], [question({})]);
    render(<LiveWaiting agentId="agent-1" chatRunIds={NONE} />, { wrapper });
    expect(screen.getByTestId("live-waiting")).toHaveTextContent("Send the offer");
    expect(screen.getByTestId("live-waiting")).toHaveTextContent("Which customer?");
    fireEvent.click(screen.getByRole("button", { name: /review/i }));
    expect(screen.getByTestId("my-work-sheet")).toHaveTextContent("a1");
  });

  it("links the rest to My work past three rows", () => {
    mock(
      ["a1", "a2", "a3", "a4", "a5"].map((id) => approval({ id })),
      [],
    );
    render(<LiveWaiting agentId="agent-1" chatRunIds={NONE} />, { wrapper });
    expect(screen.getAllByRole("button", { name: /review/i })).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: /2 more in my work/i }));
    expect(screen.getByTestId("my-work-sheet")).toHaveTextContent("list");
  });
});
