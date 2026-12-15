// The Copilot's solution card rides on the answer that proposed it, as a core
// part (`solution`), like the builder card; it wins over a template suggestion.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

const conv = vi.hoisted(() => ({ current: {} as Record<string, unknown> }));

vi.mock("@/lib/hooks", async (orig) => ({
  ...(await orig<typeof import("@/lib/hooks")>()),
  useDecideApproval: () => ({ mutate: vi.fn(), isPending: false }),
  useApprovals: () => ({ data: [] }),
  useAuth: () => ({ data: { memberId: "me" } }),
  useBudgetStatus: () => ({ data: undefined }),
}));
vi.mock("@/components/conversation/use-conversation", () => ({
  useConversation: () => ({ ...conv.current, isLoading: false, addPendingRun: vi.fn() }),
}));
vi.mock("@/lib/chat-commands", async (orig) => ({
  ...(await orig<typeof import("@/lib/chat-commands")>()),
  useChatModes: () => ({ data: [] }),
}));
vi.mock("@/lib/governance-hooks", () => ({
  useCallerCapabilities: () => null,
  useCan: () => () => true,
  useMay: () => () => true,
}));
vi.mock("@/components/conversation/solution-card", () => ({
  SolutionCard: ({ proposalId, readOnly }: { proposalId: string; readOnly?: boolean }) => (
    <div data-testid="solution-card">{`${proposalId}${readOnly ? " read-only" : ""}`}</div>
  ),
}));
vi.mock("@/components/conversation/template-suggestion-card", () => ({
  TemplateSuggestionCard: () => <div data-testid="template-card" />,
}));

import { Conversation } from "@/components/conversation";
import type { ChatMessageDTO } from "@/lib/hooks-chat";

function message(over: Partial<ChatMessageDTO>): ChatMessageDTO {
  return {
    id: "m",
    sessionId: "s1",
    role: "assistant",
    content: "",
    runId: null,
    renderedComponents: [],
    createdAt: "2026-12-15T10:00:00Z",
    attachments: [],
    mode: null,
    contextRefs: [],
    authorMemberId: null,
    authorName: null,
    replyToId: null,
    ...over,
  };
}

function mount(parts: ChatMessageDTO["parts"]) {
  const u1 = message({ id: "u1", role: "user", content: "Angebote", authorMemberId: "me" });
  const a1 = message({ id: "a1", content: "Mein Vorschlag:", replyToId: "u1", parts });
  conv.current = {
    session: {
      id: "s1",
      agentId: "a",
      modelOverrideId: null,
      kind: "chat",
      activeRuns: [],
      readOnly: false,
      pendingQuestion: null,
      taskId: "task-1",
    },
    messages: [u1, a1],
    turns: [
      { kind: "user", key: "u1", message: u1 },
      { kind: "assistant", key: "a1", replyToId: "u1", variants: [a1], liveRunId: null },
    ],
    liveRunIds: [],
  };
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <Conversation agentId="a" sessionId="s1" onSessionChange={vi.fn()} variant="full" />
    </QueryClientProvider>,
  );
}

describe("a solution part", () => {
  it("shows its card on the answer that proposed it", () => {
    mount([{ type: "solution", proposalId: "sol1" }]);
    const answer = screen.getByRole("article", { name: "Answer" });
    expect(within(answer).getByTestId("solution-card")).toHaveTextContent("sol1");
  });

  it("wins over a template suggestion on the same answer", () => {
    const suggestion = {
      type: "template_suggestion",
      candidates: [{ kind: "catalog", id: "c1", label: "Angebote" }],
    };
    const view = mount([suggestion]);
    expect(screen.getByTestId("template-card")).toBeInTheDocument();
    view.unmount();
    mount([{ type: "solution", proposalId: "sol1" }, suggestion]);
    expect(screen.getByTestId("solution-card")).toBeInTheDocument();
    expect(screen.queryByTestId("template-card")).toBeNull();
  });

  it("renders nothing without a proposal id", () => {
    mount([{ type: "solution" }]);
    expect(screen.queryByTestId("solution-card")).toBeNull();
  });
});
