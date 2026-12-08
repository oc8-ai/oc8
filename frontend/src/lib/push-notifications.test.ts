// The permission prompt must follow the tap directly: on iOS Safari a network
// round trip first can use up the tap's user activation.
import { afterEach, describe, expect, it, vi } from "vitest";

const get = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", () => ({ api: { get, post: vi.fn() } }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
  get.mockReset();
});

function browser(requestPermission: () => Promise<string>) {
  vi.stubGlobal("Notification", { permission: "default", requestPermission });
  vi.stubGlobal("PushManager", class {});
  Object.defineProperty(navigator, "serviceWorker", {
    configurable: true,
    value: { register: vi.fn(), ready: new Promise(() => {}) },
  });
}

describe("subscribeToPush", () => {
  it("asks for permission synchronously on the tap, before the key arrives", async () => {
    const requestPermission = vi.fn().mockResolvedValue("denied");
    browser(requestPermission);
    get.mockReturnValue(new Promise(() => {})); // the key never arrives
    const { subscribeToPush } = await import("@/lib/push-notifications");
    const done = subscribeToPush();
    expect(requestPermission).toHaveBeenCalledTimes(1);
    expect(get).not.toHaveBeenCalled();
    await expect(done).rejects.toThrow("permission-denied");
  });

  it("does not ask when the prefetched key says the server has none", async () => {
    const requestPermission = vi.fn();
    browser(requestPermission);
    get.mockResolvedValue({ publicKey: "" });
    const { prefetchVapidKey, subscribeToPush } = await import("@/lib/push-notifications");
    await prefetchVapidKey();
    await expect(subscribeToPush()).rejects.toThrow("push-not-configured");
    expect(requestPermission).not.toHaveBeenCalled();
  });

  it("reports an unconfigured server after the prompt when the key was not prefetched", async () => {
    browser(vi.fn().mockResolvedValue("granted"));
    get.mockResolvedValue({ publicKey: "" });
    const { subscribeToPush } = await import("@/lib/push-notifications");
    await expect(subscribeToPush()).rejects.toThrow("push-not-configured");
  });
});
