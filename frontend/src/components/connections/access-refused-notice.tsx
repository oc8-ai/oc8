import type { ConnectionRequiredInfo } from "@/lib/connections";
import { useT } from "@/lib/i18n";

/** Data rights blocked a tool call, and there is no login to connect for it:
 *  say that access is missing, not for what. Shown next to
 *  ConnectionRequiredNotice, which says the same and more when it asks for the
 *  person's own login. */
export function AccessRefusedNotice({
  run,
}: {
  run?: {
    accessRefused?: boolean;
    /** The run asks as this reader. */
    loginIsYours?: boolean;
    connectionRequired?: ConnectionRequiredInfo | null;
  } | null;
}) {
  const t = useT();
  if (!run?.accessRefused || run.connectionRequired?.reason === "own_login_needed") return null;
  return (
    <div
      role="alert"
      className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm"
    >
      {run.loginIsYours
        ? t("You don't have access to this.", "Dafür fehlt dir der Zugriff.")
        : t("This run has no access to this.", "Dafür fehlt diesem Lauf der Zugriff.")}
    </div>
  );
}
