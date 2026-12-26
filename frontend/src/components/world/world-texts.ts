// The company overview's wording: what a problem means and what to do, the
// kinds of record, and how far the first reading is.
import { fill } from "@/components/connections/texts";
import { refusalCode } from "@/lib/data-rights-api";
import type { WorldProblem, WorldSource } from "@/lib/world-api";

type T = (en: string, de: string) => string;

/** What happened and what to do about it, without the last step: trying again. */
function whatToDo(problem: WorldProblem | string | null, t: T): string {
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
        "This system is no longer in the company overview. Add it again if it should be there.",
        "Dieses System ist nicht mehr in der Firmenübersicht. Nimm es neu auf, wenn es dort stehen soll.",
      );
    case "already_answered":
      return t(
        "Somebody has already answered this. Look at the system again.",
        "Das hat schon jemand beantwortet. Sieh dir das System noch einmal an.",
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
      return t("The system has too much to do right now.", "Das System ist gerade überlastet.");
    case "no_answer":
      return t(
        "The system did not answer in time.",
        "Das System hat nicht rechtzeitig geantwortet.",
      );
    case "not_enabled":
      return t(
        "This system is switched off in oc8. Switch it on under Capas.",
        "Dieses System ist in oc8 ausgeschaltet. Schalte es unter Capas ein.",
      );
    case "place_changed":
      return t(
        "The login now leads to another address or database. Check it under Connections.",
        "Der Zugang führt jetzt zu einer anderen Adresse oder Datenbank. Prüf ihn unter Verbindungen.",
      );
    case "unreachable":
      return t(
        "The system cannot be reached. Check that it is running and that the address is right.",
        "Das System ist nicht erreichbar. Prüf, ob es läuft und ob die Adresse stimmt.",
      );
    case "update_required":
      return t(
        "This login needs the new version of the capa. Update it under Capas.",
        "Dieser Zugang braucht die neue Version der Capa. Aktualisiere sie unter Capas.",
      );
    case "kind_not_readable":
      return t(
        "The login may not read these records. To include them, allow it in this login under Connections or in the system itself, or ask whoever looks after the system.",
        "Der Zugang darf diese Datensätze nicht lesen. Sollen sie dabei sein, erlaube es in diesem Zugang unter Verbindungen oder im System selbst, oder frag, wer das System betreut.",
      );
    case "login_incomplete":
      return t(
        "Something is missing in the login. Complete it under Connections.",
        "Im Zugang fehlt eine Angabe. Ergänze sie unter Verbindungen.",
      );
    case "login_missing":
      return t(
        "The login was removed. Choose another one, or first add a login of the organisation under Connections.",
        "Der Zugang wurde entfernt. Wähle einen anderen oder lege zuerst unter Verbindungen einen Zugang der Organisation an.",
      );
    case "login_refused":
      return t(
        "The system does not accept the login. Check the username and password under Connections.",
        "Das System nimmt den Zugang nicht an. Prüf Benutzer und Passwort unter Verbindungen.",
      );
    case "incomplete":
      return t(
        "The system's answer was not complete.",
        "Die Antwort des Systems war nicht vollständig.",
      );
    case "many_gone":
      return t(
        "Many records are no longer in {system}. Were they deleted there on purpose?",
        "Viele Datensätze gibt es in {system} nicht mehr. Wurden sie dort absichtlich gelöscht?",
      );
    default:
      return t(
        "That did not work. Please try again.",
        "Das hat nicht geklappt. Bitte versuch es noch einmal.",
      );
  }
}

/** Pass by themselves, or once somebody has done what the text says. */
const LATER: readonly string[] = ["busy", "no_answer", "incomplete"];
const AFTERWARDS: readonly string[] = [
  "not_enabled",
  "place_changed",
  "unreachable",
  "update_required",
  "login_incomplete",
  "login_refused",
];

/** What happened and what to do about it. A code this app does not know gets a
 *  general text, never the code itself. `retries`: oc8 goes on trying, so
 *  nobody has to. */
export function problemText(
  problem: WorldProblem | string | null,
  t: T,
  { system, retries = false }: { system?: string; retries?: boolean } = {},
): string {
  const text = fill(whatToDo(problem, t), { system: system ?? t("the system", "dem System") });
  const later = LATER.includes(problem ?? "");
  if (!later && !AFTERWARDS.includes(problem ?? "")) return text;
  const again = retries
    ? t("oc8 tries again by itself.", "oc8 versucht es von selbst wieder.")
    : later
      ? t("Try again later.", "Versuch es später noch einmal.")
      : t("Then try again.", "Versuch es danach noch einmal.");
  return `${text} ${again}`;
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

/** What the overview starts with, and the order of its kinds. */
const KINDS = [
  "company",
  "person",
  "project",
  "ticket",
  "deal",
  "order",
  "invoice",
  "task",
  "appointment",
  "document",
  "product",
];

export function inOrder(kinds: string[]): string[] {
  const place = (kind: string) => (KINDS.includes(kind) ? KINDS.indexOf(kind) : KINDS.length);
  return [...kinds].sort((a, b) => place(a) - place(b) || a.localeCompare(b));
}

/** Whether records of the kind are open or closed at all. */
export const canBeOpen = (kind: string) => !["company", "person", "product"].includes(kind);

/** Of the records themselves, where a person is one and a company another. */
export const kindsLabel = (kind: string, t: T) =>
  kind === "person" ? t("People", "Personen") : kindLabel(kind, t);

/** One of them. */
export function kindName(kind: string, t: T): string {
  switch (kind) {
    case "company":
      return t("Company", "Unternehmen");
    case "person":
      return t("Person", "Person");
    case "deal":
      return t("Sales opportunity", "Verkaufschance");
    case "order":
      return t("Order", "Auftrag");
    case "invoice":
      return t("Invoice", "Rechnung");
    case "ticket":
      return t("Support ticket", "Support-Ticket");
    case "project":
      return t("Project", "Projekt");
    case "task":
      return t("Task", "Aufgabe");
    case "appointment":
      return t("Appointment", "Termin");
    case "document":
      return t("Document", "Dokument");
    case "product":
      return t("Product", "Produkt");
    default:
      return t("Other record", "Weiterer Datensatz");
  }
}

/** The one sentence for what is hidden and for what is not there: which of the
 *  two it is, is never said. */
export const nothingText = (t: T) =>
  t(
    "I can't find anything about this that you may see.",
    "Dazu finde ich nichts, das du sehen darfst.",
  );

export const silentText = (systems: string[], t: T) =>
  fill(
    t(
      "No answer from {systems}. Something may be missing here.",
      "Keine Antwort von {systems}. Hier kann etwas fehlen.",
    ),
    { systems: systems.join(", ") },
  );

export const ownLoginText = (t: T) =>
  t(
    "This comes from your own login. There may be more than is shown.",
    "Das kommt über deinen eigenen Zugang. Es kann mehr geben, als hier steht.",
  );

export const waitingText = (t: T) =>
  t(
    "Many requests are running right now. This goes on by itself.",
    "Gerade laufen viele Anfragen. Es geht von selbst weiter.",
  );

const locale = (lang: string) => (lang === "en" ? "en-GB" : lang);

export const formatCount = (count: number, lang: string) =>
  new Intl.NumberFormat(locale(lang)).format(count);

export const formatWhen = (iso: string, lang: string) =>
  new Date(iso).toLocaleString(locale(lang), { dateStyle: "medium", timeStyle: "short" });

/** The day, also of a time. One without a time is that day everywhere. */
export const formatDay = (iso: string, lang: string) =>
  new Date(iso).toLocaleDateString(locale(lang), {
    dateStyle: "medium",
    ...(iso.length === 10 ? { timeZone: "UTC" } : {}),
  });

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
