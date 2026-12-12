// Where the editor routes keep a flow's unpublished draft in this browser.

import { flowDraftKey } from "@/components/flows/flow-local-draft";
import { useAuth } from "@/lib/hooks";

/** Where this person's unpublished draft of `flowId` (null: a new flow) is
 *  kept: undefined until it is known who is signed in, null (keep nothing)
 *  when that stays unknown. */
export function useFlowDraftKey(flowId: string | null): string | null | undefined {
  const { data: me, isPending } = useAuth();
  if (isPending) return undefined;
  return flowDraftKey(me?.tenantId, me?.subject, flowId);
}
