// When an entry is, in words: an all-day one is a day and no moment, so it stays on
// its day in every time zone.
import { afterEach, describe, expect, it } from "vitest";

import type { OwnEntry } from "@/lib/world-own-api";
import { byDay, feedName, isAhead, localIso, peopleOf, shortMail, whenText } from "./own-texts";

const HOME = process.env.TZ;
afterEach(() => {
  process.env.TZ = HOME;
});

const entry = (over: Partial<OwnEntry> = {}): OwnEntry => ({
  id: "e1",
  kind: "appointment",
  title: "Visit",
  startsAt: "2026-12-28T09:00:00Z",
  endsAt: "2026-12-28T10:00:00Z",
  allDay: false,
  place: null,
  outgoing: false,
  url: null,
  account: "anna@acme.de",
  people: [],
  things: [],
  ...over,
});
const allDay = (from: string, after: string | null) =>
  entry({
    allDay: true,
    startsAt: `${from}T00:00:00Z`,
    endsAt: after && `${after}T00:00:00+00:00`,
  });
const en = (text: string) => text;
const de = (_: string, text: string) => text;
/** Which spaces and dashes stand between is up to the browser. */
const plain = (text: string) => text.replace(/\s/g, " ");

describe("an all-day appointment", () => {
  it.each(["America/Los_Angeles", "UTC", "Europe/Berlin", "Pacific/Auckland"])(
    "stays on its day in %s",
    (zone) => {
      process.env.TZ = zone;
      const one = allDay("2026-12-28", "2026-12-29");
      expect([...byDay([one], "2026-12-27").keys()]).toEqual(["2026-12-28"]);
      expect(whenText(one, "2026-12-28", en, "en")).toBe("All day");
      expect(plain(whenText(one, null, en, "en"))).toBe("28 Dec 2026");
    },
  );

  it("over several days says the last of them, not the day after", () => {
    const one = allDay("2026-12-28", "2026-12-31");
    expect(plain(whenText(one, "2026-12-28", en, "en"))).toBe("All day until 30 Dec 2026");
    expect(plain(whenText(one, "2026-12-28", de, "de"))).toBe("Ganztägig bis 30.12.2026");
    expect(plain(whenText(one, null, en, "en"))).toBe("28 Dec 2026 – 30 Dec 2026");
  });

  it("without an end is that one day", () => {
    expect(whenText(allDay("2026-12-28", null), "2026-12-28", en, "en")).toBe("All day");
  });

  it("is ahead until its last day is over where the person is", () => {
    process.env.TZ = "America/Los_Angeles";
    const one = allDay("2026-12-28", "2026-12-29");
    expect(isAhead(one, new Date("2026-12-29T07:59:00Z"))).toBe(true);
    expect(isAhead(one, new Date("2026-12-29T08:00:00Z"))).toBe(false);
  });
});

describe("an appointment with a time", () => {
  it("says its times on its day", () => {
    process.env.TZ = "Europe/Berlin";
    expect(plain(whenText(entry(), "2026-12-28", en, "en"))).toBe("10:00 – 11:00");
    expect(plain(whenText(entry(), null, en, "en"))).toBe("28 Dec 2026, 10:00 – 11:00");
    expect(plain(whenText(entry({ endsAt: null }), "2026-12-28", en, "en"))).toBe("10:00");
  });

  it("over midnight is there once, on the day it starts, and names the other", () => {
    process.env.TZ = "Europe/Berlin";
    const one = entry({ startsAt: "2026-12-28T21:00:00Z", endsAt: "2026-12-29T01:00:00Z" });
    expect([...byDay([one], "2026-12-27").keys()]).toEqual(["2026-12-28"]);
    expect(plain(whenText(one, "2026-12-28", en, "en"))).toBe("22:00 – 29 Dec 2026, 02:00");
  });

  it("that began yesterday is under today, with both its days", () => {
    process.env.TZ = "Europe/Berlin";
    const one = entry({ startsAt: "2026-12-26T21:00:00Z", endsAt: "2026-12-27T01:00:00Z" });
    expect([...byDay([one], "2026-12-27").keys()]).toEqual(["2026-12-27"]);
    expect(plain(whenText(one, "2026-12-27", en, "en"))).toBe(
      "26 Dec 2026, 22:00 – 27 Dec 2026, 02:00",
    );
  });

  it("that ends at midnight does not name the next day", () => {
    process.env.TZ = "UTC";
    const one = entry({ startsAt: "2026-12-28T22:00:00Z", endsAt: "2026-12-29T00:00:00Z" });
    expect(plain(whenText(one, "2026-12-28", en, "en"))).toBe("22:00 – 00:00");
  });
});

it("a day has the all-day ones first, then by time", () => {
  process.env.TZ = "Europe/Berlin";
  const late = entry({ id: "late", startsAt: "2026-12-28T15:00:00Z", endsAt: null });
  const early = entry({ id: "early" });
  const whole = { ...allDay("2026-12-28", "2026-12-29"), id: "whole" };
  const days = byDay([late, early, whole], "2026-12-27");
  expect(days.get("2026-12-28")?.map((one) => one.id)).toEqual(["whole", "early", "late"]);
});

it("a moment is told with the offset of the person's clock", () => {
  process.env.TZ = "Europe/Berlin";
  expect(localIso(new Date("2026-12-26T23:00:00Z"))).toBe("2026-12-27T00:00:00+01:00");
  process.env.TZ = "America/St_Johns";
  expect(localIso(new Date("2026-12-27T03:30:00Z"))).toBe("2026-12-27T00:00:00-03:30");
});

describe("the people", () => {
  const who = (name: string | null, mail: string | null, role: "from" | "to" | "with") => ({
    name,
    mail,
    role,
  });
  const names = (one: OwnEntry) => peopleOf(one).map(({ name, mail }) => name ?? mail);

  it("are who wrote a mail, or whom it went to", () => {
    const people = [who("Vera", "vera@solar.de", "from"), who("Anna", "anna@acme.de", "to")];
    expect(names(entry({ kind: "mail", people }))).toEqual(["Vera"]);
    expect(names(entry({ kind: "mail", people, outgoing: true }))).toEqual(["Anna"]);
  });

  it("are the others of an appointment, each once", () => {
    const people = [
      who("Anna", "Anna@acme.de", "with"),
      who("Vera", "vera@solar.de", "with"),
      who("Vera", "Vera@solar.de", "with"),
      // Another with the same name.
      who("Vera", "vera@moon.de", "with"),
      who("\u200b", "tom@solar.de", "with"),
      who(null, null, "with"),
    ];
    expect(names(entry({ people }))).toEqual(["Vera", "Vera", "tom@solar.de"]);
  });
});

describe("a chat", () => {
  const chat = (over: Partial<OwnEntry> = {}) => entry({ kind: "chat", endsAt: null, ...over });

  it("is with its people, whoever it is said to come from", () => {
    const people = [
      { name: "Vera", mail: null, role: "with" as const },
      { name: "Anna", mail: "anna@acme.de", role: "with" as const },
    ];
    expect(peopleOf(chat({ people })).map(({ name }) => name)).toEqual(["Vera"]);
    expect(peopleOf(chat({ people, outgoing: true }))).toHaveLength(1);
  });

  it("is never ahead, and says when the last message was", () => {
    process.env.TZ = "UTC";
    expect(isAhead(chat(), new Date("2026-12-28T08:00:00Z"))).toBe(false);
    expect(plain(whenText(chat(), null, en, "en"))).toBe("28 Dec 2026, 09:00");
  });
});

it("a feed has its own name, and one that is not known none", () => {
  expect(["calendar", "mail", "teams", "x"].map((feed) => feedName(feed, de))).toEqual([
    "Kalender",
    "Mails",
    "Teams-Chats",
    null,
  ]);
});

describe("a short address", () => {
  it("is whole where it fits", () => {
    expect(shortMail("vera@solar.de")).toBe("vera@solar.de");
  });

  it("keeps the end, which says whose it is", () => {
    expect(shortMail(`chef.acme.de.${"a".repeat(60)}@evil.example`)).toMatch(
      /^chef\.a.*…@evil\.example$/,
    );
    const long = shortMail(`chef@acme.de.${"a".repeat(60)}.evil.example`);
    expect(long).toMatch(/…a+\.evil\.example$/);
    expect(long.length).toBeLessThanOrEqual(41);
  });

  it("shows a sign that would turn it around", () => {
    expect(shortMail("x@\u202eed.emca")).toBe("x@\ufffded.emca");
  });
});

it("an hour over the change of the clock names both clocks", () => {
  process.env.TZ = "Europe/Berlin";
  const one = entry({ startsAt: "2026-10-25T00:30:00Z", endsAt: "2026-10-25T01:30:00Z" });
  const [from, to] = plain(whenText(one, "2026-10-25", en, "en")).split(" – ");
  expect(from).toMatch(/^02:30 \S+/);
  expect(to).toMatch(/^02:30 \S+/);
  expect(from).not.toBe(to);
});
