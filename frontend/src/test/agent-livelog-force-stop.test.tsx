// Stopping a run from the Live Log (agent control design §3): after Stop it
// says "Wird gestoppt …", and once the run is still going 15 s later it offers
// "Stopp erzwingen", which asks the same cancel with `force`.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { getMock, postMock } = vi.hoisted(() => ({ getMock: vi.fn(), postMock: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: {
      get: (url: string) => getMock(url),
      post: (url: string, body?: unknown) => postMock(url, body),
    },
  };
});
vi.mock("sonner", () => ({ toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn() }) }));

import { LanguageProvider } from "@/lib/i18n";
import { LiveLog } from "@/routes/agents.$id";

// The server's record of a stop already asked of r1 (a reload, another viewer).
let stopRequestedAt: string | null = null;

function route(url: string) {
  if (url === "/runs/r1") {
    return Promise.resolve({
      id: "r1",
      agentId: "a1",
      state: "running",
      steps: 1,
      toolCalls: [],
      updatedAt: new Date().toISOString(),
      stopRequestedAt,
      forceRequested: false,
      stopVia: "cancel",
    });
  }
  return Promise.resolve([]);
}

function renderLiveLog() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <LanguageProvider>
      <QueryClientProvider client={qc}>
        <LiveLog agentId="a1" runId="r1" onOpenVersions={() => {}} />
      </QueryClientProvider>
    </LanguageProvider>,
  );
}

beforeEach(() => {
  stopRequestedAt = null;
  window.localStorage.setItem("oc8-lang", "de");
  getMock.mockReset();
  getMock.mockImplementation(route);
  postMock.mockReset();
  postMock.mockResolvedValue({ id: "r1", state: "running", stopping: true });
});
afterEach(() => {
  vi.useRealTimers();
  window.localStorage.removeItem("oc8-lang");
});

describe("Live Log stop", () => {
  it("says Wird gestoppt … and offers Stopp erzwingen after 15 s", async () => {
    renderLiveLog();
    const stop = await screen.findByRole("button", { name: "Stoppen" });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    await act(async () => {
      fireEvent.click(stop);
    });
    act(() => vi.advanceTimersByTime(1));
    expect(postMock).toHaveBeenCalledWith("/runs/r1/cancel", {});
    expect(screen.getByText("Wird gestoppt …")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stoppen" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Stopp erzwingen" })).toBeNull();

    act(() => vi.advanceTimersByTime(15_000));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stopp erzwingen" }));
    });
    expect(postMock).toHaveBeenLastCalledWith("/runs/r1/cancel", { force: true });
  });

  it("does not say stopping when the answer says the run has ended", async () => {
    postMock.mockResolvedValue({ id: "r1", state: "interrupted", stopping: false });
    renderLiveLog();
    const stop = await screen.findByRole("button", { name: "Stoppen" });
    await act(async () => {
      fireEvent.click(stop);
    });
    expect(screen.queryByText("Wird gestoppt …")).toBeNull();
  });

  it("keeps Wird gestoppt … after a reload, counting the wait from the request", async () => {
    stopRequestedAt = new Date(Date.now() - 5_000).toISOString();
    renderLiveLog();
    expect(await screen.findByText("Wird gestoppt …")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stoppen" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Stopp erzwingen" })).toBeNull();
  });

  it("offers Stopp erzwingen at once for a stop asked over 15 s ago", async () => {
    stopRequestedAt = new Date(Date.now() - 20_000).toISOString();
    renderLiveLog();
    fireEvent.click(await screen.findByRole("button", { name: "Stopp erzwingen" }));
    await act(async () => {});
    expect(postMock).toHaveBeenLastCalledWith("/runs/r1/cancel", { force: true });
  });
});
