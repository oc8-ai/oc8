// A batch's detail: header with progress, counters and controls, then the row
// table. The server decides who may do what (`mayControl`, `mayResume`,
// `mayEdit`); this only shows it.

import { useState } from "react";
import { ArrowLeft, Download, Loader2, Pause, Play, RotateCcw, Square } from "lucide-react";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { ContentWithheld } from "@/components/data-rights/content-withheld";
import { MyWorkSheet } from "@/components/my-work-sheet";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { downloadBatch, downloadBatchSource, type BatchDownload } from "@/lib/api";
import { storedReason } from "@/lib/failure-text";
import { saveDownload } from "@/lib/save-download";
import { useAuth } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import {
  MAX_TOKEN_CAP,
  MIN_TOKEN_CAP,
  ROWS_PAGE_SIZE,
  batchStatusText,
  describeBatchError,
  rowStatusText,
  useAgentBatch,
  useBatchAction,
  useBatchRows,
  useUpdateBatch,
  type AgentBatch,
  type AgentBatchRow,
  type BatchRowStatus,
} from "@/lib/agent-batches";

type Tr = (en: string, de: string) => string;

const INPUT_COLUMNS_SHOWN = 3;
const ROW_STATUSES = ["queued", "running", "waiting", "done", "failed", "skipped"] as const;

function pauseText(batch: AgentBatch, t: Tr): string | null {
  if (batch.status !== "paused") return null;
  switch (batch.pauseReason) {
    case "token_cap":
      return t(
        "Paused: token cap reached. Raise the cap to continue.",
        "Pausiert: Token-Limit erreicht. Erhöhe das Limit, um fortzufahren.",
      );
    case "tenant_inactive":
      return t(
        "Paused: this organisation can't run agents right now.",
        "Pausiert: Diese Organisation kann gerade keine Agenten ausführen.",
      );
    case "agent_paused":
      return batch.flowRunId
        ? t(
            "Paused: this agent's budget is used up. Raise the budget; the flow then resumes it by itself.",
            "Pausiert: Das Budget dieses Agenten ist aufgebraucht. Erhöhe das Budget; der Flow setzt dann von selbst fort.",
          )
        : t(
            "Paused: this agent's budget is used up. Raise the budget, then resume.",
            "Pausiert: Das Budget dieses Agenten ist aufgebraucht. Erhöhe das Budget und setze dann fort.",
          );
    default:
      return t("Paused by a person.", "Von einer Person pausiert.");
  }
}

function Counter({ label, value }: { label: string; value: number }) {
  return (
    <span className="text-muted-foreground">
      {label} <span className="font-medium text-foreground">{value}</span>
    </span>
  );
}

export function AgentBatchDetail({
  agentId,
  batchId,
  onBack,
  onContinue,
}: {
  agentId: string;
  batchId: string;
  onBack: () => void;
  onContinue: (batch: AgentBatch) => void;
}) {
  const t = useT();
  const { data: batch, isError } = useAgentBatch(agentId, batchId);
  const me = useAuth().data;
  const act = useBatchAction(agentId, batchId);
  const update = useUpdateBatch(agentId, batchId);
  const [filter, setFilter] = useState<BatchRowStatus | "">("");
  const [offset, setOffset] = useState(0);
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [showAllInputs, setShowAllInputs] = useState(false);
  const [capText, setCapText] = useState("");
  const rows = useBatchRows(agentId, batchId, {
    status: filter || undefined,
    rehearsal: false,
    offset,
    poll: batch?.status === "running",
  });

  async function run(name: "pause" | "resume" | "cancel" | "retry") {
    try {
      await act.mutateAsync({ action: name });
    } catch (err) {
      toast.error(describeBatchError(err, t));
    }
  }

  async function raiseCap(current: number) {
    const cap = Number(capText.replace(/[.,\s]/g, ""));
    if (!Number.isInteger(cap) || cap < MIN_TOKEN_CAP || cap > MAX_TOKEN_CAP) {
      toast.error(
        t(
          `The token cap must be between ${MIN_TOKEN_CAP.toLocaleString()} and ${MAX_TOKEN_CAP.toLocaleString()}.`,
          `Das Token-Limit muss zwischen ${MIN_TOKEN_CAP.toLocaleString()} und ${MAX_TOKEN_CAP.toLocaleString()} liegen.`,
        ),
      );
      return;
    }
    try {
      if (cap !== current) await update.mutateAsync({ tokenCap: cap });
      await act.mutateAsync({ action: "resume" });
    } catch (err) {
      toast.error(describeBatchError(err, t));
    }
  }

  async function download(fn: () => Promise<BatchDownload>) {
    try {
      saveDownload(await fn());
    } catch (err) {
      toast.error(
        (err as Error).message.includes("source_missing")
          ? t(
              "The uploaded file is no longer available.",
              "Die hochgeladene Datei ist nicht mehr verfügbar.",
            )
          : describeBatchError(err, t),
      );
    }
  }

  const back = (
    <Button variant="ghost" size="sm" onClick={onBack}>
      <ArrowLeft className="mr-1 h-4 w-4" />
      {t("All batches", "Alle Batches")}
    </Button>
  );
  if (isError) {
    return (
      <div className="space-y-3">
        {back}
        <Panel className="p-8 text-center text-sm text-muted-foreground">
          {t("This batch was not found.", "Dieser Batch wurde nicht gefunden.")}
        </Panel>
      </div>
    );
  }
  if (!batch) {
    return (
      <div className="space-y-3">
        {back}
        <Panel className="p-8 text-center text-sm text-muted-foreground">
          {t("Loading…", "Lädt…")}
        </Panel>
      </div>
    );
  }

  const c = batch.counts;
  const finished = c.done + c.failed + c.skipped;
  const percent = batch.rowCount > 0 ? Math.round((finished / batch.rowCount) * 100) : 0;
  const pause = pauseText(batch, t);
  const editable = batch.mayEdit && (batch.status === "draft" || batch.status === "ready");
  const hasOutput = batch.status !== "draft" && batch.status !== "rehearsing";
  const onlyWaiting = c.queued + c.running === 0 && c.waiting > 0;
  const mine = !!me?.memberId && me.memberId === batch.createdBy.id;
  const total = rows.data?.totalCount ?? 0;
  const inputColumns = showAllInputs ? batch.columns : batch.columns.slice(0, INPUT_COLUMNS_SHOWN);
  const hiddenInputs = batch.columns.length - INPUT_COLUMNS_SHOWN;
  const busy = act.isPending || update.isPending;
  // A flow's batch runs by itself: it can only be cancelled (the server
  // answers pause, resume, retry and a new cap with 409 `flow_batch`).
  const ownRun = !batch.flowRunId;

  return (
    <div className="space-y-4">
      {back}
      <Panel className="space-y-3 p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="min-w-0">
            <h3 className="truncate font-serif text-lg">{batch.name}</h3>
            <p className="text-xs text-muted-foreground">
              {batch.createdBy.name}
              {batch.versionNo !== null && " · "}
              {batch.versionNo !== null && <span>v{batch.versionNo}</span>}
            </p>
          </div>
          <Badge variant="outline">{batchStatusText(batch.status, t)}</Badge>
        </div>
        <div
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={batch.rowCount}
          aria-valuenow={finished}
          className="h-2 overflow-hidden rounded-full bg-muted"
        >
          <div className="h-full bg-primary" style={{ width: `${percent}%` }} />
        </div>
        <div className="text-sm" data-testid="batch-progress">
          {finished} / {batch.rowCount} {t("rows", "Zeilen")}
        </div>
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
          <Counter label={t("Queued", "Wartet")} value={c.queued} />
          <Counter label={t("Running", "Läuft")} value={c.running} />
          <Counter label={t("Waiting", "Wartet auf Antwort")} value={c.waiting} />
          <Counter label={t("Done", "Fertig")} value={c.done} />
          <Counter label={t("Failed", "Fehlgeschlagen")} value={c.failed} />
          <Counter label={t("Skipped", "Übersprungen")} value={c.skipped} />
        </div>
        <div className="text-xs text-muted-foreground">
          {`${batch.tokensUsed.toLocaleString("en-US")} / ${batch.tokenCap.toLocaleString("en-US")} ${t("tokens", "Token")}`}
        </div>
        {pause && <p className="text-sm text-amber-600">{pause}</p>}
        {ownRun &&
          batch.status === "paused" &&
          batch.pauseReason === "token_cap" &&
          batch.mayEdit && (
            <div className="flex flex-wrap items-center gap-2">
              <input
                aria-label={t("Token cap", "Token-Limit")}
                inputMode="numeric"
                className="h-8 w-36 rounded-md border border-border bg-background px-2 text-sm"
                placeholder={String(batch.tokenCap)}
                value={capText}
                onChange={(e) => setCapText(e.target.value)}
              />
              <Button
                size="sm"
                disabled={busy || !capText}
                onClick={() => void raiseCap(batch.tokenCap)}
              >
                {t("Raise cap and resume", "Limit erhöhen und fortsetzen")}
              </Button>
            </div>
          )}
        {onlyWaiting && (
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span>
              {t(
                `${c.waiting} rows waiting for a person`,
                `${c.waiting} Zeilen warten auf eine Person`,
              )}
            </span>
            <Button
              size="sm"
              variant="outline"
              onClick={() => {
                setFilter("waiting");
                setOffset(0);
              }}
            >
              {t("Show waiting rows", "Wartende Zeilen anzeigen")}
            </Button>
          </div>
        )}
        {batch.error && <p className="text-sm text-destructive">{storedReason(batch.error, t)}</p>}
        <div className="flex flex-wrap gap-2">
          {editable && (
            <Button size="sm" onClick={() => onContinue(batch)}>
              {t("Continue setup", "Einrichtung fortsetzen")}
            </Button>
          )}
          {ownRun && batch.mayControl && batch.status === "running" && (
            <Button size="sm" variant="outline" disabled={busy} onClick={() => void run("pause")}>
              <Pause className="mr-1 h-4 w-4" />
              {t("Pause", "Pausieren")}
            </Button>
          )}
          {ownRun &&
            batch.mayResume &&
            batch.status === "paused" &&
            batch.pauseReason !== "token_cap" && (
              <Button
                size="sm"
                variant="outline"
                disabled={busy}
                onClick={() => void run("resume")}
              >
                <Play className="mr-1 h-4 w-4" />
                {t("Resume", "Fortsetzen")}
              </Button>
            )}
          {batch.mayControl &&
            (batch.status === "running" || batch.status === "paused") &&
            (confirmCancel ? (
              <span className="flex items-center gap-2 text-sm">
                {t("Cancel this batch?", "Diesen Batch abbrechen?")}
                <Button
                  size="sm"
                  variant="destructive"
                  disabled={busy}
                  onClick={() => {
                    setConfirmCancel(false);
                    void run("cancel");
                  }}
                >
                  {t("Yes, cancel batch", "Ja, Batch abbrechen")}
                </Button>
                <Button size="sm" variant="ghost" onClick={() => setConfirmCancel(false)}>
                  {t("Keep it", "Behalten")}
                </Button>
              </span>
            ) : (
              <Button
                size="sm"
                variant="outline"
                disabled={busy}
                onClick={() => setConfirmCancel(true)}
              >
                <Square className="mr-1 h-4 w-4" />
                {t("Cancel batch", "Batch abbrechen")}
              </Button>
            ))}
          {ownRun &&
            batch.mayResume &&
            c.failed > 0 &&
            (batch.status === "paused" || batch.status === "completed") && (
              <Button size="sm" variant="outline" disabled={busy} onClick={() => void run("retry")}>
                <RotateCcw className="mr-1 h-4 w-4" />
                {t("Retry failed rows", "Fehlgeschlagene Zeilen wiederholen")}
              </Button>
            )}
          {hasOutput && (
            <>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void download(() => downloadBatch(agentId, batchId, "xlsx"))}
              >
                <Download className="mr-1 h-4 w-4" />
                {t("Download XLSX", "XLSX herunterladen")}
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void download(() => downloadBatch(agentId, batchId, "csv"))}
              >
                <Download className="mr-1 h-4 w-4" />
                {t("Download CSV", "CSV herunterladen")}
              </Button>
            </>
          )}
          {batch.hasSource && (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => void download(() => downloadBatchSource(agentId, batchId))}
            >
              {t("Original file", "Originaldatei")}
            </Button>
          )}
        </div>
      </Panel>

      {hasOutput && (
        <Panel className="space-y-3 p-5">
          <div className="flex items-center justify-between">
            <h4 className="text-sm font-medium">{t("Rows", "Zeilen")}</h4>
            <select
              aria-label={t("Filter by status", "Nach Status filtern")}
              className="h-8 rounded-md border border-border bg-background px-2 text-xs"
              value={filter}
              onChange={(e) => {
                setFilter(e.target.value as BatchRowStatus | "");
                setOffset(0);
              }}
            >
              <option value="">{t("All", "Alle")}</option>
              {ROW_STATUSES.map((s) => (
                <option key={s} value={s}>
                  {rowStatusText(s, t)}
                </option>
              ))}
            </select>
          </div>
          {rows.isLoading ? (
            <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
          ) : (
            <div className="overflow-x-auto rounded-md border border-border">
              <table className="w-full text-left text-xs">
                <thead>
                  <tr className="border-b border-border bg-muted/40">
                    <th className="px-2 py-1.5">#</th>
                    <th className="px-2 py-1.5">{t("Status", "Status")}</th>
                    {inputColumns.map((name) => (
                      <th key={`in-${name}`} className="px-2 py-1.5">
                        {name}
                      </th>
                    ))}
                    {hiddenInputs > 0 && (
                      <th className="px-2 py-1.5">
                        <button
                          type="button"
                          className="text-primary hover:underline"
                          onClick={() => setShowAllInputs((v) => !v)}
                        >
                          {showAllInputs
                            ? t("Fewer columns", "Weniger Spalten")
                            : t(
                                `Show ${hiddenInputs} more columns`,
                                `${hiddenInputs} weitere Spalten anzeigen`,
                              )}
                        </button>
                      </th>
                    )}
                    {batch.resultColumns.map((rc) => (
                      <th key={`out-${rc.name}`} className="px-2 py-1.5">
                        {rc.name}
                      </th>
                    ))}
                    <th className="px-2 py-1.5">{t("Error", "Fehler")}</th>
                    <th className="px-2 py-1.5" />
                  </tr>
                </thead>
                <tbody>
                  {(rows.data?.items ?? []).map((r) => (
                    <tr key={r.index} className="border-b border-border last:border-0">
                      <td className="px-2 py-1">{r.index}</td>
                      <td className="px-2 py-1">{rowStatusText(r.status, t)}</td>
                      {inputColumns.map((name) => (
                        <td key={`in-${name}`} className="max-w-[12rem] truncate px-2 py-1">
                          {r.input[name] ?? ""}
                        </td>
                      ))}
                      {hiddenInputs > 0 && <td />}
                      {r.contentHidden ? (
                        <td colSpan={batch.resultColumns.length + 1} className="px-2 py-1">
                          <ContentWithheld className="text-xs" />
                        </td>
                      ) : (
                        <>
                          {batch.resultColumns.map((rc) => (
                            <td key={`out-${rc.name}`} className="max-w-[14rem] truncate px-2 py-1">
                              {r.result ? String(r.result[rc.name] ?? "") : ""}
                            </td>
                          ))}
                          <td className="px-2 py-1 text-destructive">{r.error}</td>
                        </>
                      )}
                      <td className="px-2 py-1">
                        <RunLink agentId={agentId} row={r} mine={mine} t={t} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {total > ROWS_PAGE_SIZE && (
            <div className="flex items-center justify-end gap-2 text-xs">
              <Button
                size="sm"
                variant="outline"
                disabled={offset === 0}
                onClick={() => setOffset(Math.max(0, offset - ROWS_PAGE_SIZE))}
              >
                {t("Previous", "Zurück")}
              </Button>
              <span>
                {offset + 1}–{Math.min(offset + ROWS_PAGE_SIZE, total)} / {total}
              </span>
              <Button
                size="sm"
                variant="outline"
                disabled={offset + ROWS_PAGE_SIZE >= total}
                onClick={() => setOffset(offset + ROWS_PAGE_SIZE)}
              >
                {t("Next", "Weiter")}
              </Button>
            </div>
          )}
        </Panel>
      )}
    </div>
  );
}

function RunLink({
  agentId,
  row,
  mine,
  t,
}: {
  agentId: string;
  row: AgentBatchRow;
  /** The viewer created the batch: its questions are theirs to answer. */
  mine: boolean;
  t: Tr;
}) {
  const [answering, setAnswering] = useState(false);
  if (mine && row.status === "waiting" && row.waitingOnId) {
    // The approval or question itself, in My work, without leaving the batch.
    // Only for the creator: who else may decide an approval is not known
    // here, so everyone else keeps the run's live log.
    return (
      <>
        <button
          type="button"
          className="text-primary hover:underline"
          onClick={() => setAnswering(true)}
        >
          {t("Answer", "Beantworten")}
        </button>
        <MyWorkSheet open={answering} onOpenChange={setAnswering} selectedId={row.waitingOnId} />
      </>
    );
  }
  if (!row.runId) return null;
  return (
    <a
      href={`/agents/${agentId}?tab=livelog&runId=${row.runId}`}
      className="text-primary hover:underline"
    >
      {row.status === "waiting" ? t("Answer", "Beantworten") : t("Open run", "Lauf öffnen")}
    </a>
  );
}
