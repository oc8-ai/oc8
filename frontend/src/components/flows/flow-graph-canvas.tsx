// The React Flow side of `FlowGraphView`, loaded lazily on the client only:
// React Flow and its stylesheet stay out of the server render and out of
// every page that draws no flow. Read-only: nothing here moves or connects.
// The node and edge views are shared with the editor's canvas
// (flow-editor-canvas.tsx), which turns on their editing controls through
// `EditorControls`.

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
  type NodeHandle,
  type NodeProps,
} from "@xyflow/react";
import { AlertTriangle } from "lucide-react";
import {
  createContext,
  memo,
  useContext,
  useMemo,
  type CSSProperties,
  type KeyboardEvent,
} from "react";

import {
  KIND_ICON,
  graphView,
  type EdgeData,
  type GraphInput,
  type GraphNames,
  type StageNodeData,
  type ViewNode,
} from "@/components/flows/flow-graph-model";
import { NODE_HEIGHT, NODE_WIDTH } from "@/components/flows/flow-graph";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type StageNode = Node<StageNodeData>;
export type OutcomeEdge = Edge<EdgeData, "outcome">;

/** What the editor's canvas lets a node and an edge do; absent (null) in the
 *  read-only viewer. */
export interface EditorControls {
  /** Let the stage (key) wait for all of its outcomes, or any. */
  onSetJoin: (key: string, all: boolean) => void;
  /** Select an edge (its label is a button, for the keyboard). */
  onSelectEdge: (id: string) => void;
}

export const EditorControlsContext = createContext<EditorControls | null>(null);

/** React Flow's look in the app's tokens: its own palette never shows. */
export const THEME = {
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

export const edgeColor = (kind: EdgeData["kind"]) =>
  kind === "repeat_invalid"
    ? "var(--status-error)"
    : kind === "repeat"
      ? "var(--status-warning)"
      : "var(--muted-foreground)";

/** Where an outcome's handle sits along the node's bottom edge. */
const handleLeft = (i: number, n: number) => `${((i + 1) / (n + 1)) * 100}%`;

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

function StageNodeView({ id, data, isConnectable }: NodeProps<StageNode>) {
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
        isConnectable={isConnectable}
        isConnectableStart={false}
      />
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
          isConnectable={isConnectable}
          isConnectableEnd={false}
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

// Outside the component: React Flow warns when these change between renders.
export const nodeTypes = {
  handoff: StageNodeView,
  agent: StageNodeView,
  approval: StageNodeView,
  for_each: StageNodeView,
};
export const edgeTypes = { outcome: OutcomeEdgeView };

/** A handle's box: React Flow reads where edges meet a node from these
 *  until (and whether or not) it has measured the node itself. */
const HANDLE_SIZE = 8;

export function nodeHandles(n: ViewNode): NodeHandle[] {
  const half = HANDLE_SIZE / 2;
  const box = { width: HANDLE_SIZE, height: HANDLE_SIZE };
  const count = n.data.outcomes.length;
  return [
    {
      id: "in",
      type: "target",
      position: Position.Top,
      x: NODE_WIDTH / 2 - half,
      y: -half,
      ...box,
    },
    ...n.data.outcomes.map(
      (o, i): NodeHandle => ({
        id: o.id,
        type: "source",
        position: Position.Bottom,
        x: (NODE_WIDTH * (i + 1)) / (count + 1) - half,
        y: NODE_HEIGHT - half,
        ...box,
      }),
    ),
  ];
}

export const NO_NAMES: GraphNames = { department: (id) => id, agent: (id) => id };
export const SELECT_KEYS = new Set(["Enter", " "]);

function FlowGraphCanvas({
  onSelectStage,
  label,
  draft,
  layout,
  run,
  names,
  problems,
  selectedStageId,
}: GraphInput & {
  onSelectStage?: (stageId: string) => void;
  label: string;
}) {
  const t = useT();
  const view = useMemo(
    () =>
      graphView({
        draft,
        layout,
        run,
        names: names ?? NO_NAMES,
        problems,
        selectedStageId,
        t,
      }),
    [draft, layout, run, names, problems, selectedStageId, t],
  );
  // Every node carries its size and handles: React Flow drops a node's
  // measured handles whenever it gets a new node object (each poll of a
  // run), and its edges with them until it measures again.
  const rfNodes = useMemo(
    (): StageNode[] =>
      view.nodes.map((n) => ({
        id: n.id,
        type: n.kind,
        position: n.position,
        data: n.data,
        width: NODE_WIDTH,
        height: NODE_HEIGHT,
        measured: { width: NODE_WIDTH, height: NODE_HEIGHT },
        handles: nodeHandles(n),
        ariaLabel: n.data.ariaLabel,
        focusable: !!onSelectStage,
        draggable: false,
        connectable: false,
        selectable: false,
      })),
    [view.nodes, onSelectStage],
  );
  const rfEdges = useMemo(
    (): OutcomeEdge[] =>
      view.edges.map((e) => ({
        id: e.id,
        type: "outcome",
        source: e.source,
        sourceHandle: e.sourceHandle,
        target: e.target,
        targetHandle: "in",
        data: e.data,
        selectable: false,
        markerEnd: { type: MarkerType.ArrowClosed, color: edgeColor(e.data.kind) },
      })),
    [view.edges],
  );
  const stageOf = useMemo(
    () => new Map(view.nodes.map((n) => [n.id, n.data.stageId])),
    [view.nodes],
  );

  // React Flow selects a focused node on Enter or Space only when it is
  // selectable; these are not, so the keys open the stage here, as a click.
  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (!onSelectStage || !SELECT_KEYS.has(event.key)) return;
    const el = event.target as HTMLElement;
    if (!el.classList.contains("react-flow__node")) return;
    const stageId = stageOf.get(el.dataset.id ?? "");
    if (stageId === undefined) return;
    event.preventDefault();
    onSelectStage(stageId);
  }

  return (
    <div
      className="h-full w-full"
      style={THEME}
      role="group"
      aria-label={label}
      onKeyDown={onKeyDown}
    >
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

export default memo(FlowGraphCanvas);
