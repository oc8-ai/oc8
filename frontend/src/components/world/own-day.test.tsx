// "My day" at the overview's real address: the person's own appointments, mails and
// chats.
import { StrictMode } from "react";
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

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, post },
}));

const { failed: toldOfFailure } = vi.hoisted(() => ({ failed: vi.fn() }));
vi.mock("sonner", () => ({ toast: { error: toldOfFailure, success: vi.fn() } }));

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
  readAt: null,
  ...over,
});
type Page = { entries: OwnEntry[]; cursor: string | null };
const page = (entries: OwnEntry[], cursor: string | null = null): Page => ({ entries, cursor });

const HOME = process.env.TZ;
let permissions: string[];
let me: { subject: string; memberId: string };
let state: { on: boolean; own: boolean; mayCorrect: boolean; kinds: string[]; openKinds: string[] };
let sources: () => unknown;
let appointments: (asked: URLSearchParams) => unknown;
let mails: (asked: URLSearchParams) => unknown;
let chats: (asked: URLSearchParams) => unknown;
let client: QueryClient;
/** What the server says to a look: whether anything is read now. */
let reading: boolean;

beforeEach(() => {
  process.env.TZ = "Europe/Berlin";
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-27T08:00:00Z"));
  permissions = ["world:view"];
  me = { subject: "anna", memberId: "m1" };
  state = { on: true, own: true, mayCorrect: false, kinds: ["company"], openKinds: [] };
  sources = () => [source(), source({ id: "s2", feed: "mail" })];
  appointments = () => page([]);
  mails = () => page([]);
  chats = () => page([]);
  client = new QueryClient();
  reading = true;
  post
    .mockReset()
    .mockImplementation(async (path: string) =>
      path === "/world/own/look" ? { reading } : undefined,
    );
  toldOfFailure.mockReset();
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/me") return me;
    if (path === "/governance") return { callerPermissions: permissions };
    if (path === "/world/notes/mine") return { notes: [], cursor: null };
    if (path === "/world/state") return state;
    if (path === "/world/sources") return [];
    if (path === "/world/own/sources") return sources();
    if (path.startsWith("/world/own/entries?")) {
      const asked = new URLSearchParams(path.split("?")[1]);
      const kind = asked.get("kind");
      return kind === "mail" ? mails(asked) : kind === "chat" ? chats(asked) : appointments(asked);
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

async function show(address = "/overview?tab=mine", lang: "en" | "de" = "en", strict = false) {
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
  const page = (
    <QueryClientProvider client={client}>
      <LanguageProvider>
        <RouterProvider router={router as never} />
      </LanguageProvider>
    </QueryClientProvider>
  );
  const view = render(strict ? <StrictMode>{page}</StrictMode> : page);
  return { router, ...view };
}
const section = (name: string) => screen.findByRole("region", { name });

const failing = () => {
  throw new ApiError("no", 400, {});
};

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
    state = { on: false, own: true, mayCorrect: false, kinds: [], openKinds: [] };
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
    state = { on: false, own: true, mayCorrect: false, kinds: [], openKinds: [] };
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
    expect(row).toHaveTextContent("From Vera (vera@solar.de)");
    expect(row).toHaveTextContent("27 Dec 2026, 10:00");
    const out = within(row).getByRole("link", { name: /Entry m.*new tab/ });
    expect(out).toHaveAttribute("href", "https://outlook.office.com/m");
    expect(out).toHaveAttribute("target", "_blank");
    expect(out.getAttribute("rel")).toBe("noopener noreferrer");
    expect(within(row).getByRole("link", { name: "Solar21" })).toHaveAttribute(
      "href",
      "/overview/r1",
    );
  });

  it("names the place, of an online meeting only where it is", async () => {
    expect(await rowOf(mail("m", { place: "https://meet.example.com/abc?p=1" }))).toHaveTextContent(
      /· meet\.example\.comShare$/,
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
    const part = within(await section("Today"));
    const again = await part.findByRole("button", { name: "Try again" });
    fails = false;
    fireEvent.click(again);
    expect(await screen.findByText("Entry a")).toBeInTheDocument();
  });

  it.each([
    ["en", "That was too much to search through at once. Please narrow it down."],
    ["de", "Das war auf einmal zu viel zum Durchsuchen. Bitte grenze es ein."],
  ] as const)("asks for less when it took too long (%s)", async (lang, words) => {
    mails = () => {
      throw new ApiError("no", 422, { detail: { code: "too_broad" } });
    };
    await show("/overview?tab=mine", lang);
    expect(await screen.findByText(words)).toBeInTheDocument();
    expect(screen.queryByText(/could not be loaded|nicht geladen werden/)).toBeNull();
    expect(screen.getByRole("button", { name: /Try again|Erneut versuchen/ })).toBeInTheDocument();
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

describe("what is missing", () => {
  const MISSING = "Something may still be missing here.";
  const nothingSaid = () => {
    for (const text of ["Nothing planned for today.", "Nothing planned yet.", "No mails yet."]) {
      expect(screen.queryByText(text)).not.toBeInTheDocument();
    }
  };
  const counted = () => get.mock.calls.filter(([path]) => path === "/world/own/sources").length;

  it("is told when reading again failed, and asked for again", async () => {
    let filling = true;
    sources = () => [source({ state: filling ? "filling" : "live" })];
    await show();
    await screen.findByText(/still being read/);
    nothingSaid();
    filling = false;
    appointments = failing;
    await act(() => vi.advanceTimersByTimeAsync(5_100));
    const again = await screen.findByRole("button", { name: "Try again" });
    nothingSaid();
    appointments = () => page([entry("a")]);
    fireEvent.click(again);
    expect(await screen.findByText("Entry a")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();
  });

  it("is told of the mails too, which stay and are read again, not the page after", async () => {
    mails = () => page([mail("m")]);
    await show();
    await screen.findByText("Entry m");
    mails = failing;
    await act(() => client.invalidateQueries({ queryKey: ["world-map", "m1", "own", "mails"] }));
    const again = await screen.findByRole("button", { name: "Try again" });
    expect(screen.getByText("Entry m")).toBeInTheDocument();
    mails = () => page([mail("n")]);
    fireEvent.click(again);
    expect(await screen.findByText("Entry n")).toBeInTheDocument();
  });

  it("is told when the mails could not be read at all", async () => {
    mails = failing;
    await show();
    const part = within(await section("Latest mails"));
    expect(await part.findByRole("button", { name: "Try again" })).toBeInTheDocument();
    expect(part.queryByText("No mails yet.")).not.toBeInTheDocument();
  });

  it("is not known of today while there are more appointments", async () => {
    appointments = () => page([], "c1");
    await show();
    await screen.findByRole("button", { name: "Load more" });
    expect(await within(await section("Today")).findByText(MISSING)).toBeInTheDocument();
    expect(screen.queryByText("Nothing planned for today.")).not.toBeInTheDocument();
  });

  it("is not known while there are more mails", async () => {
    mails = () => page([], "c1");
    await show();
    await screen.findByRole("button", { name: "Load more" });
    expect(screen.queryByText("No mails yet.")).not.toBeInTheDocument();
  });

  it("is said when it is not known how the accounts stand, and asked again", async () => {
    sources = failing;
    await show();
    expect(await screen.findByText(/could not check your accounts/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getAllByText(MISSING).length).toBeGreaterThan(0));
    nothingSaid();
    const before = counted();
    sources = () => [source()];
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Nothing planned for today.")).toBeInTheDocument();
    expect(counted()).toBe(before + 1);
    expect(screen.queryByText(/could not check/)).not.toBeInTheDocument();
  });

  it("is not called nothing before the accounts have answered", async () => {
    sources = () => new Promise(() => undefined);
    await show();
    await section("Today");
    await act(() => vi.advanceTimersByTimeAsync(100));
    nothingSaid();
  });

  it.each([
    ["live", "not_reachable"],
    ["live", "failed"],
    ["filling", "failed"],
  ] as const)("is said of one that does not answer (%s, %s)", async (state, problem) => {
    sources = () => [source({ state, problem })];
    await show();
    expect(await screen.findByText(/does not answer right now/)).toBeInTheDocument();
    nothingSaid();
    const before = [counted(), asked().length];
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => {
      expect(counted()).toBeGreaterThan(before[0]);
      expect(asked().length).toBeGreaterThan(before[1]);
    });
    // Nothing is switched on for it, and the accounts are not read once more.
    expect(post.mock.calls).toEqual([["/world/own/look"]]);
  });

  it("of a paused one that does not answer is asked for at the account itself", async () => {
    sources = () => [source({ state: "paused", problem: "not_reachable" })];
    await show();
    await screen.findByText(/does not answer right now/);
    nothingSaid();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/world/own/sources/s1/on"));
  });

  it.each(["", "paused"])("a failed second try is told (%s)", async (state) => {
    sources = () => [
      state === "paused" ? source({ state, problem: "failed" }) : source({ problem: "failed" }),
    ];
    await show();
    await screen.findByText(/does not answer right now/);
    sources = failing;
    post.mockRejectedValue(new ApiError("no", 400, {}));
    expect(toldOfFailure).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() =>
      expect(toldOfFailure).toHaveBeenCalledWith("That did not work. Please try again."),
    );
    expect(toldOfFailure).toHaveBeenCalledTimes(1);
  });

  it("is nothing when an account is only off", async () => {
    sources = () => [source(), source({ id: "s2", feed: "mail", state: "off" })];
    await show();
    expect(await screen.findByText("Nothing planned for today.")).toBeInTheDocument();
  });
});

it("shows both parts while an account is of a kind it does not know", async () => {
  sources = () => [source({ feed: "tasks" })];
  await show();
  await screen.findByText("Nothing planned for today.");
  expect(await section("Latest mails")).toBeInTheDocument();
});

describe("a page that stays open", () => {
  const about = (kind: string) => asked().filter((one) => one.includes(`kind=${kind}`)).length;
  const hide = (hidden: boolean) =>
    vi.spyOn(document, "visibilityState", "get").mockReturnValue(hidden ? "hidden" : "visible");
  afterEach(() => vi.restoreAllMocks());

  it("is read again every five minutes, but not while nobody sees it", async () => {
    await show();
    await screen.findByText("Nothing planned for today.");
    expect([about("appointment"), about("mail")]).toEqual([1, 1]);
    await act(() => vi.advanceTimersByTimeAsync(5 * 60_000 + 100));
    expect([about("appointment"), about("mail")]).toEqual([2, 2]);
    hide(true);
    await act(() => vi.advanceTimersByTimeAsync(20 * 60_000));
    expect([about("appointment"), about("mail")]).toEqual([2, 2]);
  });

  it("is read again when the person comes back to it, once", async () => {
    await show();
    await screen.findByText("Nothing planned for today.");
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    appointments = () => page([entry("a")]);
    fireEvent.focus(window);
    expect(await screen.findByText("Entry a")).toBeInTheDocument();
    fireEvent(document, new Event("visibilitychange"));
    await act(() => vi.advanceTimersByTimeAsync(100));
    expect([about("appointment"), about("mail")]).toEqual([2, 2]);
    // On a phone only the page tells of the return.
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    fireEvent(document, new Event("visibilitychange"));
    await waitFor(() => expect([about("appointment"), about("mail")]).toEqual([3, 3]));
  });

  describe("with more than a page of mails", () => {
    const later = () => act(() => vi.advanceTimersByTimeAsync(60_000));
    /** Three pages on the screen, as a person gets them. */
    const threePages = async () => {
      const pages: Record<string, Page> = {
        c1: page([mail("b", { url: "https://x.de/b" })], "c2"),
        c2: page([mail("c", { url: "https://x.de/c" })], "c3"),
      };
      mails = async (q) => {
        // As from a server: the button is seen to load.
        await new Promise((resolve) => setTimeout(resolve, 20));
        return pages[q.get("cursor") ?? ""] ?? page([mail("a")], "c1");
      };
      const view = await show();
      for (const id of ["b", "c"]) {
        const more = await screen.findByRole("button", { name: "Load more" });
        more.focus();
        fireEvent.click(more);
        await screen.findByText(`Entry ${id}`);
        await act(() => vi.advanceTimersByTimeAsync(100));
      }
      expect(about("mail")).toBe(3);
      await later();
      return view;
    };

    it("asks only for the first again, and keeps all when it is the same", async () => {
      await threePages();
      fireEvent.focus(window);
      await act(() => vi.advanceTimersByTimeAsync(100));
      expect(about("mail")).toBe(4);
      expect(screen.getByText("Entry c")).toBeInTheDocument();
      // That counts as a reading too.
      fireEvent.focus(window);
      await act(() => vi.advanceTimersByTimeAsync(100));
      expect(about("mail")).toBe(4);
    });

    it("drops the further ones when something is new", async () => {
      await threePages();
      (document.activeElement as HTMLElement).blur();
      mails = () => page([mail("new"), mail("a")], "c9");
      fireEvent.focus(window);
      expect(await screen.findByText("Entry new")).toBeInTheDocument();
      expect(screen.queryByText("Entry c")).not.toBeInTheDocument();
      expect(about("mail")).toBe(4);
      expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();
    });

    it("drops them too when the first is now the last", async () => {
      await threePages();
      mails = () => page([mail("a")]);
      fireEvent.focus(window);
      await waitFor(() => expect(screen.queryByText("Entry c")).not.toBeInTheDocument());
      expect(screen.getByText("Entry a")).toBeInTheDocument();
    });

    it("leaves nothing behind when the page is left meanwhile", async () => {
      const { unmount } = await threePages();
      let answer: (one: Page) => void = () => undefined;
      mails = () => new Promise<Page>((resolve) => (answer = resolve));
      fireEvent.focus(window);
      unmount();
      await act(() => vi.advanceTimersByTimeAsync(100));
      await act(async () => answer(page([mail("new", { title: "Secret offer" })])));
      const kept = client.getQueryCache().getAll();
      expect(JSON.stringify(kept.map((one) => one.state.data))).not.toContain("Secret offer");
    });

    it("keeps a row that has the focus, and so all of them", async () => {
      await threePages();
      const row = screen.getByRole("link", { name: /Entry c/ });
      row.focus();
      const were = mails;
      mails = (q) => (q.has("cursor") ? were(q) : page([mail("new"), mail("a")], "c1"));
      fireEvent.focus(window);
      expect(await screen.findByText("Entry new")).toBeInTheDocument();
      expect(row).toBeInTheDocument();
      expect(row).toHaveFocus();
    });

    it("tells when that fails, and leaves the focus on the button", async () => {
      await threePages();
      const more = screen.getByRole("button", { name: "Load more" });
      more.focus();
      mails = failing;
      fireEvent.focus(window);
      expect(await screen.findByRole("button", { name: "Try again" })).toBeInTheDocument();
      expect(screen.getByText("Entry c")).toBeInTheDocument();
      expect(more).toHaveFocus();
    });

    it("does not move the focus when the button goes by itself", async () => {
      await threePages();
      (document.activeElement as HTMLElement).blur();
      mails = () => page([mail("new"), mail("a")]);
      fireEvent.focus(window);
      await screen.findByText("Entry new");
      expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
      expect(document.body).toHaveFocus();
    });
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

  it.each([
    ["answers again", { problem: "not_reachable" }, {}],
    ["has another problem", { problem: "not_reachable" }, { problem: "failed" }],
    ["was read again", { readAt: "1" }, { readAt: "2" }],
    ["is behind a new login", { account: "a@x.de" }, { account: "b@x.de" }],
  ] as const)("reads the entries anew when one %s", async (_, was, is) => {
    let now: object = was;
    sources = () => [source(now)];
    await show();
    await section("Today");
    await act(() => vi.advanceTimersByTimeAsync(100));
    const before = asked().length;
    now = is;
    appointments = () => page([entry("a")]);
    await act(() => vi.advanceTimersByTimeAsync(60_100));
    expect(await screen.findByText("Entry a")).toBeInTheDocument();
    // Once each, and not again while nothing changes.
    const after = asked().length;
    expect(after).toBeLessThanOrEqual(before + 2);
    await act(() => vi.advanceTimersByTimeAsync(60_100));
    expect(asked()).toHaveLength(after);
  });

  it("does not say nothing before the entries were read after the change", async () => {
    let filling = true;
    sources = () => [source({ state: filling ? "filling" : "live" })];
    await show();
    await screen.findByText(/still being read/);
    let answer: (one: Page) => void = () => undefined;
    appointments = () => new Promise<Page>((resolve) => (answer = resolve));
    filling = false;
    await act(() => vi.advanceTimersByTimeAsync(5_100));
    expect(screen.queryByText(/still being read/)).not.toBeInTheDocument();
    expect(screen.queryByText(/^Nothing planned/)).not.toBeInTheDocument();
    expect(within(await section("Today")).getByText("Loading…")).toBeInTheDocument();
    await act(async () => answer(page([])));
    expect(await screen.findByText("Nothing planned for today.")).toBeInTheDocument();
  });

  it("leaves what it says of an empty list while a pass is looked up", async () => {
    let readAt = "2026-12-27T07:50:00Z";
    sources = () => [source({ readAt })];
    await show();
    const said = () => [
      screen.queryByText("Nothing planned for today."),
      screen.queryByText("Nothing planned yet."),
    ];
    await screen.findByText("Nothing planned for today.");
    let answer: (one: Page) => void = () => undefined;
    appointments = () => new Promise<Page>((resolve) => (answer = resolve));
    const before = asked().length;
    readAt = "2026-12-27T08:00:00Z";
    await act(() => vi.advanceTimersByTimeAsync(60_100));
    // Asked for, and not answered yet.
    expect(asked().length).toBeGreaterThan(before);
    expect(said()).not.toContain(null);
    expect(screen.queryByText("Loading…")).not.toBeInTheDocument();
    await act(async () => answer(page([])));
    expect(said()).not.toContain(null);
  });

  it("does not say nothing while filling, however often it is read", async () => {
    let readAt = "2026-12-27T07:59:00Z";
    sources = () => [source({ state: "filling", readAt })];
    await show();
    await screen.findByText(/still being read/);
    for (const minute of ["00", "01"]) {
      readAt = `2026-12-27T08:${minute}:00Z`;
      await act(() => vi.advanceTimersByTimeAsync(5_100));
      expect(screen.getByText(/still being read/)).toBeInTheDocument();
      expect(screen.queryByText(/^Nothing planned/)).not.toBeInTheDocument();
    }
  });

  it("does not take an answer for new that was asked for before the change", async () => {
    let filling = true;
    sources = () => [source({ state: filling ? "filling" : "live" })];
    let answer: (one: Page) => void = () => undefined;
    appointments = () => new Promise<Page>((resolve) => (answer = resolve));
    await show();
    await screen.findByText(/still being read/);
    filling = false;
    await act(() => vi.advanceTimersByTimeAsync(5_100));
    const old = answer;
    appointments = () => page([entry("a")]);
    let said = false;
    const watch = new MutationObserver(() => {
      said ||= !!screen.queryByText("Nothing planned for today.");
    });
    watch.observe(document.body, { childList: true, subtree: true, characterData: true });
    await act(async () => old(page([])));
    expect(await screen.findByText("Entry a")).toBeInTheDocument();
    watch.disconnect();
    expect(said).toBe(false);
  });

  it("asks once more after a change where the entries had failed, not for ever", async () => {
    let problem: string | null = "failed";
    sources = () => [source({ problem })];
    const refused = vi.fn(failing);
    appointments = refused;
    await show();
    await screen.findAllByRole("button", { name: "Try again" });
    expect(refused).toHaveBeenCalledTimes(1);
    problem = null;
    await act(() => vi.advanceTimersByTimeAsync(60_100));
    await act(() => vi.advanceTimersByTimeAsync(1_000));
    expect(refused).toHaveBeenCalledTimes(2);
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

describe("the chats", () => {
  const LAST_NIGHT = "2026-12-27T01:14:00Z";
  const chat = (id: string, over: Partial<OwnEntry> = {}) =>
    entry(id, { kind: "chat", endsAt: null, ...over });
  const teams = (over: Partial<OwnSource> = {}) =>
    source({ id: "t1", feed: "teams", readAt: LAST_NIGHT, ...over });
  const looks = () => post.mock.calls.filter(([path]) => path === "/world/own/look").length;
  const asksOfSources = () =>
    get.mock.calls.filter(([path]) => path === "/world/own/sources").length;
  const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
  const button = async () =>
    within(await section("Chats")).findByRole("button", { name: "Refresh chats" });
  const isBusy = (one: HTMLElement) => one.getAttribute("aria-disabled") === "true";
  /** Until what was asked for when the page was opened is there, or not awaited any more. */
  const opened = async () => {
    await show();
    await button();
    await pass(100);
  };

  beforeEach(() => {
    sources = () => [source(), source({ id: "s2", feed: "mail" }), teams()];
  });

  it("are a part of their own, the latest first, with the way into Teams", async () => {
    chats = () =>
      page([chat("c", { title: "Budget", url: "https://teams.microsoft.com/l/chat/1" })]);
    await show();
    const row = await within(await section("Chats")).findByRole("listitem");
    expect(within(row).getByRole("link", { name: /Budget.*new tab/ })).toHaveAttribute(
      "href",
      "https://teams.microsoft.com/l/chat/1",
    );
    const about = asked().filter((one) => one.includes("kind=chat"));
    expect(about).toHaveLength(1);
    expect(about[0]).not.toContain("order=");
  });

  it.each([
    ["en", "No chats yet."],
    ["de", "Noch keine Chats."],
  ] as const)("say so when there are none (%s)", async (lang, text) => {
    sources = () => [teams()];
    await show(undefined, lang);
    expect(await within(await section("Chats")).findByText(text)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: /Latest mails|Neueste Mails/ })).toBeNull();
  });

  it.each([
    ["no account brings them", () => [source()]],
    [
      "the permission is missing",
      () => [source(), teams({ state: "offered", problem: "scope_missing" })],
    ],
    [
      "the account has no Teams",
      () => [source(), teams({ state: "paused", problem: "no_service" })],
    ],
  ] as const)("are not there, and nothing is called missing, where %s", async (_, are) => {
    sources = are;
    await show();
    expect(await screen.findByText("Nothing planned for today.")).toBeInTheDocument();
    await pass(200);
    expect(screen.queryByRole("region", { name: "Chats" })).not.toBeInTheDocument();
    expect(screen.queryByText(/not being read|missing/)).not.toBeInTheDocument();
    expect(asked().some((one) => one.includes("kind=chat"))).toBe(false);
  });

  describe("say from when they are", () => {
    it.each([
      ["en", "2026-12-27T07:05:00Z", /^As of 08:05$/],
      ["de", "2026-12-27T07:05:00Z", /^Stand: 08:05$/],
      ["en", "2026-12-26T01:14:00Z", /^As of 26 Dec 2026, 02:14$/],
    ] as const)("%s, %s", async (lang, readAt, text) => {
      sources = () => [teams({ readAt })];
      await show(undefined, lang);
      expect(await within(await section("Chats")).findByText(text)).toBeInTheDocument();
    });

    it("of several accounts by the oldest", async () => {
      sources = () => [teams(), teams({ id: "t2", readAt: "2026-12-27T00:30:00Z" })];
      await show();
      expect(await screen.findByText("As of 01:30")).toBeInTheDocument();
    });
  });

  describe("are asked for anew", () => {
    it("once when the page is opened, also in strict mode", async () => {
      await show(undefined, undefined, true);
      await button();
      await pass(100);
      expect(looks()).toBe(1);
    });

    it("not from the company's tab, but each time the person opens theirs", async () => {
      await show("/overview");
      const mine = await screen.findByRole("tab", { name: "My day" });
      await pass(100);
      expect(looks()).toBe(0);
      fireEvent.mouseDown(mine);
      await button();
      expect(looks()).toBe(1);
      fireEvent.mouseDown(screen.getByRole("tab", { name: "Company" }));
      await screen.findByRole("searchbox");
      fireEvent.mouseDown(screen.getByRole("tab", { name: "My day" }));
      await button();
      expect(looks()).toBe(2);
    });

    it("for the next person at the same address too", async () => {
      await opened();
      expect(looks()).toBe(1);
      me = { subject: "ben", memberId: "m2" };
      await act(() => client.refetchQueries({ queryKey: ["auth", "me"] }));
      await button();
      await pass(100);
      expect(looks()).toBe(2);
    });

    it("not when the page only draws that part anew", async () => {
      state = { ...state, on: false };
      await show();
      const before = await section("Chats");
      expect(screen.queryByRole("tab")).not.toBeInTheDocument();
      state = { ...state, on: true };
      await act(() => client.invalidateQueries());
      await screen.findByRole("tab", { name: "My day" });
      // It is another one, so the part did begin anew.
      expect(await section("Chats")).not.toBe(before);
      await pass(100);
      expect(looks()).toBe(1);
    });

    it("not by the way to the page being loaded ahead", async () => {
      const { router } = await show("/connections");
      await act(() => router.preloadRoute({ to: "/overview", search: { tab: "mine" } } as never));
      await pass(1_000);
      expect(looks()).toBe(0);
    });

    it("only once the person sees the page, and not at each return", async () => {
      const seen = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
      try {
        await show();
        await section("Today");
        await pass(100);
        expect(looks()).toBe(0);
        for (const now of ["visible", "hidden", "visible"] as const) {
          seen.mockReturnValue(now);
          fireEvent(document, new Event("visibilitychange"));
          await pass(100);
        }
        expect(looks()).toBe(1);
      } finally {
        seen.mockRestore();
      }
    });

    it("not by the time, the focus, or any reading of the page", async () => {
      await opened();
      const before = asked().length;
      await pass(16 * 60_000);
      for (let n = 0; n < 3; n++) {
        fireEvent.focus(window);
        fireEvent(document, new Event("visibilitychange"));
        await pass(11_000);
      }
      await act(() => client.invalidateQueries());
      fireEvent.offline(window);
      fireEvent.online(window);
      await pass(11_000);
      expect(asked().length).toBeGreaterThan(before);
      expect(looks()).toBe(1);
    });

    it("not a second time when the first did not get through", async () => {
      post.mockRejectedValue(new ApiError("no", 500, {}));
      await opened();
      await pass(5 * 60_000);
      expect(looks()).toBe(1);
      expect(toldOfFailure).not.toHaveBeenCalled();
      expect(screen.getByText("As of 02:14")).toBeInTheDocument();
    });

    it("once for each press, however fast, and the focus stays", async () => {
      let readAt = LAST_NIGHT;
      sources = () => [teams({ readAt })];
      await opened();
      readAt = "2026-12-27T08:00:03Z";
      await pass(5_100);
      const refresh = await button();
      expect(isBusy(refresh)).toBe(false);
      refresh.focus();
      // Before the button knows of the first.
      act(() => {
        refresh.click();
        refresh.click();
      });
      await pass(100);
      expect(looks()).toBe(2);
      expect(refresh).toHaveFocus();
      fireEvent.click(refresh);
      await pass(100);
      expect(looks()).toBe(3);
    });
  });

  describe("while they are read", () => {
    it("say so, and then are the new ones, with few questions", async () => {
      let readAt = LAST_NIGHT;
      sources = () => [teams({ readAt })];
      chats = () => page([chat("old")]);
      await opened();
      const part = within(await section("Chats"));
      const said = part.getByText("Being read …");
      expect(said.closest("[role=status]")).not.toBeNull();
      expect(isBusy(await button())).toBe(true);
      fireEvent.click(await button());
      await pass(100);
      expect(looks()).toBe(1);
      expect(part.getByText("Entry old")).toBeInTheDocument();
      const before = asksOfSources();
      const lists = asked().length;
      await pass(20_000);
      expect(asksOfSources() - before).toBeLessThanOrEqual(5);
      expect(asked()).toHaveLength(lists);
      readAt = "2026-12-27T08:00:20Z";
      chats = () => page([chat("new"), chat("old")]);
      await pass(5_100);
      expect(await part.findByText("Entry new")).toBeInTheDocument();
      expect(part.getByText("As of 09:00")).toBeInTheDocument();
      expect(part.queryByText("Being read …")).not.toBeInTheDocument();
      expect(isBusy(await button())).toBe(false);
      const after = asksOfSources();
      await pass(50_000);
      expect(asksOfSources() - after).toBeLessThanOrEqual(1);
    });

    it("are not waited for without end", async () => {
      await opened();
      await pass(3 * 60_000);
      expect(screen.queryByText("Being read …")).not.toBeInTheDocument();
      expect(screen.getByText(/takes a while/)).toBeInTheDocument();
      expect(isBusy(await button())).toBe(false);
      const before = asksOfSources();
      await pass(60_000);
      expect(asksOfSources() - before).toBeLessThanOrEqual(1);
    });

    it("say nothing of it once Teams does not answer", async () => {
      let problem: string | null = null;
      sources = () => [teams({ problem })];
      await opened();
      problem = "not_reachable";
      await pass(5_100);
      expect(screen.queryByText("Being read …")).not.toBeInTheDocument();
      expect(screen.getByText(/does not answer right now/)).toBeInTheDocument();
    });
  });

  it.each([
    ["en", "This was only just tried. Please try again in a few minutes."],
    ["de", "Das wurde gerade erst versucht. Versuch es in ein paar Minuten noch einmal."],
  ] as const)(
    "held back are not called being read, and a press says why (%s)",
    async (lang, text) => {
      reading = false;
      await show(undefined, lang);
      const part = within(await section("Chats"));
      const refresh = await part.findByRole("button", {
        name: /^(Refresh chats|Chats aktualisieren)$/,
      });
      await pass(100);
      const quiet = () => expect(part.queryByText(/^(Being read|Wird gelesen)/)).toBeNull();
      quiet();
      expect(part.queryByText(text)).not.toBeInTheDocument();
      expect(isBusy(refresh)).toBe(false);
      fireEvent.click(refresh);
      expect(await part.findByText(text)).toBeInTheDocument();
      quiet();
      const before = asksOfSources();
      await pass(50_000);
      expect(asksOfSources() - before).toBeLessThanOrEqual(1);
      await pass(3 * 60_000);
      expect(part.queryByText(text)).not.toBeInTheDocument();
    },
  );

  it("read before the page could look are the new ones, not held back", async () => {
    let readAt = LAST_NIGHT;
    sources = () => [teams({ readAt })];
    reading = false;
    await opened();
    post.mockImplementation(async () => {
      readAt = "2026-12-27T08:00:01Z";
      chats = () => page([chat("new")]);
      return { reading: true };
    });
    fireEvent.click(await button());
    expect(await screen.findByText("Entry new")).toBeInTheDocument();
    expect(screen.getByText("As of 09:00")).toBeInTheDocument();
    expect(screen.queryByText(/Being read|only just|takes a while/)).not.toBeInTheDocument();
  });

  it("of an account that did not answer are being read when they are", async () => {
    sources = () => [teams({ problem: "not_reachable" })];
    await opened();
    expect(screen.getByText("Being read …")).toBeInTheDocument();
    await pass(3 * 60_000);
    // The line on the accounts says it already.
    expect(screen.queryByText(/Being read|takes a while/)).not.toBeInTheDocument();
    expect(screen.getByText(/does not answer right now/)).toBeInTheDocument();
  });

  it("tell when a press did not get through", async () => {
    await opened();
    await pass(3 * 60_000);
    post.mockRejectedValue(new ApiError("no", 500, {}));
    fireEvent.click(await button());
    await waitFor(() => expect(toldOfFailure).toHaveBeenCalledTimes(1));
    expect(isBusy(await button())).toBe(false);
  });

  it.each(["filling", "paused"] as const)(
    "of an account that is %s cannot be asked for by a press",
    async (now) => {
      sources = () => [teams({ state: now, readAt: null })];
      await show();
      await section("Chats");
      await pass(100);
      expect(screen.queryByRole("button", { name: "Refresh chats" })).not.toBeInTheDocument();
      expect(screen.queryByText(/^As of/)).not.toBeInTheDocument();
    },
  );
});
