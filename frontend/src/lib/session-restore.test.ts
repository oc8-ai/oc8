import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  API_URL,
  COMMUNITY_TOKEN_KEY,
  SIGNED_OUT_KEY,
  api,
  endLocalSession,
  logoutCommunity,
  needsSessionRestore,
  restoreSession,
  revokeAllSessions,
  setCommunityToken,
  setSessionRenewer,
  signOutOnServer,
} from "./api";

// The cookie-backed refresh: the core default for a 401 and for a start with
// no usable access token. The httpOnly remember cookie is never read here --
// the browser sends it, and every call carries the CSRF header.

const reloadMock = vi.fn();
const originalLocation = window.location;

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function jwt(exp: number): string {
  const part = (o: object) => btoa(JSON.stringify(o));
  return `${part({ alg: "none" })}.${part({ iat: exp - 3600, exp })}.sig`;
}

function stubFetch(handler: (url: string, init?: RequestInit) => Response | Promise<Response>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/auth/config")) return json(200, { ssoLogoutUrl: null });
    return handler(url, init);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const callsTo = (m: ReturnType<typeof stubFetch>, suffix: string) =>
  m.mock.calls.filter((c) => String(c[0]).endsWith(suffix));

beforeEach(() => {
  window.localStorage.clear();
  reloadMock.mockReset();
  Object.defineProperty(window, "location", {
    configurable: true,
    value: { ...originalLocation, reload: reloadMock, origin: "http://localhost" },
  });
  setSessionRenewer(null);
});

afterEach(() => {
  setSessionRenewer(null);
  vi.unstubAllGlobals();
  Object.defineProperty(window, "location", { configurable: true, value: originalLocation });
});

describe("needsSessionRestore", () => {
  it("is true with no token, and with an expired one", () => {
    expect(needsSessionRestore()).toBe(true);
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, jwt(Math.floor(Date.now() / 1000) - 10));
    expect(needsSessionRestore()).toBe(true);
  });

  it("is false with a live token, or one it cannot read", () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, jwt(Math.floor(Date.now() / 1000) + 600));
    expect(needsSessionRestore()).toBe(false);
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "opaque");
    expect(needsSessionRestore()).toBe(false);
  });
});

describe("restoreSession", () => {
  it("posts the refresh with the CSRF header and credentials and stores the token", async () => {
    const fetchMock = stubFetch(() => json(200, { token: "fresh" }));

    await expect(restoreSession()).resolves.toBe("restored");

    const [url, init] = callsTo(fetchMock, "/auth/session/refresh")[0];
    expect(String(url)).toBe(`${API_URL}/auth/session/refresh`);
    expect(init?.method).toBe("POST");
    expect(init?.credentials).toBe("include");
    const headers = init?.headers as Record<string, string>;
    expect(headers["x-oc8-auth"]).toBe("1");
    expect(headers.authorization).toBeUndefined();
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("fresh");
  });

  it.each([401, 403])("is refused on a %i and stores nothing", async (status) => {
    stubFetch(() => json(status, { detail: "no" }));
    await expect(restoreSession()).resolves.toBe("refused");
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
  });

  it("is unreachable on a 5xx or a network error, and keeps the stored token", async () => {
    const expired = jwt(Math.floor(Date.now() / 1000) - 10);
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, expired);
    stubFetch(() => json(503, {}));
    await expect(restoreSession()).resolves.toBe("unreachable");
    stubFetch(() => Promise.reject(new TypeError("offline")));
    await expect(restoreSession()).resolves.toBe("unreachable");
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe(expired);
  });

  it("drops an expired stored token when the refresh is refused", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, jwt(Math.floor(Date.now() / 1000) - 10));
    stubFetch(() => json(401, {}));
    await expect(restoreSession()).resolves.toBe("refused");
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
  });

  it("on a 404 is never asked again, not even by a later 401", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    const fetchMock = stubFetch((url) =>
      url.endsWith("/auth/session/refresh") ? json(404, {}) : json(401, {}),
    );

    await expect(restoreSession()).resolves.toBe("refused");
    await expect(restoreSession()).resolves.toBe("refused");
    await expect(api.get("/me")).rejects.toThrow("session expired");

    expect(callsTo(fetchMock, "/auth/session/refresh")).toHaveLength(1);
  });

  it("does nothing when an edition registered its own renewer", async () => {
    const fetchMock = stubFetch(() => json(200, { token: "fresh" }));
    setSessionRenewer(async () => false);
    await expect(restoreSession()).resolves.toBe("refused");
    expect(callsTo(fetchMock, "/auth/session/refresh")).toHaveLength(0);
  });
});

describe("the signed-out marker", () => {
  it("endLocalSession marks the device and drops the token at once, without a reload", () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    endLocalSession();
    expect(window.localStorage.getItem(SIGNED_OUT_KEY)).toBe("1");
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
    expect(reloadMock).not.toHaveBeenCalled();
  });

  it("is set by a local sign-out, and then no refresh is made at start or on a 401", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    const fetchMock = stubFetch(() => json(200, { token: "fresh" }));
    await logoutCommunity();
    expect(window.localStorage.getItem(SIGNED_OUT_KEY)).toBe("1");

    expect(needsSessionRestore()).toBe(false);
    await expect(restoreSession()).resolves.toBe("refused");
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "stale");
    stubFetch((url) => json(401, {}));
    await expect(api.get("/me")).rejects.toThrow("session expired");
    expect(callsTo(fetchMock, "/auth/session/refresh")).toHaveLength(0);
  });

  it("is cleared by a sign-in, not by a refresh", async () => {
    window.localStorage.setItem(SIGNED_OUT_KEY, "1");
    stubFetch(() => json(200, { token: "fresh" }));
    await restoreSession();
    expect(window.localStorage.getItem(SIGNED_OUT_KEY)).toBe("1");
    setCommunityToken("signed-in");
    expect(window.localStorage.getItem(SIGNED_OUT_KEY)).toBeNull();
  });

  it("stops the reload loop: a renewed token the API still refuses ends the cycle", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    const fetchMock = stubFetch((url) =>
      url.endsWith("/auth/session/refresh")
        ? json(200, { token: "fresh" })
        : url.endsWith("/auth/session/sign-out")
          ? new Response(null, { status: 204 })
          : json(401, {}),
    );
    await expect(api.get("/me")).rejects.toThrow("session expired");
    // The device session is ended on the server, best effort ...
    expect(callsTo(fetchMock, "/auth/session/sign-out")).toHaveLength(1);
    // ... and the next start (the reload) does not sign back in.
    expect(window.localStorage.getItem(SIGNED_OUT_KEY)).toBe("1");
    expect(needsSessionRestore()).toBe(false);
    await expect(restoreSession()).resolves.toBe("refused");
    expect(callsTo(fetchMock, "/auth/session/refresh")).toHaveLength(1);
  });
});

describe("request() on a 401 with no edition renewer", () => {
  it("refreshes through the cookie once and retries once", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    const fetchMock = stubFetch((url, init) => {
      if (url.endsWith("/auth/session/refresh")) return json(200, { token: "fresh" });
      const auth = (init?.headers as Record<string, string>).authorization;
      return auth === "Bearer fresh" ? json(200, { ok: true }) : json(401, {});
    });

    await expect(api.get("/me")).resolves.toEqual({ ok: true });
    expect(callsTo(fetchMock, "/auth/session/refresh")).toHaveLength(1);
    expect(callsTo(fetchMock, "/me")).toHaveLength(2);
  });

  it("shares one refresh across concurrent 401s", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    const fetchMock = stubFetch(async (url, init) => {
      if (url.endsWith("/auth/session/refresh")) {
        await new Promise((r) => setTimeout(r, 10));
        return json(200, { token: "fresh" });
      }
      const auth = (init?.headers as Record<string, string>).authorization;
      return auth === "Bearer fresh" ? json(200, { ok: true }) : json(401, {});
    });

    await Promise.all([api.get("/a"), api.get("/b"), api.get("/c")]);
    expect(callsTo(fetchMock, "/auth/session/refresh")).toHaveLength(1);
  });

  it("signs out when the refresh is refused", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    stubFetch(() => json(401, {}));
    await expect(api.get("/me")).rejects.toThrow("session expired");
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
    expect(reloadMock).toHaveBeenCalledTimes(1);
  });

  it("does not sign out when the refresh could not be reached (5xx)", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    stubFetch((url) => (url.endsWith("/auth/session/refresh") ? json(503, {}) : json(401, {})));
    const failure = await api.get("/me").then(
      () => null,
      (err: unknown) => err,
    );
    expect(failure).toBeInstanceOf(Error);
    expect((failure as Error).message).not.toContain("session expired");
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("old");
    expect(window.localStorage.getItem(SIGNED_OUT_KEY)).toBeNull();
    expect(reloadMock).not.toHaveBeenCalled();
  });

  it("does not sign out when the refresh hits a network error", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    stubFetch((url) => {
      if (url.endsWith("/auth/session/refresh")) throw new TypeError("network down");
      return json(401, {});
    });
    await expect(api.get("/me")).rejects.not.toThrow("session expired");
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("old");
    expect(reloadMock).not.toHaveBeenCalled();
  });

  it("signs out without looping when the retry also gets a 401", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    const fetchMock = stubFetch((url) =>
      url.endsWith("/auth/session/refresh") ? json(200, { token: "fresh" }) : json(401, {}),
    );
    await expect(api.get("/me")).rejects.toThrow("session expired");
    expect(callsTo(fetchMock, "/auth/session/refresh")).toHaveLength(1);
    expect(callsTo(fetchMock, "/me")).toHaveLength(2);
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
  });

  it("lets an edition renewer take precedence over the cookie refresh", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    const fetchMock = stubFetch((url, init) => {
      const auth = (init?.headers as Record<string, string>).authorization;
      return url.endsWith("/me") && auth === "Bearer edition"
        ? json(200, { ok: true })
        : json(401, {});
    });
    setSessionRenewer(async () => {
      window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "edition");
      return true;
    });

    await expect(api.get("/me")).resolves.toEqual({ ok: true });
    expect(callsTo(fetchMock, "/auth/session/refresh")).toHaveLength(0);
  });
});

describe("signOutOnServer", () => {
  it("posts the sign-out with the CSRF header and credentials", async () => {
    const fetchMock = stubFetch(() => new Response(null, { status: 204 }));
    await expect(signOutOnServer()).resolves.toBe(true);
    const [url, init] = callsTo(fetchMock, "/auth/session/sign-out")[0];
    expect(String(url)).toBe(`${API_URL}/auth/session/sign-out`);
    expect(init?.method).toBe("POST");
    expect(init?.credentials).toBe("include");
    expect((init?.headers as Record<string, string>)["x-oc8-auth"]).toBe("1");
  });

  it("is false when the server cannot be reached or refuses", async () => {
    stubFetch(() => Promise.reject(new TypeError("offline")));
    await expect(signOutOnServer()).resolves.toBe(false);
    stubFetch(() => json(403, {}));
    await expect(signOutOnServer()).resolves.toBe(false);
  });

  it("makes no call where an edition renews sessions or the feature is off", async () => {
    const fetchMock = stubFetch(() => new Response(null, { status: 404 }));
    await expect(signOutOnServer()).resolves.toBe(true); // learns of the 404
    await expect(signOutOnServer()).resolves.toBe(true);
    expect(callsTo(fetchMock, "/auth/session/sign-out")).toHaveLength(1);
    setSessionRenewer(async () => true);
    await expect(signOutOnServer()).resolves.toBe(true);
    expect(callsTo(fetchMock, "/auth/session/sign-out")).toHaveLength(1);
  });

  it("gives up after 3 seconds when the server hangs", async () => {
    vi.useFakeTimers();
    try {
      stubFetch(
        (_url, init) =>
          new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () => reject(new Error("aborted")));
          }),
      );
      const done = signOutOnServer();
      await vi.advanceTimersByTimeAsync(10_000);
      await expect(done).resolves.toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("revokeAllSessions", () => {
  it("posts with the bearer, the CSRF header and credentials", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "tok");
    const fetchMock = stubFetch(() => new Response(null, { status: 204 }));
    await revokeAllSessions();
    const [url, init] = callsTo(fetchMock, "/auth/sessions/revoke-all")[0];
    expect(String(url)).toBe(`${API_URL}/auth/sessions/revoke-all`);
    expect(init?.credentials).toBe("include");
    const headers = init?.headers as Record<string, string>;
    expect(headers["x-oc8-auth"]).toBe("1");
    expect(headers.authorization).toBe("Bearer tok");
  });

  it("renews a 401 like any request and retries once", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old");
    const fetchMock = stubFetch((url, init) => {
      if (url.endsWith("/auth/session/refresh")) return json(200, { token: "fresh" });
      const auth = (init?.headers as Record<string, string>).authorization;
      return auth === "Bearer fresh" ? new Response(null, { status: 204 }) : json(401, {});
    });
    await revokeAllSessions();
    expect(callsTo(fetchMock, "/auth/sessions/revoke-all")).toHaveLength(2);
  });

  it("throws an ApiError carrying the status on a refusal", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "tok");
    stubFetch(() => json(404, { detail: "kept elsewhere" }));
    await expect(revokeAllSessions()).rejects.toMatchObject({ status: 404 });
  });
});

describe("SSR", () => {
  it("needsSessionRestore is false without a window, so the server never refreshes", async () => {
    const win = globalThis.window;
    vi.stubGlobal("window", undefined);
    try {
      expect(needsSessionRestore()).toBe(false);
    } finally {
      vi.stubGlobal("window", win);
    }
  });
});
