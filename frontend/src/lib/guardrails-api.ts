// TanStack Query hooks for an agent's rules ("Was darf er?"): backend
// `api/v1/agent_guardrails.py`.
//
// A save never waits for a check: the backend settles statuses in the
// background, so `useAgentGuardrails` polls `GET` while any rule is still
// `pending`, backing off from 2 s to 30 s, and stops once none is.
//
// The catalog, check and interpret routes serve the hire wizard too, before
// there is an agent: each names the agent (`agentId`) or the department a new
// one is hired into (`departmentId`). Without one they answer 422, so the
// hooks refuse to call without one.

import { useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "@/lib/api";
import {
  ruleForSave,
  type AgentGuardrails,
  type ConnectionActions,
  type GuardrailRule,
  type GuardrailSet,
  type RuleCheck,
  type RuleDraft,
  type RuleScope,
  type RuleWithStatus,
} from "@/lib/guardrail-rules";

/** Whom a catalog, check or interpret call is for: the agent being edited,
 *  or the department a new one is hired into. */
export type GuardrailTarget = { agentId: string } | { departmentId: string };

export const guardrailKeys = {
  agent: (agentId: string) => ["agents", agentId, "guardrails"] as const,
  catalog: (target: GuardrailTarget | null, connections: readonly string[]) =>
    ["guardrails", "catalog", target, [...connections].sort()] as const,
};

/** Polling while a status is pending: 2 s, doubling, at most 30 s. */
export const POLL_START_MS = 2000;
export const POLL_MAX_MS = 30_000;

export function pollDelay(attempt: number): number {
  return Math.min(POLL_START_MS * 2 ** attempt, POLL_MAX_MS);
}

export function anyPending(rules: readonly RuleWithStatus[] | undefined): boolean {
  return (rules ?? []).some((r) => r.status.check === "pending");
}

/** The agent's working-copy rules with their statuses, its actions and the
 *  admin's rows; polls while a status is pending. */
export function useAgentGuardrails(agentId: string | null | undefined) {
  const attempts = useRef(0);
  return useQuery({
    queryKey: guardrailKeys.agent(agentId ?? ""),
    queryFn: () => api.get<AgentGuardrails>(`/agents/${agentId}/guardrails`),
    enabled: Boolean(agentId),
    refetchInterval: (query) => {
      if (!anyPending(query.state.data?.rules)) {
        attempts.current = 0;
        return false;
      }
      const delay = pollDelay(attempts.current);
      attempts.current += 1;
      return delay;
    },
  });
}

/** The set as `PUT` takes it: no statuses, no locks. */
export function setForSave(set: GuardrailSet): Required<GuardrailSet> {
  return { schemaVersion: 1, basic: set.basic, rules: set.rules.map(ruleForSave) };
}

/** Save the working copy; the answer (with fresh statuses) replaces the
 *  cached rules. Never waits for a check. */
export function useSaveAgentGuardrails(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (set: GuardrailSet) =>
      api.put<AgentGuardrails>(`/agents/${agentId}/guardrails`, setForSave(set)),
    onSuccess: (saved) => {
      qc.setQueryData(guardrailKeys.agent(agentId), saved);
      void qc.invalidateQueries({ queryKey: ["agents", agentId, "draft-status"] });
    },
  });
}

export interface GuardrailCatalog {
  actions: ConnectionActions[];
  internalDomains: string[];
}

/** The actions of `connections` for `target` (the wizard has no agent yet:
 *  each action shows its state under the default set). */
export function useGuardrailCatalog(
  connections: readonly string[],
  target: GuardrailTarget | null,
) {
  return useQuery({
    queryKey: guardrailKeys.catalog(target, connections),
    queryFn: () =>
      api.post<GuardrailCatalog>("/guardrails/catalog", {
        connections: [...connections],
        ...target,
      }),
    enabled: target !== null,
  });
}

interface DraftDTO {
  draft: GuardrailRule & { status?: unknown; locked?: boolean };
  understoodAs: { de?: string; en?: string };
  via: "instant" | "model";
  hints?: string[];
}

/** A `GuardrailDraftDTO` as a `RuleDraft`. */
export function draftFromDTO(dto: DraftDTO): RuleDraft {
  return {
    rule: ruleForSave(dto.draft),
    understoodAsDe: dto.understoodAs.de ?? "",
    understoodAsEn: dto.understoodAs.en ?? "",
    via: dto.via,
    hints: dto.hints ?? [],
  };
}

export interface InterpretInput {
  text: string;
  scopeHint?: RuleScope;
  connections: readonly string[];
  target: GuardrailTarget;
}

/** Free text read as a rule (the instant parser, else the interpreter);
 *  `null` when neither reads it (422 `not_understood`). */
export function useInterpretRule() {
  return useMutation({
    mutationFn: async (input: InterpretInput): Promise<RuleDraft | null> => {
      try {
        const dto = await api.post<DraftDTO>("/guardrails/interpret", {
          text: input.text,
          scopeHint: input.scopeHint,
          connections: [...input.connections],
          ...input.target,
        });
        return draftFromDTO(dto);
      } catch (error) {
        const body = error instanceof ApiError ? (error.body as { detail?: unknown }) : null;
        const detail = body?.detail as { error?: unknown } | undefined;
        if (
          error instanceof ApiError &&
          error.status === 422 &&
          detail?.error === "not_understood"
        ) {
          return null;
        }
        throw error;
      }
    },
  });
}

export interface CheckedRule {
  id: string;
  check: RuleCheck;
  detail: Record<string, unknown>;
}

export interface CheckInput {
  rules: readonly GuardrailRule[];
  connections: readonly string[];
  target: GuardrailTarget;
}

/** Each rule's check status against the named connections (stateless, for
 *  the hire wizard). */
export function useCheckRules() {
  return useMutation({
    mutationFn: (input: CheckInput) =>
      api.post<CheckedRule[]>("/guardrails/check", {
        rules: input.rules.map(ruleForSave),
        connections: [...input.connections],
        ...input.target,
      }),
  });
}
