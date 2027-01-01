// The Copilot's solution card: one proposal of new departments, agents,
// changes to agents and a flow, applied part by part as far as the person's
// own permissions reach. Backend: api/v1/copilot_solutions.py.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError, retryUnlessRefused } from "@/lib/api";
import type { BuilderTriggerDTO } from "@/lib/agent-builder-api";
import type { ChangeDTO } from "@/lib/change-lines";
import { describeSchedule } from "@/lib/describe-cron";
import type { Translate } from "@/lib/tool-labels";

export type SolutionStatus = "draft" | "applied" | "expired" | "superseded";
export type SolutionPartKind = "department" | "agent" | "change" | "flow";

export interface SolutionStageDTO {
  id: string;
  kind: string;
  title: string | null;
  /** Who the stage asks: an agent's or department's name; for a handoff
   *  the receiving department. `other_department` when the reader may not
   *  see it. */
  target: string;
  /** A handoff stage's type. */
  handoffType: string | null;
}

export interface SolutionFlowDiffDTO {
  added: string[];
  changed: string[];
  removed: string[];
}

/** One trigger of a solution's flow. Every one is created switched off. */
export interface SolutionFlowTriggerDTO {
  index: number;
  /** cron | webhook | event */
  kind: string | null;
  name: string | null;
  cronExpression: string | null;
  timezone: string | null;
  eventSource: string | null;
  eventType: string | null;
  /** A capa event's listening agent, by name. */
  listener: string | null;
  /** A finished-event's source agent or flow, by name. */
  source: string | null;
  /** Why it cannot be created; null when it can. */
  refusal: string | null;
  /** The right the reader lacks to create it. */
  needs: string | null;
  message: string | null;
  /** After apply: created | on_publish | refused | skipped. */
  status: string | null;
  reason: string | null;
}

export interface SolutionPartDTO {
  key: string;
  kind: SolutionPartKind | string;
  /** The department's or agent's name, the changed agent's, the flow's id. */
  title: string;
  /** The goal, the role title, the change's operation, the stage count. */
  detail: string;
  departmentId: string | null;
  departmentName: string | null;
  /** The department part an agent goes into, when the solution creates it. */
  newDepartment: string | null;
  /** The reader may apply it now. */
  allowed: boolean;
  /** The permission it needs, when the reader lacks it. */
  needs: string | null;
  message: string | null;
  dependsOn: string[];
  /** The parts it needs that will not be applied. */
  blockedBy: string[];
  /** A change applied to the working copy only: the reader may not publish. */
  unpublished: boolean;
  model: string | null;
  skills: string[];
  triggers: BuilderTriggerDTO[];
  /** All that a department, agent or change part does, step by step. */
  changes?: ChangeDTO[];
  /** What applying a new agent will leave to do (`solutionWarningText`). */
  warnings: string[];
  /** The flow part edits an existing flow. */
  editsFlow: boolean;
  /** The flow an edit changes; null for a new flow, and for a reader who may
   *  not see flows. */
  flowId: string | null;
  stages: SolutionStageDTO[];
  diff: SolutionFlowDiffDTO | null;
  /** A newer version of the edited flow was published since. */
  stale: boolean;
  /** The flow part's triggers, created switched off. */
  flowTriggers: SolutionFlowTriggerDTO[];
}

export interface SolutionSkippedDTO {
  part: string;
  kind: string;
  needs: string | null;
  departmentId: string | null;
  departmentName: string | null;
  blockedBy: string[];
  message: string | null;
}

export interface SolutionIssueDTO {
  code: string;
  message: string;
  part: string | null;
  step: number | null;
  stageId: string | null;
}

export interface SolutionDTO {
  id: string;
  status: SolutionStatus | string;
  sessionId: string | null;
  summary: string;
  rationale: string;
  expiresAt: string | null;
  parts: SolutionPartDTO[];
  mayApply: boolean;
  created: {
    departments: Record<string, string>;
    agents: Record<string, string>;
    changes: string[];
  } | null;
  skipped: SolutionSkippedDTO[];
  unpublished: { part: string; needs: string; message: string }[];
  /** The stored flow draft the editor opens (`?draft=`), once applied. */
  flowDraftId: string | null;
  refusal: string | null;
  failedPart: string | null;
  failedStep: number | null;
  failedReason: string | null;
  issues: SolutionIssueDTO[];
  /** Fixed codes per part for what apply left to do. */
  notices: Record<string, string[]>;
  /** Set, with nothing of its content beside it, while its system is blocked. */
  hiddenBecause?: "blocked" | null;
}

export const solutionKeys = {
  one: (proposalId: string) => ["copilot", "solution", proposalId] as const,
  flowDraft: (draftId: string) => ["copilot", "flow-draft", draftId] as const,
};

/** An applied solution's flow draft, for the editor to open (`?draft=`):
 *  the created agents' real ids, never a placeholder. Not published. */
export interface FlowDraftDTO {
  id: string;
  spec: Record<string, unknown>;
  layout: Record<string, { x: number; y: number }> | null;
  /** The flow an edit changes; null for a new flow. */
  flowId: string | null;
  /** The flow's version the edit was made on. */
  baseSemver: string | null;
  expiresAt: string | null;
  /** The triggers its first publish creates, switched off. */
  triggers?: SolutionFlowTriggerDTO[];
}

/** The flow draft `draftId` (404 once gone, 410 once expired, 403 without
 *  copilot:use or the right to manage flows in the draft's department -- and,
 *  for an edit, in the flow's current one); nothing to read without an id. */
export function useFlowDraft(draftId: string | undefined) {
  return useQuery({
    queryKey: solutionKeys.flowDraft(draftId ?? ""),
    queryFn: () =>
      api.get<FlowDraftDTO>(`/copilot/flow-drafts/${encodeURIComponent(draftId ?? "")}`),
    enabled: !!draftId,
    retry: retryUnlessRefused,
    // Read once as the editor opens: a refetch must not reload it.
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  });
}

export function useSolution(proposalId: string | null) {
  return useQuery({
    queryKey: solutionKeys.one(proposalId ?? ""),
    queryFn: () =>
      api.get<SolutionDTO>(`/copilot/solutions/${encodeURIComponent(proposalId ?? "")}`),
    enabled: !!proposalId,
    retry: retryUnlessRefused,
  });
}

/** Apply the parts `include` names (every part when left out). */
export function useApplySolution(proposalId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (include?: string[]) =>
      api.post<SolutionDTO>(
        `/copilot/solutions/${encodeURIComponent(proposalId)}/apply`,
        include ? { include } : {},
      ),
    onSuccess: (dto) => {
      qc.setQueryData(solutionKeys.one(proposalId), dto);
      // New agents and departments: the lists read them again.
      void qc.invalidateQueries({ queryKey: ["agents"] });
      void qc.invalidateQueries({ queryKey: ["departments"] });
    },
    // A refusal is stored on the proposal; read it back.
    onError: () => qc.invalidateQueries({ queryKey: solutionKeys.one(proposalId) }),
  });
}

/** The code of a `solution:<code>` refusal, or null for anything else. */
export function solutionRefusalCode(error: unknown): string | null {
  if (!(error instanceof ApiError)) return null;
  const detail = (error.body as { detail?: unknown } | undefined)?.detail;
  const code =
    detail && typeof detail === "object" ? (detail as { error?: unknown }).error : undefined;
  return typeof code === "string" && code.startsWith("solution:")
    ? code.slice("solution:".length)
    : null;
}

/** A permission a part needs, as "someone who may …" -- in a department
 *  when it is one ("jemanden, der in X Agenten verwalten darf"). */
export function solutionNeedsText(
  needs: string,
  departmentName: string | null,
  t: Translate,
): string {
  const where = departmentName ? ` in ${departmentName}` : "";
  switch (needs) {
    case "agent:manage":
      return t(
        `someone who may manage agents${where}`,
        `jemanden, der${where} Agenten verwalten darf`,
      );
    case "department:manage":
      return t(
        `someone who may manage departments${where}`,
        `jemanden, der${where} Abteilungen verwalten darf`,
      );
    case "flow:manage":
      return t(
        `someone who may manage flows${where}`,
        `jemanden, der${where} Flows verwalten darf`,
      );
    case "trigger:manage":
      return t(
        `someone who may manage triggers${where}`,
        `jemanden, der${where} Auslöser verwalten darf`,
      );
    case "skill:manage":
      return t(
        `someone who may manage skills${where}`,
        `jemanden, der${where} Skills verwalten darf`,
      );
    case "agent_version:publish":
      return t(
        `someone who may publish agent versions${where}`,
        `jemanden, der${where} Agenten-Versionen veröffentlichen darf`,
      );
    default:
      return t(`someone with ${needs}${where}`, `jemanden mit ${needs}${where}`);
  }
}

/** When a flow trigger starts the flow, named first when it has a name. */
export function solutionFlowTriggerText(trigger: SolutionFlowTriggerDTO, t: Translate): string {
  let when: string;
  if (trigger.kind === "cron" && trigger.cronExpression) {
    when = describeSchedule(trigger.cronExpression, trigger.timezone, t);
  } else if (trigger.kind === "webhook") {
    when = t("When its webhook is called", "Wenn sein Webhook aufgerufen wird");
  } else if (trigger.eventSource === "core" && trigger.eventType === "agent_run.finished") {
    const who = trigger.source ?? t("an agent", "ein Agent");
    when = t(`When ${who} finishes a run`, `Wenn ${who} einen Lauf beendet`);
  } else if (trigger.eventSource === "core" && trigger.eventType === "flow_run.finished") {
    const which = trigger.source ?? t("another flow", "ein anderer Flow");
    when = t(`When ${which} finishes`, `Wenn ${which} endet`);
  } else if (trigger.kind === "event") {
    const listens = trigger.listener
      ? t(` (listens: ${trigger.listener})`, ` (hört: ${trigger.listener})`)
      : "";
    when = t(
      `When ${trigger.eventSource ?? ""} reports ${trigger.eventType ?? ""}${listens}`,
      `Wenn ${trigger.eventSource ?? ""} ${trigger.eventType ?? ""} meldet${listens}`,
    );
  } else {
    when = t("A trigger", "Ein Auslöser");
  }
  return trigger.name ? `${trigger.name}: ${when}` : when;
}

/** What became of a flow trigger, or why it cannot be; null when it simply
 *  will be created. */
export function solutionFlowTriggerState(
  trigger: SolutionFlowTriggerDTO,
  t: Translate,
): string | null {
  const needs = (list: string) =>
    list
      .split(", ")
      .map((one) => solutionNeedsText(one, null, t))
      .join(t(" and ", " und "));
  switch (trigger.status) {
    case "created":
      return t("Created, switched off", "Angelegt, ausgeschaltet");
    case "on_publish":
      return t(
        "Created switched off when you publish the flow",
        "Wird beim Veröffentlichen des Flows ausgeschaltet angelegt",
      );
    case "refused":
      return t(`Not created: ${trigger.reason ?? ""}`, `Nicht angelegt: ${trigger.reason ?? ""}`);
    case "skipped":
      return trigger.needs
        ? t(
            `Not created: needs ${needs(trigger.needs)}`,
            `Nicht angelegt: braucht ${needs(trigger.needs)}`,
          )
        : t("Not created", "Nicht angelegt");
  }
  if (trigger.refusal) {
    return t(
      `Cannot be created: ${trigger.refusal}`,
      `Kann nicht angelegt werden: ${trigger.refusal}`,
    );
  }
  if (trigger.needs) {
    return t(
      `Not created: needs ${needs(trigger.needs)}`,
      `Wird nicht angelegt: braucht ${needs(trigger.needs)}`,
    );
  }
  return null;
}

/** A stage's target as the server names it: a department the reader may
 *  not see comes as `other_department`. */
export function solutionTargetText(target: string, t: Translate): string {
  return target === "other_department" ? t("another department", "eine andere Abteilung") : target;
}

/** What applying a new agent will leave to do, before apply; null for an
 *  unknown code. */
export function solutionWarningText(code: string, t: Translate): string | null {
  switch (code) {
    case "hire_approval":
      return t(
        "Will wait for hiring approval before it can work.",
        "Wartet nach dem Anlegen auf die Einstellungsfreigabe, bevor er arbeiten kann.",
      );
    case "trigger_needs_login":
      return t(
        "Its email trigger needs a login first: the agent is created without it, then you pick its mailbox and add the trigger.",
        "Sein E-Mail-Auslöser braucht erst einen Login: Der Agent wird ohne ihn angelegt, danach wählst du sein Postfach und legst den Auslöser an.",
      );
    default:
      return null;
  }
}

/** What a change part does, in the person's words. */
export function solutionChangeText(type: string, t: Translate): string {
  switch (type) {
    case "agent.mission.set":
      return t("New mission", "Neuer Auftrag");
    case "agent.model.switch":
      return t("Other model", "Anderes Modell");
    case "agent.skill.assign":
      return t("Adds a skill", "Bekommt einen Skill");
    case "trigger.create":
      return t("Adds a trigger", "Bekommt einen Auslöser");
    case "agent.guardrails.set":
      return t("Changed rules", "Geänderte Regeln");
    case "agent.narrowing.set":
      return t("Changed systems", "Geänderte Systeme");
    default:
      return type;
  }
}

/** A flow stage's kind, in the person's words. */
export function solutionStageKindText(kind: string, t: Translate): string {
  switch (kind) {
    case "agent":
      return t("Agent", "Agent");
    case "for_each":
      return t("For each", "Für jeden");
    case "approval":
      return t("Approval", "Freigabe");
    default:
      return t("Handoff", "Übergabe");
  }
}

/** What a notice on an applied solution asks of the person; null for an
 *  unknown code. */
export function solutionNoticeText(code: string, t: Translate): string | null {
  switch (code) {
    case "flow_agent_awaiting_hire":
      return t(
        "A new agent of the flow still waits for its hiring approval; publish the flow once it is approved.",
        "Ein neuer Agent des Flows wartet noch auf seine Einstellungsfreigabe; veröffentliche den Flow, sobald er freigegeben ist.",
      );
    case "trigger_needs_login":
      return t(
        "An agent was created without its email trigger: pick its mailbox in the agent's tool settings, then add the trigger on the agent's page.",
        "Ein Agent wurde ohne seinen E-Mail-Auslöser angelegt: Wähl sein Postfach in den Tool-Einstellungen des Agenten und leg den Auslöser dann auf der Seite des Agenten an.",
      );
    default:
      return null;
  }
}
