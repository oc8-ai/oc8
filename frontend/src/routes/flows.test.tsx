import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CreateFlowDialog } from "@/components/flows/create-flow-dialog";
import { FlowRunStages, RunStatusBadge } from "@/components/flows/flow-run-stages";
import { api, ApiError } from "@/lib/api";
import type { FlowStageDTO } from "@/lib/hooks";

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return { ...actual, createFileRoute: () => (opts: unknown) => opts };
});
vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  };
});
// The sheet pulls in the whole approvals widget; the run view only opens it.
vi.mock("@/components/my-work-sheet", () => ({
  MyWorkSheet: ({ open, selectedId }: { open: boolean; selectedId?: string }) =>
    open ? <div data-testid="my-work">{selectedId}</div> : null,
}));

const departments = [
  { id: "d-sales", name: "Sales" },
  { id: "d-finance", name: "Finance" },
];

const agents = [
  { id: "a-ready", name: "Researcher" },
  { id: "a-plugin", name: "Plugin bot" },
  { id: "a-draft", name: "Unpublished" },
  { id: "a-private", name: "Someone else's" },
];

/** What `/agents/{id}/batches` says of each agent: the batch tab's source. */
const availability: Record<string, { available: boolean; mayStart: boolean; reason?: string }> = {
  "a-ready": { available: true, mayStart: true },
  "a-plugin": { available: false, mayStart: false, reason: "runtime" },
  "a-draft": { available: false, mayStart: false, reason: "unpublished" },
  "a-private": { available: true, mayStart: false },
};

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

function openDialog() {
  const onCreated = vi.fn();
  render(
    <CreateFlowDialog
      open
      onOpenChange={() => {}}
      departments={departments}
      onCreated={onCreated}
    />,
    { wrapper },
  );
  return { onCreated };
}

beforeEach(() => {
  vi.mocked(api.get).mockReset();
  vi.mocked(api.post).mockReset();
  vi.mocked(api.get).mockImplementation(async (path: string) => {
    if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
    const m = /^\/agents\/([^/]+)\/batches$/.exec(path);
    if (m) {
      const a = availability[m[1]];
      return {
        available: a.available,
        unavailableReason: a.reason ?? null,
        mayStart: a.mayStart,
        batches: [],
      };
    }
    throw new Error(`unexpected GET ${path}`);
  });
});

function fillBasics() {
  fireEvent.change(screen.getByLabelText("Flow name"), { target: { value: "Lead check" } });
  fireEvent.change(screen.getByLabelText("From department"), { target: { value: "d-sales" } });
}

function setKind(stage: number, kind: "Handoff" | "Agent" | "Approval") {
  const select = screen.getByLabelText(`Stage ${stage} kind`);
  const option = within(select).getByRole("option", { name: kind }) as HTMLOptionElement;
  fireEvent.change(select, { target: { value: option.value } });
}

describe("CreateFlowDialog: agent and approval stages", () => {
  it("offers only startable, published agents on a built-in runtime", async () => {
    openDialog();
    setKind(1, "Agent");
    const picker = screen.getByLabelText("Stage 1 agent");
    await waitFor(() => expect(within(picker).getByRole("option", { name: "Researcher" })));
    const names = within(picker)
      .getAllByRole("option")
      .map((o) => o.textContent);
    expect(names).not.toContain("Plugin bot");
    expect(names).not.toContain("Unpublished");
    expect(names).not.toContain("Someone else's");
    expect(screen.getByLabelText("Stage 1 instruction")).toBeTruthy();
    expect(screen.getByLabelText("Result field 1 name")).toBeTruthy();
  });

  it("asks an approval stage for department, title, detail and expiry", () => {
    openDialog();
    setKind(1, "Approval");
    expect(screen.getByLabelText("Stage 1 department")).toBeTruthy();
    expect(screen.getByLabelText("Stage 1 title")).toBeTruthy();
    expect(screen.getByLabelText("Stage 1 detail")).toBeTruthy();
    expect((screen.getByLabelText("Stage 1 expires after (hours)") as HTMLInputElement).value).toBe(
      "72",
    );
  });

  it("inserts start data and an earlier agent stage's result fields as placeholders", async () => {
    openDialog();
    setKind(1, "Agent");
    fireEvent.change(screen.getByLabelText("Stage 1 id"), { target: { value: "research" } });
    fireEvent.change(screen.getByLabelText("Result field 1 name"), { target: { value: "score" } });
    fireEvent.click(screen.getByRole("button", { name: "Add stage" }));
    setKind(2, "Agent");

    const second = screen.getByTestId("stage-2");
    // A stage cannot read its own or a later stage's result.
    expect(
      within(screen.getByTestId("stage-1")).queryByRole("button", {
        name: "{{stages.research.result.score}}",
      }),
    ).toBeNull();
    fireEvent.click(
      within(second).getByRole("button", { name: "{{stages.research.result.score}}" }),
    );
    const instruction = screen.getByLabelText("Stage 2 instruction") as HTMLTextAreaElement;
    expect(instruction.value).toBe("{{stages.research.result.score}}");

    fireEvent.change(within(second).getByLabelText("Stage 2 start data field"), {
      target: { value: "budget_eur" },
    });
    fireEvent.click(within(second).getByRole("button", { name: "Insert" }));
    expect(instruction.value).toContain("{{budget_eur}}");
  });

  it("lets a stage wait for any or all of earlier stages' outcomes and publishes that", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "Lead check" });
    const { onCreated } = openDialog();
    fillBasics();
    setKind(1, "Agent");
    fireEvent.change(screen.getByLabelText("Stage 1 id"), { target: { value: "research" } });
    const picker = screen.getByLabelText("Stage 1 agent");
    await waitFor(() => within(picker).getByRole("option", { name: "Researcher" }));
    fireEvent.change(picker, { target: { value: "a-ready" } });
    fireEvent.change(screen.getByLabelText("Stage 1 instruction"), {
      target: { value: "Rate {{company}}" },
    });
    fireEvent.change(screen.getByLabelText("Result field 1 name"), { target: { value: "score" } });

    fireEvent.click(screen.getByRole("button", { name: "Add stage" }));
    setKind(2, "Approval");
    fireEvent.change(screen.getByLabelText("Stage 2 id"), { target: { value: "ok" } });
    fireEvent.change(screen.getByLabelText("Stage 2 department"), {
      target: { value: "d-finance" },
    });
    fireEvent.change(screen.getByLabelText("Stage 2 title"), { target: { value: "Go?" } });

    const second = screen.getByTestId("stage-2");
    const outcomes = within(second)
      .getAllByRole("checkbox")
      .map((c) => c.getAttribute("aria-label"));
    expect(outcomes).toEqual(["research.completed", "research.failed", "research.skipped"]);
    fireEvent.click(within(second).getByRole("checkbox", { name: "research.completed" }));
    fireEvent.click(within(second).getByRole("checkbox", { name: "research.failed" }));
    fireEvent.click(within(second).getByRole("radio", { name: "All of them" }));

    fireEvent.click(screen.getByRole("button", { name: "Publish flow" }));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const [path, body] = vi.mocked(api.post).mock.calls[0] as [
      string,
      { spec: Record<string, unknown> },
    ];
    expect(path).toBe("/flows");
    expect(body.spec).toMatchObject({
      id: "lead-check",
      trigger: { event: "work.requested", from_department_id: "d-sales" },
      stages: [
        {
          id: "research",
          kind: "agent",
          agent: {
            agent_id: "a-ready",
            instruction: "Rate {{company}}",
            result_fields: [{ name: "score", description: "", type: "string" }],
          },
        },
        {
          id: "ok",
          kind: "approval",
          after_all: ["research.completed", "research.failed"],
          approval: {
            department_id: "d-finance",
            title: "Go?",
            detail: "",
            expires_after_hours: 72,
          },
        },
      ],
    });
    const stages = body.spec.stages as Record<string, unknown>[];
    expect(stages[0]).not.toHaveProperty("after");
    expect(stages[1]).not.toHaveProperty("after");
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith("f1"));
  });

  it("publishes a single 'any of' outcome as a plain after", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "Lead check" });
    openDialog();
    fillBasics();
    fireEvent.change(screen.getByLabelText("Stage 1 to department"), {
      target: { value: "d-finance" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add stage" }));
    setKind(2, "Approval");
    fireEvent.change(screen.getByLabelText("Stage 2 department"), {
      target: { value: "d-finance" },
    });
    fireEvent.change(screen.getByLabelText("Stage 2 title"), { target: { value: "Go?" } });
    fireEvent.click(screen.getByRole("checkbox", { name: "handoff.completed" }));
    fireEvent.click(screen.getByRole("button", { name: "Publish flow" }));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const body = vi.mocked(api.post).mock.calls[0][1] as { spec: { stages: unknown[] } };
    expect(body.spec.stages[0]).toMatchObject({ id: "handoff", kind: "handoff" });
    expect(body.spec.stages[1]).toMatchObject({ after: "handoff.completed" });
  });

  it("shows which agents a publish was refused for, by name", async () => {
    vi.mocked(api.post).mockRejectedValue(
      new ApiError("refused", 403, {
        detail: {
          error: "agents_not_startable",
          message: "You may not start every agent this flow runs",
          agents: [{ agentId: "a-ready", reason: "Researcher belongs to Pia's department" }],
        },
      }),
    );
    openDialog();
    fillBasics();
    setKind(1, "Agent");
    const picker = screen.getByLabelText("Stage 1 agent");
    await waitFor(() => within(picker).getByRole("option", { name: "Researcher" }));
    fireEvent.change(picker, { target: { value: "a-ready" } });
    fireEvent.change(screen.getByLabelText("Stage 1 instruction"), { target: { value: "Go" } });
    fireEvent.change(screen.getByLabelText("Result field 1 name"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "Publish flow" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("You may not start every agent this flow runs");
    expect(alert.textContent).toContain("Researcher: Researcher belongs to Pia's department");
  });

  it("shows which approval department was refused", async () => {
    vi.mocked(api.post).mockRejectedValue(
      new ApiError("refused", 400, {
        detail: {
          error: "approval_department_unusable",
          message: "stage 'approval': The department 'Old' was archived",
          stages: [{ stageId: "approval", reason: "The department 'Old' was archived" }],
        },
      }),
    );
    openDialog();
    fillBasics();
    setKind(1, "Approval");
    fireEvent.change(screen.getByLabelText("Stage 1 department"), {
      target: { value: "d-finance" },
    });
    fireEvent.change(screen.getByLabelText("Stage 1 title"), { target: { value: "Go?" } });
    fireEvent.click(screen.getByRole("button", { name: "Publish flow" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Stage 'approval': The department 'Old' was archived");
  });
});

const stage = (over: Partial<FlowStageDTO>): FlowStageDTO => ({
  id: "s",
  kind: "handoff",
  status: "pending",
  result: null,
  runId: null,
  approvalId: null,
  handoffId: null,
  error: null,
  after: null,
  afterAll: null,
  condition: null,
  firedAt: null,
  ...over,
});

describe("FlowRunStages", () => {
  const spec = {
    stages: [
      { id: "research", kind: "agent", agent: { agent_id: "a-ready" } },
      { id: "ok", kind: "approval", approval: { department_id: "d-finance" } },
      { id: "notify", kind: "agent", agent: { agent_id: "a-ready" } },
    ],
  };

  function renderStages() {
    render(
      <FlowRunStages
        spec={spec}
        stages={[
          stage({
            id: "research",
            kind: "agent",
            status: "completed",
            runId: "r1",
            result: { score: 7, tier: "A" },
          }),
          stage({ id: "ok", kind: "approval", status: "waiting", approvalId: "ap1" }),
          stage({
            id: "notify",
            kind: "agent",
            status: "failed",
            runId: "r2",
            error: "The agent was archived",
          }),
        ]}
        agentName={(id) => (id === "a-ready" ? "Researcher" : id)}
      />,
      { wrapper },
    );
  }

  it("shows one row per stage with its kind, status, result and error", () => {
    renderStages();
    const rows = screen.getAllByTestId(/^run-stage-/);
    expect(rows).toHaveLength(3);
    const research = screen.getByTestId("run-stage-research");
    expect(within(research).getByText("Agent")).toBeTruthy();
    expect(within(research).getByText("Completed")).toBeTruthy();
    expect(within(research).getByRole("cell", { name: "score" })).toBeTruthy();
    expect(within(research).getByRole("cell", { name: "7" })).toBeTruthy();
    expect(within(research).getByRole("cell", { name: "A" })).toBeTruthy();
    const notify = screen.getByTestId("run-stage-notify");
    expect(within(notify).getByText("Failed")).toBeTruthy();
    expect(within(notify).getByText("The agent was archived")).toBeTruthy();
    expect(within(screen.getByTestId("run-stage-ok")).getByText("Waiting")).toBeTruthy();
  });

  it("links an agent stage to its run's live log", () => {
    renderStages();
    const link = within(screen.getByTestId("run-stage-research")).getByRole("link", {
      name: "Open run",
    });
    expect(link.getAttribute("href")).toBe("/agents/a-ready?tab=livelog&runId=r1");
  });

  it("opens a waiting approval in My work", () => {
    renderStages();
    fireEvent.click(
      within(screen.getByTestId("run-stage-ok")).getByRole("button", { name: "Open in My work" }),
    );
    expect(screen.getByTestId("my-work").textContent).toBe("ap1");
  });
});

describe("RunStatusBadge", () => {
  it("names rejected and failed runs", () => {
    render(
      <>
        <RunStatusBadge status="rejected" />
        <RunStatusBadge status="failed" />
      </>,
    );
    expect(screen.getByText("Rejected")).toBeTruthy();
    expect(screen.getByText("Failed")).toBeTruthy();
  });
});

describe("FlowsPage", () => {
  it("opens the run named in the address bar, stage by stage", async () => {
    const run = {
      id: "run-1",
      flowVersionId: "v1",
      flowId: "f1",
      status: "rejected",
      currentStages: [],
      context: {},
      startedBy: "m1",
      stages: [stage({ id: "research", kind: "agent", status: "completed", runId: "r1" })],
    };
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows")
        return [
          {
            id: "f1",
            name: "Lead check",
            semver: "1.0.0",
            spec: {
              trigger: { from_department_id: "d-sales" },
              stages: [{ id: "research", kind: "agent", agent: { agent_id: "a-ready" } }],
            },
            runCount: 1,
          },
        ];
      if (path === "/flow-runs") return [run];
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
    const { FlowsPage } = await import("./flows");
    render(<FlowsPage initialRunId="run-1" />, { wrapper });
    const row = await screen.findByTestId("run-stage-research");
    expect(within(row).getByRole("link", { name: "Open run" }).getAttribute("href")).toBe(
      "/agents/a-ready?tab=livelog&runId=r1",
    );
    expect(screen.getAllByText("Rejected").length).toBeGreaterThan(0);
  });
});
