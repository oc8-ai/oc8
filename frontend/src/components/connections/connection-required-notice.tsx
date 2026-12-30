import { Link } from "@tanstack/react-router";
import type { ConnectionRequiredInfo } from "@/lib/connections";
import { useMayManageDataRights } from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";
import { blockedText, providerName, SCHEDULE_CHANGED } from "./texts";

/** A tool call needed an account that is not there: say which, and link to
 *  where it gets fixed. Shown in the run detail and the Copilot's run
 *  activity. `agentId` lets a binding that needs confirmation link to the
 *  agent's access setting. `own_login_needed` is a refusal for want of data
 *  rights: only the person whose rights were asked can end it with a login,
 *  and whoever may release data with a release. */
export function ConnectionRequiredNotice({
  value,
  agentId,
  yours = false,
}: {
  value?: ConnectionRequiredInfo | null;
  agentId?: string | null;
  /** The run asks as this reader (the server's `loginIsYours`). */
  yours?: boolean;
}) {
  const t = useT();
  if (!value) return null;
  const name = providerName(value.provider);
  const account = name
    ? { en: `your ${name} account`, de: `dein ${name}-Konto`, deDative: `deinem ${name}-Konto` }
    : {
        en: `your access to ${value.label}`,
        de: `deinen Zugang zu ${value.label}`,
        deDative: `deinem Zugang zu ${value.label}`,
      };
  // Where the problem gets fixed: the connect assistant, or the agent's
  // access setting. A null target means nothing to link to.
  let target: "connect" | "agent" | null = "connect";
  let linkLabel = t("Connect now →", "Jetzt verbinden →");
  let text: string;
  switch (value.reason) {
    case "needs_reauth":
      text = t(
        `The connection to ${account.en} has expired.`,
        `Die Verbindung zu ${account.deDative} ist abgelaufen.`,
      );
      linkLabel = t("Reconnect now →", "Jetzt erneut verbinden →");
      break;
    case "schedule_without_owner":
      text = t(
        "This schedule has no owner. Please save it once again.",
        "Dieser Zeitplan hat keinen Besitzer. Bitte speicher ihn einmal neu.",
      );
      target = null;
      break;
    case "schedule_needs_confirmation":
      text = t(SCHEDULE_CHANGED.en, SCHEDULE_CHANGED.de);
      target = null;
      break;
    case "trigger_without_person":
      text = t(
        "This trigger may use its creator's account only if the creator allows it in the trigger's settings.",
        "Dieser Auslöser darf das Konto der Person, die ihn angelegt hat, nur nutzen, wenn diese Person es in den Einstellungen des Auslösers erlaubt.",
      );
      target = null;
      break;
    case "no_acting_person":
      text = t(
        "This run has no acting person, so the agent cannot pick an account. Give the agent a fixed access.",
        "Niemand arbeitet mit diesem Lauf, daher kann der Agent kein Konto wählen. Lege beim Agenten einen festen Zugang fest.",
      );
      target = null;
      break;
    case "binding_needs_confirmation":
      text = t(
        `This agent's access to ${value.label} must be confirmed again.`,
        `Der Zugang dieses Agenten zu ${value.label} muss erneut bestätigt werden.`,
      );
      target = agentId ? "agent" : null;
      linkLabel = t("Check access →", "Zugang prüfen →");
      break;
    case "personal_account_withheld":
      // A run that deliberately acts for nobody (e.g. a decision carrying
      // someone else's instruction) may not use a member's own account,
      // even through a fixed access. An organisation account would do.
      text = t(
        `This run acts for nobody, so it may not use the personal account in this agent's fixed access to ${value.label}.`,
        `Dieser Lauf handelt für niemanden und darf daher das persönliche Konto aus dem festen Zugang dieses Agenten zu ${value.label} nicht nutzen.`,
      );
      target = agentId ? "agent" : null;
      linkLabel = t("Check access →", "Zugang prüfen →");
      break;
    case "own_login_needed":
      if (yours) {
        text = t(
          `You don't have access to this. Connect your own login to ${value.label}.`,
          `Dafür fehlt dir der Zugriff. Verbinde deinen eigenen Login für ${value.label}.`,
        );
      } else {
        text = t(
          `The person this run works for has no access to this. They can connect their own login to ${value.label}.`,
          `Der Person, für die dieser Lauf arbeitet, fehlt dafür der Zugriff. Sie kann ihren eigenen Login für ${value.label} verbinden.`,
        );
        target = null;
      }
      break;
    case "blocked":
      text = blockedText(value.label, t, value.blockedAs);
      target = null;
      break;
    case "not_configured":
      text = t(
        `No access to ${value.label} is set up yet.`,
        `Für ${value.label} ist noch kein Zugang eingerichtet.`,
      );
      linkLabel = t("Set up now →", "Jetzt einrichten →");
      break;
    case "login_unusable":
      text = t(
        `The login chosen for ${value.label} is gone or a person's own, so it is not used. Choose another one for this agent.`,
        `Der gewählte Zugang für ${value.label} ist gelöscht oder gehört einer Person und wird deshalb nicht genutzt. Wähle für diesen Agenten einen anderen.`,
      );
      target = agentId ? "agent" : null;
      linkLabel = t("Check access →", "Zugang prüfen →");
      break;
    case "update_required":
      text = t(
        `The chosen ${value.label} login needs the new version of this capa. Ask an admin to update it under Capas, or to change the connection's start command if it was set by hand, then try again.`,
        `Der gewählte Zugang zu ${value.label} braucht die neue Version dieser Capa. Bitte eine Admin-Person, sie unter Capas zu aktualisieren, oder den Startbefehl der Verbindung zu ändern, falls er von Hand gesetzt wurde, und versuch es dann noch einmal.`,
      );
      target = null;
      break;
    default:
      text = t(
        `For this task the agent needs ${account.en}.`,
        `Für diese Aufgabe braucht der Agent Zugriff auf ${account.de}.`,
      );
  }
  return (
    <div
      role="alert"
      className="flex flex-wrap items-center gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm"
    >
      <span>{text}</span>
      {target === "connect" && (
        <Link to="/connections" search={{ connect: value.integration }} className={LINK}>
          {linkLabel}
        </Link>
      )}
      {target === "agent" && agentId && (
        // The agent page reads `?tab=` on arrival (validateSearch, agents.$id.tsx).
        <Link
          to="/agents/$id"
          params={{ id: agentId }}
          search={{ tab: "guardrails" }}
          className={LINK}
        >
          {linkLabel}
        </Link>
      )}
      {value.reason === "own_login_needed" && <OrReleaseIt system={value.label} />}
    </div>
  );
}

/** Only for whoever may release data. To a department, as a release of the
 *  agent does not exist for Oscar or a personal one. */
function OrReleaseIt({ system }: { system: string }) {
  const t = useT();
  if (!useMayManageDataRights()) return null;
  return (
    <>
      <span>
        {t(
          `Or release the data from ${system} to a department the person has a seat in.`,
          `Oder gib die Daten aus ${system} für eine Abteilung frei, in der die Person einen Platz hat.`,
        )}
      </span>
      <Link to="/departments" className={LINK}>
        {t("Go to departments →", "Zu den Abteilungen →")}
      </Link>
    </>
  );
}

const LINK =
  "font-medium underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2";
