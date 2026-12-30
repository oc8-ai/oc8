// A Copilot flow draft the editor routes open (`?draft=<id>`): read once as
// the page opens, turned into an editor draft (stages without a position
// placed by auto-layout, the others kept where they are), or a notice saying
// why it was not opened. The param is dropped from the address once read, so
// a reload opens the browser's own draft instead.

import { useEffect, useMemo, useRef, useState } from "react";

import { buildFlowSpec, flowProblemList } from "@/components/flows/flow-draft";
import type { Layout, Point } from "@/components/flows/flow-graph";
import { editorDraftFromSpec, type EditorDraft } from "@/components/flows/use-flow-editor";
import { ApiError } from "@/lib/api";
import { useT } from "@/lib/i18n";
import { useFlowDraft, type SolutionFlowTriggerDTO } from "@/lib/solution-api";

/** The editor routes' search: `?draft=<id>`, a Copilot flow draft to open
 *  (`GET /copilot/flow-drafts/{id}`). */
export interface FlowEditorSearch {
  draft?: string;
}

export function validateFlowEditorSearch(search: Record<string, unknown>): FlowEditorSearch {
  return typeof search.draft === "string" && search.draft ? { draft: search.draft } : {};
}

/** A draft to open as unpublished changes, and the version it was made on
 *  (null for a new flow). */
export interface IncomingDraft {
  draft: EditorDraft;
  baseSemver: string | null;
  /** The Copilot draft's id: its first publish creates the triggers it
   *  waits with (`copilotDraftId`). */
  id?: string;
  /** Those triggers, created switched off on publish. */
  triggers?: SolutionFlowTriggerDTO[];
}

const isObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);

/** The points of `layout` that are one: finite x and y. A stage whose point
 *  is junk has none, and auto-layout places it. */
export function finitePoints(layout: unknown): Layout {
  if (!isObject(layout)) return {};
  const out: Layout = {};
  for (const [id, p] of Object.entries(layout)) {
    if (isObject(p) && Number.isFinite(p.x) && Number.isFinite(p.y)) {
      out[id] = { x: p.x, y: p.y } as Point;
    }
  }
  return out;
}

/** The draft as the editor opens it, or null when it is not a flow spec the
 *  editor can read (the server checks it, but the editor must not crash on
 *  what it is sent). The draft is also put through what the editor computes
 *  from it as it renders (its problems and the spec it would publish): a
 *  throw there happens outside any try, during render, and would leave a
 *  blank page instead of the notice. */
export function incomingFrom(
  spec: unknown,
  layout: unknown,
  saved: Layout | null,
): EditorDraft | null {
  if (!isObject(spec) || !Array.isArray(spec.stages) || !spec.stages.every(isObject)) return null;
  try {
    const draft = editorDraftFromSpec(spec, { ...saved, ...finitePoints(layout) });
    flowProblemList(draft, (en) => en);
    buildFlowSpec(draft, "0.0.0");
    return draft;
  } catch {
    return null;
  }
}

export function useCopilotFlowDraft({
  draftId,
  flowId,
  savedLayout,
  pinnedId = null,
  strip,
}: {
  /** The `?draft=` param as the page opened. */
  draftId: string | undefined;
  /** The flow the page edits; null for a new one. */
  flowId: string | null;
  /** The flow's saved positions: an edit keeps its stages where they are. */
  savedLayout: Layout | null;
  /** The edited flow's spec id: an edit keeps it, whatever the draft says
   *  (it is read-only in the editor, and a publish must land on this flow). */
  pinnedId?: string | null;
  /** Drop `?draft` from the address. */
  strip: () => void;
}): { pending: boolean; incoming: IncomingDraft | null; notice: string | null } {
  const t = useT();
  // Read as opened: dropping the param must not drop the draft.
  const [id] = useState(draftId);
  const query = useFlowDraft(id);
  const data = query.data;
  const mismatch = !!data && (data.flowId ?? null) !== flowId;
  const [layout] = useState(savedLayout);
  const read = useMemo(
    () => (data && !mismatch ? incomingFrom(data.spec, data.layout, layout) : null),
    [data, mismatch, layout],
  );
  const unreadable = !!data && !mismatch && read === null;
  const renamedFrom = read && pinnedId !== null && read.id !== pinnedId ? read.id : null;
  const draft = useMemo(
    () => (read && pinnedId !== null ? { ...read, id: pinnedId, name: pinnedId } : read),
    [read, pinnedId],
  );
  const incoming = useMemo<IncomingDraft | null>(
    () =>
      draft && data
        ? {
            draft,
            baseSemver: data.baseSemver ?? null,
            id: data.id,
            triggers: Array.isArray(data.triggers) ? data.triggers : [],
          }
        : null,
    [draft, data],
  );

  const settled = !!id && !query.isPending;
  const stripped = useRef(false);
  useEffect(() => {
    if (!settled || stripped.current) return;
    stripped.current = true;
    strip();
  }, [settled, strip]);

  let notice: string | null = null;
  if (mismatch) {
    notice = t(
      "This Oscar draft is for another flow, so it was not opened.",
      "Dieser Oscar-Entwurf gehört zu einem anderen Flow und wurde nicht geöffnet.",
    );
  } else if (renamedFrom !== null) {
    notice = t(
      `The Oscar draft named this flow "${renamedFrom}"; it keeps its id "${pinnedId}".`,
      `Der Oscar-Entwurf nannte diesen Flow „${renamedFrom}“; er behält seine ID „${pinnedId}“.`,
    );
  } else if (unreadable) {
    notice = t("The Oscar draft could not be opened.", "Der Oscar-Entwurf ließ sich nicht öffnen.");
  } else if (query.error) {
    const status = query.error instanceof ApiError ? query.error.status : 0;
    notice =
      status === 404 || status === 410
        ? t(
            "This Oscar draft is gone or expired.",
            "Diesen Oscar-Entwurf gibt es nicht mehr, oder er ist abgelaufen.",
          )
        : status === 403
          ? t(
              "You have no access to this Oscar draft.",
              "Du hast keinen Zugriff auf diesen Oscar-Entwurf.",
            )
          : status === 409
            ? t(
                "This Oscar draft comes from a system your administrators have blocked. You can open it when the block ends.",
                "Dieser Oscar-Entwurf stammt aus einem System, das die Administration gesperrt hat. Du kannst ihn öffnen, wenn die Sperre endet.",
              )
            : t(
                "The Oscar draft could not be opened.",
                "Der Oscar-Entwurf ließ sich nicht öffnen.",
              );
  }
  return { pending: !!id && query.isPending, incoming, notice };
}
