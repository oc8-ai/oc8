import { createFileRoute, useNavigate } from "@tanstack/react-router";
import { useCallback, useState } from "react";

import { FlowEditor } from "@/components/flows/flow-editor";
import { FlowEditorFrame, LeaveGuard } from "@/components/flows/flow-editor-page";
import {
  useCopilotFlowDraft,
  validateFlowEditorSearch,
} from "@/components/flows/use-copilot-flow-draft";
import { useFlowDraftKey } from "@/components/flows/use-flow-draft-key";
import { useGraphNames } from "@/components/flows/use-graph-names";
import { emptyEditorDraft } from "@/components/flows/use-flow-editor";
import { useT } from "@/lib/i18n";

export const Route = createFileRoute("/flows/new")({
  validateSearch: validateFlowEditorSearch,
  component: NewFlowRoute,
});

function NewFlowRoute() {
  const { draft } = Route.useSearch();
  return <NewFlowPage draftId={draft} />;
}

/** A new flow, empty, or with a Copilot draft (`draftId`) opened in it. */
export function NewFlowPage({ draftId }: { draftId?: string } = {}) {
  const t = useT();
  const names = useGraphNames();
  const navigate = useNavigate();
  const draftKey = useFlowDraftKey(null);
  const [initial] = useState(emptyEditorDraft);
  const [dirty, setDirty] = useState(false);
  const strip = useCallback(
    () => void navigate({ to: "/flows/new", search: {}, replace: true, ignoreBlocker: true }),
    [navigate],
  );
  const copilot = useCopilotFlowDraft({ draftId, flowId: null, savedLayout: null, strip });
  const loading = draftKey === undefined || copilot.pending;
  return (
    <FlowEditorFrame title={t("New flow", "Neuer Flow")} editing={!loading}>
      {loading ? (
        <p className="text-sm text-muted-foreground">{t("Loading…", "Wird geladen…")}</p>
      ) : (
        <>
          <LeaveGuard dirty={dirty} />
          <FlowEditor
            initial={initial}
            names={names}
            draftKey={draftKey}
            incoming={copilot.incoming}
            notice={copilot.notice}
            onDirtyChange={setDirty}
            onPublished={(flowId) =>
              // Published: what is left to leave behind is nothing.
              void navigate({ to: "/flows/$flowId/edit", params: { flowId }, ignoreBlocker: true })
            }
          />
        </>
      )}
    </FlowEditorFrame>
  );
}
