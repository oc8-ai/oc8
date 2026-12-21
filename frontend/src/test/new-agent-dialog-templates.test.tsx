// The hire wizard starts from a template: in the member's personal
// department a personal template (with their own login and consent in the
// tools step), elsewhere a department template. Picking one fills the wizard;
// what the person changes on top is sent with the hire.
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({
  navigate: vi.fn(),
  hirePersonal: vi.fn(),
  instantiate: vi.fn(),
  createAgent: vi.fn(),
  createTrigger: vi.fn(),
  personalDept: null as null | Record<string, unknown>,
}));

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return { ...actual, useNavigate: () => m.navigate };
});

const PERSONAL = { id: "p1", name: "Ada Lovelace", kind: "personal" };
const SALES = { id: "d1", name: "Sales", kind: "standard" };
const EMAIL = {
  integration: "email",
  label: "Email",
  kind: "credential",
  provider: null,
  credentialType: "mail_account",
  available: true,
};
const PREVIEW = {
  name: "Mail assistant",
  roleTitle: "Personal mail assistant",
  mission: "You look after your owner's mailbox.",
  triggers: [
    { kind: "event", source: "email", eventType: "mail.received", taskText: "Read the new email" },
    {
      kind: "event",
      source: "microsoft365",
      eventType: "mail.received",
      taskText: "Read the new email",
    },
  ],
};

vi.mock("@/lib/hooks", () => ({
  useKnownAssistant: () => ({ data: undefined }),
  useModels: () => ({ data: [{ id: "m1", name: "GPT", provider: "OpenAI" }] }),
  useModelProviders: () => ({ data: [] }),
  useMcpConnections: () => ({ data: [] }),
  useTriggerEvents: () => ({ data: [] }),
  useCredentialTypes: () => ({ data: [] }),
  useCredentials: () => ({ data: [] }),
  useCreateCredential: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCreateMcpLogin: () => ({ mutateAsync: vi.fn() }),
  useDepartmentTools: () => ({ data: { tools: {} } }),
  useDepartments: () => ({ data: { items: [SALES], totalCount: 1 } }),
  useCreateAgent: () => ({ mutateAsync: m.createAgent, isPending: false, reset: () => {} }),
  useCreateAgentTrigger: () => ({ mutateAsync: m.createTrigger }),
  useAuth: () => ({ data: { organisationTimezone: "Europe/Berlin" } }),
  useMyPersonalDepartment: () => ({
    data: { enabled: true, department: m.personalDept },
  }),
  useOpenMyPersonalDepartment: () => ({ mutate: () => {}, mutateAsync: async () => ({}) }),
  usePersonalTemplates: () => ({
    data: [
      {
        capaId: "c-mail",
        name: "personal_mail_assistant",
        label: "Personal mail assistant",
        summary: "Your own assistant for your mailbox",
        hireToken: "tok1",
        grants: { tools: ["email"], skills: [] },
        agent: PREVIEW,
        connectionsAny: [EMAIL],
        connectionsOptional: [],
      },
    ],
  }),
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
  useHirePersonalTemplate: () => ({ mutateAsync: m.hirePersonal, isPending: false }),
  useInstantiateAgentTemplate: () => ({
    mutateAsync: m.instantiate,
    isPending: false,
    reset: () => {},
  }),
}));

vi.mock("@/lib/governance-hooks", () => ({ useMay: () => () => true }));
vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return {
    ...actual,
    useMyConnections: () => ({
      data: [
        {
          id: "l1",
          kind: "credential",
          integration: "email",
          provider: null,
          credentialType: "mail_account",
          accountLabel: "ada@gmx.de",
          owner: "me",
          status: "ok",
        },
      ],
    }),
  };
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

function renderDialog(defaultDepartmentId: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <NewAgentDialog open onOpenChange={() => {}} defaultDepartmentId={defaultDepartmentId} />
    </QueryClientProvider>,
  );
}

const next = () => fireEvent.click(screen.getByRole("button", { name: /^Next/i }));

/** The start step: pick a template tile (or "From scratch"), then go on. */
function start(tile: RegExp) {
  fireEvent.click(screen.getByRole("button", { name: tile }));
  next();
}

/** Picks `name` in the login dropdown (Radix opens from the keyboard in jsdom). */
function pickLogin(name: RegExp) {
  const trigger = screen.getByRole("combobox", { name: /Login for/i });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
  fireEvent.click(screen.getByRole("option", { name }));
}

beforeEach(() => {
  m.navigate.mockReset();
  m.hirePersonal.mockReset().mockResolvedValue({ agentId: "a-mail", departmentId: "p1" });
  m.instantiate.mockReset().mockResolvedValue({ agentId: "a-psy" });
  m.createAgent.mockReset();
  m.createTrigger.mockReset().mockResolvedValue({});
  m.personalDept = PERSONAL;
});

describe("NewAgentDialog from a template", () => {
  it("starts from a template tile, fills the wizard and hires into the personal department", () => {
    renderDialog("d1");
    // Every template, personal and department ones, whatever department the
    // wizard was opened from.
    expect(screen.getByRole("button", { name: /From scratch/i })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByRole("button", { name: /Psychologist/ })).toBeInTheDocument();
    start(/Personal mail assistant/);
    expect(screen.getByDisplayValue("Mail assistant")).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/Customer service/i)).toHaveValue("Personal mail assistant");
    expect(screen.getByDisplayValue("You look after your owner's mailbox.")).toBeInTheDocument();
    // A personal template only goes into the personal department.
    expect(screen.getByRole("option", { name: "Ada Lovelace" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Sales" })).toBeNull();
  });

  it("hires the personal template with the member's login and their changes", async () => {
    renderDialog("p1");
    start(/Personal mail assistant/);
    fireEvent.change(screen.getByDisplayValue("Mail assistant"), {
      target: { value: "Inbox Ida" },
    });
    next(); // -> model
    next(); // -> tools
    const toolsNext = screen.getByRole("button", { name: /^Next/i });
    expect(toolsNext).toBeDisabled();
    // No extra consent tick: choosing the login is the consent.
    expect(screen.queryByText(/consent/i)).toBeNull();
    pickLogin(/ada@gmx\.de/);
    expect(toolsNext).toBeEnabled();
    next(); // -> launch
    // Only the trigger for the chosen login is created.
    expect(screen.getByText(/email: mail\.received/)).toBeInTheDocument();
    expect(screen.queryByText(/microsoft365/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.hirePersonal).toHaveBeenCalledWith({
        capaId: "c-mail",
        hireToken: "tok1",
        name: "Inbox Ida",
        roleTitle: "Personal mail assistant",
        mission: "You look after your owner's mailbox.",
        modelConfigId: "m1",
        avatarColor: expect.any(String),
        connection: { integration: "email", credentialId: "l1" },
        optionalConnections: [],
        confirmShare: true,
      }),
    );
    expect(m.createAgent).not.toHaveBeenCalled();
    expect(m.navigate).toHaveBeenCalledWith({ to: "/agents/$id", params: { id: "a-mail" } });
  });

  it("hires a department template elsewhere, with the changes", async () => {
    renderDialog("d1");
    start(/Psychologist/);
    fireEvent.change(screen.getByDisplayValue("Coach."), { target: { value: "Coach the team." } });
    next();
    next();
    expect(screen.queryByRole("combobox", { name: /Login for/i })).toBeNull();
    next();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.instantiate).toHaveBeenCalledWith(
        expect.objectContaining({
          capaId: "c-psy",
          departmentId: "d1",
          name: "Psychologist",
          mission: "Coach the team.",
        }),
      ),
    );
    expect(m.createAgent).not.toHaveBeenCalled();
  });

  it("hires without a template as before", async () => {
    m.createAgent.mockResolvedValue({ id: "a-new", currentVersionNo: 1 });
    renderDialog("d1");
    start(/From scratch/);
    fireEvent.change(screen.getByPlaceholderText(/Nova, Atlas, Miro/i), {
      target: { value: "Nora" },
    });
    fireEvent.change(screen.getByPlaceholderText(/Customer service/i), {
      target: { value: "Sales" },
    });
    next();
    next();
    next(); // -> Was darf er?
    next();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(m.createAgent).toHaveBeenCalled());
    expect(m.instantiate).not.toHaveBeenCalled();
    expect(m.hirePersonal).not.toHaveBeenCalled();
  });

  it("offers a template again after it was used, and searches and pages the templates", () => {
    renderDialog("d1");
    start(/Personal mail assistant/);
    fireEvent.click(screen.getByRole("button", { name: /Back/i }));
    // Still there: a template is never used up.
    expect(screen.getByRole("button", { name: /Personal mail assistant/ })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.change(screen.getByRole("searchbox", { name: /Search templates/i }), {
      target: { value: "psych" },
    });
    expect(screen.getByRole("button", { name: /Psychologist/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Personal mail assistant/ })).toBeNull();
    fireEvent.change(screen.getByRole("searchbox", { name: /Search templates/i }), {
      target: { value: "nothing like this" },
    });
    expect(screen.getByText(/No template matches/i)).toBeInTheDocument();
  });
});
