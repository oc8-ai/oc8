// "Use as test case": offered after the viewer's own thumbs-down, only to
// someone who may manage the agent; nothing is saved until the form is sent.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/record-links", async (orig) => ({
  ...(await orig<typeof import("@/lib/record-links")>()),
  useVerifiedLinks: () => ({ data: undefined }),
}));
vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));

const state = vi.hoisted(() => ({
  manage: true,
  ownerSeat: false,
  hidden: false,
  post: vi.fn(),
}));
vi.mock("@/lib/api", () => ({
  api: {
    get: vi.fn(async () => ({})),
    post: (url: string, body?: unknown) => state.post(url, body),
  },
  retryUnlessRefused: () => false,
}));
vi.mock("@/lib/conversation-api", async (orig) => ({
  ...(await orig<typeof import("@/lib/conversation-api")>()),
  useMessageFeedback: () => ({ mutate: vi.fn() }),
  useTurnRun: () => ({
    data: { id: "r1", agentId: "ag-1", state: "done", steps: 0, toolCalls: [] },
  }),
}));
vi.mock("@/lib/hooks-chat", async (orig) => ({
  ...(await orig<typeof import("@/lib/hooks-chat")>()),
  useChatMessages: () => ({
    data: [{ id: "u1", role: "user", content: "I want my money back" }],
  }),
}));
vi.mock("@/lib/hooks-agent-detail", async (orig) => ({
  ...(await orig<typeof import("@/lib/hooks-agent-detail")>()),
  useAgent: () => ({ data: { id: "ag-1", departmentId: "d1", contentHidden: state.hidden } }),
}));
vi.mock("@/lib/governance-hooks", async (orig) => ({
  ...(await orig<typeof import("@/lib/governance-hooks")>()),
  useMayManageAgent: () => () => state.manage,
  useGovernance: () => ({
    data: {
      seats: state.ownerSeat
        ? [{ departmentId: "d1", agentManage: false, ownerPermissions: ["run:start"] }]
        : [{ departmentId: "d1", agentManage: false }],
    },
  }),
}));

import { AssistantTurn } from "@/components/conversation/assistant-turn";

const message = {
  id: "a1",
  sessionId: "s",
  role: "assistant" as const,
  content: "No refunds.",
  runId: "r1",
  renderedComponents: [],
  createdAt: "",
  attachments: [],
  mode: null,
  contextRefs: [],
  authorMemberId: null,
  authorName: null,
  replyToId: "u1",
};

function renderTurn() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <AssistantTurn
        sessionId="s"
        turn={{
          kind: "assistant",
          key: "a",
          replyToId: "u1",
          variants: [message],
          liveRunId: null,
        }}
      />
    </QueryClientProvider>,
  );
}

describe("Use as test case", () => {
  beforeEach(() => {
    state.manage = true;
    state.ownerSeat = false;
    state.hidden = false;
    state.post.mockReset();
  });

  it("is not offered before the viewer rates the answer down", async () => {
    renderTurn();
    expect(screen.queryByRole("button", { name: "Use as test case" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Good answer" }));
    expect(screen.queryByRole("button", { name: "Use as test case" })).toBeNull();
  });

  it("is offered after a thumbs-down to someone who may manage the agent", async () => {
    renderTurn();
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    expect(await screen.findByRole("button", { name: "Use as test case" })).toBeTruthy();
  });

  it("is not offered to someone who may not manage the agent", async () => {
    state.manage = false;
    renderTurn();
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByRole("button", { name: "Use as test case" })).toBeNull();
  });

  it("is offered to the owner of a personal agent without agent:manage", async () => {
    state.manage = false;
    state.ownerSeat = true;
    renderTurn();
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    expect(await screen.findByRole("button", { name: "Use as test case" })).toBeTruthy();
  });

  it("is not offered for a personal agent whose content is hidden from the viewer", async () => {
    state.manage = false;
    state.ownerSeat = true;
    state.hidden = true;
    renderTurn();
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByRole("button", { name: "Use as test case" })).toBeNull();
  });

  it("opens the form with the question prefilled and saves nothing until confirmed", async () => {
    state.post.mockResolvedValue({ id: "c1" });
    renderTurn();
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    fireEvent.click(await screen.findByRole("button", { name: "Use as test case" }));
    const input = (await screen.findByLabelText("Message to the agent")) as HTMLTextAreaElement;
    expect(input.value).toBe("I want my money back");
    expect(state.post).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Refund" } });
    fireEvent.change(screen.getByLabelText("What a good answer does"), {
      target: { value: "Offers a refund" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save test case" }));
    await waitFor(() =>
      expect(state.post).toHaveBeenCalledWith("/agents/ag-1/tests", {
        title: "Refund",
        input: "I want my money back",
        expectation: "Offers a refund",
        source: "feedback",
        sourceMessageId: "a1",
      }),
    );
  });
  it("opens the form outside the turn, so the turn's animation cannot clip it", async () => {
    const { container } = renderTurn();
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    fireEvent.click(await screen.findByRole("button", { name: "Use as test case" }));
    const dialog = await screen.findByRole("dialog", { name: "New test case" });
    expect(container.contains(dialog)).toBe(false);
    expect(document.body.contains(dialog)).toBe(true);
  });
});

describe("The row of buttons under an answer", () => {
  it("is there while the answer is written, unseen and at its final height, and shown after", () => {
    const { rerender } = render(
      <QueryClientProvider client={new QueryClient()}>
        <AssistantTurn
          sessionId="s"
          turn={{ kind: "assistant", key: "a", replyToId: "u1", variants: [], liveRunId: "r2" }}
          run={{ id: "r2", agentId: "ag-1", state: "running", steps: 0, toolCalls: [] } as never}
        />
      </QueryClientProvider>,
    );
    const live = screen.getByTestId("turn-actions");
    expect(live).toHaveAttribute("aria-hidden", "true");
    expect(live.className).toMatch(/\bopacity-0\b/);
    expect(live.className).toMatch(/\bmin-h-9\b/);
    expect(live.className).toMatch(/\bflex-wrap\b/);
    expect(screen.queryByRole("button", { name: "Copy answer" })).toBeNull();
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <AssistantTurn
          sessionId="s"
          turn={{
            kind: "assistant",
            key: "a",
            replyToId: "u1",
            variants: [message],
            liveRunId: null,
          }}
        />
      </QueryClientProvider>,
    );
    const done = screen.getByTestId("turn-actions");
    expect(done).not.toHaveAttribute("aria-hidden");
    expect(done.className).toMatch(/\bopacity-100\b/);
    expect(done.className).toMatch(/motion-reduce:transition-none/);
    expect(screen.getByRole("button", { name: "Copy answer" })).toBeInTheDocument();
  });

  const runOf = (state: string) =>
    ({ id: "r2", agentId: "ag-1", state, steps: 0, toolCalls: [] }) as never;
  function turnAt(state: string, answered: boolean) {
    return (
      <QueryClientProvider client={new QueryClient()}>
        <AssistantTurn
          sessionId="s"
          turn={{
            kind: "assistant",
            key: "a",
            replyToId: "u1",
            variants: answered ? [message] : [],
            liveRunId: answered ? null : "r2",
          }}
          run={answered ? undefined : runOf(state)}
        />
      </QueryClientProvider>
    );
  }

  it("is visible only once its buttons are there: the run ends before the answer arrives", () => {
    const { rerender } = render(turnAt("running", false));
    expect(screen.getByTestId("turn-actions").className).toMatch(/\bopacity-0\b/);
    // The run succeeded, the message list has not been refetched yet: the
    // room stays, still unseen and empty.
    rerender(turnAt("done", false));
    const waiting = screen.getByTestId("turn-actions");
    expect(waiting.className).toMatch(/\bopacity-0\b/);
    expect(waiting).toHaveAttribute("aria-hidden", "true");
    expect(waiting).toBeEmptyDOMElement();
    // The answer lands: the row comes with its buttons.
    rerender(turnAt("done", true));
    const row = screen.getByTestId("turn-actions");
    expect(row.className).toMatch(/\bopacity-100\b/);
    expect(row).toContainElement(screen.getByRole("button", { name: "Copy answer" }));
  });

  it("gives its height back when the run ends without an answer", () => {
    const { rerender } = render(turnAt("running", false));
    expect(screen.getByTestId("turn-actions")).toBeInTheDocument();
    rerender(turnAt("failed", false));
    expect(screen.queryByTestId("turn-actions")).toBeNull();
    rerender(turnAt("interrupted", false));
    expect(screen.queryByTestId("turn-actions")).toBeNull();
  });
});
