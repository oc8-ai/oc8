import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useKeyboardOpen } from "@/hooks/use-keyboard-open";

// Whether the on-screen keyboard is open: on iOS the visual viewport is much
// shorter than the layout one; on Android the layout viewport shrinks, which
// only counts while a text field has focus.

function fakeViewport(width: number, height: number) {
  const listeners = new Set<() => void>();
  const vv = {
    width,
    height,
    offsetTop: 0,
    scale: 1,
    addEventListener: vi.fn((_t: string, fn: () => void) => listeners.add(fn)),
    removeEventListener: vi.fn((_t: string, fn: () => void) => listeners.delete(fn)),
  };
  Object.defineProperty(window, "visualViewport", { value: vv, configurable: true });
  return { vv, listeners, fire: () => listeners.forEach((fn) => fn()) };
}

let box: HTMLTextAreaElement | null = null;
function focusField() {
  box = document.createElement("textarea");
  document.body.appendChild(box);
  box.focus();
}

beforeEach(() => {
  vi.useFakeTimers();
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  box?.remove();
  box = null;
  Reflect.deleteProperty(window, "visualViewport");
});

describe("useKeyboardOpen", () => {
  it("is false on the server path: no visual viewport, no throw", () => {
    const { result } = renderHook(() => useKeyboardOpen());
    expect(result.current).toBe(false);
  });

  it("is true on iOS once the keyboard covers more than 80 px, even unfocused", () => {
    vi.spyOn(window, "innerHeight", "get").mockReturnValue(844);
    const { vv, fire } = fakeViewport(390, 844);
    const { result } = renderHook(() => useKeyboardOpen());
    vv.height = 508;
    act(() => {
      fire();
      vi.advanceTimersByTime(150);
    });
    expect(result.current).toBe(true);
    vv.height = 844;
    act(() => {
      fire();
      vi.advanceTimersByTime(150);
    });
    expect(result.current).toBe(false);
  });

  it("ignores browser chrome (a small inset) and a pinch zoom", () => {
    vi.spyOn(window, "innerHeight", "get").mockReturnValue(844);
    const { vv, fire } = fakeViewport(390, 844);
    const { result } = renderHook(() => useKeyboardOpen());
    vv.height = 790;
    act(() => {
      fire();
      vi.advanceTimersByTime(150);
    });
    expect(result.current).toBe(false);
    vv.scale = 2;
    vv.height = 400;
    act(() => {
      fire();
      vi.advanceTimersByTime(150);
    });
    expect(result.current).toBe(false);
  });

  it("is true on Android when the viewport shrinks below 75% while a field has focus", () => {
    // resizes-content: the layout viewport shrinks too, so the iOS test is blind.
    const { vv, fire } = fakeViewport(412, 900);
    vi.spyOn(window, "innerHeight", "get").mockImplementation(() => vv.height);
    const { result } = renderHook(() => useKeyboardOpen());
    focusField();
    vv.height = 560;
    act(() => {
      fire();
      vi.advanceTimersByTime(150);
    });
    expect(result.current).toBe(true);
  });

  it("does not count a shrunken viewport without a focused field (split screen)", () => {
    const { vv, fire } = fakeViewport(412, 900);
    vi.spyOn(window, "innerHeight", "get").mockImplementation(() => vv.height);
    const { result } = renderHook(() => useKeyboardOpen());
    vv.height = 560;
    act(() => {
      fire();
      vi.advanceTimersByTime(150);
    });
    expect(result.current).toBe(false);
  });

  it("settles first: no flicker while the keyboard animates", () => {
    vi.spyOn(window, "innerHeight", "get").mockReturnValue(844);
    const { vv, fire } = fakeViewport(390, 844);
    const { result } = renderHook(() => useKeyboardOpen());
    for (const h of [800, 700, 600, 508]) {
      vv.height = h;
      act(() => {
        fire();
        vi.advanceTimersByTime(30);
      });
      expect(result.current).toBe(false);
    }
    act(() => {
      vi.advanceTimersByTime(150);
    });
    expect(result.current).toBe(true);
  });

  it("stops listening on unmount", () => {
    const { listeners } = fakeViewport(390, 844);
    const { unmount } = renderHook(() => useKeyboardOpen());
    expect(listeners.size).toBeGreaterThan(0);
    unmount();
    expect(listeners.size).toBe(0);
  });
});
