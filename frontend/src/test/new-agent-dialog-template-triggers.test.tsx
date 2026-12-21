// A department template that connects to capas (a bot for Discord, Slack or
// both): the tools step asks for an organisation login per chosen capa, and
// the last step shows each chosen capa's trigger with the capa's own settings
// form, filled from what the template starts the trigger with. What the
// person changes there is sent with the hire; a trigger the hire had to
// create switched off is said.
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({
  navigate: vi.fn(),
  hirePersonal: vi.fn(),
  instantiate: vi.fn(),
  createAgent: vi.fn(),
  warning: vi.fn(),
  events: [] as unknown[],
  // What each capa's connection answers for the channels, and who was asked.
  options: {} as Record<string, unknown>,
  asked: [] as { source: string; key: string; login?: unknown }[],
}));

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return { ...actual, useNavigate: () => m.navigate };
});

const COMMUNITY = { id: "d1", name: "Community", kind: "standard" };

function connection(integration: string, label: string) {
  return {
    integration,
    label,
    kind: "credential",
    provider: null,
    credentialType: `${integration}_bot`,
    available: true,
    toolKey: integration,
    installed: true,
  };
}

function field(key: string, label: string, kind: string, extra: Record<string, unknown> = {}) {
  return { key, label, labelTranslations: {}, kind, default: "", defaultFrom: "", ...extra };
}

function event(source: string, sourceLabel: string, config: unknown[]) {
  return {
    source,
    type: `${source}.message_received`,
    label: "New message",
    labelTranslations: {},
    description: "",
    descriptionTranslations: {},
    polled: true,
    toolKey: source,
    config,
    editorLabel: "On a new message",
    editorLabelTranslations: {},
    sourceLabel,
    sourceLabelTranslations: {},
  };
}

const EVENTS = [
  event("discord", "Discord", [
    field("channels", "Channels", "list", { optionsFrom: "channels", maxItems: 20 }),
    // The capa's own default is off here: the form must show the template's.
    field("only_mentions", "Only when the bot is mentioned", "boolean", { default: "false" }),
    field("contains", "Only messages containing", "text"),
  ]),
  event("slack", "Slack", [
    field("channels", "Channels", "list", { optionsFrom: "channels", maxItems: 15 }),
    field("only_mentions", "Only when the bot is mentioned", "boolean", { default: "true" }),
    field("direct_messages", "Also direct messages", "boolean", { default: "true" }),
  ]),
];

const BOT = {
  capaId: "c-bot",
  name: "community_bot",
  label: "Community bot",
  summary: "A bot for your Discord server or Slack workspace",
  agent: {
    name: "Community bot",
    roleTitle: "Community support",
    mission: "You are the community bot.",
    triggers: [
      {
        kind: "event",
        source: "discord",
        eventType: "discord.message_received",
        taskText: "Read the new Discord message.",
        config: { only_mentions: "true" },
      },
      {
        kind: "event",
        source: "slack",
        eventType: "slack.message_received",
        taskText: "Read the new Slack message.",
        config: { only_mentions: "true", direct_messages: "true" },
      },
    ],
  },
  connectionsAny: [connection("discord", "Discord"), connection("slack", "Slack")],
  connectionsSeveral: true,
  connectionsOptional: [],
};

const ORG_LOGINS = [
  { id: "o-discord", name: "Helper bot", credentialType: "discord_bot", allDepartments: true },
  { id: "o-slack", name: "Workspace bot", credentialType: "slack_bot", departmentIds: ["d1"] },
  // Enabled for another department only: not offered.
  { id: "o-other", name: "Other bot", credentialType: "discord_bot", departmentIds: ["d9"] },
];

vi.mock("@/lib/hooks", () => ({
  useKnownAssistant: () => ({ data: undefined }),
  useModels: () => ({ data: [{ id: "m1", name: "GPT", provider: "OpenAI" }] }),
  useModelProviders: () => ({ data: [] }),
  useMcpConnections: () => ({ data: [] }),
  useTriggerEvents: () => ({ data: m.events }),
  useTriggerSettingOptions: (
    _agentId: string | undefined,
    source: { source: string },
    key: string,
    _enabled: boolean,
    login?: { credentialId: string; departmentId?: string },
  ) => {
    m.asked.push({ source: source.source, key, login });
    return { data: login ? m.options[source.source] : undefined, isLoading: false };
  },
  useCredentialTypes: () => ({ data: [] }),
  useCredentials: (type?: string) => ({
    data: ORG_LOGINS.filter((c) => c.credentialType === type),
  }),
  useCreateCredential: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCreateMcpLogin: () => ({ mutateAsync: vi.fn() }),
  useDepartmentTools: () => ({ data: { tools: {} } }),
  useDepartments: () => ({ data: { items: [COMMUNITY], totalCount: 1 } }),
  useCreateAgent: () => ({ mutateAsync: m.createAgent, isPending: false, reset: () => {} }),
  useCreateAgentTrigger: () => ({ mutateAsync: vi.fn() }),
  useAuth: () => ({ data: { organisationTimezone: "Europe/Berlin" } }),
  useMyPersonalDepartment: () => ({ data: { enabled: false, department: null } }),
  useOpenMyPersonalDepartment: () => ({ mutate: () => {}, mutateAsync: async () => ({}) }),
  usePersonalTemplates: () => ({ data: [] }),
  useAgentTemplates: () => ({ data: [BOT] }),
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
    // The person's own bot login: a department hire never offers it.
    useMyConnections: () => ({
      data: [
        {
          id: "mine",
          kind: "credential",
          integration: "discord",
          provider: null,
          credentialType: "discord_bot",
          accountLabel: "My private bot",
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
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn(), warning: m.warning } }));

import "./setup";
import { NewAgentDialog } from "@/components/new-agent-dialog";

function renderDialog() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <NewAgentDialog open onOpenChange={() => {}} defaultDepartmentId="d1" />
    </QueryClientProvider>,
  );
}

const next = () => fireEvent.click(screen.getByRole("button", { name: /^Next/i }));

/** From the start to the tools step of the bot template. */
function toTools() {
  renderDialog();
  fireEvent.click(screen.getByRole("button", { name: /Community bot/ }));
  next(); // -> identity
  next(); // -> model
  next(); // -> tools
}

function choose(service: string, login: RegExp) {
  fireEvent.click(screen.getByRole("checkbox", { name: new RegExp(service) }));
  const select = screen.getByRole("combobox", { name: `Login for ${service}` });
  select.focus();
  fireEvent.keyDown(select, { key: "ArrowDown" });
  fireEvent.click(screen.getByRole("option", { name: login }));
}

const form = (name: RegExp) => screen.getByRole("group", { name });

beforeEach(() => {
  m.navigate.mockReset();
  m.warning.mockReset();
  m.hirePersonal.mockReset();
  m.createAgent.mockReset();
  m.instantiate.mockReset().mockResolvedValue({ agentId: "a-bot", triggersOff: [] });
  m.events = EVENTS;
  m.options = {};
  m.asked = [];
});

describe("NewAgentDialog from a template that connects to capas", () => {
  it("asks for an organisation login per chosen capa before it goes on", () => {
    toTools();
    const toolsNext = screen.getByRole("button", { name: /^Next/i });
    // Several may be chosen: tiles to tick, none ticked yet.
    expect(screen.getByText("Which accounts should it use?")).toBeInTheDocument();
    expect(toolsNext).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /Discord/ }));
    expect(toolsNext).toBeDisabled();
    const select = screen.getByRole("combobox", { name: "Login for Discord" });
    select.focus();
    fireEvent.keyDown(select, { key: "ArrowDown" });
    const options = screen.getAllByRole("option").map((o) => o.textContent ?? "");
    // The organisation's login enabled for this department: not the
    // person's own, nor one of another department.
    expect(options.some((o) => o.includes("Helper bot"))).toBe(true);
    expect(options.some((o) => o.includes("My private bot"))).toBe(false);
    expect(options.some((o) => o.includes("Other bot"))).toBe(false);
    fireEvent.click(screen.getByRole("option", { name: /Helper bot/ }));
    expect(toolsNext).toBeEnabled();
  });

  it("shows the chosen capa's trigger form filled from the template and sends what was changed", async () => {
    toTools();
    choose("Discord", /Helper bot/);
    next(); // -> launch
    const discord = form(/Discord: New message/);
    // Slack was not chosen: its trigger is not created, so it is not shown.
    expect(screen.queryByRole("group", { name: /Slack: New message/ })).toBeNull();
    expect(within(discord).getByText("Read the new Discord message.")).toBeInTheDocument();
    // The template's value, not the capa's default.
    expect(
      within(discord).getByRole("switch", { name: "Only when the bot is mentioned" }),
    ).toHaveAttribute("aria-checked", "true");
    // The connection could not be asked: the channel is typed.
    const channels = within(discord).getByRole("textbox", { name: "Channels" });
    fireEvent.change(channels, { target: { value: "700000000000000001" } });
    fireEvent.keyDown(channels, { key: "Enter" });
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() =>
      expect(m.instantiate).toHaveBeenCalledWith({
        capaId: "c-bot",
        departmentId: "d1",
        name: "Community bot",
        roleTitle: "Community support",
        mission: "You are the community bot.",
        modelConfigId: "m1",
        avatarColor: expect.any(String),
        connection: { integration: "discord", credentialId: "o-discord" },
        optionalConnections: [],
        triggerSettings: [
          {
            trigger: 0,
            settings: { channels: ["700000000000000001"], only_mentions: true, contains: "" },
          },
        ],
      }),
    );
    expect(m.warning).not.toHaveBeenCalled();
    expect(m.navigate).toHaveBeenCalledWith({ to: "/agents/$id", params: { id: "a-bot" } });
  });

  it("offers the channels the chosen login can see", async () => {
    m.options = {
      discord: {
        options: [{ value: "700000000000000001", label: "#support (Acme)" }],
        available: true,
        truncated: false,
      },
    };
    toTools();
    choose("Discord", /Helper bot/);
    next();
    const discord = form(/Discord: New message/);
    // Read through the login the hire will bind, for this department.
    expect(m.asked).toContainEqual({
      source: "discord",
      key: "channels",
      login: { credentialId: "o-discord", departmentId: "d1" },
    });
    fireEvent.change(within(discord).getByLabelText("Add to Channels"), {
      target: { value: "700000000000000001" },
    });
    expect(
      within(within(discord).getByRole("list", { name: "Channels" })).getByText("#support (Acme)"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(m.instantiate).toHaveBeenCalled());
    expect(m.instantiate.mock.calls[0][0].triggerSettings[0].settings.channels).toEqual([
      "700000000000000001",
    ]);
  });

  it("binds both capas and names each trigger's settings by its place in the template", async () => {
    toTools();
    choose("Discord", /Helper bot/);
    choose("Slack", /Workspace bot/);
    next();
    const slack = form(/Slack: New message/);
    expect(form(/Discord: New message/)).toBeInTheDocument();
    fireEvent.click(within(slack).getByRole("switch", { name: "Also direct messages" }));
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(m.instantiate).toHaveBeenCalled());
    const body = m.instantiate.mock.calls[0][0];
    expect(body.connection).toEqual({ integration: "discord", credentialId: "o-discord" });
    // A further choice among the alternatives travels with the optional ones.
    expect(body.optionalConnections).toEqual([{ integration: "slack", credentialId: "o-slack" }]);
    // Only the trigger that was changed is named: the other keeps the template's.
    expect(body.triggerSettings).toEqual([
      {
        trigger: 1,
        settings: { channels: [], only_mentions: true, direct_messages: false },
      },
    ]);
  });

  it("hires the template as it is and says which trigger was created switched off", async () => {
    m.instantiate.mockResolvedValue({
      agentId: "a-bot",
      triggersOff: [
        {
          trigger: 0,
          source: "discord",
          eventType: "discord.message_received",
          reason: "Choose at least one channel to watch.",
        },
      ],
    });
    toTools();
    choose("Discord", /Helper bot/);
    next();
    expect(screen.getByText(/is created switched off/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    await waitFor(() => expect(m.instantiate).toHaveBeenCalled());
    // Nothing was changed, so no settings are sent: the template's apply.
    expect(m.instantiate.mock.calls[0][0]).not.toHaveProperty("triggerSettings");
    await waitFor(() => expect(m.warning).toHaveBeenCalled());
    const [title, options] = m.warning.mock.calls[0];
    expect(title).toMatch(/A trigger is switched off until its settings are complete/);
    expect(options.description).toContain("discord: Choose at least one channel to watch.");
    expect(options.description).toMatch(/on the agent's page/);
  });

  it("holds a hire back while a required setting is empty", async () => {
    m.events = [
      event("discord", "Discord", [
        field("channels", "Channels", "list", { required: true, maxItems: 20 }),
        field("only_mentions", "Only when the bot is mentioned", "boolean"),
      ]),
    ];
    toTools();
    choose("Discord", /Helper bot/);
    next();
    fireEvent.click(screen.getByRole("button", { name: /Hire agent/i }));
    expect(await screen.findByText("This is required.")).toBeInTheDocument();
    expect(m.instantiate).not.toHaveBeenCalled();
  });

  it("lists a trigger in words when its capa's settings are not known", () => {
    m.events = [];
    toTools();
    choose("Discord", /Helper bot/);
    next();
    expect(screen.queryByRole("group", { name: /New message/ })).toBeNull();
    expect(
      screen.getByText(/Read the new Discord message\. \(discord: discord\.message_received\)/),
    ).toBeInTheDocument();
  });
});
