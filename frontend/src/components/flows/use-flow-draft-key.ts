// Where the editor routes keep a flow's unpublished draft in this browser.

import { flowDraftKey } from "@/components/flows/flow-local-draft";
import { useAuth } from "@/lib/hooks";

/** Where this person's unpublished draft of `flowId` (null: a new flow) is
 *  kept; undefined until it is known whose tenant it is. */
export function useFlowDraftKey(flowId: string | null): string | undefined {
  const { data: me, isPending } = useAuth();
  if (isPending) return undefined;
  return flowDraftKey(me?.tenantId, flowId);
}
