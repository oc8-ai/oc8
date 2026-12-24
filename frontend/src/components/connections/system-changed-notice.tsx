import { useMay } from "@/lib/governance-hooks";
import { useApprovals } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** An approved action was not carried out, as its system was renamed or
 *  removed since: on the run and on the approver's card. It names no system. */
export function SystemChangedNotice() {
  const t = useT();
  return (
    <div
      role="alert"
      className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm"
    >
      {t(
        "The system this action was approved for has been renamed or removed since. Nothing was sent. The task has to be started again.",
        "Das System, für das diese Aktion freigegeben wurde, wurde inzwischen umbenannt oder entfernt. Es wurde nichts gesendet. Die Aufgabe muss neu gestartet werden.",
      )}
    </div>
  );
}

/** The same for approved cards on screen, which were read before it was known:
 *  looked up in the approved list, which live events keep fresh. */
export function ApprovedSystemChanged({ approvalId }: { approvalId: string }) {
  const may = useMay();
  const { data } = useApprovals("approved", { enabled: may("approval:view") });
  return data?.find((a) => a.id === approvalId)?.systemChanged ? <SystemChangedNotice /> : null;
}
