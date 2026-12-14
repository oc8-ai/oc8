// The React Flow side of `FlowEditor`, loaded lazily on the client only, like
// the viewer's (flow-graph-canvas.tsx), whose node and edge views it shares.
// It holds no draft: it draws the one it is given and reports what the person
// does (move, connect, select, drop a palette entry); the editor decides.

import "@xyflow/react/dist/style.css";

import {
  Background,
  Controls,
  MarkerType,
  MiniMap,
  ReactFlow,
  type Connection,
  type NodeChangeset,
  type ReactFlowInstance,
} from "@xyflow/react";
import {
  memo,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent,
  type KeyboardEvent,
} from "react";

import { edgeTypes, nodeTypes } from "@/components/flows/flow-graph-node-types";
import {
  EditorControlsContext,
  NO_NAMES,
  SELECT_KEYS,
  THEME,
  edgeColor,
  nodeHandles,
  type EditorControls,
  type OutcomeEdge,
  type StageNode,
} from "@/components/flows/flow-graph-shared";
import {
  STAGE_KIND_MIME,
  STAGE_KINDS,
  graphView,
  type GraphNames,
} from "@/components/flows/flow-graph-model";
import {
  NODE_HEIGHT,
  NODE_WIDTH,
  revealViewport,
  type Layout,
  type Point,
} from "@/components/flows/flow-graph";
import type { StageDraft } from "@/components/flows/flow-draft";
import type { FlowStageKind } from "@/lib/hooks";
import { coveredInset, type EditorLayout } from "@/components/flows/use-editor-layout";
import { fitDuration, usePrefersReducedMotion } from "@/components/flows/use-reduced-motion";
import { useT } from "@/lib/i18n";

/** Room at the top for the editor's "+ Add stage" button, which floats over
 *  the canvas's top left: the first stage of a new flow, and a fitted flow's
 *  top row, start below it. */
const ADD_MENU_ROOM = 40;
const CLEAR_OF_ADD_MENU = { top: `${ADD_MENU_ROOM + 16}px`, x: "24px", bottom: "24px" } as const;

export type CanvasSelection = { stage: string } | { edge: string } | null;

export interface FlowEditorCanvasProps {
  draft: { stages: StageDraft[] };
  layout: Layout;
  names?: GraphNames;
  /** Problems by stage id, shown as a badge on the stage. */
  problems: Record<string, string[]>;
  selection: CanvasSelection;
  /** Centre this stage (key) whenever the request changes. */
  focus: { key: string } | null;
  label: string;
  onSelect: (selection: CanvasSelection) => void;
  onConnect: (connection: { source: string; sourceHandle: string | null; target: string }) => void;
  isValidConnection: (connection: {
    source: string | null;
    sourceHandle?: string | null;
    target: string | null;
  }) => boolean;
  /** A stage (key) was dragged to `position`. */
  onMoveStage: (key: string, position: Point) => void;
  onSetJoin: (key: string, all: boolean) => void;
  /** A palette entry was dropped: add a stage of `kind` at `position`. */
  onDropStage: (kind: FlowStageKind, position: Point) => void;
  /** What lies over the canvas while a stage is shown (the inspector as a
   *  drawer or sheet): a stage brought into view goes beside or above it. */
  coveredBy?: EditorLayout | null;
}

function FlowEditorCanvas({
  draft,
  layout,
  names,
  problems,
  selection,
  focus,
  label,
  onSelect,
  onConnect,
  isValidConnection,
  onMoveStage,
  onSetJoin,
  onDropStage,
  coveredBy = null,
}: FlowEditorCanvasProps) {
  const t = useT();
  const reducedMotion = usePrefersReducedMotion();
  // Fit once, on load, and only a flow that has stages: an empty one stays at
  // zoom 1 and does not jump when its first stage arrives. Never closer than
  // 1, so a flow that fits at a readable zoom opens at one (from
  // MIN_READABLE_ZOOM up); only a flow too big for that opens smaller.
  const [fitOnLoad] = useState(() => draft.stages.length > 0);
  const selectedKey = selection && "stage" in selection ? selection.stage : null;
  const selectedEdge = selection && "edge" in selection ? selection.edge : null;
  const selectedStageId = draft.stages.find((s) => s.key === selectedKey)?.id ?? null;
  const view = useMemo(
    () =>
      graphView({
        draft,
        layout,
        names: names ?? NO_NAMES,
        problems,
        selectedStageId,
        t,
      }),
    [draft, layout, names, problems, selectedStageId, t],
  );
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
        focusable: true,
        draggable: true,
        connectable: true,
        selectable: false,
      })),
    [view.nodes],
  );
  // React Flow moves a dragged node through `onNodesChange`; the draft gets
  // the position once the drag ends. A new draw starts from the draft again.
  const [nodes, setNodes] = useState(rfNodes);
  const [drawn, setDrawn] = useState(rfNodes);
  if (drawn !== rfNodes) {
    setDrawn(rfNodes);
    setNodes(rfNodes);
  }
  const onNodesChange = useCallback(
    (changes: NodeChangeset<StageNode>) => setNodes((ns) => changes.applyTo(ns)),
    [],
  );
  const edges = useMemo(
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
        selected: e.id === selectedEdge,
        markerEnd: {
          type: MarkerType.ArrowClosed,
          color: e.id === selectedEdge ? "var(--primary)" : edgeColor(e.data.kind),
        },
      })),
    [view.edges, selectedEdge],
  );

  const instance = useRef<ReactFlowInstance<StageNode, OutcomeEdge> | null>(null);
  const pane = useRef<HTMLDivElement>(null);
  // A new stage, or one a problem points at: into view at a readable zoom,
  // and no move at all when it is readable in view already.
  useEffect(() => {
    if (!focus || !instance.current || !pane.current) return;
    const stage = draft.stages.find((s) => s.key === focus.key);
    const at = stage ? layout[stage.id] : undefined;
    if (!at) return;
    const rect = pane.current.getBoundingClientRect();
    const remPx = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
    const inset = coveredBy
      ? coveredInset(
          coveredBy,
          rect,
          { width: window.innerWidth, height: window.innerHeight },
          remPx,
        )
      : undefined;
    const next = revealViewport(
      instance.current.getViewport(),
      { width: pane.current.clientWidth, height: pane.current.clientHeight },
      { ...at, width: NODE_WIDTH, height: NODE_HEIGHT },
      inset,
    );
    if (next) void instance.current.setViewport(next, { duration: fitDuration(reducedMotion) });
    // Only a new request moves the view, not a change of the setting.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focus]);

  const controls = useMemo(
    (): EditorControls => ({ onSetJoin, onSelectEdge: (id) => onSelect({ edge: id }) }),
    [onSetJoin, onSelect],
  );

  function onDragOver(event: DragEvent<HTMLDivElement>) {
    if (!event.dataTransfer.types.includes(STAGE_KIND_MIME)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  }

  function onDrop(event: DragEvent<HTMLDivElement>) {
    const kind = event.dataTransfer.getData(STAGE_KIND_MIME) as FlowStageKind;
    if (!STAGE_KINDS.includes(kind)) return;
    event.preventDefault();
    const at = instance.current?.screenToFlowPosition({ x: event.clientX, y: event.clientY }) ?? {
      x: event.clientX,
      y: event.clientY,
    };
    // The pointer holds the node by its middle.
    onDropStage(kind, { x: at.x - NODE_WIDTH / 2, y: at.y - NODE_HEIGHT / 2 });
  }

  // Nodes are not React Flow-selectable (the editor owns the selection), so
  // Enter or Space on a focused node selects it here, as a click does.
  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (!SELECT_KEYS.has(event.key)) return;
    const el = event.target as HTMLElement;
    if (!el.classList.contains("react-flow__node") || !el.dataset.id) return;
    event.preventDefault();
    onSelect({ stage: el.dataset.id });
  }

  return (
    <EditorControlsContext.Provider value={controls}>
      <div
        ref={pane}
        className="h-full w-full"
        style={THEME}
        role="group"
        aria-label={label}
        onKeyDown={onKeyDown}
        onDragOver={onDragOver}
        onDrop={onDrop}
      >
        <ReactFlow<StageNode, OutcomeEdge>
          nodes={nodes}
          edges={edges}
          nodeTypes={nodeTypes}
          edgeTypes={edgeTypes}
          onNodesChange={onNodesChange}
          onNodeDragStop={(_, node) => onMoveStage(node.id, node.position)}
          onConnect={(c: Connection) =>
            onConnect({ source: c.source, sourceHandle: c.sourceHandle, target: c.target })
          }
          isValidConnection={(c) => isValidConnection(c)}
          onNodeClick={(_, node) => onSelect({ stage: node.id })}
          onEdgeClick={(_, edge) => onSelect({ edge: edge.id })}
          onPaneClick={() => onSelect(null)}
          onInit={(i) => {
            instance.current = i;
          }}
          elementsSelectable={false}
          deleteKeyCode={null}
          connectionRadius={40}
          fitView={fitOnLoad}
          fitViewOptions={{
            maxZoom: 1,
            duration: fitDuration(reducedMotion),
            padding: CLEAR_OF_ADD_MENU,
          }}
          defaultViewport={{ x: 0, y: ADD_MENU_ROOM, zoom: 1 }}
          minZoom={0.2}
        >
          <Background />
          <Controls showInteractive={false} />
          <MiniMap pannable zoomable nodeColor={() => "var(--muted-foreground)"} />
        </ReactFlow>
      </div>
    </EditorControlsContext.Provider>
  );
}

export default memo(FlowEditorCanvas);
