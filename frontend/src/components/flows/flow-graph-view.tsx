// A flow as a graph, read-only: the published spec with its saved layout, or
// a run's own stages coloured by their status. React Flow measures the DOM,
// so the canvas renders on the client only (the page is server-rendered):
// it is loaded lazily, behind `ClientOnly`, with a placeholder until then.
// What it draws is worked out in flow-graph-model.ts, as plain data; the
// lazy module only renders it.

import { ClientOnly } from "@tanstack/react-router";
import { lazy, Suspense, useMemo } from "react";

import type { StageDraft } from "@/components/flows/flow-draft";
import type { Layout } from "@/components/flows/flow-graph";
import { graphView, type GraphNames } from "@/components/flows/flow-graph-model";
import type { FlowRunDTO } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

const FlowGraphCanvas = lazy(() => import("@/components/flows/flow-graph-canvas"));

/** Where the canvas goes while it loads, and on the server. */
function Placeholder({ label }: { label: string }) {
  return (
    <div className="grid h-full place-items-center text-xs text-muted-foreground">{label}</div>
  );
}

export function FlowGraphView({
  draft,
  layout,
  run,
  names,
  problems,
  onSelectStage,
  selectedStageId,
  className,
}: {
  /** The flow's current stages; drawn unless there is a run. */
  draft: { stages: StageDraft[] };
  /** The flow's saved positions (`flow.layout`). */
  layout: Layout | null;
  /** Draws this run's own stages, coloured by status, instead. */
  run?: FlowRunDTO | null;
  names?: GraphNames;
  /** Problems by stage id, shown as a badge on the stage. */
  problems?: Record<string, string[]>;
  onSelectStage?: (stageId: string) => void;
  selectedStageId?: string | null;
  className?: string;
}) {
  const t = useT();
  const view = useMemo(
    () =>
      graphView({
        draft,
        layout,
        run,
        names: names ?? { department: (id) => id, agent: (id) => id },
        problems,
        selectedStageId,
        t,
      }),
    [draft, layout, run, names, problems, selectedStageId, t],
  );
  const loading = <Placeholder label={t("Loading the diagram…", "Diagramm wird geladen…")} />;
  return (
    <div className={className ?? "h-[28rem] w-full"}>
      <ClientOnly fallback={loading}>
        <Suspense fallback={loading}>
          <FlowGraphCanvas
            nodes={view.nodes}
            edges={view.edges}
            onSelectStage={onSelectStage}
            label={
              run
                ? t("The run's stages as a diagram", "Die Stufen des Runs als Diagramm")
                : t("The flow's stages as a diagram", "Die Stufen des Flows als Diagramm")
            }
          />
        </Suspense>
      </ClientOnly>
    </div>
  );
}
