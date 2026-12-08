import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { listenForWorkerNavigation } from "./app-worker";

type Listener = (event: { data: unknown }) => void;

let listeners: Listener[];

beforeEach(() => {
  listeners = [];
  Object.defineProperty(navigator, "serviceWorker", {
    configurable: true,
    value: {
      addEventListener: vi.fn((_type: string, fn: Listener) => listeners.push(fn)),
      removeEventListener: vi.fn((_type: string, fn: Listener) => {
        listeners = listeners.filter((l) => l !== fn);
      }),
    },
  });
});

afterEach(() => {
  Reflect.deleteProperty(navigator, "serviceWorker");
});

function send(data: unknown) {
  for (const fn of [...listeners]) fn({ data });
}

describe("listenForWorkerNavigation", () => {
  it("navigates to a same-origin path from the worker", () => {
    const navigate = vi.fn();
    listenForWorkerNavigation(navigate);
    send({ type: "navigate", url: "/approvals?approval=1" });
    expect(navigate).toHaveBeenCalledWith("/approvals?approval=1");
  });

  it("keeps path, search and hash", () => {
    const navigate = vi.fn();
    listenForWorkerNavigation(navigate);
    send({ type: "navigate", url: "/a/b?x=1&y=2#frag" });
    expect(navigate).toHaveBeenCalledWith("/a/b?x=1&y=2#frag");
  });

  it.each([
    "https://evil.example/x",
    "//evil",
    "//evil.example/x",
    "/\\evil",
    "evil",
    "",
    42,
    null,
  ])("ignores %j", (url) => {
    const navigate = vi.fn();
    listenForWorkerNavigation(navigate);
    send({ type: "navigate", url });
    expect(navigate).not.toHaveBeenCalled();
  });

  it("ignores other message types and shapes", () => {
    const navigate = vi.fn();
    listenForWorkerNavigation(navigate);
    send({ type: "purge", url: "/x" });
    send(null);
    send("navigate");
    expect(navigate).not.toHaveBeenCalled();
  });

  it("stops listening after unsubscribe", () => {
    const navigate = vi.fn();
    const stop = listenForWorkerNavigation(navigate);
    stop();
    send({ type: "navigate", url: "/x" });
    expect(navigate).not.toHaveBeenCalled();
  });

  it("is a no-op without a service worker", () => {
    Reflect.deleteProperty(navigator, "serviceWorker");
    const stop = listenForWorkerNavigation(vi.fn());
    expect(() => stop()).not.toThrow();
  });
});
