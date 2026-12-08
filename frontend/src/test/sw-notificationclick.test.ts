import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it, vi } from "vitest";

const source = readFileSync(resolve(__dirname, "../../public/sw.js"), "utf8");

type Handler = (event: unknown) => void;

function loadWorker(clientList: unknown[]) {
  const handlers: Record<string, Handler> = {};
  const self = {
    addEventListener: (type: string, fn: Handler) => {
      handlers[type] = fn;
    },
    location: { origin: "https://app.example" },
    clients: {
      matchAll: vi.fn(async () => clientList),
      openWindow: vi.fn(async () => undefined),
      claim: vi.fn(async () => undefined),
    },
    skipWaiting: vi.fn(),
  };
  new Function("self", source)(self);
  return { handlers, self };
}

async function tap(handlers: Record<string, Handler>, url: string | undefined) {
  let pending: Promise<unknown> = Promise.resolve();
  handlers.notificationclick({
    notification: { close: vi.fn(), data: url ? { url } : {} },
    waitUntil: (p: Promise<unknown>) => {
      pending = p;
    },
  });
  await pending;
}

function makeClient(url: string) {
  return { url, postMessage: vi.fn(), focus: vi.fn(async () => undefined), navigate: vi.fn() };
}

describe("sw notificationclick", () => {
  it("posts a navigate message to the open window and focuses it", async () => {
    const client = makeClient("https://app.example/workspace");
    const { handlers, self } = loadWorker([client]);
    await tap(handlers, "/approvals?approval=7");
    expect(client.postMessage).toHaveBeenCalledWith({
      type: "navigate",
      url: "/approvals?approval=7",
    });
    expect(client.focus).toHaveBeenCalled();
    expect(client.navigate).not.toHaveBeenCalled();
    expect(self.clients.openWindow).not.toHaveBeenCalled();
  });

  it("ignores windows of other origins", async () => {
    const other = makeClient("https://other.example/");
    const { handlers, self } = loadWorker([other]);
    await tap(handlers, "/workspace");
    expect(other.postMessage).not.toHaveBeenCalled();
    expect(self.clients.openWindow).toHaveBeenCalledWith("/workspace");
  });

  it("opens a window when none is open", async () => {
    const { handlers, self } = loadWorker([]);
    await tap(handlers, "/approvals?approval=7");
    expect(self.clients.openWindow).toHaveBeenCalledWith("/approvals?approval=7");
  });

  it("does nothing without a url", async () => {
    const { handlers, self } = loadWorker([]);
    await tap(handlers, undefined);
    expect(self.clients.openWindow).not.toHaveBeenCalled();
  });
});
