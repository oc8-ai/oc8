// The signed-in app on a phone, without a backend, for the `mobile`
// Playwright project (playwright.config.ts): `test` below starts `vite dev`
// once per worker and points `baseURL` at it, and every call to the API is
// answered here. The app counts as signed in when a token
// is stored (lib/api.ts `getToken`), so one is put in localStorage before the
// first script runs; `/me` and `/governance` then say who that is and what
// they may do. Anything not answered below gets a 404, the way a backend
// without the route would, so a page shows its own "could not load" state
// rather than hanging.
import { spawn, type ChildProcess } from "node:child_process";
import { createServer } from "node:net";
import { fileURLToPath } from "node:url";

import { test as base, type Browser, type Page, type Route } from "@playwright/test";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address() as { port: number };
      server.close(() => resolve(port));
    });
  });
}

/** The last `max` characters vite wrote, kept so a failed start can say why. */
function keepTail(vite: ChildProcess, max = 4000): () => string {
  let tail = "";
  const keep = (chunk: Buffer) => {
    tail = (tail + chunk.toString()).slice(-max);
  };
  vite.stdout?.on("data", keep);
  vite.stderr?.on("data", keep);
  return () => tail.trim();
}

async function waitUntilServed(
  url: string,
  vite: ChildProcess,
  ms: number,
  output: () => string,
): Promise<void> {
  const until = Date.now() + ms;
  while (Date.now() < until) {
    if (vite.exitCode !== null) {
      throw new Error(`vite dev exited with ${vite.exitCode}:\n${output()}`);
    }
    try {
      if ((await fetch(url)).ok) return;
    } catch {
      // not listening yet
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`vite dev did not serve ${url} within ${ms} ms:\n${output()}`);
}

/** `vite dev` compiles each module on its first request, which takes the
 *  first page several seconds: done once here, so no test waits for it. */
async function warmUp(browser: Browser, url: string): Promise<void> {
  const page = await browser.newPage();
  try {
    await signedInWithMockApi(page);
    await page.goto(`${url}/copilot`);
    await page.getByRole("textbox").first().waitFor({ timeout: 90_000 });
  } finally {
    await page.close();
  }
}

/** `test` with `baseURL` set to a `vite dev` server of this frontend, started
 *  once per worker and stopped after its last test. */
export const test = base.extend<object, { appURL: string }>({
  appURL: [
    async ({ browser }, use) => {
      const port = await freePort();
      const vite = spawn("npx", ["vite", "dev", "--port", String(port), "--strictPort"], {
        cwd: FRONTEND,
        // Read, not ignored: a server that fails to start says why in the error.
        stdio: ["ignore", "pipe", "pipe"],
        detached: true,
      });
      const output = keepTail(vite);
      const url = `http://localhost:${port}`;
      try {
        await waitUntilServed(url, vite, 90_000, output);
        await warmUp(browser, url);
        await use(url);
      } finally {
        // The whole group: npx leaves vite as a child of its own. Waited
        // for, so the next worker's server (after a failed test) does not
        // start while this one still holds the dependency cache.
        if (vite.pid && vite.exitCode === null) {
          const exited = new Promise((r) => vite.once("exit", r));
          process.kill(-vite.pid, "SIGTERM");
          await Promise.race([exited, new Promise((r) => setTimeout(r, 10_000))]);
        }
      }
    },
    { scope: "worker", timeout: 120_000 },
  ],
  // `provide`, not `use`: the React hooks lint rule reads `use(...)` as a hook.
  baseURL: async ({ appURL }, provide) => provide(appURL),
});

export { expect } from "@playwright/test";

/** Where the app's API client sends requests (lib/api.ts, `VITE_API_URL` unset). */
export const API_URL = "http://localhost:8099/api/v1";

/** The Copilot's agent and the two chats the Copilot page lists. */
export const COPILOT_AGENT_ID = "00000000-0000-4000-8000-0000000000c0";
export const CHATS = [
  { id: "00000000-0000-4000-8000-0000000000a1", title: "Rechnungen prüfen" },
  { id: "00000000-0000-4000-8000-0000000000a2", title: "Wochenbericht" },
] as const;

const PERMISSIONS = [
  "copilot:use",
  "agent:view",
  "agent:manage",
  "approval:view",
  "approval:decide",
  "run:view",
];

// The app runs on another origin than the API, so answers must allow it.
const CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-headers": "*",
  "access-control-allow-methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
};

type Json = unknown;
/** A fixture: the body to answer a GET with, or a function of the request's URL. */
export type Fixture = Json | ((url: URL) => Json);

function message(id: string, role: "user" | "assistant", content: string, replyToId?: string) {
  return {
    id,
    sessionId: CHATS[0].id,
    role,
    content,
    runId: null,
    renderedComponents: [],
    createdAt: new Date(Date.now() - 10 * 60_000).toISOString(),
    attachments: [],
    mode: null,
    contextRefs: [],
    authorMemberId: null,
    authorName: null,
    replyToId: replyToId ?? null,
    parentId: replyToId ?? null,
  };
}

/** The first chat's transcript: the things a phone screen is too narrow
 *  for, an unbroken word, a long code line and a wide table. */
const WIDE_TRANSCRIPT = [
  message(
    "00000000-0000-4000-8000-0000000000b1",
    "user",
    `Prüf bitte https://example.com/${"a-very-long-path-segment-".repeat(8)}end`,
  ),
  message(
    "00000000-0000-4000-8000-0000000000b2",
    "assistant",
    [
      `Quelle: https://example.com/${"ein-sehr-langer-pfad-".repeat(8)}ende`,
      "",
      "Hier ist der Aufruf:",
      "",
      "```python",
      `client.call("account.move", "search_read", [[["state", "=", "posted"]]], {"fields": ["name", "amount_total", "partner_id", "invoice_date", "currency_id"]})  # ${"x".repeat(80)}`,
      "```",
      "",
      "| Rechnung | Partner | Betrag | Datum | Status | Währung | Fällig |",
      "| --- | --- | --- | --- | --- | --- | --- |",
      "| INV/2026/00042 | Gartenbau Beispiel GmbH | 12.345,67 | 2026-12-01 | gebucht | EUR | 2026-12-31 |",
    ].join("\n"),
    "00000000-0000-4000-8000-0000000000b1",
  ),
];

function session(id: string, title: string, minutesAgo: number) {
  const at = new Date(Date.now() - minutesAgo * 60_000).toISOString();
  return {
    id,
    agentId: COPILOT_AGENT_ID,
    title,
    createdAt: at,
    lastMessageAt: at,
    pinned: false,
    projectId: null,
    currentLeafId: null,
  };
}

/** GET answers by path below the API root; a `*` segment matches any one
 *  segment. A function returning `undefined` answers 404. */
export function defaultFixtures(): Record<string, Fixture> {
  return {
    "/auth/config": { mode: "dev" },
    "/me": {
      subject: "e2e-user",
      email: "e2e@example.com",
      role: "org_admin",
      kind: "user",
      tenantId: "00000000-0000-4000-8000-000000000001",
      displayName: "E2E",
      memberId: "00000000-0000-4000-8000-000000000002",
      viewsAllDepartments: true,
      decidesAllDepartments: true,
      seats: [],
      onboardingStatus: "completed",
      memberOnboardingStatus: "completed",
      organisationTimezone: "Europe/Berlin",
    },
    "/governance": {
      permissions: PERMISSIONS,
      roles: [],
      agentRoles: [],
      callerRole: "org_admin",
      callerPermissions: PERMISSIONS,
      callerCapabilities: null,
      callerRoleIsKnown: true,
      seats: [],
    },
    "/copilot/profile": {
      displayName: "Copilot",
      avatar: { shape: "round", color: "indigo" },
      pausedAt: null,
      status: "ready",
      activeCount: 0,
      agentId: COPILOT_AGENT_ID,
    },
    "/chat/sessions": CHATS.map((c, i) => session(c.id, c.title, 5 + i * 10)),
    "/chat/sessions/*": (url: URL) => {
      const id = decodeURIComponent(url.pathname.split("/").pop() ?? "");
      const chat = CHATS.find((c) => c.id === id);
      if (!chat) return undefined;
      return {
        ...session(chat.id, chat.title, 5),
        mode: null,
        modelOverrideId: null,
        effort: null,
        kind: "chat",
        activeRuns: [],
        readOnly: false,
        pendingQuestion: null,
        taskId: null,
        pinnedRefs: [],
      };
    },
    "/chat/sessions/*/messages": (url: URL) =>
      url.pathname.includes(CHATS[0].id) ? WIDE_TRANSCRIPT : [],
    "/chat/projects": [],
  };
}

function lookup(fixtures: Record<string, Fixture>, path: string): Fixture | undefined {
  if (path in fixtures) return fixtures[path];
  const segments = path.split("/");
  const key = Object.keys(fixtures).find((k) => {
    const parts = k.split("/");
    return (
      parts.length === segments.length && parts.every((p, i) => p === "*" || p === segments[i])
    );
  });
  return key === undefined ? undefined : fixtures[key];
}

/**
 * Signs the page in and answers the API from `fixtures` (merged over
 * `defaultFixtures()`). Call before the first `page.goto`. Returns the paths
 * that got the fallback 404, for a spec that wants to see what it missed.
 */
export async function signedInWithMockApi(
  page: Page,
  fixtures: Record<string, Fixture> = {},
): Promise<string[]> {
  const all = { ...defaultFixtures(), ...fixtures };
  const unanswered: string[] = [];
  await page.addInitScript(() => {
    window.localStorage.setItem("oc8-community-token", "e2e-token");
  });
  await page.route(`${API_URL}/**`, async (route: Route) => {
    const request = route.request();
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers: CORS });
      return;
    }
    const url = new URL(request.url());
    const path = url.pathname.slice(new URL(API_URL).pathname.length);
    const fixture = request.method() === "GET" ? lookup(all, path) : undefined;
    const body = typeof fixture === "function" ? (fixture as (u: URL) => Json)(url) : fixture;
    if (body === undefined) {
      unanswered.push(`${request.method()} ${path}`);
      await route.fulfill({ status: 404, headers: CORS, json: { detail: "Not mocked" } });
      return;
    }
    await route.fulfill({ status: 200, headers: CORS, json: body });
  });
  return unanswered;
}

/** Whether the page, or the chat's own scrolling column, can be scrolled
 *  sideways. Code blocks and tables that scroll sideways inside themselves
 *  are fine; the column they sit in must not. */
export async function scrollsSideways(page: Page): Promise<boolean> {
  return page.evaluate(() =>
    [
      document.documentElement,
      ...document.querySelectorAll('[data-testid="conversation-scroller"]'),
    ].some((el) => el.scrollWidth > el.clientWidth),
  );
}
