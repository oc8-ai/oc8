// When and with whom: the wording of a person's own appointments and mails.
import { fill } from "@/components/connections/texts";
import type { OwnEntry, OwnSource } from "@/lib/world-own-api";
import { OWN_FEEDS, helpFor } from "@/lib/world-own-api";
import { formatDay, formatWhen, locale } from "./world-texts";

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
  const time = (at: Date) => at.toLocaleTimeString(locale(lang), { timeStyle: "short" });
  const full = (at: Date) => formatWhen(at.toISOString(), lang);
  const from = first === under ? time(start) : full(start);
  if (end <= start) return from;
  return `${from} – ${last === first ? time(end) : full(end)}`;
}

const FEW_PEOPLE = 3;

/** Who wrote a mail or whom it went to; who else is at an appointment. */
export function peopleText(entry: OwnEntry, t: T): string | null {
  const { kind, outgoing, account } = entry;
  const role = kind === "appointment" ? null : outgoing ? "to" : "from";
  const names = entry.people
    .filter((one) =>
      role === null ? one.mail?.toLowerCase() !== account.toLowerCase() : one.role === role,
    )
    .map((one) => one.name || one.mail)
    .filter((name): name is string => !!name);
  const all = [...new Set(names)];
  if (all.length === 0) return null;
  const more = all.length - FEW_PEOPLE;
  const people = all.slice(0, FEW_PEOPLE).join(", ") + (more > 0 ? ` +${more}` : "");
  const text =
    role === null
      ? t("With {people}", "Mit {people}")
      : role === "to"
        ? t("To {people}", "An {people}")
        : t("From {people}", "Von {people}");
  return fill(text, { people });
}

/** What is said wherever the person's own part is. */
export const onlyYouText = (t: T) => t("Only you see this", "Nur für dich");

export function feedName(feed: string, t: T): string | null {
  switch (OWN_FEEDS[feed]) {
    case "appointment":
      return t("Calendar", "Kalender");
    case "mail":
      return t("Mails", "Mails");
    default:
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
