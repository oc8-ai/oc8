// "Tell me when ...": making a watch at an entry and on a list, and "My watches".
import { QueryClient, QueryClientProvider, onlineManager } from "@tanstack/react-query";
import {
  Outlet,
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { get, post, patch, remove, toast } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  remove: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}));
vi.mock("sonner", () => ({ toast }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, post, patch, delete: remove },
}));

import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import { useReadWatchesAnew, type WorldWatch } from "@/lib/world-watch-api";
import { Route as ThingRoute } from "@/routes/overview.$refId";
import { Route as ListRoute } from "@/routes/overview.index";

const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const [R1, W1, W2] = [id(1), id(11), id(12)];
const NOTHING = {
  en: "I can't find anything about this that you may see.",
  de: "Dazu finde ich nichts, das du sehen darfst.",
};
const card = (over: object = {}) => ({
  refId: R1,
  system: "erp",
  record: "1",
  url: null,
  kind: "ticket",
  name: "Import fails",
  status: null,
  statusLabel: null,
  statusLabelTranslations: {},
  isOpen: true,
  archived: false,
  dueOn: null,
  changedAt: "2026-12-03T10:00:00Z",
  ...over,
});
const aThing = (kind: string) => ({
  refId: R1,
  kind,
  name: "Import fails",
  roles: [],
  records: [{ ...card({ kind }), facts: [], createdAt: null }],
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
});
const STATUS = { kind: "ticket", what: "status_changed" };
const watch = (over: Partial<WorldWatch> = {}): WorldWatch => ({
  id: W1,
  on: { kind: "thing", record: card(), listKind: null },
  events: [STATUS],
  openOnly: false,
  link: null,
  name: null,
  ownLogin: false,
  state: "on",
  newSince: null,
  agent: null,
  agentFinds: null,
  ownLoginRefused: false,
  agentRests: null,
  ...over,
});
const line = (over: object = {}) => ({
  record: card(),
  what: "status_changed",
  at: "2026-12-27T10:00:00Z",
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
  new: "Solved",
  newLabel: null,
  newLabelTranslations: {},
  ...over,
});
const page = (lines: object[], over: object = {}) => ({
  lines,
  cursor: null,
  silent: [],
  byOwnLogin: false,
  ...over,
});
const refused = (status: number, detail: unknown) => new ApiError("raw code", status, { detail });

let client: QueryClient;
let kind: string;
let choices: unknown;
let permissions: string[];
let watches: unknown;
let news: unknown;
const agent = (id: string, name: string, byWatch = true) => ({
  id,
  name,
  roleTitle: "Support",
  status: "active",
  departmentName: "IT",
  byWatch,
});
let agents: unknown;
let kinds: string[];
let openKinds: string[];

const orThrow = (answer: unknown) => {
  if (answer instanceof Error) throw answer;
  return answer;
};
beforeEach(() => {
  window.localStorage.clear();
  kind = "ticket";
  // As the systems declare them: more than this page has words for is possible.
  choices = {
    events: [
      { kind: "deal", what: ["created"] },
      { kind: "ticket", what: ["status_changed"] },
    ],
    links: [
      { kind: "company", hasOpen: false },
      { kind: "deal", hasOpen: true },
    ],
  };
  permissions = ["world:view", "run:start"];
  kinds = ["company", "deal", "invoice", "ticket"];
  openKinds = ["deal", "invoice", "ticket"];
  watches = [];
  news = page([line()]);
  agents = [agent("a1", "Mia"), agent("a2", "Tom", false)];
  for (const one of [toast.success, toast.error, patch, remove]) one.mockReset();
  post.mockReset().mockResolvedValue(watch());
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/me") return { subject: "anna", memberId: "m1", displayName: "Anna" };
    if (path === "/governance") return { callerPermissions: permissions, seats: [] };
    if (path === "/world/state") {
      return {
        on: true,
        own: false,
        mayCorrect: false,
        kinds,
        openKinds,
        directory: false,
      };
    }
    if (path === "/world/watches") return orThrow(watches);
    if (path.startsWith("/world/watches/choices?")) return orThrow(choices);
    if (/^\/world\/watches\/[^/]+\/news/.test(path)) {
      return orThrow(typeof news === "function" ? news(path) : news);
    }
    if (path.startsWith("/notifications?")) {
      return {
        items: [
          { id: "note-1", kind: "world.watch", subjectId: W1 },
          { id: "note-2", kind: "world.watch", subjectId: W2 },
        ],
        totalCount: 2,
        nextCursor: null,
      };
    }
    if (path === "/agents/startable") return orThrow(agents);
    if (path.startsWith("/i18n")) return { locales: [] };
    if (path.endsWith("/queries")) return { queries: [], silent: [], byOwnLogin: false };
    if (path.startsWith("/world/things/")) return aThing(kind);
    if (path.startsWith("/world/things?") || path.startsWith("/world/search?")) {
      return {
        hits: [{ record: card(), systems: ["erp"] }],
        cursor: null,
        more: false,
        silent: [],
        byOwnLogin: false,
      };
    }
    throw new Error(path);
  });
});
afterEach(() => onlineManager.setOnline(true));

async function show(address: string, lang: "en" | "de" = "en") {
  window.localStorage.setItem("oc8-lang", lang);
  const root = createRootRoute({ component: () => <Outlet /> });
  const list = ListRoute.update({
    id: "/overview/",
    path: "/overview/",
    getParentRoute: () => root,
  } as never);
  const thing = ThingRoute.update({
    id: "/overview/$refId",
    path: "/overview/$refId",
    getParentRoute: () => root,
  } as never);
  const others = ["/agents", "/agents/$id", "/connections"].map((path) =>
    createRoute({ getParentRoute: () => root, path }),
  );
  const router = createRouter({
    routeTree: root.addChildren([list as never, thing as never, ...others]),
    history: createMemoryHistory({ initialEntries: [address] }),
  });
  client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <LanguageProvider>
        <RouterProvider router={router as never} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  return router;
}
const THING = `/overview/${R1}`;
const TICKETS = "/overview?kind=ticket";
const NEW_TICKET = "a new support ticket is added";
const openIt = async (name = "Watch") => {
  fireEvent.click(await screen.findByRole("button", { name }));
  const dialog = await screen.findByRole("dialog");
  await waitFor(() =>
    expect(within(dialog).queryByText(/^(Loading|Wird geladen)/)).not.toBeInTheDocument(),
  );
  return dialog;
};
const tick = (name: string | RegExp) => fireEvent.click(screen.getByRole("checkbox", { name }));
const save = () => screen.getByRole("button", { name: "Start watching" });
const made = () => post.mock.calls.filter(([path]) => path === "/world/watches");
const offered = () =>
  within(screen.getByRole("group", { name: /^(When|Wenn) …$/ }))
    .getAllByRole("checkbox")
    .map((one) => (one as HTMLInputElement).labels?.[0].textContent);

describe("a new watch", () => {
  it.each([
    [
      "en",
      "Watch",
      [
        "Tell me when …",
        "Import fails",
        "the status changes",
        "about ten minutes",
        "gone or you may no longer see it",
        NOTHING.en,
      ],
      /Also use my own login while I am away/,
    ],
    [
      "de",
      "Beobachten",
      [
        "Sag mir Bescheid, wenn …",
        "Import fails",
        "sich der Status ändert",
        "etwa zehn Minuten",
        "nicht mehr gibt oder du ihn nicht mehr sehen darfst",
        NOTHING.de,
      ],
      /Auch meinen eigenen Zugang nutzen, während ich weg bin/,
    ],
  ] as const)("says in plain words what it does (%s)", async (lang, button, texts, own) => {
    await show(THING, lang);
    const dialog = await openIt(button);
    for (const text of texts) expect(dialog).toHaveTextContent(text);
    expect(within(dialog).getAllByRole("checkbox", { name: own })).toHaveLength(1);
    for (const one of within(dialog).getAllByRole("checkbox")) expect(one).not.toBeChecked();
    expect(dialog).not.toHaveTextContent(/trigger|event|cursor|status_changed/i);
  });

  it.each([
    [
      "en",
      "Watch",
      /own login/,
      "about ten minutes",
      "News that only your own login shows can take longer, up to a few hours in a large company.",
    ],
    [
      "de",
      "Beobachten",
      /eigenen Zugang/,
      "etwa zehn Minuten",
      "Was nur dein eigener Zugang zeigt, kann länger dauern, in einer großen Firma bis zu ein paar Stunden.",
    ],
  ] as const)("promises ten minutes only without the own login (%s)", async (...one) => {
    const [lang, button, own, soon, later] = one;
    await show(THING, lang);
    const dialog = await openIt(button);
    expect(dialog).toHaveTextContent(soon);
    expect(within(dialog).getByRole("checkbox", { name: own })).toHaveAccessibleDescription(
      expect.stringContaining(later),
    );
    tick(own);
    expect(dialog).not.toHaveTextContent(soon);
    expect(dialog).toHaveTextContent(later);
  });

  it("is made at the entry, once, and leads to my watches", async () => {
    let done: (made: unknown) => void = () => undefined;
    post.mockReturnValue(new Promise((resolve) => (done = resolve)));
    await show(THING);
    await openIt();
    tick("the status changes");
    const button = save();
    fireEvent.click(button);
    fireEvent.click(button);
    fireEvent.submit(button.closest("form")!);
    await waitFor(() => expect(button).toHaveAttribute("aria-disabled", "true"));
    expect(made()).toEqual([
      ["/world/watches", { refId: R1, events: [STATUS], link: null, ownLogin: false }],
    ]);
    await act(async () => done(watch()));
    const link = await screen.findByRole("link", { name: "To my watches" });
    expect(link).toHaveAttribute("href", `/overview?watch=${W1}`);
    await waitFor(() => expect(link).toHaveFocus());
    expect(made()).toHaveLength(1);
  });

  it("says that something linked is meant, also of a single kind", async () => {
    kind = "company";
    choices = { events: [{ kind: "ticket", what: ["created"] }], links: [] };
    await show(THING);
    const dialog = await openIt();
    const group = { name: "Linked to this entry: Support tickets" };
    expect(within(dialog).getByRole("group", group)).toBeInTheDocument();
  });

  it("says that one of its kind linked to it counts too, where that is possible", async () => {
    choices = {
      events: [{ kind: "ticket", what: ["done"] }],
      links: [{ kind: "ticket", hasOpen: true }],
    };
    await show(THING);
    const dialog = await openIt();
    const group = { name: "At this entry, or at one of its kind linked to it" };
    expect(within(dialog).getByRole("group", group)).toBeInTheDocument();
  });

  it.each([
    [
      "en",
      "Watch",
      ["a credit note is paid", "a new address is added", "Credit notes", "Addresses"],
    ],
    [
      "de",
      "Beobachten",
      ["eine Gutschrift bezahlt wird", "eine neue Adresse dazukommt", "Gutschriften", "Adressen"],
    ],
  ] as const)(
    "has words for all kinds of the shipped systems (%s)",
    async (lang, button, texts) => {
      kind = "company";
      choices = {
        events: [
          { kind: "credit_note", what: ["created", "confirmed", "paid", "cancelled"] },
          { kind: "address", what: ["created"] },
        ],
        links: [{ kind: "credit_note", hasOpen: true }],
      };
      await show(THING, lang);
      const dialog = await openIt(button);
      for (const text of texts) expect(dialog).toHaveTextContent(text);
      if (lang === "de") expect(dialog).not.toHaveTextContent(/credit note|address/i);
    },
  );

  it("asks the server what there is to choose, and only when it is opened", async () => {
    const asked = () => get.mock.calls.map(([path]) => path).filter((path) => /choices/.test(path));
    await show(THING);
    await screen.findByRole("button", { name: "Watch" });
    expect(asked()).toEqual([]);
    await openIt();
    await waitFor(() => expect(asked()).toEqual([`/world/watches/choices?refId=${R1}`]));
  });

  it("at a customer is on what is linked to it, by kind and in words that say where", async () => {
    kind = "company";
    choices = {
      events: [
        { kind: "invoice", what: ["created", "paid"] },
        { kind: "ticket", what: ["created"] },
      ],
      links: [],
    };
    await show(THING);
    const dialog = await openIt();
    await screen.findByRole("checkbox", { name: "an invoice is paid" });
    expect(within(dialog).queryByRole("group", { name: "At this entry" })).toBeNull();
    for (const name of ["Invoices", "Support tickets"]) {
      const group = { name: `Linked to this entry: ${name}` };
      expect(within(dialog).getByRole("group", group)).toBeInTheDocument();
    }
    expect(dialog).toHaveTextContent("Not everything here can happen at every entry.");
    // Nothing can be linked, so there is nothing to ask.
    expect(within(dialog).queryByRole("combobox")).toBeNull();
    tick(NEW_TICKET);
    tick("an invoice is paid");
    fireEvent.click(save());
    await waitFor(() =>
      expect(made()[0]?.[1]).toMatchObject({
        refId: R1,
        events: [
          { kind: "ticket", what: "created" },
          { kind: "invoice", what: "paid" },
        ],
      }),
    );
  });

  it.each([
    [
      "en",
      "Watch",
      ["it is closed", "something about it changes", "something new is added: Delivery van"],
      ["something is won: Delivery van", "something changes: Delivery van"],
      "Delivery van",
    ],
    [
      "de",
      "Beobachten",
      ["das geschlossen wird", "sich daran etwas ändert", "etwas Neues dazukommt: Delivery van"],
      ["etwas gewonnen wird: Delivery van", "sich etwas ändert: Delivery van"],
      "Delivery van",
    ],
  ])(
    "has words for kinds and events it does not know (%s)",
    async (lang, button, first, more, name) => {
      choices = {
        events: [
          { kind: "delivery_van", what: ["created", "won", "washed"] },
          { kind: "ticket", what: ["closed", "washed"] },
        ],
        links: [
          { kind: "delivery_van", hasOpen: true },
          { kind: "depot", hasOpen: false },
        ],
      };
      await show(THING, lang as "en" | "de");
      const dialog = await openIt(button);
      await screen.findByRole("checkbox", { name: first[0] });
      expect(offered()).toEqual(expect.arrayContaining([...first, ...more]));
      expect(
        within(dialog).getByRole("group", {
          name:
            lang === "en"
              ? `Linked to this entry: ${name}`
              : `Verknüpft mit diesem Eintrag: ${name}`,
        }),
      ).toBeInTheDocument();
      // Two of these can be told apart.
      for (const one of [name, "Depot"]) {
        expect(within(dialog).getByRole("option", { name: one })).toBeInTheDocument();
      }
      expect(dialog).not.toHaveTextContent(/delivery_van|washed/);
    },
  );

  it.each([
    ["an entry", THING, "Watch"],
    ["a list", TICKETS, "Watch this list"],
  ])("says so where there is nothing to choose: %s", async (_n, at, button) => {
    choices = { events: [], links: [{ kind: "deal", hasOpen: true }] };
    await show(at);
    const dialog = await openIt(button);
    await waitFor(() => expect(dialog).toHaveTextContent("There is nothing to watch here."));
    expect(within(dialog).queryByRole("button", { name: "Start watching" })).toBeNull();
    expect(within(dialog).queryByRole("checkbox")).toBeNull();
  });

  it("does not take a question that failed for nothing to choose", async () => {
    choices = refused(422, "x");
    await show(THING);
    const dialog = await openIt();
    const again = await within(dialog).findByRole("button", { name: "Try again" });
    expect(dialog).not.toHaveTextContent("nothing to watch");
    choices = { events: [{ kind: "ticket", what: ["closed"] }], links: [] };
    fireEvent.click(again);
    expect(await screen.findByRole("checkbox", { name: "it is closed" })).toBeInTheDocument();
  });

  it("says of an entry that is hidden or gone meanwhile what it always says", async () => {
    choices = refused(404, { code: "nothing_to_see" });
    await show(THING);
    const dialog = await openIt();
    await waitFor(() => expect(dialog).toHaveTextContent(NOTHING.en));
    expect(within(dialog).queryByRole("button", { name: "Start watching" })).toBeNull();
  });

  it.each([
    [THING, "Watch"],
    [TICKETS, "Watch this list"],
  ])("gives the focus back to its button: %s", async (at, name) => {
    await show(at);
    const dialog = await openIt(name);
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.getByRole("button", { name })).toHaveFocus());
  });

  it("needs something to happen", async () => {
    await show(TICKETS);
    await openIt("Watch this list");
    expect(save()).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(save());
    expect(made()).toHaveLength(0);
  });

  it("is on the list as it stands, with a condition and the own login if they say so", async () => {
    choices = {
      events: [{ kind: "ticket", what: ["created", "status_changed"] }],
      links: [{ kind: "deal", hasOpen: true }],
    };
    await show(`${TICKETS}&open=true`);
    // What there is to choose is asked for by the dialog alone, and the list once.
    const asked = () => get.mock.calls.map(([path]) => String(path));
    await screen.findByRole("button", { name: "Watch this list" });
    expect(asked().filter((path) => path.includes("/choices"))).toEqual([]);
    const dialog = await openIt("Watch this list");
    expect(asked().filter((path) => path.startsWith("/world/things?"))).toHaveLength(1);
    expect(dialog).toHaveTextContent("Support tickets · Only open");
    expect(offered()).toEqual([NEW_TICKET, "the status of a support ticket changes"]);
    expect(dialog).toHaveTextContent(
      "Only those that were open until then. What closes one counts too.",
    );
    tick(NEW_TICKET);
    fireEvent.change(
      screen.getByRole("combobox", {
        name: "Only while this is linked to it, or to its company, person or project (optional)",
      }),
      { target: { value: "deal" } },
    );
    expect(screen.getByRole("checkbox", { name: "Only if it is open" })).toBeChecked();
    tick(/own login/);
    fireEvent.click(save());
    await waitFor(() =>
      expect(made()[0]?.[1]).toEqual({
        listKind: "ticket",
        openOnly: true,
        events: [{ kind: "ticket", what: "created" }],
        link: { kind: "deal", open: true },
        ownLogin: true,
      }),
    );
  });

  it("asks nothing about being open of a kind that never is", async () => {
    await show(THING);
    await openIt();
    tick("the status changes");
    fireEvent.change(
      screen.getByRole("combobox", {
        name: "Only while this is linked to the entry (optional)",
      }),
      { target: { value: "company" } },
    );
    expect(screen.queryByRole("checkbox", { name: "Only if it is open" })).toBeNull();
    fireEvent.click(save());
    await waitFor(() =>
      expect(made()[0]?.[1]).toMatchObject({ link: { kind: "company", open: false } }),
    );
  });

  it("is not offered for what a search found", async () => {
    await show(`${TICKETS}&q=import`);
    await screen.findByRole("link", { name: /Import fails/ });
    expect(screen.queryByRole("button", { name: "Watch this list" })).toBeNull();
  });

  it.each([
    ["no answer", new TypeError("Failed to fetch"), /No clear answer came back. Look under/],
    ["a hidden or missing entry", refused(404, { code: "nothing_to_see" }), NOTHING.en],
    ["too many", refused(409, { code: "too_many_watches" }), /as many watches as you can/],
    [
      "only by their own login",
      refused(422, { code: "only_by_own_login" }),
      /only through your own login/,
    ],
    [
      "an agent that people start",
      refused(422, { code: "agent_not_by_itself" }),
      /only be started by a person/,
    ],
    ["too much at once", refused(429, { code: "x" }), /Many requests/],
    ["a right that is gone", refused(403, "x"), /That did not work/],
    ["anything else", refused(422, "x"), /That did not work/],
  ])("says what stood in the way and does not try by itself: %s", async (_n, error, text) => {
    post.mockRejectedValue(error);
    await show(THING);
    await openIt();
    tick("the status changes");
    fireEvent.click(save());
    const said = await screen.findByRole("alert");
    expect(said).toHaveTextContent(text);
    expect(said).not.toHaveTextContent("raw code");
    expect(screen.getByRole("checkbox", { name: "the status changes" })).toBeChecked();
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    expect(made()).toHaveLength(1);
  });

  it("does not say that nothing was saved while an earlier one may be", async () => {
    post.mockRejectedValue(new TypeError("Failed to fetch"));
    await show(THING);
    await openIt();
    tick("the status changes");
    fireEvent.click(save());
    expect(await screen.findByRole("alert")).toHaveTextContent("No clear answer came back");
    act(() => onlineManager.setOnline(false));
    fireEvent.click(save());
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("There is no connection."),
    );
    expect(screen.getByRole("alert")).not.toHaveTextContent("Nothing was saved");
    expect(screen.getByRole("alert")).toHaveTextContent("My watches");
  });

  it.each([
    ["anything", refused(422, "x"), /That did not work/],
    ["too much at once", refused(429, { code: "x" }), /Many requests/],
    ["a hidden entry", refused(404, { code: "nothing_to_see" }), /I can't find anything/],
  ])("still names the earlier one that may be there: %s", async (_n, error, text) => {
    await show(THING);
    await openIt();
    tick("the status changes");
    post.mockRejectedValue(error);
    fireEvent.click(save());
    const alert = () => screen.getByRole("alert");
    await waitFor(() => expect(alert()).toHaveTextContent(text));
    expect(alert()).not.toHaveTextContent("My watches");
    post.mockRejectedValue(new TypeError("Failed to fetch"));
    fireEvent.click(save());
    await waitFor(() => expect(alert()).toHaveTextContent("No clear answer came back"));
    post.mockRejectedValue(error);
    fireEvent.click(save());
    await waitFor(() => expect(alert()).toHaveTextContent(text));
    expect(alert()).toHaveTextContent(/earlier try may have been saved.*“My watches”/);
  });

  it("reads the choices anew when one of them was refused", async () => {
    post.mockRejectedValue(refused(422, "x"));
    await show(THING);
    await openIt();
    tick("the status changes");
    choices = { events: [{ kind: "ticket", what: ["closed"] }], links: [] };
    fireEvent.click(save());
    expect(await screen.findByRole("checkbox", { name: "it is closed" })).toBeInTheDocument();
    expect(save()).toHaveAttribute("aria-disabled", "true");
  });

  it("sends nothing without a connection", async () => {
    await show(THING);
    await openIt();
    tick("the status changes");
    act(() => onlineManager.setOnline(false));
    fireEvent.click(save());
    expect(await screen.findByRole("alert")).toHaveTextContent("There is no connection.");
    act(() => onlineManager.setOnline(true));
    expect(made()).toHaveLength(0);
  });
});

describe("what was chosen and is no longer offered", () => {
  const CONDITION = "Only while this is linked to the entry (optional)";
  const condition = () => screen.getByRole<HTMLSelectElement>("combobox", { name: CONDITION });
  const readAnew = () => act(() => client.invalidateQueries());
  const BLOCKED = "Something you chose is no longer offered. Change it above to go on.";
  /** It says so, and a press makes nothing. */
  const isBlocked = async () => {
    await waitFor(() => expect(screen.getByRole("dialog")).toHaveTextContent(BLOCKED));
    expect(save()).toHaveAttribute("aria-disabled", "true");
    const before = made().length;
    fireEvent.click(save());
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(made()).toHaveLength(before);
  };
  const isFree = () => {
    expect(screen.getByRole("dialog")).not.toHaveTextContent(BLOCKED);
    expect(save()).toHaveAttribute("aria-disabled", "false");
  };

  it.each([
    ["with others left", [{ kind: "company", hasOpen: false }]],
    ["with none left", []],
  ])("a condition stays and blocks, also after a refusal, %s", async (_n, links) => {
    await show(THING);
    await openIt();
    tick("the status changes");
    fireEvent.change(condition(), { target: { value: "deal" } });
    post.mockImplementation(async () => {
      choices = { ...(choices as object), links };
      throw refused(422, { code: "not_offered" });
    });
    fireEvent.click(save());
    await isBlocked();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Something of what you chose is no longer offered.",
    );
    expect(condition()).toHaveValue("deal");
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "“Sales opportunity” can no longer be chosen as a condition.",
    );
    fireEvent.change(condition(), { target: { value: "" } });
    isFree();
    post.mockResolvedValue(watch());
    fireEvent.click(save());
    await waitFor(() => expect(made()).toHaveLength(2));
    expect(made()[1][1]).toMatchObject({ link: null, events: [STATUS] });
  });

  it("that a condition has to be open stays and blocks", async () => {
    await show(THING);
    await openIt();
    tick("the status changes");
    fireEvent.change(condition(), { target: { value: "deal" } });
    choices = { ...(choices as object), links: [{ kind: "deal", hasOpen: false }] };
    await readAnew();
    await isBlocked();
    const open = screen.getByRole("checkbox", { name: "Only if it is open" });
    expect(open).toBeChecked();
    fireEvent.click(open);
    isFree();
  });

  it.each([
    ["one of two", [{ kind: "ticket", what: ["status_changed"] }]],
    ["with nothing left", []],
  ])("an event stays ticked and blocks: %s", async (_n, events) => {
    choices = { events: [{ kind: "ticket", what: ["status_changed", "closed"] }], links: [] };
    await show(THING);
    await openIt();
    tick("it is closed");
    if (events.length > 0) tick("the status changes");
    choices = { events, links: [] };
    await readAnew();
    await isBlocked();
    const gone = within(screen.getByRole("group", { name: "No longer offered" }));
    expect(gone.getByRole("checkbox", { name: "it is closed" })).toBeChecked();
    if (events.length === 0) return;
    fireEvent.click(gone.getByRole("checkbox", { name: "it is closed" }));
    expect(screen.queryByRole("group", { name: "No longer offered" })).toBeNull();
    isFree();
  });

  it("an event of a kind that is gone says which kind it was", async () => {
    await show(THING);
    await openIt();
    choices = {
      events: [
        { kind: "ticket", what: ["status_changed"] },
        { kind: "invoice", what: ["paid"] },
      ],
      links: [],
    };
    await readAnew();
    fireEvent.click(await screen.findByRole("checkbox", { name: "an invoice is paid" }));
    choices = { events: [{ kind: "ticket", what: ["status_changed"] }], links: [] };
    await readAnew();
    await isBlocked();
    const gone = within(screen.getByRole("group", { name: "No longer offered" }));
    expect(gone.getByRole("checkbox", { name: "an invoice is paid" })).toBeChecked();
  });

  it.each([
    ["the list", () => (kinds = ["company", "invoice"])],
    ["that only open ones count", () => (openKinds = ["deal"])],
  ])("%s: it stays the same form and blocks", async (_n, lose) => {
    choices = {
      events: [{ kind: "ticket", what: ["created", "status_changed"] }],
      links: [],
    };
    await show(`${TICKETS}&open=true`);
    await openIt("Watch this list");
    tick(NEW_TICKET);
    lose();
    await act(() =>
      client.invalidateQueries({ predicate: ({ queryKey }) => queryKey.includes("state") }),
    );
    await waitFor(() =>
      expect(screen.getByRole("dialog")).toHaveTextContent(
        "This list is no longer there as you chose it. Close this and choose a list again.",
      ),
    );
    expect(screen.getByRole("dialog")).toHaveTextContent("Support tickets · Only open");
    expect(screen.getByRole("checkbox", { name: NEW_TICKET })).toBeChecked();
    expect(save()).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(save());
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(made()).toHaveLength(0);
  });

  const withAgent = async () => {
    await show(THING);
    await openIt();
    tick("the status changes");
    fireEvent.click(await screen.findByRole("radio", { name: "start an agent" }));
    fireEvent.change(await screen.findByRole("combobox", { name: "Agent" }), {
      target: { value: "a1" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "What is to be done?" }), {
      target: { value: "Write to them" },
    });
  };
  const isStillAgent = () => {
    expect(screen.getByRole("radio", { name: "start an agent" })).toBeChecked();
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveValue("a1");
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveTextContent("Mia");
    expect(screen.getByRole("textbox", { name: "What is to be done?" })).toHaveValue(
      "Write to them",
    );
  };

  it.each([
    ["removed", () => [agent("a3", "Lea")]],
    ["no longer for a watch", () => [agent("a1", "Mia", false), agent("a3", "Lea")]],
  ])("an agent stays by name and blocks: %s", async (_n, left) => {
    await withAgent();
    agents = left();
    await readAnew();
    await act(() => client.invalidateQueries({ queryKey: ["startable-agents"] }));
    await isBlocked();
    isStillAgent();
    expect(screen.getByRole("dialog")).toHaveTextContent("A watch can no longer start Mia.");
    fireEvent.change(screen.getByRole("combobox", { name: "Agent" }), { target: { value: "a3" } });
    isFree();
    expect(screen.getByRole("dialog")).not.toHaveTextContent("Mia");
  });

  it("the right to start agents: it does not turn into one that tells them", async () => {
    await withAgent();
    permissions = ["world:view"];
    await readAnew();
    await isBlocked();
    isStillAgent();
    expect(screen.getByText(/There is no agent left that a watch may start/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "tell me" }));
    isFree();
    fireEvent.click(save());
    await waitFor(() => expect(made()).toHaveLength(1));
    expect(made()[0][1]).toMatchObject({ ownLogin: false });
  });
});

describe("a watch that starts an agent", () => {
  const chooseAgent = async () =>
    fireEvent.click(await screen.findByRole("radio", { name: "start an agent" }));

  it("says who reads the task, and has no question about the own login", async () => {
    await show(THING);
    const dialog = await openIt();
    tick("the status changes");
    tick(/own login/);
    expect(dialog).not.toHaveTextContent("department");
    await chooseAgent();
    expect(await screen.findByRole("combobox", { name: "Agent" })).toHaveValue("a1");
    expect(dialog).toHaveTextContent("Whoever may read this agent's runs can read this task.");
    expect(screen.queryByRole("checkbox", { name: /own login/ })).toBeNull();
    fireEvent.click(save());
    expect(made()).toHaveLength(0);
    fireEvent.change(screen.getByRole("textbox", { name: "What is to be done?" }), {
      target: { value: " Write to them " },
    });
    fireEvent.click(save());
    await waitFor(() =>
      expect(made()[0]?.[1]).toEqual({
        refId: R1,
        events: [STATUS],
        link: null,
        agentId: "a1",
        task: "Write to them",
      }),
    );
  });

  it("is not offered to who may start none", async () => {
    permissions = ["world:view"];
    await show(THING);
    await openIt();
    expect(screen.queryByRole("radio")).toBeNull();
  });

  it("offers only those a watch may start", async () => {
    agents = [agent("a1", "Mia"), agent("a2", "Tom", false), agent("a3", "Lea")];
    await show(THING);
    await openIt();
    await chooseAgent();
    const choice = within(await screen.findByRole("combobox", { name: "Agent" }));
    expect(choice.getByRole("option", { name: /Mia/ })).toBeInTheDocument();
    expect(choice.getByRole("option", { name: /Lea/ })).toBeInTheDocument();
    expect(choice.queryByRole("option", { name: /Tom/ })).toBeNull();
  });

  it("is not offered where a watch may start none", async () => {
    agents = [agent("a2", "Tom", false)];
    await show(THING);
    await openIt();
    await waitFor(() => expect(get).toHaveBeenCalledWith("/agents/startable"));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.queryByRole("radio")).toBeNull();
    expect(screen.getByRole("checkbox", { name: /own login/ })).toBeInTheDocument();
  });

  it("does not turn into one that tells them when the last agent goes meanwhile", async () => {
    await show(THING);
    await openIt();
    tick("the status changes");
    await chooseAgent();
    const task = () => screen.findByRole("textbox", { name: "What is to be done?" });
    fireEvent.change(await task(), { target: { value: "Write to them" } });
    post.mockImplementation(async () => {
      agents = [];
      throw refused(404, { code: "agent_not_found" });
    });
    fireEvent.click(save());
    expect(await screen.findByText(/There is no agent/)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("You can no longer start this agent.");
    expect(screen.getByRole("radio", { name: "start an agent" })).toBeChecked();
    fireEvent.click(save());
    expect(made()).toHaveLength(1);
  });

  it.each([
    [
      "en",
      "Watch",
      "What is to be done?",
      "agent_not_found",
      404,
      "You can no longer start this agent. Choose another one.",
    ],
    [
      "en",
      "Watch",
      "What is to be done?",
      "agent_not_by_itself",
      422,
      "This agent can only be started by a person, because of the subscription its model runs on. Choose another one.",
    ],
    [
      "de",
      "Beobachten",
      "Was ist zu tun?",
      "agent_not_by_itself",
      422,
      "Diesen Agenten kann nur ein Mensch starten, wegen des Abos, über das sein Modell läuft. Wähle einen anderen.",
    ],
    [
      "en",
      "Watch",
      "What is to be done?",
      "only_by_own_login",
      422,
      "You see this only through your own login, and no agent is started by that. Let it tell you instead.",
    ],
  ] as const)(
    "says why it was refused and keeps what was typed (%s, %s, %s, %s)",
    async (lang, button, what, code, status, text) => {
      post.mockRejectedValue(refused(status, { code }));
      await show(THING, lang);
      const dialog = await openIt(button);
      fireEvent.click(
        screen.getByRole("checkbox", {
          name: lang === "en" ? "the status changes" : "sich der Status ändert",
        }),
      );
      fireEvent.click(await screen.findByRole("radio", { name: /start an agent|starte einen/ }));
      const task = await screen.findByRole("textbox", { name: what });
      fireEvent.change(task, { target: { value: "Write to them" } });
      fireEvent.click(
        within(dialog).getByRole("button", { name: /^(Start watching|Beobachtung starten)$/ }),
      );
      expect(await screen.findByRole("alert")).toHaveTextContent(text);
      expect(screen.getByRole("textbox", { name: what })).toHaveValue("Write to them");
      expect(screen.getByRole("checkbox", { name: /status changes|Status ändert/ })).toBeChecked();
    },
  );

  it("does not carry a refusal over to telling them instead", async () => {
    post.mockRejectedValue(refused(404, { code: "agent_not_found" }));
    await show(THING);
    await openIt();
    tick("the status changes");
    await chooseAgent();
    fireEvent.change(await screen.findByRole("textbox", { name: "What is to be done?" }), {
      target: { value: "x" },
    });
    fireEvent.click(save());
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "tell me" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });

  it("says so when the agent can no longer be started", async () => {
    post.mockRejectedValue(refused(403, "x"));
    await show(THING);
    await openIt();
    tick("the status changes");
    await chooseAgent();
    fireEvent.change(await screen.findByRole("textbox", { name: "What is to be done?" }), {
      target: { value: "x" },
    });
    fireEvent.click(save());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "You can no longer start this agent.",
    );
  });

  it("does not take a list of agents that failed for an empty one", async () => {
    agents = refused(403, "x");
    await show(THING);
    await openIt();
    expect(await screen.findByRole("button", { name: "Try again" })).toBeInTheDocument();
    expect(
      screen.getByText("Whether an agent can be started could not be loaded."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/There is no agent/)).toBeNull();
  });
});

describe("my watches", () => {
  const heading = () => screen.findByRole("button", { name: /^My watches/ });
  const unfold = async () => {
    fireEvent.click(await heading());
    return within(screen.getByRole("region", { name: "My watches" }));
  };

  it("say what they are on, when they tell and how they stand", async () => {
    watches = [
      watch({ newSince: "2026-12-27T10:00:00Z" }),
      watch({
        id: W2,
        on: { kind: "list", record: null, listKind: "ticket" },
        events: [{ kind: "ticket", what: "created" }, STATUS],
        openOnly: true,
        link: { kind: "deal", open: true },
        agent: { id: "a1", name: "Mia" },
      }),
      watch({
        id: id(13),
        on: { kind: "thing", record: card({ kind: "company", name: "Solar21" }), listKind: null },
        state: "ended",
      }),
    ];
    await show("/overview");
    await waitFor(async () => expect(await heading()).toHaveTextContent("1 with something new"));
    const [first, second, third] = await (await unfold()).findAllByRole("listitem");
    expect(within(first).getByRole("link", { name: "Import fails" })).toHaveAttribute(
      "href",
      `/overview/${R1}`,
    );
    expect(first).toHaveTextContent(
      "When the status changes (at the entry, or at one of its kind linked to it)",
    );
    expect(first).toHaveTextContent(/Something new since 27 Dec 2026/);
    expect(second).toHaveTextContent("Support tickets · Only open");
    expect(second).toHaveTextContent(
      "When a new support ticket is added or the status of a support ticket changes",
    );
    expect(second).toHaveTextContent("Only while linked: Sales opportunity (open)");
    expect(within(second).getByRole("link", { name: "Mia" })).toHaveAttribute("href", "/agents/a1");
    expect(third).toHaveTextContent("Ended");
    expect(third).toHaveTextContent(
      "When the status of a support ticket changes (linked to the entry)",
    );
  });

  it.each(["en", "de"] as const)(
    "look the same for what is hidden and what is gone, and tell of nothing new (%s)",
    async (lang) => {
      watches = [
        watch({
          on: { kind: "thing", record: null, listKind: null },
          state: "nothing_found",
          newSince: "2026-12-27T10:00:00Z",
        }),
      ];
      await show("/overview", lang);
      const title = lang === "en" ? "My watches" : "Meine Beobachtungen";
      const button = await screen.findByRole("button", { name: title });
      fireEvent.click(button);
      const row = await within(screen.getByRole("region", { name: title })).findByRole("listitem");
      expect(row).toHaveTextContent(NOTHING[lang]);
      expect(row).not.toHaveTextContent("2026");
      expect(button.textContent).toBe(title);
      expect(within(row).queryByRole("link")).toBeNull();
      expect(within(row).getAllByRole("button")).toHaveLength(1);
    },
  );

  it("say how to begin where there are none", async () => {
    await show("/overview");
    const inside = await unfold();
    expect(await inside.findByText(/You are not watching anything yet/)).toBeInTheDocument();
  });

  it("are not taken for none when they could not be read", async () => {
    watches = refused(403, "x");
    await show("/overview");
    const inside = await unfold();
    const again = await inside.findByRole("button", { name: "Try again" });
    expect(inside.queryByText(/not watching anything/)).toBeNull();
    watches = [watch()];
    fireEvent.click(again);
    expect(await inside.findByRole("link", { name: "Import fails" })).toBeInTheDocument();
  });

  it("show the news of the one the notice leads to, which is then looked at", async () => {
    watches = [watch({ newSince: "2026-12-27T10:00:00Z" }), watch({ id: W2 })];
    await show(`/overview?watch=${W1}`);
    const inside = within(await screen.findByRole("region", { name: "My watches" }));
    expect(await inside.findByText(/Solved/)).toBeInTheDocument();
    await waitFor(() => expect(post).toHaveBeenCalledWith("/notifications/note-1/read"));
    // Of this one alone, and once more after its notice is read.
    const path = `/world/watches/${W1}/news`;
    await waitFor(() =>
      expect(get.mock.calls.map(([one]) => one).filter((one) => one.endsWith("/news"))).toEqual([
        path,
        path,
      ]),
    );
    // It is asked how they stand now.
    await waitFor(() =>
      expect(get.mock.calls.filter(([path]) => path === "/world/watches")).toHaveLength(2),
    );
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("show what is new when its notice is opened while they are on the screen", async () => {
    watches = [watch()];
    news = page([]);
    await show(`/overview?watch=${W1}`);
    await screen.findByText(/Nothing to show/);
    watches = [watch({ newSince: "2026-12-27T10:00:00Z" })];
    news = page([line()]);
    const { result } = renderHook(() => useReadWatchesAnew(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    act(() => result.current());
    expect(await screen.findByText(/Solved/)).toBeInTheDocument();
    await waitFor(() => expect(post).toHaveBeenCalledWith("/notifications/note-1/read"));
  });

  it("are looked at also where the notice is not among the newest", async () => {
    const answers = get.getMockImplementation()!;
    get.mockImplementation(async (path: string) => {
      if (!path.startsWith("/notifications?")) return answers(path);
      const isRest = path.includes("cursor=c1");
      return {
        items: [{ id: isRest ? "old" : "new", kind: "world.watch", subjectId: isRest ? W1 : W2 }],
        totalCount: 51,
        nextCursor: isRest ? null : "c1",
      };
    });
    watches = [watch({ newSince: NEW })];
    await show(`/overview?watch=${W1}`);
    await waitFor(() => expect(post).toHaveBeenCalledWith("/notifications/old/read"));
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("are not taken for looked at while the news cannot be read", async () => {
    watches = [watch({ newSince: "2026-12-27T10:00:00Z" })];
    news = refused(403, "x");
    await show(`/overview?watch=${W1}`);
    expect(await screen.findByRole("button", { name: "Try again" })).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });

  const NEW = "2026-12-27T10:00:00Z";
  const readNotices = () => post.mock.calls.map(([path]) => path);

  it("are not looked at while a system is silent, and say nothing of there being nothing", async () => {
    watches = [watch({ newSince: NEW })];
    news = page([], { silent: ["desk"] });
    await show(`/overview?watch=${W1}`);
    expect(await screen.findByText(/No answer from desk/)).toBeInTheDocument();
    expect(screen.queryByText(/Nothing to show/)).toBeNull();
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(readNotices()).toEqual([]);
    news = page([line()]);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText(/Solved/)).toBeInTheDocument();
    await waitFor(() => expect(readNotices()).toEqual(["/notifications/note-1/read"]));
  });

  it("are looked at where they stand, also while another system is silent", async () => {
    watches = [watch({ newSince: NEW })];
    news = page([line()], { silent: ["desk"] });
    await show(`/overview?watch=${W1}`);
    expect(await screen.findByText(/No answer from desk/)).toBeInTheDocument();
    expect(screen.getByText(/Solved/)).toBeInTheDocument();
    await waitFor(() => expect(readNotices()).toEqual(["/notifications/note-1/read"]));
  });

  it("are read once more after the notice, for what was told meanwhile", async () => {
    watches = [watch({ newSince: NEW })];
    news = page([line()]);
    post.mockImplementation(async () => {
      watches = [watch()];
      // Told while the page was reading: it got no notice of its own.
      news = page([line({ new: "Meanwhile" }), line()]);
    });
    await show(`/overview?watch=${W1}`);
    expect(await screen.findByText(/Meanwhile/)).toBeInTheDocument();
    const asked = () => get.mock.calls.filter(([path]) => String(path).endsWith("/news"));
    const times = asked().length;
    await act(() => new Promise((resolve) => setTimeout(resolve, 100)));
    // Once more, not over and over.
    expect(asked()).toHaveLength(times);
    expect(readNotices()).toHaveLength(1);
  });

  it.each([
    ["en", "A system did not accept your own login", "Test it again or renew it under Connections"],
    [
      "de",
      "Ein System hat deinen eigenen Zugang nicht angenommen",
      "Unter Verbindungen erneut testen oder erneuern",
    ],
  ] as const)("say when the own login is refused, and where to renew it (%s)", async (...one) => {
    const [lang, text, link] = one;
    watches = [watch({ ownLogin: true, ownLoginRefused: true })];
    await show(`/overview?watch=${W1}`, lang);
    expect(await screen.findByText(new RegExp(text))).toBeInTheDocument();
    expect(screen.getByRole("link", { name: link })).toHaveAttribute(
      "href",
      expect.stringMatching(/^\/connections/),
    );
  });

  it("say nothing of a refused login where it is not used, or not told of", async () => {
    watches = [watch({ ownLoginRefused: true }), watch({ id: W2, ownLogin: true })];
    await show(`/overview?watch=${W1}`);
    await screen.findByRole("button", { name: "No longer allow" });
    expect(screen.queryByText(/did not accept/)).toBeNull();
  });

  it("are not looked at where only the old ones are shown", async () => {
    watches = [watch()];
    news = page([]);
    await show(`/overview?watch=${W1}`);
    await screen.findByText(/Nothing to show/);
    watches = [watch({ newSince: NEW })];
    news = refused(403, "x");
    // Only how they stand is read anew: the news are, too, once something is new.
    await act(() =>
      client.invalidateQueries({ predicate: ({ queryKey }) => queryKey[2] === "watches" }),
    );
    expect(await screen.findByRole("button", { name: "Try again" })).toBeInTheDocument();
    expect(screen.queryByText(/Nothing to show/)).toBeNull();
    expect(readNotices()).toEqual([]);
    news = page([line()]);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(readNotices()).toEqual(["/notifications/note-1/read"]));
  });

  it("find the notice among as many as there can be", async () => {
    watches = [watch({ newSince: NEW })];
    await show(`/overview?watch=${W1}`);
    await waitFor(() => expect(readNotices()).toHaveLength(1));
    const asked = get.mock.calls.map(([path]) => String(path));
    expect(asked.find((path) => path.startsWith("/notifications?"))).toContain("limit=50");
  });

  it("unfold each time a notice of the same watch is opened", async () => {
    watches = [watch()];
    const router = await show(`/overview?watch=${W1}`);
    await screen.findByText(/Solved/);
    fireEvent.click(await screen.findByRole("button", { name: "What happened" }));
    fireEvent.click(await heading());
    expect(screen.queryByText(/Solved/)).toBeNull();
    const href = `/overview?watch=${W1}`;
    for (const noticeOpened of [1, 2]) {
      await act(() => router.navigate({ href, state: { noticeOpened } } as never));
      expect(await screen.findByText(/Solved/)).toBeInTheDocument();
      fireEvent.click(await heading());
      expect(screen.queryByText(/Solved/)).toBeNull();
    }
    // Another change of the address opens nothing.
    await act(() => router.navigate({ href: `${href}&kind=ticket` } as never));
    expect(screen.queryByText(/Solved/)).toBeNull();
  });

  it.each([
    ["en", "This watch is not among yours any more."],
    ["de", "Diese Beobachtung ist nicht mehr unter deinen."],
  ] as const)("say so when the one a notice leads to is not there (%s)", async (lang, text) => {
    watches = [watch({ id: W2 })];
    await show(`/overview?watch=${W1}`, lang);
    expect(await screen.findByText(text)).toBeInTheDocument();
    // There is nothing more to be seen of it. Once, though the list is read anew after it.
    await waitFor(() => expect(readNotices()).toEqual(["/notifications/note-1/read"]));
    await act(() => new Promise((resolve) => setTimeout(resolve, 100)));
    expect(readNotices()).toHaveLength(1);
  });

  it("say when the agent may not see the entry, and that is then looked at", async () => {
    watches = [watch({ agent: { id: "a1", name: "Mia" }, agentFinds: false, newSince: NEW })];
    await show(`/overview?watch=${W1}`);
    expect(
      await screen.findByText(
        "The agent finds nothing on this that it may see, so it is not started.",
      ),
    ).toBeInTheDocument();
    await waitFor(() => expect(readNotices()).toEqual(["/notifications/note-1/read"]));
  });

  it.each([
    ["en", "paused", "It starts nothing right now, because the agent is paused."],
    [
      "en",
      "not_allowed",
      "It starts nothing right now, because you may no longer have this agent started by itself.",
    ],
    [
      "en",
      "only_by_hand",
      "It starts nothing right now, because the subscription the agent's model runs on only allows a person to start it.",
    ],
    [
      "de",
      "only_by_hand",
      "Gerade startet sie nichts, weil das Abo, über das das Modell des Agenten läuft, nur einen Start durch einen Menschen erlaubt.",
    ],
    ["de", "paused", "Gerade startet sie nichts, weil der Agent pausiert ist."],
    [
      "de",
      "not_allowed",
      "Gerade startet sie nichts, weil du diesen Agenten nicht mehr von selbst starten lassen darfst.",
    ],
  ] as const)("say why they start nothing right now (%s, %s)", async (lang, agentRests, text) => {
    watches = [watch({ agent: { id: "a1", name: "Mia" }, agentFinds: true, agentRests })];
    await show(`/overview?watch=${W1}`, lang);
    const later =
      lang === "en"
        ? "What happens meanwhile is not caught up."
        : "Was inzwischen passiert, wird nicht nachgeholt.";
    expect(await screen.findByText(`${text} ${later}`)).toBeInTheDocument();
  });

  it.each([
    ["en", "Starts: an agent you can no longer see"],
    ["de", "Startet: einen Agenten, den du nicht mehr sehen kannst"],
  ] as const)("name no agent the person cannot see any more (%s)", async (lang, text) => {
    watches = [watch({ agent: { id: "a1", name: null }, agentRests: "not_allowed" })];
    await show(`/overview?watch=${W1}`, lang);
    const line = await screen.findByText(/^(Starts|Startet):/);
    expect(line).toHaveTextContent(text);
    expect(within(line).queryByRole("link")).toBeNull();
  });

  it("go on with older news, and say so when there are none", async () => {
    watches = [watch()];
    news = (path: string) =>
      path.includes("cursor=c1")
        ? page([line({ new: "Waiting" })])
        : page([line()], { cursor: "c1" });
    await show("/overview");
    const inside = await unfold();
    const button = await inside.findByRole("button", { name: "What happened" });
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(await inside.findByRole("button", { name: "Load more" }));
    expect(await inside.findByText(/Waiting/)).toBeInTheDocument();
    fireEvent.click(button);
    expect(inside.queryByText(/Waiting/)).toBeNull();
    await act(() => new Promise((resolve) => setTimeout(resolve, 5)));
    news = page([]);
    fireEvent.click(button);
    expect(await inside.findByText(/Nothing to show/)).toBeInTheDocument();
    expect(inside.getByText(/up to 30 days/)).toBeInTheDocument();
  });

  it("end after a question, and one that cannot be ended stays", async () => {
    watches = [watch()];
    remove.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await show("/overview");
    const inside = await unfold();
    const end = async () => {
      fireEvent.click(await inside.findByRole("button", { name: "End" }));
      const question = await screen.findByRole("alertdialog");
      fireEvent.click(within(question).getByRole("button", { name: "End" }));
    };
    await end();
    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(inside.getByText("Import fails")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    remove.mockImplementation(async () => void (watches = []));
    await end();
    expect(await inside.findByText(/not watching anything/)).toBeInTheDocument();
    expect(remove).toHaveBeenCalledWith(`/world/watches/${W1}`);
  });

  it("let the yes to the own login be taken back", async () => {
    watches = [watch({ ownLogin: true })];
    patch.mockImplementation(async () => {
      watches = [watch()];
      return watch();
    });
    await show("/overview");
    const inside = await unfold();
    fireEvent.click(await inside.findByRole("button", { name: "No longer allow" }));
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith(`/world/watches/${W1}`, { ownLogin: false }),
    );
    await waitFor(() =>
      expect(inside.queryByRole("button", { name: "No longer allow" })).toBeNull(),
    );
  });
});
