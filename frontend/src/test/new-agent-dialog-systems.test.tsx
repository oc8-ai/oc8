// The hire wizard's "Womit soll er arbeiten?" as a gallery of systems: a
// system not connected yet opens "System verbinden" in hire mode and is
// connected by the hire call itself; a connected one toggles.
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import "./setup";

const { navigateMock } = vi.hoisted(() => ({ navigateMock: vi.fn() }));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return { ...actual, useNavigate: () => navigateMock };
});

const departments = [{ id: "dept-a", name: "Vertrieb" }];

const { g } = vi.hoisted(() => ({
  g: {
    systems: [] as unknown[],
    connections: [] as unknown[],
    createAgent: vi.fn(),
    checkSystem: vi.fn(),
    apiPut: vi.fn(),
    setNarrowing: vi.fn(),
    resetCreate: vi.fn(),
    mine: undefined as unknown,
    myConnections: [] as unknown[],
    credentials: [] as unknown[],
  },
}));

vi.mock("@/lib/hooks", () => ({
  useMyPersonalDepartment: () => ({ data: g.mine }),
  useOpenMyPersonalDepartment: () => ({ mutate: () => {}, mutateAsync: async () => ({}) }),
  usePersonalTemplates: () => ({ data: [] }),
  useAgentTemplates: () => ({ data: [] }),
  useHirePersonalTemplate: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useInstantiateAgentTemplate: () => ({ mutateAsync: vi.fn(), isPending: false, reset: () => {} }),
  useModels: () => ({ data: [{ id: "m1", name: "GPT", provider: "OpenAI" }] }),
  useModelProviders: () => ({ data: [] }),
  useMcpConnections: () => ({ data: g.connections }),
  useTriggerEvents: () => ({ data: [] }),
  useCredentialTypes: () => ({ data: [] }),
  useCredentials: () => ({ data: g.credentials }),
  useCreateCredential: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCreateMcpLogin: () => ({ mutateAsync: vi.fn() }),
  useDepartmentTools: () => ({ data: { tools: {} } }),
  useDepartments: () => ({ data: { items: departments, totalCount: departments.length } }),
  useCreateAgent: () => ({ mutateAsync: g.createAgent, isPending: false, reset: g.resetCreate }),
  useCreateAgentTrigger: () => ({ mutateAsync: vi.fn() }),
  useAuth: () => ({ data: { organisationTimezone: "Europe/Berlin" } }),
  useKnownAssistant: () => ({ data: undefined }),
}));
vi.mock("@/lib/hooks-agent-detail", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks-agent-detail")>();
  return { ...actual, useSetAgentNarrowing: () => ({ mutateAsync: g.setNarrowing }) };
});
vi.mock("@/lib/agent-versions", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/agent-versions")>();
  return { ...actual, usePublishHireFollowUps: () => ({ mutateAsync: vi.fn() }) };
});
vi.mock("@/lib/governance-hooks", () => ({ useMay: () => () => true }));
vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return { ...actual, useMyConnections: () => ({ data: g.myConnections }) };
});
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    fetchSystemIcon: () => Promise.resolve(null),
    api: {
      ...actual.api,
      get: (path: string) =>
        Promise.resolve(path.startsWith("/systems") ? g.systems : { actions: [] }),
      post: (path: string, body?: unknown) =>
        path === "/systems/check" ? g.checkSystem(body) : Promise.resolve([]),
      put: g.apiPut,
    },
  };
});
vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

import { toast } from "sonner";
import { ApiError } from "@/lib/api";
import type { SystemEntry } from "@/lib/systems";
import { NewAgentDialog } from "@/components/new-agent-dialog";

function odoo(extra: Partial<SystemEntry> = {}): SystemEntry {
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
      { key: "database", label: "Database", kind: "text", required: true },
      { key: "username", label: "Username", kind: "text", required: true },
      { key: "password", label: "API key", kind: "password", required: true },
    ],
    installed: false,
    enabled: false,
    capaId: null,
    connectVia: "window",
    scopes: { agent: null, department: null, org: null },
    connectedScope: null,
    connectedCredentialId: null,
    ...extra,
  };
}

const odooConnection = {
  id: "conn-odoo",
  name: "odoo",
  transport: "stdio",
  serverUrl: "",
  command: "",
  args: [],
  departmentId: null,
  connected: true,
  scopes: [],
  health: {},
  credentialType: "odoo_login",
  guardrailPresets: [],
  guardrailLibrary: null,
  hasValueSpec: false,
  pluginName: "odoo_mcp",
};

function renderAtTools() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const at = (open: boolean) => (
    <QueryClientProvider client={qc}>
      <NewAgentDialog open={open} onOpenChange={() => {}} />
    </QueryClientProvider>
  );
  const view = render(at(true));
  fireEvent.click(screen.getByRole("button", { name: /Next/i })); // start -> identity
  fireEvent.change(screen.getByPlaceholderText(/Nova, Atlas, Miro/i), {
    target: { value: "Nora" },
  });
  fireEvent.change(screen.getByPlaceholderText(/Customer service/i), {
    target: { value: "Sales" },
  });
  fireEvent.click(screen.getByRole("button", { name: /Next/i })); // -> LLM
  fireEvent.click(screen.getByRole("button", { name: /Next/i })); // -> Tools
  return { setOpen: (open: boolean) => view.rerender(at(open)) };
}

const odooTile = () => screen.findByRole("button", { name: /Odoo/ });

async function connectOdooOnHire() {
  fireEvent.click(await odooTile());
  expect(await screen.findByRole("heading", { name: "Connect Odoo" })).toBeInTheDocument();
  const set = (label: string, value: string) =>
    fireEvent.change(screen.getByLabelText(label, { exact: false }), { target: { value } });
  set("Server URL", "https://odoo.acme.test");
  set("Database", "acme");
  set("Username", "anna@acme.test");
  set("API key", "s3cret");
  g.checkSystem.mockResolvedValueOnce({ ok: true, reason: null, detail: null, label: "anna" });
  fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
  await screen.findByText("Connected as anna");
  fireEvent.click(screen.getByRole("button", { name: "Use when hiring" }));
  await waitFor(() => expect(screen.queryByRole("heading", { name: "Connect Odoo" })).toBeNull());
}

function hire() {
  fireEvent.click(screen.getByRole("button", { name: /Next/i })); // -> rules
  fireEvent.click(screen.getByRole("button", { name: /Next/i })); // -> launch
  fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
}

beforeEach(() => {
  g.systems = [odoo()];
  g.connections = [];
  g.createAgent.mockReset();
  g.createAgent.mockResolvedValue({ id: "new-agent-id", currentVersionNo: 1 });
  g.checkSystem.mockReset();
  g.apiPut.mockReset();
  g.apiPut.mockResolvedValue({});
  g.setNarrowing.mockReset();
  g.setNarrowing.mockResolvedValue({});
  g.resetCreate.mockReset();
  g.mine = undefined;
  g.myConnections = [];
  g.credentials = [];
  vi.mocked(toast.error).mockClear();
});

describe("NewAgentDialog: systems in the hire", () => {
  it("opens the connect dialog for a system not connected yet", async () => {
    renderAtTools();
    const tile = await odooTile();
    expect(tile).toHaveTextContent("Connect new");
    fireEvent.click(tile);
    expect(await screen.findByRole("heading", { name: "Connect Odoo" })).toBeInTheDocument();
    // Hire mode: nothing is saved before the hire.
    expect(screen.getByRole("button", { name: "Use when hiring" })).toBeInTheDocument();
  });

  it("marks a system pending and sends it with the hire", async () => {
    renderAtTools();
    await connectOdooOnHire();
    expect(await odooTile()).toHaveTextContent("Connecting on hire");
    // The selected card waits for the hire instead of offering a login.
    expect(screen.queryByRole("combobox", { name: /Login for/i })).toBeNull();

    hire();
    await waitFor(() => expect(g.createAgent).toHaveBeenCalledTimes(1));
    const body = g.createAgent.mock.calls[0][0] as Record<string, unknown>;
    expect(body.connect).toEqual([
      {
        capa: "odoo_mcp",
        fieldValues: {
          url: "https://odoo.acme.test",
          database: "acme",
          username: "anna@acme.test",
          password: "s3cret",
        },
        scope: "agent",
      },
    ]);
    // The hire binds the new login itself: no fixed access is written after.
    await waitFor(() => expect(g.setNarrowing).toHaveBeenCalled());
    expect(g.apiPut.mock.calls.some(([path]) => String(path).includes("tool-access/odoo"))).toBe(
      false,
    );
  });

  it("toggles a connected system without the dialog", async () => {
    g.systems = [
      odoo({
        installed: true,
        enabled: true,
        connectedScope: "department",
        connectedCredentialId: "cred-1",
      }),
    ];
    g.connections = [odooConnection];
    renderAtTools();
    const tile = await odooTile();
    expect(tile).toHaveTextContent("Connected");
    fireEvent.click(tile);
    expect(screen.queryByRole("heading", { name: "Connect Odoo" })).toBeNull();
    expect(await odooTile()).toHaveAttribute("aria-pressed", "true");
    expect(await odooTile()).toHaveTextContent("In use · The department");

    fireEvent.click(await odooTile());
    expect(await odooTile()).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(await odooTile());

    hire();
    await waitFor(() => expect(g.createAgent).toHaveBeenCalledTimes(1));
    expect(g.createAgent.mock.calls[0][0]).not.toHaveProperty("connect");
    await waitFor(() =>
      expect(g.apiPut).toHaveBeenCalledWith("/agents/new-agent-id/tool-access/odoo", {
        mode: "fixed",
        credentialId: "cred-1",
      }),
    );
  });

  it("stays on the tools step when the hire's connection test fails", async () => {
    g.createAgent.mockRejectedValue(
      new ApiError("x", 422, {
        detail: {
          code: "connection_test_failed",
          capa: "odoo_mcp",
          check: { ok: false, reason: "auth", detail: null, label: null },
        },
      }),
    );
    renderAtTools();
    await connectOdooOnHire();
    hire();
    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(vi.mocked(toast.error).mock.calls[0][0]).toContain("Odoo");
    expect(await screen.findByText(/What should it work with\?/)).toBeInTheDocument();
    expect(await odooTile()).toHaveTextContent("Connecting on hire");
  });

  it("opens the window for an installed system without a login to reuse", async () => {
    g.systems = [odoo({ installed: true, enabled: true, capaId: "capa-odoo" })];
    g.connections = [odooConnection];
    renderAtTools();
    const tile = await odooTile();
    expect(tile).toHaveTextContent("Connect new");
    fireEvent.click(tile);
    expect(await screen.findByRole("heading", { name: "Connect Odoo" })).toBeInTheDocument();
  });

  it("does not reuse another agent's own login on a second hire", async () => {
    // Agent 1 was hired with Odoo "only for this agent": its login is the
    // organisation's, granted to agent 1 alone and enabled for no department.
    g.systems = [odoo({ installed: true, enabled: true, capaId: "capa-odoo" })];
    g.connections = [odooConnection];
    g.credentials = [
      {
        id: "agent-1-odoo",
        name: "Odoo",
        credentialType: "odoo_login",
        departmentIds: [],
        allDepartments: false,
        agentIds: ["agent-1"],
      },
    ];
    renderAtTools();
    const tile = await odooTile();
    expect(tile).toHaveTextContent("Connect new");
    fireEvent.click(tile);
    // The window connects a new login instead; agent 1's is offered nowhere.
    expect(await screen.findByRole("heading", { name: "Connect Odoo" })).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: /Login for/i })).toBeNull();
  });

  it("reuses an existing personal login in a personal department without the window", async () => {
    g.mine = {
      enabled: true,
      department: { id: "dept-p", name: "Meine Abteilung", kind: "personal", deletedAt: null },
    };
    g.systems = [odoo({ installed: true, enabled: true, capaId: "capa-odoo" })];
    g.connections = [odooConnection];
    g.myConnections = [
      {
        id: "own-1",
        owner: "me",
        kind: "credential",
        credentialType: "odoo_login",
        status: "active",
        accountLabel: "anna@acme.test",
      },
    ];
    renderAtTools();
    const tile = await odooTile();
    expect(tile).toHaveTextContent("Connected");
    fireEvent.click(tile);
    expect(screen.queryByRole("heading", { name: "Connect Odoo" })).toBeNull();
    // The card offers the person's own login, as before.
    const trigger = await screen.findByRole("combobox", { name: /Login for/i });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    fireEvent.click(await screen.findByRole("option", { name: /anna@acme.test/ }));

    hire();
    await waitFor(() => expect(g.createAgent).toHaveBeenCalledTimes(1));
    const body = g.createAgent.mock.calls[0][0] as Record<string, unknown>;
    expect(body.departmentId).toBe("dept-p");
    expect(body).not.toHaveProperty("connect");
    await waitFor(() =>
      expect(g.apiPut).toHaveBeenCalledWith("/agents/new-agent-id/tool-access/odoo", {
        mode: "fixed",
        credentialId: "own-1",
        confirmShare: true,
      }),
    );
  });

  it("drops a pending system when the hire is cancelled and sends nothing", async () => {
    const { setOpen } = renderAtTools();
    await connectOdooOnHire();
    expect(await odooTile()).toHaveTextContent("Connecting on hire");
    g.resetCreate.mockClear();

    setOpen(false);
    // The closed wizard lets go of any hire request it made.
    expect(g.resetCreate).toHaveBeenCalled();
    setOpen(true);

    expect(await odooTile()).toHaveTextContent("Connect new");
    expect(await odooTile()).toHaveAttribute("aria-pressed", "false");
    expect(g.createAgent).not.toHaveBeenCalled();
    expect(g.apiPut).not.toHaveBeenCalled();
  });

  it("lets go of the hire request once the hire settles", async () => {
    renderAtTools();
    await connectOdooOnHire();
    hire();
    await waitFor(() => expect(g.createAgent).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(g.resetCreate).toHaveBeenCalled());
  });
});
