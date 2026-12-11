// The flow draft as a graph the canvas edits: stages are nodes, `after`
// entries and repeat rules are edges. Pure functions over the draft model in
// flow-draft.ts, so `flowProblems` and `buildFlowSpec` stay the single source
// of truth; nothing here knows about React Flow.

import dagre from "@dagrejs/dagre";

import {
  STAGE_ID,
  STAGE_OUTCOMES,
  nextStageId,
  newStageDraft,
  stageEdges,
  topoSort,
  type StageDraft,
} from "@/components/flows/flow-draft";
import type { FlowStageKind } from "@/lib/hooks";

export { topoSort };

type Tr = (en: string, de: string) => string;

/** Anything holding the stages: the editor's whole form, or just them. */
type Draft = { stages: StageDraft[] };

export interface Point {
  x: number;
  y: number;
}

/** Saved positions by stage id (`flow.layout`). */
export type Layout = Record<string, Point>;

export interface GraphNode {
  /** The stage's key: stays put while its id is retyped. */
  id: string;
  stageId: string;
  kind: FlowStageKind;
  position: Point;
  data: { stage: StageDraft; index: number };
}

export interface GraphEdge {
  id: string;
  /** Stage keys. */
  source: string;
  /** The source's outcome: for a repeat rule, its `when`. */
  sourceHandle: string;
  target: string;
  /** `after`: the target waits for the source. `repeat`: the source's rule
   *  sends the run back to the target. */
  kind: "after" | "repeat";
}

/** Why a connection or rename is refused; `refusalMessage` words it. */
export type ConnectRefusal = "unknown" | "self" | "outcome" | "source_id" | "exists" | "cycle";
export type RenameRefusal = "id_taken";

export const NODE_WIDTH = 240;
export const NODE_HEIGHT = 96;

/** The one funnel every draft change goes through, the canvas's and the
 *  inspector's (a rename, a kind change, a join): it ends in `topoSort`, so
 *  `publishedAfter`'s earlier-stages rule keeps every edge by id. */
export function normalizeDraft(stages: StageDraft[]): StageDraft[] {
  return topoSort(stages);
}

const outcomeOf = (entry: string) => entry.slice(entry.lastIndexOf(".") + 1);
const refOf = (entry: string) => entry.slice(0, entry.lastIndexOf("."));

/** One edge per `after` entry that publishes (read by id), then one per
 *  repeat rule whose `back_to` names a stage. */
export function graphEdges(stages: StageDraft[]): GraphEdge[] {
  const edges = stageEdges(stages);
  const after: GraphEdge[] = stages.flatMap((target, i) => {
    const from = new Map(edges[i].map((j) => [stages[j].id, stages[j]]));
    return [...new Set(target.after)]
      .filter((entry) => {
        const source = from.get(refOf(entry));
        return source !== undefined && STAGE_OUTCOMES[source.kind].includes(outcomeOf(entry));
      })
      .map((entry) => {
        const source = from.get(refOf(entry))!;
        const outcome = outcomeOf(entry);
        return {
          id: `after:${source.key}:${outcome}:${target.key}`,
          source: source.key,
          sourceHandle: outcome,
          target: target.key,
          kind: "after" as const,
        };
      });
  });
  const repeat: GraphEdge[] = stages.flatMap((s) => {
    const back = s.repeat && stages.find((o) => o.id === s.repeat!.backTo && o.key !== s.key);
    if (!s.repeat || !back) return [];
    return [
      {
        id: `repeat:${s.key}`,
        source: s.key,
        sourceHandle: s.repeat.when,
        target: back.key,
        kind: "repeat" as const,
      },
    ];
  });
  return [...after, ...repeat];
}

/** The draft's nodes and edges; a stage without a saved position gets its
 *  auto-layout one. */
export function draftToGraph(
  draft: Draft,
  layout: Layout | null,
): { nodes: GraphNode[]; edges: GraphEdge[] } {
  let auto: Layout | null = null;
  const nodes = draft.stages.map((stage, index) => {
    let position = layout?.[stage.id];
    if (!position) {
      auto ??= autoLayout(draft);
      position = auto[stage.id];
    }
    return {
      id: stage.key,
      stageId: stage.id,
      kind: stage.kind,
      position: { ...position },
      data: { stage, index },
    };
  });
  return { nodes, edges: graphEdges(draft.stages) };
}

/** Whether stage `from` runs before stage `to` (index), over the edges. */
function reaches(edges: number[][], from: number, to: number): boolean {
  const seen = new Set<number>();
  const todo = [to];
  while (todo.length > 0) {
    const i = todo.pop()!;
    if (i === from) return true;
    if (seen.has(i)) continue;
    seen.add(i);
    todo.push(...edges[i]);
  }
  return false;
}

function connectRefusal(
  stages: StageDraft[],
  sourceKey: string,
  outcome: string,
  targetKey: string,
): ConnectRefusal | null {
  const s = stages.findIndex((x) => x.key === sourceKey);
  const t = stages.findIndex((x) => x.key === targetKey);
  if (s < 0 || t < 0) return "unknown";
  if (s === t) return "self";
  const source = stages[s];
  if (!STAGE_OUTCOMES[source.kind].includes(outcome)) return "outcome";
  // An entry names the source by id: without a valid one nothing publishes.
  if (!STAGE_ID.test(source.id) || stages.findIndex((x) => x.id === source.id) !== s) {
    return "source_id";
  }
  if (stages[t].after.includes(`${source.id}.${outcome}`)) return "exists";
  // The target already runs before the source: the new edge closes a loop.
  if (reaches(stageEdges(stages), t, s)) return "cycle";
  return null;
}

/** Let the target wait for the source's outcome, besides what it waits for
 *  already, and re-sort the stages so each follows what it waits for. */
export function connect<D extends Draft>(
  draft: D,
  sourceKey: string,
  outcome: string,
  targetKey: string,
): { draft: D } | { refusal: ConnectRefusal } {
  const refusal = connectRefusal(draft.stages, sourceKey, outcome, targetKey);
  if (refusal) return { refusal };
  const source = draft.stages.find((s) => s.key === sourceKey)!;
  const entry = `${source.id}.${outcome}`;
  const stages = draft.stages.map((s) =>
    s.key === targetKey ? { ...s, after: [...s.after, entry] } : s,
  );
  return { draft: { ...draft, stages: normalizeDraft(stages) } };
}

/** Whether `connect` would take this connection (React Flow's check while
 *  dragging). */
export function isValidConnection(
  draft: Draft,
  connection: { source: string | null; sourceHandle?: string | null; target: string | null },
): boolean {
  const { source, sourceHandle, target } = connection;
  if (!source || !sourceHandle || !target) return false;
  return connectRefusal(draft.stages, source, sourceHandle, target) === null;
}

/** Remove one edge by its id: an `after` entry, or a stage's repeat rule. */
export function disconnect<D extends Draft>(draft: D, edgeId: string): D {
  const edge = graphEdges(draft.stages).find((e) => e.id === edgeId);
  if (!edge) return draft;
  const stages = draft.stages.map((s) => {
    if (edge.kind === "repeat") return s.key === edge.source ? { ...s, repeat: null } : s;
    if (s.key !== edge.target) return s;
    const source = draft.stages.find((o) => o.key === edge.source)!;
    const entry = `${source.id}.${edge.sourceHandle}`;
    return { ...s, after: s.after.filter((a) => a !== entry) };
  });
  return { ...draft, stages: normalizeDraft(stages) };
}

/** Remove a stage, every `after` entry naming it and every repeat rule going
 *  back to it. */
export function removeStage<D extends Draft>(draft: D, key: string): D {
  const gone = draft.stages.find((s) => s.key === key);
  if (!gone) return draft;
  const left = draft.stages.filter((s) => s.key !== key);
  // Another stage with the same id still answers to its references.
  if (left.some((s) => s.id === gone.id)) return { ...draft, stages: normalizeDraft(left) };
  const stages = left.map((s) => {
    const after = s.after.filter((a) => refOf(a) !== gone.id);
    const repeat = s.repeat?.backTo === gone.id ? null : s.repeat;
    return after.length === s.after.length && repeat === s.repeat ? s : { ...s, after, repeat };
  });
  return { ...draft, stages: normalizeDraft(stages) };
}

/** A new unconnected stage of `kind` at the end, with an id no stage has. */
export function addStage<D extends Draft>(
  draft: D,
  kind: FlowStageKind,
): { draft: D; key: string } {
  const stage = newStageDraft(nextStageId(draft.stages));
  stage.kind = kind;
  return { draft: { ...draft, stages: [...draft.stages, stage] }, key: stage.key };
}

/** Let the target wait for all of its entries (`after_all`) or any. */
export function setJoin<D extends Draft>(draft: D, targetKey: string, all: boolean): D {
  return {
    ...draft,
    stages: normalizeDraft(
      draft.stages.map((s) => (s.key === targetKey ? { ...s, joinAll: all } : s)),
    ),
  };
}

const escapeRegExp = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** `stage` with every reference to stage `old` by text made one to `id`: a
 *  `{{stages.<old>.…}}` placeholder in its texts, `$.stages.<old>.…` in its
 *  condition and a for-each's `stages.<old>.result.<field>` items. */
function renameRefs(stage: StageDraft, old: string, id: string): StageDraft {
  const placeholder = new RegExp(`\\{\\{(\\s*)stages\\.${escapeRegExp(old)}\\.`, "g");
  // A function, so a `$` in the new id is taken as typed.
  const inText = (text: string) =>
    text.replace(placeholder, (_, space: string) => `{{${space}stages.${id}.`);
  const items = `stages.${old}.result.`;
  const fe = stage.forEach;
  return {
    ...stage,
    condition: stage.condition.split(`$.stages.${old}.`).join(`$.stages.${id}.`),
    agent: { ...stage.agent, instruction: inText(stage.agent.instruction) },
    forEach: {
      ...fe,
      instruction: inText(fe.instruction),
      items:
        !fe.itemsFromStart && fe.items.startsWith(items)
          ? `stages.${id}.result.${fe.items.slice(items.length)}`
          : fe.items,
    },
    approval: {
      ...stage.approval,
      title: inText(stage.approval.title),
      detail: inText(stage.approval.detail),
    },
  };
}

/** Give a stage a new id, and every `after` entry, repeat rule, placeholder,
 *  condition and for-each items naming it the same. Refused when another stage has that id: their references could
 *  no longer be told apart. */
export function renameStage<D extends Draft>(
  draft: D,
  key: string,
  id: string,
): { draft: D } | { refusal: RenameRefusal } {
  const stage = draft.stages.find((s) => s.key === key);
  if (!stage) return { draft };
  if (draft.stages.some((s) => s.key !== key && s.id === id)) return { refusal: "id_taken" };
  const old = stage.id;
  // References to an id another stage shares stay with that stage.
  const shared = draft.stages.some((s) => s.key !== key && s.id === old);
  const stages = draft.stages.map((s) => {
    const own = s.key === key ? { ...s, id } : s;
    if (shared) return own;
    return {
      ...renameRefs(own, old, id),
      after: own.after.map((a) => (refOf(a) === old ? `${id}.${outcomeOf(a)}` : a)),
      repeat: own.repeat?.backTo === old ? { ...own.repeat, backTo: id } : own.repeat,
    };
  });
  return { draft: { ...draft, stages: normalizeDraft(stages) } };
}

/** Top-to-bottom positions (top-left corners) for every stage, by id. */
export function autoLayout(draft: Draft): Layout {
  const g = new dagre.graphlib.Graph();
  g.setGraph({ rankdir: "TB", nodesep: 48, ranksep: 72, marginx: 24, marginy: 24 });
  g.setDefaultEdgeLabel(() => ({}));
  for (const s of draft.stages) g.setNode(s.key, { width: NODE_WIDTH, height: NODE_HEIGHT });
  // Repeat rules point back up: they would only bend the ranks.
  for (const e of graphEdges(draft.stages)) {
    if (e.kind === "after") g.setEdge(e.source, e.target);
  }
  dagre.layout(g);
  const layout: Layout = {};
  for (const s of draft.stages) {
    const n = g.node(s.key);
    layout[s.id] ??= { x: n.x - NODE_WIDTH / 2, y: n.y - NODE_HEIGHT / 2 };
  }
  return layout;
}

/** Why a connection or rename was refused, in the person's words. */
export function refusalMessage(code: ConnectRefusal | RenameRefusal, t: Tr): string {
  switch (code) {
    case "unknown":
      return t("That stage no longer exists.", "Diese Stufe gibt es nicht mehr.");
    case "self":
      return t("A stage cannot wait for itself.", "Eine Stufe kann nicht auf sich selbst warten.");
    case "outcome":
      return t(
        "This stage cannot end that way; connect one of its own outcomes.",
        "Diese Stufe kann so nicht enden; verbinde eines ihrer eigenen Ergebnisse.",
      );
    case "source_id":
      return t(
        "Give this stage a unique id (letters, digits, '_' and '-') before connecting it.",
        "Gib dieser Stufe eine eindeutige ID (Buchstaben, Ziffern, '_' und '-'), bevor du sie verbindest.",
      );
    case "exists":
      return t(
        "These stages are already connected that way.",
        "Diese Stufen sind schon so verbunden.",
      );
    case "cycle":
      return t(
        "That would make a loop: the stage already runs before this one. Use a repeat rule to go back.",
        "Das ergäbe eine Schleife: Die Stufe läuft schon vor dieser. Nutze eine Wiederholung, um zurückzugehen.",
      );
    case "id_taken":
      return t("Another stage already has this id.", "Eine andere Stufe hat diese ID schon.");
  }
}

/** Undo/redo over draft snapshots: `present` is the draft shown. */
export interface History<T> {
  past: T[];
  present: T;
  future: T[];
}

export const HISTORY_LIMIT = 100;

export function createHistory<T>(present: T): History<T> {
  return { past: [], present, future: [] };
}

/** Make `next` the present; the oldest step goes past the limit. A new edit
 *  ends what could be redone. */
export function pushHistory<T>(h: History<T>, next: T): History<T> {
  if (next === h.present) return h;
  return { past: [...h.past, h.present].slice(-HISTORY_LIMIT), present: next, future: [] };
}

export function undoHistory<T>(h: History<T>): History<T> {
  if (h.past.length === 0) return h;
  return {
    past: h.past.slice(0, -1),
    present: h.past[h.past.length - 1],
    future: [h.present, ...h.future],
  };
}

export function redoHistory<T>(h: History<T>): History<T> {
  if (h.future.length === 0) return h;
  return { past: [...h.past, h.present], present: h.future[0], future: h.future.slice(1) };
}
