// An agent's schedule and webhook are visible and switchable: one line says
// what starts the agent, each trigger has an on/off switch and a remove action,
// and adding the second kind asks whether to keep the first.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LanguageProvider } from "@/lib/i18n";
import type { TriggerDTO } from "@/lib/hooks";

const m = vi.hoisted(() => ({
  triggers: [] as TriggerDTO[],
  create: vi.fn(),
  update: vi.fn(),
  remove: vi.fn(),
  failUpdate: false,
  /** Fail only the PATCH of this trigger (the second of a pair). */
  failTrigger: null as string | null,
  toastError: vi.fn(),
  me: "me",
}));

vi.mock("sonner", () => ({
  toast: { error: m.toastError, success: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { get: vi.fn(() => Promise.resolve([])), post: vi.fn() } };
});

// Each mutation runs its onSuccess straight away, as a settled request would.
const settle =
  (fn: ReturnType<typeof vi.fn>, canFail = false) =>
  (vars: unknown, opts?: { onSuccess?: () => void; onError?: (e: unknown) => void }) => {
    fn(vars);
    const failsThis =
      m.failTrigger !== null && (vars as { triggerId?: string }).triggerId === m.failTrigger;
    if (canFail && (m.failUpdate || failsThis)) opts?.onError?.(new Error("boom"));
    else opts?.onSuccess?.();
  };
const settleAsync =
  (fn: ReturnType<typeof vi.fn>, canFail = false) =>
  (vars: unknown) =>
    new Promise<void>((onSuccess, onError) => settle(fn, canFail)(vars, { onSuccess, onError }));

vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useAuth: () => ({ data: { memberId: m.me } }),
    useTriggerEvents: () => ({ data: [] }),
    useAgentTriggers: () => ({ data: m.triggers }),
    useCreateAgentTrigger: () => ({
      mutate: settle(m.create),
      mutateAsync: settleAsync(m.create),
      isPending: false,
    }),
    useUpdateAgentTrigger: () => ({
      mutate: settle(m.update, true),
      mutateAsync: settleAsync(m.update, true),
      isPending: false,
    }),
    useDeleteAgentTrigger: () => ({
      mutate: settle(m.remove),
      mutateAsync: settleAsync(m.remove),
      isPending: false,
    }),
  };
});

vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return { ...actual, useAgentToolAccess: () => ({ data: [] }) };
});

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return { ...actual, Link: ({ children }: { children: ReactNode }) => <a>{children}</a> };
});

import { TriggerEditor } from "@/routes/agents.$id";

const base: TriggerDTO = {
  id: "c1",
  agentId: "a1",
  kind: "cron",
  taskText: "Scheduled run",
  enabled: true,
  cronExpression: "0 9 * * *",
  timezone: "Europe/Berlin",
  nextRunAt: null,
  lastRunAt: null,
  eventSource: null,
  eventType: null,
  webhookUrl: null,
  createdByMemberId: "me",
  createdByName: "Me",
  actsForCreator: false,
  needsConfirmation: false,
};
const cron = (over: Partial<TriggerDTO> = {}): TriggerDTO => ({ ...base, ...over });
const hook = (over: Partial<TriggerDTO> = {}): TriggerDTO => ({
  ...base,
  id: "w1",
  kind: "webhook",
  cronExpression: null,
  webhookUrl: "https://x/webhooks/tok",
  ...over,
});

function editor(mayManage = true, linkedTrigger?: string) {
  return render(page(mayManage, linkedTrigger));
}

const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
function page(mayManage = true, linkedTrigger?: string) {
  return (
    <LanguageProvider>
      <QueryClientProvider client={qc}>
        <TriggerEditor
          initial=""
          agentName="Ada"
          agentId="a1"
          mayManage={mayManage}
          linkedTrigger={linkedTrigger}
        />
      </QueryClientProvider>
    </LanguageProvider>
  );
}

beforeEach(() => {
  window.localStorage.setItem("oc8-lang", "de");
  m.triggers = [];
  m.create.mockReset();
  m.update.mockReset();
  m.remove.mockReset();
  m.failUpdate = false;
  m.failTrigger = null;
  m.toastError.mockReset();
});
afterEach(() => window.localStorage.removeItem("oc8-lang"));

describe("webhook next to a schedule", () => {
  it("asks, and switches the schedule off before creating the webhook", async () => {
    m.triggers = [cron()];
    editor();
    fireEvent.click(screen.getByRole("button", { name: /^Webhook/ }));
    fireEvent.click(screen.getByRole("button", { name: "Webhook-URL erstellen" }));

    const dialog = screen.getByRole("alertdialog");
    expect(
      within(dialog).getByText(
        "Dieser Agent läuft auch nach Zeitplan (täglich 09:00). Zeitplan behalten oder abschalten?",
      ),
    ).toBeInTheDocument();
    expect(m.create).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole("button", { name: "Zeitplan abschalten" }));
    await waitFor(() =>
      expect(m.update).toHaveBeenCalledWith(
        expect.objectContaining({ agentId: "a1", triggerId: "c1", enabled: false }),
      ),
    );
    await waitFor(() =>
      expect(m.create).toHaveBeenCalledWith(expect.objectContaining({ kind: "webhook" })),
    );
  });

  it("keeps both when asked to", async () => {
    m.triggers = [cron()];
    editor();
    fireEvent.click(screen.getByRole("button", { name: /^Webhook/ }));
    fireEvent.click(screen.getByRole("button", { name: "Webhook-URL erstellen" }));
    fireEvent.click(screen.getByRole("button", { name: "Beide behalten" }));

    expect(m.update).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(m.create).toHaveBeenCalledWith(expect.objectContaining({ kind: "webhook" })),
    );
  });

  it("does not ask when the schedule is already off", async () => {
    m.triggers = [cron({ enabled: false })];
    editor();
    fireEvent.click(screen.getByRole("button", { name: /^Webhook/ }));
    fireEvent.click(screen.getByRole("button", { name: "Webhook-URL erstellen" }));

    expect(screen.queryByRole("alertdialog")).toBeNull();
    await waitFor(() =>
      expect(m.create).toHaveBeenCalledWith(expect.objectContaining({ kind: "webhook" })),
    );
  });
});

describe("schedule next to a webhook", () => {
  it("asks, and switches the webhook off before creating the schedule", async () => {
    m.triggers = [hook()];
    editor();
    fireEvent.click(screen.getByRole("button", { name: /^Zeitplan/ }));
    fireEvent.click(screen.getByRole("button", { name: "Nach Zeitplan" }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));

    expect(
      screen.getByText("Dieser Agent startet auch per Webhook. Webhook behalten oder abschalten?"),
    ).toBeInTheDocument();
    expect(m.create).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Webhook abschalten" }));
    await waitFor(() =>
      expect(m.update).toHaveBeenCalledWith(
        expect.objectContaining({ triggerId: "w1", enabled: false }),
      ),
    );
    await waitFor(() =>
      expect(m.create).toHaveBeenCalledWith(
        expect.objectContaining({ cronExpression: "0 9 * * 1-5" }),
      ),
    );
  });

  describe("with several webhooks", () => {
    const several = () => [
      hook({ enabled: false }),
      hook({ id: "w2", name: "Formular" }),
      hook({ id: "w3" }),
    ];
    const TEXT =
      "Dieser Agent startet auch per Webhook: Formular, Webhook 2. Alle behalten oder alle abschalten?";
    const saveSchedule = () => {
      fireEvent.click(screen.getByRole("button", { name: /^Zeitplan/ }));
      fireEvent.click(screen.getByRole("button", { name: "Nach Zeitplan" }));
      fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    };
    const off = [
      { agentId: "a1", triggerId: "w2", enabled: false },
      { agentId: "a1", triggerId: "w3", enabled: false },
    ];

    it("names them and switches off every one that is on", async () => {
      m.triggers = several();
      editor();
      saveSchedule();
      expect(screen.getByText(TEXT)).toBeInTheDocument();
      expect(m.create).not.toHaveBeenCalled();
      expect(screen.getByRole("button", { name: "Alle behalten" })).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Alle Webhooks abschalten" }));
      await waitFor(() => expect(m.update.mock.calls.map(([change]) => change)).toEqual(off));
      await waitFor(() => expect(m.create).toHaveBeenCalledTimes(1));
    });

    it("does the same when a schedule is switched on again", async () => {
      m.triggers = [cron({ enabled: false }), ...several()];
      editor();
      fireEvent.click(screen.getByRole("button", { name: /^Zeitplan/ }));
      fireEvent.click(screen.getByRole("switch", { name: "Zeitplan aktiv" }));
      expect(screen.getByText(TEXT)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Alle Webhooks abschalten" }));
      await waitFor(() =>
        expect(m.update.mock.calls.map(([change]) => change)).toEqual([
          ...off,
          { agentId: "a1", triggerId: "c1", enabled: true },
        ]),
      );
    });
  });

  it("does not ask when the webhook is off", async () => {
    m.triggers = [hook({ enabled: false })];
    editor();
    fireEvent.click(screen.getByRole("button", { name: /^Zeitplan/ }));
    fireEvent.click(screen.getByRole("button", { name: "Nach Zeitplan" }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));

    expect(screen.queryByRole("alertdialog")).toBeNull();
    await waitFor(() => expect(m.create).toHaveBeenCalled());
  });
});

describe("switch and remove", () => {
  it("switches the schedule off and on with PATCH enabled", async () => {
    m.triggers = [cron()];
    editor();
    fireEvent.click(screen.getByRole("switch", { name: "Zeitplan aktiv" }));
    await waitFor(() =>
      expect(m.update).toHaveBeenCalledWith(
        expect.objectContaining({ triggerId: "c1", enabled: false }),
      ),
    );
  });

  it("switches the webhook with PATCH enabled", async () => {
    m.triggers = [hook({ enabled: false })];
    editor();
    fireEvent.click(screen.getByRole("switch", { name: "Webhook aktiv" }));
    await waitFor(() =>
      expect(m.update).toHaveBeenCalledWith(
        expect.objectContaining({ triggerId: "w1", enabled: true }),
      ),
    );
  });

  it("removes the schedule", async () => {
    m.triggers = [cron()];
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Zeitplan entfernen" }));
    await waitFor(() =>
      expect(m.remove).toHaveBeenCalledWith(expect.objectContaining({ triggerId: "c1" })),
    );
  });
});

const MESSAGES = "Über diesen Webhook kommen Nachrichten von Personen";

describe("a webhook that brings in messages", () => {
  it("says what it is for, and switches it on", async () => {
    m.triggers = [hook({ carriesMessages: false })];
    editor();
    const one = screen.getByRole("switch", { name: MESSAGES });
    expect(one).not.toBeChecked();
    expect(screen.getByText(/nicht als Person von außen erkannt/)).toHaveTextContent(
      "antwortet mit allem, was er erreicht.",
    );
    fireEvent.click(one);
    await waitFor(() =>
      expect(m.update).toHaveBeenCalledWith({
        agentId: "a1",
        triggerId: "w1",
        carriesMessages: true,
      }),
    );
  });

  it("keeps the warning before it is switched off, and says when a change failed", async () => {
    m.triggers = [hook({ carriesMessages: true })];
    m.failUpdate = true;
    editor();
    expect(screen.getByText(/nicht als Person von außen erkannt/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("switch", { name: MESSAGES }));
    await waitFor(() =>
      expect(m.update).toHaveBeenCalledWith({
        agentId: "a1",
        triggerId: "w1",
        carriesMessages: false,
      }),
    );
    await waitFor(() => expect(m.toastError).toHaveBeenCalled());
  });

  it("shows every webhook with its own switch", async () => {
    m.triggers = [hook(), hook({ id: "w2", webhookUrl: "https://x/webhooks/two" })];
    editor();
    const second = within(screen.getByRole("group", { name: "Webhook 2" }));
    expect(second.getByText("https://x/webhooks/two")).toBeInTheDocument();
    fireEvent.click(second.getByRole("switch", { name: MESSAGES }));
    await waitFor(() =>
      expect(m.update).toHaveBeenCalledWith(
        expect.objectContaining({ triggerId: "w2", carriesMessages: true }),
      ),
    );
  });

  it("names each webhook, and numbers only those a name does not tell apart", () => {
    const make = (id: string, name: string | null) =>
      hook({ id, name, webhookUrl: `https://x/${id}` });
    m.triggers = [
      make("w1", "Formular"),
      make("w2", null),
      make("w3", "Shop"),
      make("w4", "Formular"),
      make("w5", "Formular 2"),
      make("w6", null),
    ];
    editor();
    const names = screen
      .getAllByRole("group")
      .map((one) => one.getAttribute("aria-label"))
      .filter((name) => name !== null);
    // "Formular 2" is what somebody called another one.
    expect(names).toEqual([
      "Formular 1",
      "Webhook 1",
      "Shop",
      "Formular 3",
      "Formular 2",
      "Webhook 2",
    ]);
    for (const name of names) expect(screen.getByText(name)).toBeVisible();
  });

  it("shows the name of a single webhook", () => {
    m.triggers = [hook({ name: "Formular" })];
    editor();
    expect(screen.getByRole("group", { name: "Formular" })).toHaveTextContent("Formular");
  });

  it.each([[null], ["Formular"]])(
    "protects both of two webhooks when the answer comes back in another order: %s",
    async (name) => {
      const label = name ?? "Webhook";
      const one = hook({ id: "w1", name, webhookUrl: "https://x/one" });
      const two = hook({ id: "w2", name, webhookUrl: "https://x/two" });
      m.triggers = [one, two];
      const { rerender } = editor();
      const card = (n: number) => within(screen.getByRole("group", { name: `${label} ${n}` }));
      fireEvent.click(card(1).getByRole("switch", { name: MESSAGES }));
      await waitFor(() => expect(m.update).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
      m.triggers = [two, { ...one, carriesMessages: true }];
      rerender(page());
      expect(card(1).getByText("https://x/one")).toBeInTheDocument();
      expect(screen.getAllByRole("group").map((box) => box.getAttribute("aria-label"))).toEqual([
        `${label} 1`,
        `${label} 2`,
      ]);
      fireEvent.click(card(2).getByRole("switch", { name: MESSAGES }));
      await waitFor(() => expect(m.update).toHaveBeenCalledTimes(2));
      expect(m.update.mock.calls.map(([change]) => change)).toEqual([
        { agentId: "a1", triggerId: "w1", carriesMessages: true },
        { agentId: "a1", triggerId: "w2", carriesMessages: true },
      ]);
    },
  );

  it.each(["w1", "w2"])("opens at the webhook a link names: %s", (id) => {
    const seen: unknown[] = [];
    Element.prototype.scrollIntoView = function () {
      seen.push(this.getAttribute("aria-label"));
    };
    // A schedule that is on opens first otherwise.
    m.triggers = [cron(), hook(), hook({ id: "w2" })];
    editor(true, id);
    const name = id === "w1" ? "Webhook 1" : "Webhook 2";
    const shown = screen.getByRole("group", { name });
    expect(within(shown).getByRole("switch", { name: MESSAGES })).toBeVisible();
    expect(seen).toEqual([name]);
  });

  it("opens as usual when the linked webhook is gone", () => {
    m.triggers = [cron(), hook()];
    editor(true, "gone");
    expect(screen.getByRole("switch", { name: "Zeitplan aktiv" })).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: MESSAGES })).toBeNull();
  });

  it("says what outside people get while it is on", () => {
    m.triggers = [hook({ carriesMessages: true })];
    editor();
    expect(
      screen.getByText(/bekommt nur, was für Personen von außen freigegeben ist/),
    ).toBeInTheDocument();
  });

  it("says that the webhook changes hands, to whoever is not its owner", () => {
    m.me = "me";
    m.triggers = [hook({ createdByMemberId: "me", actsForCreator: true })];
    const { unmount } = editor();
    expect(screen.queryByText(/gehört der Webhook danach dir/)).toBeNull();
    unmount();
    m.triggers = [hook({ createdByMemberId: "anna", createdByName: "Anna", actsForCreator: true })];
    const second = editor();
    expect(screen.getByText(/gehört der Webhook danach dir/)).toHaveTextContent(
      "Er nutzt dann nicht mehr die persönlichen Konten von Anna.",
    );
    second.unmount();
    m.triggers = [hook({ createdByMemberId: "anna", createdByName: "Anna" })];
    editor();
    expect(screen.getByText(/gehört der Webhook danach dir/)).not.toHaveTextContent("Konten");
  });

  it("is not offered for a schedule", () => {
    m.triggers = [cron()];
    editor();
    expect(screen.queryByRole("switch", { name: MESSAGES })).toBeNull();
  });
});

describe("what starts the agent", () => {
  it.each([
    [[cron(), hook()], "Aktiv: Zeitplan + Webhook"],
    [[cron(), hook({ enabled: false })], "Aktiv: Zeitplan"],
    [[cron({ enabled: false }), hook()], "Aktiv: Webhook"],
    [[cron({ enabled: false }), hook({ enabled: false })], "Kein automatischer Start"],
    [[], "Kein automatischer Start"],
  ])("says so in words", (triggers, line) => {
    m.triggers = triggers as TriggerDTO[];
    editor();
    expect(screen.getByText(line)).toBeInTheDocument();
  });

  it("opens on the schedule when only it is on, though a webhook exists", () => {
    m.triggers = [cron(), hook({ enabled: false })];
    editor();
    expect(screen.getByRole("switch", { name: "Zeitplan aktiv" })).toBeInTheDocument();
  });

  it("opens on the webhook when only it is on", () => {
    m.triggers = [cron({ enabled: false }), hook()];
    editor();
    expect(screen.getByRole("switch", { name: "Webhook aktiv" })).toBeInTheDocument();
  });

  it("marks the tabs whose trigger is on", () => {
    m.triggers = [cron(), hook({ enabled: false })];
    editor();
    expect(
      within(screen.getByRole("button", { name: "Zeitplan" })).getByTestId("tab-dot"),
    ).toBeTruthy();
    expect(
      within(screen.getByRole("button", { name: "Webhook" })).queryByTestId("tab-dot"),
    ).toBeNull();
  });
});

const calls = () => m.update.mock.calls.map((c) => [c[0].triggerId, c[0].enabled]);

describe("rights", () => {
  it("disables switch and remove without write rights", () => {
    m.triggers = [cron(), hook()];
    editor(false);
    expect(screen.getByRole("switch", { name: "Zeitplan aktiv" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Zeitplan entfernen" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Webhook" }));
    expect(screen.getByRole("switch", { name: "Webhook aktiv" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Webhook entfernen" })).toBeDisabled();
  });

  it("disables the switch for messages without write rights", () => {
    m.triggers = [hook()];
    editor(false);
    expect(screen.getByRole("switch", { name: MESSAGES })).toBeDisabled();
  });

  it("disables creating a webhook without write rights", () => {
    editor(false);
    fireEvent.click(screen.getByRole("button", { name: "Webhook" }));
    expect(screen.getByRole("button", { name: "Webhook-URL erstellen" })).toBeDisabled();
  });

  it("disables saving a new schedule without write rights", () => {
    editor(false);
    fireEvent.click(screen.getByRole("button", { name: "Nach Zeitplan" }));
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });
});

describe("switching a trigger on beside the other", () => {
  it("asks before switching the schedule on, and switches the webhook off first", async () => {
    m.triggers = [cron({ enabled: false }), hook()];
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Zeitplan" }));
    fireEvent.click(screen.getByRole("switch", { name: "Zeitplan aktiv" }));
    expect(m.update).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Webhook abschalten" }));
    await waitFor(() =>
      expect(calls()).toEqual([
        ["w1", false],
        ["c1", true],
      ]),
    );
  });

  it("keeps both when switching the schedule on", async () => {
    m.triggers = [cron({ enabled: false }), hook()];
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Zeitplan" }));
    fireEvent.click(screen.getByRole("switch", { name: "Zeitplan aktiv" }));
    fireEvent.click(screen.getByRole("button", { name: "Beide behalten" }));
    await waitFor(() => expect(calls()).toEqual([["c1", true]]));
  });

  it("asks before switching the webhook on, and switches the schedule off first", async () => {
    m.triggers = [cron(), hook({ enabled: false })];
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Webhook" }));
    fireEvent.click(screen.getByRole("switch", { name: "Webhook aktiv" }));
    expect(m.update).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Zeitplan abschalten" }));
    await waitFor(() =>
      expect(calls()).toEqual([
        ["c1", false],
        ["w1", true],
      ]),
    );
  });

  it("keeps both when switching the webhook on", async () => {
    m.triggers = [cron(), hook({ enabled: false })];
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Webhook" }));
    fireEvent.click(screen.getByRole("switch", { name: "Webhook aktiv" }));
    fireEvent.click(screen.getByRole("button", { name: "Beide behalten" }));
    await waitFor(() => expect(calls()).toEqual([["w1", true]]));
  });

  it("switches on without asking when the other is off", async () => {
    m.triggers = [cron({ enabled: false }), hook({ enabled: false })];
    editor();
    fireEvent.click(screen.getByRole("switch", { name: "Zeitplan aktiv" }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    await waitFor(() => expect(calls()).toEqual([["c1", true]]));
  });
});

describe("failure and dismissal", () => {
  it("creates no webhook when switching the schedule off fails", async () => {
    m.triggers = [cron()];
    m.failUpdate = true;
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Webhook" }));
    fireEvent.click(screen.getByRole("button", { name: "Webhook-URL erstellen" }));
    fireEvent.click(screen.getByRole("button", { name: "Zeitplan abschalten" }));
    await waitFor(() => expect(m.update).toHaveBeenCalled());
    expect(m.create).not.toHaveBeenCalled();
  });

  it("creates no schedule when switching the webhook off fails", async () => {
    m.triggers = [hook()];
    m.failUpdate = true;
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Zeitplan" }));
    fireEvent.click(screen.getByRole("button", { name: "Nach Zeitplan" }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    fireEvent.click(screen.getByRole("button", { name: "Webhook abschalten" }));
    await waitFor(() => expect(m.toastError).toHaveBeenCalled());
    expect(m.create).not.toHaveBeenCalled();
  });

  it("says so when switching the schedule on fails after the webhook went off", async () => {
    m.triggers = [cron({ enabled: false }), hook()];
    m.failTrigger = "c1";
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Zeitplan" }));
    fireEvent.click(screen.getByRole("switch", { name: "Zeitplan aktiv" }));
    fireEvent.click(screen.getByRole("button", { name: "Webhook abschalten" }));
    await waitFor(() =>
      expect(calls()).toEqual([
        ["w1", false],
        ["c1", true],
      ]),
    );
    await waitFor(() =>
      expect(m.toastError).toHaveBeenCalledWith(
        "Zeitplan konnte nicht eingeschaltet werden",
        expect.objectContaining({
          description:
            "Ada · Der Zeitplan wurde nicht gestartet. Abgeschaltet sind jetzt: Webhook. Grund: boom",
        }),
      ),
    );
  });

  it("says so when switching the webhook on fails after the schedule went off", async () => {
    m.triggers = [cron(), hook({ enabled: false })];
    m.failTrigger = "w1";
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Webhook" }));
    fireEvent.click(screen.getByRole("switch", { name: "Webhook aktiv" }));
    fireEvent.click(screen.getByRole("button", { name: "Zeitplan abschalten" }));
    await waitFor(() =>
      expect(calls()).toEqual([
        ["c1", false],
        ["w1", true],
      ]),
    );
    await waitFor(() =>
      expect(m.toastError).toHaveBeenCalledWith("Webhook konnte nicht eingeschaltet werden", {
        description: "Ada · Der Zeitplan ist jetzt abgeschaltet. Grund: boom",
      }),
    );
  });

  it("does nothing when the dialog is dismissed", () => {
    m.triggers = [cron()];
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Webhook" }));
    fireEvent.click(screen.getByRole("button", { name: "Webhook-URL erstellen" }));
    fireEvent.keyDown(screen.getByRole("alertdialog"), { key: "Escape" });
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(m.update).not.toHaveBeenCalled();
    expect(m.create).not.toHaveBeenCalled();
  });
});
