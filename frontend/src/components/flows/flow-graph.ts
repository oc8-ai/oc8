// The flow draft as a graph the canvas edits: stages are nodes, `after`
// entries and repeat rules are edges. Pure functions over the draft model in
// flow-draft.ts, so `flowProblemList` and `buildFlowSpec` stay the single source
// of truth; nothing here knows about React Flow.

import dagre from "@dagrejs/dagre";

import {
  DEFAULT_REPEAT_MAX,
  STAGE_ID,
  STAGE_OUTCOMES,
  nextStageId,
  newStageDraft,
  repeatBackToOptions,
  repeatWhenOptions,
  roundSet,
  stageEdges,
  topoSort,
  type StageDraft,
} from "@/components/flows/flow-draft";
import type { FlowStageDTO, FlowStageKind } from "@/lib/hooks";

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
   *  sends the run back to the target. `repeat_invalid`: such a rule on an
   *  outcome the source's kind lacks (its kind changed): a problem edge. */
  kind: "after" | "repeat" | "repeat_invalid";
}

/** Why a connection or rename is refused, or what a disconnect also did;
 *  `refusalMessage` words it. */
export type ConnectRefusal =
  | "unknown"
  | "self"
  | "outcome"
  | "source_id"
  | "exists"
  | "cycle"
  | "repeat_overlap"
  | "repeat_skipped";
export type RenameRefusal = "id_taken";
/** A repeat rule went with the edge or stage: its stage no longer waits for
 *  its `back_to`, or that stage is gone (the server refuses such a rule). */
export type DisconnectNotice = "repeat_removed";

export const NODE_WIDTH = 240;
export const NODE_HEIGHT = 96;

/** The zoom below which a stage's text is too small to read: a new stage,
 *  a stage a problem points at and a flow opened that fits all show at
 *  this zoom or closer. */
export const MIN_READABLE_ZOOM = 0.9;

export interface Viewport {
  x: number;
  y: number;
  zoom: number;
}

/** The view that shows `box` (a stage, in flow coordinates) readably in a
 *  pane of `size`: centred on it, at `MIN_READABLE_ZOOM` or closer. `inset`
 *  is what covers the pane from the right and the bottom (an open drawer or
 *  sheet): the stage is centred in what stays uncovered. Null when the
 *  current view does all that already, so nothing jumps. */
export function revealViewport(
  view: Viewport,
  pane: { width: number; height: number },
  box: { x: number; y: number; width: number; height: number },
  inset: { right: number; bottom: number } = { right: 0, bottom: 0 },
): Viewport | null {
  const size = {
    width: Math.max(0, pane.width - inset.right),
    height: Math.max(0, pane.height - inset.bottom),
  };
  const left = view.x + box.x * view.zoom;
  const top = view.y + box.y * view.zoom;
  const inView =
    left >= 0 &&
    top >= 0 &&
    left + box.width * view.zoom <= size.width &&
    top + box.height * view.zoom <= size.height;
  if (view.zoom >= MIN_READABLE_ZOOM && inView) return null;
  const zoom = Math.max(view.zoom, MIN_READABLE_ZOOM);
  return {
    x: size.width / 2 - (box.x + box.width / 2) * zoom,
    y: size.height / 2 - (box.y + box.height / 2) * zoom,
    zoom,
  };
}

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
        kind: repeatWhenOptions(s.kind).includes(s.repeat.when)
          ? ("repeat" as const)
          : ("repeat_invalid" as const),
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
  let auto: Record<string, Point> | null = null;
  const placed = new Set<string>();
  const nodes = draft.stages.map((stage, index) => {
    // A saved position is the first stage's with that id; a twin gets its own.
    let position = placed.has(stage.id) ? undefined : layout?.[stage.id];
    placed.add(stage.id);
    if (!position) {
      auto ??= autoPositions(draft);
      position = auto[stage.key];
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
  const result = tryConnect(draft.stages, sourceKey, outcome, targetKey);
  return "refusal" in result ? result : { draft: { ...draft, stages: result.stages } };
}

/** The stages two or more valid repeat rules would run again: the server
 *  refuses repeats that share a stage (`_check_repeats`). */
function sharedRoundMembers(stages: StageDraft[]): Set<string> {
  const seen = new Set<string>();
  const shared = new Set<string>();
  stages.forEach((s, i) => {
    if (!s.repeat || !repeatBackToOptions(stages, i).includes(s.repeat.backTo)) return;
    for (const member of roundSet(stages, i)) {
      if (seen.has(member)) shared.add(member);
      seen.add(member);
    }
  });
  return shared;
}

function tryConnect(
  stages: StageDraft[],
  sourceKey: string,
  outcome: string,
  targetKey: string,
): { stages: StageDraft[] } | { refusal: ConnectRefusal } {
  const refusal = connectRefusal(stages, sourceKey, outcome, targetKey);
  if (refusal) return { refusal };
  const source = stages.find((s) => s.key === sourceKey)!;
  const entry = `${source.id}.${outcome}`;
  const next = normalizeDraft(
    stages.map((s) => (s.key === targetKey ? { ...s, after: [...s.after, entry] } : s)),
  );
  // Only an overlap this edge makes: one already there is for flowProblemList to show.
  const before = sharedRoundMembers(stages);
  if ([...sharedRoundMembers(next)].some((id) => !before.has(id))) {
    return { refusal: "repeat_overlap" };
  }
  return { stages: next };
}

/** Whether `connect` would take this connection (React Flow's check while
 *  dragging). */
export function isValidConnection(
  draft: Draft,
  connection: { source: string | null; sourceHandle?: string | null; target: string | null },
): boolean {
  const { source, sourceHandle, target } = connection;
  if (!source || !sourceHandle || !target) return false;
  return !("refusal" in tryConnect(draft.stages, source, sourceHandle, target));
}

/** What dropping the source's outcome on the target does: an `after` edge
 *  (`connect`), or, when the target already runs before the source, the
 *  source's repeat rule going back to it on that outcome (a stage has one
 *  rule: an existing one is replaced, keeping its max). */
export function link<D extends Draft>(
  draft: D,
  sourceKey: string,
  outcome: string,
  targetKey: string,
): { draft: D; repeat: boolean } | { refusal: ConnectRefusal } {
  const stages = draft.stages;
  const s = stages.findIndex((x) => x.key === sourceKey);
  const target = stages.find((x) => x.key === targetKey);
  const goesBack =
    s >= 0 &&
    target !== undefined &&
    target.key !== sourceKey &&
    STAGE_OUTCOMES[stages[s].kind].includes(outcome) &&
    stages.filter((x) => x.id === target.id).length === 1 &&
    repeatBackToOptions(stages, s).includes(target.id);
  if (!goesBack) {
    const result = connect(draft, sourceKey, outcome, targetKey);
    return "refusal" in result ? result : { draft: result.draft, repeat: false };
  }
  const source = stages[s];
  if (!repeatWhenOptions(source.kind).includes(outcome)) return { refusal: "repeat_skipped" };
  const old = source.repeat;
  if (old && old.backTo === target.id && old.when === outcome) return { refusal: "exists" };
  const repeat = {
    ...old,
    backTo: target.id,
    when: outcome,
    max: old?.max ?? DEFAULT_REPEAT_MAX,
  };
  const next = stages.map((x) => (x.key === sourceKey ? { ...x, repeat } : x));
  const before = sharedRoundMembers(stages);
  if ([...sharedRoundMembers(next)].some((id) => !before.has(id))) {
    return { refusal: "repeat_overlap" };
  }
  return { draft: { ...draft, stages: next }, repeat: true };
}

/** Whether `link` would take this connection (the editor's check while
 *  dragging: an edge forward, or a repeat back). */
export function isValidLink(
  draft: Draft,
  connection: { source: string | null; sourceHandle?: string | null; target: string | null },
): boolean {
  const { source, sourceHandle, target } = connection;
  if (!source || !sourceHandle || !target) return false;
  return !("refusal" in link(draft, source, sourceHandle, target));
}

const SPOT_GAP_Y = 72;
const SPOT_MARGIN = 24;

/** Where a new node goes: centred under `anchor` (default: the lowest of the
 *  nodes at `taken`, their top-left corners), one row down at the auto-layout
 *  spacing, and further down while a node covers that spot. Edges run top to
 *  bottom, so a stage that follows the anchor lands where its edge is short. */
export function freeSpot(taken: Point[], anchor?: Point): Point {
  const from = anchor ?? taken.reduce<Point | null>((a, p) => (!a || p.y > a.y ? p : a), null);
  if (!from) return { x: SPOT_MARGIN, y: SPOT_MARGIN };
  const clear = (x: number, y: number) =>
    taken.every(
      (p) =>
        x >= p.x + NODE_WIDTH + SPOT_MARGIN ||
        p.x >= x + NODE_WIDTH + SPOT_MARGIN ||
        y >= p.y + NODE_HEIGHT + SPOT_MARGIN ||
        p.y >= y + NODE_HEIGHT + SPOT_MARGIN,
    );
  let y = from.y + NODE_HEIGHT + SPOT_GAP_Y;
  while (!clear(from.x, y)) y += NODE_HEIGHT + SPOT_GAP_Y;
  return { x: from.x, y };
}

/** The keys of the stages whose repeat rule goes back to a stage they wait
 *  for, as the server requires. */
function soundRepeats(stages: StageDraft[]): Set<string> {
  return new Set(
    stages
      .filter((s, i) => s.repeat && repeatBackToOptions(stages, i).includes(s.repeat.backTo))
      .map((s) => s.key),
  );
}

/** Remove one edge by its id: an `after` entry, or a stage's repeat rule.
 *  A repeat rule whose stage no longer waits for its `back_to` goes too,
 *  with the notice `repeat_removed`. */
export function disconnect<D extends Draft>(
  draft: D,
  edgeId: string,
): { draft: D; notice?: DisconnectNotice } {
  const edge = graphEdges(draft.stages).find((e) => e.id === edgeId);
  if (!edge) return { draft };
  const stages = draft.stages.map((s) => {
    if (edge.kind !== "after") return s.key === edge.source ? { ...s, repeat: null } : s;
    if (s.key !== edge.target) return s;
    const source = draft.stages.find((o) => o.key === edge.source)!;
    const entry = `${source.id}.${edge.sourceHandle}`;
    return { ...s, after: s.after.filter((a) => a !== entry) };
  });
  return dropCutRepeats(draft, normalizeDraft(stages), false);
}

/** `draft` with `next` as its stages, less every repeat rule that was sound
 *  in `draft` and no longer is in `next` (its stage stopped waiting for its
 *  `back_to`), with the notice `repeat_removed` when one went or `dropped`
 *  says the edit already removed one. A rule the edit removed itself (a
 *  disconnected repeat edge, a removed stage's own) is not counted. */
function dropCutRepeats<D extends Draft>(
  draft: D,
  next: StageDraft[],
  dropped: boolean,
): { draft: D; notice?: DisconnectNotice } {
  const sound = soundRepeats(next);
  const kept = new Set(next.filter((s) => s.repeat).map((s) => s.key));
  const cut = [...soundRepeats(draft.stages)].filter((key) => kept.has(key) && !sound.has(key));
  const stages =
    cut.length === 0 ? next : next.map((s) => (cut.includes(s.key) ? { ...s, repeat: null } : s));
  const result = { draft: { ...draft, stages } };
  return cut.length > 0 || dropped ? { ...result, notice: "repeat_removed" } : result;
}

/** Remove a stage, every `after` entry naming it and every repeat rule going
 *  back to it or through it (a rule whose stage no longer waits for its
 *  `back_to`); `repeat_removed` says a rule went. */
export function removeStage<D extends Draft>(
  draft: D,
  key: string,
): { draft: D; notice?: DisconnectNotice } {
  const gone = draft.stages.find((s) => s.key === key);
  if (!gone) return { draft };
  const left = draft.stages.filter((s) => s.key !== key);
  // Another stage with the same id still answers to its references.
  if (left.some((s) => s.id === gone.id)) {
    return dropCutRepeats(draft, normalizeDraft(left), false);
  }
  let dropped = false;
  const stages = left.map((s) => {
    const after = s.after.filter((a) => refOf(a) !== gone.id);
    const repeat = s.repeat?.backTo === gone.id ? null : s.repeat;
    if (repeat !== s.repeat) dropped = true;
    return after.length === s.after.length && repeat === s.repeat ? s : { ...s, after, repeat };
  });
  return dropCutRepeats(draft, normalizeDraft(stages), dropped);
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
 *  condition and its handoff's payload map sources (paths, never templates),
 *  and a for-each's `stages.<old>.result.<field>` items. */
function renameRefs(stage: StageDraft, old: string, id: string): StageDraft {
  const placeholder = new RegExp(`\\{\\{(\\s*)stages\\.${escapeRegExp(old)}\\.`, "g");
  // A function, so a `$` in the new id is taken as typed.
  const inText = (text: string) =>
    text.replace(placeholder, (_, space: string) => `{{${space}stages.${id}.`);
  const items = `stages.${old}.result.`;
  const fe = stage.forEach;
  const path = `$.stages.${old}.`;
  const payloadMap = Object.fromEntries(
    Object.entries(stage.handoff.payloadMap).map(([field, source]) => [
      field,
      source.startsWith(path) ? `$.stages.${id}.${source.slice(path.length)}` : source,
    ]),
  );
  return {
    ...stage,
    condition: stage.condition.split(`$.stages.${old}.`).join(`$.stages.${id}.`),
    handoff: { ...stage.handoff, payloadMap },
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

/** A run's own stages as a draft to draw (`draftToGraph`): each stage's id,
 *  title, kind, what it waits for (all of `afterAll`, else any of `after`), its
 *  repeat rule and its agent, sorted like a loaded spec. A run keeps the
 *  stages of the version it ran, which need not be the flow's current ones. */
export function runToDraft(stages: FlowStageDTO[]): StageDraft[] {
  return topoSort(
    stages.map((s) => {
      const draft = newStageDraft(s.id);
      // Ids are unique in a run: a key by id keeps the nodes put while the
      // run is polled.
      draft.key = `run-stage:${s.id}`;
      draft.kind = s.kind;
      draft.title = s.title ?? "";
      const all = s.afterAll ?? [];
      draft.joinAll = all.length > 0;
      draft.after = draft.joinAll
        ? [...all]
        : typeof s.after === "string"
          ? [s.after]
          : [...(s.after ?? [])];
      draft.repeat = s.repeat
        ? { backTo: s.repeat.backTo, when: s.repeat.when, max: s.repeat.max }
        : null;
      if (s.gate) draft.handoff.gate = s.gate;
      if (s.agentId && s.kind === "for_each") draft.forEach.agentId = s.agentId;
      else if (s.agentId) draft.agent.agentId = s.agentId;
      return draft;
    }),
  );
}

/** Top-to-bottom positions (top-left corners) for every stage, by id; a
 *  stage sharing an id with an earlier one is left out (`draftToGraph`
 *  still places it apart, by key). */
export function autoLayout(draft: Draft): Layout {
  const byKey = autoPositions(draft);
  const layout: Layout = {};
  for (const s of draft.stages) layout[s.id] ??= byKey[s.key];
  return layout;
}

/** Top-to-bottom positions (top-left corners) for every stage, by key. */
function autoPositions(draft: Draft): Record<string, Point> {
  const g = new dagre.graphlib.Graph();
  g.setGraph({ rankdir: "TB", nodesep: 48, ranksep: 72, marginx: 24, marginy: 24 });
  g.setDefaultEdgeLabel(() => ({}));
  for (const s of draft.stages) g.setNode(s.key, { width: NODE_WIDTH, height: NODE_HEIGHT });
  // Repeat rules point back up: they would only bend the ranks.
  for (const e of graphEdges(draft.stages)) {
    if (e.kind === "after") g.setEdge(e.source, e.target);
  }
  dagre.layout(g);
  const positions: Record<string, Point> = {};
  for (const s of draft.stages) {
    const n = g.node(s.key);
    positions[s.key] = { x: n.x - NODE_WIDTH / 2, y: n.y - NODE_HEIGHT / 2 };
  }
  return positions;
}

/** Why a connection or rename was refused, in the person's words. */
export function refusalMessage(
  code: ConnectRefusal | RenameRefusal | DisconnectNotice,
  t: Tr,
): string {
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
    case "repeat_overlap":
      return t(
        "Then two repeats would run the same stage again; repeats must not share stages.",
        "Dann würden zwei Wiederholungen dieselbe Stufe erneut ausführen; Wiederholungen dürfen keine Stufen teilen.",
      );
    case "repeat_skipped":
      return t(
        "A repeat goes back on an outcome the stage ends with, never on skipped.",
        "Eine Wiederholung geht bei einem Ergebnis der Stufe zurück, nie bei skipped.",
      );
    case "repeat_removed":
      return t(
        "The repeat rule went too: its stage no longer waits for the stage it went back to.",
        "Die Wiederholung wurde mit entfernt: Ihre Stufe wartet nicht mehr auf die Stufe, zu der sie zurückging.",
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

const HISTORY_LIMIT = 100;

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
