// The canvas editor's state: the draft with its positions under one undo
// history, the selection, and the handlers the canvas, palette and toolbar
// call. Every edit goes through the pure helpers in flow-graph.ts; what they
// refuse or remove besides is said in a toast.

import { useCallback, useMemo, useState } from "react";
import { toast } from "sonner";

import {
  flowProblemList,
  slugifyStageId,
  specToDraft,
  type Extra,
  type FlowProblem,
  type ProblemContext,
  type StageDraft,
} from "@/components/flows/flow-draft";
import {
  addStage,
  autoLayout,
  disconnect,
  draftToGraph,
  freeSpot,
  isValidLink,
  link,
  refusalMessage,
  removeStage,
  renameStage,
  setJoin,
  type RenameRefusal,
  type Layout,
  type Point,
} from "@/components/flows/flow-graph";
import type { CanvasSelection } from "@/components/flows/flow-editor-canvas";
import { useDraftHistory } from "@/components/flows/use-draft-history";
import type { FlowStageKind } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** What the editor edits: the flow as `flowProblemList` and `buildFlowSpec`
 *  read it, plus where each stage sits (by stage id). The positions are part
 *  of the draft so that undo puts a moved stage back too. */
export interface EditorDraft {
  id: string;
  name: string;
  fromDepartmentId: string;
  event: string;
  stages: StageDraft[];
  extra: Extra;
  triggerExtra: Extra;
  layout: Layout;
}

export const DEFAULT_EVENT = "work.requested";

export function emptyEditorDraft(): EditorDraft {
  return {
    id: "",
    name: "",
    fromDepartmentId: "",
    event: DEFAULT_EVENT,
    stages: [],
    extra: {},
    triggerExtra: {},
    layout: {},
  };
}

/** Every stage's position: the saved one where there is one, else where
 *  auto-layout puts it, so adding a stage moves none of the others. */
export function placeAll(draft: { stages: StageDraft[] }, layout: Layout | null): Layout {
  const placed: Layout = {};
  for (const n of draftToGraph(draft, layout).nodes) placed[n.stageId] ??= n.position;
  return placed;
}

/** A published flow's current spec as the editor opens it. */
export function editorDraftFromSpec(
  spec: Record<string, unknown>,
  layout: Layout | null,
): EditorDraft {
  const d = specToDraft(spec);
  return {
    id: d.id,
    // A flow's name is its id (`flow.name`).
    name: d.id,
    fromDepartmentId: d.trigger.fromDepartmentId,
    event: d.trigger.event,
    stages: d.stages,
    extra: d.extra,
    triggerExtra: d.triggerExtra,
    layout: placeAll(d, layout),
  };
}

const samePoint = (a: Point | undefined, b: Point) => !!a && a.x === b.x && a.y === b.y;

function sameLayout(a: Layout, b: Layout): boolean {
  const ids = Object.keys(b);
  return ids.length === Object.keys(a).length && ids.every((id) => samePoint(a[id], b[id]));
}

/** The draft with the position of stage `old` moved to its new id `id`; a
 *  stage still sharing the old id keeps its place too. */
function withPositionMoved(draft: EditorDraft, old: string, id: string): EditorDraft {
  if (old === id || !draft.layout[old]) return draft;
  const layout = { ...draft.layout, [id]: draft.layout[old] };
  if (!draft.stages.some((s) => s.id === old)) delete layout[old];
  return { ...draft, layout };
}

/** A new stage's id (`nextStageId`), which no title chose yet. */
const DEFAULT_ID = /^stage-\d+$/;

/** A default id for one of `stages` (`stage-N`, counted as `nextStageId`
 *  counted it when the stage was added) none of `taken` uses. */
function defaultStageId(stages: readonly StageDraft[], taken: readonly string[]): string {
  const used = new Set(taken);
  let n = stages.length;
  while (used.has(`stage-${n}`)) n++;
  return `stage-${n}`;
}

/** Whether the stage's id still comes from its title: the default id, or the
 *  slug of its title. An id typed in by hand is neither, and stays: read from
 *  the draft itself, so it holds after a reload or a restored draft. */
function followsTitle(stage: StageDraft, others: readonly string[]): boolean {
  if (DEFAULT_ID.test(stage.id)) return true;
  return stage.title.trim() !== "" && stage.id === slugifyStageId(stage.title, others);
}

export function useFlowEditor(initial: EditorDraft, known: ProblemContext = {}) {
  const t = useT();
  const history = useDraftHistory(initial);
  const { draft, change, seal } = history;
  const [picked, setPicked] = useState<CanvasSelection>(null);

  // A selection undo took away selects nothing.
  const selection: CanvasSelection =
    picked && "stage" in picked && !draft.stages.some((s) => s.key === picked.stage)
      ? null
      : picked;
  const selectedStage =
    selection && "stage" in selection
      ? (draft.stages.find((s) => s.key === selection.stage) ?? null)
      : null;

  const { handoffTypes } = known;
  const problems: FlowProblem[] = useMemo(
    () => flowProblemList(draft, t, { handoffTypes }),
    [draft, t, handoffTypes],
  );
  /** Problems by stage id, for the badges. */
  const stageProblems = useMemo(() => {
    const idOf = new Map(draft.stages.map((s) => [s.key, s.id]));
    const byId: Record<string, string[]> = {};
    for (const p of problems) {
      const id = p.stageKey === null ? undefined : idOf.get(p.stageKey);
      if (id !== undefined) (byId[id] ??= []).push(p.message);
    }
    return byId;
  }, [problems, draft.stages]);

  /** Add a stage of `kind` at `at`, or below the selected (else the lowest) stage; select it.
   *  Returns the new stage's key. */
  const addStageAt = useCallback(
    (kind: FlowStageKind, at?: Point): string => {
      const added = addStage(draft, kind);
      const stage = added.draft.stages.find((s) => s.key === added.key)!;
      const anchor = selectedStage ? draft.layout[selectedStage.id] : undefined;
      const position = at ?? freeSpot(Object.values(draft.layout), anchor);
      change({ ...added.draft, layout: { ...draft.layout, [stage.id]: position } });
      setPicked({ stage: added.key });
      return added.key;
    },
    [draft, change, selectedStage],
  );

  const connect = useCallback(
    (c: { source: string; sourceHandle: string | null; target: string }) => {
      const result = link(draft, c.source, c.sourceHandle ?? "", c.target);
      if ("refusal" in result) {
        toast.error(refusalMessage(result.refusal, t));
        return;
      }
      change(result.draft);
      if (result.repeat) {
        const source = result.draft.stages.find((s) => s.key === c.source)!;
        const { when, backTo } = source.repeat!;
        // A stage has one rule: say so when this one took another's place.
        const old = draft.stages.find((s) => s.key === c.source)!.repeat;
        toast.success(
          old
            ? t(
                `Repeat replaced: on ${when}, ${source.id} now goes back to ${backTo} (its rule back to ${old.backTo} is gone).`,
                `Wiederholung ersetzt: Bei ${when} geht ${source.id} jetzt zurück zu ${backTo} (ihre Regel zurück zu ${old.backTo} ist entfernt).`,
              )
            : t(
                `Repeat added: on ${when}, ${source.id} goes back to ${backTo}.`,
                `Wiederholung hinzugefügt: Bei ${when} geht ${source.id} zurück zu ${backTo}.`,
              ),
        );
      }
    },
    [draft, change, t],
  );

  const isValidConnection = useCallback(
    (c: { source: string | null; sourceHandle?: string | null; target: string | null }) =>
      isValidLink(draft, c),
    [draft],
  );

  /** Remove the selected stage or edge. */
  const removeSelection = useCallback(() => {
    if (!selection) return;
    const result =
      "stage" in selection
        ? removeStage(draft, selection.stage)
        : disconnect(draft, selection.edge);
    if (result.draft === draft) return;
    const ids = new Set(result.draft.stages.map((s) => s.id));
    const layout = Object.fromEntries(
      Object.entries(result.draft.layout).filter(([id]) => ids.has(id)),
    );
    change({ ...result.draft, layout });
    setPicked(null);
    if (result.notice) toast.warning(refusalMessage(result.notice, t));
  }, [selection, draft, change, t]);

  const setStageJoin = useCallback(
    (key: string, all: boolean) => change((d) => setJoin(d, key, all)),
    [change],
  );

  const moveStage = useCallback(
    (key: string, position: Point) =>
      change((d) => {
        const stage = d.stages.find((s) => s.key === key);
        if (!stage || samePoint(d.layout[stage.id], position)) return d;
        return { ...d, layout: { ...d.layout, [stage.id]: { x: position.x, y: position.y } } };
      }),
    [change],
  );

  /** Lay the stages out afresh; no undo step when that moves none. */
  const autoArrange = useCallback(
    () =>
      change((d) => {
        const layout = autoLayout(d);
        return sameLayout(d.layout, layout) ? d : { ...d, layout };
      }),
    [change],
  );

  /** The inspector's edit of one stage; `merge` joins it to the step the
   *  last edit of the same field made (typing). */
  const updateStage = useCallback(
    (key: string, next: StageDraft, merge?: string) =>
      change((d) => ({ ...d, stages: d.stages.map((s) => (s.key === key ? next : s)) }), merge),
    [change],
  );

  /** Give a stage a new id: its references follow (`renameStage`), and so
   *  does its position. Says why not when another stage has the id. */
  const rename = useCallback(
    (key: string, id: string): RenameRefusal | null => {
      const result = renameStage(draft, key, id);
      if ("refusal" in result) return result.refusal;
      const old = draft.stages.find((s) => s.key === key)?.id;
      change(old === undefined ? result.draft : withPositionMoved(result.draft, old, id));
      return null;
    },
    [draft, change],
  );

  /** A stage's new title. A stage not published yet whose id still follows
   *  its title (`followsTitle`) takes its id from the new one, references and
   *  position following, and a cleared title gives it a default id back;
   *  `keepId` (a published stage) keeps it. `taken` are
   *  ids a slug must not take besides the stages' own (the published ones). */
  const retitle = useCallback(
    (
      key: string,
      title: string,
      { keepId, taken = [] }: { keepId: boolean; taken?: readonly string[] },
      merge?: string,
    ) =>
      change((d) => {
        const stage = d.stages.find((s) => s.key === key);
        if (!stage || stage.title === title) return d;
        const titled = {
          ...d,
          stages: d.stages.map((s) => (s.key === key ? { ...s, title } : s)),
        };
        const others = [
          ...d.stages.filter((s) => s.key !== key).map((s) => s.id),
          ...taken.filter((id) => id !== stage.id),
        ];
        if (keepId || !followsTitle(stage, others)) return titled;
        // A cleared title leaves no slug: back to a default id, which the
        // next title follows again.
        const id = title.trim() ? slugifyStageId(title, others) : defaultStageId(d.stages, others);
        if (id === stage.id || (!title.trim() && DEFAULT_ID.test(stage.id))) return titled;
        const result = renameStage(titled, key, id);
        return "refusal" in result ? titled : withPositionMoved(result.draft, stage.id, id);
      }, merge),
    [change],
  );

  /** The flow's own fields: its id (and name), department and event. */
  const updateFlow = useCallback(
    (
      over: Partial<Pick<EditorDraft, "id" | "name" | "fromDepartmentId" | "event">>,
      merge?: string,
    ) =>
      change(
        (d) =>
          (Object.keys(over) as (keyof typeof over)[]).every((k) => d[k] === over[k])
            ? d
            : { ...d, ...over },
        merge,
      ),
    [change],
  );

  return {
    draft,
    change,
    seal,
    reset: history.reset,
    updateStage,
    rename,
    retitle,
    updateFlow,
    selection,
    selectedStage,
    select: setPicked,
    problems,
    stageProblems,
    addStage: addStageAt,
    connect,
    isValidConnection,
    removeSelection,
    setJoin: setStageJoin,
    moveStage,
    autoArrange,
    undo: history.undo,
    redo: history.redo,
    canUndo: history.canUndo,
    canRedo: history.canRedo,
  };
}
