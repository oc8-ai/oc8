import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { specToDraft } from "@/components/flows/flow-draft";
import { FlowGraphView } from "@/components/flows/flow-graph-view";
import type { FlowRunDTO, FlowStageDTO } from "@/lib/hooks";

const names = {
  department: (id: string) => ({ "d-finance": "Finance", "d-ops": "Operations" })[id] ?? id,
  agent: (id: string) => ({ "a-ready": "Researcher" })[id] ?? id,
};

/** An agent drafts, finance approves or sends it back, ops get the handoff. */
const spec = {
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
    {
      id: "deliver",
      kind: "handoff",
      after: "finance.approved",
      handoff: { type: "order", to_department_id: "d-ops" },
    },
  ],
};

const runStage = (over: Partial<FlowStageDTO>): FlowStageDTO => ({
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

const run = (stages: FlowStageDTO[], over: Partial<FlowRunDTO> = {}): FlowRunDTO => ({
  id: "run-1",
  flowVersionId: "v1",
  flowId: "f1",
  status: "running",
  currentStages: [],
  context: {},
  stages,
  ...over,
});

/** The node of a stage, once the lazy canvas has loaded. */
const node = (id: string) => screen.findByTestId(`graph-stage-${id}`);

describe("FlowGraphView", () => {
  it("names a stage by its title, and by its id without one", async () => {
    const titled = {
      ...spec,
      stages: [{ ...spec.stages[0], title: "Write the draft" }, ...spec.stages.slice(1)],
    };
    render(<FlowGraphView draft={specToDraft(titled)} layout={null} names={names} />);
    const draft = await node("draft");
    expect(within(draft).getByText("Write the draft")).toBeTruthy();
    expect(within(draft).queryByText("draft")).toBeNull();
    expect(within(await node("finance")).getByText("finance")).toBeTruthy();
    expect(draft.closest(".react-flow__node")?.getAttribute("aria-label")).toMatch(
      /^Write the draft, Agent/,
    );
  });

  it("draws a spec's stages and their edges, the repeat dashed with its max", async () => {
    render(<FlowGraphView draft={specToDraft(spec)} layout={null} names={names} />);
    const draft = await node("draft");
    expect(within(draft).getByText("Agent")).toBeTruthy();
    expect(within(draft).getByText("Researcher")).toBeTruthy();
    const finance = await node("finance");
    expect(within(finance).getByText("Approval")).toBeTruthy();
    expect(within(finance).getByText("Finance")).toBeTruthy();
    // One labelled handle per outcome.
    for (const outcome of ["approved", "rejected", "skipped"]) {
      expect(within(finance).getByTestId(`graph-outcome-finance-${outcome}`).textContent).toBe(
        outcome,
      );
    }
    expect(within(await node("deliver")).getByText("Operations")).toBeTruthy();

    const labels = await screen.findAllByTestId("graph-edge-label");
    const edges = labels.map((l) => [l.dataset.kind, l.textContent]).sort();
    expect(edges).toEqual([
      ["after", "approved"],
      ["after", "completed"],
      ["repeat", "rejected · ↻ max 2"],
    ]);
    // Only the repeat is dashed.
    const dashed = [...document.querySelectorAll<SVGPathElement>(".react-flow__edge-path")].filter(
      (p) => p.style.strokeDasharray,
    );
    expect(dashed).toHaveLength(1);
  });

  it("draws a repeat on an outcome the stage lacks as a problem edge", async () => {
    const draft = specToDraft(spec);
    // Its kind changed: an approval never fails.
    draft.stages[1].repeat = { backTo: "draft", when: "failed", max: 2 };
    render(<FlowGraphView draft={draft} layout={null} names={names} />);
    const finance = await node("finance");
    const handle = within(finance).getByTestId("graph-outcome-finance-failed");
    expect(handle.dataset.problem).toBe("true");
    const labels = await screen.findAllByTestId("graph-edge-label");
    const invalid = labels.find((l) => l.dataset.kind === "repeat_invalid");
    expect(invalid?.textContent).toBe("failed · ↻ max 2");
    expect(invalid?.getAttribute("title")).toMatch(/cannot end/);
  });

  it("puts a stage at its saved position and the rest where the layout puts them", async () => {
    render(
      <FlowGraphView
        draft={specToDraft(spec)}
        layout={{ finance: { x: 500, y: 40 } }}
        names={names}
      />,
    );
    const finance = (await node("finance")).closest(".react-flow__node") as HTMLElement;
    expect(finance.style.transform).toMatch(/translate\(500px, ?40px\)/);
    const draft = (await node("draft")).closest(".react-flow__node") as HTMLElement;
    expect(draft.style.transform).not.toMatch(/translate\(500px, ?40px\)/);
  });

  it("says whether a stage waiting for two outcomes waits for all or any", async () => {
    const draft = specToDraft({
      ...spec,
      stages: [
        ...spec.stages,
        { id: "audit", kind: "handoff", after_all: ["draft.failed", "finance.rejected"] },
      ],
    });
    render(<FlowGraphView draft={draft} layout={null} names={names} />);
    expect(within(await node("audit")).getByTestId("graph-stage-join").textContent).toBe(
      "after all",
    );
    expect(within(await node("deliver")).queryByTestId("graph-stage-join")).toBeNull();
    // Read-only: nothing to switch.
    expect(within(await node("audit")).queryByRole("button")).toBeNull();
  });

  it("marks a stage with its problems", async () => {
    render(
      <FlowGraphView
        draft={specToDraft(spec)}
        layout={null}
        names={names}
        problems={{ deliver: ["Operations does not declare intake order"] }}
      />,
    );
    const badge = within(await node("deliver")).getByTestId("graph-stage-problems");
    expect(badge.getAttribute("title")).toBe("Operations does not declare intake order");
    expect(within(await node("draft")).queryByTestId("graph-stage-problems")).toBeNull();
  });

  it("colours a run's stages by status and shows a repeated stage's round", async () => {
    const r = run([
      runStage({ id: "draft", kind: "agent", agentId: "a-ready", status: "completed" }),
      runStage({
        id: "finance",
        kind: "approval",
        after: "draft.completed",
        status: "waiting",
        round: 2,
        maxRounds: 3,
        repeat: { backTo: "draft", when: "rejected", max: 2 },
      }),
      runStage({ id: "deliver", after: "finance.approved" }),
    ]);
    render(<FlowGraphView draft={specToDraft(spec)} layout={null} run={r} names={names} />);
    const draft = await node("draft");
    expect(draft.dataset.status).toBe("completed");
    expect(within(draft).getByText("Completed")).toBeTruthy();
    const finance = await node("finance");
    expect(finance.dataset.status).toBe("waiting");
    expect(within(finance).getByText("Waiting")).toBeTruthy();
    expect(within(finance).getByText("Round 2 of 3")).toBeTruthy();
    expect((await node("deliver")).dataset.status).toBe("pending");
  });

  it("says a stage never reached once the run is over", async () => {
    const r = run(
      [
        runStage({ id: "draft", kind: "agent", status: "failed" }),
        runStage({ id: "deliver", after: "draft.completed" }),
      ],
      { status: "failed" },
    );
    render(<FlowGraphView draft={specToDraft(spec)} layout={null} run={r} names={names} />);
    expect(within(await node("deliver")).getByText("Not reached")).toBeTruthy();
  });

  it("opens a stage when its node is clicked", async () => {
    const onSelectStage = vi.fn();
    const r = run([
      runStage({ id: "draft", kind: "agent", status: "completed" }),
      runStage({ id: "deliver", after: "draft.completed" }),
    ]);
    render(
      <FlowGraphView
        draft={specToDraft(spec)}
        layout={null}
        run={r}
        names={names}
        onSelectStage={onSelectStage}
      />,
    );
    fireEvent.click(await node("deliver"));
    expect(onSelectStage).toHaveBeenCalledWith("deliver");
  });

  it("keeps its edges while a polled run changes status", async () => {
    const stages = (status: FlowStageDTO["status"]) => [
      runStage({ id: "draft", kind: "agent", status: "completed" }),
      runStage({ id: "deliver", after: "draft.completed", status }),
    ];
    const draft = specToDraft(spec);
    const { rerender } = render(
      <FlowGraphView draft={draft} layout={null} run={run(stages("pending"))} names={names} />,
    );
    expect(await screen.findAllByTestId("graph-edge-label")).toHaveLength(1);
    rerender(
      <FlowGraphView draft={draft} layout={null} run={run(stages("running"))} names={names} />,
    );
    // Right away: no new measuring pass may be needed to draw them again.
    expect(screen.getByTestId("graph-stage-deliver").dataset.status).toBe("running");
    expect(screen.getAllByTestId("graph-edge-label")).toHaveLength(1);
  });

  it("names each stage for assistive tech and opens one from the keyboard", async () => {
    const onSelectStage = vi.fn();
    const r = run([
      runStage({ id: "draft", kind: "agent", status: "completed" }),
      runStage({ id: "deliver", after: "draft.completed", status: "running" }),
    ]);
    render(
      <FlowGraphView
        draft={specToDraft(spec)}
        layout={null}
        run={r}
        names={names}
        onSelectStage={onSelectStage}
      />,
    );
    const deliver = (await node("deliver")).closest(".react-flow__node") as HTMLElement;
    expect(deliver.getAttribute("aria-label")).toBe("deliver, Handoff, Running");
    expect(deliver.tabIndex).toBe(0);
    expect(screen.getByRole("group", { name: "The run's stages as a diagram" })).toBeTruthy();
    deliver.focus();
    fireEvent.keyDown(deliver, { key: "Enter" });
    expect(onSelectStage).toHaveBeenLastCalledWith("deliver");
    const draft = (await node("draft")).closest(".react-flow__node") as HTMLElement;
    fireEvent.keyDown(draft, { key: " " });
    expect(onSelectStage).toHaveBeenLastCalledWith("draft");
    fireEvent.keyDown(draft, { key: "a" });
    expect(onSelectStage).toHaveBeenCalledTimes(2);
  });

  it("draws an old run from its own stages, not the current spec", async () => {
    // The run ran an older version: other stages, other edges.
    const r = run(
      [
        runStage({ id: "intake", status: "completed" }),
        runStage({ id: "review", kind: "approval", after: "intake.completed", status: "running" }),
      ],
      { layout: { review: { x: 700, y: 300 }, finance: { x: 0, y: 0 } } },
    );
    render(<FlowGraphView draft={specToDraft(spec)} layout={null} run={r} names={names} />);
    expect(await node("intake")).toBeTruthy();
    const review = (await node("review")).closest(".react-flow__node") as HTMLElement;
    expect(review.style.transform).toMatch(/translate\(700px, ?300px\)/);
    expect(screen.queryByTestId("graph-stage-draft")).toBeNull();
    expect(screen.queryByTestId("graph-stage-finance")).toBeNull();
    const labels = await screen.findAllByTestId("graph-edge-label");
    expect(labels.map((l) => l.textContent)).toEqual(["completed"]);
  });
});
