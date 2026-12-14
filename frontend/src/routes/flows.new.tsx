import { createFileRoute, useNavigate } from "@tanstack/react-router";
import { useState } from "react";

import { FlowEditor } from "@/components/flows/flow-editor";
import { FlowEditorFrame, LeaveGuard } from "@/components/flows/flow-editor-page";
import { useFlowDraftKey } from "@/components/flows/use-flow-draft-key";
import { useGraphNames } from "@/components/flows/use-graph-names";
import { emptyEditorDraft } from "@/components/flows/use-flow-editor";
import { useT } from "@/lib/i18n";

export const Route = createFileRoute("/flows/new")({
  component: NewFlowPage,
});

export function NewFlowPage() {
  const t = useT();
  const names = useGraphNames();
  const navigate = useNavigate();
  const draftKey = useFlowDraftKey(null);
  const [initial] = useState(emptyEditorDraft);
  const [dirty, setDirty] = useState(false);
  return (
    <FlowEditorFrame title={t("New flow", "Neuer Flow")} editing={draftKey !== undefined}>
      {draftKey === undefined ? (
        <p className="text-sm text-muted-foreground">{t("Loading…", "Wird geladen…")}</p>
      ) : (
        <>
          <LeaveGuard dirty={dirty} />
          <FlowEditor
            initial={initial}
            names={names}
            draftKey={draftKey}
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
