// TanStack Query hooks for an agent's batch runs (backend api/v1/agent_batches.py):
// a spreadsheet run row by row through the agent. Thin like lib/agent-tests.ts:
// the server owns the state machine; the live event "agent_batch.changed"
// (lib/live/apply-event.ts) refreshes these keys.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, uploadBatch } from "@/lib/api";

export type BatchStatus =
  | "draft"
  | "rehearsing"
  | "ready"
  | "running"
  | "paused"
  | "completed"
  | "cancelled"
  | "failed";
export type BatchRowStatus = "queued" | "running" | "waiting" | "done" | "failed" | "skipped";
export type ScalarResultType = "string" | "number" | "boolean" | "date" | "choice";
/** `list`: a list of objects with scalar `item_fields`; a flow's agent stage only. */
export type ResultColumnType = ScalarResultType | "list";
export type BatchPauseReason = "manual" | "token_cap" | "tenant_inactive" | "agent_paused";

/** Mirrors the backend limits (batches/template.py, schemas/requests.py). The
 *  server stays the authority; these keep the form from offering the impossible. */
export const MAX_RESULT_COLUMNS = 10;
export const MAX_CHOICE_OPTIONS = 20;
export const MIN_TOKEN_CAP = 1_000;
export const MAX_TOKEN_CAP = 100_000_000;
export const PLACEHOLDER = /\{\{\s*([^{}]+?)\s*\}\}/g;

export interface ResultColumn {
  name: string;
  description: string;
  type: ResultColumnType;
  options?: string[];
  /** A list's fields per item. snake_case: it travels inside a flow spec as is. */
  item_fields?: ResultColumn[];
}

export interface BatchCounts {
  queued: number;
  running: number;
  waiting: number;
  done: number;
  failed: number;
  skipped: number;
}

export interface AgentBatch {
  id: string;
  agentId: string;
  name: string;
  status: BatchStatus;
  pauseReason: BatchPauseReason | null;
  error: string | null;
  instruction: string;
  columns: string[];
  resultColumns: ResultColumn[];
  tokenCap: number;
  tokensUsed: number;
  rehearsalTokens: number;
  counts: BatchCounts;
  rowCount: number;
  /** The version the batch is frozen to (null until rehearsed or started). */
  versionNo: number | null;
  currentVersionNo: number | null;
  createdBy: { id: string; name: string };
  /** Pause and cancel: the creator, or anyone with run:control over the agent. */
  mayControl: boolean;
  /** Resume and retry start rows acting as the creator: theirs alone, inside
   *  their run:start reach, the agent not archived. */
  mayResume: boolean;
  mayEdit: boolean;
  createdAt: string;
  startedAt: string | null;
  finishedAt: string | null;
  preview: Record<string, string>[];
  /** The flow run of a flow's batch: it runs by itself and can only be
   *  cancelled. Null for an uploaded batch. */
  flowRunId: string | null;
  /** Whether a file was uploaded for it ("Original file"); a flow's has none. */
  hasSource: boolean;
}

export interface AgentBatches {
  available: boolean;
  /** "paused": the agent is paused, and a batch would start it automatically. */
  unavailableReason: "runtime" | "unpublished" | "paused" | null;
  mayStart: boolean;
  batches: AgentBatch[];
}

export interface AgentBatchRow {
  /** 1-based position in the sheet. */
  index: number;
  status: BatchRowStatus;
  input: Record<string, string>;
  result: Record<string, unknown> | null;
  error: string | null;
  /** The reader may not see what the row's run read: its content is left out. */
  contentHidden?: boolean;
  runId: string | null;
  waitingFor: "approval" | "input" | null;
  /** The approval or question a waiting row's run waits on: "Answer" opens it. */
  waitingOnId: string | null;
  attempts: number;
  tokens: number;
}

export interface BatchRowsPage {
  items: AgentBatchRow[];
  totalCount: number;
}

export interface BatchUpdate {
  name?: string;
  instruction?: string;
  resultColumns?: ResultColumn[];
  tokenCap?: number;
}

export type BatchActionName = "rehearse" | "start" | "pause" | "resume" | "cancel" | "retry";

export const ROWS_PAGE_SIZE = 50;

export const agentBatchKeys = {
  list: (agentId: string) => ["agents", agentId, "batches"] as const,
  detail: (agentId: string, batchId: string) => ["agents", agentId, "batches", batchId] as const,
  rows: (
    agentId: string,
    batchId: string,
    opts: { status?: BatchRowStatus; rehearsal: boolean; offset: number },
  ) => ["agents", agentId, "batches", batchId, "rows", opts] as const,
};

/** Statuses in which something still moves, so a poll backs up a dropped socket. */
const MOVING: ReadonlySet<BatchStatus> = new Set(["rehearsing", "running"]);

export function useAgentBatches(agentId: string) {
  return useQuery({
    queryKey: agentBatchKeys.list(agentId),
    queryFn: () => api.get<AgentBatches>(`/agents/${agentId}/batches`),
    enabled: !!agentId,
    refetchInterval: (q) =>
      q.state.data?.batches.some((b) => MOVING.has(b.status)) ? 5000 : false,
  });
}

export function useAgentBatch(agentId: string, batchId: string | null) {
  return useQuery({
    queryKey: agentBatchKeys.detail(agentId, batchId ?? ""),
    queryFn: () => api.get<AgentBatch>(`/agents/${agentId}/batches/${batchId}`),
    enabled: !!agentId && !!batchId,
    refetchInterval: (q) => (q.state.data && MOVING.has(q.state.data.status) ? 3000 : false),
  });
}

export function useBatchRows(
  agentId: string,
  batchId: string | null,
  opts: { status?: BatchRowStatus; rehearsal: boolean; offset: number; poll?: boolean },
) {
  const { poll, ...key } = opts;
  return useQuery({
    queryKey: agentBatchKeys.rows(agentId, batchId ?? "", key),
    queryFn: () => {
      const q = new URLSearchParams({
        rehearsal: String(key.rehearsal),
        offset: String(key.offset),
        limit: String(ROWS_PAGE_SIZE),
      });
      if (key.status) q.set("status", key.status);
      return api.get<BatchRowsPage>(`/agents/${agentId}/batches/${batchId}/rows?${q}`);
    },
    enabled: !!agentId && !!batchId,
    refetchInterval: poll ? 3000 : false,
  });
}

function useRefreshBatches(agentId: string) {
  const qc = useQueryClient();
  return (batchId?: string) => {
    qc.invalidateQueries({ queryKey: agentBatchKeys.list(agentId), exact: true });
    if (batchId) qc.invalidateQueries({ queryKey: agentBatchKeys.detail(agentId, batchId) });
  };
}

export function useUploadBatch(agentId: string) {
  const refresh = useRefreshBatches(agentId);
  return useMutation({
    mutationFn: async (v: { file: File; name?: string }) =>
      (await uploadBatch(agentId, v.file, v.name)) as AgentBatch,
    onSuccess: (b) => refresh(b.id),
  });
}

export function useUpdateBatch(agentId: string, batchId: string) {
  const refresh = useRefreshBatches(agentId);
  return useMutation({
    mutationFn: (body: BatchUpdate) =>
      api.patch<AgentBatch>(`/agents/${agentId}/batches/${batchId}`, body),
    onSuccess: () => refresh(batchId),
  });
}

export function useBatchAction(agentId: string, batchId: string) {
  const refresh = useRefreshBatches(agentId);
  return useMutation({
    mutationFn: (v: { action: BatchActionName; keepRehearsedVersion?: boolean }) =>
      api.post<AgentBatch>(
        `/agents/${agentId}/batches/${batchId}/${v.action}`,
        v.action === "start"
          ? { keepRehearsedVersion: v.keepRehearsedVersion ?? false }
          : undefined,
      ),
    onSuccess: () => refresh(batchId),
  });
}

/** The backend answers `detail: {error, ...}`; `ApiError.message` is that JSON. */
export function batchErrorBody(err: unknown): Record<string, unknown> {
  if (!(err instanceof Error)) return {};
  try {
    const parsed: unknown = JSON.parse(err.message);
    if (parsed !== null && typeof parsed === "object") return parsed as Record<string, unknown>;
  } catch {
    // not JSON
  }
  return {};
}

export function batchErrorCode(err: unknown): string {
  const code = batchErrorBody(err).error;
  return typeof code === "string" ? code : "";
}

type Tr = (en: string, de: string) => string;

export function rowStatusText(status: BatchRowStatus, t: Tr): string {
  switch (status) {
    case "queued":
      return t("Queued", "Wartet");
    case "running":
      return t("Running", "Läuft");
    case "waiting":
      return t("Waiting", "Wartet auf Antwort");
    case "done":
      return t("Done", "Fertig");
    case "failed":
      return t("Failed", "Fehlgeschlagen");
    case "skipped":
      return t("Skipped", "Übersprungen");
  }
}

export function batchStatusText(status: BatchStatus, t: Tr): string {
  switch (status) {
    case "draft":
      return t("Draft", "Entwurf");
    case "rehearsing":
      return t("Testing", "Test läuft");
    case "ready":
      return t("Ready", "Bereit");
    case "running":
      return t("Running", "Läuft");
    case "paused":
      return t("Paused", "Pausiert");
    case "completed":
      return t("Completed", "Abgeschlossen");
    case "cancelled":
      return t("Cancelled", "Abgebrochen");
    case "failed":
      return t("Failed", "Fehlgeschlagen");
  }
}

/** Columns as one string that ignores key order and empty options. */
export function normalizeColumns(cols: ResultColumn[]): string {
  return JSON.stringify(
    cols.map((c) => [
      c.name.trim(),
      (c.description ?? "").trim(),
      c.type,
      c.type === "choice" ? (c.options ?? []) : [],
    ]),
  );
}

/** One sentence per refusal code of an upload or a batch call. */
export function describeBatchError(err: unknown, t: Tr): string {
  switch (batchErrorCode(err)) {
    case "too_large":
      return t("The file is larger than 5 MB.", "Die Datei ist größer als 5 MB.");
    case "unsupported_type":
      return t(
        "Only .csv and .xlsx files are supported.",
        "Es werden nur .csv- und .xlsx-Dateien unterstützt.",
      );
    case "unreadable":
      return t("The file could not be read.", "Die Datei konnte nicht gelesen werden.");
    case "empty":
      return t("The file has no data rows.", "Die Datei enthält keine Datenzeilen.");
    case "no_header":
      return t("The file has no header row.", "Die Datei hat keine Kopfzeile.");
    case "duplicate_column":
      return t(
        "Two columns have the same name. Rename one and upload again.",
        "Zwei Spalten haben denselben Namen. Benenne eine um und lade die Datei erneut hoch.",
      );
    case "too_many_rows":
      return t("The file has more than 1,000 rows.", "Die Datei hat mehr als 1.000 Zeilen.");
    case "too_many_columns":
      return t("The file has more than 50 columns.", "Die Datei hat mehr als 50 Spalten.");
    case "cell_too_long":
      return t("A cell has more than 2,000 characters.", "Eine Zelle hat mehr als 2.000 Zeichen.");
    case "batch_unavailable":
      switch (batchErrorBody(err).reason) {
        case "unpublished":
          return t(
            "Publish the agent before running a batch",
            "Veröffentliche den Agenten, bevor du einen Batch startest",
          );
        case "archived":
          return t("This agent is archived.", "Dieser Agent ist archiviert.");
        default:
          return t(
            "Batch runs are not available for this runtime",
            "Batch-Läufe sind für diese Laufzeit nicht verfügbar",
          );
      }
    case "batch_incomplete": {
      const errors = batchErrorBody(err).errors;
      const list = Array.isArray(errors) ? errors.map(String).join("; ") : "";
      return t(`The batch is not ready yet: ${list}`, `Der Batch ist noch nicht bereit: ${list}`);
    }
    case "unknown_columns":
      return t(
        "The instruction uses columns the file does not have.",
        "Die Anweisung verwendet Spalten, die es in der Datei nicht gibt.",
      );
    case "result_columns_invalid": {
      const message = batchErrorBody(err).message;
      return typeof message === "string"
        ? message
        : t("The result columns are not valid.", "Die Ergebnisspalten sind nicht gültig.");
    }
    case "token_cap":
      return t(
        "The token cap is used up. Raise it first.",
        "Das Token-Limit ist aufgebraucht. Erhöhe es zuerst.",
      );
    case "invalid_state":
      return t(
        "This batch can no longer be changed.",
        "Dieser Batch kann nicht mehr geändert werden.",
      );
    case "flow_batch":
      return t(
        "A flow runs this batch: it resumes by itself and can only be cancelled.",
        "Ein Flow führt diesen Batch aus: Er setzt von selbst fort und kann nur abgebrochen werden.",
      );
    case "not_your_batch":
      return t(
        "Only the person who created this batch can do that.",
        "Das kann nur die Person, die den Batch angelegt hat.",
      );
    default:
      return err instanceof Error ? err.message : String(err);
  }
}

/** Placeholder names in `text` that are no column of the sheet. */
export function unknownPlaceholders(text: string, columns: string[]): string[] {
  const out: string[] = [];
  for (const m of text.matchAll(PLACEHOLDER)) {
    const name = m[1]!.trim();
    if (!columns.includes(name) && !out.includes(name)) out.push(name);
  }
  return out;
}
