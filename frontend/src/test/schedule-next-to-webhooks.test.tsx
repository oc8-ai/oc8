// Starting a schedule while webhooks are on, with the real query hooks and a
// server that keeps its state: the webhooks go off one after the other and
// the schedule starts last, also when the tab is left on the way.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { TriggerDTO } from "@/lib/hooks";
import { LanguageProvider } from "@/lib/i18n";

type Row = Partial<TriggerDTO> & { id: string; kind: TriggerDTO["kind"]; enabled: boolean };

const server = vi.hoisted(() => ({
  rows: [] as unknown[],
  /** Every write, in the order it arrived. */
  writes: [] as string[],
  /** Writes refused with "boom", by what `writes` calls them. */
  refuse: new Set<string>(),
  /** While true a write waits for `answerNext`. */
  hold: false,
  waiting: [] as (() => void)[],
}));
const toast = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
}));

vi.mock("sonner", () => ({ toast }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  const rows = () => server.rows as Row[];
  const write = async (what: string, change: () => void) => {
    server.writes.push(what);
    if (server.hold) await new Promise<void>((go) => server.waiting.push(go));
    if (server.refuse.has(what)) throw new Error("boom");
    change();
  };
  const idOf = (path: string) => path.split("/").pop()!;
  return {
    ...actual,
    api: {
      get: async (path: string) =>
        rows()
          .filter((row) => path === `/agents/${row.agentId}/triggers`)
          .map((row) => ({ ...row })),
      patch: async (path: string, body: Partial<TriggerDTO>) => {
        const id = idOf(path);
        const what = body.enabled === undefined ? "save" : body.enabled ? "on" : "off";
        await write(`${what} ${id}`, () => {
          const sent = Object.entries(body).filter(([, value]) => value !== undefined);
          server.rows = rows().map((row) =>
            row.id === id ? { ...row, ...Object.fromEntries(sent) } : row,
          );
        });
      },
      post: async (_path: string, body: Partial<TriggerDTO>) =>
        write("create", () => {
          const id = body.kind === "webhook" ? "new" : "c1";
          server.rows = [...rows(), { ...body, agentId: "a1", id, enabled: true }];
        }),
      delete: async (path: string) =>
        write(`remove ${idOf(path)}`, () => {
          server.rows = rows().filter((row) => row.id !== idOf(path));
        }),
    },
  };
});
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ children }: { children: ReactNode }) => <a href="/">{children}</a>,
}));

import { TriggerEditor } from "@/routes/agents.$id";

const hook = (id: string, over: Partial<Row> = {}): Row => ({
  id,
  agentId: "a1",
  kind: "webhook",
  taskText: "x",
  enabled: true,
  webhookUrl: `https://x/${id}`,
  ...over,
});
const cron = (over: Partial<Row> = {}): Row => ({
  id: "c1",
  agentId: "a1",
  kind: "cron",
  taskText: "Bericht",
  enabled: false,
  cronExpression: "0 9 * * *",
  timezone: "Europe/Berlin",
  ...over,
});
const three = () => [hook("w1", { name: "Formular" }), hook("w2"), hook("w3")];

let view: ReturnType<typeof render>;
let qc: QueryClient;
const page = (agentId = "a1", agentName = "Ada") => (
  <LanguageProvider>
    <QueryClientProvider client={qc}>
      <TriggerEditor initial="" agentName={agentName} agentId={agentId} />
    </QueryClientProvider>
  </LanguageProvider>
);
async function open(rows: Row[]) {
  server.rows = rows;
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  view = render(page());
  await screen.findByText(rows.some((row) => row.enabled) ? /^Aktiv/ : /^Kein/);
  await waitFor(() => expect(qc.isFetching()).toBe(0));
}

const button = (name: string | RegExp) => screen.getByRole("button", { name });
const tab = (name: "Zeitplan" | "Webhook") => fireEvent.click(button(new RegExp(`^${name}$`)));
const scheduleSwitch = () => screen.getByRole("switch", { name: "Zeitplan aktiv" });
const webhooksOn = () =>
  (server.rows as Row[]).filter((row) => row.kind === "webhook" && row.enabled).map(({ id }) => id);
const schedule = () => (server.rows as Row[]).find((row) => row.kind === "cron");

/** Asks for the schedule: a new one, or the saved one switched on. */
function ask(what: string) {
  tab("Zeitplan");
  if (what === "enable") return fireEvent.click(scheduleSwitch());
  fireEvent.click(button("Nach Zeitplan"));
  fireEvent.click(button("Speichern"));
}
const start = (what: string) => (what === "enable" ? [cron()] : []);
const last = (what: string) => (what === "enable" ? "on c1" : "create");
const COULD_NOT = {
  create: "Zeitplan konnte nicht aktualisiert werden",
  enable: "Zeitplan konnte nicht eingeschaltet werden",
};

async function written(...writes: string[]) {
  await waitFor(() => expect(server.writes).toEqual(writes));
}
async function answerNext() {
  await waitFor(() => expect(server.waiting).not.toHaveLength(0));
  await act(async () => server.waiting.shift()!());
}

beforeEach(() => {
  window.localStorage.setItem("oc8-lang", "de");
  Object.assign(server, { rows: [], writes: [], refuse: new Set(), hold: false, waiting: [] });
  Object.values(toast).forEach((one) => one.mockReset());
});
afterEach(() => window.localStorage.removeItem("oc8-lang"));

describe.each(["create", "enable"] as const)("a schedule next to webhooks: %s", (what) => {
  it("goes on to its end when the tab is left", async () => {
    server.hold = true;
    await open([...start(what), ...three()]);
    ask(what);
    fireEvent.click(button("Alle Webhooks abschalten"));
    await written("off w1");
    tab("Webhook");
    for (let i = 0; i < 4; i += 1) await answerNext();
    await written("off w1", "off w2", "off w3", last(what));
    expect(webhooksOn()).toEqual([]);
    expect(schedule()?.enabled).toBe(true);
    expect(await screen.findByText("Aktiv: Zeitplan")).toBeInTheDocument();
    expect(toast.success).toHaveBeenCalledTimes(1);
    expect(toast.success.mock.calls[0][0]).toBe(
      what === "create" ? "Zeitplan aktualisiert" : "Zeitplan eingeschaltet",
    );
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("goes on to its end when the whole page is left", async () => {
    server.hold = true;
    await open([...start(what), hook("w1"), hook("w2")]);
    ask(what);
    fireEvent.click(button("Alle Webhooks abschalten"));
    await written("off w1");
    view.unmount();
    for (let i = 0; i < 3; i += 1) await answerNext();
    await written("off w1", "off w2", last(what));
    await waitFor(() => expect(toast.success).toHaveBeenCalledTimes(1));
  });

  it("says so when it fails after the tab was left", async () => {
    server.hold = true;
    server.refuse.add("off w2");
    await open([...start(what), ...three()]);
    ask(what);
    fireEvent.click(button("Alle Webhooks abschalten"));
    await written("off w1");
    tab("Webhook");
    await answerNext();
    await answerNext();
    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1));
    await written("off w1", "off w2");
  });

  it.each([
    [1, "Webhook wird abgeschaltet, danach startet der Zeitplan …"],
    [2, "Webhooks werden abgeschaltet, danach startet der Zeitplan …"],
  ])("shows in every tab that it works, with %d", async (count, text) => {
    server.hold = true;
    await open([...start(what), ...three().slice(0, count)]);
    ask(what);
    fireEvent.click(button(/abschalten$/));
    expect(await screen.findByRole("status")).toHaveTextContent(text);
    tab("Webhook");
    expect(screen.getByRole("status")).toHaveTextContent(text);
    for (let i = 0; i <= count; i += 1) await answerNext();
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  });

  it("locks the schedule and the webhooks until it is done", async () => {
    server.hold = true;
    await open([...start(what), hook("w1"), hook("w2")]);
    ask(what);
    fireEvent.click(button("Alle Webhooks abschalten"));
    await written("off w1");
    const locked = async () => {
      await waitFor(() => expect(button("Speichern")).toBeDisabled());
      fireEvent.click(button("Speichern"));
      if (what === "enable") {
        expect(scheduleSwitch()).toBeDisabled();
        expect(button("Zeitplan entfernen")).toBeDisabled();
      }
    };
    await locked();
    // Still so for whoever comes back to the tab.
    tab("Webhook");
    for (const one of screen.getAllByRole("switch", { name: "Webhook aktiv" }))
      expect(one).toBeDisabled();
    for (const one of screen.getAllByRole("button", { name: "Webhook entfernen" }))
      expect(one).toBeDisabled();
    tab("Zeitplan");
    await locked();
    for (let i = 0; i < 3; i += 1) await answerNext();
    await written("off w1", "off w2", last(what));
    await waitFor(() => expect(scheduleSwitch()).toBeEnabled());
    expect(button("Speichern")).toBeEnabled();
  });

  it("names what failed and what is off, and finishes on a second try", async () => {
    server.refuse.add("off w2");
    await open([...start(what), ...three()]);
    ask(what);
    fireEvent.click(button("Alle Webhooks abschalten"));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Webhook konnte nicht abgeschaltet werden: Webhook 1",
        {
          description:
            "Ada · Der Zeitplan wurde nicht gestartet. Abgeschaltet sind jetzt: Formular. Grund: boom",
        },
      ),
    );
    await written("off w1", "off w2");
    expect(toast.success).not.toHaveBeenCalled();
    expect(webhooksOn()).toEqual(["w2", "w3"]);

    server.refuse.clear();
    server.writes = [];
    await waitFor(() => expect(button("Speichern")).toBeEnabled());
    ask(what);
    expect(screen.getByRole("alertdialog")).toHaveTextContent(
      "Dieser Agent startet auch per Webhook: Webhook 1, Webhook 2. Alle behalten oder alle abschalten?",
    );
    fireEvent.click(button("Alle Webhooks abschalten"));
    await written("off w2", "off w3", last(what));
    expect(schedule()?.enabled).toBe(true);
  });

  it("names the only one left on, in the question and in the error", async () => {
    server.refuse.add("off w3");
    await open([...start(what), ...three()]);
    ask(what);
    fireEvent.click(button("Alle Webhooks abschalten"));
    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(button("Speichern")).toBeEnabled());
    ask(what);
    expect(screen.getByRole("alertdialog")).toHaveTextContent(
      "Dieser Agent startet auch per Webhook: Webhook 2. Webhook behalten oder abschalten?",
    );
    fireEvent.click(button("Webhook abschalten"));
    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(2));
    expect(toast.error).toHaveBeenLastCalledWith(
      "Webhook konnte nicht abgeschaltet werden: Webhook 2",
      {
        description:
          "Ada · Der Zeitplan wurde nicht gestartet. Abgeschaltet sind jetzt: Formular, Webhook 1. Grund: boom",
      },
    );
  });

  it("says which webhooks are off when the schedule itself fails", async () => {
    server.refuse.add(last(what));
    await open([...start(what), hook("w1"), hook("w2")]);
    ask(what);
    fireEvent.click(button("Alle Webhooks abschalten"));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(COULD_NOT[what], {
        description:
          "Ada · Der Zeitplan wurde nicht gestartet. Abgeschaltet sind jetzt: Webhook 1, Webhook 2. Grund: boom",
      }),
    );
    expect(toast.success).not.toHaveBeenCalled();
  });

  it("does the same with a single webhook", async () => {
    server.hold = true;
    await open([...start(what), hook("w1")]);
    ask(what);
    expect(screen.getByRole("alertdialog")).toHaveTextContent(
      "Dieser Agent startet auch per Webhook. Webhook behalten oder abschalten?",
    );
    fireEvent.click(button("Webhook abschalten"));
    await written("off w1");
    tab("Webhook");
    await answerNext();
    await answerNext();
    await written("off w1", last(what));
    expect(schedule()?.enabled).toBe(true);
    await waitFor(() => expect(toast.success).toHaveBeenCalledTimes(1));
  });

  it("says that nothing was started when a single webhook stays on", async () => {
    server.refuse.add("off w1");
    await open([...start(what), hook("w1")]);
    ask(what);
    fireEvent.click(button("Webhook abschalten"));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("Webhook konnte nicht abgeschaltet werden", {
        description: "Ada · Der Zeitplan wurde nicht gestartet. Grund: boom",
      }),
    );
    await written("off w1");
  });

  it("starts the schedule and leaves the webhooks on when they are kept", async () => {
    await open([...start(what), hook("w1"), hook("w2")]);
    ask(what);
    fireEvent.click(within(screen.getByRole("alertdialog")).getByText("Alle behalten"));
    await written(last(what));
    expect(webhooksOn()).toEqual(["w1", "w2"]);
  });
});

it("makes one schedule of two quick clicks on save", async () => {
  await open([hook("w1", { enabled: false })]);
  tab("Zeitplan");
  fireEvent.click(button("Nach Zeitplan"));
  const save = button("Speichern");
  fireEvent.click(save);
  fireEvent.click(save);
  await waitFor(() => expect(toast.success).toHaveBeenCalled());
  expect(server.writes).toEqual(["create"]);
});

describe.each(["create", "enable"] as const)("a webhook next to a schedule: %s", (what) => {
  const id = what === "enable" ? "w1" : "new";
  const rows = () => [
    cron({ enabled: true }),
    ...(what === "enable" ? [hook("w1", { enabled: false })] : []),
  ];
  const turnOn = what === "enable" ? "on w1" : "create";
  const askWebhook = () => {
    tab("Webhook");
    if (what === "enable") fireEvent.click(screen.getByRole("switch", { name: "Webhook aktiv" }));
    else fireEvent.click(button("Webhook-URL erstellen"));
    fireEvent.click(button("Zeitplan abschalten"));
  };

  it("goes on to its end when the tab is left, and shows what is stored", async () => {
    server.hold = true;
    await open(rows());
    askWebhook();
    await written("off c1");
    tab("Zeitplan");
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Zeitplan wird abgeschaltet, danach startet der Webhook …",
    );
    expect(scheduleSwitch()).toBeDisabled();
    for (let i = 0; i < 2; i += 1) await answerNext();
    await written("off c1", turnOn);
    expect(webhooksOn()).toEqual([id]);
    expect(await screen.findByText("Aktiv: Webhook")).toBeInTheDocument();
    expect(scheduleSwitch()).not.toBeChecked();
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("does not start while the schedule is still on", async () => {
    server.refuse.add("off c1");
    await open(rows());
    askWebhook();
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("Zeitplan konnte nicht abgeschaltet werden", {
        description: "Ada · boom",
      }),
    );
    await written("off c1");
  });

  it("says that the schedule is off when the webhook itself fails", async () => {
    server.hold = true;
    server.refuse.add(turnOn);
    await open(rows());
    askWebhook();
    await written("off c1");
    view.unmount();
    for (let i = 0; i < 2; i += 1) await answerNext();
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        what === "enable"
          ? "Webhook konnte nicht eingeschaltet werden"
          : "Webhook konnte nicht erstellt werden",
        { description: "Ada · Der Zeitplan ist jetzt abgeschaltet. Grund: boom" },
      ),
    );
  });
});

it("locks one agent only, and names it when its change fails", async () => {
  server.hold = true;
  server.refuse.add("off w1");
  await open([hook("w1"), hook("w9", { agentId: "a2" })]);
  const webhook = () => screen.getByRole("switch", { name: "Webhook aktiv" });
  fireEvent.click(webhook());
  await written("off w1");
  await waitFor(() => expect(webhook()).toBeDisabled());
  view.rerender(page("a2", "Bob"));
  await screen.findByText("https://x/w9");
  expect(webhook()).toBeEnabled();
  expect(screen.queryByRole("status")).toBeNull();
  await answerNext();
  await waitFor(() =>
    expect(toast.error).toHaveBeenCalledWith("Webhook konnte nicht abgeschaltet werden", {
      description: "Ada · boom",
    }),
  );
});

it("unlocks when the server never answers, and says so", async () => {
  server.hold = true;
  await open([hook("w1")]);
  const webhook = () => screen.getByRole("switch", { name: "Webhook aktiv" });
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    fireEvent.click(webhook());
    await waitFor(() => expect(webhook()).toBeDisabled());
    await act(() => vi.advanceTimersByTimeAsync(29_000));
    expect(webhook()).toBeDisabled();
    await act(() => vi.advanceTimersByTimeAsync(1_500));
    await waitFor(() => expect(webhook()).toBeEnabled());
  } finally {
    vi.useRealTimers();
  }
  expect(toast.error).toHaveBeenCalledWith("Webhook konnte nicht abgeschaltet werden", {
    description: "Ada · Der Server hat nicht geantwortet.",
  });
  // It came through after all: the page shows what is stored.
  await answerNext();
  expect(await screen.findByText("Webhook ist aus")).toBeInTheDocument();
});

it.each(["Webhook", "Zeitplan"] as const)(
  "makes no second one while the first is unanswered: %s",
  async (what) => {
    server.hold = true;
    await open([]);
    tab(what);
    if (what === "Zeitplan") fireEvent.click(button("Nach Zeitplan"));
    const name = what === "Webhook" ? "Webhook-URL erstellen" : "Speichern";
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      fireEvent.click(button(name));
      await written("create");
      await waitFor(() => expect(button(name)).toBeDisabled());
      await act(() => vi.advanceTimersByTimeAsync(30_500));
      await waitFor(() => expect(button(name)).toBeEnabled());
    } finally {
      vi.useRealTimers();
    }
    fireEvent.click(button(name));
    await waitFor(() =>
      expect(toast.error).toHaveBeenLastCalledWith(
        "Der Server hat auf den letzten Versuch noch nicht geantwortet",
        {
          description:
            "Ada · Was er angelegt hat, erscheint hier von selbst. Kommt nichts, lade die Seite neu.",
        },
      ),
    );
    // It came through after all, and once.
    await answerNext();
    expect(await screen.findByText(`Aktiv: ${what}`)).toBeInTheDocument();
    expect(server.writes).toEqual(["create"]);
  },
);

it("makes one after a late refusal", async () => {
  server.hold = true;
  server.refuse.add("create");
  await open([]);
  tab("Webhook");
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    fireEvent.click(button("Webhook-URL erstellen"));
    await written("create");
    await act(() => vi.advanceTimersByTimeAsync(30_500));
    await waitFor(() => expect(button("Webhook-URL erstellen")).toBeEnabled());
  } finally {
    vi.useRealTimers();
  }
  await answerNext();
  Object.assign(server, { hold: false, refuse: new Set() });
  fireEvent.click(button("Webhook-URL erstellen"));
  expect(await screen.findByText("Aktiv: Webhook")).toBeInTheDocument();
  expect(server.writes).toEqual(["create", "create"]);
});
