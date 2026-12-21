// The hire wizard's "Was darf er?" step: between Tools and Auslöser, with
// the department as the context of every catalog, check and interpret call,
// and the rules sent with the hire.
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi, beforeEach } from "vitest";
// Pointer-capture stubs Radix Select needs in jsdom.
import "./setup";
import { NewAgentDialog } from "@/components/new-agent-dialog";
import type { ConnectionActions } from "@/lib/guardrail-rules";
import { toast } from "sonner";

const { navigateMock } = vi.hoisted(() => ({ navigateMock: vi.fn() }));

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return { ...actual, useNavigate: () => navigateMock };
});

const departments = [
  { id: "dept-a", name: "Vertrieb" },
  { id: "dept-b", name: "Support" },
];

const connections = [
  {
    id: "conn-1",
    name: "Odoo",
    transport: "stdio",
    serverUrl: "",
    command: "",
    args: [],
    departmentId: null,
    connected: true,
    scopes: [],
    health: {},
    credentialType: null as string | null,
    guardrailPresets: [] as unknown[],
    guardrailLibrary: null,
    hasValueSpec: false,
    pluginName: null,
  },
];

const createAgentMock = vi.fn().mockResolvedValue({ id: "new-agent-id", currentVersionNo: 1 });
const createTriggerMock = vi.fn().mockResolvedValue({});
const credentialTypesMock = vi.fn().mockReturnValue({ data: [] });
const credentialsMock = vi.fn().mockReturnValue({ data: [] });
const connectionsMock = vi.fn().mockReturnValue({ data: connections });
const createLoginMock = vi.fn();
const createCredentialMock = vi.fn();
const departmentToolsMock = vi.fn().mockReturnValue({
  data: { tools: { Odoo: { enabled: true, read: true, modify: true } } },
});

vi.mock("@/lib/hooks", () => ({
  useKnownAssistant: () => ({ data: undefined }),
  useMyPersonalDepartment: () => ({ data: undefined }),
  useOpenMyPersonalDepartment: () => ({ mutate: () => {}, mutateAsync: async () => ({}) }),
  usePersonalTemplates: () => ({ data: [] }),
  useAgentTemplates: () => ({ data: [] }),
  useHirePersonalTemplate: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useInstantiateAgentTemplate: () => ({ mutateAsync: vi.fn(), isPending: false, reset: () => {} }),
  useModels: () => ({ data: [{ id: "m1", name: "GPT", provider: "OpenAI" }] }),
  useModelProviders: () => ({ data: [] }),
  useMcpConnections: () => connectionsMock(),
  useTriggerEvents: () => ({ data: [] }),
  useCredentialTypes: () => credentialTypesMock(),
  useCredentials: () => credentialsMock(),
  useCreateCredential: () => ({ mutateAsync: createCredentialMock, isPending: false }),
  useCreateMcpLogin: () => ({ mutateAsync: createLoginMock }),
  useDepartmentTools: () => departmentToolsMock(),
  useDepartments: () => ({ data: { items: departments, totalCount: departments.length } }),
  useCreateAgent: () => ({ mutateAsync: createAgentMock, isPending: false, reset: () => {} }),
  useCreateAgentTrigger: () => ({ mutateAsync: createTriggerMock }),
  useAuth: () => ({ data: { organisationTimezone: "Europe/Berlin" } }),
}));

const setNarrowingMock = vi.fn().mockResolvedValue({});
vi.mock("@/lib/hooks-agent-detail", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks-agent-detail")>();
  return { ...actual, useSetAgentNarrowing: () => ({ mutateAsync: setNarrowingMock }) };
});

const publishHireMock = vi.fn().mockResolvedValue(undefined);
vi.mock("@/lib/agent-versions", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/agent-versions")>();
  return { ...actual, usePublishHireFollowUps: () => ({ mutateAsync: publishHireMock }) };
});

// An administrator: sees every organisation login in the login dropdown.
vi.mock("@/lib/governance-hooks", () => ({ useMay: () => () => true }));
const { myConnectionsMock, apiPutMock } = vi.hoisted(() => ({
  myConnectionsMock: vi.fn().mockReturnValue({ data: [] }),
  apiPutMock: vi.fn().mockResolvedValue({}),
}));
vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return { ...actual, useMyConnections: () => myConnectionsMock() };
});
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, put: apiPutMock, get: g.apiGet } };
});

const g = vi.hoisted(() => ({
  catalog: vi.fn(),
  check: vi.fn(),
  interpret: vi.fn(),
  apiGet: vi.fn(),
}));
vi.mock("@/lib/guardrails-api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/guardrails-api")>();
  return {
    ...actual,
    useGuardrailCatalog: (connections: readonly string[], target: unknown) =>
      g.catalog(connections, target),
    useCheckRules: () => ({ mutateAsync: g.check }),
    useInterpretRule: () => ({ mutateAsync: g.interpret }),
  };
});

// Odoo here takes no login (no credential type): no catalogue system offers
// it, so the gallery shows it as a custom server (R14).
vi.mock("@/lib/systems", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/systems")>();
  return { ...actual, useSystems: () => ({ data: [] }) };
});

vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

function renderDialog(defaultDepartmentId?: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={qc}>
      <NewAgentDialog open onOpenChange={() => {}} defaultDepartmentId={defaultDepartmentId} />
    </QueryClientProvider>,
  );
  // The start step: from scratch (the default) -> name & role.
  fireEvent.click(screen.getByRole("button", { name: /Next/i }));
  return view;
}

/** Picks `name` in the login dropdown of the tool tile. */
function pickLogin(name: RegExp) {
  // Radix opens its select from the keyboard in jsdom (no PointerEvent).
  const trigger = screen.getByRole("combobox", { name: /Login for/i });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
  fireEvent.click(screen.getByRole("option", { name }));
}

function fillIdentityAndGoToTools() {
  fireEvent.change(screen.getByPlaceholderText(/Nova, Atlas, Miro/i), {
    target: { value: "Nora" },
  });
  fireEvent.change(screen.getByPlaceholderText(/Customer service/i), {
    target: { value: "Sales" },
  });
  fireEvent.click(screen.getByRole("button", { name: /Next/i })); // -> LLM
  fireEvent.click(screen.getByRole("button", { name: /Next/i })); // -> Tools
}

beforeEach(() => {
  createAgentMock.mockClear();
  createTriggerMock.mockClear();
  navigateMock.mockClear();
  credentialTypesMock.mockReset();
  credentialTypesMock.mockReturnValue({ data: [] });
  credentialsMock.mockReset();
  credentialsMock.mockReturnValue({ data: [] });
  connectionsMock.mockReset();
  connectionsMock.mockReturnValue({ data: connections });
  createLoginMock.mockReset();
  createCredentialMock.mockReset();
  setNarrowingMock.mockClear();
  publishHireMock.mockClear();
  myConnectionsMock.mockReset();
  myConnectionsMock.mockReturnValue({ data: [] });
  apiPutMock.mockClear();
  departmentToolsMock.mockReset();
  departmentToolsMock.mockReturnValue({
    data: { tools: { Odoo: { enabled: true, read: true, modify: true } } },
  });
});

const ODOO_ACTIONS: ConnectionActions = {
  connection: "Odoo",
  label: "Odoo",
  schemaKnown: true,
  connectionFields: [],
  actions: [
    {
      tool: "partner_read",
      label: "Read contact",
      kind: "read",
      tier: "read",
      right: "read",
      fields: [],
    },
    {
      tool: "invoice_send",
      label: "Send invoice",
      kind: "outward",
      tier: "outward",
      right: "modify",
      fields: [],
    },
  ],
};

function goToRules() {
  fillIdentityAndGoToTools();
  // The custom server's tile in the systems gallery.
  fireEvent.click(screen.getByRole("button", { name: /Odoo/ }));
  fireEvent.click(screen.getByRole("button", { name: /Next/i }));
}

/** The "N rules were not saved" toast lists `text` as an item and stays. */
function expectUnsavedListed(text: string) {
  const call = vi
    .mocked(toast.error)
    .mock.calls.find(([title]) => title === "1 rule was not saved");
  expect(call).toBeDefined();
  expect(call![1]).toMatchObject({ duration: Infinity });
  const { container, unmount } = render(<>{call![1]!.description as React.ReactNode}</>);
  expect(within(container).getByRole("listitem")).toHaveTextContent(text);
  unmount();
}

function setRow(tool: string, state: RegExp) {
  const row = screen.getByTestId(`action-row-Odoo-${tool}`);
  fireEvent.click(within(row).getByRole("radio", { name: state }));
}

beforeEach(() => {
  g.catalog.mockReset();
  g.catalog.mockReturnValue({ data: { actions: [ODOO_ACTIONS], internalDomains: [] } });
  g.check.mockReset();
  g.check.mockResolvedValue([]);
  g.interpret.mockReset();
  g.apiGet.mockReset();
});

describe("NewAgentDialog: the 'Was darf er?' step", () => {
  it("shows 'Was darf er?' as step 5 of 6, between Tools and Auslöser", async () => {
    renderDialog();
    await screen.findByText("Hire a new agent");
    fillIdentityAndGoToTools();
    expect(screen.getByText(/Step 4 of 6/)).toBeInTheDocument();
    // The custom server's tile in the systems gallery.
    fireEvent.click(screen.getByRole("button", { name: /Odoo/ }));
    fireEvent.click(screen.getByRole("button", { name: /Next/i }));
    expect(screen.getByText(/Step 5 of 6/)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "What may it do?" })).toBeInTheDocument();
    // Before the agent exists the department is the context.
    expect(g.catalog).toHaveBeenCalledWith(["Odoo"], { departmentId: "dept-a" });
    // The default tile is Ausgewogen.
    expect(screen.getByRole("radio", { name: /Balanced/ })).toHaveAttribute("aria-checked", "true");
    fireEvent.click(screen.getByRole("button", { name: /Next/i }));
    expect(screen.getByText(/Step 6 of 6/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Hire agent/i })).toBeInTheDocument();
  });

  it("lets Next through while a rule is still being translated", async () => {
    g.interpret.mockReturnValue(new Promise(() => {}));
    renderDialog();
    await screen.findByText("Hire a new agent");
    goToRules();
    const field = screen.getByRole("textbox", { name: /In your own words/ });
    fireEvent.change(field, { target: { value: "frag mich bei Kunden aus Bayern" } });
    fireEvent.keyDown(field, { key: "Enter" });
    await waitFor(() => expect(g.interpret).toHaveBeenCalled());
    expect(g.interpret.mock.calls[0][0]).toMatchObject({
      text: "frag mich bei Kunden aus Bayern",
      connections: ["Odoo"],
      target: { departmentId: "dept-a" },
    });
    const next = screen.getByRole("button", { name: /Next/i });
    expect(next).toBeEnabled();
    fireEvent.click(next);
    expect(screen.getByText(/Step 6 of 6/)).toBeInTheDocument();
  });

  it("pairs each check result with the rule that was sent", async () => {
    g.check.mockImplementation(async ({ rules }: { rules: { id: string }[] }) =>
      rules.map((r) => ({ id: r.id, check: "checkable", detail: {} })),
    );
    renderDialog();
    await screen.findByText("Hire a new agent");
    goToRules();
    setRow("invoice_send", /Never/);
    await waitFor(() => expect(g.check).toHaveBeenCalled());
    const input = g.check.mock.calls.at(-1)![0];
    expect(input.target).toEqual({ departmentId: "dept-a" });
    expect(input.connections).toEqual(["Odoo"]);
    expect(input.rules).toEqual([
      expect.objectContaining({
        scope: { connection: "Odoo", tool: "invoice_send" },
        state: "never",
      }),
    ]);
    expect(await screen.findByText(/checkable/)).toBeInTheDocument();
  });

  it("hires with basic 'ausgewogen' and the rules", async () => {
    renderDialog();
    await screen.findByText("Hire a new agent");
    goToRules();
    setRow("invoice_send", /Never/);
    fireEvent.click(screen.getByRole("button", { name: /Next/i }));
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(createAgentMock).toHaveBeenCalled());
    const body = createAgentMock.mock.calls[0][0];
    expect(body.guardrails).toEqual({
      schemaVersion: 1,
      ownActions: [],
      basic: "ausgewogen",
      rules: [
        expect.objectContaining({
          scope: { connection: "Odoo", tool: "invoice_send" },
          state: "never",
          accepted: true,
          origin: "user",
        }),
      ],
    });
    // The rule set rides with the hire, never through the narrowing.
    expect(body.guardrails.rules[0]).not.toHaveProperty("status");
  });

  it("proposes free/busy-only rules for 'Independent' with email and hires with them", async () => {
    g.catalog.mockReturnValue({
      data: {
        actions: [
          {
            ...ODOO_ACTIONS,
            actions: [
              ...ODOO_ACTIONS.actions,
              {
                tool: "contacts_get",
                label: "Read contact card",
                kind: "read",
                tier: "read",
                right: "read",
                fields: [],
              },
            ],
            selbststaendigSuggestions: [
              {
                key: "free_busy_only",
                state: "never",
                tools: ["contacts_get", "calendar_get_event"],
                reasonEn: "So it never tells strangers about appointments or contacts",
                reasonDe: "Damit er Fremden keine Termin- oder Kontaktdaten verrät",
              },
            ],
          },
        ],
        internalDomains: [],
      },
    });
    renderDialog();
    await screen.findByText("Hire a new agent");
    goToRules();
    const tiles = screen.getByRole("radiogroup", { name: "Starting point" });
    fireEvent.click(within(tiles).getByRole("radio", { name: /Independent/ }));
    const reason = "So it never tells strangers about appointments or contacts";
    expect(await screen.findByText(new RegExp(reason))).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Next/i }));
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(createAgentMock).toHaveBeenCalled());
    const body = createAgentMock.mock.calls[0][0];
    expect(body.guardrails.basic).toBe("selbststaendig");
    expect(body.guardrails.rules).toEqual([
      expect.objectContaining({
        scope: { connection: "Odoo", tool: "contacts_get" },
        state: "never",
        accepted: false,
        origin: "user",
        text: reason,
      }),
    ]);
  });

  it("hires with the basic setting the person picked", async () => {
    renderDialog();
    await screen.findByText("Hire a new agent");
    goToRules();
    fireEvent.click(screen.getByRole("radio", { name: /Careful/ }));
    fireEvent.click(screen.getByRole("button", { name: /Next/i }));
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(createAgentMock).toHaveBeenCalled());
    expect(createAgentMock.mock.calls[0][0].guardrails).toEqual({
      schemaVersion: 1,
      ownActions: [],
      basic: "vorsichtig",
      rules: [],
    });
  });

  it("saves a rule on a tool granted after the hire once the tool is granted", async () => {
    // The department does not offer Odoo: it is granted to this agent alone
    // after the hire, so its rule can only be saved after that.
    departmentToolsMock.mockReturnValue({ data: { tools: {} } });
    g.apiGet.mockResolvedValue({
      basic: "ausgewogen",
      rules: [
        {
          id: "dept-rule",
          scope: { connection: "Other" },
          state: "never",
          conditions: [],
          accepted: true,
          origin: "migrated",
          status: { check: "checkable", detail: {} },
        },
      ],
      actions: [],
      adminRows: [],
      mayEdit: true,
      internalDomains: [],
    });
    renderDialog();
    await screen.findByText("Hire a new agent");
    goToRules();
    setRow("invoice_send", /Never/);
    fireEvent.click(screen.getByRole("button", { name: /Next/i }));
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(publishHireMock).toHaveBeenCalled());
    expect(createAgentMock.mock.calls[0][0].guardrails.rules).toEqual([]);
    // Granted as assignment only.
    expect(setNarrowingMock).toHaveBeenCalledWith({
      agentId: "new-agent-id",
      narrowing: { tools: { Odoo: { enabled: true, connection_id: null } } },
    });
    const put = apiPutMock.mock.calls.find(([path]) => path === "/agents/new-agent-id/guardrails");
    expect(put).toBeDefined();
    expect(put![1].basic).toBe("ausgewogen");
    expect(put![1].rules.map((r: { id: string }) => r.id)).toContain("dept-rule");
    expect(put![1].rules).toContainEqual(
      expect.objectContaining({
        scope: { connection: "Odoo", tool: "invoice_send" },
        state: "never",
      }),
    );
    // Before the publish: the hire publishes it.
    expect(apiPutMock.mock.invocationCallOrder[0]).toBeLessThan(
      publishHireMock.mock.invocationCallOrder[0],
    );
  });

  it("names every rule it could not save when the late grant fails, until dismissed", async () => {
    departmentToolsMock.mockReturnValue({ data: { tools: {} } });
    setNarrowingMock.mockRejectedValueOnce(new Error("refused"));
    renderDialog();
    await screen.findByText("Hire a new agent");
    goToRules();
    setRow("invoice_send", /Never/);
    fireEvent.click(screen.getByRole("button", { name: /Next/i }));
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(vi.mocked(toast.error)).toHaveBeenCalledWith(
        "1 rule was not saved",
        expect.objectContaining({ duration: Infinity }),
      ),
    );
    expectUnsavedListed("Send invoice");
    expect(apiPutMock.mock.calls.some(([path]) => path === "/agents/new-agent-id/guardrails")).toBe(
      false,
    );
  });

  it("drops a check answer that arrives after a newer one", async () => {
    let first: (v: unknown) => void = () => {};
    g.check
      .mockImplementationOnce(() => new Promise((resolve) => (first = resolve)))
      .mockImplementation(async ({ rules }: { rules: { id: string }[] }) =>
        rules.map((r) => ({ id: r.id, check: "uncheckable", detail: {} })),
      );
    renderDialog();
    await screen.findByText("Hire a new agent");
    goToRules();
    setRow("invoice_send", /Never/);
    await waitFor(() => expect(g.check).toHaveBeenCalledTimes(1));
    const firstRules = g.check.mock.calls[0][0].rules as { id: string }[];
    // A second change; its answer arrives first.
    fireEvent.click(screen.getByRole("radio", { name: /Careful/ }));
    setRow("invoice_send", /With approval/);
    await waitFor(() => expect(g.check).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(/not checkable/)).toBeInTheDocument();
    // The old answer, for the old rules, comes in late and is ignored.
    first(firstRules.map((r) => ({ id: r.id, check: "checkable", detail: {} })));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.getByText(/not checkable/)).toBeInTheDocument();
    expect(screen.queryByText(/✅ checkable/)).toBeNull();
  });

  it("names the rules it could not save when the grant works but the save fails", async () => {
    departmentToolsMock.mockReturnValue({ data: { tools: {} } });
    vi.mocked(toast.error).mockClear();
    g.apiGet.mockRejectedValue(new Error("down"));
    renderDialog();
    await screen.findByText("Hire a new agent");
    goToRules();
    setRow("invoice_send", /Never/);
    fireEvent.click(screen.getByRole("button", { name: /Next/i }));
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(vi.mocked(toast.error)).toHaveBeenCalledWith(
        "1 rule was not saved",
        expect.anything(),
      ),
    );
    expectUnsavedListed("Send invoice");
  });
});
