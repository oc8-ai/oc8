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
import { editorDraftFromSpec } from "@/components/flows/use-flow-editor";
import { useFlows, type FlowListDTO } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

export const Route = createFileRoute("/flows/$flowId/edit")({
  validateSearch: validateFlowEditorSearch,
  component: EditFlowRoute,
});

function EditFlowRoute() {
  const { flowId } = Route.useParams();
  const { draft } = Route.useSearch();
  return <EditFlowPage flowId={flowId} draftId={draft} />;
}

/** The flow's current version opened in the editor, with a Copilot draft
 *  (`draftId`) over it as unpublished changes. There is no flow detail
 *  endpoint: the flow comes from the flows list. */
export function EditFlowPage({ flowId, draftId }: { flowId: string; draftId?: string }) {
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
    body = <LoadedEditor key={flow.id} flow={flow} draftId={draftId} />;
  }
  return (
    <FlowEditorFrame
      title={flow?.name ?? t("Edit flow", "Flow bearbeiten")}
      editing={!!flow}
      mayManage={flow ? !!flow.mayManage : undefined}
    >
      {body}
    </FlowEditorFrame>
  );
}

/** The editor over the flow as it was when opened: a refetch of the list
 *  (after a layout save, say) leaves the draft alone. */
function LoadedEditor({ flow, draftId }: { flow: FlowListDTO; draftId?: string }) {
  const t = useT();
  const names = useGraphNames();
  const navigate = useNavigate();
  const draftKey = useFlowDraftKey(flow.id);
  const strip = useCallback(
    () =>
      void navigate({
        to: "/flows/$flowId/edit",
        params: { flowId: flow.id },
        search: {},
        replace: true,
        ignoreBlocker: true,
      }),
    [navigate, flow.id],
  );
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
  const copilot = useCopilotFlowDraft({
    draftId,
    flowId: flow.id,
    savedLayout: flow.layout ?? null,
    pinnedId: opened.initial.id,
    strip,
  });
  if (draftKey === undefined || copilot.pending) {
    return <p className="text-sm text-muted-foreground">{t("Loading…", "Wird geladen…")}</p>;
  }
  return (
    <>
      <LeaveGuard dirty={dirty} />
      <FlowEditor
        flowId={flow.id}
        names={names}
        draftKey={draftKey}
        incoming={copilot.incoming}
        notice={copilot.notice}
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
