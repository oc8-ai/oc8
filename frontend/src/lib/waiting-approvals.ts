import { useMemo } from "react";

import { useMyDirectAccessApprovals } from "@/lib/direct-access-api";
import { useMay } from "@/lib/governance-hooks";
import { useApprovals, type Approval } from "@/lib/hooks";

/** While one of them waits: a member without a department is sent no event
 *  when it is decided elsewhere. */
const POLL_MS = 15_000;

/** The person's own cards of Oscar that wait for them, whatever department
 *  they have. Only ever the caller's: the server gives nobody another's. */
export function useOwnWaitingCards() {
  const may = useMay();
  const query = useMyDirectAccessApprovals({
    poll: (cards) => (cards?.some((card) => card.status === "pending") ? POLL_MS : false),
    enabled: may("copilot:use"),
  });
  const cards = useMemo(
    () => (query.data ?? []).filter((card) => card.status === "pending"),
    [query.data],
  );
  return { cards, isLoading: query.isLoading, error: query.error };
}

/** Every approval that waits for the reader: their departments' and their own
 *  cards, each once. An own one is decided through its own door
 *  (`OwnApprovalCard`), never as a department's. */
export function useWaitingApprovals() {
  const query = useApprovals("pending");
  const own = useOwnWaitingCards();
  const ownIds = useMemo(() => new Set(own.cards.map((card) => card.id)), [own.cards]);
  const approvals = useMemo<Approval[]>(
    () => [...own.cards, ...(query.data ?? []).filter((a) => !ownIds.has(a.id))],
    [own.cards, ownIds, query.data],
  );
  return { approvals, ownIds, own, query };
}
