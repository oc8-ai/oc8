// The trigger editor's tab for a polled event ("On new email"): it listens on
// the agent's fixed login, takes the event's declared settings and the task,
// and shows how polling goes.
import { fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentToolAccess } from "@/lib/connections";
import type { TriggerDTO, TriggerEventDTO } from "@/lib/hooks";

const m = vi.hoisted(() => ({
  access: [] as AgentToolAccess[],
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
    useTriggerSettingOptions: () => ({ data: undefined, isLoading: false }),
  };
});

vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return { ...actual, useAgentToolAccess: () => ({ data: m.access }) };
});

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

vi.mock("@tanstack/react-router", () => ({
  Link: ({
    children,
    to,
    search,
  }: {
    children: ReactNode;
    to: string;
    search?: Record<string, string>;
  }) => <a href={`${to}?${new URLSearchParams(search).toString()}`}>{children}</a>,
}));

import { PolledEventTriggerPanel, polledEventTabLabels } from "@/components/polled-event-trigger";
import { LanguageProvider } from "@/lib/i18n";

const EVENT: TriggerEventDTO = {
  source: "email",
  type: "mail.received",
  label: "New email",
  labelTranslations: { de: "Neue E-Mail" },
  description: "",
  descriptionTranslations: {},
  polled: true,
  toolKey: "email",
  editorLabel: "",
  editorLabelTranslations: {},
  sourceLabel: "Email",
  sourceLabelTranslations: {},
  taskDefault: "Read the new email and take care of it.",
  config: [
    {
      key: "folder",
      label: "Folder",
      labelTranslations: {},
      kind: "text",
      default: "INBOX",
      defaultFrom: "",
    },
  ],
};

const MAILBOX: AgentToolAccess = {
  toolKey: "email",
  integration: "email",
  label: "Email",
  kind: "credential",
  mode: "fixed",
  defaultMode: "organisation",
  oauthConnectionId: null,
  credentialId: "cred-1",
  targetLabel: "einkauf@acme.test",
  targetOwnerName: null,
  targetMissing: false,
  needsConfirmation: false,
  confirmationReason: null,
};

const TRIGGER: TriggerDTO = {
  id: "t1",
  agentId: "a1",
  kind: "event",
  taskText: "Sort the order mail.",
  enabled: true,
  cronExpression: null,
  nextRunAt: null,
  lastRunAt: null,
  eventSource: "email",
  eventType: "mail.received",
  webhookUrl: null,
  createdByMemberId: "me",
  createdByName: "Me",
  actsForCreator: false,
  needsConfirmation: false,
  eventTargetCredentialId: "cred-1",
  eventConfig: { folder: "Orders" },
  pollStatus: { lastPolledAt: null, lastOkAt: null, lastError: null, lastErrorAt: null },
  lastSkipReason: null,
};

function panel(trigger?: TriggerDTO) {
  return render(
    <PolledEventTriggerPanel
      agentId="a1"
      agentName="Ada"
      event={EVENT}
      triggers={trigger ? [trigger] : []}
    />,
  );
}

const when = (iso: string) =>
  new Date(iso).toLocaleString("en-US", { dateStyle: "short", timeStyle: "short" });

beforeEach(() => {
  m.access = [MAILBOX];
  m.create.mockReset();
  m.update.mockReset();
  m.remove.mockReset();
});

describe("polled event trigger", () => {
  it("names the tab after the event, and tells equal names apart", () => {
    const en = (s: string) => s;
    const named = {
      ...EVENT,
      editorLabel: "On new email",
      editorLabelTranslations: { de: "Bei neuer E-Mail" },
    };
    expect(polledEventTabLabels([named], en, "en")).toEqual(["On new email"]);
    expect(polledEventTabLabels([named], en, "de")).toEqual(["Bei neuer E-Mail"]);
    // Without its own tab name: the event's label.
    expect(polledEventTabLabels([EVENT], en, "de")).toEqual(["Neue E-Mail"]);
    const other = { ...named, source: "microsoft365", sourceLabel: "Microsoft 365" };
    expect(polledEventTabLabels([named, other], en, "en")).toEqual([
      "On new email (Email)",
      "On new email (Microsoft 365)",
    ]);
  });

  it("asks for a mailbox first when the agent has none", () => {
    m.access = [{ ...MAILBOX, mode: "user", credentialId: null, targetLabel: null }];
    panel();

    expect(screen.getByText("Connect Email for this agent first")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /tool settings/i })).toHaveAttribute(
      "href",
      "/agents/$id?tab=guardrails",
    );
    expect(screen.queryByRole("button", { name: /save/i })).toBeNull();
  });

  it("shows the agent's mailbox read-only with a link to change it", () => {
    panel();

    expect(screen.getByText("einkauf@acme.test")).toBeInTheDocument();
    expect(screen.queryByDisplayValue("einkauf@acme.test")).toBeNull();
    expect(screen.getByRole("link", { name: /tool settings/i })).toBeInTheDocument();
  });

  it("shows an OAuth login the same way and saves on it", () => {
    m.access = [
      {
        ...MAILBOX,
        kind: "oauth",
        credentialId: null,
        oauthConnectionId: "oauth-1",
        targetLabel: "app-client-id",
      },
    ];
    panel({ ...TRIGGER, eventTargetCredentialId: null, eventTargetOauthConnectionId: "oauth-1" });

    expect(screen.getByText("app-client-id")).toBeInTheDocument();
    expect(screen.queryByText("Connect Email for this agent first")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(m.update).toHaveBeenCalledWith(
      expect.objectContaining({ eventTargetOauthConnectionId: "oauth-1" }),
      expect.anything(),
    );
    expect(m.update.mock.calls[0][0]).not.toHaveProperty("eventTargetCredentialId");
  });

  it("creates the trigger with the folder and the task text", () => {
    panel();

    expect(screen.getByLabelText("Folder")).toHaveValue("INBOX");
    expect(screen.getByText(/appended to this task as data from outside/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Folder"), { target: { value: "Orders" } });
    fireEvent.change(screen.getByLabelText("Task"), { target: { value: "File the orders." } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(m.create).toHaveBeenCalledWith(
      {
        agentId: "a1",
        kind: "event",
        eventSource: "email",
        eventType: "mail.received",
        eventConfig: { folder: "Orders" },
        taskText: "File the orders.",
      },
      expect.anything(),
    );
  });

  it("saves changes to an existing trigger on the agent's current mailbox", () => {
    panel(TRIGGER);

    expect(screen.getByLabelText("Folder")).toHaveValue("Orders");
    expect(screen.getByLabelText("Task")).toHaveValue("Sort the order mail.");
    fireEvent.change(screen.getByLabelText("Folder"), { target: { value: "Archive" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(m.update).toHaveBeenCalledWith(
      {
        agentId: "a1",
        triggerId: "t1",
        eventConfig: { folder: "Archive" },
        taskText: "Sort the order mail.",
        name: "",
        precondition: "",
        eventTargetCredentialId: "cred-1",
      },
      expect.anything(),
    );
  });

  it("switches the trigger on and off", () => {
    panel({ ...TRIGGER, enabled: false });

    fireEvent.click(screen.getByRole("switch", { name: /listening/i }));

    expect(m.update).toHaveBeenCalledWith(
      { agentId: "a1", triggerId: "t1", enabled: true, eventTargetCredentialId: "cred-1" },
      expect.anything(),
    );
  });

  it("brings back a trigger whose login was removed on the agent's new login", () => {
    m.access = [
      {
        ...MAILBOX,
        kind: "oauth",
        credentialId: null,
        oauthConnectionId: "oauth-2",
        targetLabel: "new-app",
      },
    ];
    panel({
      ...TRIGGER,
      enabled: false,
      eventTargetCredentialId: null,
      eventTargetOauthConnectionId: null,
      lastSkipReason: "event_target_changed",
    });

    expect(screen.getByText(/switched off/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("switch", { name: /listening/i }));

    expect(m.update).toHaveBeenCalledWith(
      { agentId: "a1", triggerId: "t1", enabled: true, eventTargetOauthConnectionId: "oauth-2" },
      expect.anything(),
    );
  });

  it("shows the last poll and the error with its time", () => {
    panel({
      ...TRIGGER,
      pollStatus: {
        lastPolledAt: "2026-11-20T10:45:00+00:00",
        lastOkAt: "2026-11-20T09:00:00+00:00",
        lastError: "LoginFailed: login failed",
        lastErrorAt: "2026-11-20T10:42:00+00:00",
      },
    });

    expect(
      screen.getByText(new RegExp(`Last checked ${when("2026-11-20T10:45:00Z")}`)),
    ).toBeInTheDocument();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("login failed");
    expect(alert).toHaveTextContent(when("2026-11-20T10:42:00Z"));
    expect(alert).toHaveTextContent(when("2026-11-20T09:00:00Z"));
  });

  it("speaks of messages, not checks, for a pushed event", () => {
    const pushed = { ...EVENT, pushed: true };
    const { unmount } = render(
      <PolledEventTriggerPanel agentId="a1" agentName="Ada" event={pushed} triggers={[TRIGGER]} />,
    );
    expect(screen.getByText("No message yet")).toBeInTheDocument();
    // The poll status line only: the precondition's help says "Checked before each run".
    expect(screen.queryByText(/last checked|not checked yet/i)).not.toBeInTheDocument();
    unmount();

    render(
      <PolledEventTriggerPanel
        agentId="a1"
        agentName="Ada"
        event={pushed}
        triggers={[
          {
            ...TRIGGER,
            pollStatus: {
              lastPolledAt: null,
              lastOkAt: "2026-11-20T09:00:00+00:00",
              lastError: null,
              lastErrorAt: null,
            },
          },
        ]}
      />,
    );
    expect(
      screen.getByText(new RegExp(`Last message ${when("2026-11-20T09:00:00Z")}`)),
    ).toBeInTheDocument();
  });

  it("says it in German too", async () => {
    window.localStorage.setItem("oc8-lang", "de");
    try {
      render(
        <LanguageProvider>
          <PolledEventTriggerPanel
            agentId="a1"
            agentName="Ada"
            event={{ ...EVENT, pushed: true }}
            triggers={[TRIGGER]}
          />
        </LanguageProvider>,
      );
      expect(await screen.findByText("Noch keine Nachricht")).toBeInTheDocument();
    } finally {
      window.localStorage.setItem("oc8-lang", "en");
    }
  });

  it("hides an error a later successful poll cleared", () => {
    panel({
      ...TRIGGER,
      pollStatus: {
        lastPolledAt: "2026-11-20T11:00:00+00:00",
        lastOkAt: "2026-11-20T11:00:00+00:00",
        lastError: "LoginFailed: login failed",
        lastErrorAt: "2026-11-20T10:42:00+00:00",
      },
    });

    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows why the source last left an event out, and when", () => {
    panel({
      ...TRIGGER,
      pollStatus: {
        lastPolledAt: "2026-11-20T11:00:00+00:00",
        lastOkAt: "2026-11-20T11:00:00+00:00",
        lastError: null,
        lastErrorAt: null,
        lastSkipped: "automatic mail (Auto-Submitted)",
        lastSkippedAt: "2026-11-20T10:58:00+00:00",
      },
    });

    expect(
      screen.getByText(
        `Last skipped ${when("2026-11-20T10:58:00Z")}: automatic mail (Auto-Submitted)`,
      ),
    ).toBeInTheDocument();
  });

  it("shows a reason and an error with $ in them as they are", () => {
    panel({
      ...TRIGGER,
      pollStatus: {
        lastPolledAt: "2026-11-20T11:00:00+00:00",
        lastOkAt: "2026-11-20T09:00:00+00:00",
        lastError: "LoginFailed: bad $& and $1 and $$",
        lastErrorAt: "2026-11-20T10:42:00+00:00",
        lastSkipped: "rule $& matched $'",
        lastSkippedAt: "2026-11-20T10:58:00+00:00",
      },
    });

    expect(screen.getByRole("alert")).toHaveTextContent("LoginFailed: bad $& and $1 and $$");
    expect(screen.getByText(/rule \$& matched \$'$/)).toBeInTheDocument();
  });

  it("says nothing about skips when there were none", () => {
    panel({
      ...TRIGGER,
      pollStatus: {
        lastPolledAt: "2026-11-20T11:00:00+00:00",
        lastOkAt: "2026-11-20T11:00:00+00:00",
        lastError: null,
        lastErrorAt: null,
      },
    });

    expect(screen.queryByText(/Last skipped/)).toBeNull();
  });

  it("says a poll waits for the owner's confirmation", () => {
    panel({ ...TRIGGER, lastSkipReason: "needs_confirmation" });

    expect(screen.getByText(/waiting for the owner's confirmation/i)).toBeInTheDocument();
  });

  it("says that a trigger created switched off needs its settings completed", () => {
    panel({ ...TRIGGER, enabled: false, lastSkipReason: "settings_incomplete" });
    expect(screen.getByText(/Settings incomplete: created switched off/)).toBeInTheDocument();
  });

  it("says when it was switched off because the mailbox changed", () => {
    panel({ ...TRIGGER, enabled: false, lastSkipReason: "event_target_changed" });

    const status = screen.getByRole("status");
    expect(within(status).getByText(/Login changed/)).toBeInTheDocument();
  });
});
