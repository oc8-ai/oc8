// The Batch tab on the agent detail page: a spreadsheet run row by row through
// this agent. A list of the agent's batches, the new-batch wizard, and a batch's
// detail with its controls, rows and result downloads. The server decides who
// may do what (`mayStart`, `mayControl`, `mayEdit`); this only shows it.

import { useState } from "react";
import { ArrowLeft, Download, Loader2, Pause, Play, RotateCcw, Square } from "lucide-react";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { AgentBatchWizard } from "@/components/agent-batch-wizard";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { downloadBatch, downloadBatchSource, type BatchDownload } from "@/lib/api";
import { useT } from "@/lib/i18n";
import {
  ROWS_PAGE_SIZE,
  describeBatchError,
  useAgentBatch,
  useAgentBatches,
  useBatchAction,
  useBatchRows,
  type AgentBatch,
  type BatchRowStatus,
  type BatchStatus,
} from "@/lib/agent-batches";

type Tr = (en: string, de: string) => string;

function statusText(status: BatchStatus, t: Tr): string {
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

function rowStatusText(status: BatchRowStatus, t: Tr): string {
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

function pauseText(batch: AgentBatch, t: Tr): string | null {
  if (batch.status !== "paused") return null;
  switch (batch.pauseReason) {
    case "token_cap":
      return t(
        "Paused: the token cap is reached. Raise it to continue.",
        "Pausiert: Das Token-Limit ist erreicht. Erhöhe es, um fortzufahren.",
      );
    case "tenant_inactive":
      return t("Paused: the organisation is inactive.", "Pausiert: Die Organisation ist inaktiv.");
    default:
      return t("Paused by a person.", "Von einer Person pausiert.");
  }
}

const unsettled = (b: AgentBatch) => b.counts.queued + b.counts.running + b.counts.waiting;

function saveBlob({ blob, filename }: BatchDownload) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

export function AgentBatchTab({
  agentId,
  batchId,
  onBatchChange,
}: {
  agentId: string;
  /** The batch open in the address bar, if any. */
  batchId: string | null;
  onBatchChange?: (batchId: string | null) => void;
}) {
  const t = useT();
  const list = useAgentBatches(agentId);
  const [openId, setOpenId] = useState<string | null>(batchId);
  const [wizard, setWizard] = useState<{ batch?: AgentBatch } | null>(null);

  function open(id: string | null) {
    setOpenId(id);
    onBatchChange?.(id);
  }

  if (list.isLoading) {
    return (
      <Panel className="p-8 text-center text-sm text-muted-foreground">
        {t("Loading…", "Lädt…")}
      </Panel>
    );
  }
  if (list.isError || !list.data) {
    return (
      <Panel className="p-8 text-center text-sm text-destructive">
        {t("Batches could not be loaded.", "Batches konnten nicht geladen werden.")}
      </Panel>
    );
  }
  const data = list.data;

  if (!data.available) {
    return (
      <Panel className="p-8 text-center text-sm text-muted-foreground">
        {data.unavailableReason === "unpublished"
          ? t(
              "Publish the agent before running a batch",
              "Veröffentliche den Agenten, bevor du einen Batch startest",
            )
          : t(
              "Batch runs are not available for this runtime",
              "Batch-Läufe sind für diese Laufzeit nicht verfügbar",
            )}
      </Panel>
    );
  }

  if (wizard) {
    return (
      <Panel className="p-5">
        <AgentBatchWizard
          agentId={agentId}
          batch={wizard.batch}
          onClose={() => setWizard(null)}
          onStarted={(b) => {
            setWizard(null);
            open(b.id);
          }}
        />
      </Panel>
    );
  }

  if (openId) {
    return (
      <BatchDetail
        agentId={agentId}
        batchId={openId}
        onBack={() => open(null)}
        onContinue={(b) => setWizard({ batch: b })}
      />
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <p className="text-sm text-muted-foreground">
          {t(
            "Run a spreadsheet through this agent, one row at a time.",
            "Lass diesen Agenten eine Tabelle Zeile für Zeile abarbeiten.",
          )}
        </p>
        {data.mayStart && (
          <Button onClick={() => setWizard({})}>{t("New batch", "Neuer Batch")}</Button>
        )}
      </div>
      {data.batches.length === 0 ? (
        <Panel className="p-8 text-center text-sm text-muted-foreground">
          {t("No batches yet.", "Noch keine Batches.")}
        </Panel>
      ) : (
        <ul className="space-y-2">
          {data.batches.map((b) => (
            <li key={b.id}>
              <button
                type="button"
                onClick={() => open(b.id)}
                className="flex w-full items-center justify-between gap-3 rounded-lg border border-border bg-panel px-4 py-3 text-left transition hover:border-primary"
              >
                <span className="min-w-0">
                  <span className="block truncate text-sm font-medium">{b.name}</span>
                  <span className="block text-xs text-muted-foreground">
                    {b.createdBy.name} · {new Date(b.createdAt).toLocaleDateString()}
                  </span>
                </span>
                <span className="flex shrink-0 items-center gap-3 text-xs text-muted-foreground">
                  <span>
                    {b.rowCount - unsettled(b)} / {b.rowCount}
                  </span>
                  <Badge variant="outline">{statusText(b.status, t)}</Badge>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function BatchDetail({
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
  const act = useBatchAction(agentId, batchId);
  const [filter, setFilter] = useState<BatchRowStatus | "">("");
  const [offset, setOffset] = useState(0);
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

  async function download(fn: () => Promise<BatchDownload>) {
    try {
      saveBlob(await fn());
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

  const settled = batch.rowCount - unsettled(batch);
  const pause = pauseText(batch, t);
  const editable = batch.mayEdit && (batch.status === "draft" || batch.status === "ready");
  const hasOutput = batch.status !== "draft" && batch.status !== "rehearsing";
  const total = rows.data?.totalCount ?? 0;

  return (
    <div className="space-y-4">
      {back}
      <Panel className="space-y-3 p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="min-w-0">
            <h3 className="truncate font-serif text-lg">{batch.name}</h3>
            <p className="text-xs text-muted-foreground">
              {batch.createdBy.name}
              {batch.versionNo !== null && ` · ${t("Version", "Version")} ${batch.versionNo}`}
            </p>
          </div>
          <Badge variant="outline">{statusText(batch.status, t)}</Badge>
        </div>
        <div className="text-sm" data-testid="batch-progress">
          {settled} / {batch.rowCount} {t("rows", "Zeilen")}
          {batch.counts.failed > 0 && (
            <span className="ml-2 text-destructive">
              {batch.counts.failed} {t("failed", "fehlgeschlagen")}
            </span>
          )}
          <span className="ml-2 text-muted-foreground">
            {batch.tokensUsed.toLocaleString()} / {batch.tokenCap.toLocaleString()}{" "}
            {t("tokens", "Token")}
          </span>
        </div>
        {pause && <p className="text-sm text-amber-600">{pause}</p>}
        {batch.error && <p className="text-sm text-destructive">{batch.error}</p>}
        <div className="flex flex-wrap gap-2">
          {editable && (
            <Button size="sm" onClick={() => onContinue(batch)}>
              {t("Continue setup", "Einrichtung fortsetzen")}
            </Button>
          )}
          {batch.mayControl && batch.status === "running" && (
            <Button
              size="sm"
              variant="outline"
              disabled={act.isPending}
              onClick={() => void run("pause")}
            >
              <Pause className="mr-1 h-4 w-4" />
              {t("Pause", "Pausieren")}
            </Button>
          )}
          {batch.mayControl && batch.status === "paused" && (
            <Button
              size="sm"
              variant="outline"
              disabled={act.isPending}
              onClick={() => void run("resume")}
            >
              <Play className="mr-1 h-4 w-4" />
              {t("Resume", "Fortsetzen")}
            </Button>
          )}
          {batch.mayControl && (batch.status === "running" || batch.status === "paused") && (
            <Button
              size="sm"
              variant="outline"
              disabled={act.isPending}
              onClick={() => void run("cancel")}
            >
              <Square className="mr-1 h-4 w-4" />
              {t("Cancel batch", "Batch abbrechen")}
            </Button>
          )}
          {batch.mayControl && batch.counts.failed > 0 && batch.status !== "running" && (
            <Button
              size="sm"
              variant="outline"
              disabled={act.isPending}
              onClick={() => void run("retry")}
            >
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
                {t("Results (.xlsx)", "Ergebnisse (.xlsx)")}
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void download(() => downloadBatch(agentId, batchId, "csv"))}
              >
                <Download className="mr-1 h-4 w-4" />
                {t("Results (.csv)", "Ergebnisse (.csv)")}
              </Button>
            </>
          )}
          <Button
            size="sm"
            variant="ghost"
            onClick={() => void download(() => downloadBatchSource(agentId, batchId))}
          >
            {t("Original file", "Originaldatei")}
          </Button>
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
              {(["queued", "running", "waiting", "done", "failed", "skipped"] as const).map((s) => (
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
                    {batch.resultColumns.map((c) => (
                      <th key={c.name} className="px-2 py-1.5">
                        {c.name}
                      </th>
                    ))}
                    <th className="px-2 py-1.5">{t("Error", "Fehler")}</th>
                  </tr>
                </thead>
                <tbody>
                  {(rows.data?.items ?? []).map((r) => (
                    <tr key={r.index} className="border-b border-border last:border-0">
                      <td className="px-2 py-1">{r.index}</td>
                      <td className="px-2 py-1">{rowStatusText(r.status, t)}</td>
                      {batch.resultColumns.map((c) => (
                        <td key={c.name} className="max-w-[14rem] truncate px-2 py-1">
                          {r.result ? String(r.result[c.name] ?? "") : ""}
                        </td>
                      ))}
                      <td className="px-2 py-1 text-destructive">{r.error}</td>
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
