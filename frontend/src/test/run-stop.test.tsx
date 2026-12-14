// useStopping: the wait for "Stopp erzwingen" belongs to one run and one
// request -- another run or a new request starts its own wait.
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { FORCE_STOP_AFTER_MS, useStopping } from "@/components/run-stop";

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("useStopping", () => {
  it("restarts the wait when the same run is stopped again", () => {
    const { result } = renderHook(() => useStopping("r1"));
    act(() => result.current.stopped("r1"));
    act(() => vi.advanceTimersByTime(10_000));
    act(() => result.current.stopped("r1"));
    act(() => vi.advanceTimersByTime(10_000));
    expect(result.current.forceable).toBe(false);
    act(() => vi.advanceTimersByTime(FORCE_STOP_AFTER_MS - 10_000));
    expect(result.current.forceable).toBe(true);
  });

  it("does not carry a forceable stop over to another run", () => {
    const { result, rerender } = renderHook(({ id }) => useStopping(id), {
      initialProps: { id: "r1" as string | null },
    });
    act(() => result.current.stopped("r1"));
    act(() => vi.advanceTimersByTime(FORCE_STOP_AFTER_MS));
    expect(result.current.forceable).toBe(true);
    rerender({ id: "r2" });
    act(() => result.current.stopped("r2"));
    expect(result.current.stopping).toBe(true);
    expect(result.current.forceable).toBe(false);
  });

  it("counts from the server's request, not from now", () => {
    const at = new Date(Date.now() - 10_000).toISOString();
    const { result } = renderHook(() => useStopping("r1", at));
    expect(result.current.stopping).toBe(true);
    act(() => vi.advanceTimersByTime(4_999));
    expect(result.current.forceable).toBe(false);
    act(() => vi.advanceTimersByTime(1));
    expect(result.current.forceable).toBe(true);
  });
});
