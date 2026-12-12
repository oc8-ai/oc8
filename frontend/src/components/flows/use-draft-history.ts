// The canvas editor's draft with undo/redo: the pure history in
// flow-graph.ts held in React state.

import { useCallback, useRef, useState } from "react";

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
  /** The `merge` of the last change, while the next one may join its step. */
  const merging = useRef<string | null>(null);
  /** A new draft, or a change to the current one; undoable. Every change,
   *  the inspector's too, goes through `normalizeDraft`. Changes with the
   *  same `merge` in a row (typing into one field) are one undo step, until
   *  `seal`. */
  const change = useCallback((next: T | ((current: T) => T), merge?: string) => {
    const joins = merge !== undefined && merging.current === merge;
    merging.current = merge ?? null;
    setHistory((h) => {
      const draft = normalized(
        typeof next === "function" ? (next as (c: T) => T)(h.present) : next,
      );
      if (draft === h.present) return h;
      return joins && h.past.length > 0
        ? { ...h, present: draft, future: [] }
        : pushHistory(h, draft);
    });
  }, []);
  /** End the step typing builds: the next change is a step of its own. */
  const seal = useCallback(() => {
    merging.current = null;
  }, []);
  const undo = useCallback(() => {
    merging.current = null;
    setHistory(undoHistory);
  }, []);
  const redo = useCallback(() => {
    merging.current = null;
    setHistory(redoHistory);
  }, []);
  /** Start over from `draft` with nothing to undo (a loaded or restored one). */
  const reset = useCallback((draft: T) => {
    merging.current = null;
    setHistory(createHistory(normalized(draft)));
  }, []);
  return {
    draft: history.present,
    change,
    seal,
    undo,
    redo,
    reset,
    canUndo: history.past.length > 0,
    canRedo: history.future.length > 0,
  };
}
