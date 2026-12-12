// frontend/src/test/live-tab-follows-new-runs.test.tsx
// A run a webhook or a schedule starts while the Live tab is open shows up
// there without a reload: the realtime events that tell the status bar the
// agent runs also refetch the agent's live timeline.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { LiveRunDTO, LiveTimelineDTO } from "@/lib/conversation-api";
import type { RealtimeEvent } from "@/lib/live/types";

const server = vi.hoisted(() => ({ runs: [] as unknown[], gets: [] as string[] }));
const api = vi.hoisted(() => ({
  get: vi.fn(async (path: string) => {
    server.gets.push(path);
    return {
      sessionId: "live-1",
      mayViewAllRuns: false,
      nextBefore: null,
      items: server.runs.map((run) => ({
        kind: "run",
        at: (run as LiveRunDTO).createdAt,
        message: null,
        run,
      })),
    } satisfies LiveTimelineDTO as unknown;
  }),
}));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  api,
}));

const { useLiveTimeline } = await import("@/lib/conversation-api");
const { applyEvent, LIVE_REFETCH_WINDOW_MS } = await import("@/lib/live/apply-event");

function run(id: string, state = "running"): LiveRunDTO {
  return {
    id,
    state,
    source: "webhook",
    createdAt: "2026-12-11T10:00:00Z",
    trigger: { kind: "webhook", label: null },
    output: null,
    steps: 0,
    toolCalls: [],
    stepTimings: [],
    startedBy: null,
    redacted: false,
    renderedComponents: [],
  };
}

function event(type: string, data: Record<string, unknown>): RealtimeEvent {
  return { id: `e-${type}`, type, data } as unknown as RealtimeEvent;
}

function setup() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  );
  const hook = renderHook(() => useLiveTimeline("agent-1", false), { wrapper });
  const ids = () =>
    (hook.result.current.data?.items ?? []).flatMap((i) => (i.run ? [i.run.id] : []));
  return { qc, hook, ids };
}

beforeEach(() => {
  server.runs = [run("old", "done")];
  server.gets = [];
});

describe("Live tab follows runs that start while it is open", () => {
  it("shows a run that a webhook started after the tab loaded, on agent.status", async () => {
    const { qc, ids } = setup();
    await waitFor(() => expect(ids()).toEqual(["old"]));
    server.runs = [run("old", "done"), run("new")];
    applyEvent(qc, event("agent.status", { agent_id: "agent-1", status: "running" }));
    await waitFor(() => expect(ids()).toEqual(["old", "new"]), { timeout: 4000 });
  });

  it("shows a run that started while the agent already ran, on its first run.status", async () => {
    const { qc, ids } = setup();
    await waitFor(() => expect(ids()).toEqual(["old"]));
    server.runs = [run("old", "done"), run("new", "queued")];
    applyEvent(
      qc,
      event("run.status", { run_id: "new", agent_id: "agent-1", state: "queued", phase: null }),
    );
    await waitFor(() => expect(ids()).toEqual(["old", "new"]), { timeout: 4000 });
  });

  it("does not refetch on each step of a run it already shows", async () => {
    server.runs = [run("old", "done"), run("cur")];
    const { qc, ids } = setup();
    await waitFor(() => expect(ids()).toEqual(["old", "cur"]));
    const before = server.gets.length;
    applyEvent(
      qc,
      event("run.status", { run_id: "cur", agent_id: "agent-1", state: "running", phase: null }),
    );
    await new Promise((r) => setTimeout(r, LIVE_REFETCH_WINDOW_MS + 200));
    expect(server.gets.length).toBe(before);
  });

  it("leaves another agent's timeline alone", async () => {
    const { qc, ids } = setup();
    await waitFor(() => expect(ids()).toEqual(["old"]));
    const before = server.gets.length;
    applyEvent(qc, event("agent.status", { agent_id: "agent-2", status: "running" }));
    applyEvent(
      qc,
      event("run.status", { run_id: "x", agent_id: "agent-2", state: "queued", phase: null }),
    );
    await new Promise((r) => setTimeout(r, LIVE_REFETCH_WINDOW_MS + 200));
    expect(server.gets.length).toBe(before);
  });
});

describe("Live timeline refetches are throttled per agent", () => {
  const hidden = (i: number, agentId = "agent-1") =>
    event("run.status", { run_id: `hidden-${i}`, agent_id: agentId, state: "running" });

  function liveClient() {
    const qc = new QueryClient();
    qc.setQueryData(["chat", "live", "agent-1", false], { pages: [{ items: [] }], pageParams: [] });
    const spy = vi.spyOn(qc, "invalidateQueries");
    const liveCalls = () =>
      spy.mock.calls.filter(([f]) =>
        JSON.stringify(f?.queryKey ?? []).startsWith('["chat","live"'),
      );
    return { qc, liveCalls };
  }

  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("refetches once for a burst of status events of runs this reader never sees", () => {
    const { qc, liveCalls } = liveClient();
    for (let i = 0; i < 10; i++) applyEvent(qc, hidden(i));
    expect(liveCalls()).toHaveLength(0);
    vi.advanceTimersByTime(LIVE_REFETCH_WINDOW_MS);
    expect(liveCalls()).toHaveLength(1);
  });

  it("collapses a webhook start's agent.status and run.status into one refetch", () => {
    const { qc, liveCalls } = liveClient();
    applyEvent(qc, event("agent.status", { agent_id: "agent-1", status: "running" }));
    applyEvent(qc, hidden(1));
    vi.advanceTimersByTime(LIVE_REFETCH_WINDOW_MS);
    expect(liveCalls()).toHaveLength(1);
  });

  it("looks again in the next window for a run still unseen, and per agent", () => {
    const { qc, liveCalls } = liveClient();
    applyEvent(qc, hidden(1));
    applyEvent(qc, hidden(1, "agent-2"));
    vi.advanceTimersByTime(LIVE_REFETCH_WINDOW_MS);
    expect(liveCalls()).toHaveLength(2);
    applyEvent(qc, hidden(1));
    vi.advanceTimersByTime(LIVE_REFETCH_WINDOW_MS);
    expect(liveCalls()).toHaveLength(3);
  });

  it("throttles per client: a second client's event is not swallowed by the first's window", () => {
    // E.g. a logout and login within the window: the new client must still refetch.
    const first = liveClient();
    const second = liveClient();
    applyEvent(first.qc, hidden(1));
    applyEvent(second.qc, hidden(2));
    vi.advanceTimersByTime(LIVE_REFETCH_WINDOW_MS);
    expect(first.liveCalls()).toHaveLength(1);
    expect(second.liveCalls()).toHaveLength(1);
  });
});
