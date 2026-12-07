// What the Flows page needs beyond the plain flow hooks in lib/hooks.ts: the
// agents a flow's agent stage may run, the server's refusals in readable form,
// and the parts of a stored spec the run view links from.

import { useQueries } from "@tanstack/react-query";
import { api, ApiError } from "@/lib/api";
import { agentBatchKeys, type AgentBatches } from "@/lib/agent-batches";
import { useAgents, type FlowStageKind } from "@/lib/hooks";

type Tr = (en: string, de: string) => string;

/** The agents an agent stage may run: published, on a built-in runtime, and
 *  startable by this person. There is no list endpoint that says so, so this
 *  asks each agent what its Batch tab asks (`GET /agents/{id}/batches`:
 *  `available` = published on a built-in runtime, `mayStart` = in the
 *  caller's start reach), the same rule the server applies to a flow. Only
 *  asked while `enabled`, i.e. while the form has an agent stage. */
export function useFlowStartableAgents(enabled: boolean) {
  const list = useAgents({ pageSize: 200 });
  const agents = list.data?.items ?? [];
  const checks = useQueries({
    queries: agents.map((a) => ({
      queryKey: agentBatchKeys.list(a.id),
      queryFn: () => api.get<AgentBatches>(`/agents/${a.id}/batches`),
      enabled,
      retry: false,
      staleTime: 30_000,
    })),
  });
  return {
    agents: agents
      .filter((_, i) => {
        const data = checks[i]?.data;
        return !!data && data.available && data.mayStart;
      })
      .map((a) => ({ id: a.id, name: a.name })),
    isLoading: list.isLoading || (enabled && checks.some((c) => c.isLoading)),
  };
}

export interface FlowRefusal {
  message: string;
  /** One line per agent or stage the server named. */
  lines: string[];
}

type RefusalDetail = {
  error?: string;
  message?: string;
  agents?: { agentId: string; reason: string }[];
  stages?: { stageId: string; reason: string }[];
};

/** A publish or start refusal, readable: a 403 names each agent the caller
 *  may not start, a 400 each approval stage whose department cannot decide. */
export function describeFlowRefusal(
  err: unknown,
  t: Tr,
  agentName: (id: string) => string,
): FlowRefusal {
  const detail =
    err instanceof ApiError
      ? ((err.body as { detail?: unknown } | undefined)?.detail as RefusalDetail | undefined)
      : undefined;
  if (detail && typeof detail === "object" && detail.error === "agents_not_startable") {
    return {
      message: t(
        "You may not start every agent this flow runs",
        "Du darfst nicht jeden Agenten starten, den dieser Flow ausführt",
      ),
      lines: (detail.agents ?? []).map((a) => `${agentName(a.agentId)}: ${a.reason}`),
    };
  }
  if (detail && typeof detail === "object" && detail.error === "approval_department_unusable") {
    return {
      message: t(
        "An approval stage asks a department that cannot decide",
        "Eine Freigabe-Stufe fragt eine Abteilung, die nicht entscheiden kann",
      ),
      lines: (detail.stages ?? []).map((s) =>
        t(`Stage '${s.stageId}': ${s.reason}`, `Stufe '${s.stageId}': ${s.reason}`),
      ),
    };
  }
  return { message: err instanceof Error ? err.message : String(err), lines: [] };
}

export interface SpecStageRef {
  id: string;
  kind: FlowStageKind;
  agentId?: string;
  departmentId?: string;
  handoffType?: string;
}

/** The stages of a stored spec, as far as the page links from them. */
export function specStages(spec: Record<string, unknown> | undefined): SpecStageRef[] {
  const stages = (spec?.stages ?? []) as {
    id: string;
    kind?: FlowStageKind;
    agent?: { agent_id?: string };
    approval?: { department_id?: string };
    handoff?: { type?: string; to_department_id?: string };
  }[];
  return stages.map((s) => ({
    id: s.id,
    kind: s.kind ?? "handoff",
    agentId: s.agent?.agent_id,
    departmentId: s.approval?.department_id ?? s.handoff?.to_department_id,
    handoffType: s.handoff?.type,
  }));
}
