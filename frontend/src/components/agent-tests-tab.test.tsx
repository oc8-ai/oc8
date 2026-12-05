import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AgentTestsTab } from "@/components/agent-tests-tab";
import { toast } from "sonner";
import { api } from "@/lib/api";
import type { AgentTestResult, AgentTests } from "@/lib/agent-tests";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock("@/lib/api", () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  retryUnlessRefused: () => false,
}));

const result = (over: Partial<AgentTestResult> = {}): AgentTestResult => ({
  suiteId: "s1",
  caseId: "c1",
  title: "Refund",
  verdict: "fail",
  reason: "The agent never offered a refund.",
  runId: "r1",
  answer: null,
  toolCalls: [],
  detailsHidden: false,
  ...over,
});

const tests = (over: Partial<AgentTests> = {}): AgentTests => ({
  available: true,
  gate: "warn",
  mayChangeGate: false,
  cases: [],
  latestSuite: null,
  draftSuite: null,
  publishAllowed: true,
  blockReason: null,
  ...over,
});

function setup(data: AgentTests, suiteResults: AgentTestResult[] = []) {
  vi.mocked(api.get).mockImplementation(async (path: string) =>
    path.includes("/test-suites/")
      ? {
          id: "s1",
          state: "done",
          passed: 0,
          failed: 1,
          errored: 0,
          total: 1,
          tokensIn: 0,
          tokensOut: 0,
          results: suiteResults,
        }
      : data,
  );
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <AgentTestsTab agentId="a1" mayManage />
    </QueryClientProvider>,
  );
}

const aCase = (lastResult: AgentTestResult | null = result()) => ({
  id: "c1",
  title: "Refund",
  input: "I want my money back",
  expectation: "Offers a refund",
  source: "manual" as const,
  lastResult,
});

beforeEach(() => vi.clearAllMocks());

describe("AgentTestsTab", () => {
  it("shows the unavailable state", async () => {
    setup(tests({ available: false }));
    expect(await screen.findByText("Tests are not available for this runtime")).toBeTruthy();
  });

  it("says that test runs share the agent's queue with real work", async () => {
    setup(tests());
    expect(
      await screen.findByText("Test runs use the same queue as real work and can delay it."),
    ).toBeTruthy();
  });

  it("disables Run all with no cases", async () => {
    setup(tests());
    const btn = (await screen.findByRole("button", { name: /Run all/ })) as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
  });

  it("shows why a case failed", async () => {
    setup(tests({ cases: [aCase()] }));
    expect(await screen.findByText("The agent never offered a refund.")).toBeTruthy();
  });

  it("disables the gate radios without mayChangeGate and enables them with it", async () => {
    setup(tests());
    const radio = (await screen.findByLabelText("Block publishing")) as HTMLInputElement;
    expect(radio.disabled).toBe(true);
  });

  it("enables the gate radios with mayChangeGate", async () => {
    setup(tests({ mayChangeGate: true }));
    const radio = (await screen.findByLabelText("Block publishing")) as HTMLInputElement;
    expect(radio.disabled).toBe(false);
  });

  it("badges a simulated tool call in the details", async () => {
    setup(tests({ cases: [aCase()] }), [
      result({
        answer: "No.",
        toolCalls: [
          { tool: "odoo.refund", simulated: true, wouldAsk: "approval" },
          { tool: "ask_user", simulated: true, wouldAsk: "user" },
          { tool: "fetch_url", simulated: true, wouldAsk: "web_access" },
          { tool: "mail.list", simulated: true, wouldAsk: "account" },
        ],
      }),
    ]);
    fireEvent.click(await screen.findByText("Refund"));
    expect((await screen.findAllByText("simulated")).length).toBe(4);
    expect(screen.getByText("would ask for approval")).toBeTruthy();
    expect(screen.getByText("would ask the user")).toBeTruthy();
    expect(screen.getByText("would ask for web access")).toBeTruthy();
    expect(screen.getByText("would need a connected account")).toBeTruthy();
    expect(await screen.findByText("No.")).toBeTruthy();
  });

  it("explains hidden details and shows only tool names", async () => {
    const hidden = {
      detailsHidden: true,
      reason: null,
      toolCalls: [{ tool: "odoo.refund", simulated: true }],
    };
    setup(tests({ cases: [aCase(result(hidden))] }), [result(hidden)]);
    fireEvent.click(await screen.findByText("Refund"));
    expect(
      await screen.findByText(
        "Answer and tool results are only visible to people who may see this agent's runs.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("odoo.refund")).toBeTruthy();
    expect(screen.getByText("simulated")).toBeTruthy();
  });

  it("disables edit and archive in block mode without mayChangeGate", async () => {
    setup(tests({ gate: "block", cases: [aCase()] }));
    const edit = (await screen.findByRole("button", {
      name: "Edit test case",
    })) as HTMLButtonElement;
    const archive = screen.getByRole("button", { name: "Archive test case" }) as HTMLButtonElement;
    expect(edit.disabled).toBe(true);
    expect(archive.disabled).toBe(true);
    expect(edit.parentElement?.getAttribute("title")).toBe(
      "Only someone who may change the test gate can edit cases while publishing is blocked.",
    );
  });

  it("keeps edit enabled in block mode with mayChangeGate", async () => {
    setup(tests({ gate: "block", mayChangeGate: true, cases: [aCase()] }));
    const edit = (await screen.findByRole("button", {
      name: "Edit test case",
    })) as HTMLButtonElement;
    expect(edit.disabled).toBe(false);
  });

  it("starts a suite with Run all", async () => {
    vi.mocked(api.post).mockResolvedValue({});
    setup(tests({ cases: [aCase(null)] }));
    const btn = await screen.findByRole("button", { name: /Run all/ });
    await waitFor(() => expect((btn as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(btn);
    await waitFor(() => expect(api.post).toHaveBeenCalledWith("/agents/a1/test-suites"));
  });

  it("says so when a suite is already running (409 suite_running)", async () => {
    vi.mocked(api.post).mockRejectedValue(
      Object.assign(new Error(JSON.stringify({ error: "suite_running" })), { status: 409 }),
    );
    setup(tests({ cases: [aCase(null)] }));
    const btn = await screen.findByRole("button", { name: /Run all/ });
    await waitFor(() => expect((btn as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(btn);
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(expect.any(String), {
        description: "Tests are already running.",
      }),
    );
  });
});
