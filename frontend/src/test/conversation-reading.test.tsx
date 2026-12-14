// The chat reads calmly (agent-control spec §6): an answer renders at the
// chat's reading scale with its tables in a scrolling card, and the
// harness's note on how a run ended never shows in it.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/conversation-api", async (orig) => ({
  ...(await orig<typeof import("@/lib/conversation-api")>()),
  useTurnRun: () => ({ data: undefined }),
  useMessageFeedback: () => ({ mutate: vi.fn() }),
}));

import { ChatMarkdown } from "@/components/chat-markdown";
import { AssistantTurn } from "@/components/conversation/assistant-turn";
import type { ChatMessageDTO } from "@/lib/hooks-chat";

const answer: ChatMessageDTO = {
  id: "a1",
  sessionId: "s",
  role: "assistant",
  content:
    "**Entscheidungen angefordert:** keine.\n\n| Bereich | Befund |\n|---|---|\n| Status | Agent bereit |\n\n" +
    "[Note: this run ended with 1 todo item(s) still open after 3 continuation attempt(s):\n" +
    "- [pending] BLOCKIERT: Auswertung des Dry-Run-Berichts]",
  runId: null,
  renderedComponents: [],
  createdAt: "2026-12-11T09:00:00Z",
  attachments: [],
  mode: null,
  contextRefs: [],
  authorMemberId: null,
  authorName: null,
  replyToId: "u1",
};

function renderTurn(message: ChatMessageDTO) {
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

describe("a chat answer", () => {
  it("never shows the harness's internal note", () => {
    renderTurn(answer);
    expect(screen.getByText(/Entscheidungen angefordert/)).toBeInTheDocument();
    expect(screen.queryByText(/todo item/)).not.toBeInTheDocument();
    expect(screen.queryByText(/continuation attempt/)).not.toBeInTheDocument();
    expect(screen.queryByText(/BLOCKIERT/)).not.toBeInTheDocument();
  });

  it("renders at the reading scale with its table in a scrolling card", () => {
    const { container } = renderTurn(answer);
    const root = container.querySelector(".chat-prose");
    expect(root).not.toBeNull();
    // Not the dense app scale.
    expect(root!.className).not.toMatch(/\btext-sm\b/);
    const table = screen.getByRole("table");
    expect(table.parentElement).toHaveClass("chat-table");
    expect(screen.getByRole("cell", { name: "Status" })).toBeInTheDocument();
  });
});

describe("ChatMarkdown outside the chat", () => {
  it("keeps the dense scale unless asked to read", () => {
    const { container } = render(
      <QueryClientProvider client={new QueryClient()}>
        <ChatMarkdown text={"| a | b |\n|---|---|\n| 1 | 2 |"} />
      </QueryClientProvider>,
    );
    expect(container.querySelector(".chat-prose")).toBeNull();
    expect(container.firstElementChild!.className).toMatch(/\btext-sm\b/);
    expect(screen.getByRole("table").parentElement).toHaveClass("chat-table");
  });
});
