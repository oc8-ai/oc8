import { Info } from "lucide-react";
import type { ToolNoticeInfo } from "@/lib/connections";
import { useT } from "@/lib/i18n";

/** Tools a run could not offer because of an admin's configuration error
 *  (an incomplete login, several logins and none chosen, a chosen one that
 *  is gone or a person's own, a capa that needs its update): a quiet info line
 *  each, next to the connect call to action. Not an alert -- the run went
 *  on without the tool. */
export function ToolNotices({ value }: { value?: ToolNoticeInfo[] | null }) {
  const t = useT();
  if (!value?.length) return null;
  return (
    <div className="space-y-1">
      {value.map((notice) => (
        <p
          key={notice.tool}
          role="status"
          className="flex items-start gap-1.5 text-xs text-muted-foreground"
        >
          <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
          <span>{noticeText(t, notice)}</span>
        </p>
      ))}
    </div>
  );
}

function noticeText(t: ReturnType<typeof useT>, notice: ToolNoticeInfo): string {
  const head = t(
    `${notice.label} was not available in this run: `,
    `${notice.label} war in diesem Lauf nicht verfügbar: `,
  );
  if (notice.reason === "incomplete") {
    const fields = notice.missing.join(", ");
    return (
      head +
      t(
        `the login is incomplete (${fields} missing). Ask an admin to complete it under Settings → Connections.`,
        `Der Zugang ist unvollständig (${fields} fehlt). Bitte eine Admin-Person, ihn unter Einstellungen → Verbindungen zu vervollständigen.`,
      )
    );
  }
  if (notice.reason === "login_unusable") {
    return (
      head +
      t(
        "the chosen login is gone or a person's own. Ask an admin to choose another one.",
        "Der gewählte Zugang ist gelöscht oder gehört einer Person. Bitte eine Admin-Person, einen anderen zu wählen.",
      )
    );
  }
  if (notice.reason === "update_required") {
    return (
      head +
      t(
        "the chosen login needs the new version of this capa. Ask an admin to update it under Capas, or to change the connection's start command if it was set by hand.",
        "Der gewählte Zugang braucht die neue Version dieser Capa. Bitte eine Admin-Person, sie unter Capas zu aktualisieren, oder den Startbefehl der Verbindung zu ändern, falls er von Hand gesetzt wurde.",
      )
    );
  }
  return (
    head +
    t(
      "several logins are enabled for this department and the agent has none chosen.",
      "Für diese Abteilung sind mehrere Zugänge freigegeben und der Agent hat keinen gewählt.",
    )
  );
}
