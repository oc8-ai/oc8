// The React Flow side of `FlowGraphView`, loaded lazily on the client only:
// React Flow and its stylesheet stay out of the server render and out of
// every page that draws no flow. Read-only: nothing here moves or connects.
// The node and edge views (flow-graph-nodes.tsx) are shared with the
// editor's canvas (flow-editor-canvas.tsx), which turns on their editing
// controls through `EditorControls`.

import "@xyflow/react/dist/style.css";

import { Background, Controls, MarkerType, MiniMap, ReactFlow } from "@xyflow/react";
import { memo, useMemo, type KeyboardEvent } from "react";

import { NODE_HEIGHT, NODE_WIDTH } from "@/components/flows/flow-graph";
import { graphView, type GraphInput } from "@/components/flows/flow-graph-model";
import { edgeTypes, nodeTypes } from "@/components/flows/flow-graph-node-types";
import {
  NO_NAMES,
  SELECT_KEYS,
  THEME,
  edgeColor,
  nodeHandles,
  type OutcomeEdge,
  type StageNode,
} from "@/components/flows/flow-graph-shared";
import { useT } from "@/lib/i18n";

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
