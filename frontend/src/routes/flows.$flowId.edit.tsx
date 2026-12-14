import { createFileRoute, useNavigate } from "@tanstack/react-router";
import { useState } from "react";

import { FlowEditor } from "@/components/flows/flow-editor";
import { FlowEditorFrame, LeaveGuard } from "@/components/flows/flow-editor-page";
import { useFlowDraftKey } from "@/components/flows/use-flow-draft-key";
import { useGraphNames } from "@/components/flows/use-graph-names";
import { editorDraftFromSpec } from "@/components/flows/use-flow-editor";
import { useFlows, type FlowListDTO } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

export const Route = createFileRoute("/flows/$flowId/edit")({
  component: EditFlowRoute,
});

function EditFlowRoute() {
  const { flowId } = Route.useParams();
  return <EditFlowPage flowId={flowId} />;
}

/** The flow's current version opened in the editor. There is no flow detail
 *  endpoint: the flow comes from the flows list. */
export function EditFlowPage({ flowId }: { flowId: string }) {
  const t = useT();
  const { data: flows, isPending } = useFlows();
  const flow = flows?.find((f) => f.id === flowId);
  let body;
  if (isPending) {
    body = <p className="text-sm text-muted-foreground">{t("Loading…", "Wird geladen…")}</p>;
  } else if (!flow) {
    body = (
      <p className="text-sm text-muted-foreground">
        {t(
          "This flow does not exist or was archived.",
          "Diesen Flow gibt es nicht, oder er wurde archiviert.",
        )}
      </p>
    );
  } else {
    // Keyed by flow: another flow starts a fresh draft.
    body = <LoadedEditor key={flow.id} flow={flow} />;
  }
  return (
    <FlowEditorFrame title={flow?.name ?? t("Edit flow", "Flow bearbeiten")} editing={!!flow}>
      {body}
    </FlowEditorFrame>
  );
}

/** The editor over the flow as it was when opened: a refetch of the list
 *  (after a layout save, say) leaves the draft alone. */
function LoadedEditor({ flow }: { flow: FlowListDTO }) {
  const t = useT();
  const names = useGraphNames();
  const navigate = useNavigate();
  const draftKey = useFlowDraftKey(flow.id);
  const [dirty, setDirty] = useState(false);
  const [opened] = useState(() => {
    const initial = editorDraftFromSpec(flow.spec, flow.layout ?? null);
    return {
      initial,
      publishedIds: initial.stages.map((s) => s.id),
      savedLayout: flow.layout ?? null,
      semver: flow.semver,
      versionCount: flow.versionCount ?? 1,
    };
  });
  if (draftKey === undefined) {
    return <p className="text-sm text-muted-foreground">{t("Loading…", "Wird geladen…")}</p>;
  }
  return (
    <>
      <LeaveGuard dirty={dirty} />
      <FlowEditor
        flowId={flow.id}
        names={names}
        draftKey={draftKey}
        onDirtyChange={setDirty}
        onPublished={(flowId) =>
          // Saved as a new flow: edit that one now.
          void navigate({ to: "/flows/$flowId/edit", params: { flowId }, ignoreBlocker: true })
        }
        {...opened}
      />
    </>
  );
}
