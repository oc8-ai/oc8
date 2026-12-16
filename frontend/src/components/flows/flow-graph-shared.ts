// What the flow canvases (the viewer's, flow-graph-canvas.tsx, and the
// editor's, flow-editor-canvas.tsx) share besides their node and edge views:
// node and edge types, the theme, handle boxes and the editor's controls.
// It imports React Flow, so only those lazy chunks may import it.

import { Position, type Edge, type Node, type NodeHandle } from "@xyflow/react";
import { createContext, type CSSProperties } from "react";

import { NODE_HEIGHT, NODE_WIDTH } from "@/components/flows/flow-graph";
import type {
  EdgeData,
  GraphNames,
  StageNodeData,
  ViewNode,
} from "@/components/flows/flow-graph-model";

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
export const handleLeft = (i: number, n: number) => `${((i + 1) / (n + 1)) * 100}%`;

/** The invisible grab area around an outcome's dot (CSS `::before` of
 *  `.oc8-outcome-handle`): 24 px, narrowed to the gap between neighbours so
 *  a close outcome is not grabbed by mistake. It never moves the anchor. */
export const HIT_SIZE = 24;
export const hitArea = (n: number) =>
  ({ "--oc8-hit-w": `${Math.min(HIT_SIZE, NODE_WIDTH / (n + 1))}px` }) as CSSProperties;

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
