// TanStack Query hooks for the agent detail page. Split from hooks.ts to
// avoid colliding with in-flight edits there — this module owns its own
// query functions but reuses the ["agents", id] key that hooks.ts and the
// live event patcher (live/apply-event.ts, "agent.status") already target,
// so this data stays live without any changes to the shared file.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { ToolPolicy } from "@/lib/hooks";

// Mirrors backend AgentDetailDTO (backend/src/oc8/schemas/dto.py), camelCase
// over the wire via CamelModel. Extends the AgentDTO fields inline.
export interface AgentDetail {
  id: string;
  name: string;
  role: string;
  llm: string;
  provider: string;
  status: string; // running | warning | error | paused | waiting_for_task (see mapAgentStatus in live/apply-event.ts)
  /** Nothing starts it automatically (`Pausieren`). Not `status === "paused"`:
   *  a new agent's "stopped" shows as paused without being one. */
  paused?: boolean;
  /** "manual" (a person paused it) or "budget" (only the budget lifts it). */
  pauseReason?: string | null;
  tools: string[];
  lastAction: string;
  lastRun: string;
  tasksToday: number;
  guardrails: string[];
  schedule: string;
  avatarColor: string;
  departmentId: string | null;
  modelConfigId: string | null;
  isLead: boolean;
  mission: string;
  /** A personal agent read by someone other than its owner: metadata only.
   *  The mission and the other content fields are blank because they are
   *  private, not because the agent has none. */
  contentHidden?: boolean;
  departmentName: string | null;
  // Inherited from AgentDTO (backend/src/oc8/schemas/dto.py) -- opening
  // questions the composer offers on an empty conversation (§5.3). Was
  // missing from this type even though AgentDetailDTO already sends it on
  // the wire; added for the Conversation composer's next-step chips (Task 16).
  // Optional (like mock-data.ts's Agent.promptStarters) so the existing
  // AgentDetail test fixtures that predate this field don't all need editing.
  promptStarters?: string[];
  effectiveTools: Record<string, ToolPolicy>;
  departmentFrameTools: Record<string, ToolPolicy>;
  // The agent's own narrowing["tools"] row, verbatim -- not intersected with
  // role_rights the way effectiveTools is. Use this (falling back to
  // departmentFrameTools), never effectiveTools, when resaving fields a
  // panel doesn't itself edit: effectiveTools dips whenever role_rights
  // does, and re-persisting that dip bakes it into narrowing permanently.
  narrowingTools: Record<string, ToolPolicy>;
  // Tool keys this agent has deliberately overridden via its own narrowing
  // save (the ONLY writer of this set is PUT /agents/{id}/narrowing) -- the
  // authoritative "has this agent diverged from the department default"
  // signal, NOT the same as a key merely being present in narrowingTools
  // (every save rewrites every currently-relevant key, touched or not).
  narrowingOverriddenKeys: string[];
  runtimeRef: string | null;
  // The run this agent is on right now, whoever started it. Without it the live
  // log can only follow a run started in this browser tab, so a scheduled run
  // happens invisibly.
  currentRunId: string | null;
  /** That run's state, metadata a reader of a personal agent keeps (R2). */
  currentRunState?: string | null;
  // Per-agent sampling overrides (resolve_params's narrowest-first source,
  // backend/src/oc8/modelrouter/sampling.py). null means "inherit the
  // assigned model's own value", not "use a framework default directly".
  temperature: number | null;
  maxTokens: number | null;
  effort: string | null;
  extra: Record<string, unknown> | null;
  // Per-agent override of the run-loop step budget (agent.engine._max_steps).
  // null means "inherit settings.agent_max_steps", not a literal framework
  // default value.
  maxSteps: number | null;
  // Token limit of one run (definition.max_run_tokens, oc8.agent.run_limits);
  // null inherits the framework default. Absent on older servers.
  maxRunTokens?: number | null;
  // The agent's own "Web search" switch (definition.web_search): whether its
  // runs may search the web when the organisation has a provider. Absent
  // reads as on, like on the server.
  webSearch?: boolean;
  // `agent.learn_from_outcomes`: the agent's "Aus Ergebnissen lernen" switch.
  // Not versioned; takes effect at once. Absent on older servers (reads on).
  learnFromOutcomes?: boolean;
  // `agent.shared_as_template`: offered to the organisation as a template.
  // Not versioned; takes effect at once. Absent on older servers (reads off).
  sharedAsTemplate?: boolean;
  /** Last successful Auto-router tier for this agent (fast|balanced|strong). */
  autoRouterAffinityTier?: string | null;
  // The version that actually runs. Mirrors lib/skills.ts's thin shape -- an id
  // plus the number, no client-side version state machine. Whether the working
  // copy has DRIFTED from it is a separate query (useAgentDraftStatus), because
  // it changes on a different schedule.
  currentVersionId: string | null;
  currentVersionNo: number | null;
}

// Reuses the ["agents", id] key already invalidated by the "agent.status"
// live patcher in live/apply-event.ts, so this query stays live.
export function useAgent(agentId: string) {
  return useQuery({
    queryKey: ["agents", agentId],
    queryFn: () => api.get<AgentDetail>(`/agents/${encodeURIComponent(agentId)}`),
    enabled: !!agentId,
  });
}

// `ToolUsageDTO` (GET /agents/{id}/tool-usage): how much of each
// usage limit the agent has used in the current UTC window. A limit nothing
// has counted against yet has no row (0 used).
export interface ToolUsage {
  toolKey: string;
  tools: string[];
  per: "day" | "hour";
  used: number;
  resetsAt: string;
}

/** The agent's tool narrowing with `key` switched to `enabled` and every
 *  other tool it uses kept as it is -- the body the Tools tab writes. The PUT
 *  replaces the whole narrowing, so every key in use goes in. */
export function toolNarrowing(
  agent: Pick<AgentDetail, "departmentFrameTools" | "effectiveTools" | "narrowingTools">,
  key: string,
  enabled: boolean,
): Record<string, { enabled: boolean; connection_id: string | null }> {
  const frame = agent.departmentFrameTools;
  const effective = agent.effectiveTools;
  const narrowing = agent.narrowingTools;
  const keys = new Set([
    ...Object.keys(frame).filter((k) => frame[k]?.enabled),
    ...Object.keys(effective).filter((k) => !(k in frame)),
    key,
  ]);
  const tools: Record<string, { enabled: boolean; connection_id: string | null }> = {};
  for (const k of keys) {
    const src = narrowing[k] ?? effective[k];
    tools[k] = {
      enabled: k === key ? enabled : !!effective[k]?.enabled,
      connection_id: src?.connectionId ?? null,
    };
  }
  return tools;
}

// PUT /agents/{id}/narrowing expects { narrowing: Record<string, unknown> }
// (NarrowingRequest in backend/src/oc8/schemas/requests.py:23).
export function useUpdateNarrowing(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { narrowing: Record<string, unknown> }) =>
      api.put<AgentDetail>(`/agents/${agentId}/narrowing`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["agents", agentId] });
      qc.invalidateQueries({ queryKey: ["agents"] });
    },
  });
}

// The same PUT for a caller that only learns the agent's id after mounting --
// the hire dialog, granting a tool right after the agent was created.
export function useSetAgentNarrowing() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ agentId, narrowing }: { agentId: string; narrowing: Record<string, unknown> }) =>
      api.put<AgentDetail>(`/agents/${encodeURIComponent(agentId)}/narrowing`, { narrowing }),
    onSuccess: (_data, { agentId }) => {
      qc.invalidateQueries({ queryKey: ["agents", agentId] });
      qc.invalidateQueries({ queryKey: ["agents"] });
    },
  });
}

// PUT /agents/{id}/runtime expects { runtimePluginId: string | null }
// (RuntimeAssignRequest in backend/src/oc8/schemas/requests.py:104) -- an
// absent/null id means "clear, use the built-in default", never "leave
// unchanged". Returns the updated AgentDetail; the ["agents", id] cache is
// still explicitly invalidated (not just replaced from the response) so any
// other component reading this query key re-renders too.
export function useUpdateAgentRuntime(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { runtimePluginId: string | null }) =>
      api.put<AgentDetail>(`/agents/${agentId}/runtime`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["agents", agentId] });
      qc.invalidateQueries({ queryKey: ["agents"] });
    },
  });
}

// PUT /agents/{id}/web-search expects { enabled } (AgentWebSearchRequest in
// backend/src/oc8/schemas/requests.py).
export function useSetAgentWebSearch(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { enabled: boolean }) =>
      api.put<AgentDetail>(`/agents/${encodeURIComponent(agentId)}/web-search`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["agents", agentId] });
      qc.invalidateQueries({ queryKey: ["agents"] });
    },
  });
}

// PUT /agents/{id}/learning expects { enabled }: "Aus Ergebnissen lernen".
export function useSetAgentLearning(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { enabled: boolean }) =>
      api.put<AgentDetail>(`/agents/${encodeURIComponent(agentId)}/learning`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["agents", agentId] });
    },
  });
}

// PUT /agents/{id}/template-sharing expects { enabled } (AgentTemplateSharingRequest).
export function useSetTemplateSharing(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { enabled: boolean }) =>
      api.put<AgentDetail>(`/agents/${encodeURIComponent(agentId)}/template-sharing`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["agents", agentId] });
      qc.invalidateQueries({ queryKey: ["agents"] });
      // The template catalog lists (or no longer lists) it as shared.
      qc.invalidateQueries({ queryKey: ["agent-templates"] });
    },
  });
}
