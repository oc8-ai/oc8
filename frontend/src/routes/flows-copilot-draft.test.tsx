// A Copilot flow draft opened in the editor (`?draft=`): loaded as
// unpublished changes over the new or current flow, the stale and
// local-draft rules, the URL param dropped, and what a missing, expired or
// forbidden draft, or one for another flow, shows instead.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { FLOW_DRAFT_SCHEMA, flowDraftKey } from "@/components/flows/flow-local-draft";
import { editorDraftFromSpec } from "@/components/flows/use-flow-editor";
import { LOCAL_DRAFT_DELAY_MS } from "@/components/flows/use-flow-publish";
import { api, ApiError } from "@/lib/api";
import { allowFlowDrafts } from "@/lib/flow-draft-storage";

const { navigate, blocker } = vi.hoisted(() => ({ navigate: vi.fn(), blocker: vi.fn() }));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    createFileRoute: () => (opts: unknown) => opts,
    useNavigate: () => navigate,
    useBlocker: (opts: unknown) => blocker(opts),
    Link: ({ children, className }: { children: ReactNode; className?: string }) => (
      <a className={className}>{children}</a>
    ),
  };
});
vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  };
});

const flowSpec = {
  id: "offer",
  version: "1.0.0",
  trigger: { from_department_id: "d-sales", event: "work.requested" },
  stages: [
    {
      id: "draft",
      kind: "handoff",
      handoff: { type: "lead", to_department_id: "d-finance", gate: "auto" },
    },
    {
      id: "finance",
      kind: "approval",
      after: "draft.completed",
      approval: { department_id: "d-finance", title: "Check" },
    },
  ],
};

const flow = {
  id: "f1",
  name: "offer",
  mayManage: true,
  semver: "1.0.0",
  versionId: "v1",
  versionCount: 1,
  spec: flowSpec,
  runCount: 0,
  layout: { draft: { x: 0, y: 0 }, finance: { x: 640, y: 320 } },
};

/** The current flow with a legal approval after finance. */
const editSpec = {
  ...flowSpec,
  stages: [
    ...flowSpec.stages,
    {
      id: "legal",
      kind: "approval",
      title: "Legal",
      after: "finance.completed",
      approval: { department_id: "d-finance", title: "Legal check" },
    },
  ],
};

/** A new flow: intake (placed), then a review nobody placed. */
const newSpec = {
  id: "quote",
  version: "1.0.0",
  trigger: { from_department_id: "d-sales", event: "work.requested" },
  stages: [
    {
      id: "intake",
      kind: "handoff",
      title: "Intake",
      handoff: { type: "lead", to_department_id: "d-finance", gate: "auto" },
    },
    {
      id: "review",
      kind: "approval",
      title: "Review",
      after: "intake.completed",
      approval: { department_id: "d-finance", title: "Review it" },
    },
  ],
};

let drafts: Record<string, unknown>;

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  localStorage.clear();
  allowFlowDrafts();
  navigate.mockReset();
  blocker.mockReset();
  drafts = {};
  vi.mocked(api.post).mockReset();
  vi.mocked(api.get).mockReset();
  vi.mocked(api.get).mockImplementation(async (path: string) => {
    if (path === "/governance") return { callerPermissions: ["flow:view", "flow:manage"] };
    if (path === "/me") return { tenantId: "t1", subject: "u1" };
    if (path === "/flows") return [flow];
    if (path.startsWith("/flow-runs?")) return [];
    if (path.startsWith("/copilot/flow-drafts/")) {
      const answer = drafts[path.slice("/copilot/flow-drafts/".length)];
      if (answer instanceof Error) throw answer;
      if (answer === undefined) throw new ApiError("flow draft not found", 404);
      return answer;
    }
    if (path.startsWith("/departments?"))
      return {
        items: [
          { id: "d-finance", name: "Finance" },
          { id: "d-sales", name: "Sales" },
        ],
        totalCount: 2,
      };
    if (path.startsWith("/agents?")) return { items: [], totalCount: 0 };
    return {};
  });
});

const lastBlocker = () => blocker.mock.calls.at(-1)![0] as { disabled: boolean };
const position = (id: string) =>
  (screen.getByTestId(`graph-stage-${id}`).closest(".react-flow__node") as HTMLElement).style
    .transform;

describe("a Copilot flow draft in the editor", () => {
  it("opens a new flow's draft as unpublished changes, placing what has no position", async () => {
    drafts.d1 = { id: "d1", spec: newSpec, layout: { intake: { x: 5, y: 7 } } };
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage draftId="d1" />, { wrapper });
    expect(await screen.findByTestId("graph-stage-review")).toBeTruthy();
    expect(position("intake")).toMatch(/translate\(5px, ?7px\)/);
    expect(position("review")).toMatch(/translate\(/);
    expect(position("review")).not.toMatch(/translate\(5px, ?7px\)/);
    await waitFor(() => expect(lastBlocker().disabled).toBe(false));
    // One undo: back to the empty new flow.
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(screen.queryByTestId("graph-stage-review")).toBeNull());
    expect(screen.queryByTestId("graph-stage-intake")).toBeNull();
    await waitFor(() => expect(lastBlocker().disabled).toBe(true));
  });

  it("drops ?draft from the address once it is loaded", async () => {
    drafts.d1 = { id: "d1", spec: newSpec };
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage draftId="d1" />, { wrapper });
    await screen.findByTestId("graph-stage-review");
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith({
        to: "/flows/new",
        search: {},
        replace: true,
        ignoreBlocker: true,
      }),
    );
    // The local draft takes over on a reload.
    const key = flowDraftKey("t1", "u1", null)!;
    await waitFor(() => expect(localStorage.getItem(key)).toContain("review"));
  });

  it("opens an edit over the current version, which one undo returns to", async () => {
    drafts.d2 = { id: "d2", spec: editSpec, flowId: "f1", baseSemver: "1.0.0" };
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" draftId="d2" />, { wrapper });
    expect(await screen.findByTestId("graph-stage-legal")).toBeTruthy();
    // The stages the flow had keep their saved place.
    expect(position("finance")).toMatch(/translate\(640px, ?320px\)/);
    expect(screen.queryByText(/Oscar draft was made on version/)).toBeNull();
    await waitFor(() => expect(lastBlocker().disabled).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(screen.queryByTestId("graph-stage-legal")).toBeNull());
    expect(screen.getByTestId("graph-stage-finance")).toBeTruthy();
    await waitFor(() => expect(lastBlocker().disabled).toBe(true));
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith({
        to: "/flows/$flowId/edit",
        params: { flowId: "f1" },
        search: {},
        replace: true,
        ignoreBlocker: true,
      }),
    );
  });

  it("says when the flow moved on since the draft was made", async () => {
    drafts.d2 = { id: "d2", spec: editSpec, flowId: "f1", baseSemver: "0.9.0" };
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" draftId="d2" />, { wrapper });
    expect(await screen.findByTestId("graph-stage-legal")).toBeTruthy();
    expect(
      screen.getByText(
        "This Oscar draft was made on version 0.9.0; the flow is now at version 1.0.0. Publishing it replaces what changed since.",
      ),
    ).toBeTruthy();
  });

  describe("with unsaved changes kept in this browser", () => {
    const key = flowDraftKey("t1", "u1", "f1")!;
    beforeEach(() => {
      const kept = editorDraftFromSpec(flowSpec, null);
      localStorage.setItem(
        key,
        JSON.stringify({
          schema: FLOW_DRAFT_SCHEMA,
          draft: { ...kept, layout: undefined, event: "kept.event" },
          layout: kept.layout,
          baseSemver: "1.0.0",
        }),
      );
      drafts.d2 = { id: "d2", spec: editSpec, flowId: "f1", baseSemver: "1.0.0" };
    });

    it("asks which to open and overwrites neither meanwhile", async () => {
      const { EditFlowPage } = await import("./flows.$flowId.edit");
      render(<EditFlowPage flowId="f1" draftId="d2" />, { wrapper });
      const prompt = await screen.findByRole("region", {
        name: "Oscar draft or your unsaved changes?",
      });
      expect(screen.queryByText("Restore unsaved changes?")).toBeNull();
      expect(screen.queryByTestId("graph-stage-legal")).toBeNull();
      await new Promise((r) => setTimeout(r, LOCAL_DRAFT_DELAY_MS + 200));
      expect(localStorage.getItem(key)).toContain("kept.event");
      fireEvent.click(within(prompt).getByRole("button", { name: "Oscar draft" }));
      expect(await screen.findByTestId("graph-stage-legal")).toBeTruthy();
      expect(
        screen.queryByRole("region", { name: "Oscar draft or your unsaved changes?" }),
      ).toBeNull();
      await waitFor(() => expect(localStorage.getItem(key)).toContain("legal"));
    });

    it("opens the unsaved changes instead, when asked", async () => {
      const { EditFlowPage } = await import("./flows.$flowId.edit");
      render(<EditFlowPage flowId="f1" draftId="d2" />, { wrapper });
      const prompt = await screen.findByRole("region", {
        name: "Oscar draft or your unsaved changes?",
      });
      fireEvent.click(within(prompt).getByRole("button", { name: "My unsaved changes" }));
      await waitFor(() =>
        expect(
          screen.queryByRole("region", { name: "Oscar draft or your unsaved changes?" }),
        ).toBeNull(),
      );
      expect(screen.queryByTestId("graph-stage-legal")).toBeNull();
      await waitFor(() => expect(lastBlocker().disabled).toBe(false));
      expect(localStorage.getItem(key)).toContain("kept.event");
    });
  });

  it.each([
    ["missing", new ApiError("flow draft not found", 404)],
    ["expired", new ApiError("flow draft expired", 410)],
  ])("says when the draft is %s and opens the flow as it is", async (_name, error) => {
    drafts.d3 = error;
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" draftId="d3" />, { wrapper });
    expect(await screen.findByText("This Oscar draft is gone or expired.")).toBeTruthy();
    expect(await screen.findByTestId("graph-stage-finance")).toBeTruthy();
    expect(lastBlocker().disabled).toBe(true);
    await waitFor(() => expect(navigate).toHaveBeenCalled());
  });

  it("says when the draft comes from a blocked system", async () => {
    drafts.d3 = new ApiError("Conflict", 409);
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" draftId="d3" />, { wrapper });
    expect(await screen.findByText(/administrators have blocked/)).toBeTruthy();
  });

  it("says when the draft is gone and opens an empty new flow", async () => {
    drafts.d3 = new ApiError("flow draft expired", 410);
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage draftId="d3" />, { wrapper });
    expect(await screen.findByText("This Oscar draft is gone or expired.")).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Add stage: Agent" })).toBeTruthy();
    expect(screen.queryByTestId(/^graph-stage-/)).toBeNull();
  });

  it("says when the draft may not be read", async () => {
    drafts.d4 = new ApiError("forbidden", 403);
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage draftId="d4" />, { wrapper });
    expect(await screen.findByText("You have no access to this Oscar draft.")).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Add stage: Agent" })).toBeTruthy();
  });

  it.each([
    ["no spec", { id: "d6", spec: null }],
    ["stages that are not a list", { id: "d6", spec: { ...newSpec, stages: "x" } }],
    ["a stage that is not one", { id: "d6", spec: { ...newSpec, stages: [7] } }],
  ])("opens an empty new flow for a draft with %s, saying so", async (_name, answer) => {
    drafts.d6 = answer;
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage draftId="d6" />, { wrapper });
    expect(await screen.findByText("The Oscar draft could not be opened.")).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Add stage: Agent" })).toBeTruthy();
    expect(screen.queryByTestId(/^graph-stage-/)).toBeNull();
    expect(lastBlocker().disabled).toBe(true);
  });

  describe("whose agent stage's result fields", () => {
    const withFields = (fields: unknown[]) => ({
      ...newSpec,
      stages: [
        ...newSpec.stages,
        {
          id: "price",
          kind: "agent",
          title: "Price",
          after: "review.completed",
          agent: { agent_id: "a-1", instruction: "Price it", result_fields: fields },
        },
      ],
    });

    it.each([
      ["with a description", [{ name: "x", type: "number", description: "The price" }]],
      // The server accepts a field without one, and the Copilot may write it.
      ["without a description", [{ name: "x", type: "number" }]],
      ["with a description that is not text", [{ name: "x", type: "number", description: 5 }]],
    ])("opens it %s", async (_name, fields) => {
      drafts.d9 = { id: "d9", spec: withFields(fields) };
      const { NewFlowPage } = await import("./flows.new");
      render(<NewFlowPage draftId="d9" />, { wrapper });
      expect(await screen.findByTestId("graph-stage-price")).toBeTruthy();
      expect(screen.queryByText("The Oscar draft could not be opened.")).toBeNull();
      await waitFor(() => expect(lastBlocker().disabled).toBe(false));
    });
  });

  it("opens a published flow for edit whose result fields have no description", async () => {
    const agentSpec = {
      ...flowSpec,
      stages: [
        ...flowSpec.stages,
        {
          id: "price",
          kind: "agent",
          after: "finance.completed",
          agent: { agent_id: "a-1", instruction: "Price it", result_fields: [{ name: "x" }] },
        },
      ],
    };
    const get = vi.mocked(api.get).getMockImplementation()!;
    vi.mocked(api.get).mockImplementation(async (path: string) =>
      path === "/flows" ? [{ ...flow, spec: agentSpec }] : get(path),
    );
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" />, { wrapper });
    expect(await screen.findByTestId("graph-stage-price")).toBeTruthy();
    expect(screen.getByRole("button", { name: /^Publish/ })).toBeTruthy();
  });

  it("places the stages whose given position is junk", async () => {
    drafts.d7 = {
      id: "d7",
      spec: newSpec,
      layout: { intake: { x: "a", y: null }, review: { x: Infinity, y: 3 }, other: 5 },
    };
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage draftId="d7" />, { wrapper });
    expect(await screen.findByTestId("graph-stage-review")).toBeTruthy();
    expect(position("intake")).toMatch(/translate\(-?\d+(\.\d+)?px, ?-?\d+(\.\d+)?px\)/);
    expect(position("review")).toMatch(/translate\(-?\d+(\.\d+)?px, ?-?\d+(\.\d+)?px\)/);
    expect(position("intake")).not.toBe(position("review"));
    expect(screen.queryByText("The Oscar draft could not be opened.")).toBeNull();
  });

  it("keeps the edited flow's id when the draft names another", async () => {
    drafts.d8 = {
      id: "d8",
      spec: { ...editSpec, id: "renamed" },
      flowId: "f1",
      baseSemver: "1.0.0",
    };
    vi.mocked(api.post).mockResolvedValue({
      id: "v2",
      flowId: "f1",
      name: "offer",
      semver: "1.0.1",
    });
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" draftId="d8" />, { wrapper });
    await screen.findByTestId("graph-stage-legal");
    expect(
      screen.getByText('The Oscar draft named this flow "renamed"; it keeps its id "offer".'),
    ).toBeTruthy();
    const publish = screen.getByRole("button", { name: /^Publish/ }) as HTMLButtonElement;
    await waitFor(() => expect(publish.disabled).toBe(false));
    fireEvent.click(publish);
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const body = vi.mocked(api.post).mock.calls[0][1] as { spec: { id: string } };
    expect(body.spec.id).toBe("offer");
  });

  it("opens no draft made for another flow", async () => {
    drafts.d5 = { id: "d5", spec: editSpec, flowId: "f2", baseSemver: "1.0.0" };
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" draftId="d5" />, { wrapper });
    expect(
      await screen.findByText("This Oscar draft is for another flow, so it was not opened."),
    ).toBeTruthy();
    expect(await screen.findByTestId("graph-stage-finance")).toBeTruthy();
    expect(screen.queryByTestId("graph-stage-legal")).toBeNull();
  });

  it("opens no edit draft as a new flow", async () => {
    drafts.d5 = { id: "d5", spec: editSpec, flowId: "f1", baseSemver: "1.0.0" };
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage draftId="d5" />, { wrapper });
    expect(
      await screen.findByText("This Oscar draft is for another flow, so it was not opened."),
    ).toBeTruthy();
    expect(screen.queryByTestId("graph-stage-legal")).toBeNull();
  });

  it("publishes an opened edit as the flow's next version, with its positions", async () => {
    drafts.d2 = { id: "d2", spec: editSpec, flowId: "f1", baseSemver: "1.0.0" };
    vi.mocked(api.post).mockResolvedValue({
      id: "v2",
      flowId: "f1",
      name: "offer",
      semver: "1.0.1",
    });
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" draftId="d2" />, { wrapper });
    await screen.findByTestId("graph-stage-legal");
    const publish = screen.getByRole("button", { name: /^Publish/ }) as HTMLButtonElement;
    await waitFor(() => expect(publish.disabled).toBe(false));
    fireEvent.click(publish);
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const [path, body] = vi.mocked(api.post).mock.calls[0] as [
      string,
      { spec: { version: string; stages: { id: string }[] }; layout: object; flowId?: string },
    ];
    expect(path).toBe("/flows");
    expect(body.flowId).toBe("f1");
    expect(body.spec.version).toBe("1.0.1");
    expect(body.spec.stages.map((s) => s.id)).toEqual(["draft", "finance", "legal"]);
    expect(Object.keys(body.layout).sort()).toEqual(["draft", "finance", "legal"]);
  });

  it("publishes a new flow's draft with the triggers it waits with, switched off", async () => {
    drafts.dt = {
      id: "dt",
      spec: newSpec,
      triggers: [{ index: 0, kind: "cron", name: "Morgens", status: "on_publish" }],
    };
    vi.mocked(api.post).mockResolvedValue({
      id: "v1",
      flowId: "f9",
      name: "quote",
      semver: "1.0.0",
      copilotTriggers: [{ index: 0, kind: "cron", name: "Morgens", status: "created" }],
    });
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage draftId="dt" />, { wrapper });
    await screen.findByTestId("graph-stage-review");
    expect(
      screen.getByText(
        "Publishing creates 1 trigger from Oscar, switched off: Morgens. Switch it on under Starts afterwards.",
      ),
    ).toBeTruthy();
    const publish = screen.getByRole("button", { name: /^Publish/ }) as HTMLButtonElement;
    await waitFor(() => expect(publish.disabled).toBe(false));
    fireEvent.click(publish);
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const body = vi.mocked(api.post).mock.calls[0][1] as { copilotDraftId?: string };
    expect(body.copilotDraftId).toBe("dt");
    const { toast } = await import("sonner");
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(
        "1 trigger created, switched off",
        expect.objectContaining({ description: "Switch it on under Starts." }),
      ),
    );
  });

  it("still publishes with the Copilot draft after a remount and a restore", async () => {
    drafts.dt = {
      id: "dt",
      spec: newSpec,
      triggers: [{ index: 0, kind: "cron", name: "Morgens", status: "on_publish" }],
    };
    vi.mocked(api.post).mockResolvedValue({
      id: "v1",
      flowId: "f9",
      name: "quote",
      semver: "1.0.0",
    });
    const { NewFlowPage } = await import("./flows.new");
    const first = render(<NewFlowPage draftId="dt" />, { wrapper });
    await screen.findByTestId("graph-stage-review");
    const key = flowDraftKey("t1", "u1", null)!;
    await waitFor(() => expect(localStorage.getItem(key)).toContain("review"));
    // A remount after ?draft was dropped: only the kept edit is left.
    first.unmount();
    render(<NewFlowPage />, { wrapper });
    fireEvent.click(await screen.findByRole("button", { name: "Restore" }));
    await screen.findByTestId("graph-stage-review");
    const publish = screen.getByRole("button", { name: /^Publish/ }) as HTMLButtonElement;
    await waitFor(() => expect(publish.disabled).toBe(false));
    fireEvent.click(publish);
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const body = vi.mocked(api.post).mock.calls[0][1] as { copilotDraftId?: string };
    expect(body.copilotDraftId).toBe("dt");
  });

  it("keeps an opened draft when someone else published meanwhile", async () => {
    drafts.d2 = { id: "d2", spec: editSpec, flowId: "f1", baseSemver: "1.0.0" };
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" draftId="d2" />, { wrapper });
    await screen.findByTestId("graph-stage-legal");
    // Someone else's 1.0.1 is in: the flows list has moved on.
    const get = vi.mocked(api.get).getMockImplementation()!;
    vi.mocked(api.get).mockImplementation(async (path: string) =>
      path === "/flows" ? [{ ...flow, semver: "1.0.1", versionCount: 2 }] : get(path),
    );
    vi.mocked(api.post).mockRejectedValue(
      new ApiError("flow version 1.0.1 already exists", 400, {
        detail: "flow version 1.0.1 already exists",
      }),
    );
    const publish = screen.getByRole("button", { name: /^Publish/ }) as HTMLButtonElement;
    await waitFor(() => expect(publish.disabled).toBe(false));
    fireEvent.click(publish);
    expect(
      await screen.findByText(
        "This flow was changed by someone else — reload to see the new version",
      ),
    ).toBeTruthy();
    expect(screen.getByTestId("graph-stage-legal")).toBeTruthy();
    expect(lastBlocker().disabled).toBe(false);
    expect(localStorage.getItem(flowDraftKey("t1", "u1", "f1")!)).toContain("legal");
  });
});
