// The settings of a trigger a capa brings, rendered from its declaration:
// every kind, help text, validation, choices from the connection with a typed
// fallback -- and several triggers on one event, listed, added and removed.
import { fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentToolAccess } from "@/lib/connections";
import type { TriggerDTO, TriggerEventDTO, TriggerSettingOptions } from "@/lib/hooks";

const m = vi.hoisted(() => ({
  access: [] as AgentToolAccess[],
  options: {} as Record<string, TriggerSettingOptions | undefined>,
  asked: [] as string[],
  create: vi.fn(),
  update: vi.fn(),
  remove: vi.fn(),
}));

vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useCreateAgentTrigger: () => ({ mutate: m.create, isPending: false }),
    useUpdateAgentTrigger: () => ({ mutate: m.update, isPending: false }),
    useDeleteAgentTrigger: () => ({ mutate: m.remove, isPending: false }),
    useAuth: () => ({ data: { memberId: "me" } }),
    useTriggerSettingOptions: (
      agentId: string | undefined,
      _event: unknown,
      key: string,
      enabled: boolean,
    ) => {
      if (enabled && agentId) m.asked.push(key);
      return { data: enabled && agentId ? m.options[key] : undefined, isLoading: false };
    },
  };
});

vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return { ...actual, useAgentToolAccess: () => ({ data: m.access }) };
});

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

vi.mock("@tanstack/react-router", () => ({
  Link: ({ children }: { children: ReactNode }) => <a>{children}</a>,
}));

import { PolledEventTriggerPanel } from "@/components/polled-event-trigger";
import {
  TriggerSettingsForm,
  initialSettings,
  settingProblems,
  settingsSummary,
} from "@/components/trigger-settings";

const EVENT: TriggerEventDTO = {
  source: "chat",
  type: "chat.message_received",
  label: "New message",
  labelTranslations: {},
  description: "",
  descriptionTranslations: {},
  polled: true,
  toolKey: "chat",
  editorLabel: "On a new message",
  editorLabelTranslations: {},
  sourceLabel: "Chat",
  sourceLabelTranslations: {},
  taskDefault: "Read the new message and answer it.",
  taskDefaultTranslations: { de: "Lies die neue Nachricht und beantworte sie." },
  config: [
    {
      key: "channels",
      label: "Channels",
      labelTranslations: {},
      kind: "list",
      default: "",
      defaultFrom: "",
      help: "The channels to watch.",
      optionsFrom: "channels",
      maxItems: 3,
    },
    {
      key: "only_mentions",
      label: "Only when mentioned",
      labelTranslations: { de: "Nur bei Erwähnung" },
      kind: "boolean",
      default: "true",
      defaultFrom: "",
    },
    {
      key: "mode",
      label: "Mode",
      labelTranslations: {},
      kind: "select",
      default: "all",
      defaultFrom: "",
      required: true,
      options: [
        { value: "all", label: "Everything", labelTranslations: { de: "Alles" } },
        { value: "new", label: "Only new threads" },
      ],
    },
    {
      key: "contains",
      label: "Contains",
      labelTranslations: {},
      kind: "text",
      default: "",
      defaultFrom: "",
      help: "Only messages with this text.",
    },
  ],
};

const LOGIN: AgentToolAccess = {
  toolKey: "chat",
  integration: "chat",
  label: "Chat",
  kind: "credential",
  mode: "fixed",
  defaultMode: "organisation",
  oauthConnectionId: null,
  credentialId: "cred-1",
  targetLabel: "Support bot",
  targetOwnerName: null,
  targetMissing: false,
  needsConfirmation: false,
  confirmationReason: null,
};

function trigger(id: string, extra: Partial<TriggerDTO> = {}): TriggerDTO {
  return {
    id,
    agentId: "a1",
    kind: "event",
    taskText: "Answer.",
    enabled: true,
    cronExpression: null,
    nextRunAt: null,
    lastRunAt: null,
    eventSource: "chat",
    eventType: "chat.message_received",
    webhookUrl: null,
    createdByMemberId: "me",
    createdByName: "Me",
    actsForCreator: false,
    needsConfirmation: false,
    eventTargetCredentialId: "cred-1",
    eventConfig: { channels: ["C1"], only_mentions: true, mode: "all", contains: "" },
    pollStatus: { lastPolledAt: null, lastOkAt: null, lastError: null, lastErrorAt: null },
    lastSkipReason: null,
    ...extra,
  };
}

function panel(triggers: TriggerDTO[] = []) {
  return render(
    <PolledEventTriggerPanel agentId="a1" agentName="Ada" event={EVENT} triggers={triggers} />,
  );
}

const t = (en: string) => en;

beforeEach(() => {
  m.access = [LOGIN];
  m.options = {
    channels: {
      options: [
        { value: "C1", label: "#support" },
        { value: "C2", label: "#sales" },
      ],
      available: true,
      truncated: false,
    },
  };
  m.asked = [];
  m.create.mockReset();
  m.update.mockReset();
  m.remove.mockReset();
});

describe("trigger settings", () => {
  it("starts from each kind's default and reads old string values by kind", () => {
    expect(initialSettings(EVENT, undefined)).toEqual({
      channels: [],
      only_mentions: true,
      mode: "all",
      contains: "",
    });
    expect(
      initialSettings(EVENT, { channels: "C1, C2", only_mentions: "false", mode: "new" }),
    ).toEqual({ channels: ["C1", "C2"], only_mentions: false, mode: "new", contains: "" });
  });

  it("renders a switch, a dropdown, chips and a text field with their help", () => {
    panel();

    expect(screen.getByRole("switch", { name: "Only when mentioned" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByLabelText("Mode")).toHaveValue("all");
    expect(screen.getByRole("option", { name: "Only new threads" })).toBeInTheDocument();
    expect(screen.getByLabelText("Contains")).toHaveValue("");
    expect(screen.getByText("The channels to watch.")).toBeInTheDocument();
    expect(screen.getByText("Only messages with this text.")).toBeInTheDocument();
    expect(screen.getByLabelText("Task")).toHaveValue("Read the new message and answer it.");
    expect(screen.getByText("Chat login")).toBeInTheDocument();
    // The channel choices were read through the agent's login.
    expect(m.asked).toContain("channels");
  });

  it("saves every kind as its own type, picked from the connection or typed", () => {
    panel();

    fireEvent.change(screen.getByLabelText("Add to Channels"), { target: { value: "C2" } });
    const typed = screen.getByLabelText("Channels", { selector: "input" });
    fireEvent.change(typed, { target: { value: "C9" } });
    fireEvent.keyDown(typed, { key: "Enter" });
    fireEvent.click(screen.getByRole("switch", { name: "Only when mentioned" }));
    fireEvent.change(screen.getByLabelText("Mode"), { target: { value: "new" } });
    fireEvent.change(screen.getByLabelText("Contains"), { target: { value: "urgent" } });
    fireEvent.change(screen.getByLabelText("Name (optional)"), { target: { value: " Sales " } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    // A picked channel shows by its name, a typed one as typed.
    expect(within(screen.getByRole("list", { name: "Channels" })).getByText("#sales")).toBeTruthy();
    expect(m.create).toHaveBeenCalledWith(
      {
        agentId: "a1",
        kind: "event",
        eventSource: "chat",
        eventType: "chat.message_received",
        eventConfig: {
          channels: ["C2", "C9"],
          only_mentions: false,
          mode: "new",
          contains: "urgent",
        },
        taskText: "Read the new message and answer it.",
        name: "Sales",
      },
      expect.anything(),
    );
  });

  it("takes typed values when the connection's choices cannot be read", () => {
    m.options = { channels: { options: [], available: false, truncated: false } };
    panel();

    expect(screen.getByText(/could not be read from the connection/i)).toBeInTheDocument();
    expect(screen.queryByLabelText("Add to Channels")).toBeNull();
    const typed = screen.getByLabelText("Channels", { selector: "input" });
    fireEvent.change(typed, { target: { value: "C7, C8" } });
    fireEvent.blur(typed);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(m.create.mock.calls[0][0].eventConfig.channels).toEqual(["C7", "C8"]);
  });

  it("holds a list to its limit and names a missing required value", () => {
    const required: TriggerEventDTO = {
      ...EVENT,
      config: [{ ...EVENT.config[0], required: true }],
    };
    expect(settingProblems(required, { channels: [] }, t)).toEqual({
      channels: "This is required.",
    });
    expect(settingProblems(required, { channels: ["a", "b", "c", "d"] }, t)).toEqual({
      channels: "At most 3 entries.",
    });
    expect(settingProblems(required, { channels: ["a"] }, t)).toEqual({});

    render(
      <TriggerSettingsForm
        event={required}
        settings={{ channels: ["a", "b", "c"] }}
        onChange={() => {}}
        problems={{ channels: "This is required." }}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("This is required.");
    // Full: nothing more can be typed. Without an agent nothing is asked.
    expect(screen.getByLabelText("Channels", { selector: "input" })).toBeDisabled();
    expect(m.asked).toEqual([]);
  });

  it("does not save while a required setting is empty", () => {
    render(
      <PolledEventTriggerPanel
        agentId="a1"
        agentName="Ada"
        event={{ ...EVENT, config: [{ ...EVENT.config[0], required: true }] }}
        triggers={[]}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(m.create).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent("This is required.");
  });

  it("says when a typed list entry is too long instead of dropping it", () => {
    panel();
    const typed = screen.getByLabelText("Channels", { selector: "input" });

    fireEvent.change(typed, { target: { value: "x".repeat(101) } });
    fireEvent.keyDown(typed, { key: "Enter" });

    expect(screen.getByRole("alert")).toHaveTextContent(
      "An entry is at most 100 characters; that one was not added.",
    );
    // What was typed stays, to be corrected.
    expect(typed).toHaveValue("x".repeat(101));
    fireEvent.change(typed, { target: { value: "C7" } });
    fireEvent.keyDown(typed, { key: "Enter" });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(within(screen.getByRole("list", { name: "Channels" })).getByText("C7")).toBeTruthy();
  });

  it("sums a trigger's settings up in a few words", () => {
    expect(
      settingsSummary(
        EVENT,
        { channels: ["C1", "C2"], only_mentions: true, mode: "new", contains: "" },
        t,
        "en",
      ),
    ).toEqual(["Channels: C1, C2", "Only when mentioned", "Mode: Only new threads"]);
  });
});

describe("several triggers on one event", () => {
  const SUPPORT = trigger("t1", { name: "Support" });
  const SALES = trigger("t2", {
    name: null,
    enabled: false,
    eventConfig: { channels: ["C2"], only_mentions: false, mode: "all", contains: "offer" },
  });

  it("lists each with its name, state and settings at a glance", () => {
    panel([SUPPORT, SALES]);

    const rows = within(screen.getByRole("list", { name: "Triggers" })).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText("Support")).toBeInTheDocument();
    // A channel the connection lists shows by its name.
    expect(within(rows[0]).getByText("Channels: #support")).toBeInTheDocument();
    expect(within(rows[0]).getByText("Only when mentioned")).toBeInTheDocument();
    // An unnamed one is numbered.
    expect(within(rows[1]).getByText("Trigger 2")).toBeInTheDocument();
    expect(within(rows[1]).getByText("Contains: offer")).toBeInTheDocument();
    expect(within(rows[1]).getByRole("switch", { name: "Listening: Trigger 2" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
  });

  it("edits the one that is picked", () => {
    panel([SUPPORT, SALES]);
    expect(screen.getByLabelText("Name (optional)")).toHaveValue("Support");

    fireEvent.click(screen.getByRole("button", { name: "Edit Trigger 2" }));

    expect(screen.getByLabelText("Contains")).toHaveValue("offer");
    fireEvent.change(screen.getByLabelText("Name (optional)"), { target: { value: "Sales" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(m.update).toHaveBeenCalledWith(
      expect.objectContaining({ triggerId: "t2", name: "Sales" }),
      expect.anything(),
    );
  });

  it("adds another one with fresh settings and can cancel", () => {
    panel([SUPPORT]);

    fireEvent.click(screen.getByRole("button", { name: "Add another trigger" }));

    expect(screen.getByText("New trigger")).toBeInTheDocument();
    expect(screen.getByLabelText("Name (optional)")).toHaveValue("");
    expect(screen.getByLabelText("Task")).toHaveValue("Read the new message and answer it.");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(m.create).toHaveBeenCalledWith(
      expect.objectContaining({ eventSource: "chat", eventType: "chat.message_received" }),
      expect.anything(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByLabelText("Name (optional)")).toHaveValue("Support");
  });

  it("switches one on and removes another", () => {
    panel([SUPPORT, SALES]);

    fireEvent.click(screen.getByRole("switch", { name: "Listening: Trigger 2" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove Support" }));

    expect(m.update).toHaveBeenCalledWith(
      { agentId: "a1", triggerId: "t2", enabled: true, eventTargetCredentialId: "cred-1" },
      expect.anything(),
    );
    expect(m.remove).toHaveBeenCalledWith({ agentId: "a1", triggerId: "t1" }, expect.anything());
  });

  it("stops at ten", () => {
    panel(Array.from({ length: 10 }, (_, i) => trigger(`t${i}`)));

    expect(screen.getByRole("button", { name: "Add another trigger" })).toBeDisabled();
    expect(screen.getByText("An agent has at most 10 triggers on one event.")).toBeTruthy();
  });

  it("names the app to connect when the agent has no login for it", () => {
    m.access = [];
    panel([SUPPORT]);

    expect(screen.getByText("Connect Chat for this agent first")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    // What exists stays listed and can be removed.
    expect(screen.getByText("Support")).toBeInTheDocument();
  });
});
