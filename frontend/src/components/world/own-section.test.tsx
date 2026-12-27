// "Only you see this" on the page of a thing: the person's own appointments and mails
// with somebody of it.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  Outlet,
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRouter,
} from "@tanstack/react-router";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, post },
}));

import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import type { OwnEntry, OwnSource } from "@/lib/world-own-api";
import { Route } from "@/routes/overview.$refId";

const R1 = "00000000-0000-4000-8000-000000000001";
const day = 24 * 60 * 60 * 1000;
const from = (ms: number) => new Date(Date.now() + ms).toISOString();
const entry = (id: string, starts: number, over: Partial<OwnEntry> = {}): OwnEntry => ({
  id,
  kind: "appointment",
  title: `Entry ${id}`,
  startsAt: from(starts),
  endsAt: from(starts + 60 * 60 * 1000),
  allDay: false,
  place: null,
  outgoing: false,
  url: null,
  account: "anna@acme.de",
  people: [],
  things: [],
  ...over,
});
const source = (over: Partial<OwnSource> = {}): OwnSource => ({
  id: "s1",
  feed: "mail",
  account: "anna@acme.de",
  state: "live",
  problem: null,
  connectionId: "c1",
  integration: "microsoft365",
  readAt: null,
  ...over,
});
const page = (entries: OwnEntry[], cursor: string | null = null) => ({ entries, cursor });
const thing = {
  refId: R1,
  kind: "company",
  name: "Solar21 GmbH",
  roles: [],
  records: [
    {
      refId: R1,
      system: "erp",
      record: "1",
      url: null,
      kind: "company",
      name: "Solar21 GmbH",
      status: null,
      statusLabel: null,
      statusLabelTranslations: {},
      isOpen: null,
      archived: false,
      dueOn: null,
      changedAt: "2026-12-03T10:00:00Z",
      facts: [],
      createdAt: null,
    },
  ],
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
};

let own: boolean;
let permissions: string[];
let sources: () => unknown;
let ahead: (asked: URLSearchParams) => unknown;
let before: (asked: URLSearchParams) => unknown;

beforeEach(() => {
  own = true;
  permissions = ["world:view"];
  sources = () => [source()];
  ahead = () => page([]);
  before = () => page([]);
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/me") return { subject: "anna", memberId: "m1" };
    if (path === "/world/own/sources") return sources();
    if (path === "/governance") return { callerPermissions: permissions };
    if (path === "/world/state") return { on: true, own, mayCorrect: false, kinds: ["company"] };
    if (path.startsWith("/world/own/entries?")) {
      const asked = new URLSearchParams(path.split("?")[1]);
      return asked.has("since") ? ahead(asked) : before(asked);
    }
    if (path.endsWith("/queries")) return { queries: [], silent: [], byOwnLogin: false };
    if (path.startsWith("/world/things/")) return thing;
    throw new Error(path);
  });
});
afterEach(() => vi.useRealTimers());

const asked = () =>
  get.mock.calls
    .map(([path]) => path as string)
    .filter((path) => path.includes("/own/entries"))
    .map((path) => new URLSearchParams(path.split("?")[1]));

async function show(lang: "en" | "de" = "en", there = true) {
  window.localStorage.setItem("oc8-lang", lang);
  const root = createRootRoute({ component: () => <Outlet /> });
  const route = Route.update({
    id: "/overview/$refId",
    path: "/overview/$refId",
    getParentRoute: () => root,
  } as never);
  const router = createRouter({
    routeTree: root.addChildren([route as never]),
    history: createMemoryHistory({ initialEntries: [`/overview/${R1}`] }),
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <LanguageProvider>
        <RouterProvider router={router as never} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  if (there) await screen.findByRole("heading", { level: 2, name: "Solar21 GmbH" });
}
const section = async (name = "Only you see this") =>
  within(await screen.findByRole("region", { name }));
const titles = (inside: Awaited<ReturnType<typeof section>>) =>
  inside.getAllByRole("listitem").map((one) => one.querySelector("p")?.textContent);

const NOTHING = "No appointments, mails or chats of yours here.";
const failing = () => {
  throw new ApiError("no", 400, {});
};

it("does not say there is nothing when it could not be read", async () => {
  ahead = failing;
  await show();
  const inside = await section();
  await inside.findByRole("button", { name: "Try again" });
  expect(inside.queryByText(NOTHING)).not.toBeInTheDocument();
});

it("says nothing about the accounts while they are read", async () => {
  await show();
  const inside = await section();
  await inside.findByText(NOTHING);
  expect(inside.queryByRole("link", { name: "Go to Connections" })).not.toBeInTheDocument();
  expect(inside.queryByRole("button")).not.toBeInTheDocument();
});

it.each([
  ["filling", null, /still being read/],
  ["paused", "login_refused", /is not being read/],
  ["paused", "not_reachable", /does not answer right now/],
] as const)(
  "says in one line that one is %s (%s), beside what is there",
  async (state, problem, text) => {
    sources = () => [source({ state, problem })];
    before = () => page([entry("past", -day)]);
    await show();
    const inside = await section();
    expect(await inside.findByText(text)).toBeInTheDocument();
    expect(await inside.findByText("Entry past")).toBeInTheDocument();
  },
);

it("does not call it nothing while one is paused, and says so once", async () => {
  sources = () => [source({ state: "paused", problem: "login_refused" })];
  await show();
  const inside = await section();
  await inside.findByText(/is not being read/);
  expect(inside.queryByText(NOTHING)).not.toBeInTheDocument();
  expect(inside.queryByText(/may still be missing/)).not.toBeInTheDocument();
});

it("is quiet about one that is only late, but does not call it nothing", async () => {
  sources = () => [source({ problem: "not_reachable" })];
  await show();
  const inside = await section();
  const line = await inside.findByText("Something may still be missing here.");
  expect(inside.queryByText(/does not answer/)).not.toBeInTheDocument();
  expect(line).toBeInTheDocument();
  sources = () => [source()];
  fireEvent.click(inside.getByRole("button", { name: "Try again" }));
  expect(await inside.findByText(NOTHING)).toBeInTheDocument();
});

it("does not call it nothing when the accounts could not be asked", async () => {
  sources = failing;
  await show();
  const inside = await section();
  expect(await inside.findByText("Something may still be missing here.")).toBeInTheDocument();
  expect(inside.queryByText(NOTHING)).not.toBeInTheDocument();
});

it("reads anew once an account was read for the first time", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  sources = () => [source({ state: "filling" })];
  await show();
  const inside = await section();
  await inside.findByText(/still being read/);
  sources = () => [source()];
  before = () => page([entry("past", -day)]);
  await act(() => vi.advanceTimersByTimeAsync(5_100));
  expect(await inside.findByText("Entry past")).toBeInTheDocument();
});

it.each([
  ["answers again", { problem: "not_reachable" }, 60_100],
  ["was read for the first time", { state: "filling" }, 5_100],
] as const)("reads anew once one %s, and says nothing before that", async (_, was, wait) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  sources = () => [source(was)];
  await show();
  const inside = await section();
  await act(() => vi.advanceTimersByTimeAsync(100));
  const were = asked().length;
  let answer: (one: ReturnType<typeof page>) => void = () => undefined;
  before = () => new Promise((resolve) => (answer = resolve));
  sources = () => [source()];
  await act(() => vi.advanceTimersByTimeAsync(wait));
  expect(asked()).toHaveLength(were + 2);
  expect(inside.queryByText(NOTHING)).not.toBeInTheDocument();
  expect(inside.getByText("Loading…")).toBeInTheDocument();
  await act(async () => answer(page([])));
  expect(await inside.findByText(NOTHING)).toBeInTheDocument();
});

it("keeps one that ended since the page was opened", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  ahead = () => page([entry("short", 60_000, { endsAt: from(120_000) })]);
  before = (q) =>
    q.has("cursor") ? page([entry("old", -9 * day)]) : page([entry("past", -day)], "c1");
  await show();
  const inside = await section();
  await inside.findByText("Entry short");
  await act(() => vi.advanceTimersByTimeAsync(10 * 60_000));
  fireEvent.click(inside.getByRole("button", { name: "Load more" }));
  await inside.findByText("Entry old");
  expect(titles(inside)).toEqual(["Entry short", "Entry past", "Entry old"]);
  expect(inside.queryByText("Coming up")).not.toBeInTheDocument();
});

it("begins anew when a cursor is no longer taken", async () => {
  let stale = true;
  before = (q) => {
    if (!q.has("cursor")) return page([entry(stale ? "past" : "fresh", -day)], stale ? "c1" : null);
    stale = false;
    throw new ApiError("no", 400, { detail: { code: "bad_cursor" } });
  };
  await show();
  const inside = await section();
  fireEvent.click(await inside.findByRole("button", { name: "Load more" }));
  expect(await inside.findByText("Entry fresh")).toBeInTheDocument();
  expect(inside.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();
});

it("has what is ahead first, the soonest on top, then mails and past ones", async () => {
  ahead = () => page([entry("soon", day), entry("later", 5 * day)]);
  before = () =>
    page([entry("mail", -day, { kind: "mail", endsAt: null }), entry("past", -2 * day)]);
  await show();
  const inside = await section();
  await waitFor(() => expect(inside.getAllByRole("listitem")).toHaveLength(4));
  expect(titles(inside)).toEqual(["Entry soon", "Entry later", "Entry mail", "Entry past"]);
  for (const one of asked()) expect(one.get("ref")).toBe(R1);
});

it("has the chats among what was, under a title that names them", async () => {
  before = () => page([entry("chat", -day, { kind: "chat", endsAt: null })]);
  await show();
  const inside = await section();
  expect(await inside.findByText("Entry chat")).toBeInTheDocument();
  expect(inside.getByText("Chat")).toHaveClass("sr-only");
  expect(inside.getByText("Mails, chats and past appointments")).toBeInTheDocument();
  expect(post).not.toHaveBeenCalled();
});

it("shows one that runs right now once", async () => {
  const runs = entry("now", -10 * 60 * 1000);
  ahead = () => page([runs]);
  before = () => page([runs, entry("past", -2 * day)]);
  await show();
  const inside = await section();
  await waitFor(() => expect(titles(inside)).toEqual(["Entry now", "Entry past"]));
});

it("shows a few that are ahead, and all on request", async () => {
  ahead = () => page([1, 2, 3, 4, 5].map((n) => entry(`n${n}`, n * day)));
  await show();
  const inside = await section();
  const more = await inside.findByRole("button", { name: "Show more" });
  expect(titles(inside)).toEqual(["Entry n1", "Entry n2", "Entry n3"]);
  more.focus();
  fireEvent.click(more);
  expect(inside.getAllByRole("listitem")).toHaveLength(5);
  expect(inside.getAllByRole("listitem")[3]).toHaveFocus();
});

it("asks for what is next first, and for more only on request", async () => {
  ahead = (q) =>
    q.get("cursor") === "c1" ? page([entry("far", 9 * day)]) : page([entry("soon", day)], "c1");
  await show();
  const inside = await section();
  await inside.findByText("Entry soon");
  const about = () => asked().filter((one) => one.has("since"));
  expect(about()).toHaveLength(1);
  expect(about()[0].get("order")).toBe("asc");
  fireEvent.click(await inside.findByRole("button", { name: "Show more" }));
  fireEvent.click(await inside.findByRole("button", { name: "Load more" }));
  expect(await inside.findByText("Entry far")).toBeInTheDocument();
  expect(about()[1].get("since")).toBe(about()[0].get("since"));
});

it("does not ask for the thing without the right to it", async () => {
  permissions = [];
  await show(undefined, false);
  expect(await screen.findByText(/can't find anything about this/)).toBeInTheDocument();
  expect(get.mock.calls.some(([path]) => path.startsWith("/world/things"))).toBe(false);
  expect(asked()).toEqual([]);
});

it("asks for the next page with the time of the first", async () => {
  before = (q) =>
    q.get("cursor") === "c1" ? page([entry("old", -9 * day)]) : page([entry("past", -day)], "c1");
  vi.useFakeTimers({ shouldAdvanceTime: true });
  await show();
  const inside = await section();
  const more = await inside.findByRole("button", { name: "Load more" });
  // Else both would be asked for in the same second.
  await act(() => vi.advanceTimersByTimeAsync(90_000));
  fireEvent.click(more);
  expect(await inside.findByText("Entry old")).toBeInTheDocument();
  const [first, second] = asked().filter((one) => one.has("until"));
  expect(second.get("until")).toBe(first.get("until"));
  expect(second.get("cursor")).toBe("c1");
});

it("does not hold up the page while it is slow", async () => {
  ahead = before = () => new Promise(() => undefined);
  await show();
  const inside = await section();
  expect(inside.getByText("Loading…")).toBeInTheDocument();
  expect(inside.queryByText(NOTHING)).not.toBeInTheDocument();
  expect(await screen.findByRole("textbox", { name: "New note" })).toBeInTheDocument();
});

it("keeps what came when the other half fails, and tries that again", async () => {
  let fails = true;
  ahead = () => {
    if (fails) throw new ApiError("no", 400, {});
    return page([entry("soon", day)]);
  };
  before = () => page([entry("past", -day)]);
  await show();
  const inside = await section();
  const again = await inside.findByRole("button", { name: "Try again" });
  expect(await inside.findByText("Entry past")).toBeInTheDocument();
  fails = false;
  fireEvent.click(again);
  expect(await inside.findByText("Entry soon")).toBeInTheDocument();
});

it.each([
  ["en", "Only you see this", "No appointments, mails or chats of yours here."],
  ["de", "Nur für dich", "Hier hast du keine Termine, Mails oder Chats."],
] as const)("says so when there is nothing, hidden or not (%s)", async (lang, name, text) => {
  await show(lang);
  expect(await (await section(name)).findByText(text)).toBeInTheDocument();
});

it("is not there, and asks nothing, for who has nothing of their own", async () => {
  own = false;
  await show();
  expect(await screen.findByRole("textbox", { name: "New note" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Only you see this" })).not.toBeInTheDocument();
  expect(asked()).toEqual([]);
});
