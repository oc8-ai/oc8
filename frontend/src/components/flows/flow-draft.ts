// The create-flow form's model: the stages as typed, and how they become the
// spec v2 the server validates (backend collab/flow_spec.py). The server stays
// the authority; the checks here only keep the form from offering the
// impossible.

import {
  emptyResultField,
  resultFieldsValid,
  toResultFields,
  type ResultFieldDraft,
} from "@/lib/result-fields";
import type { FlowStageKind } from "@/lib/hooks";

type Tr = (en: string, de: string) => string;

/** What a stage can end as, per kind (`OUTCOMES` in flow_spec.py). */
export const STAGE_OUTCOMES: Record<FlowStageKind, string[]> = {
  handoff: ["completed", "rejected", "skipped"],
  agent: ["completed", "failed", "skipped"],
  approval: ["approved", "rejected", "skipped"],
};

export const STAGE_ID = /^[\w-]+$/;
export const MIN_EXPIRY_HOURS = 1;
export const MAX_EXPIRY_HOURS = 720;
export const DEFAULT_EXPIRY_HOURS = 72;

export interface StageDraft {
  /** The card's React key: stays put while the id is retyped or a card goes. */
  key: string;
  id: string;
  kind: FlowStageKind;
  /** `<stage>.<outcome>` entries of earlier stages this one waits for. */
  after: string[];
  /** Wait for all of `after` (`after_all`) rather than any (`after`). */
  joinAll: boolean;
  /** Optional, e.g. `$.stages.rate.result.amount > 1000`; empty for none. */
  condition: string;
  // Every kind's body is kept, so switching the kind back loses nothing.
  handoff: { type: string; toDepartmentId: string; gate: string };
  /** `name` is the chosen agent's, for the picker; only `agentId` is published. */
  agent: { agentId: string; name: string; instruction: string; fields: ResultFieldDraft[] };
  approval: { departmentId: string; title: string; detail: string; expiresAfterHours: number };
}

let keys = 0;

export function newStageDraft(id: string): StageDraft {
  return {
    key: `stage-card-${++keys}`,
    id,
    kind: "handoff",
    after: [],
    joinAll: false,
    condition: "",
    handoff: { type: "work_item", toDepartmentId: "", gate: "auto" },
    agent: { agentId: "", name: "", instruction: "", fields: [emptyResultField()] },
    approval: { departmentId: "", title: "", detail: "", expiresAfterHours: DEFAULT_EXPIRY_HOURS },
  };
}

/** An id no stage uses yet. */
export function nextStageId(stages: StageDraft[]): string {
  const taken = new Set(stages.map((s) => s.id));
  let n = stages.length + 1;
  while (taken.has(`stage-${n}`)) n++;
  return `stage-${n}`;
}

/** Every outcome of the stages before `index` that it may wait for. */
export function outcomeOptions(stages: StageDraft[], index: number): string[] {
  return stages
    .slice(0, index)
    .filter((s) => STAGE_ID.test(s.id))
    .flatMap((s) => STAGE_OUTCOMES[s.kind].map((o) => `${s.id}.${o}`));
}

/** `stages.<id>.result.<field>` for every named result field of an agent
 *  stage before `index`: what a template there may read. */
export function resultPlaceholders(stages: StageDraft[], index: number): string[] {
  return stages
    .slice(0, index)
    .filter((s) => s.kind === "agent" && STAGE_ID.test(s.id))
    .flatMap((s) =>
      toResultFields(s.agent.fields)
        .map((f) => f.name)
        .filter((name) => name !== "" && !/[.{}]/.test(name))
        .map((name) => `stages.${s.id}.result.${name}`),
    );
}

/** What keeps the form from publishing, in the person's words. */
export function flowProblems(
  form: { name: string; fromDepartmentId: string; event: string; stages: StageDraft[] },
  t: Tr,
): string[] {
  const problems: string[] = [];
  if (!form.name.trim() || !form.fromDepartmentId || !form.event.trim()) {
    problems.push(
      t(
        "Name the flow and pick its department and trigger event.",
        "Gib dem Flow einen Namen und wähle seine Abteilung und sein Auslöser-Ereignis.",
      ),
    );
  }
  const seen = new Set<string>();
  form.stages.forEach((s, i) => {
    const n = i + 1;
    const at = (en: string, de: string) => t(`Stage ${n}: ${en}`, `Stufe ${n}: ${de}`);
    if (!STAGE_ID.test(s.id)) {
      problems.push(
        at(
          "the id may only use letters, digits, '_' and '-'.",
          "die ID darf nur Buchstaben, Ziffern, '_' und '-' enthalten.",
        ),
      );
    } else if (seen.has(s.id)) {
      problems.push(at(`the id '${s.id}' is used twice.`, `die ID '${s.id}' kommt zweimal vor.`));
    }
    seen.add(s.id);
    if (s.kind === "handoff") {
      if (!s.handoff.toDepartmentId || !s.handoff.type.trim()) {
        problems.push(
          at(
            "pick the department and the handoff type.",
            "wähle die Abteilung und den Übergabetyp.",
          ),
        );
      } else if (s.handoff.toDepartmentId === form.fromDepartmentId) {
        problems.push(
          at("choose two different departments.", "wähle zwei verschiedene Abteilungen."),
        );
      }
    } else if (s.kind === "agent") {
      const fields = toResultFields(s.agent.fields);
      if (!s.agent.agentId) problems.push(at("pick an agent.", "wähle einen Agenten."));
      if (!s.agent.instruction.trim())
        problems.push(at("write the instruction.", "schreibe die Anweisung."));
      if (!resultFieldsValid(fields)) {
        problems.push(
          at(
            "name every result field and give a choice its options.",
            "benenne jedes Ergebnisfeld und gib einer Auswahl ihre Optionen.",
          ),
        );
      } else if (
        fields.some((f) => [f, ...(f.item_fields ?? [])].some((g) => /[.{}]/.test(g.name)))
      ) {
        problems.push(
          at(
            "a result field name may not contain '.', '{' or '}'.",
            "ein Ergebnisfeld darf weder '.' noch '{' oder '}' enthalten.",
          ),
        );
      }
    } else {
      const hours = s.approval.expiresAfterHours;
      if (!s.approval.departmentId || !s.approval.title.trim()) {
        problems.push(
          at(
            "pick the department and write a title.",
            "wähle die Abteilung und schreibe einen Titel.",
          ),
        );
      }
      if (!Number.isInteger(hours) || hours < MIN_EXPIRY_HOURS || hours > MAX_EXPIRY_HOURS) {
        problems.push(
          at(
            "the approval expires after 1 to 720 hours.",
            "die Freigabe läuft nach 1 bis 720 Stunden ab.",
          ),
        );
      }
    }
  });
  return problems;
}

function toSpecStage(stage: StageDraft, valid: string[]): Record<string, unknown> {
  const out: Record<string, unknown> = { id: stage.id, kind: stage.kind };
  // Outcomes of a stage since renamed or removed are dropped, in option order.
  const after = valid.filter((o) => stage.after.includes(o));
  if (after.length > 0) {
    if (stage.joinAll) out.after_all = after;
    else out.after = after.length === 1 ? after[0] : after;
  }
  if (stage.condition.trim()) out.condition = stage.condition.trim();
  if (stage.kind === "handoff") {
    out.handoff = {
      type: stage.handoff.type.trim(),
      to_department_id: stage.handoff.toDepartmentId,
      gate: stage.handoff.gate,
    };
  } else if (stage.kind === "agent") {
    out.agent = {
      agent_id: stage.agent.agentId,
      instruction: stage.agent.instruction,
      result_fields: toResultFields(stage.agent.fields),
    };
  } else {
    out.approval = {
      department_id: stage.approval.departmentId,
      title: stage.approval.title.trim(),
      detail: stage.approval.detail,
      expires_after_hours: stage.approval.expiresAfterHours,
    };
  }
  return out;
}

export function buildFlowSpec(form: {
  id: string;
  event: string;
  fromDepartmentId: string;
  stages: StageDraft[];
}): Record<string, unknown> {
  return {
    id: form.id,
    version: "1.0.0",
    trigger: { event: form.event.trim(), from_department_id: form.fromDepartmentId },
    stages: form.stages.map((s, i) => toSpecStage(s, outcomeOptions(form.stages, i))),
  };
}

export function kindLabel(kind: FlowStageKind, t: Tr): string {
  switch (kind) {
    case "handoff":
      return t("Handoff", "Übergabe");
    case "agent":
      return t("Agent", "Agent");
    case "approval":
      return t("Approval", "Freigabe");
  }
}
