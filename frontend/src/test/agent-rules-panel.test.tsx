// "What may it do?" on the agent's page: the tab "Tools & Zugriff" hosts the
// rules, which save to the working copy with PUT /agents/{id}/guardrails;
// the connections switch on and off as assignment only; the old autonomy
// setting is gone.
import "./setup";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentGuardrails } from "@/lib/guardrail-rules";
import { MAIL, MAIL_WITH_CALENDAR } from "./guardrail-fixtures";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
}));
vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get: api.get, post: api.post, put: api.put, patch: vi.fn(), delete: vi.fn() },
  };
});
vi.mock("@tanstack/react-router", async (orig) => ({
  ...(await orig<typeof import("@tanstack/react-router")>()),
  Link: ({ children }: { children: ReactNode }) => <a href="/">{children}</a>,
  useNavigate: () => vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() } }));

import { Route } from "@/routes/agents.$id";

const AGENT_ID = "01a20fd0-6d65-728e-b216-1a0b220ce5b0";

const AGENT = {
  id: AGENT_ID,
  name: "Pia",
  role: "Mail assistant",
  llm: "",
  provider: "",
  status: "idle",
  tools: [],
  lastAction: "",
  lastRun: "",
  tasksToday: 0,
  guardrails: [],
  schedule: "",
  avatarColor: "#000",
  departmentId: "dept-1",
  modelConfigId: null,
  isLead: false,
  mission: "",
  departmentName: "Sales",
  effectiveTools: { email: { enabled: true, read: true, modify: true } },
  departmentFrameTools: { email: { enabled: true, read: true, modify: true } },
  narrowingTools: {},
  narrowingOverriddenKeys: [],
  runtimeRef: null,
  currentRunId: null,
  temperature: null,
  maxTokens: null,
  effort: null,
  extra: null,
};

const GOVERNANCE = {
  callerRole: "org_admin",
  callerPermissions: ["agent:view", "agent:manage", "department:manage", "run:view"],
  seats: [],
};

const RULES: AgentGuardrails = {
  basic: "ausgewogen",
  rules: [
    {
      id: "r-send",
      scope: { connection: "email", tool: "mail_send" },
      state: "never",
      conditions: [],
      accepted: true,
      origin: "user",
      status: { check: "checkable", detail: {} },
    },
  ],
  actions: [MAIL],
  adminRows: [],
  mayEdit: true,
  internalDomains: ["acme.de"],
};

// What the agent gives whom (`AgentReleasesPanel`).
const RIGHTS = `/data-rights/agents/${AGENT_ID}`;
const DATA_RIGHTS = {
  id: AGENT_ID,
  name: "Pia",
  department: { id: "dept-1", name: "Sales" },
  reviewUntil: null,
  systems: [
    {
      toolKey: "odoo",
      label: "Odoo",
      nameShared: false,
      areas: ["sales", "all"],
      release: { areas: ["sales"], departmentIds: ["dept-1"], conversations: false },
    },
  ],
  departments: [{ id: "dept-1", name: "Sales", canAsk: 1, members: 1 }],
  withoutDepartment: 0,
  outside: false,
  webhooks: [],
};

function serve(guardrails: AgentGuardrails = RULES, agent: object = AGENT) {
  api.get.mockImplementation((path: string) => {
    if (path === `/agents/${AGENT_ID}`) return Promise.resolve(agent);
    if (path === "/governance") return Promise.resolve(GOVERNANCE);
    if (path === `/agents/${AGENT_ID}/guardrails`) return Promise.resolve(guardrails);
    if (path === RIGHTS) return Promise.resolve(DATA_RIGHTS);
    return Promise.resolve([]);
  });
}

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

async function openTab(tab: string, search: object = {}) {
  vi.spyOn(Route, "useParams").mockReturnValue({ id: AGENT_ID } as never);
  vi.spyOn(Route, "useSearch").mockReturnValue({ tab, ...search } as never);
  const Page = Route.options.component as () => ReactNode;
  render(<Page />, { wrapper });
  expect((await screen.findAllByText("Pia")).length).toBeGreaterThan(0);
}

let errors: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  api.get.mockReset();
  api.put.mockReset();
  api.post.mockReset();
  errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
});

afterEach(() => {
  errors.mockRestore();
  vi.restoreAllMocks();
});

describe("the agent page's 'Tools & Zugriff' tab", () => {
  it("shows 'Was darf er?' with the agent's rules and their status", async () => {
    serve();
    await openTab("guardrails");
    expect(await screen.findByText("What may it do?")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: /Balanced/ })).toHaveAttribute("aria-checked", "true");
    // The old per-tool guardrail table is gone.
    expect(screen.queryByText("Approval needed for")).toBeNull();
  });

  it("shows what the agent gives whom", async () => {
    serve();
    await openTab("guardrails");
    expect(await screen.findByRole("heading", { name: "Releases of this agent" })).toBeVisible();
    expect(await screen.findByRole("listitem", { name: "Odoo" })).toHaveTextContent(
      "Sales for Sales",
    );
  });

  it("opens the settings at the webhook a link names", async () => {
    const trigger = "01a20fd0-6d65-728e-b216-1a0b220ce5b1";
    const of = (id: string, kind: string, over: object = {}) => ({
      id,
      agentId: AGENT_ID,
      kind,
      taskText: "x",
      enabled: true,
      cronExpression: kind === "cron" ? "0 9 * * *" : null,
      timezone: "Europe/Berlin",
      webhookUrl: kind === "webhook" ? `https://x/${id}` : null,
      createdByMemberId: null,
      createdByName: null,
      actsForCreator: false,
      needsConfirmation: false,
      ...over,
    });
    serve();
    const usual = api.get.getMockImplementation()!;
    api.get.mockImplementation((path: string) =>
      path === `/agents/${AGENT_ID}/triggers`
        ? Promise.resolve([of("c1", "cron"), of("w1", "webhook"), of(trigger, "webhook")])
        : usual(path),
    );
    expect(Route.options.validateSearch).toBeTypeOf("function");
    const read = Route.options.validateSearch as (search: object) => object;
    expect(read({ tab: "config", trigger })).toEqual({ tab: "config", trigger });
    expect(read({ tab: "config", trigger: "../x" })).toEqual({ tab: "config" });
    await openTab("config", { trigger });
    expect(await screen.findByText(`https://x/${trigger}`)).toBeInTheDocument();
  });

  it("does not ask about somebody else's personal agent", async () => {
    serve(RULES, { ...AGENT, contentHidden: true });
    await openTab("guardrails");
    await waitFor(() => expect(api.get).toHaveBeenCalledWith("/governance"));
    expect(api.get).not.toHaveBeenCalledWith(RIGHTS);
    expect(screen.queryByRole("heading", { name: "Releases of this agent" })).toBeNull();
  });

  it("saves the rules via PUT /guardrails, never through the narrowing", async () => {
    serve();
    api.put.mockImplementation((path: string, body: unknown) =>
      Promise.resolve({ ...RULES, ...(body as object), rules: RULES.rules }),
    );
    await openTab("guardrails");
    fireEvent.click(await screen.findByRole("radio", { name: /Careful/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save rules" }));
    await waitFor(() => expect(api.put).toHaveBeenCalled());
    const [path, body] = api.put.mock.calls[0];
    expect(path).toBe(`/agents/${AGENT_ID}/guardrails`);
    expect(body).toMatchObject({ schemaVersion: 1, basic: "vorsichtig" });
    expect(body.rules).toEqual([
      {
        id: "r-send",
        scope: { connection: "email", tool: "mail_send" },
        state: "never",
        conditions: [],
        accepted: true,
        origin: "user",
      },
    ]);
    expect(api.put.mock.calls.some(([p]) => String(p).endsWith("/narrowing"))).toBe(false);
  });

  it("proposes free/busy-only rules when 'Independent' is picked on an agent with email", async () => {
    serve({ ...RULES, actions: [MAIL_WITH_CALENDAR] });
    api.put.mockImplementation((path: string, body: unknown) =>
      Promise.resolve({ ...RULES, ...(body as object), rules: RULES.rules }),
    );
    await openTab("guardrails");
    const tiles = await screen.findByRole("radiogroup", { name: "Starting point" });
    fireEvent.click(within(tiles).getByRole("radio", { name: /Independent/ }));
    // Shown as rules to keep or delete, not saved behind the person's back.
    const reason = "So it never tells strangers about appointments or contacts";
    expect(await screen.findAllByText(new RegExp(reason))).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "Accept" }).length).toBeGreaterThanOrEqual(2);
    expect(api.put).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Save rules" }));
    await waitFor(() => expect(api.put).toHaveBeenCalled());
    const [, body] = api.put.mock.calls[0];
    expect(body.basic).toBe("selbststaendig");
    expect(body.rules.slice(1)).toEqual([
      expect.objectContaining({
        scope: { connection: "email", tool: "calendar_get_event" },
        state: "never",
        accepted: false,
        text: reason,
      }),
      expect.objectContaining({
        scope: { connection: "email", tool: "contacts_get" },
        state: "never",
        accepted: false,
        text: reason,
      }),
    ]);
  });

  it("offers no save to someone who may not edit the agent", async () => {
    serve({ ...RULES, mayEdit: false });
    await openTab("guardrails");
    await screen.findByText("What may it do?");
    expect(screen.queryByRole("radio", { name: /Careful/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Save rules" })).toBeNull();
  });

  it("asks nobody but the owner for a personal agent's rules", async () => {
    serve(RULES, { ...AGENT, contentHidden: true });
    await openTab("guardrails");
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByText("What may it do?")).toBeNull();
    expect(api.get.mock.calls.some(([p]) => p === `/agents/${AGENT_ID}/guardrails`)).toBe(false);
  });

  it("switches a connection off as assignment only", async () => {
    serve();
    api.put.mockResolvedValue(AGENT);
    await openTab("guardrails");
    const list = await screen.findByRole("region", { name: "Connections" });
    fireEvent.click(within(list).getByRole("switch", { name: "email" }));
    await waitFor(() => expect(api.put).toHaveBeenCalled());
    const [path, body] = api.put.mock.calls[0];
    expect(path).toBe(`/agents/${AGENT_ID}/narrowing`);
    expect(body).toEqual({
      narrowing: { tools: { email: { enabled: false, connection_id: null } } },
    });
  });
});

describe("the agent page's settings", () => {
  it("has no autonomy panel", async () => {
    serve();
    await openTab("config");
    await screen.findByText("Role");
    expect(screen.queryByText(/Autonomy/)).toBeNull();
  });
});
