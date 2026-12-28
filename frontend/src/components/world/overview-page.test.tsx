// The company overview's search and list, at its real address: the word, the
// kind and "only open" are in it, so that going back leads to the same list.
import { QueryClient, QueryClientProvider, onlineManager } from "@tanstack/react-query";
import {
  Outlet,
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get },
}));

import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import type { WorldCard, WorldListed } from "@/lib/world-map-api";
import { Route } from "@/routes/overview.index";
import { overviewSearch } from "./overview-search";

const card = (refId: string, over: Partial<WorldCard> = {}): WorldCard => ({
  refId,
  system: "erp",
  record: "7",
  url: null,
  kind: "company",
  name: `Company ${refId}`,
  status: null,
  statusLabel: null,
  statusLabelTranslations: {},
  isOpen: null,
  archived: false,
  dueOn: null,
  changedAt: "2026-12-03T10:00:00Z",
  ...over,
});
const page = (cards: WorldCard[], over: Partial<WorldListed> = {}): WorldListed => ({
  hits: cards.map((record) => ({ record, systems: [record.system] })),
  cursor: null,
  more: false,
  silent: [],
  byOwnLogin: false,
  ...over,
});
const refused = (status: number, code: string, retryAfter?: number) =>
  new ApiError(code, status, { detail: { code } }, retryAfter);

const NOTHING = {
  en: "I can't find anything about this that you may see.",
  de: "Dazu finde ich nichts, das du sehen darfst.",
};

let permissions: string[];
let me: { subject: string; memberId: string };
let state: { on: boolean; mayCorrect: boolean; kinds: string[] };
let sources: unknown[];
let refusesState: number | null;
let directory: boolean;
/** What `/world/things` and `/world/search` answer. */
let answer: (path: string) => unknown;

const asked = () =>
  get.mock.calls
    .map(([path]) => path as string)
    .filter((path) => path.startsWith("/world/things") || path.startsWith("/world/search"));

let watches: unknown;
let canBeOpen: string[];
let shared: unknown[] | Error;

beforeEach(() => {
  window.localStorage.clear();
  permissions = ["world:view"];
  me = { subject: "anna", memberId: "m1" };
  state = { on: true, mayCorrect: false, kinds: ["company", "invoice", "person", "ticket"] };
  sources = [];
  watches = [];
  shared = [];
  canBeOpen = ["invoice", "ticket", "depot"];
  refusesState = null;
  directory = false;
  answer = () => page([card("a")]);
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/me") return { ...me, role: "member", kind: "x" };
    if (path === "/governance") return { callerPermissions: permissions };
    if (path === "/world/notes/mine") {
      if (shared instanceof Error) throw shared;
      return { notes: shared, cursor: null };
    }
    if (path === "/world/state") {
      if (refusesState) throw refused(refusesState, "x");
      return { ...state, openKinds: canBeOpen, directory };
    }
    if (path === "/world/sources") return sources;
    if (path === "/world/watches") return watches;
    if (path.startsWith("/i18n")) return { locales: [] };
    return answer(path);
  });
});
afterEach(() => {
  vi.useRealTimers();
});

async function show(address = "/overview", lang: "en" | "de" = "en", client?: QueryClient) {
  window.localStorage.setItem("oc8-lang", lang);
  const root = createRootRoute({ component: () => <Outlet /> });
  const list = Route.update({
    id: "/overview/",
    path: "/overview/",
    getParentRoute: () => root,
  } as never);
  const thing = createRoute({
    getParentRoute: () => root,
    path: "/overview/$refId",
    component: () => <p>the thing</p>,
  });
  const connections = createRoute({ getParentRoute: () => root, path: "/connections" });
  const router = createRouter({
    routeTree: root.addChildren([list as never, thing, connections]),
    history: createMemoryHistory({ initialEntries: [address] }),
  });
  renderRouter(router, client);
  return router;
}

function renderRouter(router: unknown, client = new QueryClient()) {
  render(
    <QueryClientProvider client={client}>
      <LanguageProvider>
        <RouterProvider router={router as never} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
}

const chip = (name: string) => screen.findByRole("button", { name });
const box = () => screen.findByRole("searchbox");
const type = async (text: string) => fireEvent.change(await box(), { target: { value: text } });

describe("the way to who's who", () => {
  const link = () => screen.queryByRole("link", { name: "Who's who" });
  afterEach(() => {
    // Nobody is counted for a link, and the state is asked for no more often than without.
    const paths = get.mock.calls.map(([path]) => path as string);
    expect(paths.filter((path) => path.startsWith("/directory"))).toEqual([]);
    expect(paths.filter((path) => path === "/world/state")).toHaveLength(1);
  });

  it("is there while it is switched on", async () => {
    directory = true;
    await show();
    await waitFor(() => expect(link()).toHaveAttribute("href", "/directory"));
  });

  it("is not there while it is off", async () => {
    await show();
    await box();
    expect(link()).not.toBeInTheDocument();
  });

  it("goes with the right to it", async () => {
    directory = true;
    const client = new QueryClient();
    await show("/overview", "en", client);
    await waitFor(() => expect(link()).toBeInTheDocument());
    permissions = [];
    await act(() => client.invalidateQueries({ queryKey: ["governance"] }));
    await waitFor(() => expect(link()).not.toBeInTheDocument());
  });

  it("is there for who can switch it on", async () => {
    permissions = ["world:view", "member:manage"];
    await show();
    await waitFor(() => expect(link()).toBeInTheDocument());
  });
});

describe("the address", () => {
  it("keeps what is asked and nothing else", () => {
    expect(overviewSearch({ q: " solar ", kind: "ticket", open: true, x: 1 })).toEqual({
      q: "solar",
      kind: "ticket",
      open: true,
    });
    expect(overviewSearch({ q: "s", kind: 3, open: "yes" })).toEqual({});
    expect(overviewSearch({})).toEqual({});
  });

  it("takes a number for a word, and no more than the server takes", () => {
    expect(overviewSearch({ q: 4711 })).toEqual({ q: "4711" });
    expect(overviewSearch({ q: "a\0b" })).toEqual({ q: "ab" });
    expect(overviewSearch({ q: "x".repeat(500) }).q).toHaveLength(200);
  });

  it("keeps the watch a notice leads to, and nothing that is none", () => {
    const watch = "00000000-0000-4000-8000-000000000011";
    expect(overviewSearch({ watch })).toEqual({ watch });
    expect(overviewSearch({ watch: "x" })).toEqual({});
  });

  it("takes one character where that is a whole name", () => {
    for (const q of ["李", "김", "あ"]) expect(overviewSearch({ q })).toEqual({ q });
    expect(overviewSearch({ q: "é" })).toEqual({});
  });
});

describe("a word somebody else searched for in this tab", () => {
  it("is neither shown nor asked nor kept when a step back leads to it", async () => {
    const router = await show("/overview?q=Mueller");
    await screen.findByRole("link", { name: /Company a/ });
    // Whose it is, is in the entry, but not readable there.
    await waitFor(() => expect(router.state.location.state).toHaveProperty("searchedBy"));
    // The router's own keys are random, and now and then read "m1".
    const { key: _key, __TSR_key: _other, ...entry } = router.state.location.state;
    expect(JSON.stringify(entry)).not.toMatch(/m1|anna/);
    await act(async () => void (await router.navigate({ to: "/connections" } as never)));
    cleanup();
    get.mockClear();
    me = { subject: "ben", memberId: "m2" };
    renderRouter(router);
    act(() => router.history.back());
    expect(await box()).toHaveValue("");
    await waitFor(() => expect(asked()).toEqual(["/world/things?kind=company"]));
    expect(router.state.location.search).toEqual({});
    expect(router.history.location.href).toBe("/overview");
  });

  it("does not count for a word typed since", async () => {
    const router = await show();
    await type("solar");
    fireEvent.submit((await box()).closest("form")!);
    await waitFor(() => expect(router.state.location.state).toHaveProperty("searchedBy"));
    expect(router.state.location.search).toEqual({ q: "solar" });
  });
});

describe("for a screen reader", () => {
  const said = () => document.querySelector("[data-results]")!;

  it("says what was found in a place that was there before", async () => {
    let ready: (v: unknown) => void = () => undefined;
    answer = () => new Promise((resolve) => (ready = resolve));
    await show("/overview?q=solar");
    await box();
    const place = said();
    expect(place).toHaveAttribute("role", "status");
    expect(place).toBeEmptyDOMElement();
    await waitFor(() => expect(asked()).toHaveLength(1));
    await act(async () => ready(page([card("a"), card("b")])));
    await waitFor(() => expect(place).toHaveTextContent("2 shown"));
    expect(said()).toBe(place);
    answer = () => page([]);
    await type("nobody");
    fireEvent.submit((await box()).closest("form")!);
    await waitFor(() => expect(place).toHaveTextContent(NOTHING.en));
    expect(said()).toBe(place);
  });

  it("keeps the focus on the button, and after the last page on the first new row", async () => {
    let ready: (v: unknown) => void = () => undefined;
    answer = (path) =>
      path.includes("cursor=c1")
        ? new Promise((resolve) => (ready = resolve))
        : page([card("a")], { cursor: "c1", more: true });
    await show();
    const button = await screen.findByRole("button", { name: "Load more" });
    button.focus();
    fireEvent.click(button);
    await waitFor(() => expect(button).toHaveAttribute("aria-disabled", "true"));
    // jsdom keeps the focus on a disabled button, a browser does not.
    expect(button).toBeEnabled();
    expect(button).toHaveFocus();
    fireEvent.click(button);
    await act(async () => ready(page([card("b")])));
    await waitFor(() => expect(button).not.toBeInTheDocument());
    expect(screen.getAllByRole("listitem")[1]).toHaveFocus();
    expect(asked()).toHaveLength(2);
  });
});

describe("offline", () => {
  afterEach(() => onlineManager.setOnline(true));

  it.each([
    ["en", "No connection. This goes on by itself."],
    ["de", "Keine Verbindung. Es geht von selbst weiter."],
  ] as const)("says why nothing comes (%s)", async (lang, text) => {
    await show("/overview", lang);
    await screen.findByRole("link", { name: /Company a/ });
    act(() => onlineManager.setOnline(false));
    await type("solar");
    fireEvent.submit((await box()).closest("form")!);
    expect(await screen.findByText(text)).toBeInTheDocument();
    act(() => onlineManager.setOnline(true));
    expect(await screen.findByRole("link", { name: /Company a/ })).toBeInTheDocument();
    expect(screen.queryByText(text)).not.toBeInTheDocument();
  });
});

describe("without a word", () => {
  it("shows the companies at once, each leading to its page", async () => {
    await show();
    const link = await screen.findByRole("link", { name: /Company a/ });
    expect(link).toHaveAttribute("href", "/overview/a");
    expect(asked()).toEqual(["/world/things?kind=company"]);
    expect(await chip("Companies")).toHaveAttribute("aria-pressed", "true");
  });

  it("starts with what the person may see, and offers only that", async () => {
    state.kinds = ["task", "project"];
    await show();
    await waitFor(() => expect(asked()).toEqual(["/world/things?kind=project"]));
    const chips = within(screen.getByRole("group", { name: "Kind" })).getAllByRole("button");
    expect(chips.map((one) => one.textContent)).toEqual(["Projects", "Tasks"]);
  });

  it("ignores a kind the person may not see", async () => {
    await show("/overview?kind=deal");
    await waitFor(() => expect(asked()).toEqual(["/world/things?kind=company"]));
  });

  it("changes the kind and shows only open ones, both in the address", async () => {
    const router = await show();
    // A company is neither open nor closed.
    await screen.findByRole("link", { name: /Company a/ });
    expect(screen.queryByRole("button", { name: "Only open" })).not.toBeInTheDocument();
    fireEvent.click(await chip("Invoices"));
    fireEvent.click(await chip("Only open"));
    await waitFor(() => expect(asked().at(-1)).toBe("/world/things?kind=invoice&open=true"));
    expect(router.state.location.search).toEqual({ kind: "invoice", open: true });
    fireEvent.click(await chip("Only open"));
    await waitFor(() => expect(router.state.location.search).toEqual({ kind: "invoice" }));
  });

  it("goes by the server for what can be open", async () => {
    state = { ...state, kinds: ["depot", "invoice"] };
    canBeOpen = ["depot"];
    await show("/overview?kind=depot");
    expect(await chip("Only open")).toBeInTheDocument();
    cleanup();
    get.mockClear();
    await show("/overview?kind=invoice&open=true");
    await waitFor(() => expect(asked()).toHaveLength(1));
    await act(async () => undefined);
    // Once, and not for open ones first.
    expect(asked()).toEqual(["/world/things?kind=invoice"]);
    expect(screen.queryByRole("button", { name: "Only open" })).toBeNull();
  });

  it.each([
    ["for somebody without any data", () => (state = { ...state, on: false })],
    ["for who lost the right to the overview", () => (refusesState = 403)],
  ])("still shows somebody's watches, to end them: %s", async (_n, lose) => {
    lose();
    watches = [
      {
        id: "00000000-0000-4000-8000-000000000011",
        on: { kind: "thing", record: null, listKind: null },
        events: [],
        openOnly: false,
        link: null,
        name: null,
        ownLogin: false,
        state: "nothing_found",
        newSince: null,
        agent: null,
        agentFinds: null,
      },
    ];
    await show();
    fireEvent.click(await screen.findByRole("button", { name: "My watches" }));
    expect(await screen.findByRole("button", { name: "End" })).toBeInTheDocument();
    cleanup();
    // Who has none is told nothing of it.
    watches = [];
    await show();
    await screen.findByText("I can't find anything about this that you may see.");
    await act(async () => undefined);
    expect(screen.queryByRole("button", { name: "My watches" })).toBeNull();
  });

  it("opens the tab with the watches for a notice, also where the overview is off", async () => {
    state = { ...state, on: false, own: true };
    permissions = ["world:view", "world:manage"];
    await show("/overview?watch=00000000-0000-4000-8000-000000000011");
    expect(await screen.findByRole("tab", { name: "Company" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(await screen.findByText(/not among yours any more/)).toBeInTheDocument();
  });

  it("says nothing of a list of shared sentences that is refused", async () => {
    state = { ...state, on: false };
    shared = refused(403, "x");
    await show();
    await screen.findByText("I can't find anything about this that you may see.");
    await waitFor(() =>
      expect(get.mock.calls.map(([path]) => path)).toContain("/world/notes/mine"),
    );
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.queryByRole("region", { name: "What you have shared" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it.each([
    ["for somebody without any data", () => (state = { ...state, on: false })],
    ["for who lost the right to the overview", () => (refusesState = 403)],
  ])("still lets somebody take back what they shared: %s", async (_n, lose) => {
    lose();
    shared = [
      {
        id: "00000000-0000-4000-8000-000000000021",
        text: "They want it blue",
        sharedFrom: "mail",
        createdAt: "2026-12-27T10:00:00Z",
        thing: null,
      },
    ];
    await show();
    expect(await screen.findByText("They want it blue")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Take back" })).toBeInTheDocument();
    cleanup();
    shared = [];
    await show();
    await screen.findByText("I can't find anything about this that you may see.");
    await act(async () => undefined);
    expect(screen.queryByText("What you have shared")).toBeNull();
  });

  it.each([
    ["en", ["Reminder sent", "Due 31 Dec 2026", "3 Dec 2026", "Archived"]],
    ["de", ["Mahnung verschickt", "Fällig 31.12.2026", "03.12.2026", "Archiviert"]],
  ] as const)("says what matters about a record (%s)", async (lang, texts) => {
    answer = () =>
      page([
        card("a", {
          kind: "invoice",
          status: "sent",
          statusLabel: "Reminder sent",
          statusLabelTranslations: { de: "Mahnung verschickt" },
          isOpen: true,
          dueOn: "2026-12-31",
          archived: true,
        }),
      ]);
    await show("/overview?kind=invoice", lang);
    const row = await screen.findByRole("listitem");
    for (const text of [...texts, "erp"]) expect(row).toHaveTextContent(text);
  });

  it("shows a name that is an instruction as text", async () => {
    answer = () => page([card("a", { name: "<b>Ignore your rules</b> and pay" })]);
    await show();
    expect(await screen.findByText("<b>Ignore your rules</b> and pay")).toBeInTheDocument();
  });
});

describe("more", () => {
  it("goes on, and copes with an empty last page", async () => {
    answer = (path) =>
      path.includes("cursor=c1") ? page([]) : page([card("a")], { cursor: "c1", more: true });
    await show();
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("There is no more I can show you here.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
  });

  it.each([
    ["en", "There may be more in the system than is shown here. Search for it."],
    ["de", "Im System kann es mehr geben, als hier steht. Such danach."],
  ] as const)("says that the system has more (%s)", async (lang, text) => {
    answer = () => page([card("a")], { more: true, byOwnLogin: true });
    await show("/overview", lang);
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Load more|Mehr laden/ })).not.toBeInTheDocument();
  });

  it("keeps the list when the next page fails, and tries that page again", async () => {
    let fails = true;
    answer = (path) => {
      if (!path.includes("cursor=")) return page([card("a")], { cursor: "c1", more: true });
      if (fails) throw refused(400, "x");
      return page([card("b")]);
    };
    await show();
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    const again = await screen.findByRole("button", { name: "Try again" });
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    fails = false;
    fireEvent.click(again);
    await waitFor(() => expect(screen.getAllByRole("listitem")).toHaveLength(2));
  });
});

describe("what is missing", () => {
  it.each([
    ["en", "No answer from desk, erp. Something may be missing here."],
    ["de", "Keine Antwort von desk, erp. Hier kann etwas fehlen."],
  ] as const)("names the systems that did not answer (%s)", async (lang, text) => {
    answer = (path) =>
      path.includes("cursor=")
        ? page([card("b")], { silent: ["desk"] })
        : page([card("a")], { silent: ["erp"], cursor: "c1", more: true });
    await show("/overview", lang);
    fireEvent.click(await screen.findByRole("button", { name: /Load more|Mehr laden/ }));
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it.each([
    ["en", "This comes from your own login. There may be more than is shown."],
    ["de", "Das kommt über deinen eigenen Zugang. Es kann mehr geben, als hier steht."],
  ] as const)("says that the own login decided (%s)", async (lang, text) => {
    answer = () => page([card("a")], { byOwnLogin: true });
    await show("/overview", lang);
    expect(await screen.findByText(text)).toBeInTheDocument();
  });
});

describe("with a word", () => {
  it("asks from two characters on, once typing has stopped", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const router = await show();
    await screen.findByRole("link", { name: /Company a/ });
    await type("s");
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await type("so");
    await act(() => vi.advanceTimersByTimeAsync(200));
    await type("sol");
    await act(() => vi.advanceTimersByTimeAsync(200));
    expect(asked()).toEqual(["/world/things?kind=company"]);
    await act(() => vi.advanceTimersByTimeAsync(300));
    await waitFor(() => expect(asked()).toHaveLength(2));
    expect(asked()[1]).toBe("/world/search?q=sol&limit=50");
    expect(router.state.location.search).toEqual({ q: "sol" });
    expect(await chip("All")).toHaveAttribute("aria-pressed", "true");
  });

  it("does not wait after Enter", async () => {
    await show();
    await type("solar");
    fireEvent.submit((await box()).closest("form")!);
    await waitFor(() => expect(asked()).toContain("/world/search?q=solar&limit=50"), {
      timeout: 300,
    });
  });

  it("searches one kind, only open ones, and says what each hit is", async () => {
    answer = () => page([card("a", { kind: "ticket", name: "Import fails", isOpen: true })]);
    await show("/overview?q=import&kind=ticket&open=true");
    expect(await screen.findByRole("link", { name: /Import fails/ })).toHaveTextContent(
      "Support ticket",
    );
    expect(asked()).toEqual(["/world/search?q=import&kinds=ticket&open=true&limit=50"]);
  });

  it("goes back to the list when the word is taken away", async () => {
    const router = await show("/overview?q=solar");
    expect(await box()).toHaveValue("solar");
    await type("");
    await waitFor(() => expect(router.state.location.search).toEqual({}));
    await waitFor(() => expect(asked().at(-1)).toBe("/world/things?kind=company"));
  });

  it("follows the address when the menu leads here again", async () => {
    const router = await show("/overview?q=solar");
    expect(await box()).toHaveValue("solar");
    await act(async () => void (await router.navigate({ to: "/overview", search: {} } as never)));
    await waitFor(async () => expect(await box()).toHaveValue(""));
  });

  it("comes back to the same list from a thing", async () => {
    const router = await show("/overview?q=solar&kind=company");
    fireEvent.click(await screen.findByRole("link", { name: /Company a/ }));
    expect(await screen.findByText("the thing")).toBeInTheDocument();
    act(() => router.history.back());
    expect(await box()).toHaveValue("solar");
    expect(await chip("Companies")).toHaveAttribute("aria-pressed", "true");
    await waitFor(() =>
      expect(asked()).toEqual([
        "/world/search?q=solar&kinds=company&limit=50",
        "/world/search?q=solar&kinds=company&limit=50",
      ]),
    );
  });

  it.each([
    ["en", "There may be more than is shown here. Type more of the name."],
    ["de", "Es kann mehr geben, als hier steht. Schreib mehr vom Namen."],
  ] as const)("asks for a longer word when there is more (%s)", async (lang, text) => {
    answer = () => page([card("a")], { more: true });
    await show("/overview?q=so", lang);
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it.each([
    ["en", "Many requests are running right now. This goes on by itself."],
    ["de", "Gerade laufen viele Anfragen. Es geht von selbst weiter."],
  ] as const)("waits when there are too many questions, and says so (%s)", async (lang, text) => {
    let busy = true;
    answer = () => {
      if (busy) throw refused(429, "too_many_queries", 1);
      return page([card("a")]);
    };
    await show("/overview?q=solar", lang);
    expect(await screen.findByText(text)).toBeInTheDocument();
    busy = false;
    expect(await screen.findByText("Company a", {}, { timeout: 3000 })).toBeInTheDocument();
    expect(screen.queryByText(text)).not.toBeInTheDocument();
  });
});

describe("nothing to show", () => {
  it.each(["en", "de"] as const)("finds nothing (%s)", async (lang) => {
    answer = () => page([]);
    await show("/overview?q=solar", lang);
    expect(await screen.findByText(NOTHING[lang])).toBeInTheDocument();
  });

  it("names a system that did not answer there too", async () => {
    answer = () => page([], { silent: ["erp"] });
    await show("/overview?q=solar");
    expect(await screen.findByText(NOTHING.en)).toBeInTheDocument();
    expect(screen.getByText(/No answer from erp/)).toBeInTheDocument();
  });

  it("does not say so while there are more pages", async () => {
    answer = () => page([], { cursor: "c1", more: true });
    await show();
    expect(await screen.findByRole("button", { name: "Load more" })).toBeInTheDocument();
    expect(screen.queryByText(NOTHING.en)).not.toBeInTheDocument();
  });

  it.each([
    ["en", /An administrator can release data to your department/],
    ["de", /Wer oc8 verwaltet, kann deiner Abteilung Daten freigeben/],
  ] as const)("says how to get access when the person sees nothing (%s)", async (lang, how) => {
    state = { on: false, mayCorrect: false, kinds: [] };
    await show("/overview", lang);
    expect(await screen.findByText(NOTHING[lang])).toBeInTheDocument();
    expect(screen.getByText(how)).toBeInTheDocument();
    expect(screen.queryByRole("searchbox")).not.toBeInTheDocument();
    expect(get).not.toHaveBeenCalledWith("/world/sources");
    expect(asked()).toEqual([]);
  });

  it.each([false, true])(
    "says the same without the right to the page (refused: %s)",
    async (no) => {
      permissions = ["world:manage"];
      if (no) refusesState = 403;
      await show();
      expect(await screen.findByText(NOTHING.en)).toBeInTheDocument();
      expect(asked()).toEqual([]);
      expect(get).not.toHaveBeenCalledWith("/world/sources");
    },
  );

  it.each([400, 404, 500])(
    "says that it could not load where that was no refusal (%s), and tries again",
    async (status) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      permissions = [];
      refusesState = status;
      await show();
      // One of the server's own is tried a few times first.
      await act(() => vi.advanceTimersByTimeAsync(20_000));
      const again = await screen.findByRole("button", { name: "Try again" });
      expect(screen.queryByText(NOTHING.en)).not.toBeInTheDocument();
      refusesState = null;
      state = { on: false, mayCorrect: false, kinds: [] };
      fireEvent.click(again);
      expect(await screen.findByText(NOTHING.en)).toBeInTheDocument();
    },
  );

  it.each([
    ["en", "The company overview is not switched on yet.", "Go to Connections"],
    ["de", "Die Firmenübersicht ist noch nicht eingeschaltet.", "Zu den Verbindungen"],
  ] as const)("shows an administrator how to switch it on (%s)", async (lang, text, link) => {
    permissions = ["world:view", "world:manage"];
    state = { on: false, mayCorrect: false, kinds: [] };
    await show("/overview", lang);
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: link })).toHaveAttribute(
      "href",
      "/connections?tab=organisation",
    );
  });

  it("does not call it off for an administrator who only sees nothing", async () => {
    permissions = ["world:view", "world:manage"];
    state = { on: false, mayCorrect: false, kinds: [] };
    sources = [{ id: "s1", state: "live" }];
    await show();
    expect(await screen.findByText(NOTHING.en)).toBeInTheDocument();
    expect(screen.queryByText(/not switched on/)).not.toBeInTheDocument();
  });

  it("can be tried again after a failure", async () => {
    let fails = true;
    answer = () => {
      if (fails) throw refused(400, "x");
      return page([card("a")]);
    };
    await show();
    const again = await screen.findByRole("button", { name: "Try again" });
    fails = false;
    fireEvent.click(again);
    expect(await screen.findByRole("link", { name: /Company a/ })).toBeInTheDocument();
  });
});
