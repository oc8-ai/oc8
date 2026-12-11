import { createFileRoute } from "@tanstack/react-router";
import { useState } from "react";

import { FlowEditor } from "@/components/flows/flow-editor";
import { FlowEditorFrame } from "@/components/flows/flow-editor-page";
import { useGraphNames } from "@/components/flows/use-graph-names";
import { emptyEditorDraft } from "@/components/flows/use-flow-editor";
import { useT } from "@/lib/i18n";

export const Route = createFileRoute("/flows/new")({
  component: NewFlowPage,
});

export function NewFlowPage() {
  const t = useT();
  const names = useGraphNames();
  const [initial] = useState(emptyEditorDraft);
  return (
    <FlowEditorFrame title={t("New flow", "Neuer Flow")}>
      <FlowEditor initial={initial} names={names} />
    </FlowEditorFrame>
  );
}
