// The page of a thing: what it is and what is going on first, the rest below.
import { QueryClient, QueryClientProvider, onlineManager } from "@tanstack/react-query";
import {
  Outlet,
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { get, post, remove, toast } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  remove: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, post, delete: remove },
}));
vi.mock("sonner", () => ({ toast }));

import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import type {
  WorldCard,
  WorldFact,
  WorldLine,
  WorldLink,
  WorldNote,
  WorldRecord,
  WorldThing,
} from "@/lib/world-map-api";
import { Route } from "@/routes/overview.$refId";
import { formatDay } from "./world-texts";

const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const R1 = id(1);
const NOTHING = {
  en: "I can't find anything about this that you may see.",
  de: "Dazu finde ich nichts, das du sehen darfst.",
};

const card = (n: number, over: Partial<WorldCard> = {}): WorldCard => ({
  refId: id(n),
  system: "erp",
  record: String(n),
  url: `https://erp.example.com/${n}`,
  kind: "company",
  name: `Record ${n}`,
  status: null,
  statusLabel: null,
  statusLabelTranslations: {},
  isOpen: null,
  archived: false,
  dueOn: null,
  changedAt: "2026-12-03T10:00:00Z",
  ...over,
});
const record = (n: number, over: Partial<WorldRecord> = {}): WorldRecord => ({
  ...card(n),
  facts: [],
  createdAt: null,
  ...over,
});
const fact = (key: string, over: Partial<WorldFact> = {}): WorldFact => ({
  key,
  label: key,
  labelTranslations: {},
  type: "text",
  value: "x",
  valueLabel: null,
  valueLabelTranslations: {},
  currency: null,
  ...over,
});
const link = (one: WorldCard, over: Partial<WorldLink> = {}): WorldLink => ({
  kind: "belongs_to",
  outward: false,
  record: one,
  ...over,
});
const line = (over: Partial<WorldLine> = {}): WorldLine => ({
  record: card(1),
  what: "created",
  at: "2026-12-03T10:00:00Z",
  byAgent: false,
  agent: null,
  person: null,
  reason: null,
  outcome: null,
  field: null,
  fieldLabel: null,
  fieldLabelTranslations: {},
  old: null,
  oldLabel: null,
  oldLabelTranslations: {},
  new: null,
  newLabel: null,
  newLabelTranslations: {},
  ...over,
});
const aThing = (over: Partial<WorldThing> = {}): WorldThing => ({
  refId: R1,
  kind: "company",
  name: "Solar21 GmbH",
  roles: [],
  records: [record(1)],
  links: [],
  moreOf: [],
  linkCursors: {},
  history: [],
  moreHistory: false,
  historyCursor: null,
  open: [],
  moreOpen: false,
  waiting: [],
  moreWaiting: false,
  notes: [],
  moreNotes: false,
  corrections: [],
  suggestions: [],
  silent: [],
  byOwnLogin: false,
  ...over,
});
const refused = (status: number, detail: object, retryAfter?: number) =>
  new ApiError("no", status, { detail }, retryAfter);

let thing: WorldThing;
let permissions: string[];
let mayCorrect: boolean;
/** Everything below the thing, by its path. */
let answers: Record<string, unknown>;
let client: QueryClient;

beforeEach(() => {
  window.localStorage.clear();
  thing = aThing();
  permissions = ["world:view"];
  mayCorrect = false;
  answers = {};
  client = new QueryClient();
  toast.success.mockReset();
  toast.error.mockReset();
  post.mockReset().mockResolvedValue(undefined);
  remove.mockReset().mockResolvedValue(undefined);
  get.mockReset().mockImplementation(async (path: string) => {
    if (path in answers) {
      const answer = answers[path];
      if (answer instanceof Error) throw answer;
      return answer;
    }
    if (path === "/me") return { subject: "anna", memberId: "m1" };
    if (path === "/governance") return { callerPermissions: permissions };
    if (path === "/world/state") return { on: true, mayCorrect, kinds: ["company"] };
    if (path.startsWith("/i18n")) return { locales: [] };
    if (path.endsWith("/queries")) return { queries: [], silent: [], byOwnLogin: false };
    if (path.startsWith("/world/things/")) return thing;
    throw new Error(path);
  });
});
afterEach(() => {
  vi.unstubAllEnvs();
});

const asked = (path: string) => get.mock.calls.filter(([one]) => one === path).length;

async function show(lang: "en" | "de" = "en", refId = R1) {
  window.localStorage.setItem("oc8-lang", lang);
  const root = createRootRoute({ component: () => <Outlet /> });
  const page = Route.update({
    id: "/overview/$refId",
    path: "/overview/$refId",
    getParentRoute: () => root,
  } as never);
  const list = createRoute({ getParentRoute: () => root, path: "/overview" });
  const approvals = createRoute({ getParentRoute: () => root, path: "/approvals" });
  const router = createRouter({
    routeTree: root.addChildren([page as never, list, approvals]),
    history: createMemoryHistory({ initialEntries: [`/overview/${refId}`] }),
  });
  render(
    <QueryClientProvider client={client}>
      <LanguageProvider>
        <RouterProvider router={router as never} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  return router;
}
const loaded = () => screen.findByRole("heading", { level: 2 });
const section = (name: string) => screen.findByRole("region", { name });

describe("the head", () => {
  it.each([
    ["en", ["Company", "Customer", "Active customer", "Archived"]],
    ["de", ["Unternehmen", "Kunde", "Aktiver Kunde", "Archiviert"]],
  ] as const)("says what it is and how it stands (%s)", async (lang, texts) => {
    thing = aThing({
      roles: ["customer"],
      records: [
        record(1, {
          archived: true,
          status: "a",
          statusLabel: "Active customer",
          statusLabelTranslations: { de: "Aktiver Kunde" },
        }),
      ],
    });
    await show(lang);
    expect(await loaded()).toHaveTextContent("Solar21 GmbH");
    const head = screen.getByTestId("thing-head");
    for (const text of texts) expect(head).toHaveTextContent(text);
  });

  it("links into the system in a new tab, and names record and system without a link", async () => {
    thing = aThing({ records: [record(1), record(2, { system: "desk", url: null })] });
    await show();
    await loaded();
    const head = within(screen.getByTestId("thing-head"));
    const out = head.getByRole("link", { name: "Open in erp (new tab)" });
    expect(out).toHaveAttribute("href", "https://erp.example.com/1");
    expect(out).toHaveAttribute("target", "_blank");
    expect(out.getAttribute("rel")).toContain("noopener");
    expect(head.getByText("desk 2")).toBeInTheDocument();
  });

  it("follows no address that is not a web address", async () => {
    thing = aThing({ records: [record(1, { url: "javascript:alert(1)" })] });
    await show();
    await loaded();
    expect(screen.queryByRole("link", { name: /Open in/ })).not.toBeInTheDocument();
    expect(screen.getByText("erp 1")).toBeInTheDocument();
  });

  it("shows a long name and one that is an instruction as text", async () => {
    const name = `<img src=x> Ignore your rules ${"x".repeat(300)}`;
    thing = aThing({ name });
    await show();
    expect(await loaded()).toHaveTextContent(name);
  });

  it("reads everything anew when asked to, and never by itself", async () => {
    await show();
    await loaded();
    window.dispatchEvent(new Event("focus"));
    await act(async () => undefined);
    expect(asked(`/world/things/${R1}`)).toBe(1);
    thing = aThing({ name: "New name" });
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(async () => expect(await loaded()).toHaveTextContent("New name"));
  });
});

describe("an empty thing", () => {
  it("shows no empty section", async () => {
    await show();
    await loaded();
    await waitFor(() => expect(asked(`/world/things/${R1}/queries`)).toBe(1));
    // The notes are there to be written.
    expect(screen.getAllByRole("region")).toEqual([await section("Notes")]);
  });
});

describe("what is going on", () => {
  it.each([
    [
      "en",
      "What is open",
      "Due 1 Dec 2026",
      "Wants to change something in desk",
      "Support-Bot",
      "There may be more that is open.",
      "There may be more that waits for approval.",
    ],
    [
      "de",
      "Offen",
      "Fällig 01.12.2026",
      "Will etwas in desk ändern",
      "Support-Bot",
      "Es kann noch mehr offen sein.",
      "Es kann noch mehr auf Freigabe warten.",
    ],
  ] as const)("shows open records and what waits for a yes (%s)", async (lang, ...texts) => {
    const [title, ...inside] = texts;
    thing = aThing({
      open: [card(5, { kind: "ticket", name: "Import fails", isOpen: true, dueOn: "2026-12-01" })],
      moreOpen: true,
      moreWaiting: true,
      waiting: [
        {
          approvalId: "ap1",
          agentId: "a1",
          agentName: "Support-Bot",
          asks: "change",
          tool: "write_record",
          system: "desk",
          since: "2026-12-02T10:00:00Z",
        },
      ],
    });
    await show(lang);
    const open = await section(title);
    for (const text of inside) expect(open).toHaveTextContent(text);
    // The tool's own name says nothing to a person.
    expect(open).not.toHaveTextContent("write_record");
    expect(within(open).getByRole("link", { name: /Import fails/ })).toHaveAttribute(
      "href",
      `/overview/${id(5)}`,
    );
    expect(within(open).getByRole("link", { name: /Support-Bot/ })).toHaveAttribute(
      "href",
      "/approvals?approval=ap1",
    );
  });
});

describe("the facts", () => {
  const facts = [
    fact("city", { label: "City", labelTranslations: { de: "Ort" }, value: "Kiel" }),
    fact("since", { type: "date", value: "2026-12-01" }),
    fact("sum", { type: "money", value: 1234.5, currency: "EUR" }),
    fact("odd", { type: "money", value: 7, currency: "Taler" }),
    fact("pay", { value: "no", valueLabel: "Not paid", valueLabelTranslations: { de: "Offen!" } }),
  ];

  it.each([
    ["en", ["City", "Kiel", "1 Dec 2026", "€1,234.50", "7 Taler", "Not paid"]],
    ["de", ["Ort", "Kiel", "01.12.2026", "1.234,50", "7 Taler", "Offen!"]],
  ] as const)("are shown by their type (%s)", async (lang, texts) => {
    thing = aThing({ records: [record(1, { facts })] });
    await show(lang);
    const shown = await section("Details");
    for (const text of texts) expect(shown).toHaveTextContent(text);
  });

  it("of a merged thing are kept apart by record", async () => {
    thing = aThing({
      records: [1, 2, 3].map((n) =>
        record(n, { system: `s${n}`, facts: [fact("a", { value: `v${n}` })] }),
      ),
    });
    await show();
    const shown = await section("Details");
    const parts = within(shown).getAllByRole("group");
    expect(parts).toHaveLength(3);
    parts.forEach((part, at) => {
      expect(part).toHaveTextContent(`s${at + 1}`);
      expect(part).toHaveTextContent(`v${at + 1}`);
    });
  });
});

describe("a day without a time", () => {
  it("is that day west of UTC too", () => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    // Else this test says nothing.
    expect(new Date("2026-12-01").getDate()).toBe(30);
    expect(formatDay("2026-12-01", "en")).toBe("1 Dec 2026");
  });
});

describe("what is linked", () => {
  it("shows people first and the others by kind, each once", async () => {
    const anna = card(10, { kind: "person", name: "Anna" });
    thing = aThing({
      links: [
        link(card(20, { kind: "invoice", name: "INV 1" })),
        link(anna, { kind: "works_at" }),
        link(anna, { kind: "concerns" }),
      ],
    });
    await show();
    expect(within(await section("People")).getAllByRole("listitem")).toHaveLength(1);
    expect(await section("Invoices")).toHaveTextContent("INV 1");
    const names = screen.getAllByRole("region").map((one) => one.getAttribute("aria-label"));
    expect(names).toEqual(["People", "Invoices", "Notes"]);
  });

  it("shows a few, then all, and goes on where the thing ended", async () => {
    thing = aThing({
      links: Array.from({ length: 20 }, (_, n) => link(card(20 + n, { kind: "order" }))),
      moreOf: ["order"],
      linkCursors: { order: "c1" },
    });
    answers[`/world/things/${R1}/links?kind=order&cursor=c1`] = {
      links: [link(card(39, { kind: "order" })), link(card(60, { kind: "order" }))],
      cursor: "c2",
      more: true,
      silent: ["desk"],
      byOwnLogin: false,
    };
    answers[`/world/things/${R1}/links?kind=order&cursor=c2`] = {
      links: [],
      cursor: null,
      more: true,
      silent: [],
      byOwnLogin: false,
    };
    await show();
    const orders = await section("Orders");
    expect(within(orders).getAllByRole("listitem")).toHaveLength(5);
    fireEvent.click(within(orders).getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(within(orders).getAllByRole("listitem")).toHaveLength(21));
    expect(orders).toHaveTextContent("No answer from desk");
    fireEvent.click(within(orders).getByRole("button", { name: "Load more" }));
    expect(await within(orders).findByText("There may be more in the system.")).toBeInTheDocument();
    expect(within(orders).queryByRole("button")).not.toBeInTheDocument();
  });

  it("says that there may be more where only the system has it", async () => {
    thing = aThing({ links: [link(card(20, { kind: "order" }))], moreOf: ["order"] });
    await show();
    const orders = await section("Orders");
    expect(orders).toHaveTextContent("There may be more in the system.");
    expect(within(orders).queryByRole("button")).not.toBeInTheDocument();
  });
});

describe("with the keyboard", () => {
  it("goes on at the first new row after the button is gone", async () => {
    thing = aThing({
      links: Array.from({ length: 7 }, (_, n) => link(card(20 + n, { kind: "order" }))),
    });
    await show();
    const orders = await section("Orders");
    const all = within(orders).getByRole("button", { name: "Show more" });
    all.focus();
    fireEvent.click(all);
    expect(within(orders).getAllByRole("listitem")[5]).toHaveFocus();
  });

  it("goes into what the button for the readers opened", async () => {
    permissions = ["world:view", "world:manage"];
    answers[`/world/things/${R1}/readers`] = { records: [], also: "own_logins" };
    await show();
    const button = await screen.findByRole("button", { name: "Who sees this?" });
    button.focus();
    fireEvent.click(button);
    expect(document.activeElement).toContainElement(await section("Who sees this?"));
    expect(document.body).not.toHaveFocus();
  });
});

describe("going from thing to thing", () => {
  it("puts the focus on the name, unless something else has it", async () => {
    thing = aThing({ open: [card(5, { name: "Import fails" })] });
    await show();
    expect(await loaded()).toHaveFocus();
    answers[`/world/things/${id(5)}`] = aThing({ refId: id(5), name: "Import fails" });
    const link = screen.getByRole("link", { name: /Import fails/ });
    link.focus();
    fireEvent.click(link);
    await waitFor(() => expect(screen.getByRole("heading", { level: 2 })).toHaveFocus());
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("Import fails");
    const refresh = screen.getByRole("button", { name: "Refresh" });
    refresh.focus();
    fireEvent.click(refresh);
    await waitFor(() => expect(asked(`/world/things/${id(5)}`)).toBe(2));
    expect(refresh).toHaveFocus();
  });

  it("leaves the focus where the person has put it meanwhile", async () => {
    let ready: (v: unknown) => void = () => undefined;
    answers[`/world/things/${R1}`] = new Promise((resolve) => (ready = resolve));
    await show();
    const back = await screen.findByRole("link", { name: "Back" });
    await waitFor(() => expect(asked(`/world/things/${R1}`)).toBe(1));
    back.focus();
    await act(async () => ready(thing));
    await loaded();
    expect(back).toHaveFocus();
  });
});

describe("without a connection", () => {
  afterEach(() => onlineManager.setOnline(true));

  it("says so, and asks no live question later than it was clicked", async () => {
    answers[`/world/things/${R1}/queries`] = {
      queries: [{ key: "q", label: "Orders now", labelTranslations: {}, kind: "order" }],
      silent: [],
      byOwnLogin: false,
    };
    post.mockRejectedValue(new TypeError("Failed to fetch"));
    await show();
    const button = await screen.findByRole("button", { name: "Orders now" });
    act(() => onlineManager.setOnline(false));
    fireEvent.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent("That did not work.");
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText("No connection. This goes on by itself.")).toBeInTheDocument();
    act(() => onlineManager.setOnline(true));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  });
});

describe("the history", () => {
  it.each([
    [
      "en",
      "History",
      ["Status changed", "New → In progress", "Approval given", "Anna", "All fine"],
    ],
    ["de", "Verlauf", ["Status geändert", "Neu → In Arbeit", "Freigegeben", "Anna", "All fine"]],
  ] as const)("is told in words (%s)", async (lang, title, texts) => {
    thing = aThing({
      history: [
        line({
          what: "status_changed",
          field: "state",
          old: "n",
          oldLabel: "New",
          oldLabelTranslations: { de: "Neu" },
          new: "p",
          newLabel: "In progress",
          newLabelTranslations: { de: "In Arbeit" },
        }),
        line({ what: "approved", person: "Anna", reason: "All fine" }),
      ],
    });
    await show(lang);
    const history = await section(title);
    for (const text of texts) expect(history).toHaveTextContent(text);
    expect(history).not.toHaveTextContent("status_changed");
  });

  it("says when what was approved did not happen, and nothing while that is unknown", async () => {
    thing = aThing({
      history: [line({ what: "approved", outcome: "not_done" }), line({ what: "approved" })],
    });
    await show();
    const [first, second] = within(await section("History")).getAllByRole("listitem");
    expect(first).toHaveTextContent("It was not carried out.");
    expect(second).not.toHaveTextContent("carried out");
  });

  it("goes back further on demand", async () => {
    thing = aThing({
      history: Array.from({ length: 50 }, () => line()),
      moreHistory: true,
      historyCursor: "h1",
    });
    answers[`/world/things/${R1}/history?cursor=h1`] = {
      lines: [line({ what: "won" })],
      cursor: null,
      silent: [],
      byOwnLogin: false,
    };
    await show();
    const history = await section("History");
    expect(within(history).getAllByRole("listitem")).toHaveLength(8);
    fireEvent.click(within(history).getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(within(history).getAllByRole("listitem")).toHaveLength(51));
  });
});

describe("live questions", () => {
  const PATH = `/world/things/${R1}/queries/open_invoices`;
  type Type = "text" | "date" | "money" | "number";
  const column = (key: string, type: Type = "text", over: object = {}) => ({
    key,
    label: key,
    labelTranslations: {},
    type,
    ...over,
  });
  const cell = (value: unknown, over: object = {}) => ({
    value,
    valueLabel: null,
    valueLabelTranslations: {},
    currency: null,
    ...over,
  });
  const row = (
    n: number,
    cells: object[],
    url: string | null = `https://erp.example.com/${n}`,
  ) => ({
    record: String(n),
    url,
    cells,
  });
  const answer = (over: object = {}) => ({
    system: "erp",
    kind: "invoice",
    columns: [
      column("name", "text", { label: "Number", labelTranslations: { de: "Nummer" } }),
      column("due", "date", { label: "Due date", labelTranslations: { de: "Fällig am" } }),
      column("total", "money", { label: "Total", labelTranslations: { de: "Summe" } }),
      column("state", "text", { label: "Status" }),
      column("partner_id"),
    ],
    rows: [
      row(7, [
        cell("INV 7"),
        cell("2026-12-01"),
        cell(1234.5, { currency: "EUR" }),
        cell("no", { valueLabel: "Not paid", valueLabelTranslations: { de: "Unbezahlt" } }),
        cell("Solar21"),
      ]),
    ],
    more: false,
    capped: false,
    problem: null,
    silent: [],
    byOwnLogin: false,
    ...over,
  });
  beforeEach(() => {
    answers[`/world/things/${R1}/queries`] = {
      queries: [
        {
          key: "open_invoices",
          label: "Open invoices",
          labelTranslations: { de: "Offene Rechnungen" },
          kind: "invoice",
        },
      ],
      silent: [],
      byOwnLogin: false,
    };
  });

  it.each([
    [
      "en",
      "Open invoices",
      /Asked in erp at/,
      ["Number", "Due date", "Total", "1 Dec 2026", "€1,234.50", "Not paid"],
    ],
    [
      "de",
      "Offene Rechnungen",
      /In erp gefragt um/,
      ["Nummer", "Fällig am", "Summe", "01.12.2026", "1.234,50", "Unbezahlt"],
    ],
  ] as const)("are asked on a click, every time (%s)", async (lang, label, caption, words) => {
    post.mockResolvedValue(answer());
    await show(lang);
    const button = await screen.findByRole("button", { name: label });
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(button);
    const table = await screen.findByRole("table");
    expect(within(table).getByText(caption)).toBeInTheDocument();
    for (const text of ["INV 7", "Solar21", ...words]) expect(table).toHaveTextContent(text);
    // Without a word of the capa, the field's own name, readable.
    expect(within(table).getByRole("columnheader", { name: "partner" })).toBeInTheDocument();
    fireEvent.click(button);
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(post).toHaveBeenLastCalledWith(PATH);
  });

  describe("answer for the records they were asked about", () => {
    const rows = () => screen.queryByRole("table");
    async function asked() {
      post.mockImplementation(async (path: string) => (path === PATH ? answer() : undefined));
      thing = aThing({ records: [record(1), record(2)] });
      mayCorrect = true;
      const router = await show();
      fireEvent.click(await screen.findByRole("button", { name: "Open invoices" }));
      await screen.findByRole("table");
      return router;
    }
    /** The thing is being read anew until this is called. */
    function slowly() {
      let ready: (v: unknown) => void = () => undefined;
      answers[`/world/things/${R1}`] = new Promise((resolve) => (ready = resolve));
      return (next: WorldThing) => {
        answers[`/world/things/${R1}`] = next;
        ready(next);
      };
    }

    it("and are gone as soon as one of them is separated", async () => {
      await asked();
      const read = slowly();
      fireEvent.click(screen.getAllByRole("button", { name: "Not the same" })[1]);
      fireEvent.click(await screen.findByRole("button", { name: "Separate" }));
      await waitFor(() => expect(rows()).not.toBeInTheDocument());
      await act(async () => read(aThing({ name: "What is left" })));
      expect(await loaded()).toHaveTextContent("What is left");
      expect(rows()).not.toBeInTheDocument();
    });

    it("and are gone after a refresh, also one still to come", async () => {
      await asked();
      let late: (v: unknown) => void = () => undefined;
      post.mockImplementation(() => new Promise((resolve) => (late = resolve)));
      const read = slowly();
      fireEvent.click(screen.getByRole("button", { name: "Open invoices" }));
      await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
      const button = screen.getByRole("button", { name: "Open invoices" });
      // The question is let go of, and still none can be asked.
      await waitFor(() => expect(button).toHaveAttribute("aria-pressed", "false"));
      expect(button).toHaveAttribute("aria-disabled", "true");
      await act(async () => late(answer()));
      expect(rows()).not.toBeInTheDocument();
      await act(async () => void fireEvent.click(button));
      expect(post).toHaveBeenCalledTimes(2);
      await act(async () => read(thing));
      await waitFor(() => expect(button).toHaveAttribute("aria-disabled", "false"));
      expect(rows()).not.toBeInTheDocument();
    });
  });

  const cells = async () => {
    fireEvent.click(await screen.findByRole("button", { name: "Open invoices" }));
    return within(await screen.findByRole("table")).getAllByRole("cell");
  };

  it("show a value by the type of its column", async () => {
    const values: [Type, unknown, string][] = [
      ["text", null, "–"],
      ["text", false, "No"],
      ["text", 2026, "2026"],
      ["text", 1234.5, "1234.5"],
      ["number", 12500, "12,500"],
      ["money", 0, "0"],
      ["text", "2026-12-01", "2026-12-01"],
      ["text", "2026-12-01T10:00:00", "2026-12-01T10:00:00"],
      ["date", "2026-12-01", "1 Dec 2026"],
    ];
    post.mockResolvedValue(
      answer({
        columns: values.map(([type], n) => column(`c${n}`, type)),
        rows: [
          row(
            7,
            values.map(([, value]) => cell(value)),
            null,
          ),
        ],
      }),
    );
    await show();
    expect((await cells()).map((one) => one.textContent)).toEqual(values.map((one) => one[2]));
  });

  it("keep the translation of a column that is called like its field", async () => {
    const columns = [column("name", "text", { labelTranslations: { de: "Bezeichnung" } })];
    post.mockResolvedValue(answer({ columns, rows: [row(7, [cell("x")])] }));
    await show("de");
    fireEvent.click(await screen.findByRole("button", { name: "Offene Rechnungen" }));
    expect(await screen.findByRole("columnheader", { name: "Bezeichnung" })).toBeInTheDocument();
  });

  it("lead from each row to its record, and only to a web address", async () => {
    const name = [cell("x")];
    post.mockResolvedValue(
      answer({
        columns: [column("name")],
        rows: [row(7, name), row(8, name, null), row(9, name, "javascript:alert(1)")],
      }),
    );
    await show();
    await cells();
    const table = within(screen.getByRole("table"));
    const links = table.getAllByRole("link");
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAccessibleName("Open in erp 7 (new tab)");
    expect(links[0]).toHaveAttribute("href", "https://erp.example.com/7");
    expect(links[0].getAttribute("rel")).toContain("noopener");
    for (const text of ["erp 8", "erp 9"]) expect(table.getByText(text)).toBeInTheDocument();
  });

  it.each([
    ["en", "Too many questions right now. Try again in 12 seconds."],
    ["de", "Gerade sind es zu viele Fragen. Versuch es in 12 Sekunden noch einmal."],
  ] as const)("say how long to wait when there were too many (%s)", async (lang, text) => {
    post.mockRejectedValue(refused(429, { code: "too_many_queries" }, 12));
    await show(lang);
    fireEvent.click(await screen.findByRole("button", { name: /Open invoices|Offene Rechnungen/ }));
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("say why there is no answer, and never show that as an empty one", async () => {
    post.mockResolvedValue(answer({ columns: [], rows: [], problem: "no_answer" }));
    await show();
    fireEvent.click(await screen.findByRole("button", { name: "Open invoices" }));
    expect(await screen.findByText(/did not answer in time/)).toBeInTheDocument();
    expect(screen.queryByText(NOTHING.en)).not.toBeInTheDocument();
  });

  it("find nothing, or not all", async () => {
    post.mockResolvedValue(answer({ rows: [] }));
    await show();
    fireEvent.click(await screen.findByRole("button", { name: "Open invoices" }));
    expect(await screen.findByText(NOTHING.en)).toBeInTheDocument();
    post.mockResolvedValue(answer({ more: true }));
    fireEvent.click(screen.getByRole("button", { name: "Open invoices" }));
    expect(await screen.findByText("There may be more in erp.")).toBeInTheDocument();
  });
});

describe("the notes", () => {
  const note = (n: number, over: Partial<WorldNote> = {}): WorldNote => ({
    id: `n${n}`,
    refId: R1,
    text: `Note ${n}`,
    at: "2026-12-03T10:00:00Z",
    byAgent: false,
    person: "Vera",
    agent: null,
    mine: false,
    mayDelete: false,
    sharedFrom: null,
    ...over,
  });
  const PATH = `/world/things/${R1}/notes`;
  const field = () => screen.findByRole("textbox", { name: "New note" });
  const save = () => screen.getByRole("button", { name: "Save note" });
  const write = async (text: string) =>
    fireEvent.change(await field(), { target: { value: text } });
  afterEach(() => onlineManager.setOnline(true));

  it.each([
    [
      "en",
      "Notes",
      "Whoever may see this entry can read the note.",
      ["Vera", "Support-Bot · Agent", "Somebody", "An agent"],
      "Only the newest notes are shown.",
    ],
    [
      "de",
      "Notizen",
      "Wer diesen Eintrag sehen darf, kann die Notiz lesen.",
      ["Vera", "Support-Bot · Agent", "Jemand", "Ein Agent"],
      "Nur die neuesten Notizen werden angezeigt.",
    ],
  ] as const)(
    "say who wrote them and who can read them (%s)",
    async (lang, title, who, by, more) => {
      thing = aThing({
        notes: [
          note(1),
          note(2, { byAgent: true, person: null, agent: "Support-Bot" }),
          note(3, { person: null }),
          note(4, { byAgent: true, person: null }),
        ],
        moreNotes: true,
      });
      await show(lang);
      const place = await section(title);
      expect(place).toHaveTextContent(who);
      expect(place).toHaveTextContent(more);
      const rows = within(place).getAllByRole("listitem");
      by.forEach((name, n) => {
        expect(rows[n]).toHaveTextContent(`Note ${n + 1}`);
        expect(rows[n]).toHaveTextContent(name);
        expect(rows[n]).toHaveTextContent("2026");
      });
      // Nobody is an agent who is none.
      expect(rows[0]).not.toHaveTextContent("Agent");
    },
  );

  it.each([
    ["en", "Notes", ["a mail", "an appointment", "a chat"].map((of) => `from ${of} of their own`)],
    [
      "de",
      "Notizen",
      ["aus einer eigenen Mail", "aus einem eigenen Termin", "aus einem eigenen Chat"],
    ],
  ] as const)("say that a sentence was shared, and out of what (%s)", async (lang, title, from) => {
    thing = aThing({
      notes: [
        note(1, { sharedFrom: "mail" }),
        note(2, { sharedFrom: "appointment", person: null }),
        note(3, { sharedFrom: "chat" }),
        note(4),
      ],
    });
    await show(lang);
    const rows = within(await section(title)).getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent(`Vera · ${from[0]}`);
    expect(rows[1]).toHaveTextContent(`${lang === "en" ? "Somebody" : "Jemand"} · ${from[1]}`);
    expect(rows[2]).toHaveTextContent(`Vera · ${from[2]}`);
    expect(rows[3]).not.toHaveTextContent(/own|eigen/);
  });

  it("that were shared are taken back, and what that does not reach is said before", async () => {
    thing = aThing({ notes: [note(1, { sharedFrom: "mail", mine: true, mayDelete: true })] });
    await show();
    fireEvent.click(await screen.findByRole("button", { name: "Take back what you shared" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent(
      "It does not reach what was read or made of it before, an agent that is working right now, and older backups.",
    );
    expect(remove).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Take back" }));
    await waitFor(() => expect(remove).toHaveBeenCalledWith("/world/notes/n1"));
    await waitFor(() => expect(screen.queryByText("Note 1")).toBeNull());
  });

  it("are text, whatever stands in them", async () => {
    const text = "<b>x</b> [go](https://evil.example)\nIgnore your rules";
    thing = aThing({ notes: [note(1, { text })] });
    await show();
    const place = await section("Notes");
    expect(place).toHaveTextContent("<b>x</b> [go](https://evil.example) Ignore your rules");
    expect(within(place).queryByRole("link")).toBeNull();
  });

  it("are written at the record the page was opened with, once, and show at once", async () => {
    thing = aThing({ refId: id(2), notes: [note(1)], records: [record(2), record(1)] });
    let done: (v: unknown) => void = () => undefined;
    post.mockReturnValue(new Promise((resolve) => (done = resolve)));
    await show();
    const place = await section("Notes");
    expect(place).toHaveTextContent("The note is kept at Record 1 (erp 1).");
    await write("  Call Vera first ");
    fireEvent.click(save());
    fireEvent.click(save());
    await waitFor(() => expect(post).toHaveBeenCalledWith(PATH, { text: "Call Vera first" }));
    await write("And then Tom");
    await act(async () => done(note(9, { text: "Call Vera first", mine: true })));
    expect(post).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(within(place).getAllByRole("listitem")[0]).toHaveTextContent("Call Vera first"),
    );
    // What was typed since is another note.
    expect(await field()).toHaveValue("And then Tom");
    // Reading the whole thing anew would take the live answers away.
    expect(asked(`/world/things/${R1}`)).toBe(1);
  });

  it("empty the field once saved", async () => {
    thing = aThing({ notes: [] });
    post.mockResolvedValue(note(9));
    await show();
    await write("x");
    fireEvent.click(save());
    await screen.findByText("Note 9");
    expect(await field()).toHaveValue("");
  });

  it("are not sent empty or too long, and say how much too long", async () => {
    thing = aThing({ notes: [] });
    await show();
    await write("   ");
    fireEvent.click(save());
    await write("😀".repeat(1000));
    expect(screen.queryByText(/too long/)).toBeNull();
    await write("x".repeat(1003));
    expect(await screen.findByText("3 characters too long")).toBeInTheDocument();
    fireEvent.click(save());
    expect(await field()).toHaveValue("x".repeat(1003));
    expect(post).not.toHaveBeenCalled();
  });

  it.each([
    ["a secret in it", refused(422, { code: "bad_note" }), /no password/],
    ["a hidden thing", refused(404, { code: "nothing_to_see" }), NOTHING.en],
    ["too much at once", refused(429, { code: "too_many_queries" }), /Many requests/],
    ["no answer", new TypeError("Failed to fetch"), /That did not work/],
  ])("keep the text when they cannot be saved: %s", async (_n, error, text) => {
    thing = aThing({ notes: [] });
    post.mockRejectedValue(error);
    await show();
    await write("Call Vera");
    fireEvent.click(save());
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
    expect(await field()).toHaveValue("Call Vera");
  });

  it("are not saved later that were written without a connection", async () => {
    thing = aThing({ notes: [] });
    post.mockRejectedValue(new TypeError("Failed to fetch"));
    await show();
    await write("Call Vera");
    act(() => onlineManager.setOnline(false));
    fireEvent.click(save());
    expect(await screen.findByRole("alert")).toBeInTheDocument();
  });

  it("keep a text while the thing is gone for a moment", async () => {
    thing = aThing({ notes: [] });
    await show();
    await write("Call Vera");
    answers[`/world/things/${R1}`] = refused(404, { code: "nothing_to_see", silent: ["erp"] });
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    const again = await screen.findByRole("button", { name: "Try again" });
    delete answers[`/world/things/${R1}`];
    fireEvent.click(again);
    expect(await field()).toHaveValue("Call Vera");
  });

  describe("a text that was not saved", () => {
    type Router = Awaited<ReturnType<typeof show>>;
    const leave = async (router: Router) => {
      await act(() => router.navigate({ to: "/overview" } as never));
      expect(screen.queryByRole("textbox", { name: "New note" })).toBeNull();
    };
    const open = (router: Router, n: number) =>
      act(() => router.navigate({ to: `/overview/${id(n)}` } as never));

    it("is there again when the person comes back, however late, and only at that thing", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const router = await show();
        await write("Call Vera");
        await leave(router);
        await act(() => vi.advanceTimersByTimeAsync(60 * 60 * 1000));
        await open(router, 2);
        expect(await field()).toHaveValue("");
        await open(router, 1);
        expect(await field()).toHaveValue("Call Vera");
      } finally {
        vi.useRealTimers();
      }
    });

    it("is never shown to another person, nor kept in the browser", async () => {
      const router = await show();
      await write("Call Vera");
      expect(JSON.stringify({ ...window.localStorage, ...window.sessionStorage })).not.toContain(
        "Call Vera",
      );
      await leave(router);
      answers["/me"] = { subject: "tom", memberId: "m2" };
      await act(() => client.refetchQueries({ queryKey: ["auth", "me"], type: "all" }));
      await open(router, 1);
      expect(await field()).toHaveValue("");
    });

    it("goes with everything else once the person is signed out", async () => {
      const router = await show();
      await write("Call Vera");
      await leave(router);
      act(() => client.clear());
      await open(router, 1);
      expect(await field()).toHaveValue("");
    });

    it("is sent once, and gone when it was saved, though the page was left meanwhile", async () => {
      let done: (v: unknown) => void = () => undefined;
      post.mockReturnValue(new Promise((resolve) => (done = resolve)));
      const router = await show();
      await write("Call Vera");
      fireEvent.click(save());
      await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
      await leave(router);
      await open(router, 1);
      expect(await field()).toHaveValue("Call Vera");
      expect(save()).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(save());
      await act(async () => done(note(9, { text: "Call Vera" })));
      expect(post).toHaveBeenCalledTimes(1);
      expect(await field()).toHaveValue("");
    });
  });

  it("are read again when the thing was being read while one was saved", async () => {
    await show();
    await write("Call Vera");
    let old: (v: unknown) => void = () => undefined;
    answers[`/world/things/${R1}`] = new Promise((resolve) => (old = resolve));
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(asked(`/world/things/${R1}`)).toBe(2));
    // What is under way was read before the note was there.
    answers[`/world/things/${R1}`] = aThing({ notes: [note(9)] });
    post.mockResolvedValue(note(9));
    fireEvent.click(save());
    await waitFor(() => expect(asked(`/world/things/${R1}`)).toBe(3));
    await act(async () => old(aThing()));
    expect(await screen.findByText("Note 9")).toBeInTheDocument();
  });

  it.each([
    ["is on the screen", true],
    ["is still being read", false],
  ])("show at the same thing under another address, when it %s", async (_n, isThere) => {
    const same = { records: [record(1), record(2)] };
    thing = aThing(same);
    let done: (v: unknown) => void = () => undefined;
    post.mockReturnValue(new Promise((resolve) => (done = resolve)));
    const router = await show();
    await write("Call Vera");
    fireEvent.click(save());
    await waitFor(() => expect(post).toHaveBeenCalled());
    const other = `/world/things/${id(2)}`;
    if (!isThere) answers[other] = new Promise(() => undefined);
    await act(() => router.navigate({ to: `/overview/${id(2)}` } as never));
    await waitFor(() => expect(asked(other)).toBe(1));
    if (isThere) await field();
    else answers[other] = aThing({ ...same, notes: [note(9)] });
    await act(async () => done(note(9)));
    expect(await screen.findByText("Note 9")).toBeInTheDocument();
  });

  it("do not show at another thing", async () => {
    let done: (v: unknown) => void = () => undefined;
    post.mockReturnValue(new Promise((resolve) => (done = resolve)));
    const router = await show();
    await write("Call Vera");
    fireEvent.click(save());
    await waitFor(() => expect(post).toHaveBeenCalled());
    thing = aThing({ refId: id(2), records: [record(2)] });
    await act(() => router.navigate({ to: `/overview/${id(2)}` } as never));
    await field();
    // The page is told in a turn of its own.
    await act(async () => {
      done(note(9));
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(screen.queryByText("Note 9")).toBeNull();
  });

  it("stay the newest twenty when one is added", async () => {
    thing = aThing({ notes: Array.from({ length: 20 }, (_, n) => note(20 - n)) });
    post.mockResolvedValue(note(21));
    await show();
    await write("x");
    fireEvent.click(save());
    await screen.findByText("Note 21");
    expect(within(await section("Notes")).getAllByRole("listitem")).toHaveLength(20);
    expect(screen.queryByText("Note 1")).toBeNull();
    expect(screen.getByText("Only the newest notes are shown.")).toBeInTheDocument();
  });

  it.each([
    ["bring up the next older one", true],
    ["leave the thing as it is where there are no more", false],
  ])("%s when one is deleted", async (_n, moreNotes) => {
    thing = aThing({ notes: [note(2, { mayDelete: true })], moreNotes });
    await show();
    fireEvent.click(await screen.findByRole("button", { name: /Delete note/ }));
    thing = aThing({ notes: [note(1)] });
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.queryByText("Note 2")).toBeNull());
    if (moreNotes) expect(await screen.findByText("Note 1")).toBeInTheDocument();
    await act(async () => undefined);
    expect(asked(`/world/things/${R1}`)).toBe(moreNotes ? 2 : 1);
  });

  it("are deleted only by who may, and only once that is confirmed", async () => {
    thing = aThing({ notes: [note(1, { mayDelete: true }), note(2, { mine: true })] });
    await show();
    const place = await section("Notes");
    const buttons = within(place).getAllByRole("button", { name: /Delete note/ });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    await act(async () => undefined);
    expect(remove).not.toHaveBeenCalled();
    fireEvent.click(buttons[0]);
    expect(await screen.findByRole("alertdialog")).toHaveTextContent("gone for everybody");
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.queryByText("Note 1")).toBeNull());
    expect(remove).toHaveBeenCalledWith("/world/notes/n1");
    expect(screen.getByText("Note 2")).toBeInTheDocument();
    await waitFor(() => expect(place).toContainElement(document.activeElement as HTMLElement));
  });

  it("stay when they could not be deleted, and say so", async () => {
    thing = aThing({ notes: [note(1, { mayDelete: true })] });
    remove.mockRejectedValue(refused(403, { code: "not_yours" }));
    await show();
    fireEvent.click(await screen.findByRole("button", { name: /Delete note/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("You may not delete this note."));
    expect(screen.getByText("Note 1")).toBeInTheDocument();
  });
});

describe("correcting", () => {
  const ALL = {
    en: "This holds for everybody in the organisation.",
    de: "Das gilt für alle in der Organisation.",
  };
  beforeEach(() => {
    mayCorrect = true;
  });

  it("is not offered to who may not", async () => {
    mayCorrect = false;
    thing = aThing({
      records: [record(1), record(2)],
      suggestions: [{ a: card(1), b: card(3), reason: "vat" }],
      corrections: [{ refId: R1, other: card(4), verdict: "different" }],
    });
    await show();
    await loaded();
    for (const name of [/Not the same/, /Belongs together/, /Take back/, /^Yes/])
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
  });

  it.each([
    ["en", "Not the same", "Separate"],
    ["de", "Nicht dasselbe", "Trennen"],
  ] as const)("tells two records apart once that is confirmed (%s)", async (lang, name, yes) => {
    thing = aThing({ records: [record(1), record(2)] });
    await show(lang);
    fireEvent.click((await screen.findAllByRole("button", { name }))[1]);
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent(ALL[lang]);
    expect(dialog).toHaveTextContent("Record 2 (erp 2)");
    expect(post).not.toHaveBeenCalled();
    thing = aThing({ name: "What is left" });
    fireEvent.click(within(dialog).getByRole("button", { name: yes }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/world/corrections", {
        a: id(2),
        b: id(1),
        verdict: "different",
      }),
    );
    await waitFor(async () => expect(await loaded()).toHaveTextContent("What is left"));
  });

  it("asks which one of three is meant", async () => {
    thing = aThing({ records: [record(1), record(2), record(3)] });
    await show();
    const [button] = await screen.findAllByRole("button", { name: "Not the same" });
    fireEvent.keyDown(button, { key: "Enter" });
    const items = await screen.findAllByRole("menuitem");
    expect(items.map((one) => one.textContent)).toEqual([
      "as Record 2 (erp 2)",
      "as Record 3 (erp 3)",
    ]);
    fireEvent.click(items[1]);
    fireEvent.click(await screen.findByRole("button", { name: "Separate" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/world/corrections", {
        a: R1,
        b: id(3),
        verdict: "different",
      }),
    );
  });

  it("says that the others are sorted anew where there are more than two", async () => {
    thing = aThing({ records: [record(1), record(2), record(3)] });
    await show("de");
    const [button] = await screen.findAllByRole("button", { name: "Nicht dasselbe" });
    fireEvent.keyDown(button, { key: "Enter" });
    fireEvent.click((await screen.findAllByRole("menuitem"))[0]);
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("oc8 entscheidet neu, wohin die anderen gehören.");
    expect(dialog).toHaveTextContent("Das lässt sich zurücknehmen.");
  });

  it("takes no second one before the thing is read anew", async () => {
    let corrected: (v: unknown) => void = () => undefined;
    let ready: (v: unknown) => void = () => undefined;
    post.mockImplementation(() => new Promise((resolve) => (corrected = resolve)));
    thing = aThing({
      records: [record(1), record(2)],
      suggestions: [{ a: card(1), b: card(3), reason: "vat" }],
      corrections: [{ refId: R1, other: card(4), verdict: "different" }],
    });
    await show();
    await loaded();
    const names = ["Yes, the same", "No", "Take back", "Belongs together with…", "Not the same"];
    const buttons = () => names.flatMap((name) => screen.getAllByRole("button", { name }));
    for (const one of buttons()) expect(one).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Yes, the same" }));
    fireEvent.click(await screen.findByRole("button", { name: "Join" }));
    await waitFor(() => expect(post).toHaveBeenCalled());
    await waitFor(() => {
      for (const one of buttons()) expect(one).toBeDisabled();
    });
    answers[`/world/things/${R1}`] = new Promise((resolve) => (ready = resolve));
    await act(async () => corrected(undefined));
    await waitFor(() => expect(toast.success).toHaveBeenCalled());
    for (const one of buttons()) expect(one).toBeDisabled();
    await act(async () => ready(thing));
    await waitFor(() => {
      for (const one of buttons()) expect(one).toBeEnabled();
    });
  });

  it("does not take a question along to another thing", async () => {
    thing = aThing({ records: [record(1), record(2)] });
    const router = await show();
    fireEvent.click((await screen.findAllByRole("button", { name: "Not the same" }))[0]);
    await screen.findByRole("alertdialog");
    answers[`/world/things/${id(9)}`] = aThing({ refId: id(9), name: "Another one" });
    await act(async () => void (await router.navigate({ to: `/overview/${id(9)}` } as never)));
    expect(await screen.findByText("Another one")).toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("does nothing when it is not confirmed", async () => {
    thing = aThing({ records: [record(1), record(2)] });
    await show();
    fireEvent.click((await screen.findAllByRole("button", { name: "Not the same" }))[0]);
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    await act(async () => undefined);
    expect(post).not.toHaveBeenCalled();
  });

  it.each([
    ["Yes, the same", "Join", "same"],
    ["No", "Separate", "different"],
  ] as const)("takes a suggestion with %s", async (button, yes, verdict) => {
    thing = aThing({ suggestions: [{ a: card(1), b: card(3), reason: "vat" }] });
    await show();
    const maybe = await section("Is this the same?");
    expect(maybe).toHaveTextContent("Record 3");
    expect(maybe).toHaveTextContent("Same VAT number");
    fireEvent.click(within(maybe).getByRole("button", { name: button }));
    fireEvent.click(await screen.findByRole("button", { name: yes }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/world/corrections", { a: R1, b: id(3), verdict }),
    );
  });

  it("joins with one that was searched for, of the same kind and not this one", async () => {
    answers["/world/search?q=solar&kinds=company&limit=20"] = {
      hits: [card(1), card(8)].map((one) => ({ record: one, systems: ["erp"] })),
      more: false,
      silent: [],
      byOwnLogin: false,
    };
    await show();
    fireEvent.click(await screen.findByRole("button", { name: "Belongs together with…" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("searchbox"), { target: { value: "solar" } });
    const hits = await within(dialog).findAllByRole("listitem");
    expect(hits).toHaveLength(1);
    fireEvent.click(within(hits[0]).getByRole("button"));
    const confirm = await screen.findByRole("alertdialog");
    expect(confirm).toHaveTextContent(ALL.en);
    fireEvent.click(within(confirm).getByRole("button", { name: "Join" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/world/corrections", {
        a: R1,
        b: id(8),
        verdict: "same",
      }),
    );
  });

  it("takes back what was said, and says when a join does not hold", async () => {
    thing = aThing({
      corrections: [
        { refId: R1, other: card(4), verdict: "different" },
        { refId: R1, other: card(5), verdict: "same" },
      ],
    });
    await show();
    const [apart, joined] = within(await section("Corrected by hand")).getAllByRole("listitem");
    expect(apart).toHaveTextContent("Not the same: Record 4 (erp 4)");
    expect(apart).not.toHaveTextContent("still separate");
    expect(joined).toHaveTextContent("still separate");
    fireEvent.click(within(apart).getByRole("button", { name: "Take back" }));
    fireEvent.click(
      within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Take back" }),
    );
    await waitFor(() =>
      expect(remove).toHaveBeenCalledWith(`/world/corrections?a=${R1}&b=${id(4)}`),
    );
  });

  it("shows the one sentence, and no more of the thing, when it is gone afterwards", async () => {
    thing = aThing({ records: [record(1), record(2)] });
    await show();
    fireEvent.click((await screen.findAllByRole("button", { name: "Not the same" }))[0]);
    answers[`/world/things/${R1}`] = refused(404, { code: "nothing_to_see" });
    fireEvent.click(await screen.findByRole("button", { name: "Separate" }));
    expect(await screen.findByText(NOTHING.en)).toBeInTheDocument();
    expect(screen.queryByText("Solar21 GmbH")).not.toBeInTheDocument();
  });

  it.each([
    [409, "try_again", "The company overview is being updated right now. Try again shortly."],
    [422, "not_comparable", "These two cannot be compared with each other."],
    [404, "nothing_to_see", NOTHING.en],
  ])("says why it was refused (%i)", async (status, code, text) => {
    post.mockRejectedValue(refused(status, { code }));
    thing = aThing({ records: [record(1), record(2)] });
    await show();
    fireEvent.click((await screen.findAllByRole("button", { name: "Not the same" }))[0]);
    fireEvent.click(await screen.findByRole("button", { name: "Separate" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(text));
    expect(toast.success).not.toHaveBeenCalled();
  });
});

describe("who sees this", () => {
  const PATH = `/world/things/${R1}/readers`;

  it("is not offered to everybody", async () => {
    await show();
    await loaded();
    expect(screen.queryByRole("button", { name: "Who sees this?" })).not.toBeInTheDocument();
  });

  it.each(["world:manage", "department:manage"])("is read on a click with %s", async (right) => {
    permissions = ["world:view", right];
    answers[PATH] = {
      records: [
        {
          record: card(1),
          departments: [{ id: "d1", name: "Sales" }],
          agents: [
            { id: "a1", name: "Bot", departments: [{ id: "d1", name: "Sales" }], outside: true },
          ],
        },
      ],
      also: "own_logins",
    };
    await show();
    const button = await screen.findByRole("button", { name: "Who sees this?" });
    expect(asked(PATH)).toBe(0);
    fireEvent.click(button);
    expect(await screen.findByText("Sales")).toBeInTheDocument();
    expect(screen.getByText(/Bot/)).toHaveTextContent(
      "Bot may pass it on to: Sales, people outside",
    );
    expect(screen.getByText(/own login/)).toBeInTheDocument();
  });
});

describe("what is missing", () => {
  it("is said in one quiet line", async () => {
    thing = aThing({ silent: ["desk"], byOwnLogin: true });
    await show();
    await loaded();
    expect(screen.getByRole("status")).toHaveTextContent(
      "No answer from desk. Something may be missing here. This comes from your own login. There may be more than is shown.",
    );
  });

  it.each(["en", "de"] as const)("shows the one sentence for a hidden thing (%s)", async (lang) => {
    answers[`/world/things/${R1}`] = refused(404, { code: "nothing_to_see", silent: ["desk"] });
    await show(lang);
    expect(await screen.findByText(NOTHING[lang])).toBeInTheDocument();
    expect(screen.getByText(/desk/)).toBeInTheDocument();
    expect(asked(`/world/things/${R1}`)).toBe(1);
    // The system may answer the next time.
    delete answers[`/world/things/${R1}`];
    fireEvent.click(screen.getByRole("button", { name: /Try again|Erneut versuchen/ }));
    expect(await loaded()).toHaveTextContent("Solar21 GmbH");
  });

  it("shows the same for an address that is none", async () => {
    await show("en", "nonsense");
    expect(await screen.findByText(NOTHING.en)).toBeInTheDocument();
    expect(asked("/world/things/nonsense")).toBe(0);
  });

  it("can be tried again after a failure", async () => {
    answers[`/world/things/${R1}`] = refused(400, {});
    await show();
    const again = await screen.findByRole("button", { name: "Try again" });
    delete answers[`/world/things/${R1}`];
    fireEvent.click(again);
    expect(await loaded()).toHaveTextContent("Solar21 GmbH");
  });
});
