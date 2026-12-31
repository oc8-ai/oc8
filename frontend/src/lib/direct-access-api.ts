// The chat's own door to the Copilot's direct access: the conversation's
// member sees their own approvals, decides them and revokes grants.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError } from "@/lib/api";
import type { Approval } from "@/lib/hooks";

export interface DirectAccessGrant {
  id: string;
  sessionId: string;
  toolKey: string;
  label: string;
  approvalId: string;
  grantedAt: string;
  /** When it ends by itself; null: with its chat. */
  expiresAt?: string | null;
}

const ROOT = ["direct-access"] as const;

/** The caller's own direct-access approvals: a TURN_APPROVAL_CARDS source. */
export function useMyDirectAccessApprovals({
  poll,
  sessionId,
  enabled = true,
}: {
  poll: number | false | ((cards: Approval[] | undefined) => number | false);
  /** Narrows the list to this chat, so a chosen-agent note stays in its own. */
  sessionId?: string | null;
  enabled?: boolean;
}) {
  return useQuery({
    queryKey: [...ROOT, "approvals", sessionId ?? ""],
    queryFn: () =>
      api.get<Approval[]>(
        sessionId
          ? `/chat/direct-access/approvals?sessionId=${encodeURIComponent(sessionId)}`
          : "/chat/direct-access/approvals",
      ),
    refetchInterval: typeof poll === "function" ? (query) => poll(query.state.data) : poll,
    enabled,
  });
}

/** How often a card that waits looks again: a member without a department is
 *  sent no event when it is decided elsewhere (their phone, another window). */
const CARD_POLL_MS = 15_000;

const stillWaits = (card: Approval | undefined) =>
  card?.status === "pending" || !!card?.directAccess?.awaitingDepartment;

/** One of the caller's own cards as it stands now, `card` until that is known:
 *  a decided one leaves the list above without a word. Asked while it waits,
 *  and no more once it is decided, or gone. */
export function useMyDirectAccessApproval(card: Approval): Approval {
  const { data } = useQuery({
    queryKey: [...ROOT, "approval", card.id],
    queryFn: () =>
      api.get<Approval>(`/chat/direct-access/approvals/${encodeURIComponent(card.id)}`),
    // A department's card is not in this door.
    enabled: stillWaits(card) && card.directAccess?.decider === "member",
    initialData: card,
    staleTime: CARD_POLL_MS,
    retry: (count, error) => !(error instanceof ApiError && error.status === 404) && count < 3,
    refetchInterval: ({ state }) =>
      stillWaits(state.data) && !(state.error instanceof ApiError && state.error.status === 404)
        ? CARD_POLL_MS
        : false,
  });
  // The list may be ahead: it is fetched again when its chat opens.
  return stillWaits(card) ? data : card;
}

/** How long until the first of them ends by itself, with a little over for the
 *  server's clock; false: none does. */
function untilTheNextEnd(grants: DirectAccessGrant[] | undefined): number | false {
  const ends = (grants ?? []).flatMap((g) => (g.expiresAt ? [Date.parse(g.expiresAt)] : []));
  return ends.length > 0 ? Math.max(Math.min(...ends) - Date.now() + 1_000, 10_000) : false;
}

/** The chat's accesses that count now, asked for again when one ends. */
export function useDirectAccessGrants(sessionId: string | null) {
  return useQuery({
    queryKey: [...ROOT, "grants", sessionId ?? ""],
    queryFn: () =>
      api.get<DirectAccessGrant[]>(
        `/chat/sessions/${encodeURIComponent(sessionId ?? "")}/direct-access`,
      ),
    enabled: !!sessionId,
    refetchInterval: (query) => untilTheNextEnd(query.state.data),
  });
}

export function useDecideDirectAccess() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      approvalId,
      decision,
      reason,
      agentId,
      alwaysAllow,
    }: {
      approvalId: string;
      decision: "approve" | "reject";
      reason?: string;
      /** Approve by running this offered agent instead of granting direct access. */
      agentId?: string;
      /** Also let this tool run for the person without asking again. */
      alwaysAllow?: boolean;
    }) =>
      api.post<Approval>(
        `/chat/direct-access/approvals/${encodeURIComponent(approvalId)}/decision`,
        {
          decision,
          reason: reason ?? "",
          ...(agentId ? { agentId } : {}),
          ...(alwaysAllow ? { alwaysAllow: true } : {}),
        },
      ),
    onSuccess: (_dto, vars) => {
      void qc.invalidateQueries({ queryKey: ROOT });
      if (vars.alwaysAllow) void qc.invalidateQueries({ queryKey: ["tool-allow-rules"] });
    },
  });
}

export function useRevokeDirectAccess(sessionId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (grantId: string) =>
      api.post<void>(
        `/chat/sessions/${encodeURIComponent(sessionId)}/direct-access/${encodeURIComponent(grantId)}/revoke`,
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: ROOT }),
  });
}
