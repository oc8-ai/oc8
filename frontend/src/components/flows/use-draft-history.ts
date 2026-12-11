// The canvas editor's draft with undo/redo: the pure history in
// flow-graph.ts held in React state.

import { useCallback, useState } from "react";

import {
  createHistory,
  pushHistory,
  redoHistory,
  undoHistory,
} from "@/components/flows/flow-graph";

export function useDraftHistory<T>(initial: T) {
  const [history, setHistory] = useState(() => createHistory(initial));
  /** A new draft, or a change to the current one; undoable. */
  const change = useCallback(
    (next: T | ((current: T) => T)) =>
      setHistory((h) =>
        pushHistory(h, typeof next === "function" ? (next as (c: T) => T)(h.present) : next),
      ),
    [],
  );
  const undo = useCallback(() => setHistory(undoHistory), []);
  const redo = useCallback(() => setHistory(redoHistory), []);
  /** Start over from `draft` with nothing to undo (a loaded or restored one). */
  const reset = useCallback((draft: T) => setHistory(createHistory(draft)), []);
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
