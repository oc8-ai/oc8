// "My day" at the overview's real address: the person's own appointments and mails.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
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

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get },
}));

import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import type { OwnEntry, OwnSource } from "@/lib/world-own-api";
import { Route } from "@/routes/overview.index";
import { overviewSearch } from "./overview-search";

const entry = (id: string, over: Partial<OwnEntry> = {}): OwnEntry => ({
  id,
  kind: "appointment",
  title: `Entry ${id}`,
  startsAt: "2026-12-27T09:00:00Z",
  endsAt: "2026-12-27T10:00:00Z",
  allDay: false,
  place: null,
  outgoing: false,
  url: null,
  account: "anna@acme.de",
  people: [],
  things: [],
  ...over,
});
const mail = (id: string, over: Partial<OwnEntry> = {}) =>
  entry(id, { kind: "mail", endsAt: null, ...over });
const source = (over: Partial<OwnSource> = {}): OwnSource => ({
  id: "s1",
  feed: "calendar",
  account: "anna@acme.de",
  state: "live",
  problem: null,
  connectionId: "c1",
  integration: "microsoft365",
  ...over,
});
type Page = { entries: OwnEntry[]; cursor: string | null };
const page = (entries: OwnEntry[], cursor: string | null = null): Page => ({ entries, cursor });

const HOME = process.env.TZ;
let permissions: string[];
let me: { subject: string; memberId: string };
let state: { on: boolean; own: boolean; mayCorrect: boolean; kinds: string[] };
let sources: () => unknown;
let appointments: (asked: URLSearchParams) => unknown;
let mails: (asked: URLSearchParams) => unknown;
let client: QueryClient;

beforeEach(() => {
  process.env.TZ = "Europe/Berlin";
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-27T08:00:00Z"));
  permissions = ["world:view"];
  me = { subject: "anna", memberId: "m1" };
  state = { on: true, own: true, mayCorrect: false, kinds: ["company"] };
  sources = () => [source(), source({ id: "s2", feed: "mail" })];
  appointments = () => page([]);
  mails = () => page([]);
  client = new QueryClient();
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/me") return me;
    if (path === "/governance") return { callerPermissions: permissions };
    if (path === "/world/state") return state;
    if (path === "/world/sources") return [];
    if (path === "/world/own/sources") return sources();
    if (path.startsWith("/world/own/entries?")) {
      const asked = new URLSearchParams(path.split("?")[1]);
      return asked.get("kind") === "mail" ? mails(asked) : appointments(asked);
    }
    if (path.startsWith("/world/things")) {
      return { hits: [], cursor: null, more: false, silent: [], byOwnLogin: false };
    }
    throw new Error(path);
  });
});
afterEach(() => {
  vi.useRealTimers();
  process.env.TZ = HOME;
});

const asked = () =>
  get.mock.calls.map(([path]) => path as string).filter((path) => path.includes("/own/entries"));

async function show(address = "/overview?tab=mine", lang: "en" | "de" = "en") {
  window.localStorage.setItem("oc8-lang", lang);
  const root = createRootRoute({ component: () => <Outlet /> });
  const list = Route.update({
    id: "/overview/",
    path: "/overview/",
    getParentRoute: () => root,
  } as never);
  const router = createRouter({
    routeTree: root.addChildren([
      list as never,
      createRoute({ getParentRoute: () => root, path: "/overview/$refId" }),
      createRoute({ getParentRoute: () => root, path: "/connections" }),
    ]),
    history: createMemoryHistory({ initialEntries: [address] }),
  });
  const view = render(
    <QueryClientProvider client={client}>
      <LanguageProvider>
        <RouterProvider router={router as never} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  return { router, ...view };
}
const section = (name: string) => screen.findByRole("region", { name });

describe("the tab", () => {
  it("stands in the address, and only a tab there is", () => {
    expect(overviewSearch({ tab: "mine" })).toEqual({ tab: "mine" });
    expect(overviewSearch({ tab: "x" })).toEqual({});
  });

  it("is beside the company's, which comes first and asks nothing personal", async () => {
    const { router } = await show("/overview");
    const mine = await screen.findByRole("tab", { name: "My day" });
    expect(screen.getByRole("tab", { name: "Company" })).toHaveAttribute("aria-selected", "true");
    expect(asked()).toEqual([]);
    fireEvent.mouseDown(mine);
    expect(await section("Today")).toBeInTheDocument();
    await waitFor(() => expect(router.state.location.search).toEqual({ tab: "mine" }));
  });

  it("is not there for who has nothing of their own", async () => {
    state.own = false;
    await show();
    expect(await screen.findByRole("searchbox")).toBeInTheDocument();
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    expect(asked()).toEqual([]);
  });

  it("is all there is for who may see nothing of the company", async () => {
    state = { on: false, own: true, mayCorrect: false, kinds: [] };
    await show("/overview");
    expect(await section("Today")).toBeInTheDocument();
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    expect(screen.queryByRole("searchbox")).not.toBeInTheDocument();
  });

  it("is all there is without the right to the company's, whatever that has", async () => {
    permissions = ["world:manage"];
    await show("/overview");
    expect(await section("Today")).toBeInTheDocument();
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    expect(get.mock.calls.some(([path]) => path.startsWith("/world/things"))).toBe(false);
    expect(get).not.toHaveBeenCalledWith("/world/sources");
  });

  it("still leads an administrator to switch the company's on", async () => {
    permissions.push("world:manage");
    state = { on: false, own: true, mayCorrect: false, kinds: [] };
    await show("/overview");
    expect(await section("Today")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Company" }));
    expect(await screen.findByText(/not switched on yet/)).toBeInTheDocument();
  });
});

describe("the appointments", () => {
  it("are asked for by the person's own days, today and seven more", async () => {
    await show();
    await section("Today");
    const first = new URLSearchParams(
      asked()
        .find((one) => /appointment/.test(one))!
        .split("?")[1],
    );
    expect(first.get("since")).toBe("2026-12-27T00:00:00+01:00");
    expect(first.get("until")).toBe("2027-01-04T00:00:00+01:00");
  });

  it("stand under their day, the soonest first", async () => {
    appointments = () =>
      page([
        entry("a", { startsAt: "2026-12-27T07:00:00Z" }),
        entry("b"),
        entry("c", {
          allDay: true,
          startsAt: "2026-12-28T00:00:00Z",
          endsAt: "2026-12-29T00:00:00Z",
        }),
        entry("d", { startsAt: "2026-12-30T09:00:00Z", endsAt: null }),
      ]);
    await show();
    const today = within(await section("Today"));
    await waitFor(() => expect(today.getAllByRole("listitem")).toHaveLength(2));
    expect(today.getAllByRole("listitem").map((one) => one.textContent)).toEqual([
      expect.stringContaining("Entry a"),
      expect.stringContaining("Entry b"),
    ]);
    const next = within(await section("The next 7 days"));
    expect(next.getAllByRole("heading", { level: 4 }).map((one) => one.textContent)).toEqual([
      "Tomorrow",
      expect.stringMatching(/Wednesday,? 30 December/),
    ]);
    expect(next.getAllByRole("listitem")[0]).toHaveTextContent("All day");
  });

  it("come the soonest first, and the next page only on request", async () => {
    appointments = (q) =>
      q.get("cursor") === "c1"
        ? page([entry("b", { startsAt: "2026-12-29T09:00:00Z", endsAt: null })])
        : page([entry("a")], "c1");
    await show();
    const next = within(await section("The next 7 days"));
    const more = await next.findByRole("button", { name: "Load more" });
    // What is on the next page is not known yet.
    expect(next.queryByText("Nothing planned yet.")).not.toBeInTheDocument();
    const about = () => asked().filter((one) => one.includes("kind=appointment"));
    expect(about()).toHaveLength(1);
    expect(about()[0]).toContain("order=asc");
    more.focus();
    fireEvent.click(more);
    expect(await next.findByText("Entry b")).toBeInTheDocument();
    expect(screen.getByText("Entry a")).toBeInTheDocument();
    expect(about()).toHaveLength(2);
    expect(document.body).not.toHaveFocus();
  });

  it.each([
    ["en", "Today", "Nothing planned for today.", "Nothing planned yet.", "Only you see this"],
    ["de", "Heute", "Heute steht nichts an.", "Noch steht nichts an.", "Nur für dich"],
  ] as const)("an empty day is a friendly sentence (%s)", async (lang, title, day, week, only) => {
    await show("/overview?tab=mine", lang);
    expect(await within(await section(title)).findByText(day)).toBeInTheDocument();
    expect(screen.getByText(week)).toBeInTheDocument();
    expect(screen.getByText(only)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Try again|Erneut/ })).not.toBeInTheDocument();
  });

  it("follow the day when the page stays open over midnight", async () => {
    vi.setSystemTime(new Date("2026-12-27T22:59:30Z"));
    await show();
    await section("Today");
    await act(() => vi.advanceTimersByTimeAsync(61_000));
    await waitFor(() =>
      expect(asked().some((one) => one.includes("since=2026-12-28T00"))).toBe(true),
    );
  });
});

describe("a row", () => {
  const rowOf = async (one: OwnEntry) => {
    mails = () => page([one]);
    await show();
    return within(await section("Latest mails")).findByRole("listitem");
  };

  it("says who and when, and opens in a new tab", async () => {
    const row = await rowOf(
      mail("m", {
        url: "https://outlook.office.com/m",
        people: [{ name: "Vera", mail: "vera@solar.de", role: "from" }],
        things: [{ refId: "r1", name: "Solar21", kind: "company" }],
      }),
    );
    expect(row).toHaveTextContent("From Vera");
    expect(row).toHaveTextContent("27 Dec 2026, 10:00");
    const out = within(row).getByRole("link", { name: /Entry m.*new tab/ });
    expect(out).toHaveAttribute("href", "https://outlook.office.com/m");
    expect(out).toHaveAttribute("target", "_blank");
    expect(out.getAttribute("rel")).toContain("noopener");
    expect(within(row).getByRole("link", { name: "Solar21" })).toHaveAttribute(
      "href",
      "/overview/r1",
    );
  });

  it("names the place, of an online meeting only where it is", async () => {
    expect(await rowOf(mail("m", { place: "https://meet.example.com/abc?p=1" }))).toHaveTextContent(
      /· meet\.example\.com$/,
    );
  });

  it("follows nothing but a web address, and has a word for no subject", async () => {
    const row = await rowOf(mail("m", { title: " ", url: "javascript:alert(1)" }));
    expect(within(row).queryByRole("link")).not.toBeInTheDocument();
    expect(row).toHaveTextContent("(No subject)");
  });
});

describe("one part and the other", () => {
  it("does not wait for a slow one", async () => {
    appointments = () => new Promise(() => undefined);
    sources = () => new Promise(() => undefined);
    mails = () => page([mail("m")]);
    await show();
    expect(await screen.findByText("Entry m")).toBeInTheDocument();
    expect(within(await section("Today")).getByRole("status")).toHaveTextContent("Loading");
  });

  it("stays when the other fails, which can be tried again", async () => {
    let fails = true;
    appointments = () => {
      if (fails) throw new ApiError("no", 400, {});
      return page([entry("a")]);
    };
    sources = () => {
      throw new ApiError("no", 400, {});
    };
    mails = () => page([mail("m")]);
    await show();
    expect(await screen.findByText("Entry m")).toBeInTheDocument();
    const again = await screen.findByRole("button", { name: "Try again" });
    fails = false;
    fireEvent.click(again);
    expect(await screen.findByText("Entry a")).toBeInTheDocument();
  });

  it("is left out where no account brings it", async () => {
    sources = () => [source({ feed: "mail" }), source({ id: "s2", state: "off" })];
    await show();
    await section("Latest mails");
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: "Today" })).not.toBeInTheDocument(),
    );
  });
});

it("loads older mails on request", async () => {
  mails = (q) => (q.get("cursor") === "c1" ? page([mail("n")]) : page([mail("m")], "c1"));
  await show();
  fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
  expect(await screen.findByText("Entry n")).toBeInTheDocument();
  expect(screen.getByText("Entry m")).toBeInTheDocument();
});

describe("how the accounts stand", () => {
  it("says that one is still being read, and reads anew once it is done", async () => {
    let filling = true;
    sources = () => [source({ state: filling ? "filling" : "live" })];
    await show();
    expect(await screen.findByText(/still being read/)).toBeInTheDocument();
    appointments = () => page([entry("a")]);
    filling = false;
    await act(() => vi.advanceTimersByTimeAsync(5_100));
    expect(await screen.findByText("Entry a")).toBeInTheDocument();
    expect(screen.queryByText(/still being read/)).not.toBeInTheDocument();
  });

  it("leads to the connections when one is not read", async () => {
    sources = () => [source({ state: "paused", problem: "login_refused" })];
    await show();
    expect(await screen.findByRole("link", { name: "Go to Connections" })).toHaveAttribute(
      "href",
      "/connections",
    );
  });
});

describe("what stays behind", () => {
  const kept = () =>
    JSON.stringify([
      { ...window.localStorage },
      { ...window.sessionStorage },
      client
        .getQueryCache()
        .getAll()
        .map((one) => [one.queryKey, one.state.data]),
    ]);

  it("is nothing once the page is left", async () => {
    mails = () => page([mail("m", { title: "Secret offer" })]);
    const { unmount } = await show();
    await screen.findByText("Secret offer");
    expect(JSON.stringify({ ...window.localStorage, ...window.sessionStorage })).not.toContain(
      "Secret offer",
    );
    unmount();
    await act(() => vi.advanceTimersByTimeAsync(10));
    expect(kept()).not.toContain("Secret offer");
    expect(kept()).not.toContain("anna@acme.de");
  });

  it("is nothing for the next person on the same page", async () => {
    mails = () => page([mail("m", { title: "Secret offer" })]);
    await show();
    await screen.findByText("Secret offer");
    mails = () => new Promise(() => undefined);
    me = { subject: "ben", memberId: "m2" };
    await act(() => client.refetchQueries({ queryKey: ["auth", "me"] }));
    await waitFor(() => expect(screen.queryByText("Secret offer")).not.toBeInTheDocument());
    await act(() => vi.advanceTimersByTimeAsync(10));
    expect(kept()).not.toContain("Secret offer");
  });
});
