// The run log of a data source or a knowledge base: one activity-feed row per
// sync or access sweep, what started it, how long it took, what it counted and
// why it failed, under a header saying when the schedule fires next.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

let lang: "en" | "de" = "en";
vi.mock("@/lib/i18n", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/i18n")>();
  return {
    ...actual,
    useT: () => (en: string, de?: string) => (lang === "de" ? (de ?? en) : en),
  };
});

const getMock = vi.fn();
vi.mock("@/lib/api", () => ({
  api: { get: (path: string) => getMock(path) },
}));

import { SyncLogView } from "@/components/knowledge/sync-log";
import {
  shouldPollRuns,
  useSyncRuns,
  type SyncRun,
  type SyncRunPage,
} from "@/lib/knowledge-connector-hooks";

const RUN: SyncRun = {
  id: "r1",
  dataSourceId: "s1",
  dataSourceName: "Website",
  kbId: "kb1",
  kbName: "Alpha",
  kind: "sync",
  trigger: "scheduled",
  status: "succeeded",
  createdAt: "2026-12-10T08:00:00Z",
  startedAt: "2026-12-10T08:00:05Z",
  finishedAt: "2026-12-10T08:01:05Z",
  durationMs: 60_000,
  counts: { fetched: 3, ingested: 2, chunks: 5 },
  error: null,
  errorOmitted: 0,
};

function page(items: SyncRun[], extra: Partial<SyncRunPage> = {}): SyncRunPage {
  return {
    items,
    totalCount: items.length,
    nextRunAt: "2026-12-16T05:00:00Z",
    nextAccessSweepAt: null,
    ...extra,
  };
}

describe("SyncLogView", () => {
  beforeEach(() => {
    lang = "en";
  });

  it("says when the schedule fires next, or that there is none", () => {
    const { rerender } = render(<SyncLogView page={page([RUN])} />);
    const at = new Date("2026-12-16T05:00:00Z").toLocaleString();
    expect(screen.getByText(`Next scheduled run: ${at}`)).toBeInTheDocument();
    rerender(<SyncLogView page={page([RUN], { nextRunAt: null })} />);
    expect(screen.getByText("No schedule")).toBeInTheDocument();
  });

  it("reads each run like an activity-feed entry", () => {
    render(
      <SyncLogView
        page={page([
          RUN,
          { ...RUN, id: "r2", trigger: "manual", durationMs: null, finishedAt: null },
        ])}
      />,
    );
    expect(screen.getByText("Schedule")).toBeInTheDocument();
    expect(screen.getByText("Manual")).toBeInTheDocument();
    expect(screen.getAllByText("succeeded")).toHaveLength(2);
    expect(screen.getByText("1m 0s")).toBeInTheDocument();
    expect(screen.getAllByText("3 found · 2 ingested · 5 chunks")).toHaveLength(2);
    expect(screen.getAllByText("Alpha")).toHaveLength(2);
  });

  it("shows a failed run's error and a partial run's warning", () => {
    render(
      <SyncLogView
        page={page([
          { ...RUN, id: "f", status: "failed", error: "401 Unauthorized", counts: {} },
          {
            ...RUN,
            id: "p",
            status: "partial",
            kind: "access_sweep",
            kbId: null,
            kbName: null,
            error: "one list unreadable",
            counts: { swept: 4 },
          },
        ])}
      />,
    );
    expect(screen.getByText("401 Unauthorized")).toHaveAttribute("data-tone", "error");
    expect(screen.getByText("one list unreadable")).toHaveAttribute("data-tone", "warning");
    expect(screen.getByText("Access check")).toBeInTheDocument();
    expect(screen.getByText("4 checked")).toBeInTheDocument();
  });

  it("counts errors, deferred and suppressed documents too", () => {
    render(
      <SyncLogView
        page={page([{ ...RUN, counts: { ingested: 1, errors: 2, deferred: 3, suppressed: 4 } }])}
      />,
    );
    expect(
      screen.getByText("1 ingested · 3 deferred · 4 suppressed · 2 errors"),
    ).toBeInTheDocument();
  });

  it("says how much of a long error was left out", () => {
    const { rerender } = render(
      <SyncLogView page={page([{ ...RUN, status: "failed", error: "boom", errorOmitted: 512 }])} />,
    );
    expect(screen.getByText("boom… (+512 more characters)")).toBeInTheDocument();
    lang = "de";
    rerender(
      <SyncLogView page={page([{ ...RUN, status: "failed", error: "boom", errorOmitted: 512 }])} />,
    );
    expect(screen.getByText("boom… (+512 weitere Zeichen)")).toBeInTheDocument();
  });

  it("names the source instead of the base on a base's log", () => {
    render(<SyncLogView page={page([RUN])} showSource />);
    expect(screen.getByText("Website")).toBeInTheDocument();
    expect(screen.queryByText("Alpha")).not.toBeInTheDocument();
  });

  it("says so when there are no runs", () => {
    render(<SyncLogView page={page([], { nextRunAt: null })} />);
    expect(screen.getByText("No runs yet.")).toBeInTheDocument();
  });

  it("loads older runs while there are more", () => {
    const onLoadMore = vi.fn();
    const { rerender } = render(
      <SyncLogView page={page([RUN], { totalCount: 30 })} onLoadMore={onLoadMore} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(onLoadMore).toHaveBeenCalled();
    rerender(<SyncLogView page={page([RUN])} onLoadMore={onLoadMore} />);
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("speaks German", () => {
    lang = "de";
    render(
      <SyncLogView
        page={page([RUN, { ...RUN, id: "r2", trigger: "manual" }], { totalCount: 5 })}
        onLoadMore={() => {}}
      />,
    );
    expect(screen.getByText("Protokoll")).toBeInTheDocument();
    expect(screen.getByText("Zeitplan")).toBeInTheDocument();
    expect(screen.getByText("Manuell")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Mehr laden" })).toBeInTheDocument();
    const at = new Date("2026-12-16T05:00:00Z").toLocaleString();
    expect(screen.getByText(`Nächster geplanter Lauf: ${at}`)).toBeInTheDocument();
  });
});

describe("useSyncRuns", () => {
  function wrapper() {
    const qc = new QueryClient();
    return ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
  }

  it("reads a source's or a base's runs, a page of 20 at a time", async () => {
    getMock.mockReset();
    getMock.mockResolvedValue(page([RUN]));
    const { result: source } = renderHook(() => useSyncRuns({ sourceId: "s1" }), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(source.current.data?.items).toHaveLength(1));
    expect(getMock).toHaveBeenCalledWith("/knowledge/sources/s1/runs?limit=20&offset=0");
    expect(source.current.hasMore).toBe(false);

    renderHook(() => useSyncRuns({ kbId: "kb1" }), { wrapper: wrapper() });
    await waitFor(() =>
      expect(getMock).toHaveBeenCalledWith("/knowledge/bases/kb1/runs?limit=20&offset=0"),
    );
  });

  it("pages on past 200 runs by offset, never by a larger limit", async () => {
    const total = 230;
    getMock.mockReset();
    getMock.mockImplementation((path: string) => {
      const params = new URLSearchParams(path.split("?")[1]);
      const limit = Number(params.get("limit"));
      const offset = Number(params.get("offset"));
      if (limit > 200) return Promise.reject(new Error("422"));
      const items = Array.from(
        { length: Math.max(0, Math.min(limit, total - offset)) },
        (_, n) => ({
          ...RUN,
          id: `r${offset + n}`,
        }),
      );
      return Promise.resolve(
        page(items, { totalCount: total, nextRunAt: offset ? null : RUN.createdAt }),
      );
    });
    const { result } = renderHook(() => useSyncRuns({ sourceId: "s1" }), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.data?.items).toHaveLength(20));
    while (result.current.hasMore) {
      const before = result.current.data?.items.length ?? 0;
      await act(() => result.current.loadMore());
      await waitFor(() => expect(result.current.data?.items.length).toBeGreaterThan(before));
    }
    expect(result.current.data?.items).toHaveLength(total);
    expect(result.current.data?.items.at(-1)?.id).toBe("r229");
    // The head of the log keeps the first page's next run.
    expect(result.current.data?.nextRunAt).toBe(RUN.createdAt);
    expect(getMock).toHaveBeenCalledWith("/knowledge/sources/s1/runs?limit=20&offset=220");
    expect(result.current.isError).toBe(false);
  });
});

describe("shouldPollRuns", () => {
  const now = Date.parse("2026-12-15T12:00:00Z");
  it("polls while a recent run is queued or running", () => {
    expect(
      shouldPollRuns([{ ...RUN, status: "running", createdAt: "2026-12-15T11:50:00Z" }], now),
    ).toBe(true);
  });
  it("stops once the only active runs are older than the stale window", () => {
    expect(
      shouldPollRuns([{ ...RUN, status: "queued", createdAt: "2026-12-15T11:40:00Z" }], now),
    ).toBe(false);
    expect(shouldPollRuns([RUN], now)).toBe(false);
  });
});
