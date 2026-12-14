import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi, beforeEach } from "vitest";
import type { ReactElement } from "react";

const { getMock, postMock, toastSuccess, toastError, mayMock } = vi.hoisted(() => ({
  getMock: vi.fn(),
  postMock: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
  mayMock: vi.fn(() => true),
}));

vi.mock("@/lib/api", () => ({
  api: {
    get: (url: string) => getMock(url),
    post: (url: string, body?: unknown) => postMock(url, body),
  },
}));
vi.mock("sonner", () => ({
  toast: { success: toastSuccess, error: toastError },
}));
vi.mock("@/lib/governance-hooks", () => ({
  useMayInDepartment: () => mayMock,
}));

import { AgentPublishBar } from "@/components/agent-publish-bar";
import { LanguageProvider } from "@/lib/i18n";

function renderBar(ui: ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

// `api.ts`'s real `ApiError` carries only `.status` plus a `.message` that is
// `JSON.stringify(detail)` when the backend's `detail` field is an object
// (see `toError` in lib/api.ts) -- there is no `.body` property. These two
// refusals are built the same way the real client would throw them.
function apiError(status: number, detail: Record<string, unknown>) {
  return Object.assign(new Error(JSON.stringify(detail)), { status });
}

describe("AgentPublishBar", () => {
  beforeEach(() => {
    getMock.mockReset();
    postMock.mockReset();
    toastSuccess.mockReset();
    toastError.mockReset();
    mayMock.mockReset();
    mayMock.mockReturnValue(true);
  });

  it("renders nothing when the working copy is clean", async () => {
    getMock.mockResolvedValue({ dirty: false, changedFields: [], currentVersionNo: 3 });
    const { container } = renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
    await waitFor(() => expect(getMock).toHaveBeenCalled());
    expect(container.textContent).toBe("");
  });

  it("renders nothing for a personal agent whose content is hidden from the reader", async () => {
    // Only the owner acts on a personal agent: an admin reading its metadata
    // is not offered a draft to review or publish.
    getMock.mockResolvedValue({ dirty: true, changedFields: ["mission"], currentVersionNo: 3 });
    const { container } = renderBar(
      <AgentPublishBar agentId="ag-1" mayManage={false} contentHidden />,
    );
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(container.textContent).toBe("");
    expect(getMock).not.toHaveBeenCalled();
  });

  it("counts the changed fields", async () => {
    getMock.mockResolvedValue({
      dirty: true,
      changedFields: ["mission", "narrowing.odoo"],
      currentVersionNo: 3,
    });
    renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
    expect(await screen.findByText(/2 unpublished changes/i)).toBeTruthy();
  });

  it("lists what changed, by name and each name once", async () => {
    window.localStorage.setItem("oc8-lang", "de");
    try {
      getMock.mockResolvedValue({
        dirty: true,
        changedFields: [
          "definition.model_params",
          "definition.web_search",
          "guardrails",
          "mission",
          "narrowing.odoo",
          "narrowing.email",
          "model_config_id",
          "runtime_ref",
        ],
        currentVersionNo: 3,
      });
      renderBar(
        <LanguageProvider>
          <AgentPublishBar agentId="ag-1" mayManage={true} />
        </LanguageProvider>,
      );
      expect(
        await screen.findByText(
          "Geändert: Anweisungen, Modell, Modelleinstellungen, Websuche, Tools, Laufzeitumgebung, Regeln",
        ),
      ).toBeTruthy();
    } finally {
      window.localStorage.removeItem("oc8-lang");
    }
  });

  it("names a field it has no label for by its key", async () => {
    getMock.mockResolvedValue({
      dirty: true,
      changedFields: ["definition.something_new"],
      currentVersionNo: 3,
    });
    renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
    expect(await screen.findByText("Changed: something_new")).toBeTruthy();
  });

  it("says one change in the singular", async () => {
    getMock.mockResolvedValue({
      dirty: true,
      changedFields: ["mission"],
      currentVersionNo: 3,
    });
    renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
    // Exact text, not a regex probing for "not followed by s": the count and
    // the "running: vN" note are separate DOM nodes (the latter is its own
    // <span>), so @testing-library's default text matcher -- which only reads
    // an element's OWN text nodes, not descendants' -- sees "1 unpublished
    // change" on its own with nothing trailing it to test a lookahead against.
    expect(await screen.findByText("1 unpublished change")).toBeTruthy();
  });

  it("sends the current version number as the expected one when publishing", async () => {
    getMock.mockResolvedValue({
      dirty: true,
      changedFields: ["mission"],
      currentVersionNo: 3,
    });
    postMock.mockResolvedValue({ id: "v4", versionNo: 4 });
    renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
    fireEvent.click(await screen.findByRole("button", { name: /publish/i }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith("/agents/ag-1/versions", {
        note: undefined,
        expectedCurrentVersionNo: 3,
      }),
    );
    await waitFor(() => expect(toastSuccess).toHaveBeenCalled());
  });

  it("surfaces a 409 as a refetch instruction rather than a generic error", async () => {
    getMock.mockResolvedValue({
      dirty: true,
      changedFields: ["mission"],
      currentVersionNo: 3,
    });
    postMock.mockRejectedValue(apiError(409, { error: "stale_version", expected: 3, current: 5 }));
    renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
    fireEvent.click(await screen.findByRole("button", { name: /publish/i }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    const description = String(toastError.mock.calls[0]?.[1]?.description ?? "");
    expect(description).toMatch(/v5/);
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  it("opens the diff against the working copy when Review is clicked", async () => {
    getMock.mockImplementation((url: string) => {
      if (url.includes("draft-status")) {
        return Promise.resolve({
          dirty: true,
          changedFields: ["mission"],
          currentVersionNo: 3,
        });
      }
      if (url.includes("/versions/diff")) {
        return Promise.resolve({
          fromVersionNo: 3,
          toVersionNo: null,
          entries: [{ field: "mission", before: "old", after: "new" }],
        });
      }
      throw new Error(`unexpected GET ${url}`);
    });
    renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
    fireEvent.click(await screen.findByRole("button", { name: /review/i }));
    // `from` is the CURRENT version and `to` is omitted -- the right-hand side
    // is the unpublished draft.
    await waitFor(() => expect(getMock).toHaveBeenCalledWith("/agents/ag-1/versions/diff?from=3"));
    expect(await screen.findByText("mission")).toBeTruthy();
    expect(await screen.findByText("old")).toBeTruthy();
    expect(await screen.findByText("new")).toBeTruthy();
  });

  it("hides Publish from a caller who may not publish", async () => {
    getMock.mockResolvedValue({
      dirty: true,
      changedFields: ["mission"],
      currentVersionNo: 3,
    });
    mayMock.mockReturnValue(false);
    renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
    expect(await screen.findByRole("button", { name: /review/i })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /publish/i })).toBeNull();
  });

  it("hides Publish from a caller who may not write this agent", async () => {
    getMock.mockResolvedValue({
      dirty: true,
      changedFields: ["mission"],
      currentVersionNo: 3,
    });
    renderBar(<AgentPublishBar agentId="ag-1" mayManage={false} />);
    expect(await screen.findByRole("button", { name: /review/i })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /publish/i })).toBeNull();
  });

  describe("test results", () => {
    const dirty = { dirty: true, changedFields: ["mission"], currentVersionNo: 3 };
    const suite = (over: Record<string, unknown> = {}) => ({
      id: "s1",
      state: "done",
      passed: 8,
      failed: 1,
      errored: 0,
      total: 9,
      ...over,
    });
    const tests = (over: Record<string, unknown> = {}) => ({
      available: true,
      gate: "warn",
      mayChangeGate: false,
      cases: [{ id: "c1", lastResult: { verdict: "pass", suiteId: "s1" } }],
      latestSuite: null,
      draftSuite: suite(),
      publishAllowed: true,
      blockReason: null,
      ...over,
    });
    /** What the backend's gate (`evaluate_block`) says for a refused draft. */
    const refused = (blockReason = "1 of 9 tests did not pass.") => ({
      publishAllowed: false,
      blockReason,
    });
    function serve(testsBody: Record<string, unknown>) {
      getMock.mockImplementation((url: string) =>
        Promise.resolve(url.endsWith("/tests") ? testsBody : dirty),
      );
    }

    it("shows the draft's result and only warns in warn mode", async () => {
      serve(tests());
      renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      expect(await screen.findByText("Tests: 8/9 passed")).toBeTruthy();
      expect(screen.getByText("Not every test passes. You can still publish.")).toBeTruthy();
      const publish = screen.getByRole("button", { name: /^publish$/i }) as HTMLButtonElement;
      expect(publish.disabled).toBe(false);
    });

    it("says the draft is not tested yet", async () => {
      serve(tests({ draftSuite: null }));
      renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      expect(await screen.findByText("Draft not tested yet")).toBeTruthy();
    });

    it("says tests are running", async () => {
      serve(tests({ draftSuite: suite({ state: "running", passed: 2, failed: 0 }) }));
      renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      expect(await screen.findByText("Tests running…")).toBeTruthy();
    });

    it("shows nothing about tests when they are unavailable or there are no cases", async () => {
      serve(tests({ available: false }));
      const first = renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      await screen.findByText("1 unpublished change");
      expect(screen.queryByText(/Tests: /)).toBeNull();
      first.unmount();
      serve(tests({ cases: [] }));
      renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      await screen.findByText("1 unpublished change");
      expect(screen.queryByText(/Tests: /)).toBeNull();
      expect(screen.queryByText("Draft not tested yet")).toBeNull();
    });

    it("disables Publish in block mode until the draft passes, and offers Run tests", async () => {
      serve(tests({ gate: "block", ...refused() }));
      postMock.mockResolvedValue({ id: "s2" });
      renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      expect(await screen.findByText("Publishing is blocked until all tests pass")).toBeTruthy();
      const publish = screen.getByRole("button", { name: /^publish$/i }) as HTMLButtonElement;
      expect(publish.disabled).toBe(true);
      fireEvent.click(screen.getByRole("button", { name: "Run tests" }));
      await waitFor(() =>
        expect(postMock).toHaveBeenCalledWith("/agents/ag-1/test-suites", undefined),
      );
    });

    it("keeps Publish disabled in block mode while a case has not run against the draft", async () => {
      serve(
        tests({
          gate: "block",
          ...refused("This configuration has not been tested yet."),
          draftSuite: suite({ id: "s1", passed: 1, failed: 0 }),
          cases: [
            { id: "c1", lastResult: { verdict: "pass", suiteId: "s1" } },
            { id: "c2", lastResult: null },
          ],
        }),
      );
      renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      expect(await screen.findByText("Draft not tested yet")).toBeTruthy();
      expect(
        (screen.getByRole("button", { name: /^publish$/i }) as HTMLButtonElement).disabled,
      ).toBe(true);
      expect(screen.getByRole("button", { name: "Run tests" })).toBeTruthy();
    });

    it("says a failed suite could not run and blocks in block mode", async () => {
      serve(
        tests({
          gate: "block",
          ...refused("This configuration has not been tested yet."),
          draftSuite: suite({ state: "failed", passed: 0, failed: 0 }),
        }),
      );
      renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      expect(await screen.findByText("Tests could not run")).toBeTruthy();
      expect(screen.queryByText(/0\/0/)).toBeNull();
      expect(
        (screen.getByRole("button", { name: /^publish$/i }) as HTMLButtonElement).disabled,
      ).toBe(true);
    });

    it("enables Publish in block mode once every test passes", async () => {
      serve(tests({ gate: "block", draftSuite: suite({ passed: 9, failed: 0 }) }));
      renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      expect(await screen.findByText("Tests: 9/9 passed")).toBeTruthy();
      const publish = screen.getByRole("button", { name: /^publish$/i }) as HTMLButtonElement;
      expect(publish.disabled).toBe(false);
      expect(screen.queryByRole("button", { name: "Run tests" })).toBeNull();
    });

    it("takes the block decision from the server, not from the results it shows", async () => {
      // The results alone look fine; the server's gate still refuses.
      serve(tests({ gate: "block", draftSuite: suite({ passed: 9, failed: 0 }), ...refused("x") }));
      const first = renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      expect(await screen.findByText("Tests: 9/9 passed")).toBeTruthy();
      expect(screen.getByText("Publishing is blocked until all tests pass")).toBeTruthy();
      expect(
        (screen.getByRole("button", { name: /^publish$/i }) as HTMLButtonElement).disabled,
      ).toBe(true);
      first.unmount();
      // And the other way round: the server allows, so Publish is enabled.
      serve(tests({ gate: "block" }));
      renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      expect(await screen.findByText("Tests: 8/9 passed")).toBeTruthy();
      expect(screen.queryByText("Publishing is blocked until all tests pass")).toBeNull();
      expect(
        (screen.getByRole("button", { name: /^publish$/i }) as HTMLButtonElement).disabled,
      ).toBe(false);
    });

    it("words a hook refusal from the test gate like the block text", async () => {
      serve(tests({ draftSuite: suite({ passed: 9, failed: 0 }) }));
      postMock.mockRejectedValue(
        apiError(422, { error: "publish_hook_rejected", hook: "agent_tests", reason: "2 failed" }),
      );
      renderBar(<AgentPublishBar agentId="ag-1" mayManage={true} />);
      fireEvent.click(await screen.findByRole("button", { name: /^publish$/i }));
      await waitFor(() => expect(toastError).toHaveBeenCalled());
      expect(toastError.mock.calls[0]?.[1]?.description).toBe(
        "Publishing is blocked until all tests pass",
      );
    });
  });
});
