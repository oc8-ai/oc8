import { renderHook } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useIsMobile } from "@/hooks/use-mobile";

function stubMatchMedia(matches: boolean) {
  vi.stubGlobal(
    "matchMedia",
    vi.fn().mockReturnValue({
      matches,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }),
  );
}

afterEach(() => vi.unstubAllGlobals());

describe("useIsMobile", () => {
  it("is true on the very first render when the phone media query matches", () => {
    stubMatchMedia(true);
    const seen: boolean[] = [];
    renderHook(() => {
      const value = useIsMobile();
      seen.push(value);
      return value;
    });
    expect(seen[0]).toBe(true);
  });

  it("is false on the first render when the query does not match", () => {
    stubMatchMedia(false);
    const { result } = renderHook(() => useIsMobile());
    expect(result.current).toBe(false);
  });

  it("renders the desktop layout on the server without touching matchMedia", () => {
    stubMatchMedia(true);
    function Probe() {
      return <span>{useIsMobile() ? "phone" : "desktop"}</span>;
    }
    expect(renderToString(<Probe />)).toContain("desktop");
    expect(window.matchMedia).not.toHaveBeenCalled();
  });
});
