// TanStack Query hooks for an agent's test cases, rehearsal suites and publish
// gate (backend api/v1/agent_tests.py). Same thin shape as lib/agent-versions.ts:
// no client-side suite state machine -- the server says what is running, and the
// live event "agent_test.suite" (lib/live/apply-event.ts) refreshes these keys.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";

export type TestVerdict = "pending" | "pass" | "fail" | "error";
export type TestGate = "warn" | "block";
export type TestSuiteState = "queued" | "running" | "done" | "failed";

/** What a simulated call would have asked a person for in a real run. */
export type WouldAsk = "approval" | "user" | "web_access" | "account";

/** One tool call of a rehearsal run, verbatim from the run DTO. */
export interface TestToolCall {
  tool?: string;
  state?: string;
  step?: number;
  simulated?: boolean;
  /** What a real run would have waited for (backend agent/rehearsal.py). */
  wouldAsk?: WouldAsk;
  [key: string]: unknown;
}

export interface AgentTestResult {
  suiteId: string;
  caseId: string;
  title: string;
  verdict: TestVerdict;
  reason: string | null;
  runId: string | null;
  answer: string | null;
  toolCalls: TestToolCall[];
  /** True when the caller may not see this agent's runs: no answer, reason or
   *  tool arguments, only the verdict and the tool names. */
  detailsHidden: boolean;
}

export interface AgentTestCase {
  id: string;
  title: string;
  input: string;
  expectation: string;
  source: "manual" | "feedback";
  lastResult: AgentTestResult | null;
}

export interface AgentTestSuite {
  id: string;
  agentVersionId: string | null;
  trigger: "manual" | "publish";
  state: TestSuiteState;
  passed: number;
  failed: number;
  errored: number;
  total: number;
  tokensIn: number;
  tokensOut: number;
  startedBy: string | null;
  startedAt: string;
  finishedAt: string | null;
  results: AgentTestResult[];
}

export interface AgentTests {
  available: boolean;
  gate: TestGate;
  mayChangeGate: boolean;
  cases: AgentTestCase[];
  latestSuite: AgentTestSuite | null;
  draftSuite: AgentTestSuite | null;
  /** Whether a person may publish the current draft now -- the backend
   *  gate's own decision (`agent_tests/gate.py` `evaluate_block`). Only a
   *  "block" gate ever says false. */
  publishAllowed: boolean;
  /** Why the gate refuses, when it does (backend wording). */
  blockReason: string | null;
}

export interface TestCaseInput {
  title: string;
  input: string;
  expectation: string;
}

export const agentTestKeys = {
  list: (agentId: string) => ["agents", agentId, "tests"] as const,
  suite: (agentId: string, suiteId: string) => ["agents", agentId, "test-suites", suiteId] as const,
};

export function useAgentTests(agentId: string, opts: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: agentTestKeys.list(agentId),
    queryFn: () => api.get<AgentTests>(`/agents/${agentId}/tests`),
    enabled: !!agentId && (opts.enabled ?? true),
    // A running suite also arrives as a live event; polling covers a dropped socket.
    refetchInterval: (q) => {
      const s = q.state.data?.latestSuite?.state;
      return s === "queued" || s === "running" ? 4000 : false;
    },
  });
}

export function useTestSuite(agentId: string, suiteId: string | null) {
  return useQuery({
    queryKey: agentTestKeys.suite(agentId, suiteId ?? ""),
    queryFn: () => api.get<AgentTestSuite>(`/agents/${agentId}/test-suites/${suiteId}`),
    enabled: !!agentId && !!suiteId,
  });
}

function useRefreshTests(agentId: string) {
  const qc = useQueryClient();
  return () => {
    qc.invalidateQueries({ queryKey: agentTestKeys.list(agentId) });
    qc.invalidateQueries({ queryKey: ["agents", agentId, "test-suites"] });
    qc.invalidateQueries({ queryKey: ["agents", agentId, "versions"] });
  };
}

export function useCreateTestCase(agentId: string) {
  const refresh = useRefreshTests(agentId);
  return useMutation({
    mutationFn: (
      body: TestCaseInput & { source?: "manual" | "feedback"; sourceMessageId?: string },
    ) => api.post<AgentTestCase>(`/agents/${agentId}/tests`, body),
    onSuccess: refresh,
  });
}

export function useUpdateTestCase(agentId: string) {
  const refresh = useRefreshTests(agentId);
  return useMutation({
    mutationFn: ({ caseId, ...body }: Partial<TestCaseInput> & { caseId: string }) =>
      api.patch<AgentTestCase>(`/agents/${agentId}/tests/${caseId}`, body),
    onSuccess: refresh,
  });
}

export function useArchiveTestCase(agentId: string) {
  const refresh = useRefreshTests(agentId);
  return useMutation({
    mutationFn: (caseId: string) => api.delete<void>(`/agents/${agentId}/tests/${caseId}`),
    onSuccess: refresh,
  });
}

export function useStartTestSuite(agentId: string) {
  const refresh = useRefreshTests(agentId);
  return useMutation({
    mutationFn: () => api.post<AgentTestSuite>(`/agents/${agentId}/test-suites`),
    onSuccess: refresh,
  });
}

export function useSetTestGate(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (gate: TestGate) => api.put<AgentTests>(`/agents/${agentId}/test-gate`, { gate }),
    onSuccess: (tab) => qc.setQueryData(agentTestKeys.list(agentId), tab),
  });
}
