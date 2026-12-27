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

describe("a chat", () => {
  const who = (name: string | null, address: string | null = null) => ({
    name,
    mail: address,
    role: "with" as const,
  });
  const chat = (over: Partial<OwnEntry>) =>
    row({ kind: "chat", title: "", url: "https://teams.microsoft.com/l/chat/1", ...over });

  it("is called one, and not a mail", () => {
    const one = within(chat({ title: "Budget", people: [who("Vera")] }));
    expect(one.getByText("Chat")).toHaveClass("sr-only");
    expect(one.queryByText("Mail")).not.toBeInTheDocument();
    expect(one.getByRole("link", { name: /^Budget/ })).toBeInTheDocument();
  });

  it("has its people beside the topic", () => {
    expect(chat({ title: "Budget", people: [who("Vera"), who("Tom")] })).toHaveTextContent(
      /With Vera, Tom$/,
    );
  });

  it("without a topic goes by its people, who are named once", () => {
    const one = chat({ people: [who("Vera"), who(null, "tom@solar.de")] });
    expect(within(one).getByRole("link", { name: /^Vera, tom@solar\.de/ })).toBeInTheDocument();
    expect(one.textContent?.match(/Vera/g)).toHaveLength(1);
    expect(one).not.toHaveTextContent("With");
  });

  it("of 250 people names a few and says how many more there are", () => {
    const people = Array.from({ length: 250 }, (_, n) => who(`P${n}`, `p${n}@solar.de`));
    expect(chat({ people })).toHaveTextContent(/P0, P1, P2 \+247/);
    expect(chat({ title: "All", people })).toHaveTextContent(/With P0, P1, P2 \+247$/);
  });

  it("puts no button into the link for a long address", () => {
    const address = `${"a".repeat(60)}@evil.example`;
    const link = within(chat({ people: [who(null, address)] })).getByRole("link");
    expect(within(link).queryByRole("button")).not.toBeInTheDocument();
    expect(link).toHaveTextContent(/…@evil\.example/);
  });

  it("with neither has a plain word", () => {
    expect(
      within(chat({ people: [] })).getByRole("link", { name: /^Chat without a topic/ }),
    ).toBeInTheDocument();
  });
});

it("does not take a kind it does not know for a mail", () => {
  const one = within(row({ kind: "call" as never, title: "" }));
  expect(one.queryByText("Mail")).not.toBeInTheDocument();
  expect(one.getByRole("link", { name: /\(No title\)/ })).toBeInTheDocument();
});

it("shows the first few people and how many more there are", () => {
  const people = ["Vera", "Tom", "Ida", "Jo"].map((name) => ({
    name,
    mail: `${name}@solar.de`,
    role: "with" as const,
  }));
  expect(row({ kind: "appointment", people })).toHaveTextContent(/With Vera, Tom, Ida \+1$/);
});
