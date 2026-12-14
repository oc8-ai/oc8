// What the flow canvas draws, as plain data: the stages' nodes (kind,
// target, outcomes, problems, a run's status and round) and the labelled
// edges. React Flow-free, so the server render and tests need none of it.

import { Bot, ListChecks, Send, ShieldCheck, type LucideIcon } from "lucide-react";

import {
  STAGE_OUTCOMES,
  displayName,
  kindLabel,
  type StageDraft,
} from "@/components/flows/flow-draft";
import {
  draftToGraph,
  runToDraft,
  type GraphEdge,
  type Layout,
} from "@/components/flows/flow-graph";
import { stageStatusColor, stageStatusText } from "@/lib/flows";
import type { FlowRunDTO, FlowStageKind, FlowStageStatus } from "@/lib/hooks";

type Tr = (en: string, de: string) => string;

export const KIND_ICON: Record<FlowStageKind, LucideIcon> = {
  handoff: Send,
  agent: Bot,
  approval: ShieldCheck,
  for_each: ListChecks,
};

/** The kinds in the order the editor's palette offers them. */
export const STAGE_KINDS: FlowStageKind[] = ["agent", "approval", "handoff", "for_each"];

/** Display names for the ids a stage targets. */
export interface GraphNames {
  department: (id: string) => string;
  agent: (id: string) => string;
}

/** What a stage's node shows. A `type`, not an interface: React Flow wants
 *  node data assignable to `Record<string, unknown>`. */
export type StageNodeData = {
  stageId: string;
  /** What the stage is called on screen: its title, or its id. */
  name: string;
  /** Whether `name` is the id (no title): shown as code then. */
  untitled: boolean;
  kind: FlowStageKind;
  kindLabel: string;
  /** The receiving department, the agent that runs or the deciding one. */
  target: string;
  /** One handle per outcome; `problem` for a repeat's outcome the kind lacks. */
  outcomes: { id: string; problem: boolean }[];
  problems: string[];
  /** For a stage waiting for two or more outcomes: whether it waits for all
   *  of them (`after_all`) or the first; null otherwise. */
  join: { all: boolean } | null;
  /** The run's overlay: the stage's status and, once a repeat ran it again
   *  or can, its round. */
  run: {
    status: FlowStageStatus;
    label: string;
    color: string;
    round: string | null;
  } | null;
  selected: boolean;
  /** What a screen reader says of the node: name, kind and, on a run, status. */
  ariaLabel: string;
};

export interface ViewNode {
  id: string;
  kind: FlowStageKind;
  position: { x: number; y: number };
  data: StageNodeData;
}

export type EdgeData = {
  kind: GraphEdge["kind"];
  label: string;
  title: string | null;
};

export interface ViewEdge {
  id: string;
  source: string;
  sourceHandle: string;
  target: string;
  data: EdgeData;
}

function stageTarget(stage: StageDraft, names: GraphNames): string {
  const name = (id: string, of: (id: string) => string) => (id ? of(id) : "");
  switch (stage.kind) {
    case "handoff":
      return name(stage.handoff.toDepartmentId, names.department);
    case "agent":
      return stage.agent.name || name(stage.agent.agentId, names.agent);
    case "for_each":
      return stage.forEach.name || name(stage.forEach.agentId, names.agent);
    case "approval":
      return name(stage.approval.departmentId, names.department);
  }
}

function edgeData(edge: GraphEdge, source: StageDraft, t: Tr): EdgeData {
  if (edge.kind === "after") return { kind: edge.kind, label: edge.sourceHandle, title: null };
  const { when, backTo, max } = source.repeat!;
  return {
    kind: edge.kind,
    label: `${when} · ${t(`↻ max ${max}`, `↻ max. ${max}`)}`,
    title:
      edge.kind === "repeat_invalid"
        ? t(
            `This stage cannot end '${when}', so its repeat back to ${backTo} never runs.`,
            `Diese Stufe kann nicht mit '${when}' enden, daher läuft ihre Wiederholung zu ${backTo} nie.`,
          )
        : t(
            `On ${when}, goes back to ${backTo} (at most ${max} times)`,
            `Bei ${when} zurück zu ${backTo} (höchstens ${max}-mal)`,
          ),
  };
}

/** What the canvas is drawn from. */
export interface GraphInput {
  /** The flow's current stages; drawn unless there is a run. */
  draft: { stages: StageDraft[] };
  /** The flow's saved positions (`flow.layout`). */
  layout: Layout | null;
  /** Draws this run's own stages, coloured by status, instead. */
  run?: FlowRunDTO | null;
  names?: GraphNames;
  /** Problems by stage id, shown as a badge on the stage. */
  problems?: Record<string, string[]>;
  selectedStageId?: string | null;
}

/** The nodes and edges to draw: a run's own stages when there is a run (the
 *  version it ran may differ from the flow's current one), else the draft's;
 *  saved positions where a stage id has one, auto-layout for the rest. */
export function graphView({
  draft,
  layout,
  run,
  names,
  problems,
  selectedStageId,
  t,
}: GraphInput & { names: GraphNames; t: Tr }): { nodes: ViewNode[]; edges: ViewEdge[] } {
  const stages = run ? runToDraft(run.stages) : draft.stages;
  const graph = draftToGraph({ stages }, (run ? run.layout : null) ?? layout);
  const runStage = new Map((run?.stages ?? []).map((s) => [s.id, s]));
  const runEnded = run ? run.status !== "running" : false;
  const byKey = new Map(stages.map((s) => [s.key, s]));
  const incoming = new Map<string, number>();
  for (const e of graph.edges) {
    if (e.kind === "after") incoming.set(e.target, (incoming.get(e.target) ?? 0) + 1);
  }

  const nodes = graph.nodes.map((n): ViewNode => {
    const stage = n.data.stage;
    const own = STAGE_OUTCOMES[stage.kind];
    const lacking =
      stage.repeat && !own.includes(stage.repeat.when) && stage.repeat.when
        ? [stage.repeat.when]
        : [];
    const fired = run ? runStage.get(stage.id) : undefined;
    let round: string | null = null;
    if (fired?.maxRounds) {
      const r = fired.round ?? 1;
      round = t(`Round ${r} of ${fired.maxRounds}`, `Runde ${r} von ${fired.maxRounds}`);
    } else if (fired?.round && fired.round > 1) {
      round = t(`Round ${fired.round}`, `Runde ${fired.round}`);
    }
    return {
      id: n.id,
      kind: n.kind,
      position: n.position,
      data: {
        stageId: stage.id,
        name: displayName(stage),
        untitled: !stage.title?.trim(),
        kind: stage.kind,
        kindLabel: kindLabel(stage.kind, t),
        target: stageTarget(stage, names),
        outcomes: [
          ...own.map((id) => ({ id, problem: false })),
          ...lacking.map((id) => ({ id, problem: true })),
        ],
        problems: problems?.[stage.id] ?? [],
        join: (incoming.get(n.id) ?? 0) >= 2 ? { all: stage.joinAll } : null,
        run: fired
          ? {
              status: fired.status,
              label: stageStatusText(fired.status, t, runEnded),
              color: stageStatusColor(fired.status),
              round,
            }
          : null,
        selected: !!selectedStageId && stage.id === selectedStageId,
        ariaLabel: [
          displayName(stage),
          kindLabel(stage.kind, t),
          fired ? stageStatusText(fired.status, t, runEnded) : null,
        ]
          .filter(Boolean)
          .join(", "),
      },
    };
  });
  const edges = graph.edges.map(
    (e): ViewEdge => ({
      id: e.id,
      source: e.source,
      sourceHandle: e.sourceHandle,
      target: e.target,
      data: edgeData(e, byKey.get(e.source)!, t),
    }),
  );
  return { nodes, edges };
}

/** The drag data type a palette entry carries onto the editor's canvas: the
 *  stage kind to add. */
export const STAGE_KIND_MIME = "application/x-oc8-stage-kind";
