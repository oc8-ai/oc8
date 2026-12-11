// A flow as a graph, read-only: the published spec with its saved layout, or
// a run's own stages coloured by their status. React Flow measures the DOM,
// so the canvas renders on the client only (the page is server-rendered):
// it is loaded lazily, behind `ClientOnly`, with a placeholder until then.
// What it draws is worked out in flow-graph-model.ts, as plain data, inside
// the lazy chunk: the server render computes none of it.

import { ClientOnly } from "@tanstack/react-router";
import { lazy, Suspense } from "react";

import type { GraphInput } from "@/components/flows/flow-graph-model";
import { useT } from "@/lib/i18n";

const FlowGraphCanvas = lazy(() => import("@/components/flows/flow-graph-canvas"));

/** Where the canvas goes while it loads, and on the server. */
function Placeholder({ label }: { label: string }) {
  return (
    <div className="grid h-full place-items-center text-xs text-muted-foreground">{label}</div>
  );
}

export function FlowGraphView({
  onSelectStage,
  className,
  ...input
}: GraphInput & {
  onSelectStage?: (stageId: string) => void;
  className?: string;
}) {
  const t = useT();
  const loading = <Placeholder label={t("Loading the diagram…", "Diagramm wird geladen…")} />;
  return (
    <div className={className ?? "h-[28rem] w-full"}>
      <ClientOnly fallback={loading}>
        <Suspense fallback={loading}>
          <FlowGraphCanvas
            {...input}
            onSelectStage={onSelectStage}
            label={
              input.run
                ? t("The run's stages as a diagram", "Die Stufen des Runs als Diagramm")
                : t("The flow's stages as a diagram", "Die Stufen des Flows als Diagramm")
            }
          />
        </Suspense>
      </ClientOnly>
    </div>
  );
}
