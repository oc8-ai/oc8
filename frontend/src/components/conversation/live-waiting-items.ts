// What the agent's Live tab lists as waiting on a person (live-waiting.tsx).
import type { Approval, Clarification } from "@/lib/hooks";

export interface WaitingItem {
  id: string;
  kind: "approval" | "question";
  title: string;
  /** A question or approval the reader may neither see nor answer; `title` is empty. */
  withheld?: boolean;
  /** `title` is empty too, but they decide it (`Approval.partWithheld`). */
  partWithheld?: boolean;
  hiddenBecause?: "blocked" | null;
  createdAt: string;
}

/** The items of `agentId` the Live tab shows, oldest first. `chatRunIds` are
 *  the runs that are chat turns, whose held calls, decisions and questions
 *  the conversation shows itself. */
export function waitingItems(
  agentId: string,
  approvals: Approval[],
  clarifications: Clarification[],
  chatRunIds: ReadonlySet<string>,
): WaitingItem[] {
  const inChat = (runId: string | null | undefined) => !!runId && chatRunIds.has(runId);
  const items: WaitingItem[] = [
    ...approvals
      .filter(
        (a) =>
          a.agentId === agentId &&
          a.status === "pending" &&
          // The Copilot's direct access is the person's own, never an agent's.
          !a.directAccess &&
          !(inChat(a.runId) && (a.actionType === "tool_send" || a.actionType === "decision")),
      )
      .map(
        (a): WaitingItem => ({
          id: a.id,
          kind: "approval",
          title: a.title,
          withheld: a.contentHidden && !a.partWithheld,
          partWithheld: a.partWithheld,
          hiddenBecause: a.hiddenBecause,
          createdAt: a.createdAt ?? "",
        }),
      ),
    ...clarifications
      .filter((c) => c.agentId === agentId && c.status === "open" && !inChat(c.runId))
      .map(
        (c): WaitingItem => ({
          id: c.id,
          kind: "question",
          title: c.question,
          withheld: c.contentHidden,
          createdAt: c.createdAt,
        }),
      ),
  ];
  return items.sort((a, b) => a.createdAt.localeCompare(b.createdAt) || a.id.localeCompare(b.id));
}
