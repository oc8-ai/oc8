import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api";

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    createFileRoute: () => (opts: unknown) => opts,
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

function serve(permissions: string[]) {
  vi.mocked(api.get).mockImplementation(async (path: string) => {
    if (path === "/governance") return { callerPermissions: permissions };
    if (path === "/flows") return [flow];
    if (path === "/flow-runs") return [];
    if (path.startsWith("/departments?"))
      return { items: [{ id: "d-finance", name: "Finance" }], totalCount: 1 };
    if (path.startsWith("/agents?")) return { items: [], totalCount: 0 };
    return {};
  });
}

beforeEach(() => {
  vi.mocked(api.get).mockReset();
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
});
