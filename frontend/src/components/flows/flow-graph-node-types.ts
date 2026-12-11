// The node and edge types both flow canvases register. Lazy chunks only.

import { OutcomeEdgeView, StageNodeView } from "@/components/flows/flow-graph-nodes";

// Outside the component: React Flow warns when these change between renders.
export const nodeTypes = {
  handoff: StageNodeView,
  agent: StageNodeView,
  approval: StageNodeView,
  for_each: StageNodeView,
};
export const edgeTypes = { outcome: OutcomeEdgeView };
