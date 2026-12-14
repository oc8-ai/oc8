import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  API_URL,
  ApiError,
  COMMUNITY_TOKEN_KEY,
  api,
  getToken,
  hasCommunitySession,
  ATTACHMENT_ACCEPT,
  isAllowedAttachment,
  endLocalSession,
  logoutCommunity,
  logoutDev,
  setCommunityToken,
  setSessionRenewer,
  setTokenStore,
  type TokenStore,
} from "./api";

// What a 401 does to the session. With no renewer set, `request()` signs out
// at once, exactly as before the seam existed. With one set, it asks the
// renewer first, shares that one attempt across every request that hit the
// 401 at the same moment, and retries each request once with the new token.

const reloadMock = vi.fn();
const hrefSets: string[] = [];
const originalLocation = window.location;

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function authHeader(call: unknown[]): string | undefined {
  const init = call[1] as RequestInit | undefined;
  return (init?.headers as Record<string, string> | undefined)?.authorization;
}

/** Answers `/auth/config` (hit by `logoutCommunity`) with `ssoLogoutUrl`
 *  (none by default), and every other route through `handler`. */
function stubFetch(
  handler: (url: string, init?: RequestInit) => Response | Promise<Response>,
  ssoLogoutUrl: string | null = null,
) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/auth/config")) return json(200, { ssoLogoutUrl });
    return handler(url, init);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function apiCalls(fetchMock: ReturnType<typeof stubFetch>) {
  return fetchMock.mock.calls.filter((c) => !String(c[0]).endsWith("/auth/config"));
}

beforeEach(() => {
  window.localStorage.clear();
  window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "old-token");
  reloadMock.mockReset();
  hrefSets.length = 0;
  // jsdom's `location.reload` is not configurable -- replace the object.
  const location = { ...originalLocation, reload: reloadMock, origin: "http://localhost" };
  Object.defineProperty(location, "href", {
    configurable: true,
    get: () => hrefSets.at(-1) ?? "http://localhost/",
    set: (value: string) => hrefSets.push(value),
  });
  Object.defineProperty(window, "location", { configurable: true, value: location });
});

afterEach(() => {
  setSessionRenewer(null);
  setTokenStore(null);
  vi.unstubAllGlobals();
  Object.defineProperty(window, "location", { configurable: true, value: originalLocation });
});

describe("request() on a 401", () => {
  it("signs out when no renewer is set and the cookie refresh is refused", async () => {
    const fetchMock = stubFetch(() => json(401, { detail: "expired" }));

    await expect(api.get("/me")).rejects.toThrow("session expired");

    // The request, then the core default's cookie refresh (see session-restore.test.ts).
    expect(apiCalls(fetchMock).map((c) => String(c[0]))).toEqual([
      `${API_URL}/me`,
      `${API_URL}/auth/session/refresh`,
    ]);
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
    expect(reloadMock).toHaveBeenCalledTimes(1);
  });

  it("retries once with the renewed token and does not sign out", async () => {
    const fetchMock = stubFetch((_url, init) => {
      const auth = (init?.headers as Record<string, string>).authorization;
      return auth === "Bearer new-token"
        ? json(200, { ok: true })
        : json(401, { detail: "expired" });
    });
    const renewer = vi.fn(async () => {
      window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "new-token");
      return true;
    });
    setSessionRenewer(renewer);

    await expect(api.get<{ ok: boolean }>("/me")).resolves.toEqual({ ok: true });

    expect(renewer).toHaveBeenCalledTimes(1);
    const calls = apiCalls(fetchMock);
    expect(calls).toHaveLength(2);
    expect(authHeader(calls[0])).toBe("Bearer old-token");
    expect(authHeader(calls[1])).toBe("Bearer new-token");
    expect(String(calls[1][0])).toBe(`${API_URL}/me`);
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("new-token");
    expect(reloadMock).not.toHaveBeenCalled();
  });

  it("keeps the method and body on the retry", async () => {
    const fetchMock = stubFetch((_url, init) => {
      const auth = (init?.headers as Record<string, string>).authorization;
      return auth === "Bearer new-token" ? json(200, { ok: true }) : json(401, {});
    });
    setSessionRenewer(async () => {
      window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "new-token");
      return true;
    });

    await api.post("/things", { name: "x" });

    const retry = apiCalls(fetchMock)[1][1] as RequestInit;
    expect(retry.method).toBe("POST");
    expect(retry.body).toBe(JSON.stringify({ name: "x" }));
  });

  it("signs out when the renewer resolves false", async () => {
    const fetchMock = stubFetch(() => json(401, { detail: "expired" }));
    const renewer = vi.fn(async () => false);
    setSessionRenewer(renewer);

    await expect(api.get("/me")).rejects.toThrow("session expired");

    expect(renewer).toHaveBeenCalledTimes(1);
    expect(apiCalls(fetchMock)).toHaveLength(1);
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
    expect(reloadMock).toHaveBeenCalledTimes(1);
  });

  it("signs out when the renewer throws", async () => {
    stubFetch(() => json(401, { detail: "expired" }));
    setSessionRenewer(async () => {
      throw new Error("network down");
    });

    await expect(api.get("/me")).rejects.toThrow("session expired");

    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
    expect(reloadMock).toHaveBeenCalledTimes(1);
  });

  it("shares one renewal across concurrent 401s and retries each request", async () => {
    const fetchMock = stubFetch((_url, init) => {
      const auth = (init?.headers as Record<string, string>).authorization;
      return auth === "Bearer new-token"
        ? json(200, { ok: true })
        : json(401, { detail: "expired" });
    });
    let release!: () => void;
    const gate = new Promise<void>((resolve) => (release = resolve));
    const renewer = vi.fn(async () => {
      await gate;
      window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "new-token");
      return true;
    });
    setSessionRenewer(renewer);

    const pending = Promise.all([1, 2, 3, 4, 5].map((n) => api.get(`/things/${n}`)));
    // Let every first attempt come back 401 and queue on the renewal.
    await vi.waitFor(() => expect(apiCalls(fetchMock)).toHaveLength(5));
    release();

    await expect(pending).resolves.toHaveLength(5);
    expect(renewer).toHaveBeenCalledTimes(1);
    const retries = apiCalls(fetchMock).slice(5);
    expect(retries).toHaveLength(5);
    expect(retries.every((c) => authHeader(c) === "Bearer new-token")).toBe(true);
    expect(reloadMock).not.toHaveBeenCalled();
  });

  it("retries a late 401 with the already renewed token instead of renewing again", async () => {
    // A request sent with the old token comes back 401 only after another
    // request has already renewed the session.
    let releaseSlow!: () => void;
    const slow = new Promise<void>((resolve) => (releaseSlow = resolve));
    stubFetch(async (url, init) => {
      const auth = (init?.headers as Record<string, string>).authorization;
      if (auth === "Bearer new-token") return json(200, { url });
      if (url.endsWith("/slow")) await slow;
      return json(401, {});
    });
    const renewer = vi.fn(async () => {
      window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "new-token");
      return true;
    });
    setSessionRenewer(renewer);

    const late = api.get("/slow");
    await api.get("/fast");
    releaseSlow();

    await expect(late).resolves.toEqual({ url: `${API_URL}/slow` });
    expect(renewer).toHaveBeenCalledTimes(1);
    expect(reloadMock).not.toHaveBeenCalled();
  });

  it("signs out when the renewer reports success but the token is unchanged", async () => {
    const fetchMock = stubFetch(() => json(401, {}));
    setSessionRenewer(async () => true);

    await expect(api.get("/me")).rejects.toThrow("session expired");

    expect(apiCalls(fetchMock)).toHaveLength(1);
    expect(reloadMock).toHaveBeenCalledTimes(1);
  });

  it("asks the renewer again for a later, separate 401", async () => {
    let valid = "new-token";
    stubFetch((_url, init) => {
      const auth = (init?.headers as Record<string, string>).authorization;
      return auth === `Bearer ${valid}` ? json(200, {}) : json(401, {});
    });
    let n = 0;
    const renewer = vi.fn(async () => {
      n += 1;
      window.localStorage.setItem(COMMUNITY_TOKEN_KEY, `token-${n}`);
      valid = `token-${n}`;
      return true;
    });
    setSessionRenewer(renewer);

    await api.get("/a");
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "stale");
    await api.get("/b");

    expect(renewer).toHaveBeenCalledTimes(2);
  });

  it("signs out once when concurrent requests cannot be renewed", async () => {
    // Without a shared sign-out, the first request clears the token and
    // awaits `/auth/config`; the rest then see no community session, take the
    // dev branch and reload, cancelling the SSO logout redirect.
    const fetchMock = stubFetch(() => json(401, {}), "https://idp.example/logout");
    let release!: () => void;
    const gate = new Promise<void>((resolve) => (release = resolve));
    const renewer = vi.fn(async () => {
      await gate;
      return false;
    });
    setSessionRenewer(renewer);

    const pending = Promise.allSettled([1, 2, 3, 4, 5].map((n) => api.get(`/things/${n}`)));
    await vi.waitFor(() => expect(apiCalls(fetchMock)).toHaveLength(5));
    release();
    const results = await pending;

    expect(results.every((r) => r.status === "rejected")).toBe(true);
    expect(renewer).toHaveBeenCalledTimes(1);
    const configCalls = fetchMock.mock.calls.filter((c) => String(c[0]).endsWith("/auth/config"));
    expect(configCalls).toHaveLength(1);
    expect(hrefSets).toHaveLength(1);
    expect(hrefSets[0]).toContain("https://idp.example/logout?post_logout_redirect_uri=");
    expect(reloadMock).not.toHaveBeenCalled();
  });

  it("signs out when a late 401 is retried with the renewed token and refused again", async () => {
    let releaseSlow!: () => void;
    const slow = new Promise<void>((resolve) => (releaseSlow = resolve));
    const fetchMock = stubFetch(async (url, init) => {
      const auth = (init?.headers as Record<string, string>).authorization;
      if (url.endsWith("/slow")) {
        if (auth === "Bearer old-token") await slow;
        return json(401, {});
      }
      return auth === "Bearer new-token" ? json(200, {}) : json(401, {});
    });
    const renewer = vi.fn(async () => {
      window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "new-token");
      return true;
    });
    setSessionRenewer(renewer);

    const late = api.get("/slow");
    await api.get("/fast");
    releaseSlow();

    await expect(late).rejects.toThrow("session expired");
    expect(renewer).toHaveBeenCalledTimes(1);
    expect(apiCalls(fetchMock).filter((c) => String(c[0]).endsWith("/slow"))).toHaveLength(2);
    expect(reloadMock).toHaveBeenCalledTimes(1);
  });

  it("signs out without looping when the retry also gets a 401", async () => {
    const fetchMock = stubFetch(() => json(401, { detail: "expired" }));
    const renewer = vi.fn(async () => {
      window.localStorage.setItem(COMMUNITY_TOKEN_KEY, "new-token");
      return true;
    });
    setSessionRenewer(renewer);

    await expect(api.get("/me")).rejects.toThrow("session expired");

    expect(renewer).toHaveBeenCalledTimes(1);
    expect(apiCalls(fetchMock)).toHaveLength(2);
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
    expect(reloadMock).toHaveBeenCalledTimes(1);
  });
});

describe("request() on a refusal", () => {
  it("shows the first message of a validation detail list, not the raw JSON", async () => {
    stubFetch(() =>
      json(422, {
        detail: [
          { loc: ["body", "values", "selection"], msg: "select at least one item", type: "x" },
          { loc: ["body"], msg: "second", type: "x" },
        ],
      }),
    );
    await expect(api.post("/capas/c/setup", {})).rejects.toThrow(/^select at least one item$/);
  });

  it("keeps a string detail as it is", async () => {
    stubFetch(() => json(400, { detail: "This source can't be browsed." }));
    await expect(api.post("/x", {})).rejects.toThrow("This source can't be browsed.");
  });

  it("carries a Retry-After in seconds", async () => {
    const refused = (retryAfter: string) => () =>
      new Response(JSON.stringify({ detail: { error: "too_many_reads" } }), {
        status: 429,
        headers: { "content-type": "application/json", "retry-after": retryAfter },
      });
    stubFetch(refused("23"));
    const err = await api.post("/x", {}).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).retryAfter).toBe(23);
    for (const garbage of ["Wed, 21 Oct 2015 07:28:00 GMT", "soon", "-3", "1.5", ""]) {
      stubFetch(refused(garbage));
      const other = await api.post("/x", {}).catch((e: unknown) => e);
      expect((other as ApiError).retryAfter).toBeUndefined();
    }
  });
});

describe("where the access token is kept", () => {
  function memoryStore(initial: string | null): TokenStore & { value: string | null } {
    const store = {
      value: initial,
      get: () => store.value,
      set: (token: string) => {
        store.value = token;
      },
      clear: () => {
        store.value = null;
      },
    };
    return store;
  }

  it("keeps it under the community key in localStorage by default", async () => {
    const fetchMock = stubFetch(() => json(200, { ok: true }));

    await api.get("/me");

    expect(authHeader(apiCalls(fetchMock)[0])).toBe("Bearer old-token");
    expect(hasCommunitySession()).toBe(true);
    setCommunityToken("next-token");
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("next-token");
    await logoutCommunity();
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
    expect(hasCommunitySession()).toBe(false);
  });

  it("sends the token from a store an edition sets and leaves localStorage alone", async () => {
    window.localStorage.clear();
    const store = memoryStore("memory-token");
    setTokenStore(store);
    const fetchMock = stubFetch(() => json(200, { ok: true }));

    await api.get("/me");
    await expect(getToken()).resolves.toBe("memory-token");
    expect(hasCommunitySession()).toBe(true);
    setCommunityToken("signed-in-token");

    expect(authHeader(apiCalls(fetchMock)[0])).toBe("Bearer memory-token");
    expect(store.value).toBe("signed-in-token");
    expect(window.localStorage.length).toBe(0);
  });

  it("ignores a token in localStorage while an edition's store is set", async () => {
    setTokenStore(memoryStore(null));

    expect(hasCommunitySession()).toBe(false);
    await expect(getToken()).rejects.toThrow("not signed in");
  });

  it("clears the edition's store on sign-out, not localStorage", async () => {
    const store = memoryStore("memory-token");
    setTokenStore(store);
    stubFetch(() => json(401, { detail: "expired" }));

    await expect(api.get("/me")).rejects.toThrow("session expired");

    expect(store.value).toBeNull();
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("old-token");
  });

  it("goes back to localStorage when the store is reset", async () => {
    setTokenStore(memoryStore("memory-token"));
    setTokenStore(null);

    await expect(getToken()).resolves.toBe("old-token");
  });
});

describe("what a sign-out leaves on this device", () => {
  // On a shared browser the next person must not be offered the last one's
  // unpublished flow edits.
  const keep = () => {
    window.localStorage.setItem("oc8-flow-draft-t1-u1-new", "{}");
    window.localStorage.setItem("oc8-flow-draft-t2-u2-f1", "{}");
    window.localStorage.setItem("oc8-sidebar-collapsed", "1");
  };
  const drafts = () =>
    Object.keys(window.localStorage).filter((k) => k.startsWith("oc8-flow-draft-"));

  it.each([
    ["a community sign-out", () => endLocalSession()],
    ["a dev sign-out", () => logoutDev()],
  ])("forgets every kept flow draft on %s", (_, signOut) => {
    keep();
    signOut();
    expect(drafts()).toEqual([]);
    expect(window.localStorage.getItem("oc8-sidebar-collapsed")).toBe("1");
  });
});

describe("renewing a session that is in use", () => {
  function jwtWith(iat: number, exp: number): string {
    const b64 = (o: unknown) =>
      btoa(JSON.stringify(o)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    return `${b64({ alg: "HS256" })}.${b64({ iat, exp })}.sig`;
  }
  const now = () => Math.floor(Date.now() / 1000);
  const renewCalls = (f: ReturnType<typeof stubFetch>) =>
    f.mock.calls.filter((c) => String(c[0]).endsWith("/auth/session/renew"));

  it("swaps a token past half its life for a fresh one after a request", async () => {
    const aging = jwtWith(now() - 2400, now() + 1200);
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, aging);
    const fetchMock = stubFetch((url) =>
      url.endsWith("/auth/session/renew") ? json(200, { token: "fresh" }) : json(200, {}),
    );

    await api.get("/me");

    await vi.waitFor(() => expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("fresh"));
    expect(authHeader(renewCalls(fetchMock)[0])).toBe(`Bearer ${aging}`);
  });

  it("leaves a young token alone", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, jwtWith(now() - 60, now() + 3540));
    const fetchMock = stubFetch(() => json(200, {}));

    await api.get("/me");
    await new Promise((r) => setTimeout(r, 0));

    expect(renewCalls(fetchMock)).toHaveLength(0);
  });

  it("asks once for a burst of requests", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, jwtWith(now() - 2400, now() + 1200));
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    const fetchMock = stubFetch(async (url) => {
      if (!url.endsWith("/auth/session/renew")) return json(200, {});
      await gate;
      return json(200, { token: "fresh" });
    });

    await Promise.all([api.get("/a"), api.get("/b"), api.get("/c")]);
    release();

    await vi.waitFor(() => expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("fresh"));
    expect(renewCalls(fetchMock)).toHaveLength(1);
  });

  it("stops asking where the server does not renew sessions", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, jwtWith(now() - 2400, now() + 1200));
    const fetchMock = stubFetch((url) =>
      url.endsWith("/auth/session/renew") ? json(404, {}) : json(200, {}),
    );

    await api.get("/a");
    await vi.waitFor(() => expect(renewCalls(fetchMock)).toHaveLength(1));
    await api.get("/b");
    await new Promise((r) => setTimeout(r, 0));

    expect(renewCalls(fetchMock)).toHaveLength(1);
  });
});

describe("chat attachment types", () => {
  it("accepts a PowerPoint deck, by its type or by its name", () => {
    const pptx = "application/vnd.openxmlformats-officedocument.presentationml.presentation";
    expect(isAllowedAttachment({ name: "Q3.pptx", type: pptx })).toBe(true);
    expect(isAllowedAttachment({ name: "Q3.pptx", type: "" })).toBe(true);
    expect(isAllowedAttachment({ name: "Q3.pptx", type: "application/octet-stream" })).toBe(true);
  });

  it("accepts audio files, by their type or by their name", () => {
    expect(isAllowedAttachment({ name: "memo.m4a", type: "audio/x-m4a" })).toBe(true);
    expect(isAllowedAttachment({ name: "call.mp3", type: "audio/mpeg" })).toBe(true);
    expect(isAllowedAttachment({ name: "note.ogg", type: "audio/ogg" })).toBe(true);
    expect(isAllowedAttachment({ name: "take.wav", type: "audio/wav" })).toBe(true);
    expect(isAllowedAttachment({ name: "take.flac", type: "" })).toBe(true);
    expect(isAllowedAttachment({ name: "memo.m4a", type: "application/octet-stream" })).toBe(true);
    // A video is not an audio file, whatever its container.
    expect(isAllowedAttachment({ name: "clip.mp4", type: "video/mp4" })).toBe(false);
    expect(ATTACHMENT_ACCEPT).toContain(".m4a");
    expect(ATTACHMENT_ACCEPT).toContain("audio/mpeg");
  });

  it("offers .mp4 and .webm recordings in the picker, as the server takes them", () => {
    const accept = ATTACHMENT_ACCEPT.split(",");
    for (const entry of [".mp4", ".webm", ".weba", "audio/mp4", "audio/webm", "audio/ogg"]) {
      expect(accept).toContain(entry);
    }
    expect(isAllowedAttachment({ name: "memo.mp4", type: "audio/mp4" })).toBe(true);
    expect(isAllowedAttachment({ name: "memo.mp4", type: "" })).toBe(true);
    expect(isAllowedAttachment({ name: "take.webm", type: "application/octet-stream" })).toBe(true);
    expect(isAllowedAttachment({ name: "clip.webm", type: "video/webm" })).toBe(false);
  });

  it("accepts the other names of audio types and a generic type by extension", () => {
    expect(isAllowedAttachment({ name: "voice", type: "audio/opus" })).toBe(true);
    expect(isAllowedAttachment({ name: "song", type: "audio/x-aac" })).toBe(true);
    expect(isAllowedAttachment({ name: "take", type: "audio/vnd.wave" })).toBe(true);
    expect(isAllowedAttachment({ name: "take.wav", type: "binary/octet-stream" })).toBe(true);
    expect(isAllowedAttachment({ name: "take.exe", type: "binary/octet-stream" })).toBe(false);
  });
});
