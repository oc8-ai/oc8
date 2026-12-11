// The Batch tab on the agent detail page: a spreadsheet run row by row through
// this agent. A list of the agent's batches, the new-batch wizard, and a batch's
// detail with its controls, rows and result downloads. The server decides who
// may do what (`mayStart`, `mayControl`, `mayEdit`); this only shows it.

import { useState } from "react";
import { Panel } from "@/components/app-shell";
import { AgentBatchDetail } from "@/components/agent-batch-detail";
import { AgentBatchWizard } from "@/components/agent-batch-wizard";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useT } from "@/lib/i18n";
import { batchStatusText, useAgentBatches, type AgentBatch } from "@/lib/agent-batches";

const unsettled = (b: AgentBatch) => b.counts.queued + b.counts.running + b.counts.waiting;
/** Running with nothing left to start: every open row waits for a person. */
const onlyWaiting = (b: AgentBatch) =>
  b.status === "running" && b.counts.queued + b.counts.running === 0 && b.counts.waiting > 0;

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
          : data.unavailableReason === "paused"
            ? t(
                "The agent is paused. Resume it to run a batch.",
                "Der Agent ist pausiert. Setze ihn fort, um einen Batch zu starten.",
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
      <AgentBatchDetail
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
                  {onlyWaiting(b) && (
                    <span>{t("Waiting for a person", "Wartet auf eine Person")}</span>
                  )}
                  <span>
                    {b.rowCount - unsettled(b)} / {b.rowCount}
                  </span>
                  <Badge variant="outline">{batchStatusText(b.status, t)}</Badge>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
