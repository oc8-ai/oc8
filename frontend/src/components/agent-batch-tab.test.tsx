import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AgentBatchTab } from "@/components/agent-batch-tab";
import { api } from "@/lib/api";
import type { AgentBatch, AgentBatches } from "@/lib/agent-batches";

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
  ...over,
});

const list = (over: Partial<AgentBatches> = {}): AgentBatches => ({
  available: true,
  unavailableReason: null,
  mayStart: true,
  batches: [aBatch()],
  ...over,
});

function setup(data: AgentBatches) {
  vi.mocked(api.get).mockImplementation(async (path: string) =>
    path.includes("/rows") ? { items: [], totalCount: 0 } : data,
  );
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <AgentBatchTab agentId="a1" batchId={null} />
    </QueryClientProvider>,
  );
}

beforeEach(() => vi.clearAllMocks());

describe("AgentBatchTab", () => {
  it("shows the unavailable text and no New batch button for an unsupported runtime", async () => {
    setup(list({ available: false, unavailableReason: "runtime", mayStart: false, batches: [] }));
    expect(await screen.findByText("Batch runs are not available for this runtime")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "New batch" })).toBeNull();
  });

  it("asks to publish an unpublished agent first", async () => {
    setup(list({ available: false, unavailableReason: "unpublished", mayStart: false }));
    expect(await screen.findByText("Publish the agent before running a batch")).toBeTruthy();
  });

  it("lists batches with progress and opens the wizard from New batch", async () => {
    setup(list());
    expect(await screen.findByText("Leads Q1")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "New batch" }));
    expect(await screen.findByTestId("batch-file-input")).toBeTruthy();
  });

  it("hides New batch from someone who may not start", async () => {
    setup(list({ mayStart: false }));
    await screen.findByText("Leads Q1");
    expect(screen.queryByRole("button", { name: "New batch" })).toBeNull();
  });

  it("says when a running batch only waits for people", async () => {
    setup(
      list({
        batches: [
          aBatch({
            counts: { queued: 0, running: 0, waiting: 2, done: 3, failed: 0, skipped: 0 },
          }),
          aBatch({ id: "b2", name: "Busy" }),
        ],
      }),
    );
    expect(await screen.findByText("Leads Q1")).toBeTruthy();
    expect(screen.getAllByText("Waiting for a person")).toHaveLength(1);
  });
});
