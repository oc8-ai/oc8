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
//
// Setting up a record rule or an own action is the agent's (editors only):
// `record-fields` lists a tool's record fields with their check paths;
// without any, `record-check-path` names the path the picker reads with,
// `record-sample` lists an example record's field names and types -- never a
// value -- and `record-value` the one value of the field the person chose.
// `own-action` reads words as an own action (a draft, never saved) and
// `retest` tests a record rule again. The reads share a per-agent budget
// (429 `too_many_reads`); `setupError` reads a refusal's code.
//
// Rule suggestions (`api/v1/rule_suggestions.py`): a rule the agent's
// approvals suggest, for editors only (everyone else gets 404). Accepting
// one writes the rule as a hand-made one would; it is published when the
// working copy had no other change and the person may publish, else it
// waits there (`published` false). `suggestionRefusal` reads a refusal's
// code (`stale`, `not_open`, `bound_invalid`, ...).

import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "@/lib/api";
import {
  ruleForSave,
  type AgentGuardrails,
  type CheckPath,
  type ConnectionActions,
  type FieldOption,
  type GuardrailRule,
  type GuardrailSet,
  type OwnAction,
  type RecordValue,
  type RuleCheck,
  type RuleDraft,
  type RuleScope,
  type RuleWithStatus,
  type SampleField,
} from "@/lib/guardrail-rules";

/** Whom a catalog, check or interpret call is for: the agent being edited,
 *  or the department a new one is hired into. */
export type GuardrailTarget = { agentId: string } | { departmentId: string };

export const guardrailKeys = {
  agent: (agentId: string) => ["agents", agentId, "guardrails"] as const,
  suggestions: (agentId: string) => ["agents", agentId, "rule-suggestions"] as const,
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

/** The set as `PUT` takes it: no statuses, no locks; its own actions
 *  always (a `PUT` without them would drop them). */
export function setForSave(set: GuardrailSet): Required<GuardrailSet> {
  return {
    schemaVersion: 1,
    basic: set.basic,
    rules: set.rules.map(ruleForSave),
    ownActions: (set.ownActions ?? []).map(ownActionForSave),
  };
}

/** An own action as `PUT` and `/guardrails/check` take it. */
export function ownActionForSave(a: OwnAction): OwnAction {
  return { id: a.id, label: a.label, connection: a.connection, tool: a.tool, match: a.match };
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
  /** The own actions the rules may name; when sent (even empty), only
   *  these count. */
  ownActions?: readonly OwnAction[];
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
        ...(input.ownActions ? { ownActions: input.ownActions.map(ownActionForSave) } : {}),
      }),
  });
}

// -- setting up a record rule or an own action ---------------------------------------

/** A setup endpoint's refusal: its code (`too_many_reads`,
 *  `invalid_example_id`, `record_unusable`, ...), for `record_unusable` the
 *  reason, and for `too_many_reads` the seconds to wait when the server
 *  said (`Retry-After`); null for anything that is no such refusal. */
export interface SetupRefusal {
  code: string;
  reason?: string;
  retryAfter?: number;
}

export function setupError(error: unknown): SetupRefusal | null {
  if (!(error instanceof ApiError)) return null;
  const detail = (error.body as { detail?: unknown } | undefined)?.detail as
    | { error?: unknown; reason?: unknown }
    | undefined;
  let found: SetupRefusal | null = null;
  if (detail && typeof detail.error === "string") {
    found =
      typeof detail.reason === "string"
        ? { code: detail.error, reason: detail.reason }
        : { code: detail.error };
  } else if (error.status === 429) {
    found = { code: "too_many_reads" };
  }
  if (found?.code === "too_many_reads" && error.retryAfter !== undefined) {
    found.retryAfter = error.retryAfter;
  }
  return found;
}

/** The record fields a rule on `tool` can compare, each with the check path
 *  that reads it; `[]` when the system lists none. */
export function useRecordFields(agentId: string) {
  return useMutation({
    mutationFn: (input: { connection: string; tool: string; entity?: string }) =>
      api.post<FieldOption[]>(`/agents/${agentId}/guardrails/record-fields`, input),
  });
}

/** The check path the picker reads with, from the capa's seam (nothing is
 *  read): the record object, or the chosen `field` once there is one. */
export function useRecordCheckPath(agentId: string) {
  return useMutation({
    mutationFn: (input: { connection: string; tool: string; entity?: string; field?: string }) =>
      api.post<CheckPath>(`/agents/${agentId}/guardrails/record-check-path`, input),
  });
}

export interface RecordReadInput {
  connection: string;
  checkPath: CheckPath;
  exampleId: string | number;
}

/** The field names and types of example record `exampleId` -- never a
 *  value. */
export function useRecordSample(agentId: string) {
  return useMutation({
    // Only the names and types, whatever else an answer carries (D1).
    mutationFn: async (input: RecordReadInput): Promise<SampleField[]> =>
      (await api.post<SampleField[]>(`/agents/${agentId}/guardrails/record-sample`, input)).map(
        ({ path, type }) => ({ path, type: type ?? null }),
      ),
  });
}

/** The value of `checkPath.field` of example record `exampleId`, and
 *  nothing else of it. */
export function useRecordValue(agentId: string) {
  return useMutation({
    // Only the chosen field's value, whatever else an answer carries (D1).
    mutationFn: async (input: RecordReadInput & { boolean?: boolean }): Promise<RecordValue> => {
      const { path, type, value } = await api.post<RecordValue>(
        `/agents/${agentId}/guardrails/record-value`,
        input,
      );
      return { path, type: type ?? null, value: value ?? null };
    },
  });
}

/** An own action read from words (`OwnActionDraftDTO`), never saved. */
export interface OwnActionDraft {
  action: OwnAction;
  understoodAs: { de?: string; en?: string };
  check: { check: RuleCheck; detail: Record<string, unknown> };
}

/** Words read as an own action on one of the agent's connections; `null`
 *  when they are not understood (422 `not_understood`). */
export function useResolveOwnAction(agentId: string) {
  return useMutation({
    mutationFn: async (input: {
      text: string;
      connection?: string;
    }): Promise<OwnActionDraft | null> => {
      try {
        return await api.post<OwnActionDraft>(`/agents/${agentId}/guardrails/own-action`, input);
      } catch (error) {
        if (setupError(error)?.code === "not_understood") return null;
        throw error;
      }
    },
  });
}

/** Test the saved record rule `ruleId` again, on `exampleId` when given;
 *  the rule is pending until the test passes, so the rules are fetched
 *  again (and polled while pending). */
export function useRetestRule(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { ruleId: string; exampleId?: string | number; entity?: string }) =>
      api.post<void>(
        `/agents/${agentId}/guardrails/rules/${encodeURIComponent(input.ruleId)}/retest`,
        {
          ...(input.exampleId === undefined ? {} : { exampleId: input.exampleId }),
          ...(input.entity === undefined ? {} : { entity: input.entity }),
        },
      ),
    onSuccess: () => void qc.invalidateQueries({ queryKey: guardrailKeys.agent(agentId) }),
  });
}

// -- rule suggestions from approvals ---------------------------------------------------

/** Who approved the calls a suggestion counts, as the viewer may see them:
 *  a name, or `you` for the viewer's own approvals (named or not). */
export interface SuggestionApprover {
  name: string | null;
  you: boolean;
  count: number;
}

/** `RuleSuggestionDTO`: a rule the agent's approvals suggest for one action
 *  and tier. Bounds and values are JSON numbers; only `valueKind` "eur" is
 *  shown as money. */
export interface RuleSuggestion {
  id: string;
  agentId: string;
  connection: string;
  connectionLabel: string;
  tool: string;
  toolLabel: string;
  ownAction: string | null;
  ownActionLabel: string | null;
  tier: "write" | "outward";
  /** "domains": on its own to the proposed recipient domains, to everyone
   *  else with approval. */
  pattern: "always" | "up_to" | "domains";
  /** A new learned rule, or the person's own bound raised (old -> new). */
  change: "new_rule" | "raise_bound";
  bound: number | null;
  oldBound: number | null;
  valueKind: "eur" | "number";
  fieldLabel: string | null;
  approved: number;
  rejected: number;
  highestApproved: number | null;
  lowestRejected: number | null;
  approvers: SuggestionApprover[];
  /** The approvals of everyone the viewer may not see by name. */
  others: number;
  /** A "domains" one: the proposed recipient domains, sorted, the already
   *  accepted ones included (D1: domains only, never an address). */
  domains: string[];
  /** Those of `domains` the action's learned rule already holds. */
  acceptedDomains: string[];
  /** The new domains' approval counts, sorted by domain. */
  domainCounts: { domain: string; approved: number }[];
  /** The tool sends irreversibly: accepting needs `acknowledgeIrreversible`
   *  in place of the outward tick (display only; the server decides). */
  irreversibleSend: boolean;
  state: "open" | "accepted" | "declined" | "superseded";
  ruleId: string | null;
  /** Whether the accepted rule is published; null until accepted. */
  published: boolean | null;
  createdAt: string;
}

/** A suggestion route's own refusal code (`{detail: {code}}`); null for
 *  anything else (a refused rule set answers `{detail: {error}}`). */
export function suggestionRefusal(error: unknown): string | null {
  if (!(error instanceof ApiError)) return null;
  const detail = (error.body as { detail?: unknown } | undefined)?.detail as
    | { code?: unknown }
    | undefined;
  return detail && typeof detail.code === "string" ? detail.code : null;
}

/** The agent's open suggestions, oldest first; only asked when `enabled`
 *  (the person may edit the agent). */
export function useRuleSuggestions(agentId: string, enabled: boolean) {
  return useQuery({
    queryKey: guardrailKeys.suggestions(agentId),
    queryFn: () => api.get<RuleSuggestion[]>(`/agents/${agentId}/rule-suggestions`),
    enabled: enabled && Boolean(agentId),
  });
}

export interface AcceptSuggestionInput {
  id: string;
  /** "Grenze ändern": any positive number (an "up to" only), as the exact
   *  decimal string `parseBound` gives; the server reads it as a Decimal. */
  bound?: string;
  /** The tick an outward suggestion needs; never stored. */
  acknowledgeOutward?: boolean;
  /** "Domains ändern" (a "domains" one only): the domains kept, a non-empty
   *  subset of the proposal; sent only when given. */
  domains?: string[];
  /** The stronger acknowledgement that replaces the outward tick on a tool
   *  that sends irreversibly; sent only when true. */
  acknowledgeIrreversible?: boolean;
}

function settledSuggestion(qc: ReturnType<typeof useQueryClient>, agentId: string) {
  void qc.invalidateQueries({ queryKey: guardrailKeys.suggestions(agentId) });
  void qc.invalidateQueries({ queryKey: ["approvals"] });
}

/** Accept a suggestion; the answer is the row as decided (`published`).
 *  Refetches the suggestions and approvals either way (a `stale` refusal
 *  superseded the row), and on success the rules (awaited), the draft
 *  status and the versions (the accept may have published). */
export function useAcceptRuleSuggestion(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      bound,
      acknowledgeOutward,
      domains,
      acknowledgeIrreversible,
    }: AcceptSuggestionInput) =>
      api.post<RuleSuggestion>(
        `/agents/${agentId}/rule-suggestions/${encodeURIComponent(id)}/accept`,
        {
          ...(bound === undefined ? {} : { bound }),
          ...(domains === undefined ? {} : { domains }),
          ...(acknowledgeOutward ? { acknowledgeOutward: true } : {}),
          ...(acknowledgeIrreversible ? { acknowledgeIrreversible: true } : {}),
        },
      ),
    // Awaited: the accept counts as done once the rules show the new one,
    // so no edit starts from the old rules.
    onSuccess: async () => {
      void qc.invalidateQueries({ queryKey: ["agents", agentId, "draft-status"] });
      void qc.invalidateQueries({ queryKey: ["agents", agentId, "versions"] });
      await qc.invalidateQueries({ queryKey: guardrailKeys.agent(agentId) });
    },
    onSettled: () => settledSuggestion(qc, agentId),
  });
}

/** Decline a suggestion: it is not offered again (an "up to" only at a
 *  bound at least a factor of 2 away). */
export function useDeclineRuleSuggestion(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api.post<RuleSuggestion>(
        `/agents/${agentId}/rule-suggestions/${encodeURIComponent(id)}/decline`,
      ),
    onSettled: () => settledSuggestion(qc, agentId),
  });
}

/** The suggestion an approval card shows, kept once the person starts on
 *  it: accepting or declining refetches the approvals, whose row then
 *  carries none, and the result must stay readable where it was clicked.
 *  A newer suggestion on the row replaces it. */
export function useKeptSuggestion(live: RuleSuggestion | null | undefined) {
  const [kept, setKept] = useState<RuleSuggestion | null>(null);
  // A different suggestion on the live row wins; the kept one stands in
  // only while the row carries none (or the same one).
  const suggestion = kept && (!live || live.id === kept.id) ? kept : (live ?? null);
  return {
    suggestion,
    keep: () => {
      if (suggestion !== null && kept?.id !== suggestion.id) setKept(suggestion);
    },
  };
}
