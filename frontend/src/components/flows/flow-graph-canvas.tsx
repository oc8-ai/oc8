// The React Flow side of `FlowGraphView`, loaded lazily on the client only:
// React Flow and its stylesheet stay out of the server render and out of
// every page that draws no flow. Read-only: nothing here moves or connects.

import "@xyflow/react/dist/style.css";

import {
  Background,
  BaseEdge,
  Controls,
  EdgeLabelRenderer,
  Handle,
  MarkerType,
  MiniMap,
  Position,
  ReactFlow,
  getBezierPath,
  type Edge,
  type EdgeProps,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import { AlertTriangle, Bot, ListChecks, Send, ShieldCheck, type LucideIcon } from "lucide-react";
import type { CSSProperties } from "react";

import type {
  EdgeData,
  StageNodeData,
  ViewEdge,
  ViewNode,
} from "@/components/flows/flow-graph-model";
import { NODE_HEIGHT, NODE_WIDTH } from "@/components/flows/flow-graph";
import type { FlowStageKind } from "@/lib/hooks";
import { cn } from "@/lib/utils";

type StageNode = Node<StageNodeData>;
type OutcomeEdge = Edge<EdgeData, "outcome">;

const KIND_ICON: Record<FlowStageKind, LucideIcon> = {
  handoff: Send,
  agent: Bot,
  approval: ShieldCheck,
  for_each: ListChecks,
};

/** React Flow's look in the app's tokens: its own palette never shows. */
const THEME = {
  "--xy-background-color": "transparent",
  "--xy-background-pattern-dots-color": "var(--border)",
  "--xy-edge-stroke": "var(--muted-foreground)",
  "--xy-edge-stroke-selected": "var(--primary)",
  "--xy-edge-label-background-color": "var(--panel)",
  "--xy-edge-label-color": "var(--foreground)",
  "--xy-handle-background-color": "var(--muted-foreground)",
  "--xy-handle-border-color": "var(--panel)",
  "--xy-minimap-background-color": "var(--panel)",
  "--xy-minimap-mask-background-color": "color-mix(in oklab, var(--background) 70%, transparent)",
  "--xy-minimap-node-background-color": "var(--muted)",
  "--xy-controls-button-background-color": "var(--panel)",
  "--xy-controls-button-background-color-hover": "var(--muted)",
  "--xy-controls-button-color": "var(--foreground)",
  "--xy-controls-button-color-hover": "var(--foreground)",
  "--xy-controls-button-border-color": "var(--border)",
  "--xy-controls-box-shadow": "none",
  "--xy-attribution-background-color": "transparent",
} as CSSProperties;

const edgeColor = (kind: EdgeData["kind"]) =>
  kind === "repeat_invalid"
    ? "var(--status-error)"
    : kind === "repeat"
      ? "var(--status-warning)"
      : "var(--muted-foreground)";

/** Where an outcome's handle sits along the node's bottom edge. */
const handleLeft = (i: number, n: number) => `${((i + 1) / (n + 1)) * 100}%`;

function StageNodeView({ data }: NodeProps<StageNode>) {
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
      <Handle type="target" position={Position.Top} id="in" isConnectable={false} />
      <div className="flex min-w-0 items-center gap-1.5">
        <Icon className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden />
        <span className="truncate font-mono font-medium">{data.stageId}</span>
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
          isConnectable={false}
          style={{
            left: handleLeft(i, data.outcomes.length),
            ...(o.problem ? { background: "var(--status-error)" } : {}),
          }}
        />
      ))}
    </div>
  );
}

function OutcomeEdgeView({
  id,
  sourceX,
  sourceY,
  sourcePosition,
  targetX,
  targetY,
  targetPosition,
  markerEnd,
  data,
}: EdgeProps<OutcomeEdge>) {
  const [path, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    sourcePosition,
    targetX,
    targetY,
    targetPosition,
  });
  const kind = data?.kind ?? "after";
  const color = edgeColor(kind);
  return (
    <>
      <BaseEdge
        id={id}
        path={path}
        markerEnd={markerEnd}
        style={{
          stroke: color,
          strokeWidth: 1.5,
          ...(kind === "after" ? {} : { strokeDasharray: "6 4" }),
        }}
      />
      <EdgeLabelRenderer>
        <div
          data-testid="graph-edge-label"
          data-kind={kind}
          title={data?.title ?? undefined}
          className="nodrag nopan pointer-events-auto absolute rounded-md border bg-panel px-1.5 py-0.5 font-mono text-xs"
          style={{
            transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
            color: kind === "after" ? "var(--muted-foreground)" : color,
            borderColor: kind === "after" ? "var(--border)" : color,
          }}
        >
          {data?.label}
        </div>
      </EdgeLabelRenderer>
    </>
  );
}

// Outside the component: React Flow warns when these change between renders.
const nodeTypes = {
  handoff: StageNodeView,
  agent: StageNodeView,
  approval: StageNodeView,
  for_each: StageNodeView,
};
const edgeTypes = { outcome: OutcomeEdgeView };

export default function FlowGraphCanvas({
  nodes,
  edges,
  onSelectStage,
  label,
}: {
  nodes: ViewNode[];
  edges: ViewEdge[];
  onSelectStage?: (stageId: string) => void;
  label: string;
}) {
  const rfNodes: StageNode[] = nodes.map((n) => ({
    id: n.id,
    type: n.kind,
    position: n.position,
    data: n.data,
    width: NODE_WIDTH,
    height: NODE_HEIGHT,
    draggable: false,
    connectable: false,
    selectable: false,
  }));
  const rfEdges: OutcomeEdge[] = edges.map((e) => ({
    id: e.id,
    type: "outcome",
    source: e.source,
    sourceHandle: e.sourceHandle,
    target: e.target,
    targetHandle: "in",
    data: e.data,
    selectable: false,
    markerEnd: { type: MarkerType.ArrowClosed, color: edgeColor(e.data.kind) },
  }));
  return (
    <div className="h-full w-full" style={THEME} aria-label={label} role="figure">
      <ReactFlow<StageNode, OutcomeEdge>
        nodes={rfNodes}
        edges={rfEdges}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        nodesDraggable={false}
        nodesConnectable={false}
        elementsSelectable={false}
        onNodeClick={onSelectStage ? (_, node) => onSelectStage(node.data.stageId) : undefined}
        fitView
        minZoom={0.2}
      >
        <Background />
        <Controls showInteractive={false} />
        <MiniMap
          pannable
          zoomable
          nodeColor={(n: StageNode) => n.data.run?.color ?? "var(--muted-foreground)"}
        />
      </ReactFlow>
    </div>
  );
}
