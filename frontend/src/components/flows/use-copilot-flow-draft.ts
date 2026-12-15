// A Copilot flow draft the editor routes open (`?draft=<id>`): read once as
// the page opens, turned into an editor draft (stages without a position
// placed by auto-layout, the others kept where they are), or a notice saying
// why it was not opened. The param is dropped from the address once read, so
// a reload opens the browser's own draft instead.

import { useEffect, useMemo, useRef, useState } from "react";

import type { Layout } from "@/components/flows/flow-graph";
import { editorDraftFromSpec, type EditorDraft } from "@/components/flows/use-flow-editor";
import { ApiError } from "@/lib/api";
import { useT } from "@/lib/i18n";
import { useFlowDraft } from "@/lib/solution-api";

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
}

export function useCopilotFlowDraft({
  draftId,
  flowId,
  savedLayout,
  strip,
}: {
  /** The `?draft=` param as the page opened. */
  draftId: string | undefined;
  /** The flow the page edits; null for a new one. */
  flowId: string | null;
  /** The flow's saved positions: an edit keeps its stages where they are. */
  savedLayout: Layout | null;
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
  const incoming = useMemo<IncomingDraft | null>(() => {
    if (!data || mismatch) return null;
    return {
      draft: editorDraftFromSpec(data.spec, { ...layout, ...data.layout }),
      baseSemver: data.baseSemver ?? null,
    };
  }, [data, mismatch, layout]);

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
      "This Copilot draft is for another flow, so it was not opened.",
      "Dieser Copilot-Entwurf gehört zu einem anderen Flow und wurde nicht geöffnet.",
    );
  } else if (query.error) {
    const status = query.error instanceof ApiError ? query.error.status : 0;
    notice =
      status === 404 || status === 410
        ? t(
            "This Copilot draft is gone or expired.",
            "Diesen Copilot-Entwurf gibt es nicht mehr, oder er ist abgelaufen.",
          )
        : status === 403
          ? t(
              "You have no access to this Copilot draft.",
              "Du hast keinen Zugriff auf diesen Copilot-Entwurf.",
            )
          : t(
              "The Copilot draft could not be opened.",
              "Der Copilot-Entwurf konnte nicht geöffnet werden.",
            );
  }
  return { pending: !!id && query.isPending, incoming, notice };
}
