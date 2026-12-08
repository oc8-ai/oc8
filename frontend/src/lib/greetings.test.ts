import { describe, expect, it } from "vitest";
import { GREETING_LINES, GREETING_TITLES, firstNameOf, pickGreeting } from "./greetings";

// 2026-12-07 is a Monday; local time, as the browser clock is.
const at = (day: number, hour: number) => new Date(2026, 11, day, hour, 0, 0);
const MON = 7;
const WED = 9;
const FRI = 11;
const SAT = 12;

/** Every title a time can produce, by sweeping the random source. */
function allTitles(now: Date, opts: { firstName?: string; lang: "de" | "en" }): Set<string> {
  const seen = new Set<string>();
  for (let i = 0; i < 100; i++) {
    seen.add(pickGreeting(now, { ...opts, random: () => i / 100 }).title);
  }
  return seen;
}

describe("greeting pool", () => {
  it("has at least 40 titles, each in de and en, with at most one exclamation mark", () => {
    expect(GREETING_TITLES.length).toBeGreaterThanOrEqual(40);
    for (const [en, de] of GREETING_TITLES) {
      expect(en.length).toBeGreaterThan(0);
      expect(de.length).toBeGreaterThan(0);
      expect(en.includes("{name}")).toBe(de.includes("{name}"));
    }
    const all = [...GREETING_TITLES, ...GREETING_LINES].flat().join("");
    expect(all.split("!").length - 1).toBeLessThanOrEqual(1);
  });

  it("addresses people with du, never Sie", () => {
    const german = [...GREETING_TITLES, ...GREETING_LINES].map(([, de]) => de).join(" ");
    expect(german).not.toMatch(/\b(Sie|Ihnen|Ihr|Ihre|Ihrem)\b/);
  });

  it("uses the name in roughly a third of the titles", () => {
    const named = GREETING_TITLES.filter(([en]) => en.includes("{name}")).length;
    expect(named / GREETING_TITLES.length).toBeGreaterThan(0.25);
    expect(named / GREETING_TITLES.length).toBeLessThan(0.5);
  });
});

describe("pickGreeting", () => {
  it("picks from the window of the hour", () => {
    const morning = allTitles(at(WED, 8), { lang: "en" });
    const night = allTitles(at(WED, 23), { lang: "en" });
    expect(morning.has("A fresh morning")).toBe(true);
    expect(morning.has("The night is quiet")).toBe(false);
    expect(night.has("The night is quiet")).toBe(true);
    expect(allTitles(at(WED, 3), { lang: "en" }).has("The night is quiet")).toBe(true);
    expect(allTitles(at(WED, 12), { lang: "en" }).has("Halfway through the day")).toBe(true);
    expect(allTitles(at(WED, 15), { lang: "en" }).has("Good afternoon")).toBe(true);
    expect(allTitles(at(WED, 19), { lang: "en" }).has("Good evening")).toBe(true);
  });

  it("switches window on the boundaries", () => {
    expect(allTitles(at(WED, 5), { lang: "en" }).has("A fresh morning")).toBe(true);
    expect(allTitles(at(WED, 11), { lang: "en" }).has("A fresh morning")).toBe(false);
    expect(allTitles(at(WED, 22), { lang: "en" }).has("The night is quiet")).toBe(true);
  });

  it("offers the Monday, Friday and weekend specials in their window", () => {
    expect(allTitles(at(MON, 8), { lang: "en" }).has("New week, fresh start")).toBe(true);
    expect(allTitles(at(MON, 15), { lang: "en" }).has("New week, fresh start")).toBe(false);
    expect(allTitles(at(WED, 8), { lang: "en" }).has("New week, fresh start")).toBe(false);
    expect(allTitles(at(FRI, 15), { lang: "en" }).has("One more push before the weekend")).toBe(
      true,
    );
    expect(allTitles(at(FRI, 9), { lang: "en" }).has("One more push before the weekend")).toBe(
      false,
    );
    expect(allTitles(at(SAT, 9), { lang: "en" }).has("No rush today")).toBe(true);
    expect(allTitles(at(SAT, 20), { lang: "en" }).has("No rush today")).toBe(true);
    expect(allTitles(at(SAT + 1, 13), { lang: "en" }).has("No rush today")).toBe(true);
    expect(allTitles(at(WED, 9), { lang: "en" }).has("No rush today")).toBe(false);
  });

  it("never repeats the previous title", () => {
    const now = at(WED, 8);
    for (const previous of allTitles(now, { lang: "de" })) {
      for (let i = 0; i < 20; i++) {
        const { title } = pickGreeting(now, { lang: "de", previous, random: () => i / 20 });
        expect(title).not.toBe(previous);
      }
    }
  });

  it("works with and without a first name", () => {
    const now = at(WED, 8);
    const withName = allTitles(now, { lang: "de", firstName: "Justin" });
    expect([...withName].some((t) => t.includes("Justin"))).toBe(true);
    for (const t of withName) expect(t).not.toContain("{name}");
    const without = allTitles(now, { lang: "de" });
    expect(without.size).toBeGreaterThan(0);
    for (const t of without) expect(t).not.toMatch(/[{}]|, ?\?/);
  });

  it("answers in the requested language and adds a line", () => {
    const de = pickGreeting(at(WED, 8), { lang: "de", firstName: "Justin", random: () => 0 });
    expect(de.title).toBe("Guten Morgen, Justin");
    expect(de.line).toBe("Was nehmen wir uns heute vor?");
    const en = pickGreeting(at(WED, 8), { lang: "en", firstName: "Justin", random: () => 0 });
    expect(en.title).toBe("Good morning, Justin");
  });
});

describe("name substitution", () => {
  it("inserts the name literally, even with replacement patterns in it", () => {
    const en = pickGreeting(at(WED, 8), { lang: "en", firstName: "A$&B", random: () => 0 });
    expect(en.title).toBe("Good morning, A$&B");
  });
});

describe("firstNameOf", () => {
  it("takes the first word and refuses email addresses", () => {
    expect(firstNameOf("Justin Mester")).toBe("Justin");
    expect(firstNameOf("  Ada ")).toBe("Ada");
    expect(firstNameOf("jm@oc8.ai")).toBeUndefined();
    expect(firstNameOf("")).toBeUndefined();
    expect(firstNameOf(undefined)).toBeUndefined();
  });
});
