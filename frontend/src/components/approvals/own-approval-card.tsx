import { DirectAccessCard } from "@/components/conversation/direct-access-card";
import { objectHref } from "@/components/conversation/object-links";
import type { Approval } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** A person's own card outside its chat: the same card with the same door, and
 *  the way to the chat where the server names it. */
export function OwnApprovalCard({
  approval,
  onDecided,
}: {
  approval: Approval;
  onDecided?: (outcome: "approved" | "rejected") => void;
}) {
  const t = useT();
  const session = approval.directAccess?.sessionId;
  return (
    <div className="space-y-2">
      <DirectAccessCard approval={approval} onDecided={onDecided} />
      {session && (
        <a
          href={objectHref("chat_session", session) ?? undefined}
          className="inline-block text-xs text-primary hover:underline"
        >
          {t("Open the chat", "Chat öffnen")}
        </a>
      )}
    </div>
  );
}
