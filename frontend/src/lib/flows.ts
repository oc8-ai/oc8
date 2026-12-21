// What the Flows page needs beyond the plain flow hooks in lib/hooks.ts: the
// agents a flow's agent stage may run, the server's refusals in readable form,
// and how a stage's status reads.

import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { api, ApiError } from "@/lib/api";
import type { FlowStageFailure, FlowStageStatus } from "@/lib/hooks";

type Tr = (en: string, de: string) => string;

export interface StartableAgent {
  id: string;
  name: string;
  /** The agent's department, shown beside it in the picker. */
  departmentId?: string;
}

/** How many agents the picker shows: the first page, by name. */
export const STARTABLE_AGENTS_PAGE = 50;

/** The agents an agent stage may run, as the server decides it for this
 *  person (`GET /flows/startable-agents`): published, on a built-in runtime,
 *  inside their start reach; the first page whose name contains `q`. Only
 *  asked while `enabled`, i.e. while the form has an agent stage. */
export function useFlowStartableAgents(q: string, enabled: boolean) {
  const search = q.trim();
  const query = useQuery({
    queryKey: ["flows", "startable-agents", search],
    queryFn: () =>
      api.get<StartableAgent[]>(
        `/flows/startable-agents?q=${encodeURIComponent(search)}&limit=${STARTABLE_AGENTS_PAGE}`,
      ),
    enabled,
    staleTime: 30_000,
    placeholderData: keepPreviousData,
  });
  return { agents: query.data ?? [], isLoading: enabled && query.isLoading };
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
  stages?: { stageId: string; reason?: string; type?: string }[];
};

/** A publish or start refusal, readable: a 403 names each agent the caller
 *  may not start, a 400 each approval stage whose department cannot decide
 *  or each handoff stage whose type is not registered. */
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
  if (detail && typeof detail === "object" && detail.error === "unknown_handoff_type") {
    return {
      message: t(
        "A handoff stage names a handoff type that is not registered",
        "Eine Übergabe-Stufe nennt einen Übergabetyp, der nicht angelegt ist",
      ),
      lines: (detail.stages ?? []).map((s) =>
        t(`Stage '${s.stageId}': ${s.type}`, `Stufe '${s.stageId}': ${s.type}`),
      ),
    };
  }
  if (detail && typeof detail === "object" && detail.error === "flow_department_forbidden") {
    return {
      message: t(
        "You may not manage flows in this department",
        "Du darfst in dieser Abteilung keine Flows verwalten",
      ),
      lines: [],
    };
  }
  if (detail && typeof detail === "object" && detail.error === "open_runs_in_other_department") {
    return {
      message: t(
        "This flow has open runs in a department where you may not manage flows",
        "Dieser Flow hat offene Runs in einer Abteilung, in der du keine Flows verwalten darfst",
      ),
      lines: [],
    };
  }
  return { message: err instanceof Error ? err.message : String(err), lines: [] };
}

// A plain number only: "007", "01067" or "+49..." stay text (an id, a postcode,
// a phone number would lose their leading zero or plus as a number).
const NUMBER = /^-?(0|[1-9]\d*)(\.\d+)?$/;

/** Start data from key/value rows: blank keys dropped, keys trimmed, a value
 *  that reads as a plain number stored as one (a condition compares it). */
export function startData(rows: { key: string; value: string }[]): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const { key, value } of rows) {
    const k = key.trim();
    if (!k) continue;
    const v = value.trim();
    out[k] = NUMBER.test(v) ? Number(v) : value;
  }
  return out;
}

/** Why the rows cannot be started with, or null. A key with a "." would
 *  never be read: `{{a.b}}` and `$.a.b` look for `b` inside `a`. */
export function startDataKeyProblem(rows: { key: string; value: string }[], t: Tr): string | null {
  const dotted = rows.map((r) => r.key.trim()).filter((k) => k.includes("."));
  if (dotted.length === 0) return null;
  const names = dotted.map((k) => `"${k}"`).join(", ");
  return t(
    `A start data field may not contain a dot, as no stage could read it: ${names}`,
    `Ein Startdaten-Feld darf keinen Punkt enthalten, sonst kann keine Stufe es lesen: ${names}`,
  );
}

/** The start data keys a for-each stage of the spec runs over (its `items`
 *  when that is no earlier stage's result). */
export function forEachStartKeys(spec: Record<string, unknown> | undefined): string[] {
  const stages = (spec?.stages ?? []) as { for_each?: { items?: string } }[];
  return stages
    .map((s) => s.for_each?.items?.trim() ?? "")
    .filter((k) => k !== "" && k !== "stages" && !k.startsWith("stages."));
}

/** Why a for-each stage's start value cannot be started with, or null: one
 *  that starts with "[" is read as a JSON list. Only the `listKeys` a for-each
 *  stage runs over are checked; any other value (e.g. "[urgent] call back")
 *  stays text. */
export function startDataListProblem(
  rows: { key: string; value: string }[],
  listKeys: string[],
  t: Tr,
): string | null {
  const bad = rows
    .filter((r) => listKeys.includes(r.key.trim()) && r.value.trim().startsWith("["))
    .filter((r) => {
      try {
        return !Array.isArray(JSON.parse(r.value));
      } catch {
        return true;
      }
    })
    .map((r) => `"${r.key.trim()}"`);
  if (bad.length === 0) return null;
  const names = bad.join(", ");
  return t(
    `A value starting with "[" is read as a list and must be valid JSON, e.g. ["a", "b"]: ${names}`,
    `Ein Wert, der mit "[" beginnt, wird als Liste gelesen und muss gültiges JSON sein, z. B. ["a", "b"]: ${names}`,
  );
}

type SpecStage = {
  id?: string;
  condition?: string | null;
  after?: string | string[] | null;
  after_all?: string[] | null;
  repeat?: { back_to?: string } | null;
  agent?: { instruction?: string };
  for_each?: { items?: string; instruction?: string };
  approval?: { title?: string; detail?: string };
};

/** Every stage of a spec inside some repeat's round set: a rule's `back_to`
 *  and every stage downstream of it (`round_set` on the server). */
function specRoundSetMembers(stages: SpecStage[]): Set<string> {
  const triggers = (s: SpecStage): string[] => {
    const raw = s.after_all ?? s.after ?? [];
    return (typeof raw === "string" ? [raw] : raw).map((t) => t.slice(0, t.lastIndexOf(".")));
  };
  const members = new Set<string>();
  for (const rule of stages) {
    const start = rule.repeat?.back_to;
    if (!start) continue;
    const seen = new Set([start]);
    let grew = true;
    while (grew) {
      grew = false;
      for (const s of stages) {
        if (s.id && !seen.has(s.id) && triggers(s).some((ref) => seen.has(ref))) {
          seen.add(s.id);
          grew = true;
        }
      }
    }
    for (const id of seen) members.add(id);
  }
  return members;
}

/** The start-data fields a spec reads: `{{field}}` in a stage's texts,
 *  `$.field` in its condition and a for-each stage's start data `items`,
 *  never an earlier stage's result, a for-each stage's current item, an
 *  engine-owned `__` key, or `{{repeat.*}}` of a stage inside a round set
 *  (there it is the stage's repeat; elsewhere it stays start data). */
export function startDataKeys(spec: Record<string, unknown> | undefined): string[] {
  const stages = (spec?.stages ?? []) as SpecStage[];
  const inRounds = specRoundSetMembers(stages);
  const keys = new Set<string>();
  for (const s of stages) {
    const items = s.for_each?.items;
    if (items) keys.add(items);
    const texts = [
      s.agent?.instruction,
      s.for_each?.instruction,
      s.approval?.title,
      s.approval?.detail,
    ];
    const ownRepeat = s.id !== undefined && inRounds.has(s.id);
    for (const text of texts) {
      for (const m of (text ?? "").matchAll(/\{\{\s*([^{}]+?)\s*\}\}/g)) {
        if (s.for_each && /^item(\.|$)/.test(m[1])) continue;
        if (ownRepeat && /^repeat(\.|$)/.test(m[1])) continue;
        keys.add(m[1]);
      }
    }
    for (const m of (s.condition ?? "").matchAll(/\$\.([\w-]+(?:\.[\w-]+)*)/g)) keys.add(m[1]);
  }
  return [...keys].filter((k) => k !== "stages" && !k.startsWith("stages.") && !k.startsWith("__"));
}

/** Why a for-each stage's batch is paused, as its chip says it. */
export function pausedText(reason: string, t: Tr): string {
  switch (reason) {
    case "token_cap":
      return t("Paused: token cap reached", "Pausiert: Token-Limit erreicht");
    case "agent_paused":
      return t(
        "Paused: the agent is paused, its budget is used up",
        "Pausiert: Der Agent ist pausiert, sein Budget ist aufgebraucht",
      );
    case "tenant_inactive":
      return t(
        "Paused: the organisation can't run agents right now",
        "Pausiert: Die Organisation kann gerade keine Agenten ausführen",
      );
    case "budget":
      return t("Paused: the budget is used up", "Pausiert: Das Budget ist aufgebraucht");
    default:
      return t(`Paused: ${reason}`, `Pausiert: ${reason}`);
  }
}

/** Why a stage's run ended without a result, in the reader's language; null
 *  for a code this client does not know (the caller then shows the stage's
 *  own `error`). */
export function stageFailureText(
  failure: FlowStageFailure | null | undefined,
  t: Tr,
  lang: string,
): string | null {
  switch (failure?.code) {
    case "answer_budget": {
      if (typeof failure.tokens !== "number") {
        return t(
          "The run ran out of its token budget before it answered",
          "Der Lauf hat sein Token-Budget aufgebraucht, bevor er geantwortet hat",
        );
      }
      const n = new Intl.NumberFormat(lang).format(failure.tokens);
      return t(
        `The run ran out of its token budget (${n}) before it answered`,
        `Der Lauf hat sein Token-Budget (${n}) aufgebraucht, bevor er geantwortet hat`,
      );
    }
    case "token_limit":
      return t(
        "The run reached its token limit before it handed back a result",
        "Der Lauf hat sein Token-Limit erreicht, bevor er ein Ergebnis geliefert hat",
      );
    case "step_limit":
      return t(
        "The run reached its step limit before it handed back a result",
        "Der Lauf hat sein Schritt-Limit erreicht, bevor er ein Ergebnis geliefert hat",
      );
    case "no_progress":
      return t(
        "The run kept repeating the same call without progress",
        "Der Lauf hat denselben Aufruf ohne Fortschritt wiederholt",
      );
    case "refused":
      return t("The model declined the request", "Das Modell hat die Anfrage abgelehnt");
    default:
      return null;
  }
}

/** How a stage's status reads; a stage still pending once its run is over
 *  was never reached. */
export function stageStatusText(status: FlowStageStatus, t: Tr, runEnded: boolean): string {
  if (runEnded && status === "pending") return t("Not reached", "Nicht erreicht");
  const labels: Record<FlowStageStatus, string> = {
    pending: t("Pending", "Ausstehend"),
    running: t("Running", "Läuft"),
    waiting: t("Waiting", "Wartet"),
    completed: t("Completed", "Abgeschlossen"),
    failed: t("Failed", "Fehlgeschlagen"),
    approved: t("Approved", "Freigegeben"),
    rejected: t("Rejected", "Abgelehnt"),
    skipped: t("Skipped", "Übersprungen"),
  };
  return labels[status] ?? status;
}

/** The colour a stage status reads in, shared by the chips and the pipeline. */
export function stageStatusColor(status: FlowStageStatus): string {
  switch (status) {
    case "completed":
    case "approved":
      return "var(--status-running)";
    case "running":
      return "var(--primary)";
    case "waiting":
      return "var(--status-warning)";
    case "failed":
    case "rejected":
      return "var(--status-error)";
    default:
      return "var(--muted-foreground)";
  }
}
