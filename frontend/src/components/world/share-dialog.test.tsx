// Sharing one sentence out of what is a person's own: from "My day" and from the page of a
// thing. Nothing of the mail itself may leave with it.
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
vi.mock("sonner", () => ({ toast }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, post, delete: remove },
}));

import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import type { WorldNote } from "@/lib/world-map-api";
import type { OwnEntry } from "@/lib/world-own-api";
import { Route } from "@/routes/overview.$refId";
import { OwnDay } from "./own-day";

const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const SUBJECT = "Confidential: dismissal";
const SENDER = "Vera Sender";
const ADDRESS = "vera@secret.example";
const STARTS = "2026-12-20T09:41:00Z";
const mail = (over: Partial<OwnEntry> = {}): OwnEntry => ({
  id: "entry-1",
  kind: "mail",
  title: SUBJECT,
  startsAt: STARTS,
  endsAt: null,
  allDay: false,
  place: null,
  outgoing: false,
  url: null,
  account: "anna@acme.de",
  people: [{ name: SENDER, mail: ADDRESS, role: "from" }],
  things: [{ refId: id(1), name: "Solar21 GmbH", kind: "company" }],
  ...over,
});
const card = (n: number, name: string) => ({
  refId: id(n),
  system: "erp",
  record: String(n),
  url: null,
  kind: "company",
  name,
  status: null,
  statusLabel: null,
  statusLabelTranslations: {},
  isOpen: null,
  archived: false,
  dueOn: null,
  changedAt: "2026-12-03T10:00:00Z",
});
const note = (over: Partial<WorldNote> = {}): WorldNote => ({
  id: "n1",
  refId: id(1),
  text: "They want to pay in January.",
  at: "2026-12-28T10:00:00Z",
  byAgent: false,
  person: "Anna Adler",
  agent: null,
  mine: true,
  mayDelete: true,
  sharedFrom: "mail",
  ...over,
});
const thing = (over: object = {}) => ({
  refId: id(1),
  kind: "company",
  name: "Solar21 GmbH",
  roles: [],
  records: [{ ...card(1, "Solar21 GmbH"), facts: [], createdAt: null }],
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
const refused = (status: number, detail: object) => new ApiError("raw code", status, { detail });

let entries: OwnEntry[];
let on: boolean;
let mine: (cursor: string | null) => unknown;
let displayName: string | null;
let found: unknown;
let opened: object;
let client: QueryClient;

beforeEach(() => {
  window.localStorage.clear();
  entries = [mail()];
  on = true;
  mine = () => ({ notes: [], cursor: null });
  displayName = "Anna Adler";
  remove.mockReset().mockResolvedValue(undefined);
  found = { hits: [], more: false, silent: [], byOwnLogin: false };
  opened = thing();
  client = new QueryClient();
  toast.success.mockReset();
  toast.error.mockReset();
  post.mockReset().mockImplementation(async (path: string) => {
    if (path === "/world/own/look") return { reading: false };
    return note();
  });
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/me") return { subject: "anna", memberId: "m1", displayName };
    if (path === "/governance") return { callerPermissions: ["world:view"] };
    if (path === "/world/state") {
      return { on, own: true, mayCorrect: false, kinds: ["company"], directory: false };
    }
    if (path === "/world/own/sources") {
      return [
        {
          id: "s1",
          feed: "mail",
          account: "anna@acme.de",
          state: "live",
          problem: null,
          connectionId: "c1",
          integration: "microsoft365",
          readAt: null,
        },
      ];
    }
    if (path.startsWith("/world/own/entries?")) {
      const asked = new URLSearchParams(path.split("?")[1]);
      return { entries: asked.has("since") ? [] : entries, cursor: null };
    }
    if (path.startsWith("/world/search?")) {
      if (found instanceof Error) throw found;
      return found;
    }
    if (path.startsWith("/i18n")) return { locales: [] };
    if (path.endsWith("/queries")) return { queries: [], silent: [], byOwnLogin: false };
    if (path.startsWith("/world/notes/mine")) {
      return mine(new URLSearchParams(path.split("?")[1]).get("cursor"));
    }
    if (path.startsWith("/world/things/")) {
      if (opened instanceof Error) throw opened;
      return opened;
    }
    throw new Error(path);
  });
});
afterEach(() => onlineManager.setOnline(true));

async function show(where: "day" | "thing" = "day", lang: "en" | "de" = "en") {
  window.localStorage.setItem("oc8-lang", lang);
  const root = createRootRoute({ component: () => <Outlet /> });
  const day = createRoute({ getParentRoute: () => root, path: "/overview", component: OwnDay });
  const page = Route.update({
    id: "/overview/$refId",
    path: "/overview/$refId",
    getParentRoute: () => root,
  } as never);
  const router = createRouter({
    routeTree: root.addChildren([day, page as never]),
    history: createMemoryHistory({
      initialEntries: [where === "day" ? "/overview" : `/overview/${id(1)}`],
    }),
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
const openIt = async (name = "Share", n = 0) => {
  fireEvent.click((await screen.findAllByRole("button", { name }))[n]);
  return screen.findByRole("dialog");
};
const field = () => screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Your sentence" });
const type = (text: string) => fireEvent.change(field(), { target: { value: text } });
const send = () => within(screen.getByRole("dialog")).getByRole("button", { name: "Share" });
const close = async () => {
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
};
const sent = () => post.mock.calls.filter(([path]) => String(path).endsWith("/notes"));

describe("the button", () => {
  it("stands at every own entry, and a screen reader hears which one", async () => {
    entries = [mail(), mail({ id: "entry-2", title: "Offer" })];
    await show();
    const buttons = await screen.findAllByRole("button", { name: "Share" });
    expect(buttons.map((one) => one.getAttribute("aria-describedby"))).toHaveLength(2);
    expect(buttons[1]).toHaveAccessibleDescription("Offer");
  });

  it("is not there without a company overview to share to", async () => {
    on = false;
    await show();
    await screen.findByText(SUBJECT);
    expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
  });

  it("is not there for a kind this app does not know", async () => {
    entries = [mail({ kind: "call" as never })];
    await show();
    await screen.findByText(SUBJECT);
    expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
  });
});

describe("before anything is sent", () => {
  it.each([
    [
      "en",
      "Share",
      [
        "The mail itself stays with you alone",
        "Solar21 GmbH",
        "Everybody who may see this entry can read it",
        "So can agents, also those that run on a schedule",
        "in what they write to people outside",
        "Anna Adler · from a mail of their own",
        "You can take it back under “What you have shared” on “My day”",
        "More on this",
        "read or made of it before",
        "an agent that is working right now",
        "older backups",
        "After you have left, it stays without your name",
      ],
    ],
    [
      "de",
      "Teilen",
      [
        "Die Mail selbst bleibt nur bei dir",
        "Solar21 GmbH",
        "Alle, die diesen Eintrag sehen dürfen, können ihn lesen",
        "Agenten auch, selbst solche, die nach einem Zeitplan laufen",
        "in dem, was sie nach außen schreiben",
        "Anna Adler · aus einer eigenen Mail",
        "Zurücknehmen kannst du ihn unter „Was du geteilt hast“ in „Mein Tag“",
        "Mehr dazu",
        "vorher schon gelesen oder daraus gemacht",
        "einen Agenten, der gerade arbeitet",
        "ältere Sicherungen",
        "Wenn du nicht mehr dabei bist, bleibt er ohne deinen Namen stehen",
      ],
    ],
  ] as const)(
    "the dialog says where to, who reads it, the name and what stays (%s)",
    async (lang, name, texts) => {
      await show("day", lang);
      const dialog = await openIt(name);
      for (const text of texts) expect(dialog).toHaveTextContent(text);
      expect(sent()).toHaveLength(0);
      // What matters first is there without opening anything.
      const more = dialog.querySelector("details")!;
      expect(more).not.toHaveAttribute("open");
      expect(more).toHaveTextContent(lang === "en" ? "older backups" : "ältere Sicherungen");
      expect(more).not.toHaveTextContent(lang === "en" ? "people outside" : "nach außen");
    },
  );

  it.each([null, " "])("without a name says what will stand there: %j", async (name) => {
    displayName = name;
    await show("thing");
    await act(async () => undefined);
    expect(await openIt()).toHaveTextContent("Somebody · from a mail of their own");
  });

  it.each([
    ["appointment", "from an appointment of their own"],
    ["chat", "from a chat of their own"],
  ] as const)("the origin is told for what it is: %s", async (kind, text) => {
    entries = [mail({ kind })];
    await show("thing");
    expect(await openIt()).toHaveTextContent(text);
  });

  it("the field is empty, and nothing of the mail is in the dialog", async () => {
    await show();
    const dialog = await openIt();
    expect(field()).toHaveValue("");
    expect(field()).not.toHaveAttribute("placeholder");
    for (const secret of [SUBJECT, SENDER, ADDRESS, "9:41"]) {
      expect(dialog.outerHTML).not.toContain(secret);
    }
  });
});

describe("sharing", () => {
  it("sends the sentence and the kind to the entry, once, and nothing of the mail", async () => {
    let done: (made: unknown) => void = () => undefined;
    post.mockImplementation((path: string) =>
      path.endsWith("/notes")
        ? new Promise((resolve) => (done = resolve))
        : Promise.resolve({ reading: false }),
    );
    await show();
    await openIt();
    type("  They want to pay in January. ");
    const button = send();
    fireEvent.click(button);
    fireEvent.click(button);
    fireEvent.submit(field().closest("form")!);
    await waitFor(() => expect(button).toHaveAttribute("aria-disabled", "true"));
    fireEvent.click(button);
    expect(sent()).toEqual([
      [
        `/world/things/${id(1)}/notes`,
        { text: "They want to pay in January.", sharedFrom: "mail" },
      ],
    ]);
    const kept = JSON.stringify([
      client
        .getMutationCache()
        .getAll()
        .map(({ options, state }) => [options.mutationKey, state.variables]),
      client
        .getQueryCache()
        .getAll()
        .map(({ queryKey }) => queryKey),
    ]);
    for (const secret of ["entry-1", SUBJECT, SENDER, ADDRESS, STARTS]) {
      expect(kept).not.toContain(secret);
    }
    await act(async () => done(note()));
    expect(await screen.findByRole("status")).toHaveTextContent("Shared at Solar21 GmbH.");
    const link = screen.getByRole("link", { name: "To the entry" });
    expect(link).toHaveAttribute("href", `/overview/${id(1)}`);
    await waitFor(() => expect(link).toHaveFocus());
    expect(sent()).toHaveLength(1);
  });

  it("shows it at once on the page it was shared from", async () => {
    await show("thing");
    await openIt();
    type("They want to pay in January.");
    fireEvent.click(send());
    fireEvent.click(await screen.findByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(await screen.findByRole("region", { name: "Notes" })).toHaveTextContent(
      "They want to pay in January.Anna Adler · from a mail of their own",
    );
  });

  it("sends nothing without a word, or one that is too long", async () => {
    await show();
    await openIt();
    expect(send()).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(send());
    type("x".repeat(1003));
    expect(screen.getByText("3 characters too long")).toBeInTheDocument();
    fireEvent.click(send());
    expect(sent()).toHaveLength(0);
  });

  it("keeps what was typed for this entry only", async () => {
    entries = [mail(), mail({ id: "entry-2" })];
    await show();
    await openIt();
    type("About the first");
    await close();
    await openIt();
    expect(field()).toHaveValue("About the first");
    await close();
    await openIt("Share", 1);
    expect(field()).toHaveValue("");
  });
});

describe("where it goes", () => {
  it("is asked where a mail has to do with several entries", async () => {
    entries = [
      mail({
        things: [
          { refId: id(1), name: "Solar21 GmbH", kind: "company" },
          { refId: id(2), name: "Vera Vogel", kind: "person" },
        ],
      }),
    ];
    await show();
    await openIt();
    type("x");
    expect(send()).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(send());
    expect(sent()).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: /Vera Vogel/ }));
    // The button is gone, and must not take the focus along.
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Choose another entry" })).toHaveFocus(),
    );
    fireEvent.click(send());
    await waitFor(() => expect(sent()[0]?.[0]).toBe(`/world/things/${id(2)}/notes`));
  });

  it("can be searched for where it has to do with none", async () => {
    entries = [mail({ things: [] })];
    found = {
      hits: [{ record: card(7, "Mond AG"), systems: ["erp"] }],
      more: false,
      silent: ["desk"],
      byOwnLogin: false,
    };
    await show();
    await openIt();
    const box = screen.getByRole("searchbox");
    expect(box).toHaveValue("");
    fireEvent.change(box, { target: { value: "mond" } });
    fireEvent.submit(box.closest("form")!);
    const hit = await screen.findByRole("button", { name: /Mond AG/ });
    expect(screen.getByRole("dialog")).toHaveTextContent("No answer from desk");
    fireEvent.click(hit);
    expect(screen.getByRole("dialog")).toHaveTextContent("Mond AG (Company · erp 7)");
    type("x");
    fireEvent.click(send());
    await waitFor(() => expect(sent()[0]?.[0]).toBe(`/world/things/${id(7)}/notes`));
  });

  it("says so when nothing is found, and when the search fails", async () => {
    entries = [mail({ things: [] })];
    await show();
    await openIt();
    const search = (word: string) => {
      const box = screen.getByRole("searchbox");
      fireEvent.change(box, { target: { value: word } });
      fireEvent.submit(box.closest("form")!);
    };
    search("mond");
    expect(
      await screen.findByText("I can't find anything about this that you may see."),
    ).toBeInTheDocument();
    found = refused(400, {});
    search("sonne");
    expect(await screen.findByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("is the record the page was opened with, by its name, where a thing has several", async () => {
    opened = thing({
      records: [
        { ...card(2, "Solar 21"), facts: [], createdAt: null },
        { ...card(1, "Solar21 GmbH"), facts: [], createdAt: null },
      ],
    });
    entries = [mail({ things: [{ refId: id(2), name: "Solar21 GmbH", kind: "company" }] })];
    await show("thing");
    expect(await openIt()).toHaveTextContent("Solar21 GmbH (Company · erp 1)");
  });
});

describe("when it does not work", () => {
  it.each([
    ["no answer", new TypeError("Failed to fetch")],
    ["a server that fails", refused(502, {})],
  ])("does not know whether it was shared, and does not try by itself: %s", async (_n, error) => {
    await show("thing");
    await openIt();
    type("x y");
    post.mockRejectedValue(error);
    fireEvent.click(send());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "No clear answer came back. Look under “What you have shared” on “My day”, or at the notes of the entry, whether your sentence is there before you share it again.",
    );
    expect(field()).toHaveValue("x y");
    // What is behind the dialog says how it is.
    await waitFor(() =>
      expect(get.mock.calls.filter(([path]) => path === `/world/things/${id(1)}`)).toHaveLength(2),
    );
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(sent()).toHaveLength(1);
  });

  it.each([
    [
      "no account to share from",
      refused(422, { code: "no_own_source" }),
      "None of your own accounts is connected any more, so there is nothing to share from. Nothing was shared.",
    ],
    [
      "no mail to share from",
      refused(422, { code: "no_own_entry" }),
      "There is no mail of yours here just now to share from. Nothing was shared.",
    ],
    ["a secret in it", refused(422, { code: "bad_note" }), /no password/],
    [
      "an entry no longer to be seen",
      refused(404, { code: "nothing_to_see" }),
      "I can't find anything about this that you may see.",
    ],
    ["too much at once", refused(429, { code: "too_many_queries" }), /Many requests/],
  ])("says why, and keeps the text: %s", async (_n, error, text) => {
    await show();
    await openIt();
    type("x y");
    post.mockRejectedValue(error);
    fireEvent.click(send());
    const said = await screen.findByRole("alert");
    expect(said).toHaveTextContent(text);
    expect(said).not.toHaveTextContent(/raw code|clear answer/);
    expect(field()).toHaveValue("x y");
  });

  it("sends nothing without a connection, nor later", async () => {
    await show();
    await openIt();
    type("x");
    act(() => onlineManager.setOnline(false));
    fireEvent.click(send());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "There is no connection. Nothing was shared.",
    );
    act(() => onlineManager.setOnline(true));
    expect(sent()).toHaveLength(0);
  });

  it("tells it also when the dialog was closed meanwhile", async () => {
    let fail: (error: unknown) => void = () => undefined;
    await show();
    await openIt();
    type("x");
    post.mockReturnValue(new Promise((_resolve, reject) => (fail = reject)));
    fireEvent.click(send());
    await waitFor(() => expect(sent()).toHaveLength(1));
    await close();
    await act(async () => fail(new TypeError("Failed to fetch")));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(expect.stringContaining("No clear answer")),
    );
  });
});

describe("a sentence that may be there", () => {
  const MAYBE = /“x y” may already stand at Solar21 GmbH/;
  /** One that got no clear answer. */
  const unclear = async (where: "day" | "thing" = "day", there = () => {}) => {
    await show(where);
    await openIt();
    type("x y");
    post.mockImplementation(async () => {
      there();
      throw new TypeError("Failed to fetch");
    });
    fireEvent.click(send());
    expect(await screen.findByRole("alert")).toHaveTextContent("No clear answer came back");
  };
  const dialog = () => screen.getByRole("dialog");

  it("is never called not shared: without a connection", async () => {
    await unclear();
    act(() => onlineManager.setOnline(false));
    fireEvent.click(send());
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("There is no connection"),
    );
    expect(dialog()).not.toHaveTextContent("Nothing was shared");
    expect(dialog()).toHaveTextContent(MAYBE);
  });

  it.each([
    [
      "no account",
      refused(422, { code: "no_own_source" }),
      "None of your own accounts is connected",
    ],
    ["no mail", refused(422, { code: "no_own_entry" }), "There is no mail of yours"],
    [
      "an entry that is gone",
      refused(404, { code: "nothing_to_see" }),
      "I can't find anything about this that you may see.",
    ],
    ["a secret in it", refused(422, { code: "bad_note" }), "no password"],
  ])("is never called not shared: %s", async (_n, error, text) => {
    await unclear();
    post.mockRejectedValue(error);
    fireEvent.click(send());
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(text));
    expect(dialog()).not.toHaveTextContent("Nothing was shared");
    expect(dialog()).toHaveTextContent(MAYBE);
    expect(field()).toHaveValue("x y");
  });

  it.each(["day", "thing"] as const)(
    "is never called not shared where it was found behind the dialog: %s",
    async (where) => {
      await unclear(where, () => {
        mine = () => ({ notes: [own({ text: "x y" })], cursor: null });
        opened = thing({ notes: [note({ text: "x y" })] });
      });
      // It stands behind the dialog, which the person has not seen.
      const behind = { hidden: true, name: /^Take back/ };
      expect(await screen.findByRole("button", behind)).toBeInTheDocument();
      act(() => onlineManager.setOnline(false));
      fireEvent.click(send());
      const alert = () => screen.getByRole("alert");
      await waitFor(() => expect(alert()).toHaveTextContent("There is no connection"));
      expect(dialog()).not.toHaveTextContent("Nothing was shared");
      expect(dialog()).toHaveTextContent(/“x y” stands at Solar21 GmbH/);
      act(() => onlineManager.setOnline(true));
      post.mockRejectedValue(refused(422, { code: "no_own_entry" }));
      fireEvent.click(send());
      await waitFor(() => expect(alert()).toHaveTextContent("There is no mail of yours"));
      expect(dialog()).not.toHaveTextContent("Nothing was shared");
      post.mockResolvedValue(note({ text: "x y" }));
      fireEvent.click(send());
      await screen.findByRole("link", { name: /“What you have shared”/ });
      await close();
      await openIt();
      expect(dialog()).not.toHaveTextContent("“x y”");
    },
  );

  it("is not told to stand there once it was taken back", async () => {
    let notes = [own({ text: "x y" })];
    await unclear("day", () => {
      mine = () => ({ notes, cursor: null });
    });
    const behind = { hidden: true, name: "Take back" };
    await screen.findByRole("button", behind);
    await close();
    remove.mockImplementation(async () => {
      notes = [];
    });
    fireEvent.click(await screen.findByRole("button", { name: "Take back" }));
    const question = await screen.findByRole("alertdialog");
    fireEvent.click(within(question).getByRole("button", { name: "Take back" }));
    await screen.findByText("You have not shared anything.");
    await openIt();
    expect(dialog()).not.toHaveTextContent("“x y”");
    expect(field()).toHaveValue("x y");
  });

  it("is not settled by the same words at an entry that cannot be shown", async () => {
    await unclear();
    mine = () => ({ notes: [own({ text: "x y", thing: null })], cursor: null });
    await close();
    await act(() => client.invalidateQueries());
    await screen.findByRole("button", { name: "Take back" });
    await openIt();
    expect(dialog()).toHaveTextContent(MAYBE);
  });

  it("can be put away by who has looked, and the focus stays in the dialog", async () => {
    await unclear();
    await close();
    await openIt();
    fireEvent.click(within(dialog()).getByRole("button", { name: "I have looked" }));
    expect(dialog()).not.toHaveTextContent(MAYBE);
    expect(field()).toHaveFocus();
    await close();
    await openIt();
    expect(dialog()).not.toHaveTextContent(MAYBE);
    act(() => onlineManager.setOnline(false));
    fireEvent.click(send());
    expect(await screen.findByRole("alert")).toHaveTextContent("Nothing was shared");
  });

  it("is still told of after the dialog was closed, also at another entry", async () => {
    entries = [mail(), mail({ id: "entry-2" })];
    await unclear();
    await close();
    await openIt();
    expect(dialog()).toHaveTextContent(MAYBE);
    await close();
    await openIt("Share", 1);
    expect(dialog()).toHaveTextContent(MAYBE);
    act(() => onlineManager.setOnline(false));
    type("z");
    fireEvent.click(send());
    expect(await screen.findByRole("alert")).not.toHaveTextContent("Nothing was shared");
  });

  it("is settled once the same is shared, not by another sentence", async () => {
    await unclear();
    post.mockResolvedValue(note());
    type("another");
    fireEvent.click(send());
    fireEvent.click(await screen.findByRole("link", { name: "To the entry" }));
    // Nothing of the page is left but what may be there.
    await screen.findByRole("region", { name: "Notes" });
    await openIt();
    expect(dialog()).toHaveTextContent(MAYBE);
    type("x y");
    fireEvent.click(send());
    fireEvent.click(await screen.findByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await openIt();
    expect(dialog()).not.toHaveTextContent(MAYBE);
  });

  it("is settled once the person's own list shows it", async () => {
    await unclear();
    mine = () => ({ notes: [own({ text: "x y" })], cursor: null });
    await close();
    fireEvent.focus(window);
    await act(() => client.invalidateQueries());
    await screen.findByRole("button", { name: "Take back" });
    await openIt();
    expect(dialog()).not.toHaveTextContent(MAYBE);
  });

  it("stays in the field when the entry is gone meanwhile, and that is said", async () => {
    await show("thing");
    await openIt();
    type("x y");
    post.mockRejectedValue(new TypeError("Failed to fetch"));
    opened = refused(404, { code: "nothing_to_see" });
    fireEvent.click(send());
    await waitFor(() =>
      expect(dialog()).toHaveTextContent("I can't find anything about this that you may see."),
    );
    expect(screen.getByRole("alert")).toHaveTextContent("No clear answer came back");
    expect(field()).toHaveValue("x y");
  });
});

const own = (over: object = {}) => ({
  id: "n1",
  text: "They want to pay in January.",
  sharedFrom: "mail",
  createdAt: "2026-12-28T10:00:00Z",
  thing: card(1, "Solar21 GmbH"),
  ...over,
});

describe("what somebody has shared", () => {
  const list = () => screen.findByRole("region", { name: "What you have shared" });
  const takeBack = async (n = 0) => {
    fireEvent.click((await screen.findAllByRole("button", { name: "Take back" }))[n]);
    return screen.findByRole("alertdialog");
  };

  it("stands under their day, with where and when, also at an entry they lost", async () => {
    mine = () => ({
      notes: [own(), own({ id: "n2", text: "Second", sharedFrom: "chat", thing: null })],
      cursor: null,
    });
    await show();
    const rows = within(await list()).getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent("They want to pay in January.");
    expect(rows[0]).toHaveTextContent("from a mail of their own");
    expect(within(rows[0]).getByRole("link", { name: "Solar21 GmbH" })).toHaveAttribute(
      "href",
      `/overview/${id(1)}`,
    );
    expect(rows[1]).toHaveTextContent(
      "The entry cannot be shown now. Others may still be able to read your sentence there.",
    );
    const buttons = within(await list()).getAllByRole("button", { name: "Take back" });
    expect(buttons[1]).toHaveAccessibleDescription("Second");
  });

  it("is taken back after a question, and the focus is not lost", async () => {
    let notes = [own({ thing: null }), own({ id: "n2", text: "Second" })];
    mine = () => ({ notes, cursor: null });
    remove.mockImplementation(async () => {
      notes = notes.slice(1);
    });
    await show();
    const question = await takeBack();
    expect(question).toHaveTextContent("read or made of it before");
    expect(question).toHaveTextContent("older backups");
    expect(remove).not.toHaveBeenCalled();
    fireEvent.click(within(question).getByRole("button", { name: "Take back" }));
    await waitFor(() => expect(remove).toHaveBeenCalledWith("/world/notes/n1"));
    await waitFor(() => expect(screen.queryByText("They want to pay in January.")).toBeNull());
    expect(screen.getByText("Second")).toBeInTheDocument();
    await waitFor(() =>
      expect((document.activeElement as HTMLElement).closest("section")).toBe(
        screen.getByRole("region", { name: "What you have shared" }),
      ),
    );
  });

  it("stays when that failed, and is gone when it already was", async () => {
    let notes = [own()];
    mine = () => ({ notes, cursor: null });
    remove.mockRejectedValue(new TypeError("Failed to fetch"));
    await show();
    fireEvent.click(within(await takeBack()).getByRole("button", { name: "Take back" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1));
    expect(await screen.findByText("They want to pay in January.")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    remove.mockRejectedValue(refused(404, { code: "nothing_to_see" }));
    fireEvent.click(await screen.findByRole("button", { name: "Take back" }));
    notes = [];
    fireEvent.click(
      within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Take back" }),
    );
    expect(await screen.findByText("You have not shared anything.")).toBeInTheDocument();
    expect(toast.error).toHaveBeenCalledTimes(1);
  });

  it("goes on, and one that could not be read is not taken for empty", async () => {
    mine = (cursor) => {
      if (cursor === "c1") return { notes: [own({ id: "n2", text: "Older" })], cursor: null };
      return { notes: [own()], cursor: "c1" };
    };
    await show();
    fireEvent.click(within(await list()).getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Older")).toBeInTheDocument();
    mine = () => {
      throw refused(400, {});
    };
    await act(() => client.resetQueries());
    expect(await within(await list()).findByRole("button", { name: "Try again" })).toBeVisible();
    expect(screen.queryByText("You have not shared anything.")).toBeNull();
  });

  it("shows at once what was shared just now, and the way there is told", async () => {
    await show();
    await list();
    await openIt();
    type("They want to pay in January.");
    mine = () => ({ notes: [own()], cursor: null });
    fireEvent.click(send());
    expect(await screen.findByRole("link", { name: /“What you have shared”/ })).toBeVisible();
    await waitFor(() =>
      expect(screen.getAllByText("They want to pay in January.").length).toBeGreaterThan(0),
    );
  });

  it("is not there without an overview, unless there is something", async () => {
    on = false;
    await show();
    await screen.findByText(SUBJECT);
    await act(async () => undefined);
    expect(screen.queryByRole("region", { name: "What you have shared" })).toBeNull();
    mine = () => ({ notes: [own({ thing: null })], cursor: null });
    await act(() => client.invalidateQueries());
    expect(await list()).toBeInTheDocument();
  });
});

describe("the focus", () => {
  it.each(["day", "thing"] as const)("goes back to the button that was pressed: %s", async (at) => {
    entries = [mail(), mail({ id: "entry-2", title: "Offer" })];
    await show(at);
    await openIt("Share", 1);
    await close();
    const buttons = screen.getAllByRole("button", { name: "Share" });
    await waitFor(() => expect(buttons[1]).toHaveFocus());
  });

  it("does so after sharing too", async () => {
    await show("thing");
    await openIt();
    type("x");
    fireEvent.click(send());
    fireEvent.click(await screen.findByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Share" })).toHaveFocus());
  });
});
