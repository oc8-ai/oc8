// What stands in a row comes from outside: it can neither pretend to be somebody else
// nor turn the words beside it around.
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ children }: { children: React.ReactNode }) => <a href="/x">{children}</a>,
}));

import type { OwnEntry } from "@/lib/world-own-api";
import { OwnRows } from "./own-rows";

const mail = (over: Partial<OwnEntry> = {}): OwnEntry => ({
  id: "m",
  kind: "mail",
  title: "Offer",
  startsAt: "2026-12-27T09:00:00Z",
  endsAt: null,
  allDay: false,
  place: null,
  outgoing: false,
  url: "https://outlook.office.com/m",
  account: "anna@acme.de",
  people: [],
  things: [],
  ...over,
});
const row = (over: Partial<OwnEntry>) => {
  render(<OwnRows entries={[mail(over)]} withThings />);
  return screen.getAllByRole("listitem").at(-1)!;
};
const from = (name: string | null, address: string | null) => ({
  people: [{ name, mail: address, role: "from" as const }],
});

describe("who sent a mail", () => {
  it("is named with the address, whatever the name pretends", () => {
    expect(row(from("chef@acme.de", "x@evil.example"))).toHaveTextContent(
      "From chef@acme.de (x@evil.example)",
    );
  });

  it("is only the address where there is no name, or the same", () => {
    expect(row(from("X@evil.example", "x@evil.example"))).toHaveTextContent(
      /From x@evil\.example$/,
    );
  });

  it("is said to have no known address where that is so", () => {
    expect(row(from("chef@acme.de", null))).toHaveTextContent(
      "From chef@acme.de (address unknown)",
    );
  });

  it("has a long address in short, and whole on focus, hover and for a screen reader", () => {
    const address = `chef.acme.de.${"a".repeat(60)}@evil.example`;
    const inside = within(row(from("Chef", address)));
    const short = inside.getByRole("button", { name: address });
    expect(short).toHaveTextContent(/…@evil\.example/);
    fireEvent.focus(short);
    expect(short).toHaveTextContent(address);
    fireEvent.blur(short);
    expect(short).not.toHaveTextContent(address);
    fireEvent.mouseEnter(short);
    expect(short).toHaveTextContent(address);
  });
});

it("keeps every text from outside to itself, without the signs that turn a line", () => {
  // The first would end the isolation, the second then turn all that follows.
  const turned = (text: string) => `\u2069\u202e${text}\u200f\u061c`;
  const inside = row({
    title: turned("title"),
    place: turned("place"),
    people: [{ name: turned("name"), mail: "x@evil.example", role: "from" }],
    things: [{ refId: "r1", name: turned("thing"), kind: "company" }],
  });
  const alone = [...inside.querySelectorAll("bdi")].map((one) => one.textContent);
  for (const text of ["title", "place", "name", "thing"]) expect(alone).toContain(text);
  expect(inside.textContent).not.toMatch(/[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]/);
});

it.each(
  [..."\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c"].map((sign) => [
    sign.charCodeAt(0).toString(16),
    sign,
  ]),
)("takes U+%s out of a text", (_, sign) => {
  expect(row({ title: `Of${sign}fer` }).querySelector("bdi")?.textContent).toBe("Offer");
});

it("makes a space of line breaks and other control characters, and leaves real names", () => {
  const title = "One\r\ntwo\u0000three\u2028four\u0085five";
  expect(row({ title }).querySelector("bdi")?.textContent).toBe("One two three four five");
  expect(row({ title: "\u05e9\u05dc\u05d5\u05dd" })).toBeInTheDocument();
});

it.each(["", " ", "\u200b\u2060", "\u202e", "\u3164", "\u2800"])(
  "has a word for a subject nobody can see (%j)",
  (title) => {
    row({ title });
    expect(screen.getByRole("link", { name: /\(No subject\)/ })).toBeInTheDocument();
  },
);

it("tells a screen reader whether it is a mail or an appointment", () => {
  render(<OwnRows entries={[mail(), mail({ id: "a", kind: "appointment" })]} />);
  const [first, second] = screen.getAllByRole("listitem");
  expect(within(first).getByText("Mail")).toHaveClass("sr-only");
  expect(within(second).getByText("Appointment")).toHaveClass("sr-only");
});

it("shows the first few people and how many more there are", () => {
  const people = ["Vera", "Tom", "Ida", "Jo"].map((name) => ({
    name,
    mail: `${name}@solar.de`,
    role: "with" as const,
  }));
  expect(row({ kind: "appointment", people })).toHaveTextContent(/With Vera, Tom, Ida \+1$/);
});
