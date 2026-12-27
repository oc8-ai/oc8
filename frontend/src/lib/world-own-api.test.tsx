import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { expect, it, vi } from "vitest";

import { setTokenStore } from "@/lib/api";
import { OWN_PROBLEMS, useOwnMails, useOwnSources } from "./world-own-api";

it("leaves no answer in the browser's cache on the disk", async () => {
  setTokenStore({ get: () => "t", set: () => undefined, clear: () => undefined });
  const fetched = vi.fn(async (url: string, _init?: RequestInit) => {
    const body = url.endsWith("/me")
      ? { subject: "anna", memberId: "m1" }
      : url.endsWith("/sources")
        ? []
        : { entries: [], cursor: null };
    return new Response(JSON.stringify(body));
  });
  vi.stubGlobal("fetch", fetched);
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
  );
  try {
    renderHook(() => [useOwnSources(), useOwnMails()], { wrapper });
    const own = () => fetched.mock.calls.filter(([url]) => url.includes("/world/own/"));
    await waitFor(() => expect(own()).toHaveLength(2));
    for (const [, init] of own()) expect(init?.cache).toBe("no-store");
  } finally {
    setTokenStore(null);
  }
});

const CONTRACT = join(process.cwd(), "..", "backend", "src", "oc8", "world", "own", "contract.py");
// The server's half comes from another branch; once it is here, both have to agree.
it.skipIf(!existsSync(CONTRACT))("knows every problem the server names, and no other", () => {
  const list = /OwnProblem = Literal\[([\s\S]*?)\n\]/.exec(readFileSync(CONTRACT, "utf8"))?.[1];
  const codes = [...(list ?? "").matchAll(/^\s*"(\w+)",/gm)].map(([, code]) => code);
  expect(new Set(codes)).toEqual(new Set(Object.keys(OWN_PROBLEMS)));
});
