// The canvas editor's draft with undo/redo: the pure history in
// flow-graph.ts held in React state.

import { useCallback, useState } from "react";

import type { StageDraft } from "@/components/flows/flow-draft";
import {
  createHistory,
  normalizeDraft,
  pushHistory,
  redoHistory,
  undoHistory,
} from "@/components/flows/flow-graph";

/** The draft with its stages through `normalizeDraft`; unchanged if they
 *  already were. */
function normalized<T extends { stages: StageDraft[] }>(draft: T): T {
  const stages = normalizeDraft(draft.stages);
  return stages === draft.stages ? draft : { ...draft, stages };
}

export function useDraftHistory<T extends { stages: StageDraft[] }>(initial: T) {
  const [history, setHistory] = useState(() => createHistory(normalized(initial)));
  /** A new draft, or a change to the current one; undoable. Every change,
   *  the inspector's too, goes through `normalizeDraft`. */
  const change = useCallback(
    (next: T | ((current: T) => T)) =>
      setHistory((h) =>
        pushHistory(
          h,
          normalized(typeof next === "function" ? (next as (c: T) => T)(h.present) : next),
        ),
      ),
    [],
  );
  const undo = useCallback(() => setHistory(undoHistory), []);
  const redo = useCallback(() => setHistory(redoHistory), []);
  /** Start over from `draft` with nothing to undo (a loaded or restored one). */
  const reset = useCallback((draft: T) => setHistory(createHistory(normalized(draft))), []);
  return {
    draft: history.present,
    change,
    undo,
    redo,
    reset,
    canUndo: history.past.length > 0,
    canRedo: history.future.length > 0,
  };
}
