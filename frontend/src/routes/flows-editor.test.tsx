import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { FLOW_DRAFT_SCHEMA, flowDraftKey } from "@/components/flows/flow-local-draft";
import { editorDraftFromSpec } from "@/components/flows/use-flow-editor";
import { api } from "@/lib/api";

const { navigate, blocker } = vi.hoisted(() => ({ navigate: vi.fn(), blocker: vi.fn() }));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    createFileRoute: () => (opts: unknown) => opts,
    useNavigate: () => navigate,
    useBlocker: (opts: unknown) => blocker(opts),
    Link: ({
      to,
      params,
      children,
      className,
      "aria-label": ariaLabel,
    }: {
      to: string;
      params?: Record<string, string>;
      children: ReactNode;
      className?: string;
      "aria-label"?: string;
    }) => {
      let href = to;
      for (const [k, v] of Object.entries(params ?? {})) href = href.replace(`$${k}`, v);
      return (
        <a href={href} className={className} aria-label={ariaLabel}>
          {children}
        </a>
      );
    },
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

const flow = {
  id: "f1",
  name: "offer",
  semver: "1.0.0",
  versionId: "v1",
  spec: {
    id: "offer",
    version: "1.0.0",
    trigger: { from_department_id: "d-sales", event: "work.requested" },
    stages: [
      { id: "draft", kind: "agent", agent: { agent_id: "a-1", instruction: "Write" } },
      {
        id: "finance",
        kind: "approval",
        after: "draft.completed",
        approval: { department_id: "d-finance", title: "Check" },
      },
    ],
  },
  runCount: 0,
  layout: { finance: { x: 640, y: 320 } },
};

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

function serve(permissions: string[], me: Record<string, unknown> = {}) {
  vi.mocked(api.get).mockImplementation(async (path: string) => {
    if (path === "/governance") return { callerPermissions: permissions };
    if (path === "/me") return me;
    // As the server answers: the flow says whether its reader manages it.
    if (path === "/flows") return [{ ...flow, mayManage: permissions.includes("flow:manage") }];
    if (path.startsWith("/flow-runs?")) return [];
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
}

beforeEach(() => {
  localStorage.clear();
  navigate.mockReset();
  blocker.mockReset();
  vi.mocked(api.get).mockReset();
  vi.mocked(api.post).mockReset();
});

describe("flow editor routes", () => {
  it("opens the flow's current version with its saved positions", async () => {
    serve(["flow:view", "flow:manage"]);
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" />, { wrapper });
    const finance = await screen.findByTestId("graph-stage-finance");
    expect(within(finance).getByText("Finance")).toBeTruthy();
    const box = finance.closest(".react-flow__node") as HTMLElement;
    expect(box.style.transform).toMatch(/translate\(640px, ?320px\)/);
    expect(await screen.findByTestId("graph-stage-draft")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "offer" })).toBeTruthy();
  });

  it("says when the flow is not there", async () => {
    serve(["flow:view", "flow:manage"]);
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="gone" />, { wrapper });
    expect(await screen.findByText("This flow does not exist or was archived.")).toBeTruthy();
  });

  it("keeps the editor from someone without flow:manage", async () => {
    serve(["flow:view"]);
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" />, { wrapper });
    expect(await screen.findByText("No access")).toBeTruthy();
    expect(screen.queryByTestId("flow-editor-canvas")).toBeNull();
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage />, { wrapper });
    await waitFor(() => expect(screen.getAllByText("No access")).toHaveLength(2));
    expect(screen.queryByRole("button", { name: /Add stage/ })).toBeNull();
  });

  it("starts a new flow empty", async () => {
    serve(["flow:view", "flow:manage"]);
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage />, { wrapper });
    expect(await screen.findByRole("button", { name: "Add stage: Agent" })).toBeTruthy();
    expect(screen.queryByTestId(/^graph-stage-/)).toBeNull();
  });

  it("offers New flow and Edit only to someone who may manage flows", async () => {
    serve(["flow:view", "flow:manage"]);
    const { FlowsPage } = await import("./flows.index");
    const { unmount } = render(<FlowsPage />, { wrapper });
    const create = await screen.findByRole("link", { name: "New flow" });
    expect(create.getAttribute("href")).toBe("/flows/new");
    const edit = await screen.findByRole("link", { name: "Edit offer" });
    expect(edit.getAttribute("href")).toBe("/flows/f1/edit");
    unmount();

    serve(["flow:view"]);
    render(<FlowsPage />, { wrapper });
    expect(await screen.findByText("offer")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "New flow" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Edit offer" })).toBeNull();
  });

  it("gives a flow seat holder New flow, and Edit only on their department's flows", async () => {
    // No tenant-wide flow right; the seat in Sales has the flow toggle.
    const seat = {
      departmentId: "d-sales",
      departmentName: "Sales",
      seatRole: "dept_viewer",
      agentManage: false,
      flowManage: true,
    };
    const theirs = { ...flow, id: "f2", name: "intake", mayManage: false };
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/governance") return { callerPermissions: [], seats: [seat] };
      if (path === "/me") return {};
      if (path === "/flows") return [{ ...flow, mayManage: true }, theirs];
      if (path.startsWith("/flow-runs?")) return [];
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
    const { FlowsPage } = await import("./flows.index");
    const { unmount } = render(<FlowsPage />, { wrapper });
    expect(await screen.findByRole("link", { name: "New flow" })).toBeTruthy();
    expect(await screen.findByRole("link", { name: "Edit offer" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Edit intake" })).toBeNull();
    unmount();

    const { EditFlowPage } = await import("./flows.$flowId.edit");
    const other = render(<EditFlowPage flowId="f2" />, { wrapper });
    expect(await screen.findByText("No access")).toBeTruthy();
    other.unmount();

    // A new flow may be owned only by a department where they manage flows.
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage />, { wrapper });
    const from = (await screen.findByLabelText("From department")) as HTMLSelectElement;
    await waitFor(() => expect([...from.options].map((o) => o.value)).toEqual(["", "d-sales"]));
  });

  it("keeps the editor from a flow its reader may not manage", async () => {
    // The flow's own answer decides, whatever the tenant-wide list says.
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/governance") return { callerPermissions: ["flow:view", "flow:manage"] };
      if (path === "/flows") return [{ ...flow, mayManage: false }];
      if (path.startsWith("/departments?")) return { items: [], totalCount: 0 };
      if (path.startsWith("/agents?")) return { items: [], totalCount: 0 };
      return {};
    });
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" />, { wrapper });
    expect(await screen.findByText("No access")).toBeTruthy();
    expect(screen.queryByTestId("flow-editor-canvas")).toBeNull();
  });

  it("asks before leaving the editor with unpublished changes", async () => {
    serve(["flow:view", "flow:manage"]);
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" />, { wrapper });
    const event = (await screen.findByLabelText("From department")) as HTMLSelectElement;
    const last = () =>
      blocker.mock.calls.at(-1)![0] as {
        disabled: boolean;
        shouldBlockFn: () => boolean;
      };
    expect(last().disabled).toBe(true);
    fireEvent.change(event, { target: { value: "d-finance" } });
    await waitFor(() => expect(last().disabled).toBe(false));
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    expect(last().shouldBlockFn()).toBe(true);
    confirm.mockReturnValue(true);
    expect(last().shouldBlockFn()).toBe(false);
    confirm.mockRestore();
  });

  it("opens a new flow's edit page once it is published", async () => {
    serve(["flow:view", "flow:manage"]);
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f7", name: "x", semver: "1.0.0" });
    const { NewFlowPage } = await import("./flows.new");
    render(<NewFlowPage />, { wrapper });
    fireEvent.click(await screen.findByRole("button", { name: "Add stage: Handoff" }));
    // The department cards, once the departments have loaded.
    const to = await screen.findByRole("radiogroup", { name: "To department" });
    fireEvent.click(await within(to).findByRole("radio", { name: "Finance" }));
    fireEvent.click(document.querySelector(".react-flow__pane")!);
    fireEvent.change(await screen.findByLabelText("Flow id"), { target: { value: "intake" } });
    fireEvent.change(screen.getByLabelText("From department"), { target: { value: "d-sales" } });
    const publish = screen.getByRole("button", { name: /^Publish/ }) as HTMLButtonElement;
    await waitFor(() => expect(publish.disabled).toBe(false));
    fireEvent.click(publish);
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith({
        to: "/flows/$flowId/edit",
        params: { flowId: "f7" },
        ignoreBlocker: true,
      }),
    );
  });

  it("keeps an edit for the person signed in, and offers nobody else's", async () => {
    // Another person's draft of the same flow, on this shared browser.
    localStorage.setItem(
      flowDraftKey("t1", "u2", "f1")!,
      JSON.stringify({
        schema: FLOW_DRAFT_SCHEMA,
        draft: { ...editorDraftFromSpec(flow.spec, null), event: "other.person" },
        layout: {},
        baseSemver: "1.0.0",
      }),
    );
    serve(["flow:view", "flow:manage"], { tenantId: "t1", subject: "u1" });
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" />, { wrapper });
    const event = (await screen.findByLabelText("From department")) as HTMLSelectElement;
    expect(screen.queryByText("Restore unsaved changes?")).toBeNull();
    fireEvent.change(event, { target: { value: "d-finance" } });
    await waitFor(() =>
      expect(
        JSON.parse(localStorage.getItem(flowDraftKey("t1", "u1", "f1")!) ?? "null"),
      ).toMatchObject({
        draft: { fromDepartmentId: "d-finance" },
      }),
    );
  });

  it("keeps nothing while it is not known who is signed in", async () => {
    serve(["flow:view", "flow:manage"], {});
    const { EditFlowPage } = await import("./flows.$flowId.edit");
    render(<EditFlowPage flowId="f1" />, { wrapper });
    const event = (await screen.findByLabelText("From department")) as HTMLSelectElement;
    fireEvent.change(event, { target: { value: "d-finance" } });
    await new Promise((r) => setTimeout(r, 700));
    expect(Object.keys(localStorage).filter((k) => k.startsWith("oc8-flow-draft-"))).toEqual([]);
  });
});
