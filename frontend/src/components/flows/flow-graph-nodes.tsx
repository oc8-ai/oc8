// The stage node and outcome edge views both flow canvases draw. Lazy
// chunks only: they import React Flow.

import {
  BaseEdge,
  EdgeLabelRenderer,
  Handle,
  Position,
  getBezierPath,
  type EdgeProps,
  type NodeProps,
} from "@xyflow/react";
import { AlertTriangle } from "lucide-react";
import { useContext } from "react";

import { KIND_ICON } from "@/components/flows/flow-graph-model";
import {
  EditorControlsContext,
  edgeColor,
  handleLeft,
  hitArea,
  type OutcomeEdge,
  type StageNode,
} from "@/components/flows/flow-graph-shared";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

function JoinControl({ nodeKey, all }: { nodeKey: string; all: boolean }) {
  const t = useT();
  const editor = useContext(EditorControlsContext);
  const options = [
    [false, t("any", "eines"), t("Start after any of them", "Nach einem davon starten")],
    [true, t("all", "alle"), t("Start after all of them", "Nach allen davon starten")],
  ] as const;
  if (!editor) {
    return (
      <span data-testid="graph-stage-join" className="ml-auto shrink-0 text-muted-foreground">
        {all ? t("after all", "nach allen") : t("after any", "nach einem")}
      </span>
    );
  }
  return (
    <span
      role="group"
      aria-label={t("Wait for", "Warten auf")}
      className="nodrag ml-auto flex shrink-0 overflow-hidden rounded border border-border"
    >
      {options.map(([value, label, title]) => (
        <button
          key={label}
          type="button"
          title={title}
          aria-label={title}
          aria-pressed={all === value}
          onClick={(e) => {
            e.stopPropagation();
            if (all !== value) editor.onSetJoin(nodeKey, value);
          }}
          className={cn(
            "px-1 leading-4",
            all === value ? "bg-primary/15 text-primary" : "text-muted-foreground",
          )}
        >
          {label}
        </button>
      ))}
    </span>
  );
}

export function StageNodeView({ id, data, isConnectable }: NodeProps<StageNode>) {
  const t = useT();
  const Icon = KIND_ICON[data.kind];
  const status = data.run?.color;
  return (
    <div
      data-testid={`graph-stage-${data.stageId}`}
      data-status={data.run?.status}
      className={cn(
        "relative flex h-full w-full flex-col gap-0.5 rounded-lg border bg-panel px-3 pt-2 text-left text-xs shadow-sm",
        data.selected && "ring-2 ring-primary",
      )}
      style={
        status
          ? {
              borderColor: `color-mix(in oklab, ${status} 60%, var(--border))`,
              background: `color-mix(in oklab, ${status} 10%, var(--panel))`,
            }
          : data.problems.length > 0
            ? { borderColor: "var(--status-error)" }
            : undefined
      }
    >
      <Handle
        type="target"
        position={Position.Top}
        id="in"
        aria-label={t("Incoming connection", "Eingehende Verbindung")}
        isConnectable={isConnectable}
        isConnectableStart={false}
      />
      <div className="flex min-w-0 items-center gap-1.5">
        <Icon className="h-4 w-4 shrink-0 text-primary" aria-hidden />
        <span
          title={data.name}
          className={cn("truncate text-sm font-medium", data.untitled && "font-mono")}
        >
          {data.name}
        </span>
        {data.problems.length > 0 && (
          <span
            data-testid="graph-stage-problems"
            title={data.problems.join("\n")}
            className="ml-auto inline-flex shrink-0 items-center gap-0.5 text-[color:var(--status-error)]"
          >
            <AlertTriangle className="h-3.5 w-3.5" aria-hidden />
            {data.problems.length}
          </span>
        )}
      </div>
      <div className="flex min-w-0 items-center gap-1.5 text-muted-foreground">
        <span className="shrink-0">{data.kindLabel}</span>
        {data.target && <span className="truncate text-foreground">{data.target}</span>}
        {data.join && <JoinControl nodeKey={id} all={data.join.all} />}
      </div>
      {data.run && (
        <div className="flex min-w-0 items-center gap-1.5">
          <span
            className={cn("shrink-0", data.run.status === "running" && "motion-safe:animate-pulse")}
            style={{ color: data.run.color }}
          >
            {data.run.label}
          </span>
          {data.run.round && (
            <span className="truncate rounded-full border border-[color:var(--status-warning)]/40 px-1.5 text-[color:var(--status-warning)]">
              {data.run.round}
            </span>
          )}
        </div>
      )}
      {data.outcomes.map((o, i) => (
        <span
          key={o.id}
          data-testid={`graph-outcome-${data.stageId}-${o.id}`}
          data-problem={o.problem ? "true" : undefined}
          className={cn(
            "absolute bottom-1.5 -translate-x-1/2 font-mono leading-none",
            o.problem ? "text-[color:var(--status-error)]" : "text-muted-foreground",
          )}
          style={{ left: handleLeft(i, data.outcomes.length) }}
        >
          {o.id}
        </span>
      ))}
      {data.outcomes.map((o, i) => (
        <Handle
          key={o.id}
          type="source"
          position={Position.Bottom}
          id={o.id}
          aria-label={
            isConnectable
              ? t(`Outcome ${o.id}: drag to a stage`, `Ergebnis ${o.id}: auf eine Stufe ziehen`)
              : t(`Outcome ${o.id}`, `Ergebnis ${o.id}`)
          }
          isConnectable={isConnectable}
          isConnectableEnd={false}
          className="oc8-outcome-handle"
          style={{
            left: handleLeft(i, data.outcomes.length),
            ...hitArea(data.outcomes.length),
            ...(o.problem ? { background: "var(--status-error)" } : {}),
          }}
        />
      ))}
    </div>
  );
}

export function OutcomeEdgeView({
  id,
  sourceX,
  sourceY,
  sourcePosition,
  targetX,
  targetY,
  targetPosition,
  markerEnd,
  data,
  selected,
}: EdgeProps<OutcomeEdge>) {
  const t = useT();
  const editor = useContext(EditorControlsContext);
  const [path, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    sourcePosition,
    targetX,
    targetY,
    targetPosition,
  });
  const kind = data?.kind ?? "after";
  const color = selected ? "var(--primary)" : edgeColor(kind);
  const labelStyle = {
    transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
    color: kind === "after" && !selected ? "var(--muted-foreground)" : color,
    borderColor: kind === "after" && !selected ? "var(--border)" : color,
  };
  const labelClass =
    "nodrag nopan pointer-events-auto absolute rounded-md border bg-panel px-1.5 py-0.5 font-mono text-xs";
  return (
    <>
      <BaseEdge
        id={id}
        path={path}
        markerEnd={markerEnd}
        interactionWidth={20}
        style={{
          stroke: color,
          strokeWidth: selected ? 2.5 : 1.5,
          ...(kind === "after" ? {} : { strokeDasharray: "6 4" }),
        }}
      />
      <EdgeLabelRenderer>
        {editor ? (
          <button
            type="button"
            data-testid="graph-edge-label"
            data-kind={kind}
            title={data?.title ?? undefined}
            aria-label={t(
              `Select the edge ${data?.label ?? ""}`,
              `Kante ${data?.label ?? ""} auswählen`,
            )}
            aria-pressed={!!selected}
            onClick={(e) => {
              e.stopPropagation();
              editor.onSelectEdge(id);
            }}
            className={labelClass}
            style={labelStyle}
          >
            {data?.label}
          </button>
        ) : (
          <div
            data-testid="graph-edge-label"
            data-kind={kind}
            title={data?.title ?? undefined}
            className={labelClass}
            style={labelStyle}
          >
            {data?.label}
          </div>
        )}
      </EdgeLabelRenderer>
    </>
  );
}
