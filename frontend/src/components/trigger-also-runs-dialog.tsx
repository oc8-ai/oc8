// Asked when a second automatic start is about to be added to an agent that
// already starts by itself: keep the other one or switch it off. Switching it
// off is the default -- creating a webhook on an agent with a cron used to
// leave the cron firing unseen.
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
import { useT } from "@/lib/i18n";

export function TriggerAlsoRunsDialog({
  open,
  message,
  disableLabel,
  keepLabel,
  onDisable,
  onKeep,
  onDismiss,
}: {
  open: boolean;
  message: string;
  disableLabel: string;
  /** Left out: "Keep both". */
  keepLabel?: string;
  onDisable: () => void;
  onKeep: () => void;
  onDismiss: () => void;
}) {
  const t = useT();
  return (
    <AlertDialog open={open} onOpenChange={(next) => !next && onDismiss()}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>
            {t("Another automatic start", "Weiterer automatischer Start")}
          </AlertDialogTitle>
          <AlertDialogDescription>{message}</AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel onClick={onKeep}>
            {keepLabel ?? t("Keep both", "Beide behalten")}
          </AlertDialogCancel>
          <AlertDialogAction autoFocus onClick={onDisable}>
            {disableLabel}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
