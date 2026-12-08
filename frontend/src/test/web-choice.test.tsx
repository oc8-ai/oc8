import { act, renderHook } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useWebChoice, WEB_CHOICE_STORAGE_KEY } from "@/lib/web-search";

// The composer's "Web" switch is on until the person turns it off. The server
// has no storage, so the first render is the default and the stored choice
// comes in after mount.

afterEach(() => {
  window.localStorage.clear();
  vi.restoreAllMocks();
});

describe("useWebChoice", () => {
  it("is on by default", () => {
    const { result } = renderHook(() => useWebChoice());
    expect(result.current[0]).toBe(true);
  });

  it("is off when the person turned it off (stored 0)", () => {
    window.localStorage.setItem(WEB_CHOICE_STORAGE_KEY, "0");
    const { result } = renderHook(() => useWebChoice());
    expect(result.current[0]).toBe(false);
  });

  it("is on for a stored 1 and for anything that is not 0", () => {
    window.localStorage.setItem(WEB_CHOICE_STORAGE_KEY, "1");
    expect(renderHook(() => useWebChoice()).result.current[0]).toBe(true);
    window.localStorage.setItem(WEB_CHOICE_STORAGE_KEY, "junk");
    expect(renderHook(() => useWebChoice()).result.current[0]).toBe(true);
  });

  it("remembers a change", () => {
    const { result } = renderHook(() => useWebChoice());
    act(() => result.current[1](false));
    expect(result.current[0]).toBe(false);
    expect(window.localStorage.getItem(WEB_CHOICE_STORAGE_KEY)).toBe("0");
    act(() => result.current[1](true));
    expect(window.localStorage.getItem(WEB_CHOICE_STORAGE_KEY)).toBe("1");
  });

  it("shows a stored off on the very first client render", () => {
    window.localStorage.setItem(WEB_CHOICE_STORAGE_KEY, "0");
    const seen: boolean[] = [];
    renderHook(() => {
      const [on] = useWebChoice();
      seen.push(on);
    });
    expect(seen[0]).toBe(false);
  });

  it("renders the default on the server and never touches storage while rendering", () => {
    window.localStorage.setItem(WEB_CHOICE_STORAGE_KEY, "0");
    const read = vi.spyOn(Storage.prototype, "getItem");
    function Probe() {
      const [on] = useWebChoice();
      return <span>{on ? "on" : "off"}</span>;
    }
    // renderToString runs no effects: what it prints is the first client render.
    expect(renderToString(<Probe />)).toContain("on");
    expect(read).not.toHaveBeenCalled();
  });
});
