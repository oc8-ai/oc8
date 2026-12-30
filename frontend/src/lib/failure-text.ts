import { fill } from "@/components/connections/texts";
import { builderRefusalText } from "@/lib/agent-builder-api";
import { nameInUse, type NameInUse } from "@/lib/confirmed-names";

type T = (en: string, de: string) => string;

/** A stored reason in the reader's language where oc8 wrote it itself: what a restore ended
 *  (`REASON` in the backend's `backup/at_rest.py`). Any other is shown as it is. */
export function storedReason(reason: string, t: T): string {
  return reason.startsWith("Restored from a backup:")
    ? t(
        reason,
        "Aus einer Sicherung wiederhergestellt: Es kann schon ausgeführt sein. Frag es neu an, wenn du es noch brauchst.",
      )
    : reason;
}

/** Who still has rules for a name another system had, as far as the person may
 *  see them. */
export function nameUsersText(use: NameInUse, t: T): string {
  const said = [
    fill(
      t(
        "Rules made for another system still use the name “{name}”.",
        "Regeln für ein anderes System nutzen noch den Namen „{name}“.",
      ),
      { name: use.name },
    ),
  ];
  const named = (live: string[], archived: string[]) =>
    [
      ...live,
      ...archived.map((name) => fill(t("{name} (archived)", "{name} (archiviert)"), { name })),
    ].join(", ");
  const departments = named(use.departments, use.archivedDepartments);
  if (departments)
    said.push(fill(t("Departments: {names}.", "Abteilungen: {names}."), { names: departments }));
  const agents = named(use.agents, use.archivedAgents);
  if (agents) said.push(fill(t("Agents: {names}.", "Agenten: {names}."), { names: agents }));
  if (use.others)
    said.push(
      said.length > 1
        ? t("So do others that you may not see.", "Dazu weitere, die du nicht sehen darfst.")
        : t(
            "They belong to departments or agents that you may not see.",
            "Sie gehören zu Abteilungen oder Agenten, die du nicht sehen darfst.",
          ),
    );
  return said.join(" ");
}

/** Why a system could not be connected, installed or enabled. The refusals
 *  about its name are said in the person's language here (`SystemNameTaken`
 *  on the server and what derives from it); the others as they came. */
export function connectFailureText(error: unknown, t: T, fallback: string): string {
  return nameRefusalText(error, t) ?? (error instanceof Error ? error.message : fallback);
}

/** The same for an error of applying one; null for any other error. */
export function kindRefusalText(error: unknown, t: T): string | null {
  const detail = (error as { body?: { detail?: unknown } } | null)?.body?.detail;
  return typeof detail === "string" ? proposalRefusalText(detail.split(": ").at(-1), t) : null;
}

/** Why an older proposal of Oscar's cannot be applied (`proposals.refusal_of`); null for
 *  any other code. */
export function proposalRefusalText(code: string | null | undefined, t: T): string | null {
  if (code === "secret_value")
    return t(
      "This proposal holds a password, a key or a token, so it cannot be applied. Reject it and have Oscar propose it again without.",
      "Dieser Vorschlag enthält ein Passwort, einen Schlüssel oder ein Token und lässt sich deshalb nicht übernehmen. Lehne ihn ab und lass Oscar ihn ohne diese Angabe neu vorschlagen.",
    );
  if (code === "system_blocked") return builderRefusalText(code, null, (en, de = en) => t(en, de));
  if (code !== "kind_not_offered") return null;
  return t(
    "This proposal changes something this card cannot show you, so it cannot be applied. Reject it and make the change yourself, in the agent's settings if it is about an agent.",
    "Dieser Vorschlag ändert etwas, das diese Karte dir nicht zeigen kann, und lässt sich deshalb nicht übernehmen. Lehne ihn ab und nimm die Änderung selbst vor, bei einem Agenten in seinen Einstellungen.",
  );
}

/** A refusal about the name a system would get; null for any other error. */
export function nameRefusalText(error: unknown, t: T): string | null {
  const body = (error as { body?: { code?: unknown; name?: unknown } } | null)?.body;
  if (body?.code === "system_name_taken")
    return fill(
      t(
        "Data of another system is already released under the name “{name}”. Give a server of your own another name. For a capa you have to withdraw those releases first.",
        "Unter dem Namen „{name}“ sind schon Daten eines anderen Systems freigegeben. Gib einem eigenen Server einen anderen Namen. Für eine Capa musst du diese Freigaben zuerst zurücknehmen.",
      ),
      { name: String(body.name) },
    );
  if (body?.code === "system_name_given")
    return fill(
      t(
        "Another connection has got the name “{name}” meanwhile. Load the page again.",
        "Eine andere Verbindung hat inzwischen den Namen „{name}“ bekommen. Lade die Seite neu.",
      ),
      { name: String(body.name) },
    );
  const use = nameInUse(error);
  if (use)
    return `${nameUsersText(use, t)} ${t(
      "Choose another name, or switch the system off there and remove its rules first; restore an archived department or agent for that. If the rules are meant for the new system, add or install it under Capas and confirm that there.",
      "Wähl einen anderen Namen, oder schalte das System dort zuerst aus und entferne seine Regeln; Archiviertes musst du dafür wiederherstellen. Sind die Regeln für das neue System gedacht, leg oder installier es unter Capas an und bestätige das dort.",
    )}`;
  return null;
}
