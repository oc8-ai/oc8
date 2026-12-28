// Whether somebody is led to "Who's who", which the menu asks on every page.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

const { get, put, may } = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), may: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, put },
}));
vi.mock("@/lib/governance-hooks", () => ({ useMay: () => may }));

import { useHasDirectory, useSwitchDirectory } from "./directory-api";
import { useWorldState } from "./world-map-api";

let directory: boolean;
let rights: string[];
let qc: QueryClient;
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={qc}>{children}</QueryClientProvider>
);
const asked = () => get.mock.calls.map(([path]) => path as string).filter((one) => one !== "/me");

beforeEach(() => {
  qc = new QueryClient();
  directory = true;
  rights = ["world:view"];
  may.mockReset().mockImplementation((right: string) => rights.includes(right));
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/me") return { subject: "anna", memberId: "m1" };
    if (path === "/world/state") {
      return { on: true, own: false, mayCorrect: false, kinds: ["company"], directory };
    }
    throw new Error(path);
  });
  put.mockReset().mockImplementation(async (_: string, body: { enabled: boolean }) => {
    directory = body.enabled;
    return { enabled: body.enabled, source: null };
  });
});

it("goes by the state the menu has already, and asks nothing else", async () => {
  const { result } = renderHook(() => [useWorldState().data !== undefined, useHasDirectory()], {
    wrapper,
  });
  expect(result.current).toEqual([false, false]);
  await waitFor(() => expect(result.current).toEqual([true, true]));
  expect(asked()).toEqual(["/world/state"]);
});

it("is never said while it is off, not even for a moment", async () => {
  directory = false;
  const said: boolean[] = [];
  const { result } = renderHook(
    () => {
      said.push(useHasDirectory());
      return useWorldState().data;
    },
    { wrapper },
  );
  await waitFor(() => expect(result.current).toBeDefined());
  expect(said).not.toContain(true);
});

it("is there for who manages the members, also while it is off", () => {
  directory = false;
  rights = ["member:manage"];
  const { result } = renderHook(() => useHasDirectory(), { wrapper });
  expect(result.current).toBe(true);
});

it("follows at once when it is switched on or off", async () => {
  directory = false;
  const { result } = renderHook(
    () => ({ state: useWorldState().data?.directory, change: useSwitchDirectory() }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.state).toBe(false));
  for (const on of [true, false]) {
    await act(() => result.current.change.mutateAsync(on));
    await waitFor(() => expect(result.current.state).toBe(on));
  }
  expect(asked().filter((path) => path === "/world/state")).toHaveLength(3);
});
