// When and with whom: the wording of a person's own appointments, mails and
// chats.
import { fill } from "@/components/connections/texts";
import type { OwnEntry, OwnKind, OwnPerson, OwnSource } from "@/lib/world-own-api";
import { OWN_FEEDS, helpFor } from "@/lib/world-own-api";
import { formatDay, formatTime, formatWhen, locale } from "./world-texts";

type T = (en: string, de: string) => string;

const two = (n: number) => String(n).padStart(2, "0");

/** The day it is on the person's clock then, as `2026-12-28`. */
export const localDay = (at: Date) =>
  `${at.getFullYear()}-${two(at.getMonth() + 1)}-${two(at.getDate())}`;

/** The moment a day begins on the person's clock, or one `plus` days later. */
export function midnight(day: string, plus = 0): Date {
  const [year, month, date] = day.split("-").map(Number);
  return new Date(year, month - 1, date + plus);
}

/** A moment with the offset of the person's clock, by which the server knows their day. */
export function localIso(at: Date): string {
  const ahead = -at.getTimezoneOffset();
  const zone = `${two(Math.floor(Math.abs(ahead) / 60))}:${two(Math.abs(ahead) % 60)}`;
  const clock = [at.getHours(), at.getMinutes(), at.getSeconds()].map(two).join(":");
  return `${localDay(at)}T${clock}${ahead < 0 ? "-" : "+"}${zone}`;
}

/** The day an all-day appointment says, whatever the clock here makes of it. */
const saidDay = (iso: string) => new Date(iso).toISOString().slice(0, 10);

/** On the person's clock: of an all-day one its days begin and end here. */
const startOf = ({ allDay, startsAt }: OwnEntry) =>
  allDay ? midnight(saidDay(startsAt)) : new Date(startsAt);

function endOf(entry: OwnEntry): Date {
  const start = startOf(entry);
  const { allDay, endsAt } = entry;
  if (!allDay) return endsAt === null ? start : new Date(endsAt);
  const next = midnight(localDay(start), 1);
  const end = endsAt === null ? next : midnight(saidDay(endsAt));
  return end > next ? end : next;
}

/** An appointment that is not over yet. */
export const isAhead = (entry: OwnEntry, now: Date) =>
  entry.kind === "appointment" && (endOf(entry) > now || startOf(entry) >= now);

export const bySoonest = (entries: OwnEntry[]) =>
  [...entries].sort(
    (a, b) => startOf(a).getTime() - startOf(b).getTime() || Number(b.allDay) - Number(a.allDay),
  );

/** Each once: on the day it begins, or under `today` if that was before. */
export function byDay(entries: OwnEntry[], today: string): Map<string, OwnEntry[]> {
  const days = new Map<string, OwnEntry[]>();
  for (const one of bySoonest(entries)) {
    const begins = localDay(startOf(one));
    const day = begins < today ? today : begins;
    days.set(day, [...(days.get(day) ?? []), one]);
  }
  for (const some of days.values()) some.sort((a, b) => Number(b.allDay) - Number(a.allDay));
  return days;
}

export function dayName(day: string, today: string, t: T, lang: string): string {
  if (day === today) return t("Today", "Heute");
  if (day === localDay(midnight(today, 1))) return t("Tomorrow", "Morgen");
  return midnight(day).toLocaleDateString(locale(lang), {
    weekday: "long",
    day: "numeric",
    month: "long",
  });
}

/** `under`: the day it stands under, which is not said again. */
export function whenText(entry: OwnEntry, under: string | null, t: T, lang: string): string {
  const start = startOf(entry);
  const end = endOf(entry);
  const first = localDay(start);
  // What ends at midnight ends that day, not on the next.
  const last = end > start ? localDay(new Date(end.getTime() - 1)) : first;
  if (entry.allDay) {
    if (first === under) {
      return last === first
        ? t("All day", "Ganztägig")
        : fill(t("All day until {day}", "Ganztägig bis {day}"), { day: formatDay(last, lang) });
    }
    return last === first
      ? formatDay(first, lang)
      : `${formatDay(first, lang)} – ${formatDay(last, lang)}`;
  }
  // An hour that is there twice needs its clock named.
  const turned = last === first && start.getTimezoneOffset() !== end.getTimezoneOffset();
  const time = (at: Date) =>
    at.toLocaleTimeString(locale(lang), {
      hour: "2-digit",
      minute: "2-digit",
      ...(turned ? { timeZoneName: "short" } : {}),
    });
  const full = (at: Date) => formatWhen(at.toISOString(), lang);
  const from = first === under ? time(start) : full(start);
  if (end <= start) return from;
  return `${from} – ${last === first ? time(end) : full(end)}`;
}

/** Something of it can be seen: a text can be made of signs that show nothing. */
export const isVisible = (text: string | null): text is string =>
  !!text && /[^\s\p{Default_Ignorable_Code_Point}\p{Cc}\u2800]/u.test(text);

/** In one line, and without the signs that turn the direction of a text: one of them could
 *  end the place it is kept to, and the next turn the words beside it. */
export const plainText = (text: string) =>
  text
    .replace(/[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]/g, "")
    .replace(/[\p{Cc}\u2028\u2029]+/gu, " ");

/** An address with the signs shown that would hide or turn a part of it. */
export const wholeMail = (mail: string) =>
  mail.replace(/[\p{Default_Ignorable_Code_Point}\p{Cc}]/gu, "\ufffd");

const LOCAL = 12;
const DOMAIN = 28;

/** The end of an address says whose it is, so that is what stays of a long one. */
export function shortMail(mail: string): string {
  const whole = wholeMail(mail);
  if (whole.length <= LOCAL + DOMAIN) return whole;
  const at = whole.lastIndexOf("@");
  const [local, domain] = [whole.slice(0, Math.max(at, 0)), whole.slice(at + 1)];
  const before = local.length > LOCAL ? `${local.slice(0, LOCAL - 2)}…` : local;
  const after = domain.length > DOMAIN ? `…${domain.slice(1 - DOMAIN)}` : domain;
  return `${before}@${after}`;
}

/** Whom the mail went to or came from; who else is at an appointment or in a chat. */
export function roleOf({ kind, outgoing }: OwnEntry): OwnPerson["role"] {
  switch (kind) {
    case "mail":
      return outgoing ? "to" : "from";
    case "appointment":
    case "chat":
      return "with";
    default:
      // One that only a newer server knows.
      kind satisfies never;
      return "with";
  }
}

/** Those of that role, each once. A name that cannot be seen is none. */
export function peopleOf(entry: OwnEntry): OwnPerson[] {
  const role = roleOf(entry);
  const own = entry.account.toLowerCase();
  const found = new Map<string, OwnPerson>();
  for (const one of entry.people) {
    const mail = isVisible(one.mail) ? one.mail : null;
    const name = isVisible(one.name) ? one.name.trim() : null;
    if (!name && !mail) continue;
    if (role === "with" ? mail?.toLowerCase() === own : one.role !== role) continue;
    const key = (mail ?? name ?? "").toLowerCase();
    if (!found.has(key)) found.set(key, { name, mail, role: one.role });
  }
  return [...found.values()];
}

/** What is said wherever the person's own part is. */
export const onlyYouText = (t: T) => t("Only you see this", "Nur für dich");

/** Beside the name of who shared a sentence: out of what, and never which one. */
export function sharedFromText(kind: OwnKind, t: T): string {
  switch (kind) {
    case "appointment":
      return t("from an appointment of their own", "aus einem eigenen Termin");
    case "mail":
      return t("from a mail of their own", "aus einer eigenen Mail");
    case "chat":
      return t("from a chat of their own", "aus einem eigenen Chat");
    default:
      // One that only a newer server knows.
      kind satisfies never;
      return t("from something of their own", "aus etwas Eigenem");
  }
}

export const sharedByMeTitle = (t: T) => t("What you have shared", "Was du geteilt hast");

/** Who wrote it, where there is a name to show. */
export const writerName = (name: string | null | undefined, t: T) =>
  isVisible(name ?? null) ? name! : t("Somebody", "Jemand");

export const notReachedText = (t: T) =>
  t(
    "It does not reach what was read or made of it before, an agent that is working right now, and older backups.",
    "Das erreicht nicht: was vorher schon gelesen oder daraus gemacht wurde, einen Agenten, der gerade arbeitet, und ältere Sicherungen.",
  );

/** What is asked before a shared sentence is taken back. */
export const takeBackQuestion = (t: T) => ({
  title: t("Take back what you shared?", "Zurücknehmen, was du geteilt hast?"),
  description: `${goneForAllText(t)} ${notReachedText(t)}`,
  confirmLabel: t("Take back", "Zurücknehmen"),
  cancelLabel: t("Cancel", "Abbrechen"),
});
export const goneForAllText = (t: T) =>
  t("It is then gone for everybody.", "Es ist dann für alle weg.");

export function feedName(feed: string, t: T): string | null {
  const kind = OWN_FEEDS[feed];
  switch (kind) {
    case "appointment":
      return t("Calendar", "Kalender");
    case "mail":
      return t("Mails", "Mails");
    case "chat":
      return t("Teams chats", "Teams-Chats");
    default:
      kind satisfies undefined;
      return null;
  }
}

/** `button`: the way to connect again stands beside it. */
export function ownProblemText(source: OwnSource, button: boolean, t: T): string {
  const help = helpFor(source);
  if (help === "wait") {
    return t(
      "There is no answer right now. oc8 tries again by itself.",
      "Gerade kommt keine Antwort. oc8 versucht es von selbst wieder.",
    );
  }
  if (help === "agree") {
    return t(
      "oc8 may not read this yet. Connect the account again and agree when you are asked.",
      "oc8 darf das noch nicht lesen. Verbinde das Konto noch einmal und stimme dabei zu.",
    );
  }
  if (source.problem === "no_service") {
    return t("This account has no Teams chats.", "Dieses Konto hat keine Teams-Chats.");
  }
  if (help === "none") {
    return t("This account has no mailbox.", "Dieses Konto hat kein Postfach.");
  }
  return button
    ? t(
        "oc8 cannot read this right now. Connect the account again.",
        "oc8 kann das gerade nicht lesen. Verbinde das Konto noch einmal.",
      )
    : t(
        "oc8 cannot read this right now. Connect the account again with “New connection”.",
        "oc8 kann das gerade nicht lesen. Verbinde das Konto über „Neue Verbindung“ noch einmal.",
      );
}

/** Not a problem: nobody has to give this permission. */
export const signInForChatsText = (t: T) =>
  t("Sign in again to add your chats.", "Melde dich noch einmal an, um deine Chats hinzuzufügen.");

/** From when the chats are, of several accounts the oldest. The day is said unless it is
 *  `today`. */
export function asOfText(sources: OwnSource[], today: string, t: T, lang: string): string | null {
  const [oldest] = sources.flatMap(({ readAt }) => readAt ?? []).sort();
  if (oldest === undefined) return null;
  const isToday = localDay(new Date(oldest)) === today;
  const time = isToday ? formatTime(Date.parse(oldest), lang) : formatWhen(oldest, lang);
  return fill(t("As of {time}", "Stand: {time}"), { time });
}

/** Beside what is deleted with an account: Oscar's private notes are not. */
export const notesStayText = (t: T) =>
  t(
    "What Oscar noted in its memory stays until you delete it: in Oscar, under Notes.",
    "Was Oscar sich in seinem Gedächtnis notiert hat, bleibt, bis du es löschst: bei Oscar unter „Notizen“.",
  );

export const tooBroadText = (t: T) =>
  t(
    "That was too much to search through at once. Please narrow it down.",
    "Das war auf einmal zu viel zum Durchsuchen. Bitte grenze es ein.",
  );
