import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";

vi.mock("@/lib/api", () => ({ api: { get: vi.fn() } }));
import { api } from "@/lib/api";
import { RunStepTimeline, type TimelineRun } from "@/components/run-step-timeline";

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

const catalogue = {
  connection: "odoo",
  labels: [
    {
      tool: "search_records",
      verb: "Looked up",
      object: "{model_label}",
      running: "Looking up {model_label}",
      verbTranslations: {},
      objectTranslations: {},
      runningTranslations: {},
    },
  ],
  modelLabels: [{ key: "crm.lead", label: "deals", labelTranslations: {} }],
  read: ["search_records"],
  modify: ["create_record"],
};

function run(over: Partial<TimelineRun> = {}): TimelineRun {
  return {
    id: "r1",
    agentId: "a1",
    state: "done",
    steps: 2,
    toolCalls: [
      {
        tool: "search_records",
        arguments: { model: "crm.lead" },
        result: "3 rows",
        step: 1,
        connection: "odoo",
        state: "done",
        durationMs: 1200,
      },
      {
        tool: "create_record",
        arguments: { model: "crm.lead", values: { name: "Acme" } },
        result: "ERROR: refused",
        step: 2,
        connection: "odoo",
        state: "denied",
        reason: "above the department limit",
      },
    ],
    stepTimings: [
      { step: 1, stepWallMs: 1200 },
      { step: 2, stepWallMs: 800 },
    ],
    ...over,
  };
}

describe("RunStepTimeline", () => {
  it("shows a summary for a finished run instead of disappearing", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    render(<RunStepTimeline run={run()} />, { wrapper });
    expect(await screen.findByText(/2 steps/)).toBeInTheDocument();
    expect(screen.getByText(/2\.0s|2s/)).toBeInTheDocument();
  });

  it("renders one labelled row per step when expanded", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    render(<RunStepTimeline run={run()} defaultOpen />, { wrapper });
    expect(await screen.findByText("Looked up deals")).toBeInTheDocument();
    // No declared label for create_record -> the right-derived fallback.
    expect(screen.getByText("Changed something in odoo")).toBeInTheDocument();
  });

  it("says how long the run prepared and how much of that was searching", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    render(
      <RunStepTimeline
        run={run({
          stepTimings: [
            { step: 1, stepWallMs: 1200, prepareMs: 2300, knowledgeMs: 1900, memoryMs: 40 },
            { step: 2, stepWallMs: 800 },
          ],
        })}
        defaultOpen
      />,
      { wrapper },
    );
    // Technical, so behind the closed "Details" row.
    await screen.findByText("Looked up deals");
    expect(screen.queryByTestId("run-preparation")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Details" }));
    const line = await screen.findByTestId("run-preparation");
    expect(line).toHaveTextContent("Preparation 2.3s (knowledge search 1.9s)");
  });

  it("keeps token numbers behind Details and says each step in plain words", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    render(
      <RunStepTimeline
        run={run({
          stepTimings: [
            { step: 1, stepWallMs: 1200, tokensIn: 7214, tokensOut: 2098, maxTokens: 16384 },
            { step: 2, stepWallMs: 800, tokensIn: 14313, tokensOut: 152, maxTokens: 16384 },
          ],
        })}
        defaultOpen
        variant="cards"
      />,
      { wrapper },
    );
    // The step: what happened, then where and how long on its own line.
    const label = await screen.findByText("Looked up deals");
    expect(label.parentElement).toHaveTextContent("Looked up dealsodoo · 1.2s");
    expect(screen.queryByText(/7,214|7\.214/)).toBeNull();
    expect(screen.queryByText(/budget/i)).toBeNull();
    expect(screen.queryByText(/^Step 1$/)).toBeNull();

    const details = screen.getByRole("button", { name: "Details" });
    expect(details).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(details);
    expect(details).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("run-model-steps")).toHaveTextContent(/7,214 in/);
    expect(screen.getByTestId("run-model-steps")).toHaveTextContent(/budget 16,384/);
  });

  it("shows no Details row for a run that recorded nothing technical", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    render(<RunStepTimeline run={run()} defaultOpen />, { wrapper });
    await screen.findByText("Looked up deals");
    expect(screen.queryByRole("button", { name: "Details" })).toBeNull();
  });

  it("stays quiet about a preparation too short to matter or never recorded", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    const { rerender } = render(<RunStepTimeline run={run()} defaultOpen />, { wrapper });
    await screen.findByText(/2 steps/);
    expect(screen.queryByTestId("run-preparation")).toBeNull();
    rerender(
      <RunStepTimeline
        run={run({ stepTimings: [{ step: 1, stepWallMs: 1200, prepareMs: 180 }] })}
        defaultOpen
      />,
    );
    expect(screen.queryByTestId("run-preparation")).toBeNull();
  });

  it("never shows a raw tool name when a right is known", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    render(<RunStepTimeline run={run()} defaultOpen />, { wrapper });
    await screen.findByText("Looked up deals");
    expect(screen.queryByText(/search_records/)).not.toBeInTheDocument();
    expect(screen.queryByText(/create_record/)).not.toBeInTheDocument();
  });

  it("shows a row's arguments, result and denial reason on expand", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    render(<RunStepTimeline run={run()} defaultOpen />, { wrapper });
    fireEvent.click(await screen.findByText("Changed something in odoo"));
    expect(screen.getByText(/above the department limit/)).toBeInTheDocument();
    expect(screen.getByText(/ERROR: refused/)).toBeInTheDocument();
    expect(screen.getByText("values")).toBeInTheDocument();
  });

  it("shows a call's phases when its row is expanded", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    const base = run();
    const timed = run({
      toolCalls: [
        {
          ...base.toolCalls[0],
          phases: { prepare: 12, access: 80, guards: 40, session: 900, call: 55, after: 30 },
          sessionUse: "opened",
        },
        base.toolCalls[1],
      ],
    });
    render(<RunStepTimeline run={timed} defaultOpen />, { wrapper });
    const label = await screen.findByText("Looked up deals");
    expect(screen.queryByText(/Session 900ms/)).not.toBeInTheDocument();
    fireEvent.click(label);
    expect(screen.getByText(/Session 900ms \(newly opened\)/)).toBeInTheDocument();
    expect(screen.getByText(/Prepare 12ms/)).toBeInTheDocument();
    expect(screen.queryByText(/retries/)).not.toBeInTheDocument();
  });

  it("says so explicitly when a run has steps but no detail", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    render(<RunStepTimeline run={run({ toolCalls: [], steps: 15 })} defaultOpen />, { wrapper });
    expect(await screen.findByText(/not available/i)).toBeInTheDocument();
  });

  it("shows a working row while the run is still going", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    render(<RunStepTimeline run={run({ state: "running" })} defaultOpen />, { wrapper });
    expect(await screen.findByText(/Working…/)).toBeInTheDocument();
  });

  it("groups a long run and expands a group on demand", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    const toolCalls = Array.from({ length: 9 }, (_, i) => ({
      tool: "search_records",
      arguments: { model: "crm.lead" },
      result: "ok",
      step: i + 1,
      connection: "odoo",
      state: "done",
    }));
    render(<RunStepTimeline run={run({ toolCalls, steps: 9 })} defaultOpen />, { wrapper });
    const header = await screen.findByText(/odoo · 9 actions/);
    expect(screen.queryByText("Looked up deals")).not.toBeInTheDocument();
    fireEvent.click(header);
    expect(await screen.findAllByText("Looked up deals")).toHaveLength(9);
  });

  it("renders without a label catalogue at all", async () => {
    vi.mocked(api.get).mockRejectedValue(new Error("no such connection"));
    render(<RunStepTimeline run={run()} defaultOpen />, { wrapper });
    // Falls all the way to the raw name rather than throwing or blanking.
    expect(await screen.findByText(/search_records/)).toBeInTheDocument();
  });
  it("says the workspace is starting, and after 20 s why it takes a while", () => {
    vi.useFakeTimers();
    try {
      vi.mocked(api.get).mockResolvedValue(catalogue);
      render(
        <RunStepTimeline
          run={run({
            state: "running",
            steps: 0,
            phase: "provisioning",
            toolCalls: [],
            stepTimings: [],
          })}
        />,
        { wrapper },
      );
      expect(screen.getByText("Starting the workspace …")).toBeInTheDocument();
      expect(screen.queryByText(/provisioning/)).toBeNull();
      expect(
        screen.queryByText("After a quiet spell the first run can take up to three minutes."),
      ).toBeNull();
      act(() => {
        vi.advanceTimersByTime(20_000);
      });
      expect(
        screen.getByText("After a quiet spell the first run can take up to three minutes."),
      ).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
  it("never shows a start phase raw, even after the first step", async () => {
    vi.mocked(api.get).mockResolvedValue(catalogue);
    render(<RunStepTimeline run={run({ state: "running", phase: "starting" })} />, { wrapper });
    expect(await screen.findByText(/workspace/i)).toBeInTheDocument();
    expect(screen.queryByText(/starting/)).toBeNull();
  });
});
