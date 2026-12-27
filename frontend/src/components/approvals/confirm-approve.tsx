import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { useApprovalWithheldText } from "@/lib/content-withheld";
import type { Approval } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** The second question before a yes: what cannot be taken back, and that a part of it was
 *  not shown (`partWithheld`). */
export function ConfirmApprove({
  approval,
  open,
  onOpenChange,
  onYes,
}: {
  approval: Approval;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onYes: () => void;
}) {
  const t = useT();
  const withheld = useApprovalWithheldText();
  const lasting = approval.amount
    ? t(
        `Approving releases ${approval.amount}. The agent carries on immediately and this cannot be taken back.`,
        `Mit der Zustimmung werden ${approval.amount} freigegeben. Der Agent macht sofort weiter, und das lässt sich nicht zurücknehmen.`,
      )
    : approval.actionType === "tool_send"
      ? t(
          `Approving lets the agent run ${approval.toolName ?? "this action"} now. It sends something outward and cannot be taken back.`,
          `Mit der Zustimmung führt der Agent ${approval.toolName ?? "diese Aktion"} sofort aus. Dabei geht etwas nach außen, und das lässt sich nicht zurücknehmen.`,
        )
      : null;
  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{t("Approve this?", "Wirklich zustimmen?")}</AlertDialogTitle>
          <AlertDialogDescription>
            {[approval.partWithheld ? withheld(approval) : null, lasting].filter(Boolean).join(" ")}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>{t("Cancel", "Abbrechen")}</AlertDialogCancel>
          <AlertDialogAction
            onClick={() => {
              onOpenChange(false);
              onYes();
            }}
          >
            {t("Yes, approve", "Ja, zustimmen")}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
