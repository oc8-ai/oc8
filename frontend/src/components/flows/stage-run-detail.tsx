// One stage of a flow run, in full: its kind, status, the result an agent
// stage handed back (and on which attempt), a for-each stage's progress and
// table, a way to the agent's run, batch or the waiting approval card, how a
// closed approval was decided, and why it failed; for a stage a repeat runs
// again, the round it is in and its earlier rounds. The run's stage list
// shows it per stage, the run's canvas for the stage clicked.

import { Link } from "@tanstack/react-router";
import { useState, type ReactNode } from "react";
import { toast } from "sonner";
import { Download } from "lucide-react";
import { ContentWithheld } from "@/components/data-rights/content-withheld";
import { MyWorkSheet } from "@/components/my-work-sheet";
import { DEFAULT_TOKENS_PER_ITEM, displayName, kindLabel } from "@/components/flows/flow-draft";
import { storedReason } from "@/lib/failure-text";
import { downloadFlowStageTable } from "@/lib/api";
import { pausedText, stageFailureText, stageStatusColor, stageStatusText } from "@/lib/flows";
import type { FlowStageDTO, FlowStageRoundDTO, FlowStageStatus, FlowTableRow } from "@/lib/hooks";
import { useLang, useT } from "@/lib/i18n";
import { saveDownload } from "@/lib/save-download";
import { cn } from "@/lib/utils";

type Tr = (en: string, de: string) => string;

export function Chip({ color, children }: { color: string; children: ReactNode }) {
  return (
    <span
      className="rounded-full border px-1.5 py-0.5 text-[10px]"
      style={{ color, borderColor: `color-mix(in oklab, ${color} 35%, transparent)` }}
    >
      {children}
    </span>
  );
}

function formatValue(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function triggerText(stage: FlowStageDTO, t: Tr): string | null {
  if (stage.afterAll && stage.afterAll.length > 0)
    return t(
      `after all of ${stage.afterAll.join(", ")}`,
      `nach allen von ${stage.afterAll.join(", ")}`,
    );
  const after = typeof stage.after === "string" ? [stage.after] : (stage.after ?? []);
  if (after.length === 0) return null;
  return t(`after ${after.join(" or ")}`, `nach ${after.join(" oder ")}`);
}

function decisionText(stage: Pick<FlowStageDTO, "decision" | "decidedBy">, t: Tr): string | null {
  const by = stage.decidedBy;
  switch (stage.decision) {
    case "approved":
      return by ? t(`Approved by ${by}`, `Freigegeben von ${by}`) : t("Approved", "Freigegeben");
    case "rejected":
      return by ? t(`Rejected by ${by}`, `Abgelehnt von ${by}`) : t("Rejected", "Abgelehnt");
    case "expired":
      return t(
        "Expired: nobody decided in time",
        "Abgelaufen: niemand hat rechtzeitig entschieden",
      );
    default:
      return null;
  }
}

/** How a closed approval stage was decided: shown here, read-only, as no page
 *  shows a decided approval card. */
function Decision({ stage }: { stage: FlowStageDTO }) {
  const t = useT();
  const text = decisionText(stage, t);
  if (!text) return null;
  return (
    <div className="mt-1 text-[11px] text-muted-foreground">
      <span>{text}</span>
      {stage.decidedAt && (
        <>
          {" · "}
          <time dateTime={stage.decidedAt}>{new Date(stage.decidedAt).toLocaleString()}</time>
        </>
      )}
      {stage.decisionNote && (
        <p className="mt-0.5 whitespace-pre-wrap text-foreground">{`“${stage.decisionNote}”`}</p>
      )}
    </div>
  );
}

/** What a stage's agent does on its attempts: which attempt it is on, why the
 *  last one failed (muted: a retry is under way, not a failure), and its time
 *  limit. */
function Attempts({ stage }: { stage: FlowStageDTO }) {
  const t = useT();
  const { lang } = useLang();
  const minutes = stage.timeoutMinutes;
  const perItem = stage.kind === "for_each";
  const previous = stageFailureText(stage.lastAttemptFailure, t, lang) ?? stage.lastAttemptError;
  const lines = [
    previous ? t(`Previous attempt: ${previous}`, `Vorheriger Versuch: ${previous}`) : null,
    minutes
      ? perItem
        ? t(`Time limit: ${minutes} min per item`, `Zeitlimit: ${minutes} Min. pro Eintrag`)
        : t(`Time limit: ${minutes} min per attempt`, `Zeitlimit: ${minutes} Min. pro Versuch`)
      : null,
    perItem && stage.retries
      ? t(
          `Up to ${stage.retries} retries per item`,
          `Bis zu ${stage.retries} Wiederholungen pro Eintrag`,
        )
      : null,
    perItem && stage.maxTokensPerItem && stage.maxTokensPerItem !== DEFAULT_TOKENS_PER_ITEM
      ? t(
          `Up to ${stage.maxTokensPerItem.toLocaleString("en")} tokens per item`,
          `Bis zu ${stage.maxTokensPerItem.toLocaleString("de")} Tokens pro Eintrag`,
        )
      : null,
  ].filter((line): line is string => line !== null);
  if (lines.length === 0) return null;
  return (
    <div className="mt-1 grid gap-0.5 text-[11px] text-muted-foreground">
      {lines.map((line) => (
        <p key={line} className="text-[11px] text-muted-foreground">
          {line}
        </p>
      ))}
    </div>
  );
}

function cellText(value: unknown): string {
  return value === null || value === undefined ? "" : formatValue(value);
}

/** A for-each stage's table as columns: the item's fields (or the item, a
 *  text), the result fields, then status and error. */
function tableColumns(rows: FlowTableRow[], t: Tr) {
  const itemKeys = new Set<string>();
  const resultKeys = new Set<string>();
  let textItems = false;
  for (const row of rows) {
    if (row.item !== null && typeof row.item === "object" && !Array.isArray(row.item)) {
      for (const k of Object.keys(row.item)) itemKeys.add(k);
    } else {
      textItems = true;
    }
    for (const k of Object.keys(row.result ?? {})) resultKeys.add(k);
  }
  const columns: { key: string; label: string; read: (r: FlowTableRow) => unknown }[] = [];
  if (textItems) columns.push({ key: "@item", label: t("Item", "Eintrag"), read: (r) => r.item });
  for (const k of itemKeys)
    columns.push({
      key: `item.${k}`,
      label: k,
      read: (r) => (r.item as Record<string, unknown> | null)?.[k],
    });
  for (const k of resultKeys)
    columns.push({ key: `result.${k}`, label: k, read: (r) => r.result?.[k] });
  columns.push({ key: "@status", label: t("Status", "Status"), read: (r) => r.status });
  columns.push({ key: "@error", label: t("Error", "Fehler"), read: (r) => r.error });
  return columns;
}

/** A for-each stage's progress, pause, table preview, its export and the way
 *  to its batch (for a reader who may see the agent's runs). */
function ForEach({ stage, runId }: { stage: FlowStageDTO; runId?: string }) {
  const t = useT();
  const { done, failed, total } = stage;
  const hasCounts = typeof total === "number";
  const finished = (done ?? 0) + (failed ?? 0);
  const rows = stage.rows ?? [];
  const columns = tableColumns(rows, t);

  async function download(format: "csv" | "xlsx") {
    if (!runId) return;
    try {
      saveDownload(await downloadFlowStageTable(runId, stage.id, format));
    } catch (err) {
      toast.error(
        t("Could not download the table", "Tabelle konnte nicht heruntergeladen werden"),
        {
          description: err instanceof Error ? err.message : String(err),
        },
      );
    }
  }

  return (
    <div className="mt-2 grid gap-1.5">
      {hasCounts && (
        <div className="flex flex-wrap items-center gap-2">
          <span data-testid="for-each-progress">
            {t(
              `${done ?? 0} done · ${failed ?? 0} failed · ${total} total`,
              `${done ?? 0} erledigt · ${failed ?? 0} fehlgeschlagen · ${total} gesamt`,
            )}
          </span>
          {stage.pausedReason && (
            <Chip color="var(--status-warning)">{pausedText(stage.pausedReason, t)}</Chip>
          )}
        </div>
      )}
      {hasCounts && stage.status === "running" && total > 0 && (
        <div
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={total}
          aria-valuenow={finished}
          className="h-1.5 overflow-hidden rounded-full bg-muted"
        >
          <div
            className="h-full bg-primary"
            style={{ width: `${Math.min(100, Math.round((finished / total) * 100))}%` }}
          />
        </div>
      )}
      {rows.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-[11px]">
            <thead>
              <tr className="text-muted-foreground">
                {columns.map((c) => (
                  <th key={c.key} className="py-1 pr-2 font-mono font-normal">
                    {c.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, i) => (
                <tr key={i} className="border-t border-border">
                  {columns.map((c) => (
                    <td key={c.key} className="py-1 pr-2 align-top">
                      {cellText(c.read(row))}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {stage.truncated && (
        <p className="text-[11px] text-muted-foreground">
          {t(
            "Shows the first 50 rows, long texts shortened. The download has every row in full.",
            "Zeigt die ersten 50 Zeilen, lange Texte gekürzt. Der Download enthält jede Zeile vollständig.",
          )}
        </p>
      )}
      {stage.batchId && runId && (
        <div className="flex flex-wrap items-center gap-2">
          {(["csv", "xlsx"] as const).map((format) => (
            <button
              key={format}
              type="button"
              onClick={() => void download(format)}
              className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-0.5"
            >
              <Download className="h-3 w-3" />
              {format === "csv"
                ? t("Download CSV", "CSV herunterladen")
                : t("Download XLSX", "XLSX herunterladen")}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

/** How long a result preview of an earlier round may get. */
const PREVIEW_CHARS = 160;

function resultPreview(result: Record<string, unknown> | null): string | null {
  if (!result) return null;
  const text = Object.entries(result)
    .map(([key, value]) => `${key}: ${formatValue(value)}`)
    .join(" · ");
  if (!text) return null;
  return text.length > PREVIEW_CHARS ? `${text.slice(0, PREVIEW_CHARS)}…` : text;
}

/** A stage's earlier rounds, oldest first, folded away: each round's status,
 *  a preview of its result, its error, why it sent the run back (when the
 *  API says so to this reader), how its approval was decided, and the way
 *  to its agent run or batch. */
function History({ stage, runEnded }: { stage: FlowStageDTO; runEnded: boolean }) {
  const t = useT();
  const history = stage.history ?? [];
  if (history.length === 0) return null;
  const agentId = stage.kind === "agent" || stage.kind === "for_each" ? stage.agentId : null;
  return (
    <details className="mt-1.5 text-[11px]">
      <summary className="cursor-pointer text-muted-foreground">
        {t(`Earlier rounds (${history.length})`, `Frühere Runden (${history.length})`)}
      </summary>
      <ul className="mt-1 grid gap-1.5">
        {history.map((entry: FlowStageRoundDTO, i) => {
          const preview = stage.kind === "for_each" ? null : resultPreview(entry.result);
          const decided = stage.kind === "approval" ? decisionText(entry, t) : null;
          return (
            <li
              key={`${entry.round}-${i}`}
              data-testid={`round-${stage.id}-${entry.round}`}
              className="rounded border border-border/70 px-2 py-1"
            >
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium">
                  {t(`Round ${entry.round}`, `Runde ${entry.round}`)}
                </span>
                {entry.status && (
                  <Chip color={stageStatusColor(entry.status)}>
                    {stageStatusText(entry.status, t, runEnded)}
                  </Chip>
                )}
                {entry.at && (
                  <time dateTime={entry.at} className="text-muted-foreground">
                    {new Date(entry.at).toLocaleString()}
                  </time>
                )}
                <span className="ml-auto flex items-center gap-2">
                  {agentId && entry.runId && (
                    <Link
                      to="/agents/$id"
                      params={{ id: agentId }}
                      search={{ tab: "livelog", runId: entry.runId }}
                      className="text-primary hover:underline"
                    >
                      {t("Open run", "Lauf öffnen")}
                    </Link>
                  )}
                  {stage.kind === "for_each" && agentId && entry.batchId && stage.canOpenBatch && (
                    <Link
                      to="/agents/$id"
                      params={{ id: agentId }}
                      search={{ tab: "batch", batchId: entry.batchId }}
                      className="text-primary hover:underline"
                    >
                      {t("Open batch", "Batch öffnen")}
                    </Link>
                  )}
                </span>
              </div>
              {decided && <p className="mt-0.5 text-muted-foreground">{decided}</p>}
              {preview && <p className="mt-0.5 break-words">{preview}</p>}
              {entry.error && entry.error !== entry.reason && (
                <p className="mt-0.5 text-[color:var(--status-error)]">
                  {storedReason(entry.error, t)}
                </p>
              )}
              {entry.reason ? (
                <p className="mt-0.5 whitespace-pre-wrap">
                  {t(`Reason: ${entry.reason}`, `Grund: ${entry.reason}`)}
                </p>
              ) : (
                entry.decisionNote && (
                  <p className="mt-0.5 whitespace-pre-wrap">{`“${entry.decisionNote}”`}</p>
                )
              )}
            </li>
          );
        })}
      </ul>
    </details>
  );
}

/** One stage of a run in full, for a stage list's row or a canvas's side
 *  panel. A waiting approval card opens through `onOpenApproval` when the
 *  caller holds the sheet (a list: one sheet for every row), else here. */
export function StageRunDetail({
  stage,
  run,
  agentName,
  onOpenApproval,
}: {
  stage: FlowStageDTO;
  /** The run: a for-each stage's table is downloaded through its id, and a
   *  stage still pending once it has ended was never reached. */
  run: { id?: string; status?: string };
  agentName: (id: string) => string;
  onOpenApproval?: (approvalId: string) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const [approvalOpen, setApprovalOpen] = useState<string | null>(null);
  const runId = run.id;
  // The reason the run's end gave, in the reader's language; the stage's own
  // line (English, or the generic "run failed") when there is no code.
  const error = stageFailureText(stage.failure, t, lang) ?? stage.error;
  const runEnded = run.status !== undefined && run.status !== "running";
  const openApproval = onOpenApproval ?? setApprovalOpen;
  // A stage whose agent works in a department the reader cannot see: its
  // status only -- the server sends nothing it did, and nothing here offers
  // its run, batch, table or download.
  const hidden = !!stage.hidden;
  const agentId =
    !hidden && (stage.kind === "agent" || stage.kind === "for_each") ? stage.agentId : null;
  const trigger = triggerText(stage, t);
  // A for-each stage's result is its table, shown by ForEach.
  const result = stage.result && stage.kind !== "for_each" ? Object.entries(stage.result) : [];
  const attempts =
    stage.kind === "agent" && stage.retries && stage.attempt
      ? t(
          `Attempt ${stage.attempt} of ${stage.retries + 1}`,
          `Versuch ${stage.attempt} von ${stage.retries + 1}`,
        )
      : null;
  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <span className={cn("font-medium", !stage.title?.trim() && "font-mono")}>
          {displayName(stage)}
        </span>
        <span className="rounded-full border border-border bg-background/40 px-1.5 py-0.5 text-[10px] text-muted-foreground">
          {kindLabel(stage.kind, t)}
        </span>
        {agentId && <span className="text-muted-foreground">{agentName(agentId)}</span>}
        <span className="ml-auto flex items-center gap-2">
          {stage.kind === "for_each" && agentId && stage.batchId && stage.canOpenBatch && (
            <Link
              to="/agents/$id"
              params={{ id: agentId }}
              search={{ tab: "batch", batchId: stage.batchId }}
              className="text-primary hover:underline"
            >
              {t("Open batch", "Batch öffnen")}
            </Link>
          )}
          {stage.maxRounds && (
            <Chip color="var(--status-warning)">
              {t(
                `Round ${stage.round ?? 1} of ${stage.maxRounds}`,
                `Runde ${stage.round ?? 1} von ${stage.maxRounds}`,
              )}
            </Chip>
          )}
          {attempts && !hidden && <Chip color="var(--muted-foreground)">{attempts}</Chip>}
          {agentId && stage.runId && (
            <Link
              to="/agents/$id"
              params={{ id: agentId }}
              search={{ tab: "livelog", runId: stage.runId }}
              className="text-primary hover:underline"
            >
              {t("Open run", "Lauf öffnen")}
            </Link>
          )}
          {stage.kind === "handoff" && stage.gate === "approval" && stage.status === "waiting" && (
            // A handoff held at its approval gate: decided in My work.
            <Link to="/workspace" className="text-primary hover:underline">
              {t("Waiting for approval →", "Wartet auf Freigabe →")}
            </Link>
          )}
          {stage.kind === "approval" &&
            stage.status === "waiting" &&
            stage.approvalId &&
            stage.canOpenCard && (
              <button
                type="button"
                onClick={() => stage.approvalId && openApproval(stage.approvalId)}
                className="text-primary hover:underline"
              >
                {t("Open in My work", "In Meine Arbeit öffnen")}
              </button>
            )}
          <Chip color={stageStatusColor(stage.status)}>
            {stageStatusText(stage.status, t, runEnded)}
          </Chip>
        </span>
      </div>
      {(trigger || stage.condition) && (
        <div className="mt-1 font-mono text-[10px] text-muted-foreground">
          {[trigger, stage.condition ? t(`if ${stage.condition}`, `wenn ${stage.condition}`) : null]
            .filter(Boolean)
            .join(" · ")}
        </div>
      )}
      {stage.repeat && (
        <div className="mt-1 font-mono text-[10px] text-muted-foreground">
          {t(
            `On ${stage.repeat.when}, goes back to ${stage.repeat.backTo} (at most ${stage.repeat.max} times)`,
            `Bei ${stage.repeat.when} zurück zu ${stage.repeat.backTo} (höchstens ${stage.repeat.max}-mal)`,
          )}
        </div>
      )}
      {hidden && <ContentWithheld className="mt-1 text-[11px]" />}
      {!hidden && result.length > 0 && (
        <table className="mt-2 w-full text-left text-[11px]">
          <tbody>
            {result.map(([key, value]) => (
              <tr key={key} className="border-t border-border first:border-0">
                <td className="w-1/3 py-1 pr-2 font-mono text-muted-foreground">{key}</td>
                <td className="py-1">{formatValue(value)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {!hidden && stage.kind === "for_each" && <ForEach stage={stage} runId={runId} />}
      {!hidden && (stage.kind === "agent" || stage.kind === "for_each") && (
        <Attempts stage={stage} />
      )}
      {stage.kind === "approval" && <Decision stage={stage} />}
      {!hidden && error && (
        <p className="mt-1 text-[11px] text-[color:var(--status-error)]">{error}</p>
      )}
      {!hidden && <History stage={stage} runEnded={runEnded} />}
      {!onOpenApproval && (
        <MyWorkSheet
          open={approvalOpen !== null}
          onOpenChange={(open) => !open && setApprovalOpen(null)}
          selectedId={approvalOpen ?? undefined}
        />
      )}
    </>
  );
}
