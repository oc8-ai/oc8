// A flow run, stage by stage (each stage in full: `StageRunDetail`), its
// status badge, and the repeats that sent it back.

import { useState } from "react";
import { MyWorkSheet } from "@/components/my-work-sheet";
import { Chip, StageRunDetail } from "@/components/flows/stage-run-detail";
import type { FlowRunDTO, FlowStageDTO } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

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

/** The repeats that sent a run back, for its header while it runs: which
 *  stage's rule, and the round the run is in of the most it can reach. Once
 *  the run has ended the stages' rounds tell it. */
export function RunRounds({
  rounds,
  runStatus,
}: {
  rounds: NonNullable<FlowRunDTO["rounds"]>;
  runStatus: FlowRunDTO["status"];
}) {
  const t = useT();
  const entries = Object.entries(rounds);
  if (entries.length === 0 || runStatus !== "running") return null;
  return (
    <div className="flex flex-wrap gap-1.5">
      {entries.map(([id, { round, maxRounds }]) => (
        <Chip key={id} color="var(--status-warning)">
          {t(
            `${id} sent the run back: round ${round} of ${maxRounds}`,
            `${id} hat den Run zurückgeschickt: Runde ${round} von ${maxRounds}`,
          )}
        </Chip>
      ))}
    </div>
  );
}

export function FlowRunStages({
  runId,
  stages,
  runStatus,
  agentName,
}: {
  /** The run: a for-each stage's table is downloaded through it. */
  runId?: string;
  stages: FlowStageDTO[];
  runStatus?: string;
  agentName: (id: string) => string;
}) {
  const [approvalOpen, setApprovalOpen] = useState<string | null>(null);

  return (
    <>
      <ul className="space-y-2 text-xs">
        {stages.map((stage) => (
          <li
            key={stage.id}
            data-testid={`run-stage-${stage.id}`}
            className="rounded-md border border-border bg-panel/50 px-2.5 py-2"
          >
            <StageRunDetail
              stage={stage}
              run={{ id: runId, status: runStatus }}
              agentName={agentName}
              onOpenApproval={setApprovalOpen}
            />
          </li>
        ))}
      </ul>
      <MyWorkSheet
        open={approvalOpen !== null}
        onOpenChange={(open) => !open && setApprovalOpen(null)}
        selectedId={approvalOpen ?? undefined}
      />
    </>
  );
}
