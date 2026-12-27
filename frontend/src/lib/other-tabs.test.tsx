// Another tab of the same browser shares the stored token: once it belongs to
// somebody else, or to nobody, this tab must stop showing what it has read.
import { act, render } from "@testing-library/react";
import { RouterProvider } from "@tanstack/react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  COMMUNITY_TOKEN_KEY,
  SIGNED_OUT_KEY,
  setTokenStore,
  whenAnotherPersonSignsIn,
} from "./api";

const DEV_KEY = "oc8-dev-token";

function token(sub: string, { tenant = "t1", iat = 1 }: { tenant?: string; iat?: number } = {}) {
  const part = (o: object) => btoa(JSON.stringify(o));
  return `${part({ alg: "none" })}.${part({ sub, tenant_id: tenant, iat, exp: iat + 3600 })}.s${iat}`;
}

/** What the browser tells this tab when another one has written. */
function written(key: string | null, oldValue: string | null, newValue: string | null) {
  if (key !== null) {
    if (newValue === null) window.localStorage.removeItem(key);
    else window.localStorage.setItem(key, newValue);
  }
  window.dispatchEvent(
    new StorageEvent("storage", { key, oldValue, newValue, storageArea: window.localStorage }),
  );
}

const { resetPython, stopSpeech, purgeAppCaches } = vi.hoisted(() => ({
  resetPython: vi.fn(),
  stopSpeech: vi.fn(),
  purgeAppCaches: vi.fn(),
}));
vi.mock("./python-reset", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./python-reset")>()),
  resetPython,
}));
vi.mock("@/components/conversation/voice/speech-player", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/components/conversation/voice/speech-player")>()),
  stopSpeech,
}));
vi.mock("./app-worker", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./app-worker")>()),
  purgeAppCaches,
}));

const changed = vi.fn();
let stop: () => void;

beforeEach(() => {
  window.localStorage.clear();
  changed.mockReset();
  stop = whenAnotherPersonSignsIn(changed);
});
afterEach(() => {
  stop();
  setTokenStore(null);
  vi.unstubAllGlobals();
});

describe("whenAnotherPersonSignsIn", () => {
  it.each([COMMUNITY_TOKEN_KEY, DEV_KEY])("tells of somebody else in %s", (key) => {
    written(key, token("anna"), token("ben"));
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("tells of the same name in another organisation", () => {
    written(COMMUNITY_TOKEN_KEY, token("anna"), token("anna", { tenant: "t2" }));
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("tells of a sign-out", () => {
    written(COMMUNITY_TOKEN_KEY, token("anna"), null);
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("tells of a storage that was emptied", () => {
    written(null, null, null);
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("is silent when the token of the same person was renewed", () => {
    written(COMMUNITY_TOKEN_KEY, token("anna"), token("anna", { iat: 1800 }));
    expect(changed).not.toHaveBeenCalled();
  });

  it("is silent about everything else that is stored", () => {
    written("bf-theme", "dark", "light");
    written(SIGNED_OUT_KEY, "1", null);
    expect(changed).not.toHaveBeenCalled();
  });

  it("is silent when nobody was signed in here: a sign-in may be half typed", () => {
    written(COMMUNITY_TOKEN_KEY, null, token("anna"));
    expect(changed).not.toHaveBeenCalled();
  });

  it("goes by the token the app uses when there are two", () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, token("anna"));
    written(DEV_KEY, token("ben"), null);
    expect(changed).not.toHaveBeenCalled();
  });

  it("takes a token it cannot read for somebody else's", () => {
    written(COMMUNITY_TOKEN_KEY, "opaque", "other");
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("tells of a sign-out where an edition keeps the token elsewhere", () => {
    setTokenStore({ get: () => token("anna"), set: () => undefined, clear: () => undefined });
    written(SIGNED_OUT_KEY, null, "1");
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("clears up like a sign-out here, before it tells", () => {
    const cleared = [resetPython, stopSpeech, purgeAppCaches];
    for (const one of cleared) one.mockReset();
    written(COMMUNITY_TOKEN_KEY, token("anna"), token("anna", { iat: 1800 }));
    for (const one of cleared) expect(one).not.toHaveBeenCalled();
    let before: number[] = [];
    changed.mockImplementation(() => {
      before = cleared.map((one) => one.mock.calls.length);
    });
    written(COMMUNITY_TOKEN_KEY, token("anna"), token("ben"));
    expect(before).toEqual([1, 1, 1]);
  });

  it("stops when told to", () => {
    stop();
    written(COMMUNITY_TOKEN_KEY, token("anna"), token("ben"));
    expect(changed).not.toHaveBeenCalled();
  });
});

describe("the app", () => {
  const original = window.location;
  afterEach(() => {
    Object.defineProperty(window, "location", { configurable: true, value: original });
  });

  it("reloads for somebody else and stays for a renewed token", async () => {
    vi.stubGlobal(
      "fetch",
      // The page itself is not what this is about: nothing else is answered.
      vi.fn((url: RequestInfo | URL) =>
        String(url).endsWith("/auth/config")
          ? Promise.resolve(new Response(JSON.stringify({ mode: "community" })))
          : new Promise<Response>(() => undefined),
      ),
    );
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, token("anna", { iat: Date.now() / 1000 }));
    window.history.replaceState({}, "", "/welcome");
    const { getRouter } = await import("../router");
    const router = getRouter();
    await router.load();
    const { container } = render(<RouterProvider router={router} />);
    const { queryClient } = router.options.context;
    queryClient.setQueryData(["secret"], "anna's");
    const page = container.innerHTML;
    expect(page).not.toBe("");
    // As if the reload were held up: nothing happens after it.
    const reload = vi.fn();
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...original, reload },
    });

    await act(async () => written(COMMUNITY_TOKEN_KEY, token("anna"), token("anna", { iat: 9 })));
    expect(reload).not.toHaveBeenCalled();
    expect(container.innerHTML).toBe(page);
    expect(queryClient.getQueryData(["secret"])).toBe("anna's");

    await act(async () => written(COMMUNITY_TOKEN_KEY, token("anna"), token("ben")));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(queryClient.getQueryCache().getAll()).toEqual([]);
    expect(container.textContent).toBe("The sign-in changed in another tab.Reload");
  }, 30_000);
});
