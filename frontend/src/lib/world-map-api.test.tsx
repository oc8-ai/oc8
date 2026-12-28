import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { get, post, remove, may } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  remove: vi.fn(),
  may: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, post, delete: remove },
}));
vi.mock("@/lib/governance-hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/governance-hooks")>()),
  useMay: () => may,
}));

import { ApiError } from "@/lib/api";
import {
  hitsOf,
  isWaiting,
  useAskWorldQuery,
  useCorrectWorld,
  useWithdrawCorrection,
  useWorldHistory,
  useWorldLinks,
  useWorldQueries,
  useWorldReaders,
  useWorldSearch,
  useWorldState,
  useWorldThing,
  useWorldThings,
  type WorldListed,
} from "./world-map-api";

const refused = (status: number, code: string, retryAfter?: number) =>
  new ApiError(code, status, { detail: { code } }, retryAfter);

const page = (ids: string[], over: Partial<WorldListed> = {}): WorldListed => ({
  hits: ids.map((refId) => ({ record: { refId } as never, systems: ["erp"] })),
  cursor: null,
  more: false,
  silent: [],
  byOwnLogin: false,
  ...over,
});

let qc: QueryClient;
let me: Record<string, unknown>;
/** The answers besides `/me`. */
let answer: (path: string) => unknown;

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={qc}>{children}</QueryClientProvider>
);
const asked = () => get.mock.calls.map(([path]) => path as string).filter((p) => p !== "/me");
const keys = () =>
  qc
    .getQueryCache()
    .getAll()
    .map((one) => one.queryKey)
    .filter(([root]) => root === "world-map");

beforeEach(() => {
  qc = new QueryClient();
  me = { subject: "anna", memberId: "m1", role: "member", kind: "operator" };
  answer = () => page([]);
  may.mockReset().mockReturnValue(true);
  post.mockReset().mockResolvedValue({});
  remove.mockReset().mockResolvedValue(undefined);
  get.mockReset().mockImplementation(async (path: string) => (path === "/me" ? me : answer(path)));
});
afterEach(() => {
  vi.useRealTimers();
});

describe("what was read", () => {
  it("is kept under the person's name, and not once it is off the screen", async () => {
    const { result, unmount } = renderHook(() => useWorldThings("company", false), { wrapper });
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(keys()).toEqual([["world-map", "m1", "things", "company", false]]);
    unmount();
    await waitFor(() => expect(keys()).toEqual([]));
  });

  it("is not asked for before it is known who asks", async () => {
    get.mockImplementation(() => new Promise(() => undefined));
    renderHook(() => [useWorldState(), useWorldThings("company", false), useWorldThing("r1")], {
      wrapper,
    });
    await act(async () => undefined);
    expect(asked()).toEqual([]);
  });
});

describe("useWorldState", () => {
  it("tells who has no right to the map only of what is their own", async () => {
    may.mockReturnValue(false);
    answer = () => ({
      on: true,
      own: true,
      mayCorrect: true,
      kinds: ["company"],
      directory: true,
    });
    const { result } = renderHook(() => useWorldState(), { wrapper });
    await waitFor(() =>
      expect(result.current.data).toEqual({
        on: false,
        own: true,
        mayCorrect: false,
        kinds: [],
        directory: false,
      }),
    );
  });

  it("asks once for everybody who needs it, also when a page is opened later", async () => {
    answer = () => ({ on: true, mayCorrect: false, kinds: ["company"] });
    const { result } = renderHook(() => useWorldState(), { wrapper });
    await waitFor(() => expect(result.current.data?.on).toBe(true));
    const later = renderHook(() => useWorldState(), { wrapper });
    expect(later.result.current.data?.on).toBe(true);
    await act(async () => undefined);
    expect(asked()).toEqual(["/world/state"]);
  });
});

describe("useWorldThings", () => {
  it("goes on with the cursor of the page before, until there is none", async () => {
    answer = (path) =>
      path.includes("cursor=c%2B1") ? page([]) : page(["a"], { cursor: "c+1", more: true });
    const { result } = renderHook(() => useWorldThings("invoice", true), { wrapper });
    await waitFor(() => expect(result.current.hasNextPage).toBe(true));
    await act(async () => void (await result.current.fetchNextPage()));
    await waitFor(() => expect(result.current.hasNextPage).toBe(false));
    expect(asked()).toEqual([
      "/world/things?kind=invoice&open=true",
      "/world/things?kind=invoice&open=true&cursor=c%2B1",
    ]);
  });

  it("starts again from the first page when the cursor is not taken", async () => {
    let first = 0;
    answer = (path) => {
      if (path.includes("cursor=")) throw refused(422, "bad_cursor");
      first += 1;
      return page([`a${first}`], { cursor: "old", more: true });
    };
    const { result } = renderHook(() => useWorldThings("order", false), { wrapper });
    await waitFor(() => expect(result.current.hasNextPage).toBe(true));
    await act(async () => void (await result.current.fetchNextPage()));
    await waitFor(() => expect(hitsOf(result.current.data)[0].record.refId).toBe("a2"));
    expect(result.current.isError).toBe(false);
    expect(first).toBe(2);
  });

  it("asks a refusal once", async () => {
    answer = () => {
      throw refused(403, "no");
    };
    const { result } = renderHook(() => useWorldThings("order", false), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(asked()).toHaveLength(1);
  });

  it("lists a thing once when it moved from one page to the next", () => {
    const data = { pages: [page(["a", "b"]), page(["b", "c"])], pageParams: [] };
    expect(hitsOf(data).map((hit) => hit.record.refId)).toEqual(["a", "b", "c"]);
  });
});

describe("too many questions", () => {
  it("waits as long as it is told, says so, and goes on by itself", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let busy = true;
    answer = () => {
      if (busy) throw refused(429, "too_many_queries", 7);
      return page(["a"]);
    };
    const { result } = renderHook(() => useWorldSearch("solar"), { wrapper });
    await waitFor(() => expect(isWaiting(result.current)).toBe(true));
    busy = false;
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(asked()).toHaveLength(1);
    await act(() => vi.advanceTimersByTimeAsync(2_500));
    expect(result.current.data?.hits).toHaveLength(1);
    expect(isWaiting(result.current)).toBe(false);
  });

  it("gives up in the end", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer = () => {
      throw refused(429, "too_many_queries", 1);
    };
    const { result } = renderHook(() => useWorldSearch("solar"), { wrapper });
    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(result.current.isError).toBe(true);
    expect(isWaiting(result.current)).toBe(false);
  });
});

describe("useWorldSearch", () => {
  it("asks for the word as it is, and for one kind if there is one", async () => {
    const { rerender } = renderHook(({ kind }) => useWorldSearch("a&b ß", { kind, limit: 5 }), {
      wrapper,
      initialProps: { kind: undefined as string | undefined },
    });
    await waitFor(() => expect(asked()).toEqual(["/world/search?q=a%26b+%C3%9F&limit=5"]));
    rerender({ kind: "ticket" });
    await waitFor(() =>
      expect(asked()[1]).toBe("/world/search?q=a%26b+%C3%9F&kinds=ticket&limit=5"),
    );
  });

  it("asks nothing without a word", async () => {
    renderHook(() => useWorldSearch(""), { wrapper });
    await waitFor(() => expect(get).toHaveBeenCalledWith("/me"));
    await act(async () => undefined);
    expect(asked()).toEqual([]);
  });
});

describe("a thing", () => {
  it("is read by its address, with its questions and readers", async () => {
    renderHook(() => [useWorldThing("r1"), useWorldQueries("r1"), useWorldReaders("r1", true)], {
      wrapper,
    });
    await waitFor(() =>
      expect(asked().sort()).toEqual([
        "/world/things/r1",
        "/world/things/r1/queries",
        "/world/things/r1/readers",
      ]),
    );
  });

  it("goes on with its links and its history where the thing ended, once asked to", async () => {
    answer = () => ({ links: [], lines: [], cursor: null, silent: [], byOwnLogin: false });
    const { rerender } = renderHook(
      ({ enabled }) => [
        useWorldLinks("r1", "invoice", "l1", enabled),
        useWorldHistory("r1", "h1", enabled),
      ],
      { wrapper, initialProps: { enabled: false } },
    );
    await waitFor(() => expect(get).toHaveBeenCalledWith("/me"));
    expect(asked()).toEqual([]);
    rerender({ enabled: true });
    await waitFor(() =>
      expect(asked()).toEqual([
        "/world/things/r1/links?kind=invoice&cursor=l1",
        "/world/things/r1/history?cursor=h1",
      ]),
    );
  });

  it("is read anew when its cursor is not taken", async () => {
    answer = (path) => {
      if (path.includes("cursor=")) throw refused(422, "bad_cursor");
      return { refId: "r1" };
    };
    renderHook(() => [useWorldThing("r1"), useWorldHistory("r1", "h1", true)], { wrapper });
    await waitFor(() =>
      expect(asked().filter((path) => path === "/world/things/r1")).toHaveLength(2),
    );
  });

  it("is read anew after a correction and after one is taken back", async () => {
    answer = () => ({ refId: "r1" });
    const { result } = renderHook(
      () => ({ thing: useWorldThing("r1"), fix: useCorrectWorld(), undo: useWithdrawCorrection() }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.thing.data).toBeDefined());
    await act(() => result.current.fix.mutateAsync({ a: "r1", b: "r2", verdict: "different" }));
    expect(post).toHaveBeenCalledWith("/world/corrections", {
      a: "r1",
      b: "r2",
      verdict: "different",
    });
    await waitFor(() => expect(asked()).toHaveLength(2));
    await act(() => result.current.undo.mutateAsync({ a: "r1", b: "r2" }));
    expect(remove).toHaveBeenCalledWith("/world/corrections?a=r1&b=r2");
    await waitFor(() => expect(asked()).toHaveLength(3));
  });

  it("answers a question without keeping the answer", async () => {
    const { result, unmount } = renderHook(() => useAskWorldQuery("r1"), { wrapper });
    await act(() => result.current.mutateAsync("open_invoices"));
    expect(post).toHaveBeenCalledWith("/world/things/r1/queries/open_invoices");
    unmount();
    await waitFor(() => expect(qc.getMutationCache().getAll()).toEqual([]));
  });
});
