import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({
  hasCommunitySession: vi.fn(),
  logoutCommunity: vi.fn(),
  logoutDev: vi.fn(),
  signOutOnServer: vi.fn(),
  warning: vi.fn(),
}));

vi.mock("./api", () => ({
  hasCommunitySession: m.hasCommunitySession,
  logoutCommunity: m.logoutCommunity,
  logoutDev: m.logoutDev,
  signOutOnServer: m.signOutOnServer,
}));
vi.mock("./push-notifications", () => ({
  getPushSubscriptionStatus: vi.fn().mockResolvedValue(null),
  unsubscribeFromPush: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { warning: m.warning } }));

import { signOutLocally } from "./sign-out";

const t = (en: string) => en;

beforeEach(() => {
  Object.values(m).forEach((fn) => fn.mockReset());
  m.hasCommunitySession.mockReturnValue(true);
  m.signOutOnServer.mockResolvedValue(true);
  m.logoutCommunity.mockResolvedValue(undefined);
});

afterEach(() => vi.useRealTimers());

describe("signOutLocally", () => {
  it("tells the server before it clears the local session", async () => {
    await signOutLocally(t);
    expect(m.signOutOnServer).toHaveBeenCalledTimes(1);
    expect(m.logoutCommunity).toHaveBeenCalledTimes(1);
    expect(m.signOutOnServer.mock.invocationCallOrder[0]).toBeLessThan(
      m.logoutCommunity.mock.invocationCallOrder[0],
    );
    expect(m.warning).not.toHaveBeenCalled();
  });

  it("says so when the server sign-out is not confirmed, then still signs out", async () => {
    vi.useFakeTimers();
    m.signOutOnServer.mockResolvedValue(false);
    const done = signOutLocally(t);
    await vi.advanceTimersByTimeAsync(5000);
    await done;
    expect(m.warning).toHaveBeenCalledWith(expect.stringContaining("couldn't confirm"));
    expect(m.logoutCommunity).toHaveBeenCalledTimes(1);
  });

  it("runs once for a double click", async () => {
    const [a, b] = [signOutLocally(t), signOutLocally(t)];
    await Promise.all([a, b]);
    expect(m.signOutOnServer).toHaveBeenCalledTimes(1);
    expect(m.logoutCommunity).toHaveBeenCalledTimes(1);
  });

  it("signs a dev session out without the server", async () => {
    m.hasCommunitySession.mockReturnValue(false);
    const reload = vi.fn();
    const original = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...original, reload },
    });
    try {
      await signOutLocally(t);
    } finally {
      Object.defineProperty(window, "location", { configurable: true, value: original });
    }
    expect(m.signOutOnServer).not.toHaveBeenCalled();
    expect(m.logoutDev).toHaveBeenCalledTimes(1);
    expect(reload).toHaveBeenCalledTimes(1);
  });
});
