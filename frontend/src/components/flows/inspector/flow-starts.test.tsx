// The flow panel's "Starts" section: its triggers with a switch and their
// status, "Add trigger" for each kind and what it sends, the webhook URL
// shown once, the start-data mapping, and nothing to add before the flow is
// published.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { FlowStarts } from "@/components/flows/inspector/flow-starts";
import { api, ApiError } from "@/lib/api";
import type { FlowTriggerDTO } from "@/lib/flow-triggers";
import type { TriggerEventDTO } from "@/lib/hooks";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  };
});

const FLOW = "f-1";

function trigger(over: Partial<FlowTriggerDTO> = {}): FlowTriggerDTO {
  return {
    id: "t-1",
    flowId: FLOW,
    kind: "cron",
    name: null,
    enabled: true,
    status: "active",
    cronExpression: "0 7 * * 1-5",
    timezone: "Europe/Berlin",
    nextRunAt: null,
    lastRunAt: null,
    lastSkipReason: null,
    eventSource: null,
    eventType: null,
    listeningAgentId: null,
    listeningAgentName: null,
    eventConfig: {},
    startData: { map: {}, fixed: {} },
    source: null,
    webhookUrl: null,
    createdByMemberId: "m-1",
    createdByName: "Root",
    actsForCreator: false,
    pollStatus: null,
    ...over,
  };
}

const mailEvent: TriggerEventDTO = {
  source: "mail",
  type: "message.received",
  label: "New mail",
  labelTranslations: {},
  description: "",
  descriptionTranslations: {},
  polled: true,
  toolKey: "mail_tools",
  config: [
    {
      key: "folder",
      label: "Folder",
      labelTranslations: {},
      kind: "text",
      default: "INBOX",
      defaultFrom: "",
      required: false,
    },
  ],
  editorLabel: "",
  editorLabelTranslations: {},
  sourceLabel: "Mail",
  sourceLabelTranslations: {},
};

let triggers: FlowTriggerDTO[] = [];
let loginOfA1 = "c-1";
let permissions = ["flow:view", "flow:manage", "trigger:manage"];
/** The flow's own `mayManageTriggers`, which alone decides whether triggers change. */
let mayManageTriggers = true;

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  triggers = [];
  loginOfA1 = "c-1";
  permissions = ["flow:view", "flow:manage", "trigger:manage"];
  mayManageTriggers = true;
  vi.mocked(api.get).mockReset();
  vi.mocked(api.post).mockReset();
  vi.mocked(api.patch).mockReset();
  vi.mocked(api.delete).mockReset();
  vi.mocked(api.get).mockImplementation(async (path: string) => {
    if (path === "/governance") return { callerPermissions: permissions, permissions };
    if (path === `/flows/${FLOW}/triggers`) return triggers;
    // The flow's own catalogue: a `flow_manage` seat holds no `trigger:view`.
    if (path === `/flows/${FLOW}/trigger-events`)
      return [
        mailEvent,
        { ...mailEvent, source: "core", type: "agent_run.finished", flowOnly: true, config: [] },
      ];
    if (path.startsWith(`/flows/${FLOW}/trigger-listeners?`))
      return [
        { id: "a-1", name: "Postfach" },
        { id: "a-2", name: "Sortierer" },
      ];
    if (path === "/agents/a-1/tool-access" || path === "/agents/a-2/tool-access")
      return [
        {
          toolKey: "mail_tools",
          mode: "fixed",
          credentialId: path.includes("a-1") ? loginOfA1 : "c-2",
          oauthConnectionId: null,
          label: "Mail",
          targetLabel: path.includes("a-1") ? `Login ${loginOfA1}` : "Login c-2",
        },
      ];
    if (path === "/flow-trigger-sources/agents")
      return [
        { id: "a-9", name: "Anfrage-Prüfer" },
        { id: "a-8", name: "Versand" },
      ];
    if (path === "/flows")
      return [
        { id: FLOW, name: "this-flow" },
        { id: "f-2", name: "angebotsprozess" },
      ];
    throw new Error(`unexpected GET ${path}`);
  });
});

function renderStarts(published = true, flowId: string | null = FLOW) {
  render(
    <FlowStarts flowId={flowId} published={published} mayManageTriggers={mayManageTriggers} />,
    {
      wrapper,
    },
  );
}

async function openAdd(kind: string) {
  fireEvent.click(await screen.findByRole("button", { name: "Add trigger" }));
  fireEvent.click(screen.getByRole("radio", { name: kind }));
}

describe("FlowStarts", () => {
  it("is not available before the flow is published", async () => {
    renderStarts(false, null);
    expect(screen.getByRole("heading", { name: "Starts" })).toBeInTheDocument();
    expect(screen.getByRole("note")).toHaveTextContent("Publish the flow first");
    await waitFor(() => expect(screen.getByRole("button", { name: "Add trigger" })).toBeDisabled());
    expect(api.get).not.toHaveBeenCalledWith(expect.stringContaining("/triggers"));
  });

  it("lists the triggers with their status and switches one", async () => {
    triggers = [
      trigger({ name: "Weekdays" }),
      trigger({
        id: "t-2",
        kind: "webhook",
        cronExpression: null,
        enabled: false,
        status: "paused",
        lastSkipReason: "creator_reach_lost",
      }),
    ];
    vi.mocked(api.patch).mockResolvedValue(trigger({ enabled: false }));
    renderStarts();
    const list = await screen.findByRole("list", { name: "Triggers" });
    const rows = within(list).getAllByTestId("flow-trigger");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Weekdays");
    expect(rows[0]).toHaveTextContent("On");
    expect(rows[1]).toHaveTextContent("Paused");
    expect(rows[1]).toHaveTextContent("may no longer start every agent of the flow");
    fireEvent.click(within(rows[0]).getByRole("switch", { name: "Weekdays: on" }));
    await waitFor(() =>
      expect(api.patch).toHaveBeenCalledWith("/flow-triggers/t-1", { enabled: false }),
    );
  });

  it("tells webhooks without a name apart, whatever order they come in", async () => {
    const hook = (id: string, name: string | null) =>
      trigger({ id, name, kind: "webhook", cronExpression: null });
    triggers = [hook("t-2", null), hook("t-3", "Shop"), hook("t-1", null)];
    vi.mocked(api.patch).mockResolvedValue(trigger());
    renderStarts();
    const list = await screen.findByRole("list", { name: "Triggers" });
    for (const name of ["Webhook 1: on", "Webhook 2: on", "Shop: on"])
      expect(within(list).getByRole("switch", { name })).toBeInTheDocument();
    fireEvent.click(within(list).getByRole("switch", { name: "Webhook 1: on" }));
    await waitFor(() =>
      expect(api.patch).toHaveBeenCalledWith("/flow-triggers/t-1", { enabled: false }),
    );
  });

  it("reads only where the flow says its reader may not manage it", async () => {
    // Tenant-wide rights in governance change nothing: the flow decides.
    mayManageTriggers = false;
    triggers = [trigger({ name: "Weekdays" })];
    renderStarts();
    const row = await screen.findByTestId("flow-trigger");
    await waitFor(() => expect(within(row).getByRole("switch")).toBeDisabled());
    expect(screen.queryByRole("button", { name: "Add trigger" })).not.toBeInTheDocument();
  });

  it("lets a flow seat holder change triggers with no tenant-wide right", async () => {
    // A `flow_manage` seat: nothing flow- or trigger-related in governance.
    permissions = [];
    triggers = [trigger({ name: "Weekdays" })];
    renderStarts();
    const row = await screen.findByTestId("flow-trigger");
    await waitFor(() => expect(within(row).getByRole("switch")).toBeEnabled());
    expect(await screen.findByRole("button", { name: "Add trigger" })).toBeInTheDocument();
  });

  it("adds a schedule with its start data", async () => {
    vi.mocked(api.post).mockResolvedValue(trigger());
    renderStarts();
    await openAdd("Schedule");
    fireEvent.click(screen.getByRole("button", { name: "Map a field" }));
    fireEvent.change(screen.getByLabelText("Start field 1"), { target: { value: "kunde" } });
    fireEvent.change(screen.getByLabelText("Event path 1"), { target: { value: "from" } });
    fireEvent.click(screen.getByRole("button", { name: "Add a fixed value" }));
    fireEvent.change(screen.getByLabelText("Fixed field 1"), { target: { value: "budget" } });
    fireEvent.change(screen.getByLabelText("Fixed value 1"), { target: { value: "500" } });
    fireEvent.change(screen.getByLabelText("Trigger name"), { target: { value: "Morgens" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Add trigger" }).at(-1)!);
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const [path, body] = vi.mocked(api.post).mock.calls[0];
    expect(path).toBe(`/flows/${FLOW}/triggers`);
    expect(body).toMatchObject({
      kind: "cron",
      cronExpression: "0 9 * * 1-5",
      name: "Morgens",
      startData: { map: { kunde: "$.event.from" }, fixed: { budget: 500 } },
    });
  });

  it("shows a webhook's URL once, with copy, and a new one on rotate", async () => {
    vi.mocked(api.post).mockImplementation(async (path: string) =>
      path.endsWith("/webhook-token")
        ? trigger({ kind: "webhook", webhookUrl: "https://oc8.test/api/v1/webhooks/second" })
        : trigger({ kind: "webhook", webhookUrl: "https://oc8.test/api/v1/webhooks/first" }),
    );
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    renderStarts();
    await openAdd("Webhook");
    fireEvent.click(screen.getAllByRole("button", { name: "Add trigger" }).at(-1)!);
    const reveal = await screen.findByRole("region", { name: "Webhook URL" });
    expect(within(reveal).getByLabelText("Webhook URL")).toHaveValue(
      "https://oc8.test/api/v1/webhooks/first",
    );
    expect(reveal).toHaveTextContent("shown only once");
    expect(reveal).toHaveTextContent("Idempotency-Key");
    fireEvent.click(within(reveal).getByRole("button", { name: "Copy" }));
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith("https://oc8.test/api/v1/webhooks/first"),
    );
    fireEvent.click(within(reveal).getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("region", { name: "Webhook URL" })).not.toBeInTheDocument();
  });

  it("never lists a webhook's URL, and shows a new one once on rotate", async () => {
    triggers = [trigger({ kind: "webhook", cronExpression: null })];
    vi.mocked(api.post).mockResolvedValue(
      trigger({ kind: "webhook", webhookUrl: "https://oc8.test/api/v1/webhooks/second" }),
    );
    renderStarts();
    fireEvent.click(await screen.findByRole("button", { name: "New URL" }));
    const again = await screen.findByRole("region", { name: "Webhook URL" });
    expect(within(again).getByLabelText("Webhook URL")).toHaveValue(
      "https://oc8.test/api/v1/webhooks/second",
    );
    expect(api.post).toHaveBeenCalledWith("/flow-triggers/t-1/webhook-token", {});
  });

  it("adds a capa event heard through a flow agent with a login, with its settings", async () => {
    vi.mocked(api.post).mockResolvedValue(trigger({ kind: "event" }));
    renderStarts();
    await openAdd("Capa event");
    const event = await screen.findByLabelText("Event");
    // The finished-events are their own choices, not capa events.
    expect(within(event).queryByText(/finished/i)).not.toBeInTheDocument();
    fireEvent.change(event, { target: { value: "mail/message.received" } });
    expect(await screen.findByLabelText("Listening agent")).toHaveValue("a-1");
    expect(api.get).toHaveBeenCalledWith(
      `/flows/${FLOW}/trigger-listeners?eventSource=mail&eventType=message.received`,
    );
    // The capa's own setting, rendered from its declaration.
    fireEvent.change(screen.getByLabelText("Folder"), { target: { value: "Vertrieb" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Add trigger" }).at(-1)!);
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    expect(vi.mocked(api.post).mock.calls[0][1]).toMatchObject({
      kind: "event",
      eventSource: "mail",
      eventType: "message.received",
      agentId: "a-1",
      eventConfig: { folder: "Vertrieb" },
    });
  });

  it("reads a setting's choices through the flow, by its listening agent", async () => {
    const listed: TriggerEventDTO = {
      ...mailEvent,
      config: [{ ...mailEvent.config[0], kind: "select", optionsFrom: "folders" }],
    };
    const optionsPath = `/flows/${FLOW}/trigger-listeners/a-1/trigger-events/mail/message.received/options/folder`;
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/governance") return { callerPermissions: permissions, permissions };
      if (path === `/flows/${FLOW}/triggers`) return [];
      if (path === `/flows/${FLOW}/trigger-events`) return [listed];
      if (path.startsWith(`/flows/${FLOW}/trigger-listeners?`))
        return [{ id: "a-1", name: "Postfach" }];
      if (path === optionsPath)
        return { options: [{ value: "INBOX", label: "Inbox" }], available: true, truncated: false };
      throw new Error(`unexpected GET ${path}`);
    });
    renderStarts();
    await openAdd("Capa event");
    fireEvent.change(await screen.findByLabelText("Event"), {
      target: { value: "mail/message.received" },
    });
    await waitFor(() => expect(api.get).toHaveBeenCalledWith(optionsPath));
    expect(api.get).not.toHaveBeenCalledWith("/trigger-events");
    expect(
      vi.mocked(api.get).mock.calls.some(([path]) => String(path).startsWith("/agents/")),
    ).toBe(false);
  });

  it("says when no agent of the flow has a login for the capa", async () => {
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/governance") return { callerPermissions: permissions, permissions };
      if (path === `/flows/${FLOW}/triggers`) return [];
      if (path === `/flows/${FLOW}/trigger-events`) return [mailEvent];
      if (path.startsWith(`/flows/${FLOW}/trigger-listeners?`)) return [];
      throw new Error(`unexpected GET ${path}`);
    });
    renderStarts();
    await openAdd("Capa event");
    fireEvent.change(await screen.findByLabelText("Event"), {
      target: { value: "mail/message.received" },
    });
    expect(await screen.findByRole("note")).toHaveTextContent("has a login for this capa");
  });

  it("adds an agent-run-finished trigger with its outcome", async () => {
    vi.mocked(api.post).mockResolvedValue(trigger({ kind: "event" }));
    renderStarts();
    await openAdd("Agent run finished");
    const agent = await screen.findByLabelText("Agent");
    await waitFor(() => expect(within(agent).getByText("Anfrage-Prüfer")).toBeInTheDocument());
    fireEvent.change(agent, { target: { value: "a-9" } });
    fireEvent.change(screen.getByLabelText("Outcome"), { target: { value: "completed" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Add trigger" }).at(-1)!);
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    expect(vi.mocked(api.post).mock.calls[0][1]).toMatchObject({
      kind: "event",
      eventSource: "core",
      eventType: "agent_run.finished",
      eventConfig: { source_agent_id: "a-9", outcome: "completed" },
    });
  });

  it("adds a flow-finished trigger, never on the flow itself, with a condition", async () => {
    vi.mocked(api.post).mockResolvedValue(trigger({ kind: "event" }));
    renderStarts();
    await openAdd("Flow finished");
    const flow = await screen.findByLabelText("Flow");
    await waitFor(() => expect(within(flow).getByText("angebotsprozess")).toBeInTheDocument());
    expect(within(flow).queryByText("this-flow")).not.toBeInTheDocument();
    fireEvent.change(flow, { target: { value: "f-2" } });
    fireEvent.change(screen.getByLabelText("Status"), { target: { value: "completed" } });
    fireEvent.change(screen.getByLabelText("Condition"), { target: { value: "$.amount > 5" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Add trigger" }).at(-1)!);
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    expect(vi.mocked(api.post).mock.calls[0][1]).toMatchObject({
      eventType: "flow_run.finished",
      eventConfig: { source_flow_id: "f-2", status: "completed", condition: "$.amount > 5" },
    });
  });

  it("edits a trigger's start data", async () => {
    triggers = [
      trigger({ kind: "webhook", startData: { map: { kunde: "$.event.from" }, fixed: {} } }),
    ];
    vi.mocked(api.patch).mockResolvedValue(triggers[0]);
    renderStarts();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    expect(screen.getByLabelText("Start field 1")).toHaveValue("kunde");
    expect(screen.getByLabelText("Event path 1")).toHaveValue("from");
    fireEvent.change(screen.getByLabelText("Event path 1"), { target: { value: "sender.mail" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.patch).toHaveBeenCalled());
    expect(vi.mocked(api.patch).mock.calls[0]).toEqual([
      "/flow-triggers/t-1",
      { startData: { map: { kunde: "$.event.sender.mail" }, fixed: {} } },
    ]);
  });

  it("saves only what an edit changed, and nothing unchanged", async () => {
    triggers = [trigger({ name: "Alt" })];
    vi.mocked(api.patch).mockResolvedValue(triggers[0]);
    renderStarts();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Trigger name"), { target: { value: "Neu" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.patch).toHaveBeenCalled());
    // The schedule is left alone: a rename does not move its next start.
    expect(vi.mocked(api.patch).mock.calls[0]).toEqual(["/flow-triggers/t-1", { name: "Neu" }]);
  });

  it("flags a start field named twice and adds nothing until it is fixed", async () => {
    vi.mocked(api.post).mockResolvedValue(trigger({ kind: "webhook" }));
    renderStarts();
    await openAdd("Webhook");
    fireEvent.click(screen.getByRole("button", { name: "Map a field" }));
    fireEvent.change(screen.getByLabelText("Start field 1"), { target: { value: "kunde" } });
    fireEvent.click(screen.getByRole("button", { name: "Add a fixed value" }));
    fireEvent.change(screen.getByLabelText("Fixed field 1"), { target: { value: "kunde" } });
    expect(screen.getByRole("alert")).toHaveTextContent("kunde is named twice");
    expect(screen.getByLabelText("Fixed field 1")).toHaveAttribute("aria-invalid", "true");
    const add = screen.getAllByRole("button", { name: "Add trigger" }).at(-1)!;
    expect(add).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Fixed field 1"), { target: { value: "quelle" } });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(add).toBeEnabled();
  });

  it("adds one schedule on a double click", async () => {
    let finish: (v: FlowTriggerDTO) => void = () => {};
    vi.mocked(api.post).mockImplementation(
      () => new Promise<FlowTriggerDTO>((resolve) => (finish = resolve)),
    );
    renderStarts();
    await openAdd("Schedule");
    const add = screen.getAllByRole("button", { name: "Add trigger" }).at(-1)!;
    fireEvent.click(add);
    fireEvent.click(add);
    finish(trigger());
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
  });

  it("names the outcome filter on agent-run and flow-finished cards", async () => {
    triggers = [
      trigger({
        id: "t-a",
        kind: "event",
        eventConfig: { outcome: "completed" },
        source: { kind: "agent", id: "a-9", name: "Anfrage-Prüfer" },
        eventSource: "core",
        eventType: "agent_run.finished",
      }),
      trigger({
        id: "t-b",
        kind: "event",
        eventConfig: { outcome: "failed" },
        source: { kind: "agent", id: "a-9", name: "Anfrage-Prüfer" },
        eventSource: "core",
        eventType: "agent_run.finished",
      }),
      trigger({
        id: "t-c",
        kind: "event",
        eventConfig: { status: "rejected", condition: "$.amount > 5" },
        source: { kind: "flow", id: "f-2", name: "angebotsprozess" },
        eventSource: "core",
        eventType: "flow_run.finished",
      }),
    ];
    renderStarts();
    expect(await screen.findByText("When Anfrage-Prüfer completes a run")).toBeInTheDocument();
    expect(screen.getByText("When Anfrage-Prüfer fails a run")).toBeInTheDocument();
    expect(
      screen.getByText("When angebotsprozess is rejected, if $.amount > 5"),
    ).toBeInTheDocument();
  });

  it("says whether a webhook brings in messages, when it is added and later", async () => {
    const MESSAGES = "Messages from people arrive through this webhook";
    triggers = [
      trigger({ kind: "webhook", cronExpression: null, carriesMessages: false }),
      trigger({ id: "t-2" }),
    ];
    vi.mocked(api.patch).mockResolvedValue(trigger());
    vi.mocked(api.post).mockResolvedValue(trigger({ kind: "webhook" }));
    renderStarts();
    // The webhook's card only, not the schedule's.
    fireEvent.click(await screen.findByRole("switch", { name: MESSAGES }));
    await waitFor(() =>
      expect(api.patch).toHaveBeenCalledWith("/flow-triggers/t-1", { carriesMessages: true }),
    );
    await openAdd("Webhook");
    const group = within(screen.getByRole("group", { name: "Add trigger" }));
    expect(group.getByText(/not recognised as a person from outside/)).toBeInTheDocument();
    fireEvent.click(group.getByRole("switch", { name: MESSAGES }));
    fireEvent.click(group.getByRole("button", { name: "Add trigger" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(
        `/flows/${FLOW}/triggers`,
        expect.objectContaining({ kind: "webhook", carriesMessages: true }),
      ),
    );
  });

  it("hints at New URL on a webhook card", async () => {
    triggers = [trigger({ kind: "webhook", cronExpression: null })];
    renderStarts();
    expect(await screen.findByText("Get a URL with New URL")).toBeInTheDocument();
  });

  describe("editing", () => {
    const capa = () =>
      trigger({
        kind: "event",
        cronExpression: null,
        eventSource: "mail",
        eventType: "message.received",
        listeningAgentId: "a-1",
        listeningAgentName: "Postfach",
        eventTargetCredentialId: "c-1",
        eventConfig: { folder: "Archiv" },
        name: "Post",
      });

    async function openEdit() {
      fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
      return screen.getByRole("group", { name: "Edit trigger" });
    }

    it("fills a capa event's form and sends only its new listener", async () => {
      triggers = [capa()];
      vi.mocked(api.patch).mockResolvedValue(triggers[0]);
      renderStarts();
      const form = await openEdit();
      expect(within(form).getByRole("note")).toHaveTextContent("Its kind and event stay");
      expect(await within(form).findByText("Mail: New mail")).toBeInTheDocument();
      const listener = within(form).getByLabelText("Listening agent");
      await waitFor(() => expect(within(listener).getByText("Sortierer")).toBeInTheDocument());
      expect(listener).toHaveValue("a-1");
      expect(within(form).getByLabelText("Folder")).toHaveValue("Archiv");
      expect(within(form).getByLabelText("Trigger name")).toHaveValue("Post");
      expect(await within(form).findByText("Login c-1")).toBeInTheDocument();
      // Nothing changed yet: nothing to save.
      expect(within(form).getByRole("button", { name: "Save" })).toBeDisabled();
      fireEvent.change(listener, { target: { value: "a-2" } });
      expect(await within(form).findByText("Login c-2")).toBeInTheDocument();
      fireEvent.click(within(form).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(api.patch).toHaveBeenCalled());
      // Another listener brings its own login: none is sent.
      expect(vi.mocked(api.patch).mock.calls[0]).toEqual([
        "/flow-triggers/t-1",
        { agentId: "a-2" },
      ]);
    });

    it("sends a capa event's changed settings, and its listener's new login", async () => {
      triggers = [capa()];
      loginOfA1 = "c-9";
      vi.mocked(api.patch).mockResolvedValue(triggers[0]);
      renderStarts();
      const form = await openEdit();
      expect(await within(form).findByText(/login changed/)).toBeInTheDocument();
      fireEvent.change(within(form).getByLabelText("Folder"), { target: { value: "Vertrieb" } });
      fireEvent.click(within(form).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(api.patch).toHaveBeenCalled());
      expect(vi.mocked(api.patch).mock.calls[0]).toEqual([
        "/flow-triggers/t-1",
        { eventConfig: { folder: "Vertrieb" }, eventTargetCredentialId: "c-9" },
      ]);
    });

    it("gives a capa trigger whose login was removed the agent's fixed login", async () => {
      triggers = [capa()];
      triggers[0].eventTargetCredentialId = null;
      vi.mocked(api.patch).mockResolvedValue(triggers[0]);
      renderStarts();
      const form = await openEdit();
      expect(await within(form).findByText("Login c-1")).toBeInTheDocument();
      fireEvent.click(within(form).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(api.patch).toHaveBeenCalled());
      expect(vi.mocked(api.patch).mock.calls[0]).toEqual([
        "/flow-triggers/t-1",
        { eventTargetCredentialId: "c-1" },
      ]);
    });

    it("fills an agent-run-finished trigger's form and sends its new source", async () => {
      triggers = [
        trigger({
          kind: "event",
          cronExpression: null,
          eventSource: "core",
          eventType: "agent_run.finished",
          eventConfig: { source_agent_id: "a-9", outcome: "completed" },
          source: { kind: "agent", id: "a-9", name: "Anfrage-Prüfer" },
        }),
      ];
      vi.mocked(api.patch).mockResolvedValue(triggers[0]);
      renderStarts();
      const form = await openEdit();
      expect(within(form).getByRole("note")).toHaveTextContent("Its kind stays");
      const agent = within(form).getByLabelText("Agent");
      await waitFor(() => expect(within(agent).getByText("Versand")).toBeInTheDocument());
      expect(agent).toHaveValue("a-9");
      expect(within(form).getByLabelText("Outcome")).toHaveValue("completed");
      fireEvent.change(agent, { target: { value: "a-8" } });
      fireEvent.click(within(form).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(api.patch).toHaveBeenCalled());
      expect(vi.mocked(api.patch).mock.calls[0]).toEqual([
        "/flow-triggers/t-1",
        { eventConfig: { source_agent_id: "a-8", outcome: "completed" } },
      ]);
    });

    it("fills a flow-finished trigger's form and sends its new filter", async () => {
      triggers = [
        trigger({
          kind: "event",
          cronExpression: null,
          eventSource: "core",
          eventType: "flow_run.finished",
          eventConfig: { source_flow_id: "f-2", status: "rejected", condition: "$.amount > 5" },
          source: { kind: "flow", id: "f-2", name: "angebotsprozess" },
        }),
      ];
      vi.mocked(api.patch).mockResolvedValue(triggers[0]);
      renderStarts();
      const form = await openEdit();
      const flow = within(form).getByLabelText("Flow");
      await waitFor(() => expect(within(flow).getByText("angebotsprozess")).toBeInTheDocument());
      expect(within(flow).queryByText("this-flow")).not.toBeInTheDocument();
      expect(flow).toHaveValue("f-2");
      expect(within(form).getByLabelText("Status")).toHaveValue("rejected");
      expect(within(form).getByLabelText("Condition")).toHaveValue("$.amount > 5");
      fireEvent.change(within(form).getByLabelText("Status"), { target: { value: "failed" } });
      fireEvent.change(within(form).getByLabelText("Condition"), { target: { value: "" } });
      fireEvent.click(within(form).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(api.patch).toHaveBeenCalled());
      expect(vi.mocked(api.patch).mock.calls[0]).toEqual([
        "/flow-triggers/t-1",
        { eventConfig: { source_flow_id: "f-2", status: "failed" } },
      ]);
    });

    it("shows the server's refusal in the form and keeps it open", async () => {
      triggers = [capa()];
      vi.mocked(api.patch).mockRejectedValue(
        new ApiError("the listening agent must be one of the agents the published flow runs", 422),
      );
      renderStarts();
      const form = await openEdit();
      const listener = within(form).getByLabelText("Listening agent");
      await waitFor(() => expect(within(listener).getByText("Sortierer")).toBeInTheDocument());
      fireEvent.change(listener, { target: { value: "a-2" } });
      fireEvent.click(within(form).getByRole("button", { name: "Save" }));
      expect(await within(form).findByRole("alert")).toHaveTextContent(
        "must be one of the agents the published flow runs",
      );
      expect(screen.getByRole("group", { name: "Edit trigger" })).toBeInTheDocument();
    });
  });
});
