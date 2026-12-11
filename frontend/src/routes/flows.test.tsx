import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { toast } from "sonner";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CreateFlowDialog } from "@/components/flows/create-flow-dialog";
import { FlowRunStages, RunRounds, RunStatusBadge } from "@/components/flows/flow-run-stages";
import { api, ApiError, downloadFlowStageTable } from "@/lib/api";
import { flowToYaml } from "@/lib/collaboration";
import {
  flowRunsRefetchInterval,
  type FlowRunDTO,
  type FlowStageDTO,
  type FlowStageRoundDTO,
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

/** What `GET /flows/startable-agents` says this person may put in a stage. */
const startable = [
  { id: "a-ready", name: "Researcher" },
  { id: "a-writer", name: "Writer" },
];

/** The search and limit each `GET /flows/startable-agents` asked for. */
function startableQueries(): { q: string | null; limit: string | null }[] {
  return vi
    .mocked(api.get)
    .mock.calls.map(([p]) => String(p))
    .filter((p) => p.startsWith("/flows/startable-agents"))
    .map((p) => {
      const params = new URL(p, "http://t").searchParams;
      return { q: params.get("q"), limit: params.get("limit") };
    });
}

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
    if (path.startsWith("/flows/startable-agents")) {
      const q = (new URL(path, "http://t").searchParams.get("q") ?? "").toLowerCase();
      return startable.filter((a) => a.name.toLowerCase().includes(q));
    }
    throw new Error(`unexpected GET ${path}`);
  });
});

function fillBasics() {
  fireEvent.change(screen.getByLabelText("Flow name"), { target: { value: "Lead check" } });
  fireEvent.change(screen.getByLabelText("From department"), { target: { value: "d-sales" } });
}

function setKind(stage: number, kind: "Handoff" | "Agent" | "Approval" | "For each item") {
  const select = screen.getByLabelText(`Stage ${stage} kind`);
  const option = within(select).getByRole("option", { name: kind }) as HTMLOptionElement;
  fireEvent.change(select, { target: { value: option.value } });
}

describe("CreateFlowDialog: agent and approval stages", () => {
  it("offers only the agents the server says a stage may run", async () => {
    openDialog();
    // Not asked before there is an agent stage.
    expect(startableQueries()).toEqual([]);
    setKind(1, "Agent");
    const picker = screen.getByLabelText("Stage 1 agent");
    await waitFor(() => expect(within(picker).getByRole("option", { name: "Researcher" })));
    const names = within(picker)
      .getAllByRole("option")
      .map((o) => o.textContent);
    expect(names).toEqual(["Select…", "Researcher", "Writer"]);
    // The first page only, searched on the server.
    expect(startableQueries()).toEqual([{ q: "", limit: "50" }]);
    // One request, no per-agent fan-out.
    expect(vi.mocked(api.get).mock.calls.every(([p]) => !String(p).includes("/batches"))).toBe(
      true,
    );
    expect(screen.getByLabelText("Stage 1 instruction")).toBeTruthy();
    expect(screen.getByLabelText("Result field 1 name")).toBeTruthy();
  });

  it("searches the agents on the server as one types, debounced", async () => {
    openDialog();
    setKind(1, "Agent");
    const picker = screen.getByLabelText("Stage 1 agent");
    await waitFor(() => within(picker).getByRole("option", { name: "Writer" }));
    const search = screen.getByLabelText("Stage 1 agent search");
    fireEvent.change(search, { target: { value: "w" } });
    fireEvent.change(search, { target: { value: "wri" } });
    await waitFor(() =>
      expect(
        within(picker)
          .getAllByRole("option")
          .map((o) => o.textContent),
      ).toEqual(["Select…", "Writer"]),
    );
    // Only the settled text reached the server, never each keystroke.
    expect(startableQueries()).toEqual([
      { q: "", limit: "50" },
      { q: "wri", limit: "50" },
    ]);
  });

  it("keeps the chosen agent's name when a search no longer finds it", async () => {
    openDialog();
    setKind(1, "Agent");
    const picker = screen.getByLabelText("Stage 1 agent") as HTMLSelectElement;
    await waitFor(() => within(picker).getByRole("option", { name: "Researcher" }));
    fireEvent.change(picker, { target: { value: "a-ready" } });
    fireEvent.change(screen.getByLabelText("Stage 1 agent search"), {
      target: { value: "wri" },
    });
    await waitFor(() => within(picker).getByRole("option", { name: "Writer" }));
    expect(picker.value).toBe("a-ready");
    expect(
      within(picker)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["Select…", "Researcher", "Writer"]);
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

  it("lets an agent stage return a list and publishes its item fields", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "Lead check" });
    openDialog();
    fillBasics();
    setKind(1, "Agent");
    fireEvent.change(screen.getByLabelText("Stage 1 id"), { target: { value: "assess" } });
    const picker = screen.getByLabelText("Stage 1 agent");
    await waitFor(() => within(picker).getByRole("option", { name: "Researcher" }));
    fireEvent.change(picker, { target: { value: "a-ready" } });
    fireEvent.change(screen.getByLabelText("Stage 1 instruction"), {
      target: { value: "List the lines" },
    });
    fireEvent.change(screen.getByLabelText("Result field 1 name"), {
      target: { value: "positions" },
    });
    fireEvent.change(screen.getByLabelText("Result field 1 type"), { target: { value: "list" } });
    fireEvent.change(screen.getByLabelText("Result field 1, item field 1 name"), {
      target: { value: "a.b" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Publish flow" }));
    expect(api.post).not.toHaveBeenCalled();
    expect(vi.mocked(toast.error).mock.calls.at(-1)?.[0]).toContain("'.'");

    fireEvent.change(screen.getByLabelText("Result field 1, item field 1 name"), {
      target: { value: "article" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Publish flow" }));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const body = vi.mocked(api.post).mock.calls[0][1] as { spec: Record<string, unknown> };
    expect(body.spec).toMatchObject({
      stages: [
        {
          agent: {
            result_fields: [
              {
                name: "positions",
                type: "list",
                item_fields: [{ name: "article", description: "", type: "string" }],
              },
            ],
          },
        },
      ],
    });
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

  it("puts placeholders into an approval's title when the title has the focus", () => {
    openDialog();
    setKind(1, "Approval");
    const title = screen.getByLabelText("Stage 1 title") as HTMLInputElement;
    fireEvent.focus(title);
    fireEvent.change(screen.getByLabelText("Stage 1 start data field"), {
      target: { value: "customer" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Insert" }));
    expect(title.value).toBe("{{customer}}");
    expect((screen.getByLabelText("Stage 1 detail") as HTMLTextAreaElement).value).toBe("");
  });

  it("writes a condition from start data and earlier results and publishes it", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "Lead check" });
    openDialog();
    fillBasics();
    setKind(1, "Agent");
    fireEvent.change(screen.getByLabelText("Stage 1 id"), { target: { value: "research" } });
    const picker = screen.getByLabelText("Stage 1 agent");
    await waitFor(() => within(picker).getByRole("option", { name: "Researcher" }));
    fireEvent.change(picker, { target: { value: "a-ready" } });
    fireEvent.change(screen.getByLabelText("Stage 1 instruction"), { target: { value: "Rate" } });
    fireEvent.change(screen.getByLabelText("Result field 1 name"), { target: { value: "score" } });
    fireEvent.click(screen.getByRole("button", { name: "Add stage" }));
    setKind(2, "Approval");
    fireEvent.change(screen.getByLabelText("Stage 2 department"), {
      target: { value: "d-finance" },
    });
    fireEvent.change(screen.getByLabelText("Stage 2 title"), { target: { value: "Go?" } });

    const second = screen.getByTestId("stage-2");
    const condition = screen.getByLabelText("Stage 2 condition") as HTMLInputElement;
    fireEvent.click(within(second).getByRole("button", { name: "$.stages.research.result.score" }));
    expect(condition.value).toBe("$.stages.research.result.score");
    fireEvent.change(condition, { target: { value: condition.value + " > " } });
    fireEvent.change(within(second).getByLabelText("Stage 2 condition start data field"), {
      target: { value: "budget_eur" },
    });
    fireEvent.click(within(second).getByRole("button", { name: "Insert into condition" }));
    expect(condition.value).toBe("$.stages.research.result.score > $.budget_eur");

    fireEvent.click(screen.getByRole("button", { name: "Publish flow" }));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const body = vi.mocked(api.post).mock.calls[0][1] as {
      spec: { stages: Record<string, unknown>[] };
    };
    expect(body.spec.stages[1].condition).toBe("$.stages.research.result.score > $.budget_eur");
    // An empty condition is left out.
    expect(body.spec.stages[0]).not.toHaveProperty("condition");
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
      if (path === "/flow-runs") return [run];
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
      if (path === "/flow-runs") return [];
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
      if (path === "/flow-runs") return [run];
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
      if (path === "/flow-runs") return runs;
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

describe("flowRunsRefetchInterval", () => {
  it("polls every 5 seconds while a run is running, otherwise not", () => {
    const run = (status: FlowRunDTO["status"]) => ({ status }) as FlowRunDTO;
    expect(flowRunsRefetchInterval([run("completed"), run("running")])).toBe(5000);
    expect(flowRunsRefetchInterval([run("completed"), run("rejected")])).toBe(false);
    expect(flowRunsRefetchInterval(undefined)).toBe(false);
  });
});

describe("CreateFlowDialog: for-each stages", () => {
  /** Stage 1: agent `assess` returning a list `positions` of {article}. */
  async function listStage() {
    setKind(1, "Agent");
    fireEvent.change(screen.getByLabelText("Stage 1 id"), { target: { value: "assess" } });
    const picker = screen.getByLabelText("Stage 1 agent");
    await waitFor(() => within(picker).getByRole("option", { name: "Researcher" }));
    fireEvent.change(picker, { target: { value: "a-ready" } });
    fireEvent.change(screen.getByLabelText("Stage 1 instruction"), {
      target: { value: "List the lines" },
    });
    const first = screen.getByTestId("stage-1");
    fireEvent.change(within(first).getByLabelText("Result field 1 name"), {
      target: { value: "positions" },
    });
    fireEvent.change(within(first).getByLabelText("Result field 1 type"), {
      target: { value: "list" },
    });
    fireEvent.change(within(first).getByLabelText("Result field 1, item field 1 name"), {
      target: { value: "article" },
    });
    fireEvent.click(within(first).getByRole("button", { name: "Add field" }));
    fireEvent.change(within(first).getByLabelText("Result field 2 name"), {
      target: { value: "summary" },
    });
  }

  it("authors a for-each stage over an earlier list and publishes it", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "Lead check" });
    openDialog();
    fillBasics();
    await listStage();
    fireEvent.click(screen.getByRole("button", { name: "Add stage" }));
    setKind(2, "For each item");
    const second = screen.getByTestId("stage-2");
    fireEvent.change(screen.getByLabelText("Stage 2 id"), { target: { value: "price" } });

    const picker = screen.getByLabelText("Stage 2 agent");
    await waitFor(() => within(picker).getByRole("option", { name: "Writer" }));
    fireEvent.change(picker, { target: { value: "a-writer" } });

    // Only the list field of the earlier stage, and start data.
    const items = screen.getByLabelText("Stage 2 items");
    expect(
      within(items)
        .getAllByRole("option")
        .map((o) => (o as HTMLOptionElement).value),
    ).toEqual(["", "stages.assess.result.positions", "__start__"]);
    fireEvent.change(items, { target: { value: "stages.assess.result.positions" } });

    // The item chips follow the chosen source.
    fireEvent.click(within(second).getByRole("button", { name: "{{item.article}}" }));
    const instruction = screen.getByLabelText("Stage 2 instruction") as HTMLTextAreaElement;
    expect(instruction.value).toBe("{{item.article}}");
    // The list type is not offered for a for-each stage's own fields.
    const type = within(second).getByLabelText("Result field 1 type");
    expect(within(type).queryByRole("option", { name: /list/i })).toBeNull();
    fireEvent.change(within(second).getByLabelText("Result field 1 name"), {
      target: { value: "price" },
    });
    fireEvent.change(screen.getByLabelText("Stage 2 retries"), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText("Stage 2 time limit (minutes)"), {
      target: { value: "30" },
    });
    const tokens = screen.getByLabelText("Stage 2 max tokens per item") as HTMLInputElement;
    // Empty shows the default, which the server applies.
    expect(tokens.placeholder).toBe("400000");
    fireEvent.change(tokens, { target: { value: "250000" } });

    // Not yet waiting for its source: refused before the server is asked.
    fireEvent.click(screen.getByRole("button", { name: "Publish flow" }));
    expect(api.post).not.toHaveBeenCalled();
    expect(vi.mocked(toast.error).mock.calls.at(-1)?.[0]).toContain("wait for 'assess'");

    fireEvent.click(within(second).getByRole("checkbox", { name: "assess.completed" }));
    fireEvent.click(screen.getByRole("button", { name: "Publish flow" }));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const body = vi.mocked(api.post).mock.calls[0][1] as { spec: { stages: unknown[] } };
    expect(body.spec.stages[1]).toEqual({
      id: "price",
      kind: "for_each",
      after: "assess.completed",
      for_each: {
        agent_id: "a-writer",
        items: "stages.assess.result.positions",
        instruction: "{{item.article}}",
        result_fields: [{ name: "price", description: "", type: "string" }],
        retries: 2,
        max_tokens_per_item: 250000,
        timeout_minutes: 30,
      },
    });
  });

  it("shows a source since renamed as a stale, unselectable choice", async () => {
    openDialog();
    await listStage();
    fireEvent.click(screen.getByRole("button", { name: "Add stage" }));
    setKind(2, "For each item");
    const items = screen.getByLabelText("Stage 2 items") as HTMLSelectElement;
    fireEvent.change(items, { target: { value: "stages.assess.result.positions" } });
    fireEvent.change(screen.getByLabelText("Stage 1 id"), { target: { value: "check" } });
    const stale = within(items).getByRole("option", {
      name: "stages.assess.result.positions (no longer a list)",
    }) as HTMLOptionElement;
    expect(stale.disabled).toBe(true);
    expect(items.value).toBe("stages.assess.result.positions");
    expect(within(items).getByRole("option", { name: "stages.check.result.positions" }));
  });

  it("runs over a start data field and offers {{item}}", () => {
    openDialog();
    setKind(1, "For each item");
    const stage1 = screen.getByTestId("stage-1");
    fireEvent.change(screen.getByLabelText("Stage 1 items"), { target: { value: "__start__" } });
    fireEvent.change(screen.getByLabelText("Stage 1 items start data field"), {
      target: { value: "lines" },
    });
    fireEvent.click(within(stage1).getByRole("button", { name: "{{item}}" }));
    expect((screen.getByLabelText("Stage 1 instruction") as HTMLTextAreaElement).value).toBe(
      "{{item}}",
    );
    expect(within(stage1).queryByRole("button", { name: /\{\{item\./ })).toBeNull();
  });

  it("offers a for-each stage's counts to later conditions and texts", async () => {
    openDialog();
    setKind(1, "For each item");
    fireEvent.change(screen.getByLabelText("Stage 1 id"), { target: { value: "fe" } });
    fireEvent.click(screen.getByRole("button", { name: "Add stage" }));
    setKind(2, "Agent");
    const second = screen.getByTestId("stage-2");
    for (const f of ["done", "failed", "total", "rows"]) {
      expect(within(second).getByRole("button", { name: `{{stages.fe.result.${f}}}` }));
    }
    expect(within(second).getByRole("button", { name: "$.stages.fe.result.failed" }));
    expect(within(second).queryByRole("button", { name: "$.stages.fe.result.rows" })).toBeNull();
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
      if (path === "/flow-runs") return [];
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
      if (path === "/flow-runs") return [];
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

describe("CreateFlowDialog: repeats", () => {
  /** draft (agent) -> finance (approval, after draft.completed); audit
   *  (agent) starts with the run. */
  function threeStages() {
    openDialog();
    setKind(1, "Agent");
    fireEvent.change(screen.getByLabelText("Stage 1 id"), { target: { value: "draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Add stage" }));
    setKind(2, "Approval");
    fireEvent.change(screen.getByLabelText("Stage 2 id"), { target: { value: "finance" } });
    fireEvent.click(
      within(screen.getByTestId("stage-2")).getByRole("checkbox", { name: "draft.completed" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Add stage" }));
    setKind(3, "Agent");
    fireEvent.change(screen.getByLabelText("Stage 3 id"), { target: { value: "audit" } });
  }
  const options = (label: string) =>
    within(screen.getByLabelText(label))
      .getAllByRole("option")
      .map((o) => (o as HTMLOptionElement).value);
  const chip = (n: number, path: string) =>
    within(screen.getByTestId(`stage-${n}`)).queryByRole("button", { name: `{{${path}}}` });

  it("offers going back only where an earlier stage runs before, on its outcomes", () => {
    threeStages();
    // Nothing runs before draft or audit: no repeat to offer there.
    expect(screen.queryByLabelText("Stage 1 go back")).toBeNull();
    expect(screen.queryByLabelText("Stage 3 go back")).toBeNull();
    expect(screen.queryByLabelText("Stage 2 go back to")).toBeNull();
    fireEvent.click(screen.getByLabelText("Stage 2 go back"));
    expect(screen.getByText("Go back on…")).toBeTruthy();
    expect(options("Stage 2 go back to")).toEqual(["draft"]);
    expect(options("Stage 2 go back when")).toEqual(["approved", "rejected"]);
    expect((screen.getByLabelText("Stage 2 go back when") as HTMLSelectElement).value).toBe(
      "rejected",
    );
    const max = screen.getByLabelText("Stage 2 go back at most (times)") as HTMLInputElement;
    expect([max.value, max.min, max.max]).toEqual(["3", "1", "5"]);
  });

  it("offers the {{repeat.*}} chips only to stages inside the round set", () => {
    threeStages();
    expect(chip(1, "repeat.reason")).toBeNull();
    fireEvent.click(screen.getByLabelText("Stage 2 go back"));
    for (const path of ["repeat.reason", "repeat.round", "repeat.previous"]) {
      expect(chip(1, path)).toBeTruthy();
      expect(chip(2, path)).toBeTruthy();
      expect(chip(3, path)).toBeNull();
    }
    fireEvent.click(chip(1, "repeat.reason")!);
    expect((screen.getByLabelText("Stage 1 instruction") as HTMLTextAreaElement).value).toBe(
      "{{repeat.reason}}",
    );
    // Turned off again: no round set, no chips.
    fireEvent.click(screen.getByLabelText("Stage 2 go back"));
    expect(chip(1, "repeat.reason")).toBeNull();
  });

  it("publishes the rule on its stage only", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "Lead check" });
    threeStages();
    fillBasics();
    for (const n of [1, 3]) {
      const picker = screen.getByLabelText(`Stage ${n} agent`);
      await waitFor(() => within(picker).getByRole("option", { name: "Researcher" }));
      fireEvent.change(picker, { target: { value: "a-ready" } });
      fireEvent.change(screen.getByLabelText(`Stage ${n} instruction`), {
        target: { value: "Write" },
      });
      fireEvent.change(
        within(screen.getByTestId(`stage-${n}`)).getByLabelText("Result field 1 name"),
        {
          target: { value: "text" },
        },
      );
    }
    fireEvent.change(screen.getByLabelText("Stage 2 department"), {
      target: { value: "d-finance" },
    });
    fireEvent.change(screen.getByLabelText("Stage 2 title"), { target: { value: "Go?" } });
    fireEvent.click(screen.getByLabelText("Stage 2 go back"));
    fireEvent.change(screen.getByLabelText("Stage 2 go back at most (times)"), {
      target: { value: "2" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Publish flow" }));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const [, body] = vi.mocked(api.post).mock.calls[0] as [string, { spec: { stages: object[] } }];
    expect(body.spec.stages[1]).toMatchObject({
      id: "finance",
      repeat: { back_to: "draft", when: "rejected", max: 2 },
    });
    expect(body.spec.stages[0]).not.toHaveProperty("repeat");
    expect(body.spec.stages[2]).not.toHaveProperty("repeat");
  });

  it("holds the publish when a kind change leaves the repeat without its edge", () => {
    threeStages();
    fireEvent.click(screen.getByLabelText("Stage 2 go back"));
    expect(chip(2, "repeat.reason")).toBeTruthy();
    const publish = screen.getByRole("button", { name: "Publish flow" }) as HTMLButtonElement;
    expect(publish.disabled).toBe(false);
    // draft.completed stays ticked, but an approval never ends completed.
    setKind(1, "Approval");
    const message =
      "Go back only to a stage this one waits for (Starts after), directly or through others.";
    expect(within(screen.getByTestId("stage-2")).getByText(message)).toBeTruthy();
    expect(screen.getByTestId("repeat-problems").textContent).toContain("Stage 2: go back only");
    expect(publish.disabled).toBe(true);
    expect(chip(2, "repeat.reason")).toBeNull();
    // Ticking the outcome it has now repairs it.
    fireEvent.click(
      within(screen.getByTestId("stage-2")).getByRole("checkbox", { name: "draft.approved" }),
    );
    expect(publish.disabled).toBe(false);
    expect(chip(2, "repeat.reason")).toBeTruthy();
  });

  it("refuses a max outside 1 to 5 before publishing", () => {
    threeStages();
    fireEvent.click(screen.getByLabelText("Stage 2 go back"));
    fireEvent.change(screen.getByLabelText("Stage 2 go back at most (times)"), {
      target: { value: "9" },
    });
    expect(screen.getByText("Go back 1 to 5 times.")).toBeTruthy();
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
