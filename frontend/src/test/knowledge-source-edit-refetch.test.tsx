// Saving a source's edit drawer answers with the source alone -- its
// `accessReport` is computed only for the list -- so the list is asked again
// rather than patched from the response: switching "Follow source
// permissions" shows its access block right away.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

const { getSources, patch } = vi.hoisted(() => ({ getSources: vi.fn(), patch: vi.fn() }));

vi.mock("@/lib/api", () => ({
  api: {
    get: (path: string) =>
      path.startsWith("/knowledge/sources")
        ? getSources()
        : Promise.reject(new Error(`unexpected GET ${path}`)),
    patch: (path: string, body: unknown) => patch(path, body),
  },
}));

import { useDataSources } from "@/lib/hooks";
import { useUpdateSource } from "@/lib/knowledge-connector-hooks";

describe("useUpdateSource", () => {
  it("asks the source list again after a save", async () => {
    getSources.mockResolvedValue({ items: [{ id: "s1", name: "site" }], totalCount: 1 });
    patch.mockResolvedValue({ id: "s1", name: "site", accessReport: null });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => ({ list: useDataSources({ pageSize: 200 }), update: useUpdateSource() }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.list.data).toBeDefined());
    const before = getSources.mock.calls.length;

    await act(() =>
      result.current.update.mutateAsync({ sourceId: "s1", followSourceAccess: true }),
    );

    expect(patch).toHaveBeenCalledWith("/knowledge/sources/s1", { followSourceAccess: true });
    await waitFor(() => expect(getSources.mock.calls.length).toBeGreaterThan(before));
  });
});
