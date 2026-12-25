// The company overview's wording: what a problem means and what to do, the
// kinds of record, and how far the first reading is.
import { fill } from "@/components/connections/texts";
import { refusalCode } from "@/lib/data-rights-api";
import type { WorldProblem, WorldSource } from "@/lib/world-api";

type T = (en: string, de: string) => string;

/** What happened and what to do about it. A code this app does not know gets a
 *  general text, never the code itself. */
export function problemText(problem: WorldProblem | string | null, t: T): string {
  switch (problem as WorldProblem | null) {
    case "unknown_connection":
      return t(
        "This connection no longer exists. Connect the system again.",
        "Diese Verbindung gibt es nicht mehr. Verbinde das System neu.",
      );
    case "unknown_login":
      return t(
        "This login no longer exists. Choose another one.",
        "Diesen Zugang gibt es nicht mehr. Wähle einen anderen.",
      );
    case "unknown_source":
      return t(
        "This system is no longer in the company overview. Reload the page.",
        "Dieses System ist nicht mehr in der Firmenübersicht. Lade die Seite neu.",
      );
    case "already_on":
      return t(
        "This system is already in the company overview. You find it under Connections, Organisation.",
        "Dieses System ist schon in der Firmenübersicht. Du findest es unter Verbindungen, Organisation.",
      );
    case "no_map":
      return t(
        "This system cannot be shown in the company overview. You can still use it with your agents.",
        "Dieses System lässt sich nicht in der Firmenübersicht zeigen. Deine Agenten können es trotzdem nutzen.",
      );
    case "personal_login":
      return t(
        "This login belongs to one person. Choose a login of the organisation.",
        "Dieser Zugang gehört einer einzelnen Person. Wähle einen Zugang der Organisation.",
      );
    case "wrong_login":
      return t(
        "This login does not belong to this system. Choose another one.",
        "Dieser Zugang gehört nicht zu diesem System. Wähle einen anderen.",
      );
    case "busy":
      return t(
        "The system has too much to do right now. Try again in a few minutes.",
        "Das System ist gerade überlastet. Versuch es in ein paar Minuten noch einmal.",
      );
    case "no_answer":
      return t(
        "The system did not answer in time. Try again later.",
        "Das System hat nicht rechtzeitig geantwortet. Versuch es später noch einmal.",
      );
    case "not_enabled":
      return t(
        "This system is switched off in oc8. Switch it on under Capas, then try again.",
        "Dieses System ist in oc8 ausgeschaltet. Schalte es unter Capas ein und versuch es dann noch einmal.",
      );
    case "place_changed":
      return t(
        "The login now leads to another address or database. Check it under Connections, then try again.",
        "Der Zugang führt jetzt zu einer anderen Adresse oder Datenbank. Prüf ihn unter Verbindungen und versuch es dann noch einmal.",
      );
    case "unreachable":
      return t(
        "The system cannot be reached. Check that it is running and that the address is right, then try again.",
        "Das System ist nicht erreichbar. Prüf, ob es läuft und ob die Adresse stimmt, und versuch es dann noch einmal.",
      );
    case "update_required":
      return t(
        "This login needs the new version of the capa. Update it under Capas, then try again.",
        "Dieser Zugang braucht die neue Version der Capa. Aktualisiere sie unter Capas und versuch es dann noch einmal.",
      );
    case "kind_not_readable":
      return t(
        "The login may not read these records. To include them, allow it for this login.",
        "Der Zugang darf diese Datensätze nicht lesen. Sollen sie dabei sein, erlaube es für diesen Zugang.",
      );
    case "login_incomplete":
      return t(
        "Something is missing in the login. Complete it under Connections, then try again.",
        "Im Zugang fehlt eine Angabe. Ergänze sie unter Verbindungen und versuch es dann noch einmal.",
      );
    case "login_missing":
      return t(
        "The login was removed. Choose another one, or first add a login of the organisation under Connections.",
        "Der Zugang wurde entfernt. Wähle einen anderen oder lege zuerst unter Verbindungen einen Zugang der Organisation an.",
      );
    case "login_refused":
      return t(
        "The system does not accept the login. Check the username and password under Connections, then try again.",
        "Das System nimmt den Zugang nicht an. Prüf Benutzer und Passwort unter Verbindungen und versuch es dann noch einmal.",
      );
    case "incomplete":
      return t(
        "The system's answer was not complete. Try again later.",
        "Die Antwort des Systems war nicht vollständig. Versuch es später noch einmal.",
      );
    default:
      return t(
        "That did not work. Please try again.",
        "Das hat nicht geklappt. Bitte versuch es noch einmal.",
      );
  }
}

/** Why a request about the overview was refused. */
export const worldErrorText = (error: unknown, t: T) => problemText(refusalCode(error), t);

export function kindLabel(kind: string, t: T): string {
  switch (kind) {
    case "company":
      return t("Companies", "Firmen");
    // A system keeps people and companies in one list.
    case "person":
      return t("People and companies", "Personen und Firmen");
    case "deal":
      return t("Sales opportunities", "Verkaufschancen");
    case "order":
      return t("Orders", "Aufträge");
    case "invoice":
      return t("Invoices", "Rechnungen");
    case "ticket":
      return t("Support tickets", "Support-Tickets");
    case "project":
      return t("Projects", "Projekte");
    case "task":
      return t("Tasks", "Aufgaben");
    case "appointment":
      return t("Appointments", "Termine");
    case "document":
      return t("Documents", "Dokumente");
    case "product":
      return t("Products", "Produkte");
    default:
      return t("Other records", "Weitere Datensätze");
  }
}

const locale = (lang: string) => (lang === "en" ? "en-GB" : lang);

export const formatCount = (count: number, lang: string) =>
  new Intl.NumberFormat(locale(lang)).format(count);

export const formatWhen = (iso: string, lang: string) =>
  new Date(iso).toLocaleString(locale(lang), { dateStyle: "medium", timeStyle: "short" });

/** How far the first reading is, in words. */
export function progressText(source: WorldSource, t: T, lang: string): string {
  const { done, total } = source;
  // The number to come is an estimate: it can be passed.
  if (total !== null && total > 0) {
    return fill(t("{done} of about {total}", "{done} von etwa {total}"), {
      done: formatCount(done, lang),
      total: formatCount(Math.max(done, total), lang),
    });
  }
  if (done > 0) {
    return fill(t("{done} so far", "{done} bisher"), { done: formatCount(done, lang) });
  }
  return t("Nothing has been read yet.", "Es wurde noch nichts gelesen.");
}
