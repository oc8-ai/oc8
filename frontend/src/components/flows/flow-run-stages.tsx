// A flow run, stage by stage: each stage's kind, status, the result an agent
// stage handed back, a way to the agent's run or the waiting approval card,
// how a closed approval was decided, and why it failed.

import { Link } from "@tanstack/react-router";
import { useState, type ReactNode } from "react";
import { MyWorkSheet } from "@/components/my-work-sheet";
import { kindLabel } from "@/components/flows/flow-draft";
import { stageStatusColor } from "@/lib/flows";
import type { FlowStageDTO, FlowStageStatus } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

type Tr = (en: string, de: string) => string;

function stageStatusText(status: FlowStageStatus, t: Tr, runEnded: boolean): string {
  // A stage still pending once its run is over was never reached.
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

function Chip({ color, children }: { color: string; children: ReactNode }) {
  return (
    <span
      className="rounded-full border px-1.5 py-0.5 text-[10px]"
      style={{ color, borderColor: `color-mix(in oklab, ${color} 35%, transparent)` }}
    >
      {children}
    </span>
  );
}

export function RunStatusBadge({ status }: { status: string }) {
  const t = useT();
  const meta: Record<string, { c: string; label: string }> = {
    running: { c: "var(--status-running)", label: t("Running", "Läuft") },
    suspended: { c: "var(--status-warning)", label: t("Suspended", "Pausiert") },
    completed: { c: "var(--muted-foreground)", label: t("Completed", "Abgeschlossen") },
    failed: { c: "var(--status-error)", label: t("Failed", "Fehlgeschlagen") },
    rejected: { c: "var(--status-error)", label: t("Rejected", "Abgelehnt") },
    cancelled: { c: "var(--muted-foreground)", label: t("Cancelled", "Abgebrochen") },
  };
  const m = meta[status] ?? { c: "var(--muted-foreground)", label: status };
  return <Chip color={m.c}>{m.label}</Chip>;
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

function decisionText(stage: FlowStageDTO, t: Tr): string | null {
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

export function FlowRunStages({
  stages,
  runStatus,
  agentName,
}: {
  stages: FlowStageDTO[];
  runStatus?: string;
  agentName: (id: string) => string;
}) {
  const t = useT();
  const [approvalOpen, setApprovalOpen] = useState<string | null>(null);
  const runEnded = runStatus !== undefined && runStatus !== "running";

  return (
    <>
      <ul className="space-y-2 text-xs">
        {stages.map((stage) => {
          const agentId = stage.kind === "agent" ? stage.agentId : null;
          const trigger = triggerText(stage, t);
          const result = stage.result ? Object.entries(stage.result) : [];
          return (
            <li
              key={stage.id}
              data-testid={`run-stage-${stage.id}`}
              className="rounded-md border border-border bg-panel/50 px-2.5 py-2"
            >
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono font-medium">{stage.id}</span>
                <span className="rounded-full border border-border bg-background/40 px-1.5 py-0.5 text-[10px] text-muted-foreground">
                  {kindLabel(stage.kind, t)}
                </span>
                {agentId && <span className="text-muted-foreground">{agentName(agentId)}</span>}
                <span className="ml-auto flex items-center gap-2">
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
                  {stage.kind === "handoff" &&
                    stage.gate === "approval" &&
                    stage.status === "waiting" && (
                      // A handoff held at its approval gate: decided in My work.
                      <Link to="/workspace" className="text-primary hover:underline">
                        {t("Waiting for approval →", "Wartet auf Freigabe →")}
                      </Link>
                    )}
                  {stage.kind === "approval" && stage.status === "waiting" && stage.approvalId && (
                    <button
                      type="button"
                      onClick={() => setApprovalOpen(stage.approvalId)}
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
                  {[
                    trigger,
                    stage.condition ? t(`if ${stage.condition}`, `wenn ${stage.condition}`) : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </div>
              )}
              {result.length > 0 && (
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
              {stage.kind === "approval" && <Decision stage={stage} />}
              {stage.error && (
                <p className="mt-1 text-[11px] text-[color:var(--status-error)]">{stage.error}</p>
              )}
            </li>
          );
        })}
      </ul>
      <MyWorkSheet
        open={approvalOpen !== null}
        onOpenChange={(open) => !open && setApprovalOpen(null)}
        selectedId={approvalOpen ?? undefined}
      />
    </>
  );
}
