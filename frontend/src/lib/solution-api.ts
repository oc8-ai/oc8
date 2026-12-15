// The Copilot's solution card: one proposal of new departments, agents,
// changes to agents and a flow, applied part by part as far as the person's
// own permissions reach. Backend: api/v1/copilot_solutions.py.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError, retryUnlessRefused } from "@/lib/api";
import type { BuilderTriggerDTO } from "@/lib/agent-builder-api";
import type { Translate } from "@/lib/tool-labels";

export type SolutionStatus = "draft" | "applied" | "expired" | "superseded";
export type SolutionPartKind = "department" | "agent" | "change" | "flow";

export interface SolutionStageDTO {
  id: string;
  kind: string;
  title: string | null;
  /** Who the stage asks: an agent's or department's name, a handoff's type. */
  target: string;
}

export interface SolutionFlowDiffDTO {
  added: string[];
  changed: string[];
  removed: string[];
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
  /** The flow an edit changes; null for a new flow. */
  flowId: string | null;
  stages: SolutionStageDTO[];
  diff: SolutionFlowDiffDTO | null;
  /** A newer version of the edited flow was published since. */
  stale: boolean;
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
}

export const solutionKeys = {
  one: (proposalId: string) => ["copilot", "solution", proposalId] as const,
};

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

/** A permission a part needs, as "someone who may …". */
export function solutionNeedsText(
  needs: string,
  departmentName: string | null,
  t: Translate,
): string {
  const who = (() => {
    switch (needs) {
      case "agent:manage":
        return t("someone who may manage agents", "jemanden, der Agenten verwalten darf");
      case "department:manage":
        return t("someone who may manage departments", "jemanden, der Abteilungen verwalten darf");
      case "flow:manage":
        return t("someone who may manage flows", "jemanden, der Flows verwalten darf");
      case "trigger:manage":
        return t("someone who may manage triggers", "jemanden, der Auslöser verwalten darf");
      case "skill:manage":
        return t("someone who may manage skills", "jemanden, der Skills verwalten darf");
      case "agent_version:publish":
        return t(
          "someone who may publish agent versions",
          "jemanden, der Agenten-Versionen veröffentlichen darf",
        );
      default:
        return t(`someone with ${needs}`, `jemanden mit ${needs}`);
    }
  })();
  return departmentName ? t(`${who} in ${departmentName}`, `${who} in ${departmentName}`) : who;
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
