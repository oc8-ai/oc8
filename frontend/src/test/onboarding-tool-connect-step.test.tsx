import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { getSystems, post, put } = vi.hoisted(() => ({
  getSystems: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
}));

/** The agent the welcome step connects for: it already uses email. */
const POLICY = {
  enabled: true,
  read: true,
  modify: true,
  approvalEur: null,
  approvalActions: [],
  only: null,
};
const AGENT = {
  id: "agent-1",
  departmentId: "dept-1",
  departmentFrameTools: { email: POLICY },
  effectiveTools: { email: POLICY },
  narrowingTools: {},
};

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    fetchSystemIcon: () => Promise.resolve(null),
    api: {
      get: (path: string) =>
        path.startsWith("/systems")
          ? getSystems(path)
          : path === "/agents/agent-1"
            ? Promise.resolve(AGENT)
            : Promise.resolve([]),
      post: (path: string, body?: unknown) => post(path, body),
      put: (path: string, body?: unknown) => put(path, body),
    },
  };
});

vi.mock("@/lib/governance-hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/governance-hooks")>()),
  useMay: () => () => true,
}));

import { ToolConnectStep } from "@/components/onboarding/tool-connect-step";
import type { SystemEntry } from "@/lib/systems";

function entry(over: Partial<SystemEntry> = {}): SystemEntry {
  return {
    name: "odoo_mcp",
    label: "Odoo",
    summary: "ERP",
    summaryTranslations: {},
    category: "erp",
    kind: "credential",
    toolKey: "odoo",
    credentialType: "odoo_login",
    credentialFields: [
      { key: "url", label: "Server URL", kind: "url", required: true },
      { key: "password", label: "API key", kind: "password", required: true },
    ],
    installed: false,
    enabled: false,
    capaId: null,
    connectVia: "window",
    scopes: { agent: null, department: null, org: null },
    connectedScope: null,
    connectedCredentialId: null,
    ...over,
  };
}

function renderStep(props: Partial<React.ComponentProps<typeof ToolConnectStep>> = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onDone = vi.fn();
  const onSkip = vi.fn();
  render(
    <QueryClientProvider client={qc}>
      <ToolConnectStep
        onDone={onDone}
        onSkip={onSkip}
        agentId="agent-1"
        departmentId="dept-1"
        {...props}
      />
    </QueryClientProvider>,
  );
  return { onDone, onSkip };
}

function serveConnect(path: string, body?: unknown) {
  if (path === "/systems/check")
    return Promise.resolve({ ok: true, reason: null, detail: null, label: "anna" });
  if (path === "/systems/connect")
    return Promise.resolve({
      toolKey: "odoo",
      connectionId: "conn-1",
      credential: {},
      check: { ok: true, reason: null, detail: null, label: "anna" },
      installedNow: true,
      scope: (body as { scope: string }).scope,
    });
  return Promise.resolve({});
}

async function pickAndTest() {
  fireEvent.click(await screen.findByRole("button", { name: /Odoo/ }));
  expect(await screen.findByRole("heading", { name: "Connect Odoo" })).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Server URL", { exact: false }), {
    target: { value: "https://odoo.acme.test" },
  });
  fireEvent.change(screen.getByLabelText("API key", { exact: false }), {
    target: { value: "s3cret" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
  await screen.findByText("Connected as anna");
}

describe("ToolConnectStep", () => {
  beforeEach(() => {
    getSystems.mockReset();
    post.mockReset().mockImplementation(serveConnect);
    put.mockReset().mockResolvedValue({});
  });

  it("connects through the system dialog and hands on the connection id", async () => {
    getSystems.mockResolvedValue([entry()]);
    const { onDone, onSkip } = renderStep();

    await waitFor(() =>
      expect(getSystems).toHaveBeenCalledWith("/systems?agentId=agent-1&departmentId=dept-1"),
    );
    fireEvent.click(await screen.findByRole("button", { name: /Odoo/ }));
    expect(await screen.findByRole("heading", { name: "Connect Odoo" })).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Server URL", { exact: false }), {
      target: { value: "https://odoo.acme.test" },
    });
    fireEvent.change(screen.getByLabelText("API key", { exact: false }), {
      target: { value: "s3cret" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByText("Connected as anna");
    expect(screen.getByRole("radio", { name: "Only this agent" })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));

    await waitFor(() => expect(onDone).toHaveBeenCalledWith("conn-1"));
    expect(post).toHaveBeenCalledWith("/systems/connect", {
      capa: "odoo_mcp",
      fieldValues: { url: "https://odoo.acme.test", password: "s3cret" },
      scope: "agent",
      agentId: "agent-1",
      departmentId: "dept-1",
    });
    const paths = post.mock.calls.map(([p]) => p as string);
    expect(paths.some((p) => p.startsWith("/capas"))).toBe(false);
    expect(paths.some((p) => p.endsWith("/test"))).toBe(false);
    expect(onSkip).not.toHaveBeenCalled();
  });

  it("does not offer the company overview while hiring", async () => {
    getSystems.mockResolvedValue([entry({ world: true })]);
    const { onDone } = renderStep();
    await pickAndTest();
    fireEvent.click(screen.getByRole("radio", { name: "The whole organisation" }));
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith("conn-1"));
    expect(screen.queryByRole("heading", { name: "Add to the company overview" })).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("calls onSkip when no system can be connected here", async () => {
    getSystems.mockResolvedValue([
      entry({ name: "google_workspace", label: "Google", connectVia: "oauth" }),
      entry({ name: "shopware", label: "Shopware", connectVia: "admin" }),
    ]);
    const { onDone, onSkip } = renderStep();

    await waitFor(() => expect(onSkip).toHaveBeenCalled());
    expect(onDone).not.toHaveBeenCalled();
  });

  it("calls onSkip when the catalogue is empty", async () => {
    getSystems.mockResolvedValue([]);
    const { onSkip } = renderStep();
    await waitFor(() => expect(onSkip).toHaveBeenCalled());
  });

  it("turns the connected system on for the welcome agent", async () => {
    getSystems.mockResolvedValue([entry()]);
    const { onDone } = renderStep();
    await pickAndTest();
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));

    await waitFor(() => expect(onDone).toHaveBeenCalledWith("conn-1"));
    // Its other tools stay as they are; the new one is switched on.
    expect(put).toHaveBeenCalledWith("/agents/agent-1/narrowing", {
      narrowing: {
        tools: {
          email: { enabled: true, connection_id: null },
          odoo: { enabled: true, connection_id: null },
        },
      },
    });
    expect(put.mock.invocationCallOrder[0]).toBeLessThan(onDone.mock.invocationCallOrder[0]);
  });

  it("offers no agent scope without an agent and connects for the department", async () => {
    getSystems.mockResolvedValue([entry()]);
    const { onDone } = renderStep({ agentId: undefined });
    await waitFor(() => expect(getSystems).toHaveBeenCalledWith("/systems?departmentId=dept-1"));
    await pickAndTest();
    expect(screen.queryByRole("radio", { name: "Only this agent" })).toBeNull();
    expect(screen.getByRole("radio", { name: "The department" })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));

    await waitFor(() => expect(onDone).toHaveBeenCalledWith("conn-1"));
    expect(post).toHaveBeenCalledWith("/systems/connect", {
      capa: "odoo_mcp",
      fieldValues: { url: "https://odoo.acme.test", password: "s3cret" },
      scope: "department",
      departmentId: "dept-1",
    });
    expect(put).not.toHaveBeenCalled();
  });
});
