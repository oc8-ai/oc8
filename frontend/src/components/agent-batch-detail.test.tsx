import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AgentBatchDetail } from "@/components/agent-batch-detail";
import { api, downloadBatch } from "@/lib/api";
import type { AgentBatch, AgentBatchRow } from "@/lib/agent-batches";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock("@/lib/api", () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  uploadBatch: vi.fn(),
  downloadBatch: vi.fn(),
  downloadBatchSource: vi.fn(),
  retryUnlessRefused: () => false,
}));

const aBatch = (over: Partial<AgentBatch> = {}): AgentBatch => ({
  id: "b1",
  agentId: "a1",
  name: "Leads Q1",
  status: "running",
  pauseReason: null,
  error: null,
  instruction: "Research {{Name}}",
  columns: ["Name"],
  resultColumns: [{ name: "Summary", description: "", type: "string" }],
  tokenCap: 40000,
  tokensUsed: 1200,
  rehearsalTokens: 0,
  counts: { queued: 1, running: 1, waiting: 0, done: 3, failed: 0, skipped: 0 },
  rowCount: 5,
  versionNo: 2,
  currentVersionNo: 2,
  createdBy: { id: "m1", name: "Ada" },
  mayControl: true,
  mayResume: true,
  mayEdit: false,
  createdAt: "2026-12-01T10:00:00Z",
  startedAt: "2026-12-01T10:01:00Z",
  finishedAt: null,
  preview: [],
  flowRunId: null,
  hasSource: true,
  ...over,
});

vi.mock("@/components/my-work-sheet", () => ({
  MyWorkSheet: ({ open, selectedId }: { open: boolean; selectedId?: string }) =>
    open ? <div data-testid="my-work" data-selected={selectedId ?? ""} /> : null,
}));

const row = (over: Partial<AgentBatchRow> = {}): AgentBatchRow => ({
  index: 1,
  status: "done",
  input: { Name: "Acme" },
  result: { Summary: "ok" },
  error: null,
  runId: "r1",
  waitingFor: null,
  waitingOnId: null,
  attempts: 1,
  tokens: 10,
  ...over,
});

function setup(batch: AgentBatch, rows: AgentBatchRow[] = [], memberId = "m1") {
  vi.mocked(api.get).mockImplementation(async (path: string) =>
    path === "/me"
      ? { subject: "ada", role: "operator", kind: "human", memberId }
      : path.includes("/rows")
        ? { items: rows, totalCount: rows.length }
        : batch,
  );
  vi.mocked(api.patch).mockResolvedValue(batch);
  vi.mocked(api.post).mockResolvedValue(batch);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <AgentBatchDetail agentId="a1" batchId="b1" onBack={() => {}} onContinue={() => {}} />
    </QueryClientProvider>,
  );
}

beforeEach(() => vi.clearAllMocks());

describe("AgentBatchDetail", () => {
  it("shows name, version, progress, counters and tokens", async () => {
    setup(aBatch());
    expect(await screen.findByText("Leads Q1")).toBeTruthy();
    expect(screen.getByText("v2")).toBeTruthy();
    expect(screen.getByTestId("batch-progress").textContent).toContain("3 / 5");
    expect(screen.getByText("1,200 / 40,000 tokens")).toBeTruthy();
  });

  it("explains a token-cap pause and raises the cap before resuming", async () => {
    setup(aBatch({ status: "paused", pauseReason: "token_cap", tokensUsed: 40000, mayEdit: true }));
    expect(
      await screen.findByText("Paused: token cap reached. Raise the cap to continue."),
    ).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Token cap"), { target: { value: "80000" } });
    fireEvent.click(screen.getByRole("button", { name: "Raise cap and resume" }));
    await waitFor(() =>
      expect(api.patch).toHaveBeenCalledWith("/agents/a1/batches/b1", { tokenCap: 80000 }),
    );
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/agents/a1/batches/b1/resume", undefined),
    );
  });

  it("says rows wait for a person and filters to them", async () => {
    setup(
      aBatch({ counts: { queued: 0, running: 0, waiting: 3, done: 2, failed: 0, skipped: 0 } }),
      [row({ index: 3, status: "waiting", waitingFor: "input" })],
    );
    expect(await screen.findByText("3 rows waiting for a person")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Show waiting rows" }));
    await waitFor(() =>
      expect(
        vi.mocked(api.get).mock.calls.some(([p]) => String(p).includes("status=waiting")),
      ).toBe(true),
    );
    expect((await screen.findByRole("link", { name: "Answer" })).getAttribute("href")).toBe(
      "/agents/a1?tab=livelog&runId=r1",
    );
  });

  it("opens the approval or question a waiting row waits on", async () => {
    setup(
      aBatch({ counts: { queued: 0, running: 0, waiting: 1, done: 2, failed: 0, skipped: 0 } }),
      [row({ index: 3, status: "waiting", waitingFor: "approval", waitingOnId: "ap1" })],
    );
    expect(screen.queryByTestId("my-work")).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "Answer" }));
    expect(screen.getByTestId("my-work").getAttribute("data-selected")).toBe("ap1");
  });

  it("links someone other than the creator to the waiting row's run", async () => {
    setup(
      aBatch({ counts: { queued: 0, running: 0, waiting: 1, done: 2, failed: 0, skipped: 0 } }),
      [row({ index: 3, status: "waiting", waitingFor: "approval", waitingOnId: "ap1" })],
      "m2",
    );
    await waitFor(() =>
      expect(vi.mocked(api.get).mock.calls.some(([p]) => p === "/me")).toBe(true),
    );
    const link = await screen.findByRole("link", { name: "Answer" });
    expect(link.getAttribute("href")).toBe("/agents/a1?tab=livelog&runId=r1");
    expect(screen.queryByRole("button", { name: "Answer" })).toBeNull();
  });

  it("shows a token-cap pause without the cap field or Resume to someone who may not edit", async () => {
    setup(aBatch({ status: "paused", pauseReason: "token_cap", mayEdit: false }));
    expect(
      await screen.findByText("Paused: token cap reached. Raise the cap to continue."),
    ).toBeTruthy();
    expect(screen.queryByLabelText("Token cap")).toBeNull();
    expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();
  });

  it("keeps Resume for a manual pause", async () => {
    setup(aBatch({ status: "paused", pauseReason: "manual" }));
    expect(await screen.findByRole("button", { name: "Resume" })).toBeTruthy();
  });

  it.each(["cancelled", "failed"] as const)("offers no Retry on a %s batch", async (status) => {
    setup(
      aBatch({
        status,
        counts: { queued: 0, running: 0, waiting: 0, done: 4, failed: 1, skipped: 0 },
      }),
    );
    await screen.findByText("Leads Q1");
    expect(screen.queryByRole("button", { name: "Retry failed rows" })).toBeNull();
  });

  it("offers Retry on a paused batch with failed rows", async () => {
    setup(
      aBatch({
        status: "paused",
        pauseReason: "manual",
        counts: { queued: 1, running: 0, waiting: 0, done: 3, failed: 1, skipped: 0 },
      }),
    );
    expect(await screen.findByRole("button", { name: "Retry failed rows" })).toBeTruthy();
  });

  it("hides Retry failed without failed rows and shows it with them", async () => {
    setup(aBatch({ status: "completed" }));
    await screen.findByText("Leads Q1");
    expect(screen.queryByRole("button", { name: "Retry failed rows" })).toBeNull();
  });

  it("offers Retry failed when rows failed", async () => {
    setup(
      aBatch({
        status: "completed",
        counts: { queued: 0, running: 0, waiting: 0, done: 4, failed: 1, skipped: 0 },
      }),
    );
    expect(await screen.findByRole("button", { name: "Retry failed rows" })).toBeTruthy();
  });

  it("explains a pause for the agent's budget and offers Resume", async () => {
    setup(aBatch({ status: "paused", pauseReason: "agent_paused" }));
    expect(
      await screen.findByText(
        "Paused: this agent's budget is used up. Raise the budget, then resume.",
      ),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Resume" })).toBeTruthy();
  });

  it("lets someone with control pause and cancel but not resume or retry", async () => {
    setup(
      aBatch({
        status: "paused",
        pauseReason: "manual",
        mayResume: false,
        counts: { queued: 1, running: 0, waiting: 0, done: 3, failed: 1, skipped: 0 },
      }),
    );
    expect(await screen.findByRole("button", { name: "Cancel batch" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry failed rows" })).toBeNull();
  });

  it("hides the controls from someone without control", async () => {
    setup(aBatch({ mayControl: false }));
    await screen.findByText("Leads Q1");
    expect(screen.queryByRole("button", { name: "Pause" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Cancel batch" })).toBeNull();
  });

  it("offers a flow's batch only cancel, as the flow runs it by itself", async () => {
    // The server says nobody may resume or re-cap it; pause is hidden here.
    setup(aBatch({ flowRunId: "f1", hasSource: false, mayResume: false }));
    expect(await screen.findByRole("button", { name: "Cancel batch" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Pause" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Original file" })).toBeNull();
  });

  it("hides pause and the cap editor of a paused flow batch even for its creator", async () => {
    setup(
      aBatch({
        flowRunId: "f1",
        status: "paused",
        pauseReason: "token_cap",
        mayEdit: true,
        counts: { queued: 1, running: 0, waiting: 0, done: 3, failed: 1, skipped: 0 },
      }),
    );
    expect(await screen.findByRole("button", { name: "Cancel batch" })).toBeTruthy();
    expect(screen.queryByLabelText("Token cap")).toBeNull();
    expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry failed rows" })).toBeNull();
  });

  it("offers the original file of an uploaded batch", async () => {
    setup(aBatch());
    expect(await screen.findByRole("button", { name: "Original file" })).toBeTruthy();
  });

  it("asks before cancelling", async () => {
    setup(aBatch());
    fireEvent.click(await screen.findByRole("button", { name: "Cancel batch" }));
    expect(api.post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Yes, cancel batch" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/agents/a1/batches/b1/cancel", undefined),
    );
  });

  it("downloads the results as CSV", async () => {
    vi.mocked(downloadBatch).mockResolvedValue({ blob: new Blob(["x"]), filename: "r.csv" });
    URL.createObjectURL = vi.fn(() => "blob:x");
    URL.revokeObjectURL = vi.fn();
    setup(aBatch({ status: "completed" }));
    fireEvent.click(await screen.findByRole("button", { name: "Download CSV" }));
    await waitFor(() => expect(downloadBatch).toHaveBeenCalledWith("a1", "b1", "csv"));
  });

  it("collapses input columns after three", async () => {
    setup(aBatch({ columns: ["A", "B", "C", "D"] }), [
      row({ input: { A: "va", B: "vb", C: "vc", D: "vd" } }),
    ]);
    await screen.findByText("Leads Q1");
    await screen.findByText("vc");
    expect(screen.queryByText("vd")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show 1 more columns" }));
    expect(await screen.findByText("vd")).toBeTruthy();
  });
});
