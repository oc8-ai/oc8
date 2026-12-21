import "./setup";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentDetail } from "@/lib/hooks-agent-detail";
import { LanguageProvider } from "@/lib/i18n";

const { getSystems, post, put } = vi.hoisted(() => ({
  getSystems: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    fetchSystemIcon: () => Promise.resolve(null),
    api: {
      get: (path: string) => (path.startsWith("/systems") ? getSystems(path) : Promise.resolve([])),
      post: (path: string, body?: unknown) => post(path, body),
      put: (path: string, body?: unknown) => put(path, body),
    },
  };
});
vi.mock("@/lib/governance-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/governance-hooks")>();
  return { ...actual, useMay: () => () => true };
});
vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return {
    ...actual,
    useAgentToolAccess: () => ({ data: [] }),
    useSetAgentToolAccess: () => ({ mutateAsync: vi.fn() }),
    useResetAgentToolAccess: () => ({ mutateAsync: vi.fn() }),
    useMyConnections: () => ({ data: [] }),
    useIntegrations: () => ({ data: [] }),
  };
});
vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useMcpConnections: () => ({ data: [] }),
    useMcpLogins: () => ({ data: [] }),
    useConnectionToolNames: () => ({ data: { names: [] } }),
    useCredentials: () => ({ data: [] }),
    useMyPersonalDepartment: () => ({ data: { enabled: true, department: null } }),
  };
});

import { AgentConnectionsPanel } from "@/routes/agents.$id";
import type { SystemEntry } from "@/lib/systems";

const ODOO: SystemEntry = {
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
  scopes: { agent: null, department: "not_allowed", org: "not_allowed" },
  connectedScope: null,
  connectedCredentialId: null,
};

const AGENT: Partial<AgentDetail> = {
  id: "agent-1",
  name: "Sales assistant",
  departmentId: "dept-1",
  departmentFrameTools: {},
  effectiveTools: {},
  narrowingTools: {},
};

function renderPanel(mayManage = true) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <LanguageProvider>
        <AgentConnectionsPanel agent={AGENT as AgentDetail} mayManage={mayManage} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
}

describe("an agent without systems", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "en");
    getSystems.mockReset().mockResolvedValue([ODOO]);
    post.mockReset();
    put.mockReset().mockResolvedValue({});
  });

  it("points an agent without systems to the window", async () => {
    renderPanel();
    expect(screen.getByText("This agent doesn't use a system yet")).toBeInTheDocument();
    expect(getSystems).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Connect a system" }));
    await waitFor(() =>
      expect(getSystems).toHaveBeenCalledWith("/systems?agentId=agent-1&departmentId=dept-1"),
    );
    // The window starts with the gallery; a pick goes on to the form.
    fireEvent.click(await screen.findByRole("button", { name: /Odoo/ }));
    expect(await screen.findByRole("heading", { name: "Connect Odoo" })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Only this agent" })).toBeChecked();
  });

  it("offers no window to someone who may not manage the agent", () => {
    renderPanel(false);
    expect(screen.getByText("This agent doesn't use a system yet")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Connect a system" })).not.toBeInTheDocument();
  });

  it("grants the connected system to the agent", async () => {
    post.mockImplementation((path: string) => {
      if (path === "/systems/check")
        return Promise.resolve({ ok: true, reason: null, detail: null, label: "anna" });
      if (path === "/systems/connect")
        return Promise.resolve({
          toolKey: "odoo",
          connectionId: "conn-1",
          credential: {},
          check: { ok: true, reason: null, detail: null, label: "anna" },
          installedNow: true,
          scope: "agent",
        });
      return Promise.resolve({});
    });
    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Connect a system" }));
    fireEvent.click(await screen.findByRole("button", { name: /Odoo/ }));
    fireEvent.change(await screen.findByLabelText("Server URL", { exact: false }), {
      target: { value: "https://odoo.acme.test" },
    });
    fireEvent.change(screen.getByLabelText("API key", { exact: false }), {
      target: { value: "s3cret" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByText("Connected as anna");
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/agents/agent-1/narrowing", {
        narrowing: { tools: { odoo: { enabled: true, connection_id: null } } },
      }),
    );
    expect(post).toHaveBeenCalledWith(
      "/systems/connect",
      expect.objectContaining({ scope: "agent", agentId: "agent-1", departmentId: "dept-1" }),
    );
  });

  it("turns a system on that is already connected here without asking again", async () => {
    getSystems.mockResolvedValue([
      { ...ODOO, installed: true, enabled: true, connectedScope: "department" },
    ]);
    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Connect a system" }));
    fireEvent.click(await screen.findByRole("button", { name: /Odoo/ }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/agents/agent-1/narrowing", {
        narrowing: { tools: { odoo: { enabled: true, connection_id: null } } },
      }),
    );
    expect(screen.queryByRole("heading", { name: "Connect Odoo" })).not.toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });
});
