import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import { useDirectAccessGrants } from "@/lib/direct-access-api";

const NOW = new Date("2026-12-28T12:00:00Z");
const grant = {
  id: "g1",
  sessionId: "s1",
  toolKey: "odoo",
  label: "Odoo",
  approvalId: "ap1",
  grantedAt: "",
};

function grants() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return renderHook(() => useDirectAccessGrants("s1"), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
}

describe("a chat's direct access", () => {
  beforeEach(() => vi.useFakeTimers({ now: NOW }));
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("is asked for again when the first of it ends", async () => {
    const get = vi
      .spyOn(api, "get")
      .mockResolvedValueOnce([
        { ...grant, id: "g2", expiresAt: "2026-12-29T11:00:00Z" },
        { ...grant, expiresAt: "2026-12-28T13:00:00Z" },
      ])
      .mockResolvedValue([]);
    const { result } = grants();
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(result.current.data).toHaveLength(2);
    await act(() => vi.advanceTimersByTimeAsync(59 * 60_000));
    expect(get).toHaveBeenCalledTimes(1);
    await act(() => vi.advanceTimersByTimeAsync(2 * 60_000));
    expect(get).toHaveBeenCalledTimes(2);
    expect(result.current.data).toEqual([]);
    // Nothing left to wait for.
    await act(() => vi.advanceTimersByTimeAsync(48 * 60 * 60_000));
    expect(get).toHaveBeenCalledTimes(2);
  });

  it("is not asked for again where it has no end", async () => {
    const get = vi.spyOn(api, "get").mockResolvedValue([{ ...grant, expiresAt: null }]);
    grants();
    await act(() => vi.advanceTimersByTimeAsync(48 * 60 * 60_000));
    expect(get).toHaveBeenCalledTimes(1);
  });
});
