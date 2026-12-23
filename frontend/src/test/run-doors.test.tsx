// The agent page's run view offers what the server says its reader may do:
// answer the run's question, and stop it through the route that takes the stop.
// The fake server refuses everything else, as the real one does.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const server = vi.hoisted(() => ({
  run: {} as Record<string, unknown>,
  posts: [] as Array<{ url: string; body: unknown }>,
}));
vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: {
      get: async (url: string) => (url === "/runs/r1" ? { ...server.run } : []),
      post: async (url: string, body?: unknown) => {
        server.posts.push({ url, body });
        if (url === "/runs/r1/answer" && server.run.mayAnswer) {
          server.run = { ...server.run, state: "running", question: null };
          return server.run;
        }
        if (url === `/runs/r1/${server.run.stopVia}`) {
          server.run = { ...server.run, state: "interrupted", stopVia: null };
          return { state: "interrupted", stopping: false };
        }
        throw new actual.ApiError(404, "run not found");
      },
    },
  };
});
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));
vi.mock("sonner", () => ({ toast }));

import { LanguageProvider } from "@/lib/i18n";
import { applyEvent } from "@/lib/live/apply-event";
import { LiveLog } from "@/routes/agents.$id";

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <LanguageProvider>
      <QueryClientProvider client={qc}>
        <LiveLog agentId="a" runId="r1" onOpenVersions={() => {}} />
      </QueryClientProvider>
    </LanguageProvider>,
  );
  return qc;
}

beforeEach(() => {
  window.localStorage.setItem("oc8-lang", "de");
  toast.error.mockReset();
  server.posts = [];
  server.run = {
    id: "r1",
    agentId: "a",
    state: "waiting_for_input",
    question: "Welche Rechnung?",
    steps: 1,
    toolCalls: [],
    updatedAt: new Date().toISOString(),
    mayAnswer: true,
    stopVia: "cancel",
  };
});
afterEach(() => window.localStorage.removeItem("oc8-lang"));

describe("the answer box on the agent page", () => {
  it("answers for a reader who may", async () => {
    show();
    fireEvent.change(await screen.findByRole("textbox"), { target: { value: "Die von Mai" } });
    fireEvent.click(screen.getByRole("button", { name: "Antwort senden" }));
    await waitFor(() => expect(screen.queryByRole("textbox")).toBeNull());
    expect(server.posts).toEqual([{ url: "/runs/r1/answer", body: { answer: "Die von Mai" } }]);
  });

  it("is not there for a reader who may not, who reads the question and where to look", async () => {
    server.run.mayAnswer = false;
    show();
    expect(await screen.findByText("Welche Rechnung?")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Du kannst diese Frage hier nicht beantworten. Fragen, die du beantworten darfst, stehen in „Meine Arbeit“.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Antwort senden" })).toBeNull();
  });

  it("comes up when the run asks while the page is open", async () => {
    server.run.state = "running";
    server.run.question = null;
    const qc = show();
    await screen.findByRole("button", { name: "Stoppen" });
    expect(screen.queryByRole("textbox")).toBeNull();
    applyEvent(qc, {
      type: "run.status",
      data: { run_id: "r1", agent_id: "a", state: "waiting_for_input", phase: null },
    } as never);
    expect(await screen.findByRole("textbox")).toBeInTheDocument();
  });
});

describe("the Stop on the agent page", () => {
  it.each(["cancel", "stop"])("goes through the door the server names (%s)", async (door) => {
    server.run.stopVia = door;
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Stoppen" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Stoppen" })).toBeNull());
    expect(server.posts.map((p) => p.url)).toEqual([`/runs/r1/${door}`]);
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("is not there for a reader who may not stop the run", async () => {
    server.run.stopVia = null;
    show();
    expect(await screen.findByText("Welche Rechnung?")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stoppen" })).toBeNull();
  });

  it("offers no force to a reader who may not stop it", async () => {
    server.run.stopVia = null;
    server.run.stopRequestedAt = new Date(Date.now() - 20_000).toISOString();
    show();
    expect(await screen.findByText("Wird gestoppt …")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stopp erzwingen" })).toBeNull();
  });
});
