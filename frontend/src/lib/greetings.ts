// The greeting on an empty Copilot chat: a short, warm title that fits the
// time of day ("Guten Morgen, Justin") and a quiet line under it. Pure data
// plus a pure picker; the clock and the randomness come in as arguments so
// the component can pick on the client only (see copilot-greeting.tsx).
//
// The strings live here as (en, de) pairs rather than `t(...)` call sites:
// `npm run i18n:template` only scans `t("...", "...")` calls, and the picker
// chooses the language itself, so none of this belongs in the catalog.

export type GreetingLang = "de" | "en";
type Window = "morning" | "midday" | "afternoon" | "evening" | "night";
type Special = "mondayMorning" | "fridayAfternoon" | "weekend";
type Pair = readonly [en: string, de: string];

/** `{name}` in either text marks a title that needs the person's first name. */
const TITLES: Record<Window | Special, readonly Pair[]> = {
  morning: [
    ["Good morning, {name}", "Guten Morgen, {name}"],
    ["Coffee first, {name}?", "Erst mal einen Kaffee, {name}?"],
    ["Ready when you are, {name}", "Bereit, wenn du es bist, {name}"],
    ["A fresh morning", "Ein frischer Morgen"],
    ["Morning. Where shall we start?", "Morgen. Womit fangen wir an?"],
    ["Time for coffee and oc8?", "Zeit für Kaffee und oc8?"],
    ["Good morning", "Guten Morgen"],
    ["The day is still all yours", "Der Tag gehört noch dir"],
  ],
  midday: [
    ["Good day, {name}", "Guten Tag, {name}"],
    ["Any lunch plans, {name}?", "Schon Mittagspläne, {name}?"],
    ["Hello, {name}", "Hallo, {name}"],
    ["Halfway through the day", "Halbzeit für heute"],
    ["A quiet moment at noon", "Ein ruhiger Moment zur Mittagszeit"],
  ],
  afternoon: [
    ["Good afternoon, {name}", "Schönen Nachmittag, {name}"],
    ["How is your day going, {name}?", "Wie läuft dein Tag, {name}?"],
    ["Time for a tea break?", "Zeit für eine Teepause?"],
    ["Still plenty of day left", "Der Tag ist noch lang"],
    ["Good afternoon", "Guten Tag"],
    ["A steady afternoon", "Ein ruhiger Nachmittag"],
  ],
  evening: [
    ["Good evening, {name}", "Guten Abend, {name}"],
    ["Winding down, {name}?", "Schon Feierabend in Sicht, {name}?"],
    ["A calm evening", "Ein ruhiger Abend"],
    ["Good evening", "Guten Abend"],
    ["Let's close the open threads", "Lass uns noch offene Punkte abschließen"],
    ["Still something on your mind?", "Beschäftigt dich noch etwas?"],
  ],
  night: [
    ["Still up, {name}?", "Noch wach, {name}?"],
    ["Late thoughts, {name}?", "Nächtliche Gedanken, {name}?"],
    ["The night is quiet", "Die Nacht ist ruhig"],
    ["Burning the midnight oil?", "Noch ein bisschen Nachtschicht?"],
    ["Hello, night owl", "Hallo, Nachteule"],
    ["Sleep can wait a little", "Der Schlaf kann kurz warten"],
  ],
  mondayMorning: [
    ["A new week, {name}", "Eine neue Woche, {name}"],
    ["Monday morning. Gently does it", "Montagmorgen. Immer mit der Ruhe"],
    ["New week, fresh start", "Neue Woche, frischer Start"],
  ],
  fridayAfternoon: [
    ["Almost the weekend, {name}", "Fast Wochenende, {name}"],
    ["Friday afternoon. Nearly there", "Freitagnachmittag. Fast geschafft"],
    ["One more push before the weekend", "Noch ein Endspurt vor dem Wochenende"],
  ],
  weekend: [
    ["Enjoying the weekend, {name}?", "Genießt du das Wochenende, {name}?"],
    ["Weekend mode, {name}", "Wochenend-Modus, {name}"],
    ["A relaxed weekend", "Ein entspanntes Wochenende"],
    ["Working on a weekend? I'm here", "Auch am Wochenende dabei? Ich bin da"],
    ["No rush today", "Heute keine Eile"],
  ],
};

/** The quiet line under the title; any of them fits any hour. */
const LINES: readonly Pair[] = [
  ["What shall we take on today?", "Was nehmen wir uns heute vor?"],
  ["What can I take off your plate?", "Was kann ich dir abnehmen?"],
  ["What is on your mind?", "Was beschäftigt dich?"],
  ["Tell me what to keep an eye on.", "Sag mir, was ich im Blick behalten soll."],
  ["Where shall we start?", "Womit fangen wir an?"],
  ["How can I help?", "Wie kann ich helfen?"],
];

/** All title pairs, for tests and tooling. */
export const GREETING_TITLES: readonly Pair[] = Object.values(TITLES).flat();
export const GREETING_LINES = LINES;

function timeWindow(hour: number): Window {
  if (hour >= 5 && hour < 11) return "morning";
  if (hour >= 11 && hour < 14) return "midday";
  if (hour >= 14 && hour < 18) return "afternoon";
  if (hour >= 18 && hour < 22) return "evening";
  return "night";
}

/** The first word of a display name, or undefined when it does not look like a
 *  name (empty, or an email address). */
export function firstNameOf(displayName?: string | null): string | undefined {
  const word = displayName?.trim().split(/\s+/)[0];
  if (!word || word.includes("@")) return undefined;
  return word;
}

export function pickGreeting(
  now: Date,
  opts: {
    firstName?: string;
    lang: GreetingLang;
    previous?: string;
    random?: () => number;
  },
): { title: string; line: string } {
  const random = opts.random ?? Math.random;
  const index = opts.lang === "de" ? 1 : 0;
  const name = opts.firstName?.trim() || undefined;
  const hour = now.getHours();
  const day = now.getDay(); // 0 Sunday .. 6 Saturday
  const window = timeWindow(hour);

  const pairs: Pair[] = [...TITLES[window]];
  if (day === 1 && window === "morning") pairs.push(...TITLES.mondayMorning);
  if (day === 5 && window === "afternoon") pairs.push(...TITLES.fridayAfternoon);
  if (day === 0 || day === 6) pairs.push(...TITLES.weekend);

  const render = (text: string) => (name ? text.replace("{name}", () => name) : text);
  // A title that needs a name is never picked without one.
  let titles = pairs.map((p) => p[index]).filter((text) => name || !text.includes("{name}"));
  const fresh = titles.filter((text) => render(text) !== opts.previous);
  if (fresh.length > 0) titles = fresh;

  const title = render(titles[Math.floor(random() * titles.length)] ?? "");
  const line = LINES[Math.floor(random() * LINES.length)]?.[index] ?? "";
  return { title, line };
}
