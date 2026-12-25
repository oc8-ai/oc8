import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { toast } from "sonner";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { FlowRunStages, RunRounds, RunStatusBadge } from "@/components/flows/flow-run-stages";
import { api, ApiError, downloadFlowStageTable } from "@/lib/api";
import { flowToYaml } from "@/lib/collaboration";
import {
  flowRunsRefetchInterval,
  type FlowRunDTO,
  type FlowStageDTO,
  type FlowStageRoundDTO,
  useFlowRuns,
} from "@/lib/hooks";

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    createFileRoute: () => (opts: unknown) => opts,
    // A plain anchor with the href the router would build.
    Link: ({
      to,
      params,
      search,
      children,
      className,
    }: {
      to: string;
      params?: Record<string, string>;
      search?: Record<string, string>;
      children: ReactNode;
      className?: string;
    }) => {
      let href = to;
      for (const [k, v] of Object.entries(params ?? {})) href = href.replace(`$${k}`, v);
      if (search) href += `?${new URLSearchParams(search)}`;
      return (
        <a href={href} className={className}>
          {children}
        </a>
      );
    },
  };
});
vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
    downloadFlowStageTable: vi.fn(),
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
];

/** `GET /flow-runs/{id}`, or a page of a flow's runs as the server cuts it. */
function flowRuns<T extends { id: string; flowId: string }>(path: string, runs: T[]): T | T[] {
  const url = new URL(path, "http://t");
  const one = url.pathname.split("/")[2];
  if (one) {
    const found = runs.find((r) => r.id === one);
    if (!found) throw new ApiError("flow run not found", 404);
    return found;
  }
  const flowId = url.searchParams.get("flowId");
  const before = url.searchParams.get("before");
  const own = runs.filter((r) => r.flowId === flowId);
  const from = before ? own.findIndex((r) => r.id === before) + 1 : 0;
  return own.slice(from, from + Number(url.searchParams.get("limit")));
}

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  vi.mocked(api.get).mockReset();
  vi.mocked(api.post).mockReset();
  vi.mocked(api.get).mockImplementation(async (path: string) => {
    if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
    throw new Error(`unexpected GET ${path}`);
  });
});

const stage = (over: Partial<FlowStageDTO>): FlowStageDTO => ({
  id: "s",
  kind: "handoff",
  status: "pending",
  agentId: null,
  gate: null,
  result: null,
  runId: null,
  approvalId: null,
  handoffId: null,
  error: null,
  after: null,
  afterAll: null,
  condition: null,
  firedAt: null,
  decision: null,
  decidedBy: null,
  decidedAt: null,
  decisionNote: null,
  ...over,
});

describe("FlowRunStages", () => {
  function renderStages() {
    render(
      <FlowRunStages
        stages={[
          stage({
            id: "research",
            kind: "agent",
            agentId: "a-ready",
            status: "completed",
            runId: "r1",
            result: { score: 7, tier: "A" },
          }),
          stage({
            id: "ok",
            kind: "approval",
            status: "waiting",
            approvalId: "ap1",
            canOpenCard: true,
          }),
          stage({ id: "hidden", kind: "approval", status: "waiting", approvalId: "ap9" }),
          stage({
            id: "handover",
            kind: "handoff",
            gate: "approval",
            status: "waiting",
            handoffId: "h1",
          }),
          stage({
            id: "notify",
            kind: "agent",
            agentId: "a-ready",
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

  it("shows a pending stage as not reached once the run has ended", () => {
    const stages = [
      stage({ id: "later", kind: "approval", status: "pending" }),
      stage({ id: "done", kind: "approval", status: "approved" }),
    ];
    const { rerender } = render(
      <FlowRunStages stages={stages} runStatus="running" agentName={(id) => id} />,
      { wrapper },
    );
    expect(within(screen.getByTestId("run-stage-later")).getByText("Pending")).toBeTruthy();
    rerender(<FlowRunStages stages={stages} runStatus="failed" agentName={(id) => id} />);
    const later = screen.getByTestId("run-stage-later");
    expect(within(later).getByText("Not reached")).toBeTruthy();
    expect(within(later).queryByText("Pending")).toBeNull();
    expect(within(screen.getByTestId("run-stage-done")).getByText("Approved")).toBeTruthy();
  });

  it("names a stage by its title, and by its id without one", () => {
    render(
      <FlowRunStages
        stages={[
          stage({ id: "check", kind: "approval", status: "pending", title: "Check the offer" }),
          stage({ id: "later", kind: "approval", status: "pending" }),
        ]}
        agentName={(id) => id}
      />,
      { wrapper },
    );
    expect(within(screen.getByTestId("run-stage-check")).getByText("Check the offer")).toBeTruthy();
    expect(within(screen.getByTestId("run-stage-check")).queryByText("check")).toBeNull();
    expect(within(screen.getByTestId("run-stage-later")).getByText("later")).toBeTruthy();
  });

  it("shows one row per stage with its kind, status, result and error", () => {
    renderStages();
    const rows = screen.getAllByTestId(/^run-stage-/);
    expect(rows).toHaveLength(5);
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

  it("offers a waiting card in My work only to a reader who may see it", () => {
    renderStages();
    expect(
      within(screen.getByTestId("run-stage-hidden")).queryByRole("button", {
        name: "Open in My work",
      }),
    ).toBeNull();
  });

  it("shows who decided an approval stage, when, and their note", () => {
    const at = "2026-12-07T10:30:00+00:00";
    render(
      <FlowRunStages
        stages={[
          stage({
            id: "yes",
            kind: "approval",
            status: "approved",
            approvalId: "ap1",
            decision: "approved",
            decidedBy: "Root",
            decidedAt: at,
            decisionNote: "Budget is fine",
          }),
          stage({
            id: "no",
            kind: "approval",
            status: "rejected",
            approvalId: "ap2",
            decision: "rejected",
            decidedBy: "Anna",
            decidedAt: at,
          }),
          stage({
            id: "late",
            kind: "approval",
            status: "rejected",
            approvalId: "ap3",
            decision: "expired",
            decidedAt: at,
          }),
        ]}
        runStatus="rejected"
        agentName={(id) => id}
      />,
      { wrapper },
    );
    const yes = screen.getByTestId("run-stage-yes");
    expect(within(yes).getByText(/Approved by Root/)).toBeTruthy();
    expect(within(yes).getByText("“Budget is fine”")).toBeTruthy();
    const when = yes.querySelector("time");
    expect(when?.getAttribute("dateTime")).toBe(at);
    expect(when?.textContent).toBe(new Date(at).toLocaleString());
    expect(within(screen.getByTestId("run-stage-no")).getByText(/Rejected by Anna/)).toBeTruthy();
    const late = screen.getByTestId("run-stage-late");
    expect(within(late).getByText(/Expired: nobody decided in time/)).toBeTruthy();
    // Read-only: a closed card is not offered in My work.
    for (const id of ["yes", "no", "late"]) {
      expect(
        within(screen.getByTestId(`run-stage-${id}`)).queryByRole("button", {
          name: "Open in My work",
        }),
      ).toBeNull();
    }
  });

  it("points a handoff waiting for its gate at My work", () => {
    renderStages();
    const link = within(screen.getByTestId("run-stage-handover")).getByRole("link", {
      name: "Waiting for approval →",
    });
    expect(link.getAttribute("href")).toBe("/workspace");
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
      stages: [
        stage({
          id: "research",
          kind: "agent",
          agentId: "a-ready",
          status: "completed",
          runId: "r1",
        }),
      ],
    };
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows")
        return [
          {
            id: "f1",
            name: "Lead check",
            semver: "1.0.0",
            versionId: "v1",
            spec: {
              trigger: { from_department_id: "d-sales" },
              stages: [{ id: "research", kind: "agent", agent: { agent_id: "a-ready" } }],
            },
            runCount: 1,
          },
        ];
      if (path.startsWith("/flow-runs")) return flowRuns(path, [run]);
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
    const { FlowsPage } = await import("./flows.index");
    render(<FlowsPage initialRunId="run-1" />, { wrapper });
    const row = await screen.findByTestId("run-stage-research");
    expect(within(row).getByRole("link", { name: "Open run" }).getAttribute("href")).toBe(
      "/agents/a-ready?tab=livelog&runId=r1",
    );
    expect(screen.getAllByText("Rejected").length).toBeGreaterThan(0);
  });

  it("says which trigger started a run", async () => {
    const run = (id: string, over: Record<string, unknown>) => ({
      id,
      flowVersionId: "v1",
      flowId: "f1",
      status: "completed",
      currentStages: [],
      context: {},
      startedBy: "m1",
      stages: [],
      ...over,
    });
    const runs = [
      run("run-1", {
        startedByTriggerId: "t-1",
        startedByTrigger: {
          id: "t-1",
          kind: "event",
          name: null,
          eventSource: "core",
          eventType: "flow_run.finished",
        },
      }),
      run("run-2", { startedByTriggerId: "t-2", startedByTrigger: null }),
      run("run-3", {}),
    ];
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows")
        return [
          {
            id: "f1",
            name: "Lead check",
            semver: "1.0.0",
            versionId: "v1",
            spec: { trigger: { from_department_id: "d-sales" }, stages: [] },
            runCount: 3,
          },
        ];
      if (path.startsWith("/flow-runs")) return flowRuns(path, runs);
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
    const { FlowsPage } = await import("./flows.index");
    const { unmount } = render(<FlowsPage initialRunId="run-1" />, { wrapper });
    expect(await screen.findByTestId("run-origin")).toHaveTextContent("Started by: Flow finished");
    unmount();
    const removed = render(<FlowsPage initialRunId="run-2" />, { wrapper });
    expect(await screen.findByTestId("run-origin")).toHaveTextContent(
      "Started by a trigger that was removed since",
    );
    removed.unmount();
    render(<FlowsPage initialRunId="run-3" />, { wrapper });
    await screen.findAllByText("Lead check");
    expect(screen.queryByTestId("run-origin")).not.toBeInTheDocument();
  });

  it("loads a flow's runs a page at a time and opens a linked one beyond the first", async () => {
    const run = (n: number, flowId = "f1") => ({
      id: `run-${n}`,
      flowVersionId: "v1",
      flowId,
      status: "completed",
      currentStages: [],
      context: { customer: `Customer ${n}` },
      stages: [],
    });
    const runs = [run(999, "f2"), ...Array.from({ length: 120 }, (_, n) => run(n))];
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows")
        return ["f1", "f2"].map((id) => ({
          id,
          name: `Flow ${id}`,
          semver: "1.0.0",
          versionId: "v1",
          spec: { trigger: { from_department_id: "d-sales" }, stages: [] },
          runCount: 120,
        }));
      if (path.startsWith("/flow-runs")) return flowRuns(path, runs);
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
    const { FlowsPage } = await import("./flows.index");
    render(<FlowsPage initialRunId="run-110" />, { wrapper });
    const rows = () => screen.queryAllByRole("button", { name: /^Customer \d+/ }).length;
    await waitFor(() => expect(rows()).toBe(50));
    expect(screen.getAllByText("Customer 110")).toHaveLength(1); // its detail, not its row
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(rows()).toBe(100));
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(rows()).toBe(120));
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    fireEvent.click(screen.getByText("Flow f2"));
    await waitFor(() => expect(rows()).toBe(1));
    expect(screen.queryByText("Customer 110")).toBeNull();
  });

  it("keeps the open run when newer ones push it off the first page", async () => {
    const run = (n: number) => ({
      id: `run-${n}`,
      flowVersionId: "v1",
      flowId: "f1",
      status: "completed",
      currentStages: [],
      context: { customer: `Customer ${n}` },
      stages: [],
    });
    let runs = Array.from({ length: 60 }, (_, n) => run(n + 100));
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows")
        return [
          {
            id: "f1",
            name: "Lead check",
            semver: "1.0.0",
            versionId: "v1",
            spec: { trigger: { from_department_id: "d-sales" }, stages: [] },
            runCount: 60,
          },
        ];
      if (path.startsWith("/flow-runs")) return flowRuns(path, runs);
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
    const { FlowsPage } = await import("./flows.index");
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <FlowsPage />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByText("Lead check"));
    const row = (n: number) => screen.queryByRole("button", { name: new RegExp(`^Customer ${n}`) });
    await waitFor(() => expect(row(149)).not.toBeNull());
    fireEvent.click(row(149)!);
    await waitFor(() => expect(screen.getAllByText("Customer 149")).toHaveLength(2));
    runs = [run(99), ...runs];
    await act(() => qc.invalidateQueries({ queryKey: ["flow-runs"] }));
    await waitFor(() => expect(row(99)).not.toBeNull());
    expect(row(149)).toBeNull();
    expect(screen.getAllByText("Customer 149")).toHaveLength(1); // still open
  });

  it("offers Cancel run by the run's own mayCancel, not the flow's mayManage", async () => {
    const run = (id: string, mayCancel: boolean) => ({
      id,
      flowVersionId: "v1",
      flowId: "f1",
      status: "running",
      currentStages: [],
      context: {},
      mayCancel,
      stages: [],
    });
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows")
        return [
          {
            id: "f1",
            name: "Lead check",
            semver: "1.0.0",
            versionId: "v1",
            spec: { trigger: { from_department_id: "d-sales" }, stages: [] },
            runCount: 2,
            // The flow moved on: its current department is theirs to manage,
            // but the old run's own department is not.
            mayManage: true,
          },
        ];
      if (path.startsWith("/flow-runs"))
        return flowRuns(path, [run("run-old", false), run("run-new", true)]);
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
    const { FlowsPage } = await import("./flows.index");
    const { unmount } = render(<FlowsPage initialRunId="run-old" />, { wrapper });
    await screen.findAllByText("Lead check");
    expect(screen.queryByRole("button", { name: "Cancel run" })).toBeNull();
    unmount();
    render(<FlowsPage initialRunId="run-new" />, { wrapper });
    expect(await screen.findByRole("button", { name: "Cancel run" })).toBeTruthy();
  });

  it("shows a stage's repeat rule on the canvas and in the YAML", async () => {
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows")
        return [
          {
            id: "f1",
            name: "Offer",
            semver: "1.0.0",
            versionId: "v1",
            spec: {
              trigger: { from_department_id: "d-sales" },
              stages: [
                { id: "draft", kind: "agent", agent: { agent_id: "a-ready" } },
                {
                  id: "finance",
                  kind: "approval",
                  after: "draft.completed",
                  approval: { department_id: "d-finance" },
                  repeat: { back_to: "draft", when: "rejected", max: 2 },
                },
              ],
            },
            runCount: 0,
          },
        ];
      if (path.startsWith("/flow-runs")) return flowRuns(path, []);
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
    const { FlowsPage } = await import("./flows.index");
    render(<FlowsPage />, { wrapper });
    fireEvent.click(await screen.findByText("Offer"));
    // The canvas draws the spec: its stages, and the repeat as a dashed edge.
    const finance = await screen.findByTestId("graph-stage-finance");
    expect(within(finance).getByText("Finance")).toBeTruthy();
    const labels = await screen.findAllByTestId("graph-edge-label");
    expect(labels.map((l) => l.textContent)).toContain("rejected · ↻ max 2");
    // The YAML is the spec itself: nothing the canvas reads is left out.
    fireEvent.click(screen.getByRole("button", { name: /yaml/i }));
    const yaml = (await screen.findByText(/repeat:/)).textContent ?? "";
    expect(yaml).toContain("    after: draft.completed\n");
    expect(yaml).toContain("    repeat:\n      back_to: draft\n      when: rejected\n      max: 2");
  });

  it("draws a run's stages by status and opens the one clicked", async () => {
    const run = {
      id: "run-1",
      flowVersionId: "v1",
      flowId: "f1",
      status: "running",
      currentStages: ["review"],
      context: {},
      startedBy: "m1",
      layout: null,
      stages: [
        stage({
          id: "research",
          kind: "agent",
          agentId: "a-ready",
          status: "completed",
          runId: "r1",
          result: { summary: "All good" },
        }),
        stage({
          id: "review",
          kind: "approval",
          after: "research.completed",
          status: "waiting",
        }),
      ],
    };
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows")
        return [
          {
            id: "f1",
            name: "Lead check",
            semver: "1.0.1",
            versionId: "v2",
            // The current version has another stage the run never had.
            spec: {
              trigger: { from_department_id: "d-sales" },
              stages: [
                { id: "research", kind: "agent", agent: { agent_id: "a-ready" } },
                { id: "notify", kind: "handoff", after: "research.completed" },
              ],
            },
            runCount: 1,
            layout: null,
          },
        ];
      if (path.startsWith("/flow-runs")) return flowRuns(path, [run]);
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
    const { FlowsPage } = await import("./flows.index");
    render(<FlowsPage initialRunId="run-1" />, { wrapper });
    const runCanvas = await screen.findByTestId("run-canvas");
    const review = await within(runCanvas).findByTestId("graph-stage-review");
    expect(review.dataset.status).toBe("waiting");
    expect(within(runCanvas).queryByTestId("graph-stage-notify")).toBeNull();
    // The stage the run waits on is open; a click opens another.
    expect(screen.getByTestId("run-stage-review")).toBeTruthy();
    fireEvent.click(within(runCanvas).getByTestId("graph-stage-research"));
    const detail = await screen.findByTestId("run-stage-research");
    expect(within(detail).getByText("All good")).toBeTruthy();
    expect(screen.queryByTestId("run-stage-review")).toBeNull();
    // The list shows every stage at once.
    fireEvent.click(screen.getByRole("button", { name: "List" }));
    expect(screen.getByTestId("run-stage-research")).toBeTruthy();
    expect(screen.getByTestId("run-stage-review")).toBeTruthy();
    expect(screen.queryByTestId("run-canvas")).toBeNull();
  });
});

describe("Starting a run", () => {
  const flow = {
    id: "f1",
    name: "Lead check",
    semver: "1.0.0",
    versionId: "v1",
    spec: {
      trigger: { from_department_id: "d-sales" },
      stages: [{ id: "research", kind: "agent", agent: { agent_id: "a-ready" } }],
    },
    runCount: 0,
  };
  const started: FlowRunDTO = {
    id: "run-9",
    flowVersionId: "v1",
    flowId: "f1",
    status: "running",
    currentStages: ["research"],
    context: { customer: "ACME", budget_eur: 5000 },
    startedBy: "m1",
    stages: [
      stage({ id: "research", kind: "agent", agentId: "a-ready", status: "running", runId: "r9" }),
    ],
  };

  /** What `GET /flow-runs` answers: the server lists a run once started. */
  let runs: FlowRunDTO[] = [];

  function routeGet(permissions: string[]) {
    runs = [];
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows") return [flow];
      if (path.startsWith("/flow-runs")) return flowRuns(path, runs);
      if (path === "/governance") return { callerPermissions: permissions };
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
  }

  async function openStart() {
    const { FlowsPage } = await import("./flows.index");
    render(<FlowsPage />, { wrapper });
    fireEvent.click(await screen.findByText("Lead check"));
    fireEvent.click(await screen.findByRole("button", { name: "Start run" }));
  }

  it("starts the current version with typed start data and opens the run", async () => {
    routeGet(["flow:view", "run:start"]);
    vi.mocked(api.post).mockImplementation(async () => {
      runs = [started];
      return started;
    });
    await openStart();
    fireEvent.change(screen.getByLabelText("Start data 1 key"), { target: { value: "customer" } });
    fireEvent.change(screen.getByLabelText("Start data 1 value"), { target: { value: "ACME" } });
    fireEvent.click(screen.getByRole("button", { name: "Add field" }));
    fireEvent.change(screen.getByLabelText("Start data 2 key"), {
      target: { value: "budget_eur" },
    });
    fireEvent.change(screen.getByLabelText("Start data 2 value"), { target: { value: "5000" } });
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/flow-versions/v1/start", {
        context: { customer: "ACME", budget_eur: 5000 },
      }),
    );
    // The new run opens right away, stage by stage.
    expect(await screen.findByTestId("run-stage-research")).toBeTruthy();
  });

  it("refuses a start data key with a dot instead of starting", async () => {
    routeGet(["flow:view", "run:start"]);
    vi.mocked(api.post).mockResolvedValue(started);
    await openStart();
    fireEvent.change(screen.getByLabelText("Start data 1 key"), {
      target: { value: "customer.name" },
    });
    fireEvent.change(screen.getByLabelText("Start data 1 value"), { target: { value: "ACME" } });
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("customer.name");
    expect(api.post).not.toHaveBeenCalled();
  });

  it("shows a start refusal by agent name", async () => {
    routeGet(["flow:view", "run:start"]);
    vi.mocked(api.post).mockRejectedValue(
      new ApiError("refused", 403, {
        detail: {
          error: "agents_not_startable",
          message: "You may not start every agent this flow runs",
          agents: [{ agentId: "a-ready", reason: "out of your reach" }],
        },
      }),
    );
    await openStart();
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Researcher: out of your reach");
  });

  it("offers no start without run:start", async () => {
    routeGet(["flow:view"]);
    const { FlowsPage } = await import("./flows.index");
    render(<FlowsPage />, { wrapper });
    fireEvent.click(await screen.findByText("Lead check"));
    expect(screen.queryByRole("button", { name: "Start run" })).toBeNull();
  });
});

describe("useFlowRuns", () => {
  it("asks again for the first page and those with a running run alone", async () => {
    const status = new Map([[60, "running"]]);
    const all = () =>
      Array.from({ length: 170 }, (_, n) => ({
        id: `run-${n}`,
        flowId: "f1",
        status: status.get(n) ?? "completed",
      }));
    vi.mocked(api.get).mockImplementation(async (path: string) => flowRuns(path, all()));
    const asked = () => {
      const pages = vi
        .mocked(api.get)
        .mock.calls.map(([path]) => new URL(path, "http://t").searchParams.get("before"));
      vi.mocked(api.get).mockClear();
      return pages;
    };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useFlowRuns("f1"), {
      wrapper: ({ children }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>,
    });
    for (const loaded of [50, 100, 150, 170]) {
      await waitFor(() => expect(result.current.data).toHaveLength(loaded));
      if (loaded < 170) await act(() => result.current.fetchNextPage());
    }
    expect(asked()).toEqual([null, "run-49", "run-99", "run-149"]);
    status.set(60, "completed");
    await act(() => result.current.refetch());
    expect(asked()).toEqual([null, "run-49"]);
    await waitFor(() => expect(result.current.data?.[60].status).toBe("completed"));
    expect(result.current.data).toHaveLength(170);
    // What the server says has changed is asked for in full.
    await act(() => qc.invalidateQueries({ queryKey: ["flow-runs"] }));
    expect(asked()).toEqual([null, "run-49", "run-99", "run-149"]);
  });
});

describe("flowRunsRefetchInterval", () => {
  it("polls every 5 seconds while a run is running, otherwise not", () => {
    const run = (status: FlowRunDTO["status"]) => ({ status }) as FlowRunDTO;
    expect(flowRunsRefetchInterval([run("completed"), run("running")])).toBe(5000);
    expect(flowRunsRefetchInterval([run("completed"), run("rejected")])).toBe(false);
    expect(flowRunsRefetchInterval(undefined)).toBe(false);
  });
});

describe("FlowRunStages: for-each and attempts", () => {
  const forEach = (over: Partial<FlowStageDTO>) =>
    stage({
      id: "price",
      kind: "for_each",
      agentId: "a-ready",
      status: "running",
      batchId: "b-1",
      done: 3,
      failed: 1,
      total: 10,
      canOpenBatch: true,
      ...over,
    });

  function show(stages: FlowStageDTO[]) {
    render(
      <FlowRunStages
        runId="run-1"
        stages={stages}
        runStatus="running"
        agentName={(id) => (id === "a-ready" ? "Researcher" : id)}
      />,
      { wrapper },
    );
  }

  it("shows a running for-each stage's progress and links its batch", () => {
    show([forEach({})]);
    const row = screen.getByTestId("run-stage-price");
    expect(within(row).getByText("For each item")).toBeTruthy();
    expect(within(row).getByTestId("for-each-progress").textContent).toBe(
      "3 done · 1 failed · 10 total",
    );
    const bar = within(row).getByRole("progressbar");
    expect(bar.getAttribute("aria-valuenow")).toBe("4");
    expect(bar.getAttribute("aria-valuemax")).toBe("10");
    expect(within(row).getByRole("link", { name: "Open batch" }).getAttribute("href")).toBe(
      "/agents/a-ready?tab=batch&batchId=b-1",
    );
    expect(within(row).queryByText(/^Paused/)).toBeNull();
  });

  it("hides the batch link from a reader who may not see the agent's runs", () => {
    show([forEach({ canOpenBatch: false })]);
    const row = screen.getByTestId("run-stage-price");
    expect(within(row).queryByRole("link", { name: "Open batch" })).toBeNull();
    // The table and its export stay: they need only flow:view.
    expect(within(row).getByRole("button", { name: "Download CSV" })).toBeTruthy();
  });

  it("says why a for-each stage is paused", () => {
    show([forEach({ batchStatus: "paused", pausedReason: "agent_paused" })]);
    expect(
      within(screen.getByTestId("run-stage-price")).getByText(
        "Paused: the agent is paused, its budget is used up",
      ),
    ).toBeTruthy();
  });

  it("previews a settled table, notes the cut and downloads it whole", async () => {
    vi.mocked(downloadFlowStageTable).mockResolvedValue({
      blob: new Blob(["x"]),
      filename: "t.csv",
    });
    URL.createObjectURL = vi.fn(() => "blob:x");
    URL.revokeObjectURL = vi.fn();
    show([
      forEach({
        status: "failed",
        done: 1,
        failed: 1,
        total: 60,
        truncated: true,
        rows: [
          { item: { article: "A-1" }, result: { price: 12 }, status: "done", error: null },
          { item: { article: "B-2" }, result: null, status: "failed", error: "Timed out" },
        ],
      }),
    ]);
    const row = screen.getByTestId("run-stage-price");
    // No bar once settled.
    expect(within(row).queryByRole("progressbar")).toBeNull();
    const headers = within(row)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    expect(headers).toEqual(["article", "price", "Status", "Error"]);
    expect(within(row).getByRole("cell", { name: "A-1" })).toBeTruthy();
    expect(within(row).getByRole("cell", { name: "12" })).toBeTruthy();
    expect(within(row).getByRole("cell", { name: "Timed out" })).toBeTruthy();
    expect(within(row).getByText(/first 50 rows/)).toBeTruthy();

    fireEvent.click(within(row).getByRole("button", { name: "Download CSV" }));
    await waitFor(() =>
      expect(downloadFlowStageTable).toHaveBeenCalledWith("run-1", "price", "csv"),
    );
    fireEvent.click(within(row).getByRole("button", { name: "Download XLSX" }));
    await waitFor(() =>
      expect(downloadFlowStageTable).toHaveBeenCalledWith("run-1", "price", "xlsx"),
    );
  });

  it("says so when the download fails", async () => {
    vi.mocked(downloadFlowStageTable).mockRejectedValue(new Error("this stage has no table"));
    show([forEach({ status: "completed" })]);
    fireEvent.click(
      within(screen.getByTestId("run-stage-price")).getByRole("button", { name: "Download XLSX" }),
    );
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("Could not download the table", {
        description: "this stage has no table",
      }),
    );
  });

  it("shows a stage of a department the reader cannot see by its status only", () => {
    // The server sends a hidden stage's status and nothing it did; whatever
    // still arrives is not shown, and nothing offers its run, table or file.
    show([
      forEach({ id: "price", status: "completed", hidden: true, batchId: "b-1" }),
      stage({
        id: "rate",
        kind: "agent",
        agentId: "a-ready",
        status: "completed",
        runId: "r1",
        result: { score: 7 },
        error: "boom",
        hidden: true,
      }),
    ]);
    for (const id of ["price", "rate"]) {
      const row = screen.getByTestId(`run-stage-${id}`);
      expect(within(row).getByText("This content isn't shared with you.")).toBeTruthy();
      expect(within(row).getByText("Completed")).toBeTruthy();
      expect(within(row).queryByRole("button", { name: /Download/ })).toBeNull();
      expect(within(row).queryByRole("link")).toBeNull();
      expect(within(row).queryByText("Researcher")).toBeNull();
    }
    const rate = screen.getByTestId("run-stage-rate");
    expect(within(rate).queryByText("7")).toBeNull();
    expect(within(rate).queryByText("boom")).toBeNull();
  });

  it("offers no download before the batch exists", () => {
    show([forEach({ status: "pending", batchId: null, done: null, failed: null, total: null })]);
    const row = screen.getByTestId("run-stage-price");
    expect(within(row).queryByRole("button", { name: "Download CSV" })).toBeNull();
    expect(within(row).queryByTestId("for-each-progress")).toBeNull();
  });

  it("shows an agent stage's attempt, the last failure muted, and its time limit", () => {
    show([
      stage({
        id: "rate",
        kind: "agent",
        agentId: "a-ready",
        status: "running",
        runId: "r2",
        retries: 2,
        attempt: 2,
        timeoutMinutes: 30,
        lastAttemptError: "Timed out after 30 minutes",
      }),
      stage({ id: "plain", kind: "agent", agentId: "a-ready", status: "running", attempt: 1 }),
    ]);
    const rate = screen.getByTestId("run-stage-rate");
    expect(within(rate).getByText("Attempt 2 of 3")).toBeTruthy();
    const last = within(rate).getByText(/Timed out after 30 minutes/);
    expect(last.className).toContain("text-muted-foreground");
    expect(last.className).not.toContain("status-error");
    expect(within(rate).getByText(/Time limit: 30 min per attempt/)).toBeTruthy();
    // No retries: no attempt count.
    expect(within(screen.getByTestId("run-stage-plain")).queryByText(/Attempt/)).toBeNull();
  });

  it("says why an agent stage's run failed instead of the bare 'run failed'", () => {
    show([
      stage({
        id: "rate",
        kind: "agent",
        agentId: "a-ready",
        status: "failed",
        error: "The stage's run ran out of its token budget (8,192) before it answered",
        failure: { code: "answer_budget", tokens: 8192 },
      }),
      stage({
        id: "retrying",
        kind: "agent",
        agentId: "a-ready",
        status: "running",
        retries: 1,
        attempt: 2,
        lastAttemptError: "The stage's run reached its step limit",
        lastAttemptFailure: { code: "step_limit" },
      }),
      // A code this client does not know: the stage's own line stands.
      stage({
        id: "other",
        kind: "agent",
        agentId: "a-ready",
        status: "failed",
        error: "The stage's run failed",
        failure: { code: "something_new" },
      }),
    ]);
    expect(
      within(screen.getByTestId("run-stage-rate")).getByText(
        "The run ran out of its token budget (8,192) before it answered",
      ),
    ).toBeTruthy();
    expect(
      within(screen.getByTestId("run-stage-retrying")).getByText(
        "Previous attempt: The run reached its step limit before it handed back a result",
      ),
    ).toBeTruthy();
    expect(
      within(screen.getByTestId("run-stage-other")).getByText("The stage's run failed"),
    ).toBeTruthy();
  });
});

describe("Starting a run: lists", () => {
  const flow = {
    id: "f1",
    name: "Quote",
    semver: "1.0.0",
    versionId: "v1",
    spec: {
      trigger: { from_department_id: "d-sales" },
      stages: [
        {
          id: "price",
          kind: "for_each",
          for_each: { agent_id: "a-ready", items: "lines", instruction: "Price {{item}}" },
        },
      ],
    },
    runCount: 0,
  };

  async function openStart() {
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows") return [flow];
      if (path.startsWith("/flow-runs")) return flowRuns(path, []);
      if (path === "/governance") return { callerPermissions: ["flow:view", "run:start"] };
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
    const { FlowsPage } = await import("./flows.index");
    render(<FlowsPage />, { wrapper });
    fireEvent.click(await screen.findByText("Quote"));
    fireEvent.click(await screen.findByRole("button", { name: "Start run" }));
  }

  it("keeps a bracketed text as text in a flow without for-each", async () => {
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/flows")
        return [
          {
            ...flow,
            spec: {
              trigger: { from_department_id: "d-sales" },
              stages: [
                { id: "a", kind: "agent", agent: { agent_id: "a-ready", instruction: "{{note}}" } },
              ],
            },
          },
        ];
      if (path.startsWith("/flow-runs")) return flowRuns(path, []);
      if (path === "/governance") return { callerPermissions: ["flow:view", "run:start"] };
      if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
      if (path.startsWith("/agents?")) return { items: agents, totalCount: agents.length };
      return {};
    });
    vi.mocked(api.post).mockResolvedValue({
      id: "run-2",
      flowVersionId: "v1",
      flowId: "f1",
      status: "running",
      currentStages: [],
      context: {},
      stages: [],
    });
    const { FlowsPage } = await import("./flows.index");
    render(<FlowsPage />, { wrapper });
    fireEvent.click(await screen.findByText("Quote"));
    fireEvent.click(await screen.findByRole("button", { name: "Start run" }));
    fireEvent.change(screen.getByLabelText("Start data 1 value"), {
      target: { value: "[urgent] call back" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/flow-versions/v1/start", {
        context: { note: "[urgent] call back" },
      }),
    );
  });

  it("asks for the for-each stage's start field and hints at JSON lists", async () => {
    await openStart();
    expect((screen.getByLabelText("Start data 1 key") as HTMLInputElement).value).toBe("lines");
    expect(screen.queryByLabelText("Start data 2 key")).toBeNull();
    expect(screen.getByText(/as JSON/)).toBeTruthy();
  });

  it("refuses a value that starts like a list but is no JSON list", async () => {
    await openStart();
    fireEvent.change(screen.getByLabelText("Start data 1 value"), {
      target: { value: '["a", "b"' },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("lines");
    expect(api.post).not.toHaveBeenCalled();
    // Another key's bracketed text is no list.
    fireEvent.click(screen.getByRole("button", { name: "Add field" }));
    fireEvent.change(screen.getByLabelText("Start data 2 key"), { target: { value: "note" } });
    fireEvent.change(screen.getByLabelText("Start data 2 value"), {
      target: { value: "[urgent] call back" },
    });

    vi.mocked(api.post).mockResolvedValue({
      id: "run-1",
      flowVersionId: "v1",
      flowId: "f1",
      status: "running",
      currentStages: [],
      context: {},
      stages: [],
    });
    fireEvent.change(screen.getByLabelText("Start data 1 value"), {
      target: { value: '["a", "b"]' },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/flow-versions/v1/start", {
        context: { lines: '["a", "b"]', note: "[urgent] call back" },
      }),
    );
  });
});

describe("FlowRunStages: rounds", () => {
  const at = "2026-12-10T10:00:00+00:00";
  const round = (over: Partial<FlowStageRoundDTO>): FlowStageRoundDTO => ({
    round: 1,
    status: null,
    result: null,
    error: null,
    runId: null,
    approvalId: null,
    batchId: null,
    handoffId: null,
    at,
    reason: null,
    decision: null,
    decidedBy: null,
    decidedAt: null,
    decisionNote: null,
    ...over,
  });

  function show(stages: FlowStageDTO[]) {
    render(
      <FlowRunStages runId="run-1" stages={stages} runStatus="running" agentName={(id) => id} />,
      { wrapper },
    );
  }

  it("shows the round a stage is in, only inside a round set", () => {
    show([
      stage({ id: "draft", kind: "agent", status: "running", round: 2, maxRounds: 3 }),
      stage({ id: "finance", kind: "approval", status: "pending", round: 1, maxRounds: 3 }),
      stage({ id: "audit", kind: "agent", status: "running", round: 1, maxRounds: null }),
    ]);
    expect(within(screen.getByTestId("run-stage-draft")).getByText("Round 2 of 3")).toBeTruthy();
    expect(within(screen.getByTestId("run-stage-finance")).getByText("Round 1 of 3")).toBeTruthy();
    expect(within(screen.getByTestId("run-stage-audit")).queryByText(/Round/)).toBeNull();
  });

  it("lists earlier rounds with status, result, reason and links", () => {
    show([
      stage({
        id: "draft",
        kind: "agent",
        agentId: "a-ready",
        status: "running",
        round: 2,
        maxRounds: 3,
        history: [round({ status: "completed", runId: "r-old", result: { text: "Hi" } })],
      }),
      stage({
        id: "finance",
        kind: "approval",
        status: "pending",
        round: 2,
        maxRounds: 3,
        repeat: { backTo: "draft", when: "rejected", max: 2 },
        history: [
          round({
            status: "rejected",
            approvalId: "ap-old",
            reason: "Too expensive",
            decision: "rejected",
            decidedBy: "Bert",
            decidedAt: at,
            decisionNote: "Too expensive",
          }),
        ],
      }),
      stage({
        id: "price",
        kind: "for_each",
        agentId: "a-ready",
        status: "pending",
        round: 2,
        maxRounds: 3,
        canOpenBatch: true,
        history: [round({ status: "failed", batchId: "b-old", error: "Budget used up" })],
      }),
      stage({ id: "audit", kind: "agent", status: "running" }),
    ]);
    const draft = within(screen.getByTestId("run-stage-draft"));
    expect(draft.getByText("Earlier rounds (1)")).toBeTruthy();
    const old = within(screen.getByTestId("round-draft-1"));
    expect(old.getByText("Round 1")).toBeTruthy();
    expect(old.getByText("Completed")).toBeTruthy();
    expect(old.getByText("text: Hi")).toBeTruthy();
    expect(old.getByRole("link", { name: "Open run" }).getAttribute("href")).toBe(
      "/agents/a-ready?tab=livelog&runId=r-old",
    );
    const finance = within(screen.getByTestId("round-finance-1"));
    expect(finance.getByText("Rejected")).toBeTruthy();
    expect(finance.getByText(/Rejected by Bert/)).toBeTruthy();
    expect(finance.getByText("Reason: Too expensive")).toBeTruthy();
    // The rule itself shows on its stage.
    expect(
      within(screen.getByTestId("run-stage-finance")).getByText(
        "On rejected, goes back to draft (at most 2 times)",
      ),
    ).toBeTruthy();
    const price = within(screen.getByTestId("round-price-1"));
    expect(price.getByText("Budget used up")).toBeTruthy();
    expect(price.getByRole("link", { name: "Open batch" }).getAttribute("href")).toBe(
      "/agents/a-ready?tab=batch&batchId=b-old",
    );
    expect(within(screen.getByTestId("run-stage-audit")).queryByText(/Earlier rounds/)).toBeNull();
  });

  it("shows no reason or decider the API left out", () => {
    show([
      stage({
        id: "finance",
        kind: "approval",
        status: "pending",
        round: 2,
        maxRounds: 3,
        history: [round({ status: "rejected", approvalId: "ap-old" })],
      }),
    ]);
    const finance = within(screen.getByTestId("round-finance-1"));
    expect(finance.getByText("Rejected")).toBeTruthy();
    expect(finance.queryByText(/Reason/)).toBeNull();
    expect(finance.queryByText(/by /)).toBeNull();
  });
});

describe("RunRounds", () => {
  it("names each repeat that sent the run back and its round", () => {
    render(<RunRounds rounds={{ finance: { round: 2, maxRounds: 3 } }} runStatus="running" />);
    expect(screen.getByText("finance sent the run back: round 2 of 3")).toBeTruthy();
  });

  it("shows nothing without repeats", () => {
    const { container } = render(<RunRounds rounds={{}} runStatus="running" />);
    expect(container.textContent).toBe("");
  });

  it("shows nothing once the run has ended", () => {
    const { container } = render(
      <RunRounds rounds={{ finance: { round: 2, maxRounds: 3 } }} runStatus="rejected" />,
    );
    expect(container.textContent).toBe("");
  });
});

describe("flowToYaml", () => {
  it("writes the spec as YAML, quoting what would read back as something else", () => {
    const yaml = flowToYaml({
      id: "offer",
      version: "1.0",
      trigger: { from_department_id: "d-sales", event: "lead.won" },
      stages: [
        {
          id: "check",
          after_all: ["a.completed", "b.completed"],
          condition: "$.stages.a.result.amount > 1000",
          handoff: { payload_map: {}, gate: "yes" },
          lines: [],
          note: "two\nlines",
          max: 3,
          optional: null,
        },
      ],
    });
    expect(yaml).toBe(
      [
        "id: offer",
        'version: "1.0"',
        "trigger:",
        "  from_department_id: d-sales",
        "  event: lead.won",
        "stages:",
        "  - id: check",
        "    after_all:",
        "      - a.completed",
        "      - b.completed",
        '    condition: "$.stages.a.result.amount > 1000"',
        "    handoff:",
        "      payload_map: {}",
        '      gate: "yes"',
        "    lines: []",
        '    note: "two\\nlines"',
        "    max: 3",
        "    optional: null",
      ].join("\n"),
    );
  });
});
