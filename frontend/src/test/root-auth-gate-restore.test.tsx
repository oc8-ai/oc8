import { act, render, screen } from "@testing-library/react";
import { RouterProvider } from "@tanstack/react-router";
import { renderToString } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { COMMUNITY_TOKEN_KEY, setSessionRenewer } from "@/lib/api";
import { AuthGate } from "@/routes/__root";
import { getRouter } from "../router";

// `AuthGate` asks the remember cookie for a session before it shows the
// sign-in: no token at start, or an expired one, costs one refresh, and the
// gate shows its loading state meanwhile, never the sign-in.

vi.mock("@/lib/i18n", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/i18n")>();
  return { ...actual, useT: () => (en: string) => en };
});

const hrefSets: string[] = [];
const originalLocation = window.location;

function jwt(exp: number): string {
  const part = (o: object) => btoa(JSON.stringify(o));
  return `${part({ alg: "none" })}.${part({ iat: exp - 3600, exp })}.sig`;
}

function res(status: number, body: unknown = {}) {
  return { ok: status < 400, status, json: async () => body } as Response;
}

/** `/auth/config` says community; the refresh answers via `refresh`. */
function stubBackend(refresh: () => Promise<Response>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/auth/session/refresh")) return refresh();
    return res(200, { mode: "community", initialized: true });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const refreshCalls = (m: ReturnType<typeof stubBackend>) =>
  m.mock.calls.filter((c) => String(c[0]).endsWith("/auth/session/refresh"));

async function renderAt(pathname: string) {
  window.history.replaceState({}, "", pathname);
  const router = getRouter();
  await router.load();
  render(<RouterProvider router={router} />);
}

beforeEach(() => {
  window.localStorage.clear();
  hrefSets.length = 0;
  setSessionRenewer(null);
  const location = { ...originalLocation, origin: "http://localhost" };
  Object.defineProperty(location, "href", {
    configurable: true,
    get: () => hrefSets.at(-1) ?? "http://localhost/",
    set: (value: string) => hrefSets.push(value),
  });
  for (const key of ["pathname", "search"] as const) {
    Object.defineProperty(location, key, { configurable: true, get: () => originalLocation[key] });
  }
  Object.defineProperty(window, "location", { configurable: true, value: location });
});

afterEach(() => {
  setSessionRenewer(null);
  vi.unstubAllGlobals();
  Object.defineProperty(window, "location", { configurable: true, value: originalLocation });
});

describe("AuthGate: refresh before the sign-in", () => {
  it("with no token refreshes, shows loading meanwhile, and never redirects on success", async () => {
    let answer: (r: Response) => void = () => undefined;
    const fetchMock = stubBackend(() => new Promise<Response>((r) => (answer = r)));
    await renderAt("/welcome");

    expect(await screen.findByText("Signing in…")).toBeInTheDocument();
    expect(screen.queryByText("Redirecting…")).not.toBeInTheDocument();
    expect(hrefSets).toEqual([]);

    await act(async () => answer(res(200, { token: "fresh" })));

    expect(refreshCalls(fetchMock)).toHaveLength(1);
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("fresh");
    expect(screen.queryByText("Redirecting…")).not.toBeInTheDocument();
    expect(screen.queryByText("Signing in…")).not.toBeInTheDocument();
    expect(hrefSets).toEqual([]);
  });

  it("with an expired token refreshes too", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, jwt(Math.floor(Date.now() / 1000) - 60));
    const fetchMock = stubBackend(async () => res(200, { token: "fresh" }));
    await renderAt("/welcome");

    await vi.waitFor(() => expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("fresh"));
    expect(refreshCalls(fetchMock)).toHaveLength(1);
    expect(hrefSets).toEqual([]);
  });

  it("with a live token does not refresh", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, jwt(Math.floor(Date.now() / 1000) + 600));
    const fetchMock = stubBackend(async () => res(200, { token: "fresh" }));
    await renderAt("/welcome");
    // The gate has mounted (it asked for the auth mode) and let the app through.
    await vi.waitFor(() =>
      expect(fetchMock.mock.calls.some((c) => String(c[0]).endsWith("/auth/config"))).toBe(true),
    );
    await vi.waitFor(() => expect(screen.queryByText("Signing in…")).not.toBeInTheDocument());
    expect(refreshCalls(fetchMock)).toHaveLength(0);
    expect(hrefSets).toEqual([]);
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).not.toBe("fresh");
  });

  it.each([401, 403, 404])("shows the sign-in when the refresh answers %i", async (status) => {
    const fetchMock = stubBackend(async () => res(status));
    await renderAt("/welcome");

    expect(await screen.findByText("Redirecting…")).toBeInTheDocument();
    expect(hrefSets).toEqual(["/login"]);
    expect(refreshCalls(fetchMock)).toHaveLength(1);
  });

  it.each([
    ["a network error", () => Promise.reject(new TypeError("offline"))],
    ["a 503", async () => res(503)],
  ])("does not sign out on %s: it offers a retry", async (_name, answer) => {
    let attempt = 0;
    const fetchMock = stubBackend(() =>
      attempt++ === 0 ? answer() : Promise.resolve(res(200, { token: "fresh" })),
    );
    await renderAt("/welcome");

    expect(await screen.findByText("No connection – try again")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Go to sign-in" })).toHaveAttribute("href", "/login");
    expect(screen.queryByText("Redirecting…")).not.toBeInTheDocument();
    expect(hrefSets).toEqual([]);

    await act(async () => screen.getByRole("button", { name: "Try again" }).click());

    await vi.waitFor(() => expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe("fresh"));
    expect(screen.queryByText("No connection – try again")).not.toBeInTheDocument();
    expect(refreshCalls(fetchMock)).toHaveLength(2);
  });

  it("drops an expired token the refresh could not renew before the sign-in", async () => {
    window.localStorage.setItem(COMMUNITY_TOKEN_KEY, jwt(Math.floor(Date.now() / 1000) - 60));
    stubBackend(async () => res(401));
    await renderAt("/welcome");
    expect(await screen.findByText("Redirecting…")).toBeInTheDocument();
    expect(window.localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBeNull();
  });

  it("does not refresh after a sign-out on this device", async () => {
    window.localStorage.setItem("oc8-signed-out", "1");
    const fetchMock = stubBackend(async () => res(200, { token: "fresh" }));
    await renderAt("/welcome");
    expect(await screen.findByText("Redirecting…")).toBeInTheDocument();
    expect(refreshCalls(fetchMock)).toHaveLength(0);
  });

  it("does not refresh on a public route", async () => {
    const fetchMock = stubBackend(async () => res(200, { token: "fresh" }));
    await renderAt("/forgot-password");
    expect(await screen.findByLabelText("Your email")).toBeInTheDocument();
    expect(refreshCalls(fetchMock)).toHaveLength(0);
  });
});

describe("AuthGate on the server", () => {
  it("renders without a fetch and without reading storage", () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const read = vi.spyOn(Storage.prototype, "getItem");
    try {
      const html = renderToString(
        <AuthGate>
          <p>the app</p>
        </AuthGate>,
      );
      expect(html).toContain("the app");
      expect(fetchMock).not.toHaveBeenCalled();
      expect(read).not.toHaveBeenCalled();
    } finally {
      read.mockRestore();
    }
  });
});
