// Unpublished canvas edits kept in this browser (localStorage), one per flow
// and one for a new flow, so a closed tab or a publish that lost a race
// loses nothing. Cleared on publish and on discard.

import { newStageDraft, STAGE_OUTCOMES } from "@/components/flows/flow-draft";
import type { Layout } from "@/components/flows/flow-graph";
import type { EditorDraft } from "@/components/flows/use-flow-editor";
import { FLOW_DRAFT_PREFIX, flowDraftsHeld } from "@/lib/flow-draft-storage";

/** The shape of what is kept: a draft kept in another shape (by an older
 *  or newer editor) is dropped rather than restored. Raise it whenever
 *  `StoredFlowDraft` or the draft in it changes shape. */
export const FLOW_DRAFT_SCHEMA = 1;

/** What is kept: the draft, where its stages sit, and the version it was
 *  made on (null for a new flow), so a restore can say the flow moved on. */
export interface StoredFlowDraft {
  schema: typeof FLOW_DRAFT_SCHEMA;
  draft: Omit<EditorDraft, "layout">;
  layout: Layout;
  baseSemver: string | null;
  /** The Copilot draft the edit started from (absent in drafts kept before
   *  it was recorded): a restored edit still publishes with it, so the
   *  triggers that draft waits with are created. */
  copilotDraftId?: string;
}

const FNV_OFFSET = 0xcbf29ce484222325n;
const FNV_PRIME = 0x100000001b3n;
const U64 = 0xffffffffffffffffn;

/** A short hash of `text` (64-bit FNV-1a, hex): synchronous, so a key can be
 *  built while rendering. Not for secrets; it only keeps a person's subject
 *  (an OIDC `sub` may be an email) out of the key names. */
export function shortHash(text: string): string {
  let h = FNV_OFFSET;
  for (const byte of new TextEncoder().encode(text)) {
    h = ((h ^ BigInt(byte)) * FNV_PRIME) & U64;
  }
  return h.toString(16).padStart(16, "0");
}

/** Per tenant and person (on a shared browser the next one must not get the
 *  last one's edits; a sign-out also clears them all) and per flow, or `new`
 *  for a flow not yet published. The person is a hash of their subject.
 *  Null while either is unknown: then nothing is kept. */
export function flowDraftKey(
  tenantId: string | null | undefined,
  userId: string | null | undefined,
  flowId: string | null,
): string | null {
  if (!tenantId || !userId) return null;
  return `${FLOW_DRAFT_PREFIX}${tenantId}-${shortHash(userId)}-${flowId ?? "new"}`;
}

const isObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);

/** Whether `v` is a draft kept by this editor: its schema, and the shape the
 *  editor reads without checking again. */
function isStored(v: unknown): v is StoredFlowDraft {
  if (!isObject(v) || v.schema !== FLOW_DRAFT_SCHEMA) return false;
  if (v.baseSemver !== null && typeof v.baseSemver !== "string") return false;
  if (v.copilotDraftId !== undefined && typeof v.copilotDraftId !== "string") return false;
  if (!isObject(v.layout) || !isObject(v.draft)) return false;
  const d = v.draft;
  return (
    ["id", "name", "fromDepartmentId", "event"].every((k) => typeof d[k] === "string") &&
    isObject(d.extra) &&
    isObject(d.triggerExtra) &&
    Array.isArray(d.stages) &&
    d.stages.every(
      (s) =>
        isObject(s) &&
        typeof s.id === "string" &&
        typeof s.kind === "string" &&
        s.kind in STAGE_OUTCOMES &&
        Array.isArray(s.after) &&
        typeof s.condition === "string" &&
        ["handoff", "agent", "forEach", "approval", "extra"].every((k) => isObject(s[k])),
    )
  );
}

/** The draft kept under `key`, as the editor opens it: every stage with a
 *  fresh key, since keys are only unique within one page load. */
export function readFlowDraft(
  key: string,
): { draft: EditorDraft; baseSemver: string | null; copilotDraftId?: string } | null {
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return null;
    let stored: unknown = null;
    try {
      stored = JSON.parse(raw);
    } catch {
      /* damaged: dropped below */
    }
    if (!isStored(stored)) {
      // Another schema or a damaged entry: it can never be restored.
      clearFlowDraft(key);
      return null;
    }
    return {
      draft: {
        ...stored.draft,
        stages: stored.draft.stages.map((s) => ({
          ...s,
          // Kept before stages had titles: such a stage has none.
          title: typeof s.title === "string" ? s.title : "",
          key: newStageDraft(s.id).key,
        })),
        layout: stored.layout,
      },
      baseSemver: stored.baseSemver,
      ...(stored.copilotDraftId ? { copilotDraftId: stored.copilotDraftId } : {}),
    };
  } catch {
    return null; // blocked storage: nothing to restore
  }
}

/** Keep `draft` under `key`, with the Copilot draft it started from, if
 *  any; nothing once signed out (see `flowDraftsHeld`). */
export function writeFlowDraft(
  key: string,
  draft: EditorDraft,
  baseSemver: string | null,
  copilotDraftId?: string | null,
): void {
  if (flowDraftsHeld()) return;
  const { layout, ...rest } = draft;
  const stored: StoredFlowDraft = {
    schema: FLOW_DRAFT_SCHEMA,
    draft: rest,
    layout,
    baseSemver,
    ...(copilotDraftId ? { copilotDraftId } : {}),
  };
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
