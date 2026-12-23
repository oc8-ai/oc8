// An event trigger's precondition ("Only start if …"): the field shows on an
// event trigger only, saves through the trigger hooks ("" removes it), and an
// event it skipped shows as "Condition not met", translated.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentToolAccess } from "@/lib/connections";
import type { TriggerDTO, TriggerEventDTO } from "@/lib/hooks";

const m = vi.hoisted(() => ({
  access: [] as AgentToolAccess[],
  triggers: [] as TriggerDTO[],
  events: [] as TriggerEventDTO[],
  create: vi.fn(),
  update: vi.fn(),
  remove: vi.fn(),
}));

vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useAgentTriggers: () => ({ data: m.triggers }),
    useTriggerEvents: () => ({ data: m.events }),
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

vi.mock("@/components/schedule-editor", () => ({
  ScheduleEditor: () => <div>schedule editor</div>,
}));

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({ children }: { children: ReactNode }) => <a href="#">{children}</a>,
  };
});

import { PolledEventTriggerPanel } from "@/components/polled-event-trigger";
import { LanguageProvider } from "@/lib/i18n";
import { TriggerEditor } from "@/routes/agents.$id";

const EVENT: TriggerEventDTO = {
  source: "email",
  type: "mail.received",
  label: "New email",
  labelTranslations: {},
  description: "",
  descriptionTranslations: {},
  polled: true,
  toolKey: "email",
  editorLabel: "",
  editorLabelTranslations: {},
  sourceLabel: "Email",
  sourceLabelTranslations: {},
  taskDefault: "Read the new email and take care of it.",
  config: [],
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
  eventConfig: {},
  precondition: "it is an invoice",
  pollStatus: { lastPolledAt: null, lastOkAt: null, lastError: null, lastErrorAt: null },
  lastSkipReason: null,
};

const SKIPPED = {
  lastPolledAt: "2026-11-20T11:00:00+00:00",
  lastOkAt: "2026-11-20T11:00:00+00:00",
  lastError: null,
  lastErrorAt: null,
  lastSkipped: "Condition not met",
  lastSkippedAt: "2026-11-20T10:58:00+00:00",
};

function panel(triggers: TriggerDTO[]) {
  return render(
    <PolledEventTriggerPanel agentId="a1" agentName="Ada" event={EVENT} triggers={triggers} />,
  );
}

const when = (iso: string) =>
  new Date(iso).toLocaleString("en-US", { dateStyle: "short", timeStyle: "short" });

beforeEach(() => {
  m.access = [MAILBOX];
  m.triggers = [];
  m.events = [EVENT];
  m.create.mockReset();
  m.update.mockReset();
  m.remove.mockReset();
});

describe("trigger precondition", () => {
  it("shows the field with its help text on an event trigger", () => {
    panel([TRIGGER]);

    expect(screen.getByLabelText("Only start if …")).toHaveValue("it is an invoice");
    expect(
      screen.getByText(
        "Checked before each run. If the check is unsure or fails, the run starts anyway.",
      ),
    ).toBeInTheDocument();
  });

  it("is not offered for a schedule or a webhook", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <TriggerEditor initial="" agentName="Ada" agentId="a1" />
      </QueryClientProvider>,
    );
    expect(screen.getByText("schedule editor")).toBeInTheDocument();
    expect(screen.queryByLabelText("Only start if …")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /Webhook/ }));
    expect(screen.queryByLabelText("Only start if …")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /New email/ }));
    expect(screen.getByLabelText("Only start if …")).toBeInTheDocument();
  });

  it("saves a changed precondition through useUpdateAgentTrigger", () => {
    panel([TRIGGER]);

    fireEvent.change(screen.getByLabelText("Only start if …"), {
      target: { value: "  it is a reminder  " },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save/ }));

    expect(m.update).toHaveBeenCalledTimes(1);
    expect(m.update.mock.calls[0][0]).toMatchObject({
      agentId: "a1",
      triggerId: "t1",
      precondition: "it is a reminder",
    });
  });

  it("removes it when emptied", () => {
    panel([TRIGGER]);

    fireEvent.change(screen.getByLabelText("Only start if …"), { target: { value: "  " } });
    fireEvent.click(screen.getByRole("button", { name: /Save/ }));

    expect(m.update.mock.calls[0][0]).toMatchObject({ precondition: "" });
  });

  it("sends one with a new trigger, and none when left empty", () => {
    panel([]);
    fireEvent.click(screen.getByRole("button", { name: /Save/ }));
    expect(m.create.mock.calls[0][0]).not.toHaveProperty("precondition");

    fireEvent.change(screen.getByLabelText("Only start if …"), {
      target: { value: "it is an invoice" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save/ }));
    expect(m.create.mock.calls[1][0]).toMatchObject({
      kind: "event",
      precondition: "it is an invoice",
    });
  });

  it("caps the field at the server's limit", () => {
    panel([TRIGGER]);
    expect(screen.getByLabelText("Only start if …")).toHaveAttribute("maxLength", "1000");
  });

  it("shows an event the condition skipped", () => {
    panel([{ ...TRIGGER, pollStatus: SKIPPED }]);

    expect(
      screen.getByText(`Last skipped ${when("2026-11-20T10:58:00Z")}: Condition not met`),
    ).toBeInTheDocument();
  });

  it("translates the skip reason", async () => {
    window.localStorage.setItem("oc8-lang", "de");
    try {
      render(
        <LanguageProvider>
          <PolledEventTriggerPanel
            agentId="a1"
            agentName="Ada"
            event={EVENT}
            triggers={[{ ...TRIGGER, pollStatus: SKIPPED }]}
          />
        </LanguageProvider>,
      );
      expect(await screen.findByText(/: Bedingung nicht erfüllt$/)).toBeInTheDocument();
      expect(screen.getByLabelText("Nur starten, wenn …")).toBeInTheDocument();
    } finally {
      window.localStorage.setItem("oc8-lang", "en");
    }
  });
});
