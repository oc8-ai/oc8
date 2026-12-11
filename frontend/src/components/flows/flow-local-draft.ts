// Unpublished canvas edits kept in this browser (localStorage), one per flow
// and one for a new flow, so a closed tab or a publish that lost a race
// loses nothing. Cleared on publish and on discard.

import { newStageDraft } from "@/components/flows/flow-draft";
import type { Layout } from "@/components/flows/flow-graph";
import type { EditorDraft } from "@/components/flows/use-flow-editor";
import { FLOW_DRAFT_PREFIX, flowDraftsHeld } from "@/lib/flow-draft-storage";

/** What is kept: the draft, where its stages sit, and the version it was
 *  made on (null for a new flow), so a restore can say the flow moved on. */
export interface StoredFlowDraft {
  draft: Omit<EditorDraft, "layout">;
  layout: Layout;
  baseSemver: string | null;
}

/** Per tenant and person (on a shared browser the next one must not get the
 *  last one's edits; a sign-out also clears them all) and per flow, or `new`
 *  for a flow not yet published. Null while either is unknown: then nothing
 *  is kept. */
export function flowDraftKey(
  tenantId: string | null | undefined,
  userId: string | null | undefined,
  flowId: string | null,
): string | null {
  if (!tenantId || !userId) return null;
  return `${FLOW_DRAFT_PREFIX}${tenantId}-${userId}-${flowId ?? "new"}`;
}

/** The draft kept under `key`, as the editor opens it: every stage with a
 *  fresh key, since keys are only unique within one page load. */
export function readFlowDraft(
  key: string,
): { draft: EditorDraft; baseSemver: string | null } | null {
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return null;
    const stored = JSON.parse(raw) as Partial<StoredFlowDraft>;
    if (!stored.draft || !Array.isArray(stored.draft.stages)) return null;
    return {
      draft: {
        ...stored.draft,
        stages: stored.draft.stages.map((s) => ({ ...s, key: newStageDraft(s.id).key })),
        layout: stored.layout ?? {},
      },
      baseSemver: stored.baseSemver ?? null,
    };
  } catch {
    return null; // blocked storage or a damaged entry: nothing to restore
  }
}

/** Keep `draft` under `key`; nothing once signed out (see `flowDraftsHeld`). */
export function writeFlowDraft(key: string, draft: EditorDraft, baseSemver: string | null): void {
  if (flowDraftsHeld()) return;
  const { layout, ...rest } = draft;
  const stored: StoredFlowDraft = { draft: rest, layout, baseSemver };
  try {
    window.localStorage.setItem(key, JSON.stringify(stored));
  } catch {
    /* full or blocked: the draft still lives in the page */
  }
}

export function clearFlowDraft(key: string): void {
  try {
    window.localStorage.removeItem(key);
  } catch {
    /* blocked storage keeps nothing to clear */
  }
}

/** Whether two drafts are the same edit: stage keys aside, which differ
 *  between page loads, and the positions of the `published` stages, which
 *  are saved to the flow as they move (no publish needed). */
export function sameDraft(
  a: EditorDraft,
  b: EditorDraft,
  published: readonly string[] = [],
): boolean {
  const saved = new Set(published);
  const plain = (d: EditorDraft) =>
    JSON.stringify({
      ...d,
      stages: d.stages.map((s) => ({ ...s, key: "" })),
      layout: Object.fromEntries(Object.entries(d.layout).filter(([id]) => !saved.has(id))),
    });
  return plain(a) === plain(b);
}
