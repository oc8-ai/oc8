import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AgentBatchWizard } from "@/components/agent-batch-wizard";
import { api, uploadBatch } from "@/lib/api";
import type { AgentBatch } from "@/lib/agent-batches";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock("@/lib/api", () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  uploadBatch: vi.fn(),
  downloadBatch: vi.fn(),
  downloadBatchSource: vi.fn(),
  retryUnlessRefused: () => false,
}));

const batch = (over: Partial<AgentBatch> = {}): AgentBatch => ({
  id: "b1",
  agentId: "a1",
  name: "Leads",
  status: "draft",
  pauseReason: null,
  error: null,
  instruction: "",
  columns: ["Name", "Company"],
  resultColumns: [],
  tokenCap: 40000,
  tokensUsed: 0,
  rehearsalTokens: 0,
  counts: { queued: 0, running: 0, waiting: 0, done: 0, failed: 0, skipped: 0 },
  rowCount: 2,
  versionNo: null,
  currentVersionNo: 3,
  createdBy: { id: "m1", name: "Ada" },
  mayControl: true,
  mayResume: true,
  mayEdit: true,
  createdAt: "2026-12-01T10:00:00Z",
  startedAt: null,
  finishedAt: null,
  preview: [{ Name: "Ann", Company: "Acme" }],
  ...over,
});

function setup(initial?: AgentBatch) {
  vi.mocked(api.get).mockImplementation(async (path: string) =>
    path.includes("/rows") ? { items: [], totalCount: 0 } : (initial ?? batch()),
  );
  vi.mocked(api.patch).mockResolvedValue(batch());
  vi.mocked(api.post).mockResolvedValue(batch());
  const onClose = vi.fn();
  const onStarted = vi.fn();
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <AgentBatchWizard agentId="a1" batch={initial} onClose={onClose} onStarted={onStarted} />
    </QueryClientProvider>,
  );
  return { onClose, onStarted };
}

const apiError = (body: Record<string, unknown>) => new Error(JSON.stringify(body));

function fillInstruction(text = "Research {{Name}}") {
  fireEvent.change(screen.getByLabelText("Instruction"), { target: { value: text } });
}

function toTokenStep() {
  fillInstruction();
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  fireEvent.change(screen.getByLabelText("Result column 1 name"), { target: { value: "Summary" } });
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
}

beforeEach(() => vi.clearAllMocks());

describe("AgentBatchWizard", () => {
  it("shows the 1,000-row copy when the upload is rejected", async () => {
    vi.mocked(uploadBatch).mockRejectedValue(
      apiError({ error: "too_many_rows", message: "The file has more than 1000 data rows." }),
    );
    setup(undefined);
    const input = screen.getByTestId("batch-file-input");
    fireEvent.change(input, {
      target: { files: [new File(["a"], "leads.csv", { type: "text/csv" })] },
    });
    expect(await screen.findByText(/more than 1,000 rows/)).toBeTruthy();
  });

  it("inserts {{Name}} when a column header is clicked", () => {
    setup(batch());
    fireEvent.click(screen.getByRole("button", { name: "Name" }));
    expect((screen.getByLabelText("Instruction") as HTMLTextAreaElement).value).toContain(
      "{{Name}}",
    );
  });

  it("lists unknown placeholders inline", () => {
    setup(batch());
    fillInstruction("Look up {{Nme}}");
    expect(screen.getByText(/Unknown columns/).textContent).toContain("Nme");
  });

  it("cannot add an 11th result column", () => {
    setup(batch());
    fillInstruction();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    for (let i = 0; i < 12; i++) {
      const add = screen.getByRole("button", { name: "Add column" });
      if ((add as HTMLButtonElement).disabled) break;
      fireEvent.click(add);
    }
    expect(screen.getAllByLabelText(/Result column \d+ name/)).toHaveLength(10);
    expect((screen.getByRole("button", { name: "Add column" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
  });

  it("offers no list type for a result column", () => {
    setup(batch());
    fillInstruction();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    const types = Array.from(
      (screen.getByLabelText("Result column 1 type") as HTMLSelectElement).options,
    ).map((o) => o.value);
    expect(types).not.toContain("list");
  });

  it("saves the draft and rehearses on 'Try on 3 rows'", async () => {
    setup(batch());
    toTokenStep();
    fireEvent.click(screen.getByRole("button", { name: "Try on 3 rows" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/agents/a1/batches/b1/rehearse", undefined),
    );
    expect(api.patch).toHaveBeenCalledWith("/agents/a1/batches/b1", {
      instruction: "Research {{Name}}",
      resultColumns: [{ name: "Summary", description: "", type: "string" }],
    });
  });

  it("offers to start with the tested version after a 409 version_changed", async () => {
    setup(batch({ status: "ready", versionNo: 2, currentVersionNo: 3 }));
    toTokenStep();
    vi.mocked(api.post).mockRejectedValueOnce(
      apiError({ error: "version_changed", rehearsedVersion: 2, currentVersion: 3 }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByText("A newer version was published after the test.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Test again" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Start with the tested version" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenLastCalledWith("/agents/a1/batches/b1/start", {
        keepRehearsedVersion: true,
      }),
    );
  });

  it("sends no PATCH for a ready batch whose columns arrive in another key order", async () => {
    const reordered = [{ type: "string", description: "", name: "Summary" }] as never;
    setup(
      batch({
        status: "ready",
        versionNo: 3,
        currentVersionNo: 3,
        instruction: "Research {{Name}}",
        resultColumns: reordered,
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/agents/a1/batches/b1/start", {
        keepRehearsedVersion: false,
      }),
    );
    expect(api.patch).not.toHaveBeenCalled();
  });

  it("sends only tokenCap when only the cap changed", async () => {
    setup(
      batch({
        status: "ready",
        versionNo: 3,
        instruction: "Research {{Name}}",
        resultColumns: [{ name: "Summary", description: "", type: "string" }],
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.change(screen.getByLabelText("Token cap"), { target: { value: "50000" } });
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() => expect(api.patch).toHaveBeenCalled());
    expect(api.patch).toHaveBeenCalledWith("/agents/a1/batches/b1", { tokenCap: 50000 });
  });

  it("says what the default cap is per row", () => {
    setup(
      batch({
        status: "ready",
        versionNo: 3,
        instruction: "Research {{Name}}",
        resultColumns: [{ name: "Summary", description: "", type: "string" }],
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText(/starts at 50,000 tokens per row/)).toBeInTheDocument();
  });
});
