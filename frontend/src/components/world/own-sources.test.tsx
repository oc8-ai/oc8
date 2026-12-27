// The switches of a person's own calendars and mailboxes on Connections.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, post, toast } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, post },
}));
vi.mock("sonner", () => ({ toast }));

import { ApiError } from "@/lib/api";
import { connectionKeys, type Connection } from "@/lib/connections";
import { LanguageProvider } from "@/lib/i18n";
import { WORLD_MAP } from "@/lib/world-map-api";
import type { OwnSource } from "@/lib/world-own-api";
import { OwnSources } from "./own-sources";

const source = (id: string, over: Partial<OwnSource> = {}): OwnSource => ({
  id,
  feed: "calendar",
  account: "anna@acme.de",
  state: "live",
  problem: null,
  connectionId: "c1",
  integration: "microsoft365",
  readAt: null,
  ...over,
});

let sources: OwnSource[] | Error;
let client: QueryClient;
const reconnect = vi.fn();

beforeEach(() => {
  sources = [];
  client = new QueryClient();
  reconnect.mockReset();
  toast.success.mockReset();
  toast.error.mockReset();
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/me") return { subject: "anna", memberId: "m1" };
    if (path === "/world/own/sources") {
      if (sources instanceof Error) throw sources;
      return sources;
    }
    throw new Error(path);
  });
  post.mockReset().mockImplementation(async (path: string) => {
    const [, id, to] = /sources\/(\w+)\/(on|off)$/.exec(path)!;
    sources = (sources as OwnSource[]).map((one) =>
      one.id === id ? { ...one, state: to === "on" ? "filling" : "off", problem: null } : one,
    );
  });
});

function show(lang: "en" | "de" = "en", connections: Partial<Connection>[] = []) {
  window.localStorage.setItem("oc8-lang", lang);
  return render(
    <QueryClientProvider client={client}>
      <LanguageProvider>
        <OwnSources connections={connections as Connection[]} onReconnect={reconnect} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
}
const settled = () =>
  waitFor(() => expect(get.mock.calls.map(([path]) => path)).toContain("/world/own/sources"));

describe("an account that was connected before", () => {
  it.each([
    [
      "en",
      "Switch on Calendar, Mails (anna@acme.de)",
      "oc8 stores subject, people, time and place, never the text of a mail.",
      "Only you see this",
    ],
    [
      "de",
      "Kalender, Mails (anna@acme.de) einschalten",
      "oc8 speichert Betreff, Personen, Zeit und Ort, nie den Text einer Mail.",
      "Nur für dich",
    ],
  ] as const)("is offered once, with what is stored (%s)", async (lang, button, stored, only) => {
    sources = [
      source("s1", { state: "offered" }),
      source("s2", { state: "offered", feed: "mail" }),
    ];
    show(lang);
    const on = await screen.findByRole("button", { name: button });
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(screen.getByText(stored)).toBeInTheDocument();
    expect(screen.getByText(only)).toBeInTheDocument();
    fireEvent.click(on);
    await waitFor(() => expect(screen.getAllByRole("listitem")).toHaveLength(2));
    expect(post.mock.calls).toEqual([["/world/own/sources/s1/on"], ["/world/own/sources/s2/on"]]);
    await waitFor(() => expect(toast.success).toHaveBeenCalled());
  });

  it("is switched on once, however often it is clicked", async () => {
    sources = [source("s1", { state: "offered" })];
    let done: (v: unknown) => void = () => undefined;
    post.mockReturnValue(new Promise((resolve) => (done = resolve)));
    show();
    const on = await screen.findByRole("button", { name: /Switch on/ });
    fireEvent.click(on);
    fireEvent.click(on);
    await waitFor(() => expect(on).toHaveAttribute("aria-disabled", "true"));
    fireEvent.click(on);
    await act(async () => done(undefined));
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("keeps the focus near when its button goes", async () => {
    sources = [source("s1", { state: "offered" })];
    show();
    const on = await screen.findByRole("button", { name: /Switch on/ });
    on.focus();
    fireEvent.click(on);
    await screen.findByRole("button", { name: /Switch off/ });
    await waitFor(() => expect(screen.getByRole("list")).toHaveFocus());
  });
});

describe("one that is read", () => {
  it("is switched off only after a yes, which says that what was stored goes", async () => {
    sources = [source("s1"), source("s2", { feed: "mail" })];
    show();
    const off = await screen.findByRole("button", { name: "Switch off Mails (anna@acme.de)" });
    fireEvent.click(off);
    const dialog = within(await screen.findByRole("alertdialog"));
    expect(dialog.getByText(/stored of it is deleted/)).toHaveTextContent(
      "What Oscar noted in its memory stays until you delete it: in Oscar, under Notes.",
    );
    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(off);
    fireEvent.click(
      within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Switch off" }),
    );
    expect(
      await screen.findByRole("button", { name: "Switch on Mails (anna@acme.de)" }),
    ).toBeInTheDocument();
    expect(post.mock.calls).toEqual([["/world/own/sources/s2/off"]]);
  });

  it("tells the menu and the entries of the change", async () => {
    sources = [source("s1", { state: "off" })];
    const told = vi.spyOn(client, "invalidateQueries");
    show();
    fireEvent.click(await screen.findByRole("button", { name: /Switch on/ }));
    await waitFor(() => expect(toast.success).toHaveBeenCalled());
    const keys = told.mock.calls.map(([what]) => what?.queryKey);
    expect(keys).toContainEqual([...WORLD_MAP, "m1", "state"]);
    expect(keys).toContainEqual([...WORLD_MAP, "m1", "own"]);
  });

  it("tells them too when its login was removed on the page", async () => {
    sources = [source("s1")];
    show();
    await screen.findByRole("button", { name: /Switch off/ });
    const told = vi.spyOn(client, "invalidateQueries");
    sources = [];
    await act(() => client.invalidateQueries({ queryKey: connectionKeys.all }));
    await waitFor(() =>
      expect(told.mock.calls.map(([what]) => what?.queryKey)).toContainEqual([
        ...WORLD_MAP,
        "m1",
        "state",
      ]),
    );
    expect(screen.queryByRole("list")).not.toBeInTheDocument();
  });
});

describe("a problem", () => {
  const CONNECT = /Connect the account again/;
  const WAIT = /tries again by itself/;

  it.each([
    ["login_refused", "paused", CONNECT],
    ["scope_missing", "paused", /again and agree/],
    ["not_reachable", "live", WAIT],
    ["failed", "filling", WAIT],
    // Of one this page does not know, the state says enough.
    ["something_new", "paused", CONNECT],
    ["something_new", "live", WAIT],
  ] as const)("%s says how to help oneself, never the code", async (problem, state, text) => {
    sources = [source("s1", { state, problem })];
    show();
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(problem);
  });

  it.each([
    ["en", "login_refused", "Connect Calendar (anna@acme.de) again"],
    ["de", "scope_missing", "Kalender (anna@acme.de) erneut verbinden"],
  ] as const)("of a login leads to connecting it again (%s, %s)", async (lang, problem, name) => {
    sources = [source("s1", { state: "paused", problem })];
    show(lang);
    fireEvent.click(await screen.findByRole("button", { name }));
    expect(reconnect.mock.calls).toEqual([["microsoft365", "c1"]]);
    expect(post).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /^Try|versuchen$/ })).not.toBeInTheDocument();
  });

  it.each([
    ["en", "This account has no mailbox.", "Try", "Switch off"],
    ["de", "Dieses Konto hat kein Postfach.", "versuchen", "ausschalten"],
  ] as const)(
    "of an account without a mailbox is told as it is (%s)",
    async (lang, text, again, off) => {
      sources = [source("s1", { state: "paused", problem: "no_mailbox" })];
      show(lang);
      expect(await screen.findByText(text)).toBeInTheDocument();
      const names = screen
        .getAllByRole("button")
        .map((one) => one.getAttribute("aria-label") ?? "");
      expect(names).toHaveLength(2);
      expect(names.some((name) => name.includes(again))).toBe(true);
      expect(names.some((name) => name.includes(off))).toBe(true);
      expect(names.join()).not.toMatch(/Connect|verbinden/);
    },
  );

  it("can be tried again where it is not known what to connect", async () => {
    sources = [source("s1", { state: "paused", problem: "login_refused", integration: null })];
    show();
    fireEvent.click(await screen.findByRole("button", { name: /^Try .* again$/ }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/world/own/sources/s1/on"));
    await waitFor(() => expect(screen.queryByText(CONNECT)).not.toBeInTheDocument());
  });
});

it("says when switching did not work, and keeps the row", async () => {
  sources = [source("s1", { state: "offered" })];
  post.mockRejectedValue(new ApiError("no", 500, {}));
  show();
  fireEvent.click(await screen.findByRole("button", { name: /Switch on/ }));
  await waitFor(() => expect(toast.error).toHaveBeenCalled());
  expect(screen.getByRole("button", { name: /Switch on/ })).toBeInTheDocument();
});

it("shows the next person nothing of the accounts of the one before", async () => {
  sources = [source("s1")];
  show();
  await screen.findByText("anna@acme.de");
  get.mockImplementation(async (path: string) =>
    path === "/me" ? { subject: "ben", memberId: "m2" } : new Promise(() => undefined),
  );
  await act(() => client.refetchQueries({ queryKey: ["auth", "me"] }));
  await waitFor(() => expect(screen.queryByText("anna@acme.de")).not.toBeInTheDocument());
});

it("shows nothing to who has no calendar or mailbox", async () => {
  const { container } = show("en", [{ provider: null, credentialType: "odoo_login" }]);
  await settled();
  await act(async () => undefined);
  expect(container).toBeEmptyDOMElement();
});

it.each([
  ["en", "google", null, /Gmail, POP3, JMAP and CalDAV are not included yet/],
  ["de", null, "mail_account", /Gmail, POP3, JMAP und CalDAV sind noch nicht dabei/],
] as const)(
  "says why a mailbox is not in it (%s)",
  async (lang, provider, credentialType, text) => {
    show(lang, [{ provider, credentialType }]);
    expect(await screen.findByText(text)).toBeInTheDocument();
  },
);

it("can be loaded again after a failure", async () => {
  sources = new ApiError("no", 400, {});
  show();
  const again = await screen.findByRole("button", { name: "Try again" });
  sources = [source("s1")];
  fireEvent.click(again);
  expect(await screen.findByRole("button", { name: /Switch off/ })).toBeInTheDocument();
});
