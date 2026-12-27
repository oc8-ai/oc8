// The agent's Live tab: what this agent is waiting on from a person -- its
// pending approvals and open questions -- as a card above the composer, so the
// person watching it work can answer right there. "Answer" opens My work's
// side panel on that item (the same detail, rules and buttons as My work);
// the Live tab stays where it is underneath.
//
// An item the conversation already answers in place is left out: a chat
// turn's held call (HeldCallCard), its decision (DecisionCard) and its
// question (QuestionCard). Runs that are no chat turn -- a schedule, a
// webhook, a delegation -- have no such card, so all of theirs show here.
import { useState } from "react";
import { MessageCircleQuestion, ShieldQuestion } from "lucide-react";

import { MyWorkSheet } from "@/components/my-work-sheet";
import { useMay } from "@/lib/governance-hooks";
import { useApprovals, useClarifications } from "@/lib/hooks";
import { useApprovalWithheldText } from "@/lib/content-withheld";
import { useT } from "@/lib/i18n";

import { waitingItems } from "./live-waiting-items";

/** At most this many rows; the rest are one link to My work. */
const MAX_ROWS = 3;

export function LiveWaiting({
  agentId,
  chatRunIds,
}: {
  agentId: string;
  chatRunIds: ReadonlySet<string>;
}) {
  const t = useT();
  const may = useMay();
  // Live: `approval.*` events and a run parking on a question refresh both.
  const approvals = useApprovals("pending", { enabled: may("approval:view") });
  const clarifications = useClarifications();
  const withheld = useApprovalWithheldText();
  const [open, setOpen] = useState(false);
  const [selectedId, setSelectedId] = useState<string | undefined>(undefined);

  const items = waitingItems(agentId, approvals.data ?? [], clarifications.data ?? [], chatRunIds);

  const answer = (id: string | undefined) => {
    setSelectedId(id);
    setOpen(true);
  };

  return (
    <>
      {items.length > 0 && (
        <section
          data-testid="live-waiting"
          aria-label={t("Waiting for you", "Wartet auf dich")}
          className="rounded-lg border border-status-warning/40 bg-status-warning/5 p-2"
        >
          <p className="flex items-center gap-1.5 px-1 pb-1 text-xs font-medium text-foreground">
            <span className="size-2 rounded-full bg-status-warning" aria-hidden />
            {items.length === 1
              ? t("This agent is waiting for you", "Dieser Agent wartet auf dich")
              : t(
                  "This agent is waiting for you ({n})",
                  "Dieser Agent wartet auf dich ({n})",
                ).replace("{n}", String(items.length))}
          </p>
          <ul className="space-y-1">
            {items.slice(0, MAX_ROWS).map((item) => {
              const title = item.withheld || item.partWithheld ? withheld(item) : item.title;
              const Icon = item.kind === "approval" ? ShieldQuestion : MessageCircleQuestion;
              return (
                <li
                  key={item.id}
                  className="flex items-center gap-2 rounded-md bg-background px-2 py-1.5"
                >
                  <Icon className="size-4 shrink-0 text-status-warning" aria-hidden />
                  <span className="min-w-0 flex-1">
                    <span className="block text-xs text-muted-foreground">
                      {item.kind === "approval"
                        ? t("Approval", "Freigabe")
                        : t("Question", "Rückfrage")}
                    </span>
                    <span className="block truncate text-sm" title={title}>
                      {title}
                    </span>
                  </span>
                  {!item.withheld && (
                    <button
                      type="button"
                      onClick={() => answer(item.id)}
                      className="inline-flex h-11 shrink-0 items-center rounded-md bg-primary px-3 text-xs font-medium text-primary-foreground hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:h-8"
                    >
                      {item.kind === "approval"
                        ? t("Review", "Prüfen")
                        : t("Answer the question", "Antworten")}
                    </button>
                  )}
                </li>
              );
            })}
          </ul>
          {items.length > MAX_ROWS && (
            <button
              type="button"
              onClick={() => answer(undefined)}
              className="mt-1 min-h-9 rounded-md px-1 text-xs text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("{n} more in My work", "{n} weitere in Meine Arbeit").replace(
                "{n}",
                String(items.length - MAX_ROWS),
              )}
            </button>
          )}
        </section>
      )}
      {/* Kept mounted while open: deciding the last item empties the list,
          and the panel must stay to show what happened. */}
      <MyWorkSheet open={open} onOpenChange={setOpen} selectedId={selectedId} />
    </>
  );
}
