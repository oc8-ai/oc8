import { afterEach, describe, expect, it, vi } from "vitest";
import { haptic } from "./haptics";

function setup({ vibrate = true, reduced = false } = {}) {
  const spy = vi.fn(() => true);
  if (vibrate) vi.stubGlobal("navigator", { vibrate: spy });
  else vi.stubGlobal("navigator", {});
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query: string) => ({ matches: reduced && query.includes("reduce") })),
  );
  return spy;
}

afterEach(() => vi.unstubAllGlobals());

describe("haptic", () => {
  it("vibrates with a short pattern per kind", () => {
    const spy = setup();
    haptic("tap");
    haptic("success");
    haptic("warning");
    expect(spy.mock.calls).toEqual([[10], [[12, 40, 12]], [[20, 60, 20]]]);
  });

  it("does nothing without navigator.vibrate", () => {
    expect(() => {
      setup({ vibrate: false });
      haptic("tap");
    }).not.toThrow();
  });

  it("does nothing when reduced motion is asked for", () => {
    const spy = setup({ reduced: true });
    haptic("success");
    expect(spy).not.toHaveBeenCalled();
  });

  it("does nothing on the server", () => {
    const spy = setup();
    vi.stubGlobal("navigator", undefined);
    haptic("tap");
    expect(spy).not.toHaveBeenCalled();
  });
});
