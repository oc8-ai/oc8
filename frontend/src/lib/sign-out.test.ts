import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({
  endLocalSession: vi.fn(),
  hasCommunitySession: vi.fn(),
  logoutCommunity: vi.fn(),
  logoutDev: vi.fn(),
  isSomebodyElse: vi.fn(),
  signOutOnServer: vi.fn(),
  warning: vi.fn(),
}));

vi.mock("./api", () => ({
  endLocalSession: m.endLocalSession,
  hasCommunitySession: m.hasCommunitySession,
  logoutCommunity: m.logoutCommunity,
  logoutDev: m.logoutDev,
  rememberPerson: () => m.isSomebodyElse,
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
  m.isSomebodyElse.mockReturnValue(false);
  m.logoutCommunity.mockResolvedValue(undefined);
});

afterEach(() => vi.useRealTimers());

describe("signOutLocally", () => {
  it("tells the server, ends the local session, then reloads", async () => {
    await signOutLocally(t);
    const order = (fn: { mock: { invocationCallOrder: number[] } }) =>
      fn.mock.invocationCallOrder[0];
    expect(order(m.signOutOnServer)).toBeLessThan(order(m.endLocalSession));
    expect(order(m.endLocalSession)).toBeLessThan(order(m.logoutCommunity));
    expect(m.warning).not.toHaveBeenCalled();
  });

  it("when unconfirmed: the session is already ended during the notice, then it reloads", async () => {
    vi.useFakeTimers();
    m.signOutOnServer.mockResolvedValue(false);
    const done = signOutLocally(t);
    await vi.advanceTimersByTimeAsync(1000);
    // Mid-wait: marker and token are gone, the notice is up, no reload yet.
    expect(m.endLocalSession).toHaveBeenCalledTimes(1);
    expect(m.warning).toHaveBeenCalledWith(expect.stringContaining("couldn't confirm"));
    expect(m.logoutCommunity).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(5000);
    await done;
    const order = (fn: { mock: { invocationCallOrder: number[] } }) =>
      fn.mock.invocationCallOrder[0];
    expect(order(m.signOutOnServer)).toBeLessThan(order(m.endLocalSession));
    expect(order(m.endLocalSession)).toBeLessThan(order(m.warning));
    expect(order(m.warning)).toBeLessThan(order(m.logoutCommunity));
  });

  it("runs once for a double click", async () => {
    const [a, b] = [signOutLocally(t), signOutLocally(t)];
    await Promise.all([a, b]);
    expect(m.signOutOnServer).toHaveBeenCalledTimes(1);
    expect(m.logoutCommunity).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["before the server is told", true, 0],
    ["while the server is told", false, 1],
  ])("leaves alone who has signed in %s", async (_, already, told) => {
    m.isSomebodyElse.mockReturnValue(already);
    m.signOutOnServer.mockImplementation(async () => {
      m.isSomebodyElse.mockReturnValue(true);
      return false;
    });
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
    expect(m.signOutOnServer).toHaveBeenCalledTimes(told);
    expect(m.endLocalSession).not.toHaveBeenCalled();
    expect(m.logoutCommunity).not.toHaveBeenCalled();
    expect(m.warning).not.toHaveBeenCalled();
    expect(reload).toHaveBeenCalledTimes(1);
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
