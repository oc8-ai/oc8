// Once another tab has signed in somebody else, this one is over: whatever it
// had under way goes out in nobody's name, and it touches no token.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Api = typeof import("./api");
type Paths = typeof import("./return-path");

const KEY = "oc8-community-token";
const DEV_KEY = "oc8-dev-token";
const NOW = Math.floor(Date.now() / 1000);

function token(sub: string, iat = NOW) {
  const part = (o: object) => btoa(JSON.stringify(o));
  return `${part({ alg: "none" })}.${part({ sub, tenant_id: "t1", iat, exp: iat + 3600 })}.s`;
}
const json = (status: number, body: unknown = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

let api: Api;
let paths: Paths;
let stop: () => void;
/** What went to the server, and as whom. */
let sent: string[];
let answer: (path: string, init: RequestInit) => Response | Promise<Response>;
const original = window.location;
const reload = vi.fn();

/** Another tab stored this; the event comes when the browser gets to it. */
function stored(key: string, value: string | null) {
  const oldValue = window.localStorage.getItem(key);
  if (value === null) window.localStorage.removeItem(key);
  else window.localStorage.setItem(key, value);
  return () =>
    window.dispatchEvent(
      new StorageEvent("storage", {
        key,
        oldValue,
        newValue: value,
        storageArea: window.localStorage,
      }),
    );
}

beforeEach(async () => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  window.history.replaceState(null, "", "/");
  sent = [];
  answer = () => json(200);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const path = new URL(url).pathname.replace("/api/v1", "");
      const bearer = (init.headers as Record<string, string> | undefined)?.authorization;
      const claims = bearer?.split(".")[1];
      sent.push(`${path} ${claims ? JSON.parse(atob(claims)).sub : "-"}`);
      return answer(path, init);
    }),
  );
  reload.mockReset();
  vi.resetModules();
  api = await import("./api");
  paths = await import("./return-path");
  window.localStorage.setItem(KEY, token("anna"));
  stop = api.whenAnotherPersonSignsIn(() => undefined);
});
afterEach(() => {
  stop();
  vi.unstubAllGlobals();
  Object.defineProperty(window, "location", { configurable: true, value: original });
});

describe("a session another tab has ended", () => {
  it("does not take the next step of a save in the other name", async () => {
    const save = (async () => {
      await api.api.post("/one");
      await api.api.post("/two");
    })();
    stored(KEY, token("ben"))();
    await expect(save).rejects.toThrow();
    expect(sent).toEqual(["/one anna"]);
  });

  it.each([true, false])("does not send again what was refused (told: %s)", async (told) => {
    let refuse: (r: Response) => void = () => undefined;
    answer = () => new Promise((resolve) => (refuse = resolve));
    const save = api.api.post("/one", { secret: "anna's" });
    await vi.waitFor(() => expect(sent).toHaveLength(1));
    const tell = stored(KEY, token("ben"));
    if (told) tell();
    refuse(json(401));
    await expect(save).rejects.toThrow();
    expect(sent).toEqual(["/one anna"]);
    // Nor is the other person signed out for it.
    expect(window.localStorage.getItem(KEY)).toBe(token("ben"));
    expect(window.localStorage.getItem(api.SIGNED_OUT_KEY)).toBeNull();
  });

  it.each([null, "ben"])("lets a refresh under way store nothing (now: %s)", async (next) => {
    let refreshed: (r: Response) => void = () => undefined;
    let signal: AbortSignal | null | undefined;
    answer = (path, init) => {
      if (!path.endsWith("/refresh")) return json(401);
      signal = init.signal;
      return new Promise((resolve) => (refreshed = resolve));
    };
    const save = api.api.get("/one");
    await vi.waitFor(() => expect(sent).toHaveLength(2));
    stored(KEY, next && token(next))();
    // Its answer would bring the first person's cookie back.
    expect(signal?.aborted).toBe(true);
    refreshed(json(200, { token: token("anna", NOW + 1) }));
    await expect(save).rejects.toThrow();
    expect(window.localStorage.getItem(KEY)).toBe(next && token(next));
    expect(sent).toHaveLength(2);
  });

  it("lets a refresh store nothing after a sign-out here", async () => {
    let refreshed: (r: Response) => void = () => undefined;
    answer = () => new Promise((resolve) => (refreshed = resolve));
    const restored = api.restoreSession();
    await vi.waitFor(() => expect(sent).toHaveLength(1));
    api.endLocalSession();
    refreshed(json(200, { token: token("anna", NOW + 1) }));
    expect(await restored).not.toBe("restored");
    expect(window.localStorage.getItem(KEY)).toBeNull();
  });

  it("lets a renewal ahead of time store nothing", async () => {
    window.localStorage.setItem(KEY, token("anna", NOW - 3000));
    let renewed: (r: Response) => void = () => undefined;
    answer = (path) =>
      path.endsWith("/renew") ? new Promise((resolve) => (renewed = resolve)) : json(200);
    await api.api.get("/one");
    await vi.waitFor(() => expect(sent).toHaveLength(2));
    stored(KEY, token("ben"))();
    renewed(json(200, { token: token("anna") }));
    await new Promise((resolve) => setTimeout(resolve));
    expect(window.localStorage.getItem(KEY)).toBe(token("ben"));
  });

  it("signs nobody out and in any more", async () => {
    stored(KEY, token("ben"))();
    window.localStorage.setItem(DEV_KEY, "dev");
    api.endLocalSession();
    await api.logoutCommunity();
    api.logoutDev();
    await api.signOutOnServer();
    api.setCommunityToken(token("anna"));
    await api.loginDev({}).catch(() => undefined);
    expect(sent).toEqual([]);
    expect(window.localStorage.getItem(KEY)).toBe(token("ben"));
    expect(window.localStorage.getItem(DEV_KEY)).toBe("dev");
    expect(window.localStorage.getItem(api.SIGNED_OUT_KEY)).toBeNull();
  });

  it("starts with the new person after the reload", async () => {
    stored(KEY, token("ben"))();
    vi.resetModules();
    const { api: next } = await import("./api");
    await next.get("/one");
    expect(sent).toEqual(["/one ben"]);
  });

  it("goes on for the same person with a renewed token", async () => {
    stored(KEY, token("anna", NOW + 5))();
    await api.api.get("/one");
    expect(sent).toEqual(["/one anna"]);
  });

  it("is noticed when the browser brings a kept page back", () => {
    stop();
    const changed = vi.fn();
    stop = api.whenAnotherPersonSignsIn(changed);
    const back = () => {
      window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true }));
      return () => window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
    };
    let show = back();
    stored(KEY, token("anna", NOW + 5));
    show();
    expect(changed).not.toHaveBeenCalled();
    show = back();
    stored(KEY, token("ben"));
    show();
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("tells even when something could not be cleared up", async () => {
    stop();
    const changed = vi.fn();
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    window.localStorage.setItem("oc8-flow-draft:t1-x-1", "draft");
    vi.doMock("./python-reset", () => ({
      resetPython: () => {
        throw new Error("stuck");
      },
    }));
    vi.resetModules();
    window.history.replaceState(null, "", "/overview?q=Mueller");
    stop = (await import("./api")).whenAnotherPersonSignsIn(changed);
    stored(KEY, token("ben"))();
    vi.doUnmock("./python-reset");
    expect(changed).toHaveBeenCalledTimes(1);
    expect(window.location.search).toBe("");
  });
});

describe("two tabs that renew the session at once", () => {
  const NEWER = () => token("anna", NOW + 7);
  let refreshed: (r: Response) => void;
  /** `/one` is refused under the first token; the refresh waits for `refreshed`. */
  const refusedOnce = (path: string, init: RequestInit) => {
    if (path.endsWith("/refresh")) return new Promise<Response>((r) => (refreshed = r));
    const { authorization } = init.headers as Record<string, string>;
    return json(authorization === `Bearer ${window.localStorage.getItem("refused")}` ? 401 : 200);
  };
  beforeEach(() => {
    window.localStorage.setItem("refused", token("anna"));
    answer = refusedOnce;
  });
  const stillSignedIn = (as: string) => {
    expect(window.localStorage.getItem(KEY)).toBe(as);
    expect(window.localStorage.getItem(api.SIGNED_OUT_KEY)).toBeNull();
  };

  it.each([true, false])("goes on when the other one was faster (told: %s)", async (told) => {
    const save = api.api.post("/one");
    await vi.waitFor(() => expect(sent).toHaveLength(2));
    const tell = stored(KEY, NEWER());
    if (told) tell();
    refreshed(json(200, { token: token("anna", NOW + 3) }));
    await expect(save).resolves.toEqual({});
    stillSignedIn(NEWER());
  });

  it("goes on when it was the faster one", async () => {
    const save = api.api.post("/one");
    await vi.waitFor(() => expect(sent).toHaveLength(2));
    refreshed(json(200, { token: NEWER() }));
    await expect(save).resolves.toEqual({});
    stored(KEY, token("anna", NOW + 9))();
    await api.api.get("/two");
    stillSignedIn(token("anna", NOW + 9));
  });

  it.each([401, 404, 500])(
    "keeps the newer token when its own refresh fails (%i)",
    async (code) => {
      const save = api.api.post("/one");
      await vi.waitFor(() => expect(sent).toHaveLength(2));
      stored(KEY, NEWER());
      refreshed(json(code));
      await expect(save).resolves.toEqual({});
      stillSignedIn(NEWER());
    },
  );

  it("keeps the newer token where no refresh can be asked for", async () => {
    answer = () => json(404);
    await api.restoreSession();
    let refuse: (r: Response) => void = () => undefined;
    answer = () => new Promise((resolve) => (refuse = resolve));
    const save = api.api.post("/one");
    await vi.waitFor(() => expect(sent).toHaveLength(2));
    answer = refusedOnce;
    stored(KEY, NEWER());
    refuse(json(401));
    await expect(save).resolves.toEqual({});
    stillSignedIn(NEWER());
  });

  it.each([200, 401])("does not sign out who has signed in since (refresh: %i)", async (code) => {
    const save = api.api.post("/one");
    await vi.waitFor(() => expect(sent).toHaveLength(2));
    // The event has not arrived.
    stored(KEY, token("ben"));
    refreshed(json(code, { token: NEWER() }));
    await expect(save).rejects.toThrow("another tab");
    stillSignedIn(token("ben"));
    expect(sent.filter((one) => one.endsWith("ben"))).toEqual([]);
  });

  it("does not end a session that came while the renewed token was refused", async () => {
    let refuse: (r: Response) => void = () => undefined;
    const save = api.api.post("/one");
    await vi.waitFor(() => expect(sent).toHaveLength(2));
    answer = () => new Promise((resolve) => (refuse = resolve));
    refreshed(json(200, { token: NEWER() }));
    await vi.waitFor(() => expect(sent).toHaveLength(3));
    stored(KEY, token("ben"));
    refuse(json(401));
    await expect(save).rejects.toThrow();
    stillSignedIn(token("ben"));
    // The device's session on the server is Ben's by now.
    expect(sent).toHaveLength(3);
  });

  it("does not end one that came while the server was told of the sign-out", async () => {
    let told: (r: Response) => void = () => undefined;
    answer = (path) => {
      if (path.endsWith("/refresh")) return json(200, { token: NEWER() });
      if (path.endsWith("/sign-out")) return new Promise((resolve) => (told = resolve));
      return json(401);
    };
    const save = api.api.post("/one");
    await vi.waitFor(() => expect(sent.at(-1)).toContain("/sign-out"));
    stored(KEY, token("ben"));
    told(json(200));
    await expect(save).rejects.toThrow();
    stillSignedIn(token("ben"));
  });

  it("starts with the token another tab has fetched meanwhile", async () => {
    window.localStorage.setItem(KEY, token("anna", NOW - 9000));
    const restored = api.restoreSession();
    await vi.waitFor(() => expect(sent).toHaveLength(1));
    stored(KEY, NEWER());
    refreshed(json(200, { token: token("anna", NOW + 3) }));
    expect(await restored).toBe("restored");
    stillSignedIn(NEWER());
  });

  it("still signs out when nothing newer is there", async () => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...original, reload },
    });
    const save = api.api.post("/one");
    await vi.waitFor(() => expect(sent).toHaveLength(2));
    refreshed(json(401));
    await expect(save).rejects.toThrow("session expired");
    expect(window.localStorage.getItem(KEY)).toBeNull();
    expect(window.localStorage.getItem(api.SIGNED_OUT_KEY)).toBe("1");
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("drops only the expired token it started with", async () => {
    window.localStorage.setItem(KEY, token("anna", NOW - 9000));
    const restored = api.restoreSession();
    await vi.waitFor(() => expect(sent).toHaveLength(1));
    const other = token("anna", NOW - 8000);
    stored(KEY, other);
    refreshed(json(401));
    await restored;
    expect(window.localStorage.getItem(KEY)).toBe(other);
  });

  it("does not end the provider's session of who signs in while it asks for it", async () => {
    const location = { ...original, reload, href: "here" };
    Object.defineProperty(window, "location", { configurable: true, value: location });
    let config: (r: Response) => void = () => undefined;
    answer = () => new Promise((resolve) => (config = resolve));
    const out = api.logoutCommunity();
    await vi.waitFor(() => expect(sent).toHaveLength(1));
    // As `setCommunityToken` does in the other tab.
    window.localStorage.removeItem(api.SIGNED_OUT_KEY);
    stored(KEY, token("ben"))();
    config(json(200, { ssoLogoutUrl: "https://sso.example.com/logout" }));
    await out;
    expect(location.href).toBe("here");
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it.each([true, false])(
    "still signs out at the provider when a renewal under way ends late (ended: %s)",
    async (ended) => {
      const location = { ...original, reload, href: "here", origin: "http://localhost" };
      Object.defineProperty(window, "location", { configurable: true, value: location });
      // An edition's own renewer and store know nothing of the sign-out mark.
      let kept: string | null = token("anna");
      api.setTokenStore({
        get: () => kept,
        set: (next) => void (kept = next),
        clear: () => void (kept = null),
      });
      let config: (r: Response) => void = () => undefined;
      answer = () => new Promise((resolve) => (config = resolve));
      if (ended) {
        api.endLocalSession();
        kept = token("anna", NOW + 5);
      }
      const out = api.logoutCommunity({ ended });
      await vi.waitFor(() => expect(sent).toHaveLength(1));
      kept = token("anna", NOW + 5);
      config(json(200, { ssoLogoutUrl: "https://sso.example.com/logout" }));
      await out;
      expect(location.href).toContain("https://sso.example.com/logout?");
      expect(reload).not.toHaveBeenCalled();
    },
  );

  it("knows whether somebody else is signed in since", () => {
    const isSomebodyElse = api.rememberPerson();
    stored(KEY, NEWER());
    expect(isSomebodyElse()).toBe(false);
    stored(KEY, null);
    expect(isSomebodyElse()).toBe(false);
    // The token was gone already, so whoever has one now came after it.
    const isSomebody = api.rememberPerson();
    stored(KEY, token("ben"));
    expect(isSomebodyElse()).toBe(true);
    expect(isSomebody()).toBe(true);
  });

  it("leaves alone who signs in while the notice of a sign-out is read", async () => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...original, reload },
    });
    api.endLocalSession();
    // Nobody was signed in, so this ends no session here.
    window.localStorage.removeItem(api.SIGNED_OUT_KEY);
    stored(KEY, token("ben"))();
    await api.logoutCommunity({ ended: true });
    stillSignedIn(token("ben"));
    expect(sent).toEqual([]);
    expect(reload).toHaveBeenCalledTimes(1);
  });
});

describe("the searched word", () => {
  const ends: [string, () => void][] = [
    ["another tab", () => stored(KEY, token("ben"))()],
    ["a sign-out here", () => api.endLocalSession()],
    ["a dev sign-out", () => api.logoutDev()],
  ];
  it.each(ends)("is gone after %s", (_, end) => {
    window.history.replaceState({ key: "k" }, "", "/overview?q=Kuendigung+Mueller&kind=ticket");
    paths.rememberReturnPath("/agents", "?q=Mueller");
    end();
    expect(window.location.pathname + window.location.search).toBe("/overview");
    expect(window.history.state).toEqual({ key: "k" });
    expect(paths.takeReturnPath()).toBe("/");
  });

  it("is not kept for the way back, the page is", () => {
    paths.rememberReturnPath("/overview", "?q=Mueller");
    expect(paths.takeReturnPath()).toBe("/overview");
    paths.rememberReturnPath("/agents", "?tab=all");
    expect(paths.takeReturnPath()).toBe("/agents?tab=all");
  });

  it("leaves the address of other pages alone", () => {
    window.history.replaceState(null, "", "/agents?tab=all");
    api.endLocalSession();
    expect(window.location.search).toBe("?tab=all");
  });
});
