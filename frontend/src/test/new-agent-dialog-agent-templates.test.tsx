// The hire wizard can start from an existing agent: a switch above the
// gallery shows the capa templates (default) or the agents the person sees
// and those shared as templates. Picking one fills the wizard from the
// agent's published version (`/hire-copy/preview`), lists the systems it uses
// as optional logins, says what the copy leaves out, and the hire goes to
// `POST /agents/{id}/hire-copy`.
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({
  navigate: vi.fn(),
  instantiate: vi.fn(),
  createAgent: vi.fn(),
  get: vi.fn(),
  post: vi.fn(),
  catalog: [] as unknown[],
  german: false,
  openMine: vi.fn(),
  openMineAsync: vi.fn(),
  personalDept: null as null | Record<string, unknown>,
  departments: [] as unknown[],
  events: [] as unknown[],
}));

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return { ...actual, useNavigate: () => m.navigate };
});

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, get: m.get, post: m.post, put: vi.fn() } };
});

const SALES = { id: "d1", name: "Sales", kind: "standard" };
const PERSONAL = { id: "p1", name: "Ada Lovelace", kind: "personal" };

const ODOO = {
  integration: "odoo",
  label: "Odoo",
  kind: "credential",
  provider: null,
  credentialType: "odoo_api",
  available: true,
  toolKey: "odoo",
  installed: true,
};

const IVY = {
  kind: "agent",
  id: "ag1",
  label: "Invoice Ivy",
  roleTitle: "Accounts clerk",
  summary: "Checks every incoming invoice",
  avatarSeed: "Invoice Ivy",
  scope: "department",
  departmentName: "Finance",
  sharedBy: null,
  systems: ["odoo"],
  hasTriggers: true,
  knowledgeDropped: 2,
  skillsDropped: 1,
  requiresInstall: false,
  canInstall: false,
  triggerToken: "tt1",
};
const MAX = {
  ...IVY,
  kind: "agent_shared",
  id: "ag2",
  label: "Mail Max",
  roleTitle: "Mail helper",
  summary: "Sorts the mailbox",
  avatarSeed: "Mail Max",
  scope: "personal",
  departmentName: null,
  sharedBy: "Grace Hopper",
  systems: [],
  hasTriggers: false,
  knowledgeDropped: 0,
  skillsDropped: 0,
  triggerToken: null,
};

const IVY_PREVIEW = {
  name: "Invoice Ivy",
  roleTitle: "Accounts clerk",
  mission: "You check every incoming invoice against its purchase order, line by line.",
  triggers: [{ kind: "cron", taskText: "Check the invoices", cronExpression: "0 8 * * 1-5" }],
  triggerToken: "tt1",
  connectionsOptional: [ODOO],
  dropped: { knowledge: 2, skills: 1, rules: 1 },
  modelConfigId: "m2",
  modelName: "Claude",
};

vi.mock("@/lib/hooks", () => ({
  useKnownAssistant: () => ({ data: undefined }),
  useModels: () => ({
    data: [
      { id: "m1", name: "GPT", provider: "OpenAI" },
      { id: "m2", name: "Claude", provider: "Anthropic" },
    ],
  }),
  useModelProviders: () => ({ data: [] }),
  useMcpConnections: () => ({ data: [] }),
  useTriggerEvents: () => ({ data: m.events }),
  useTriggerSettingOptions: () => ({ data: undefined, isLoading: false }),
  useCredentialTypes: () => ({ data: [] }),
  useCredentials: (type?: string) => ({
    data: [
      { id: "o-odoo", name: "Odoo org login", credentialType: "odoo_api", allDepartments: true },
    ].filter((c) => c.credentialType === type),
  }),
  useCreateCredential: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCreateMcpLogin: () => ({ mutateAsync: vi.fn() }),
  useDepartmentTools: () => ({ data: { tools: {} } }),
  useDepartments: () => ({ data: { items: m.departments, totalCount: m.departments.length } }),
  useCreateAgent: () => ({ mutateAsync: m.createAgent, isPending: false, reset: () => {} }),
  useCreateAgentTrigger: () => ({ mutateAsync: vi.fn() }),
  useAuth: () => ({ data: { organisationTimezone: "Europe/Berlin" } }),
  useMyPersonalDepartment: () => ({ data: { enabled: true, department: m.personalDept } }),
  useOpenMyPersonalDepartment: () => ({ mutate: m.openMine, mutateAsync: m.openMineAsync }),
  usePersonalTemplates: () => ({ data: [] }),
  useAgentTemplates: () => ({
    data: [
      {
        capaId: "c-psy",
        name: "academic_psychologist",
        label: "Psychologist",
        summary: "Human behaviour",
        agent: { name: "Psychologist", roleTitle: "Psychologist", mission: "Coach.", triggers: [] },
      },
    ],
  }),
  useHirePersonalTemplate: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useInstantiateAgentTemplate: () => ({
    mutateAsync: m.instantiate,
    isPending: false,
    reset: () => {},
  }),
}));

// German where a test checks the exact German copy, English elsewhere.
vi.mock("@/lib/i18n", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/i18n")>();
  const t = (en: string, de?: string) => (m.german ? (de ?? en) : en);
  return { ...actual, useT: () => t };
});
vi.mock("@/lib/governance-hooks", () => ({ useMay: () => () => true }));
vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return { ...actual, useMyConnections: () => ({ data: [] }) };
});
vi.mock("@/components/connections/connect-dialog", () => ({ ConnectDialog: () => null }));
vi.mock("@/lib/hooks-agent-detail", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks-agent-detail")>();
  return { ...actual, useSetAgentNarrowing: () => ({ mutateAsync: vi.fn() }) };
});
vi.mock("@/lib/agent-versions", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/agent-versions")>();
  return { ...actual, usePublishHireFollowUps: () => ({ mutateAsync: vi.fn() }) };
});
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() } }));

import "./setup";
import { NewAgentDialog } from "@/components/new-agent-dialog";
import { ApiError } from "@/lib/api";

function renderDialog(props: Partial<Parameters<typeof NewAgentDialog>[0]> = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <NewAgentDialog open onOpenChange={() => {}} defaultDepartmentId="d1" {...props} />
    </QueryClientProvider>,
  );
}

const next = () => fireEvent.click(screen.getByRole("button", { name: /^Next/i }));
const catalogCalls = () =>
  m.get.mock.calls.map((c) => String(c[0])).filter((p) => p.startsWith("/agent-templates/catalog"));

function pickLogin(name: RegExp) {
  const trigger = screen.getByRole("combobox", { name: /Login for Odoo/i });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
  fireEvent.click(screen.getByRole("option", { name }));
}

beforeEach(() => {
  window.localStorage.clear();
  m.german = false;
  m.openMine.mockReset();
  m.openMineAsync.mockReset().mockImplementation(async () => {
    // As the hook does: the opened department is now the member's own.
    m.personalDept = PERSONAL;
    return { enabled: true, department: PERSONAL };
  });
  m.departments = [SALES];
  m.events = [];
  m.createAgent.mockReset().mockResolvedValue({ id: "a-new", currentVersionNo: 1 });
  m.navigate.mockReset();
  m.instantiate.mockReset().mockResolvedValue({ agentId: "a-psy" });
  m.createAgent.mockReset();
  m.catalog = [IVY, MAX];
  m.personalDept = null;
  m.get.mockReset().mockImplementation(async (path: string) => {
    if (path.startsWith("/agent-templates/catalog")) return m.catalog;
    if (path.startsWith("/agents/ag1/hire-copy/preview")) return IVY_PREVIEW;
    if (path.startsWith("/agents/ag2/hire-copy/preview"))
      return {
        ...IVY_PREVIEW,
        name: "Mail Max",
        roleTitle: "Mail helper",
        mission: "You sort the mailbox.",
        triggers: [],
        triggerToken: null,
        connectionsOptional: [],
        dropped: { knowledge: 0, skills: 0 },
        modelConfigId: null,
        modelName: null,
      };
    throw new Error(`unexpected GET ${path}`);
  });
  m.post.mockReset().mockResolvedValue({
    agentId: "a-copy",
    triggersOff: [],
    dropped: { knowledge: 2, skills: 1 },
  });
});

describe("NewAgentDialog from an existing agent", () => {
  it("switches between capa templates (default) and existing agents", async () => {
    m.german = true;
    renderDialog();
    const capas = screen.getByRole("radio", { name: "Capa-Vorlagen" });
    const agents = screen.getByRole("radio", { name: "Bestehende Agenten" });
    expect(capas).toBeChecked();
    expect(agents).not.toBeChecked();
    expect(screen.getByRole("button", { name: /Psychologist/ })).toBeInTheDocument();
    expect(catalogCalls()).toEqual([]);

    fireEvent.click(agents);
    await screen.findByRole("button", { name: /Invoice Ivy/ });
    expect(catalogCalls()).toEqual(["/agent-templates/catalog?view=agents"]);
    expect(screen.queryByRole("button", { name: /Psychologist/ })).toBeNull();
    // A shared agent is tagged; From scratch still leads the grid.
    expect(screen.getByRole("button", { name: /Mail Max/ })).toHaveTextContent(/Geteilt/);
    expect(screen.getByRole("button", { name: /Invoice Ivy/ })).not.toHaveTextContent(/Geteilt/);
    const scratch = screen.getByRole("button", { name: /Von Grund auf/i });
    expect(scratch.parentElement?.firstElementChild).toBe(scratch);
  });

  it("says so when there is no agent to start from", async () => {
    m.catalog = [];
    m.german = true;
    renderDialog();
    fireEvent.click(screen.getByRole("radio", { name: "Bestehende Agenten" }));
    expect(
      await screen.findByText("Noch keine Agenten, die du als Vorlage nutzen kannst."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Von Grund auf/i })).toBeInTheDocument();
  });

  it("fills the wizard from the agent, offers its systems as optional logins and hires a copy", async () => {
    renderDialog();
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Invoice Ivy/ }));
    next();
    // The full published mission, not the tile's summary.
    expect(await screen.findByDisplayValue(IVY_PREVIEW.mission)).toBeInTheDocument();
    expect(screen.getByDisplayValue("Invoice Ivy")).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/Customer service/i)).toHaveValue("Accounts clerk");
    expect(m.get).toHaveBeenCalledWith("/agents/ag1/hire-copy/preview?departmentId=d1");
    // The target follows the hirer: standard departments (personal one not opened).
    expect(screen.getByRole("option", { name: "Sales" })).toBeInTheDocument();
    fireEvent.change(screen.getByDisplayValue("Invoice Ivy"), { target: { value: "Ivy 2" } });
    next(); // -> model
    next(); // -> tools
    // What the copy leaves out.
    expect(
      screen.getByText(/2 knowledge sources, 1 skills not carried over — no access/),
    ).toBeInTheDocument();
    // ... and the source's rules that do not fit the department.
    expect(screen.getByText(/1 rules not carried over — they do not fit/)).toBeInTheDocument();
    // Every login is optional: the wizard may go on without one.
    expect(screen.getByRole("button", { name: /^Next/i })).toBeEnabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /Odoo/ }));
    pickLogin(/Odoo org login/);
    next(); // -> launch
    expect(screen.getByText(/Check the invoices/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.post).toHaveBeenCalledWith("/agents/ag1/hire-copy", {
        departmentId: "d1",
        name: "Ivy 2",
        roleTitle: "Accounts clerk",
        // Never seen before opening: filled from the preview.
        mission: IVY_PREVIEW.mission,
        avatarColor: expect.any(String),
        modelConfigId: "m2",
        optionalConnections: [{ integration: "odoo", credentialId: "o-odoo" }],
        triggerToken: "tt1",
      }),
    );
    expect(m.instantiate).not.toHaveBeenCalled();
    expect(m.createAgent).not.toHaveBeenCalled();
    expect(m.navigate).toHaveBeenCalledWith({ to: "/agents/$id", params: { id: "a-copy" } });
  });

  it("hires a copy into the hirer's own personal department as an owner hire", async () => {
    m.personalDept = PERSONAL;
    renderDialog({ defaultDepartmentId: "p1" });
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Mail Max/ }));
    next();
    expect(await screen.findByDisplayValue("You sort the mailbox.")).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Ada Lovelace" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Sales" })).toBeInTheDocument();
    next();
    next();
    expect(screen.queryByText(/not carried over/)).toBeNull();
    next();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.post).toHaveBeenCalledWith(
        "/agents/ag2/hire-copy",
        expect.objectContaining({ departmentId: "p1", name: "Mail Max", confirmShare: true }),
      ),
    );
  });

  it("shows the model the copy runs on and sends exactly that one", async () => {
    renderDialog();
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Invoice Ivy/ }));
    next();
    await screen.findByDisplayValue(IVY_PREVIEW.mission);
    next(); // -> model: the source's model is the one picked
    expect(screen.getByRole("radio", { name: /Claude/ })).toBeChecked();
    expect(screen.getByRole("radio", { name: /GPT/ })).not.toBeChecked();
    next(); // -> tools
    next(); // -> launch
    expect(screen.getByText("Claude")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.post).toHaveBeenCalledWith(
        "/agents/ag1/hire-copy",
        expect.objectContaining({ modelConfigId: "m2" }),
      ),
    );
  });

  it("sends the model the person picked instead", async () => {
    renderDialog();
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Invoice Ivy/ }));
    next();
    await screen.findByDisplayValue(IVY_PREVIEW.mission);
    next();
    fireEvent.click(screen.getByRole("radio", { name: /GPT/ }));
    next();
    next();
    expect(screen.getByText("GPT")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.post).toHaveBeenCalledWith(
        "/agents/ag1/hire-copy",
        expect.objectContaining({ modelConfigId: "m1" }),
      ),
    );
  });

  it("runs a copy whose model cannot run here on the organisation's default", async () => {
    renderDialog();
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Mail Max/ }));
    next();
    await screen.findByDisplayValue("You sort the mailbox.");
    next();
    expect(screen.getByRole("radio", { name: /Claude/ })).not.toBeChecked();
    expect(screen.getByRole("radio", { name: /GPT/ })).not.toBeChecked();
    next();
    next();
    expect(screen.getByText(/Organisation default/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.post).toHaveBeenCalledWith(
        "/agents/ag2/hire-copy",
        expect.objectContaining({ modelConfigId: null }),
      ),
    );
  });

  it("does not open a personal department for a colleague's shared personal agent", async () => {
    renderDialog();
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Mail Max/ }));
    next();
    await screen.findByDisplayValue("You sort the mailbox.");
    expect(m.openMine).not.toHaveBeenCalled();
    expect(m.openMineAsync).not.toHaveBeenCalled();
  });

  it("starts from scratch clean after the agent changed under the hire", async () => {
    m.post.mockRejectedValue(
      new ApiError("conflict", 409, { detail: { error: "source_changed" } }),
    );
    renderDialog();
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Invoice Ivy/ }));
    next();
    await screen.findByDisplayValue(IVY_PREVIEW.mission);
    next();
    next();
    next();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    // Back at the start, nothing of the agent left in the wizard.
    const scratch = await screen.findByRole("button", { name: /From scratch/i });
    fireEvent.click(scratch);
    next();
    expect(screen.queryByDisplayValue(IVY_PREVIEW.mission)).toBeNull();
    expect(screen.queryByDisplayValue("Invoice Ivy")).toBeNull();
    fireEvent.change(screen.getByPlaceholderText(/Nova, Atlas, Miro/i), {
      target: { value: "Nora" },
    });
    fireEvent.change(screen.getByPlaceholderText(/Customer service/i), {
      target: { value: "Helper" },
    });
    next();
    next();
    // From scratch the wizard has the rules step a copy skips.
    next();
    next();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.createAgent).toHaveBeenCalledWith(
        expect.objectContaining({ name: "Nora", roleTitle: "Helper", mission: "" }),
      ),
    );
  });

  it("opens past the gallery with an initial agent template picked", async () => {
    renderDialog({ initialTemplate: { kind: "agent_shared", id: "ag2" } });
    expect(await screen.findByDisplayValue("You sort the mailbox.")).toBeInTheDocument();
    expect(screen.queryByRole("radio", { name: "Existing agents" })).toBeNull();
  });

  it("offers the personal department before it is opened, and opens it only on the last step", async () => {
    renderDialog();
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Mail Max/ }));
    next();
    await screen.findByDisplayValue("You sort the mailbox.");
    const mine = screen.getByRole("option", { name: "My personal department" });
    fireEvent.change(mine.closest("select") as HTMLSelectElement, {
      target: { value: "personal:new" },
    });
    next();
    next();
    next();
    expect(m.openMineAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /Open my personal department/i }));
    // Opened, the target moved there, its preview shown -- not hired yet.
    expect(await screen.findByText(/Your personal department is open\. Check/)).toBeInTheDocument();
    expect(m.openMineAsync).toHaveBeenCalledTimes(1);
    expect(m.get).toHaveBeenCalledWith("/agents/ag2/hire-copy/preview?departmentId=p1");
    expect(m.post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.post).toHaveBeenCalledWith(
        "/agents/ag2/hire-copy",
        expect.objectContaining({
          departmentId: "p1",
          mission: "You sort the mailbox.",
          confirmShare: true,
        }),
      ),
    );
    expect(m.openMineAsync).toHaveBeenCalledTimes(1);
    expect(m.openMine).not.toHaveBeenCalled();
  });

  it("shows a copy's triggers after opening the personal department and hires only on confirm", async () => {
    m.departments = [];
    m.events = [
      {
        source: "odoo",
        type: "odoo.message_received",
        label: "New message",
        labelTranslations: {},
        description: "",
        descriptionTranslations: {},
        polled: true,
        toolKey: "odoo",
        config: [
          {
            key: "contains",
            label: "Only messages containing",
            labelTranslations: {},
            kind: "text",
            default: "",
            defaultFrom: "",
          },
        ],
        editorLabel: "On a new message",
        editorLabelTranslations: {},
        sourceLabel: "Odoo",
        sourceLabelTranslations: {},
      },
    ];
    const P1_PREVIEW = {
      ...IVY_PREVIEW,
      triggers: [
        ...IVY_PREVIEW.triggers,
        {
          kind: "event",
          taskText: "Answer the message",
          source: "odoo",
          eventType: "odoo.message_received",
          precondition: "only invoices",
        },
      ],
      triggerToken: "tt-p1",
    };
    const fallback = m.get.getMockImplementation()!;
    m.get.mockImplementation(async (path: string) =>
      path === "/agents/ag1/hire-copy/preview?departmentId=p1" ? P1_PREVIEW : fallback(path),
    );
    renderDialog({ defaultDepartmentId: undefined });
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Invoice Ivy/ }));
    next();
    expect(
      await screen.findByText(/Your personal department is opened at the last step/),
    ).toBeInTheDocument();
    expect(m.get.mock.calls.some((c) => String(c[0]).includes("hire-copy/preview"))).toBe(false);
    next();
    next();
    next();
    // Before opening: no trigger of the source is listed, and nothing is hired.
    expect(screen.queryByText(/Check the invoices/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Open my personal department/i }));
    expect(await screen.findByText(/Check the invoices/)).toBeInTheDocument();
    expect(m.post).not.toHaveBeenCalled();
    // The confirm step shows what the copy leaves out, its logins and model.
    expect(screen.getByText(/1 rules not carried over/)).toBeInTheDocument();
    expect(screen.getByText("Model: Claude")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: /Odoo/ }));
    pickLogin(/Odoo org login/);
    expect(await screen.findByText("Only if: only invoices")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Only messages containing/), {
      target: { value: "invoice" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(m.post).toHaveBeenCalledTimes(1));
    const [path, body] = m.post.mock.calls[0];
    expect(path).toBe("/agents/ag1/hire-copy");
    expect(body).toMatchObject({
      departmentId: "p1",
      triggerToken: "tt-p1",
      // Never seen before opening: filled from the preview.
      mission: IVY_PREVIEW.mission,
      modelConfigId: "m2",
      confirmShare: true,
      optionalConnections: [{ integration: "odoo", credentialId: "o-odoo" }],
      triggerSettings: [{ trigger: 1, settings: expect.objectContaining({ contains: "invoice" }) }],
    });
    expect(m.openMineAsync).toHaveBeenCalledTimes(1);
  });

  it("keeps the person's own edits when the personal department's preview arrives", async () => {
    m.departments = [];
    renderDialog({ defaultDepartmentId: undefined });
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Invoice Ivy/ }));
    next();
    await screen.findByText(/Your personal department is opened at the last step/);
    fireEvent.change(screen.getByDisplayValue("Invoice Ivy"), { target: { value: "My Ivy" } });
    next(); // -> model: the person picks one themselves
    fireEvent.click(screen.getByRole("radio", { name: /Claude/ }));
    fireEvent.click(screen.getByRole("radio", { name: /GPT/ }));
    next(); // -> tools
    next(); // -> launch
    fireEvent.click(screen.getByRole("button", { name: /Open my personal department/i }));
    await screen.findByText(/Your personal department is open\. Check/);
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(m.post).toHaveBeenCalledTimes(1));
    expect(m.post.mock.calls[0][1]).toMatchObject({
      departmentId: "p1",
      name: "My Ivy", // the person's edit survives
      roleTitle: "Accounts clerk",
      modelConfigId: "m1", // the model they picked
      mission: IVY_PREVIEW.mission, // left empty: filled from the preview
    });
  });

  it("keeps instructions the person wrote before the personal department was opened", async () => {
    m.departments = [];
    renderDialog({ defaultDepartmentId: undefined });
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Invoice Ivy/ }));
    next();
    await screen.findByText(/Your personal department is opened at the last step/);
    fireEvent.change(screen.getByPlaceholderText(/Customer service/i), {
      target: { value: "Clerk" },
    });
    const mission = screen.getAllByRole("textbox").find((el) => el.tagName === "TEXTAREA")!;
    fireEvent.change(mission, { target: { value: "My own instructions." } });
    next();
    next();
    next();
    fireEvent.click(screen.getByRole("button", { name: /Open my personal department/i }));
    await screen.findByText(/Your personal department is open\. Check/);
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(m.post).toHaveBeenCalledTimes(1));
    expect(m.post.mock.calls[0][1]).toMatchObject({
      name: "Invoice Ivy",
      roleTitle: "Clerk",
      mission: "My own instructions.",
      modelConfigId: "m2", // never picked: the source's, from the preview
    });
  });

  it("keeps the opened personal department selected after a failed hire", async () => {
    m.departments = [];
    m.post.mockRejectedValue(new Error("boom"));
    renderDialog({ defaultDepartmentId: undefined });
    fireEvent.click(screen.getByRole("radio", { name: "Existing agents" }));
    fireEvent.click(await screen.findByRole("button", { name: /Mail Max/ }));
    next();
    next();
    next();
    next();
    fireEvent.click(screen.getByRole("button", { name: /Open my personal department/i }));
    await screen.findByText(/Your personal department is open\. Check/);
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(m.post).toHaveBeenCalledTimes(1));
    // Still the real department: a retry hires, it does not open again.
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(m.post).toHaveBeenCalledTimes(2));
    expect(m.post.mock.calls[1][1]).toMatchObject({ departmentId: "p1" });
    expect(m.openMineAsync).toHaveBeenCalledTimes(1);
  });

  it("hires the Copilot card's agent into a personal department opened at the last step", async () => {
    // The card's "Ja" opens this dialog with the agent picked and no department.
    m.departments = [];
    renderDialog({
      initialTemplate: { kind: "agent_shared", id: "ag2" },
      defaultDepartmentId: undefined,
    });
    expect(
      await screen.findByText(/Your personal department is opened at the last step/),
    ).toBeInTheDocument();
    next();
    next();
    next();
    expect(m.openMineAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /Open my personal department/i }));
    await screen.findByText(/Your personal department is open\. Check/);
    expect(m.post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.post).toHaveBeenCalledWith(
        "/agents/ag2/hire-copy",
        expect.objectContaining({ departmentId: "p1", confirmShare: true }),
      ),
    );
    expect(m.openMineAsync).toHaveBeenCalledTimes(1);
  });

  it("opens past the gallery with an initial capa template picked", () => {
    renderDialog({ initialTemplate: { kind: "capa_installed", id: "c-psy" } });
    expect(screen.getByDisplayValue("Coach.")).toBeInTheDocument();
  });
});
