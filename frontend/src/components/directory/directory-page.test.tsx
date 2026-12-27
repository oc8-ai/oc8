// "Who's who": what everybody sees of a colleague, and beside it what only who manages
// the members sees and does.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { api, toast } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api,
}));
vi.mock("sonner", () => ({ toast }));

import { ApiError } from "@/lib/api";
import type { Colleague, DirectoryEntry, DirectorySource } from "@/lib/directory-api";
import { LanguageProvider } from "@/lib/i18n";
import { DirectoryPage } from "./directory-page";

const colleague = (id: string, over: Partial<Colleague> = {}): Colleague => ({
  id,
  name: `Person ${id}`,
  department: null,
  jobTitle: null,
  ...over,
});
const entry = (id: string, over: Partial<DirectoryEntry> = {}): DirectoryEntry => ({
  ...colleague(id),
  hidden: false,
  source: "hand",
  ...over,
});
const microsoft = (over: Partial<DirectorySource> = {}): DirectorySource => ({
  state: "ready",
  readAt: "2026-12-27T01:14:00Z",
  people: 120,
  found: null,
  ...over,
});
const refused = (status: number, detail: unknown) => new ApiError("no", status, { detail });
const nothing = () => refused(404, { code: "nothing_to_see" });

const HOME = process.env.TZ;
const MANAGER = ["world:view", "member:manage", "member:view"];
let permissions: string[];
let enabled: boolean;
let source: DirectorySource | null;
let members: unknown[] | null;
let people: (asked: URLSearchParams) => unknown;
let entries: (asked: URLSearchParams) => unknown;
let client: QueryClient;

const settings = () => ({ enabled, source });
const page = (items: unknown[], cursor: string | null = null) => ({ items, cursor });
const asked = (path: string) =>
  api.get.mock.calls
    .map(([one]) => new URL(one as string, "http://x"))
    .filter((one) => one.pathname === path);

beforeEach(() => {
  process.env.TZ = "Europe/Berlin";
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-27T08:00:00Z"));
  permissions = ["world:view"];
  enabled = true;
  source = null;
  members = [{ id: "m7", displayName: "Ben Acker" }];
  people = () => page([colleague("a")]);
  entries = () => page([]);
  client = new QueryClient();
  for (const one of [...Object.values(api), ...Object.values(toast)]) one.mockReset();
  api.get.mockImplementation(async (path: string) => {
    const { pathname, searchParams } = new URL(path, "http://x");
    if (pathname === "/me") return { subject: "anna", memberId: "m1" };
    if (pathname === "/governance") return { callerPermissions: permissions };
    if (pathname === "/world/state") {
      const directory = enabled && permissions.includes("world:view");
      return { on: false, own: false, mayCorrect: false, kinds: [], directory };
    }
    if (pathname === "/directory") {
      if (!enabled) throw nothing();
      return people(searchParams);
    }
    if (pathname === "/directory/settings") return settings();
    if (pathname === "/directory/entries") return entries(searchParams);
    if (pathname === "/members") {
      if (!members) throw refused(500, "no");
      return { items: members, totalCount: members.length };
    }
    throw new Error(path);
  });
  api.put.mockImplementation(async (_path: string, body: { enabled: boolean }) => {
    enabled = body.enabled;
    return settings();
  });
});
afterEach(() => {
  vi.useRealTimers();
  process.env.TZ = HOME;
});

function show(lang: "en" | "de" = "en") {
  window.localStorage.setItem("oc8-lang", lang);
  return render(
    <QueryClientProvider client={client}>
      <LanguageProvider>
        <DirectoryPage />
      </LanguageProvider>
    </QueryClientProvider>,
  );
}
const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
const manage = async () => {
  permissions = MANAGER;
  show();
  const tab = await screen.findByRole("tab", { name: "Manage" });
  fireEvent.mouseDown(tab);
  await screen.findByRole("region", { name: "Entries" });
};
const button = (name: string | RegExp) => screen.findByRole("button", { name });

describe("what everybody sees", () => {
  it("is name, department and job title, and nothing where there is none", async () => {
    people = () =>
      page([
        colleague("a", { name: "Vera Sommer", department: "Sales", jobTitle: "Head of sales" }),
        colleague("b", { name: "Tom Ast" }),
      ]);
    show();
    const [vera, tom] = await screen.findAllByRole("listitem");
    expect(vera).toHaveTextContent(/Vera Sommer.*Sales.*Head of sales/);
    expect(tom.textContent).toBe("Tom Ast");
    expect(document.body).not.toHaveTextContent(/unknown|null/i);
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(within(vera).queryByRole("button")).not.toBeInTheDocument();
  });

  it("shows nothing else, whatever an answer holds", async () => {
    people = () =>
      page([{ ...colleague("a"), mail: "vera@acme.de", memberId: "m9", source: "fetched" }]);
    show();
    await screen.findByText("Person a");
    expect(document.body.innerHTML).not.toMatch(/vera@acme|m9|fetched|Microsoft/);
  });

  it("asks for nothing that is only for who manages", async () => {
    show();
    await screen.findByText("Person a");
    expect(api.get).not.toHaveBeenCalledWith("/directory/settings");
    expect(asked("/directory/entries")).toEqual([]);
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    expect(screen.queryByRole("switch")).not.toBeInTheDocument();
  });

  it("is searched once typing has stopped", async () => {
    show();
    await screen.findByText("Person a");
    people = (q) => page(q.get("q") === "vera" ? [colleague("v", { name: "Vera" })] : []);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search colleagues" }), {
      target: { value: "vera" },
    });
    expect(await screen.findByText("Vera")).toBeInTheDocument();
    expect(asked("/directory").at(-1)?.searchParams.get("q")).toBe("vera");
  });

  it.each([
    ["en", "Nobody found."],
    ["de", "Niemand gefunden."],
  ] as const)("says when nobody was found (%s)", async (lang, text) => {
    people = (q) => page(q.has("q") ? [] : [colleague("a")]);
    show(lang);
    await screen.findByText("Person a");
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "xyz" } });
    const told = await screen.findByText(text);
    expect(told.closest("[role=status]")).not.toBeNull();
  });

  it("loads further on request, and the focus goes on", async () => {
    people = (q) =>
      q.get("cursor") === "c1" ? page([colleague("b")]) : page([colleague("a")], "c1");
    show();
    const more = await button("Load more");
    more.focus();
    fireEvent.click(more);
    await screen.findByText("Person b");
    await waitFor(() => expect(screen.getAllByRole("listitem")[1]).toHaveFocus());
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("begins anew when a cursor is no longer taken", async () => {
    let stale = true;
    people = (q) => {
      if (!q.has("cursor")) return page([colleague(stale ? "a" : "z")], stale ? "c1" : null);
      stale = false;
      throw refused(422, { code: "bad_cursor" });
    };
    show();
    fireEvent.click(await button("Load more"));
    expect(await screen.findByText("Person z")).toBeInTheDocument();
  });

  it("can be loaded again after a failure", async () => {
    people = () => {
      throw refused(400, "no");
    };
    show();
    const again = await button("Try again");
    people = () => page([colleague("a")]);
    fireEvent.click(again);
    expect(await screen.findByText("Person a")).toBeInTheDocument();
  });

  it.each([
    ["it is off", ["world:view"], false],
    ["they have no right to it", [], true],
  ] as const)("is nothing, and does not say why, when %s", async (_, may, on) => {
    permissions = [...may];
    enabled = on;
    show();
    expect(
      await screen.findByText("I can't find anything about this that you may see."),
    ).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(/switched|administrator/i);
    expect(asked("/directory")).toEqual([]);
  });

  it("asks for people once, and not to learn whether there is a list", async () => {
    show();
    await screen.findByText("Person a");
    await pass(100);
    expect(asked("/directory")).toHaveLength(1);
    expect(asked("/world/state")).toHaveLength(1);
  });

  it("goes when it is switched off meanwhile", async () => {
    people = (q) => page([colleague(q.get("cursor") ?? "a")], "c1");
    show();
    const more = await button("Load more");
    enabled = false;
    fireEvent.click(more);
    expect(await screen.findByText(/can't find anything/)).toBeInTheDocument();
    expect(screen.queryByText("Person a")).not.toBeInTheDocument();
  });
});

describe("the next person in the tab", () => {
  it("does not get the word that was searched for", async () => {
    show();
    const box = await screen.findByRole("searchbox");
    fireEvent.change(box, { target: { value: "vera" } });
    await waitFor(() => expect(asked("/directory").at(-1)?.searchParams.get("q")).toBe("vera"));
    act(() => client.setQueryData(["auth", "me"], { subject: "ben", memberId: "m2" }));
    await waitFor(() => expect(screen.getByRole("searchbox")).toHaveValue(""));
  });
});

describe("the switch", () => {
  it.each([
    [
      "en",
      "Switch on",
      "Everybody who may see the company overview will then see the name, department and job title of all colleagues, and nothing else.",
    ],
    [
      "de",
      "Einschalten",
      "Alle, die die Firmenübersicht sehen dürfen, sehen dann Name, Abteilung und Position aller Kollegen, sonst nichts.",
    ],
  ] as const)("says before it what everybody will see (%s)", async (lang, name, text) => {
    permissions = MANAGER;
    enabled = false;
    show(lang);
    const on = await button(name);
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(asked("/directory")).toEqual([]);
    fireEvent.click(on);
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith("/directory/settings", { enabled: true }),
    );
    expect(await button(/^(Switch off|Ausschalten)$/)).toBeInTheDocument();
  });

  it.each([
    [
      "en",
      "What was read from Microsoft is deleted. What was typed stays. Hidden people can show again after a change at Microsoft, a restored backup, or switching on or off. Please check the list then.",
    ],
    [
      "de",
      "Was aus Microsoft gelesen wurde, wird gelöscht. Was eingetippt wurde, bleibt. Ausgeblendete Personen können wieder erscheinen: nach einer Änderung bei Microsoft, einer Wiederherstellung aus einer Sicherung oder dem Ein- oder Ausschalten. Bitte prüfe die Liste dann.",
    ],
  ] as const)("goes off only after a yes, which says what stays (%s)", async (lang, text) => {
    permissions = MANAGER;
    show(lang);
    fireEvent.mouseDown(await screen.findByRole("tab", { name: /Manage|Verwalten/ }));
    fireEvent.click(await button(/^(Switch off|Ausschalten)$/));
    const dialog = within(await screen.findByRole("alertdialog"));
    expect(dialog.getByText(new RegExp(text.replaceAll(".", "\\.")))).toBeInTheDocument();
    fireEvent.click(dialog.getByRole("button", { name: /Cancel|Abbrechen/ }));
    await pass(100);
    expect(api.put).not.toHaveBeenCalled();
    fireEvent.click(await button(/^(Switch off|Ausschalten)$/));
    fireEvent.click(
      within(await screen.findByRole("alertdialog")).getByRole("button", {
        name: /Switch off|Ausschalten/,
      }),
    );
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith("/directory/settings", { enabled: false }),
    );
    expect(await button(/^(Switch on|Einschalten)$/)).toBeInTheDocument();
  });

  it("tells when it did not work", async () => {
    permissions = MANAGER;
    enabled = false;
    api.put.mockRejectedValue(refused(500, "no"));
    show();
    fireEvent.click(await button("Switch on"));
    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1));
    expect(await button("Switch on")).toBeInTheDocument();
  });

  it("is all there is for who manages the members but may not see the overview", async () => {
    permissions = ["member:manage"];
    show();
    expect(await button("Switch off")).toBeInTheDocument();
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    expect(asked("/directory")).toEqual([]);
  });

  it("lets entries be typed while it is off", async () => {
    permissions = MANAGER;
    enabled = false;
    entries = () => page([entry("a")]);
    show();
    expect(await screen.findByText("Person a")).toBeInTheDocument();
    expect(await button("Add somebody")).toBeInTheDocument();
  });
});

describe("Microsoft", () => {
  const showSource = async (one: DirectorySource | null, lang: "en" | "de" = "en") => {
    permissions = MANAGER;
    source = one;
    show(lang);
    fireEvent.mouseDown(await screen.findByRole("tab", { name: /Manage|Verwalten/ }));
    return within(await screen.findByRole("region", { name: "Microsoft" }));
  };

  it.each([
    [
      null,
      /no Microsoft login that could read.*or the Microsoft 365 capa is switched off/,
      /keine Microsoft-Anmeldung.*oder die Capa Microsoft 365 ist ausgeschaltet/,
    ],
    [
      microsoft({ state: "not_enabled" }),
      /not read any more: the Microsoft 365 capa is switched off/,
      /nicht mehr gelesen: Die Capa Microsoft 365 ist ausgeschaltet/,
    ],
    [
      microsoft({ state: "waiting", readAt: null, people: 0 }),
      /Not read yet/,
      /Noch nicht gelesen/,
    ],
    [microsoft({ state: "reading" }), /^Being read …$/, /^Wird gelesen …$/],
    [microsoft(), /^120 people$/, /^120 Personen$/],
    [microsoft({ state: "failed" }), /no answer.*tries again by itself/, /keine Antwort.*selbst/],
  ])("has words for %j", async (one, en, de) => {
    const { unmount } = await showSource(one).then((inside) => {
      expect(inside.getByText(en)).toBeInTheDocument();
      return { unmount: () => document.body.replaceChildren() };
    });
    unmount();
    client = new QueryClient();
    expect((await showSource(one, "de")).getByText(de)).toBeInTheDocument();
  });

  it.each([
    [
      "en",
      "Once people were read from Microsoft, the list shows them and the typed entries. Until then it shows everybody in oc8 by name, and the typed entries. Whoever uses oc8 but is missing at Microsoft has to be typed.",
    ],
    [
      "de",
      "Sind Personen aus Microsoft gelesen, zeigt die Liste diese und die eingetippten Einträge. Bis dahin zeigt sie alle in oc8 mit Namen und die eingetippten Einträge. Wer oc8 nutzt, aber bei Microsoft fehlt, muss eingetippt werden.",
    ],
  ] as const)("says who is listed, with a login or without (%s)", async (lang, text) => {
    const inside = await showSource(null, lang);
    expect(inside.getByText(text)).toBeInTheDocument();
    source = microsoft();
    await act(() => client.invalidateQueries({ queryKey: ["directory"] }));
    expect(await inside.findByText(/^120 /)).toBeInTheDocument();
    expect(inside.getByText(text)).toBeInTheDocument();
  });

  it.each([
    [
      "en",
      "Hidden people can show again after a change at Microsoft, a restored backup, or switching on or off. Please check the list then.",
    ],
    [
      "de",
      "Ausgeblendete Personen können wieder erscheinen: nach einer Änderung bei Microsoft, einer Wiederherstellung aus einer Sicherung oder dem Ein- oder Ausschalten. Bitte prüfe die Liste dann.",
    ],
  ] as const)(
    "says before the first reading and later who may show again (%s)",
    async (lang, text) => {
      const inside = await showSource(
        microsoft({ state: "failed", readAt: null, people: 0 }),
        lang,
      );
      expect(inside.getByText(text)).toBeInTheDocument();
      source = microsoft();
      await act(() => client.invalidateQueries({ queryKey: ["directory"] }));
      expect(await inside.findByText(/^120 /)).toBeInTheDocument();
      expect(inside.getByText(text)).toBeInTheDocument();
    },
  );

  it("says from when it is", async () => {
    const inside = await showSource(microsoft());
    expect(inside.getByText("As of 27 Dec 2026, 02:14")).toBeInTheDocument();
  });

  it.each(["en", "de"] as const)("says which right to grant, and where (%s)", async (lang) => {
    const inside = await showSource(microsoft({ state: "needs_consent" }), lang);
    const told = inside.getByRole("status");
    expect(told).toHaveTextContent("User.Read.All");
    expect(told).toHaveTextContent("Microsoft Entra");
    expect(told).toHaveTextContent(
      lang === "en" ? "Application permissions" : "Anwendungsberechtigungen",
    );
    expect(told).toHaveTextContent(
      lang === "en" ? "Grant admin consent" : "Administratorzustimmung erteilen",
    );
    expect(document.body).not.toHaveTextContent("needs_consent");
  });

  it("reads on request, and shows the lists anew once that has ended", async () => {
    const inside = await showSource(microsoft());
    api.post.mockImplementation(async () => {
      source = microsoft({ state: "waiting" });
      return settings();
    });
    const read = inside.getByRole("button", { name: "Read now" });
    read.focus();
    fireEvent.click(read);
    expect(await inside.findByText("It is about to be read again.")).toBeInTheDocument();
    expect(api.post.mock.calls).toEqual([["/directory/read"]]);
    expect(read).toHaveFocus();
    source = microsoft({ state: "reading" });
    await pass(5_100);
    expect(await inside.findByText("Being read …")).toBeInTheDocument();
    fireEvent.click(read);
    expect(api.post).toHaveBeenCalledTimes(1);
    entries = () => page([entry("n", { source: "fetched" })]);
    source = microsoft({ readAt: "2026-12-27T08:00:03Z", people: 121 });
    await pass(5_100);
    expect(await inside.findByText("121 people")).toBeInTheDocument();
    expect(await screen.findByText("Person n")).toBeInTheDocument();
  });

  it.each([
    ["en", "120 people", "It is about to be read again."],
    ["de", "120 Personen", "Gleich wird neu gelesen."],
  ] as const)("says after a press that it is about to begin (%s)", async (lang, known, text) => {
    const inside = await showSource(microsoft(), lang);
    expect(inside.queryByText(text)).not.toBeInTheDocument();
    api.post.mockImplementation(async () => {
      source = microsoft({ state: "waiting" });
      return settings();
    });
    fireEvent.click(inside.getByRole("button", { name: /Read now|Jetzt lesen/ }));
    expect((await inside.findByText(text)).closest("[role=status]")).not.toBeNull();
    expect(inside.getByText(known)).toBeInTheDocument();
  });

  const count = () => api.get.mock.calls.filter(([path]) => path === "/directory/settings").length;

  it("is followed from switching on until it is read, and shows the list anew then", async () => {
    permissions = MANAGER;
    enabled = false;
    source = microsoft({ state: "waiting", readAt: null, people: 0 });
    show();
    fireEvent.click(await button("Switch on"));
    fireEvent.mouseDown(await screen.findByRole("tab", { name: "Manage" }));
    expect(await screen.findByText(/^Not read yet/)).toBeInTheDocument();
    // The scheduler may take a while to come by.
    await pass(20_000);
    entries = () => page([entry("n", { source: "fetched" })]);
    source = microsoft({ readAt: "2026-12-27T08:00:20Z", people: 1 });
    await pass(5_100);
    expect(await screen.findByText("1 person")).toBeInTheDocument();
    expect(await screen.findByText("Person n")).toBeInTheDocument();
    const before = count();
    await pass(50_000);
    expect(count()).toBe(before);
  });

  describe("that nothing ever reads", () => {
    const never = microsoft({ state: "waiting", readAt: null, people: 0 });
    const STOPPED = "Nothing was read yet, and this page has stopped looking.";
    const minutes = (n: number) => pass(n * 60_000);

    it("is asked for less often after two minutes, and not at all after ten", async () => {
      await showSource(never);
      let before = count();
      await minutes(1.9);
      expect(count() - before).toBeGreaterThanOrEqual(20);
      await minutes(0.5);
      before = count();
      await minutes(5);
      expect(count() - before).toBeGreaterThanOrEqual(9);
      expect(count() - before).toBeLessThanOrEqual(11);
      expect(screen.queryByText(STOPPED)).not.toBeInTheDocument();
      await minutes(4);
      expect(screen.getByText(STOPPED).closest("[role=status]")).not.toBeNull();
      expect(screen.queryByText(/begins by itself/)).not.toBeInTheDocument();
      before = count();
      await minutes(30);
      expect(count()).toBe(before);
    });

    it("can be looked for again, and is followed from the start then", async () => {
      const inside = await showSource(never);
      await minutes(11);
      const again = inside.getByRole("button", { name: "Look again" });
      again.focus();
      const before = count();
      fireEvent.click(again);
      expect(await inside.findByText(/^Not read yet/)).toBeInTheDocument();
      expect(inside.queryByRole("button", { name: "Look again" })).not.toBeInTheDocument();
      expect(document.body).not.toHaveFocus();
      expect(api.post).not.toHaveBeenCalled();
      await waitFor(() => expect(count()).toBe(before + 1));
      source = microsoft();
      await pass(5_100);
      expect(await inside.findByText("120 people")).toBeInTheDocument();
    });

    it("is followed from the start after Read now too", async () => {
      const inside = await showSource(never);
      await minutes(11);
      api.post.mockImplementation(async () => settings());
      fireEvent.click(inside.getByRole("button", { name: "Read now" }));
      await waitFor(() => expect(inside.queryByText(STOPPED)).not.toBeInTheDocument());
      const before = count();
      await pass(11_000);
      expect(count() - before).toBeGreaterThanOrEqual(2);
    });

    it("is said in German too, and with people from before", async () => {
      const inside = await showSource(microsoft({ state: "waiting" }), "de");
      await minutes(11);
      expect(
        inside.getByText("Es wurde noch nicht neu gelesen, und diese Seite sieht nicht mehr nach."),
      ).toBeInTheDocument();
      expect(inside.getByText("120 Personen")).toBeInTheDocument();
      expect(inside.getByRole("button", { name: "Noch einmal nachsehen" })).toBeInTheDocument();
    });
  });

  it("is not asked for while the page is hidden", async () => {
    await showSource(microsoft({ state: "waiting" }));
    const seen = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    try {
      act(() => void window.dispatchEvent(new Event("visibilitychange")));
      const before = count();
      await pass(50_000);
      expect(count()).toBe(before);
      seen.mockReturnValue("visible");
      act(() => void window.dispatchEvent(new Event("visibilitychange")));
      await pass(5_100);
      expect(count()).toBeGreaterThan(before);
    } finally {
      seen.mockRestore();
      act(() => void window.dispatchEvent(new Event("visibilitychange")));
    }
  });

  it("does not ask all the time once it is read", async () => {
    await showSource(microsoft());
    const before = count();
    await pass(50_000);
    expect(count() - before).toBeLessThanOrEqual(1);
  });

  it.each([
    [
      "en",
      "The last reading found only 40 people, 120 are known. So nothing was changed.",
      /whoever is missing there goes from here/,
      "Take over 40 people",
    ],
    [
      "de",
      "Das letzte Lesen ergab nur 40 Personen, bekannt sind 120. Deshalb wurde nichts geändert.",
      /verschwindet hier, wer dort fehlt/,
      "40 Personen übernehmen",
    ],
  ] as const)("asks with both numbers before most go (%s)", async (lang, text, does, name) => {
    const inside = await showSource(microsoft({ state: "asks", found: 40 }), lang);
    expect(inside.getByText(text)).toBeInTheDocument();
    expect(inside.getByText(does)).toBeInTheDocument();
    api.post.mockImplementation(async () => {
      source = microsoft({ state: "waiting" });
      return settings();
    });
    fireEvent.click(inside.getByRole("button", { name }));
    await waitFor(() =>
      expect(api.post.mock.calls).toEqual([["/directory/accept", { found: 40 }]]),
    );
    await waitFor(() => expect(inside.queryByRole("button", { name })).not.toBeInTheDocument());
    expect(document.body).not.toHaveFocus();
  });

  it.each([
    ["en", "Nothing was read yet: the Microsoft 365 capa is switched off."],
    ["de", "Es wurde noch nichts gelesen: Die Capa Microsoft 365 ist ausgeschaltet."],
  ] as const)("says that nothing was read before the capa was off (%s)", async (lang, text) => {
    const never = microsoft({ state: "not_enabled", readAt: null, people: 0 });
    const inside = await showSource(never, lang);
    expect(inside.getByRole("status")).toHaveTextContent(text);
    expect(inside.getByRole("status")).not.toHaveTextContent(/any more|last|nicht mehr|zuletzt/);
  });

  it("offers nothing that would be refused while the capa is switched off", async () => {
    const inside = await showSource(microsoft({ state: "not_enabled" }));
    expect(inside.getByText("120 people")).toBeInTheDocument();
    expect(inside.getByText("As of 27 Dec 2026, 02:14")).toBeInTheDocument();
    expect(inside.queryByRole("button", { name: /Read now|Take over/ })).not.toBeInTheDocument();
    const before = count();
    await pass(120_000);
    expect(count()).toBe(before);
  });

  it.each([
    ["en", /found nobody.*switch “Who's who” off/],
    ["de", /niemanden ergeben.*schalte „Wer ist wer“ aus/],
  ] as const)("does not offer to take over nobody (%s)", async (lang, text) => {
    const inside = await showSource(microsoft({ state: "asks", found: 0 }), lang);
    expect(inside.getByRole("status")).toHaveTextContent(text);
    expect(inside.queryByRole("button", { name: /Take over|übernehmen/ })).not.toBeInTheDocument();
    expect(inside.getByRole("button", { name: /Read now|Jetzt lesen/ })).toBeInTheDocument();
  });

  it("counts one person as one", async () => {
    const inside = await showSource(microsoft({ state: "asks", found: 1 }));
    expect(inside.getByText(/found only 1 person, 120 are known/)).toBeInTheDocument();
    expect(inside.getByRole("button", { name: "Take over 1 person" })).toBeInTheDocument();
  });

  it("shows how it stands when there is nothing to take over any more", async () => {
    const inside = await showSource(microsoft({ state: "asks", found: 40 }));
    api.post.mockRejectedValue(refused(409, { code: "nothing_to_accept" }));
    source = microsoft();
    fireEvent.click(inside.getByRole("button", { name: "Take over 40 people" }));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "This has changed meanwhile. Here you see how it is now.",
      ),
    );
    expect(await inside.findByText("120 people")).toBeInTheDocument();
  });

  it.each([
    ["en", "As long as nobody comes from Microsoft, everybody with access to oc8 is listed too."],
    ["de", "Solange niemand aus Microsoft kommt, stehen auch alle mit Zugang zu oc8 in der Liste."],
  ] as const)("is told of before switching on without a login (%s)", async (lang, text) => {
    permissions = MANAGER;
    enabled = false;
    show(lang);
    await button(/^(Switch on|Einschalten)$/);
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(screen.queryByText(/also reads|liest die Kollegen/)).not.toBeInTheDocument();
  });

  it.each([
    [
      "en",
      "Until people were read from Microsoft, everybody with access to oc8 is listed by name.",
    ],
    [
      "de",
      "Bis Personen aus Microsoft gelesen sind, stehen alle mit Zugang zu oc8 mit Namen in der Liste.",
    ],
  ] as const)("is told of before switching on with a login (%s)", async (lang, text) => {
    permissions = MANAGER;
    enabled = false;
    source = microsoft({ state: "waiting", readAt: null, people: 0 });
    show(lang);
    await button(/^(Switch on|Einschalten)$/);
    expect(screen.getByText(/also reads|liest die Kollegen/)).toHaveTextContent(text);
  });

  it("is not there while the directory is off", async () => {
    permissions = MANAGER;
    enabled = false;
    source = microsoft({ state: "waiting", readAt: null, people: 0 });
    show();
    await button("Switch on");
    expect(screen.queryByRole("region", { name: "Microsoft" })).not.toBeInTheDocument();
    expect(screen.getByText(/also reads your colleagues from Microsoft/)).toBeInTheDocument();
    expect(
      screen.getByText(
        "Hidden people can show again after a change at Microsoft, a restored backup, or switching on or off. Please check the list then.",
      ),
    ).toBeInTheDocument();
  });
});

describe("the entries", () => {
  it("say where they come from and who is hidden, and only a typed one can be changed", async () => {
    entries = () =>
      page([
        entry("typed", { department: "Sales" }),
        entry("read", { source: "fetched" }),
        entry("gone", { source: "fetched", hidden: true, name: null }),
      ]);
    await manage();
    const [typed, read, gone] = await screen.findAllByRole("listitem");
    expect(typed).toHaveTextContent(/Person typed.*Sales.*Typed/);
    expect(within(typed).getByRole("button", { name: "Change Person typed" })).toBeInTheDocument();
    expect(within(typed).getByRole("button", { name: "Delete Person typed" })).toBeInTheDocument();
    expect(read).toHaveTextContent("From Microsoft");
    expect(within(read).getAllByRole("button")).toHaveLength(1);
    expect(gone).toHaveTextContent(/^Hidden person, name not keptShow again$/);
  });

  it("are hidden as a whole person: the lists are read anew", async () => {
    entries = () => page([entry("a"), entry("b", { source: "fetched" })]);
    await manage();
    expect(
      screen.getByText(
        "Hiding takes out the whole person, as far as oc8 knows which entries are theirs. To hide somebody who is listed without an entry, add one, choose who it is in oc8, and hide it.",
      ),
    ).toBeInTheDocument();
    const hide = await button("Hide Person b");
    api.patch.mockImplementation(async () => {
      // Of one person: the server says so of both.
      entries = () =>
        page([entry("a", { hidden: true }), entry("b", { source: "fetched", hidden: true })]);
      return entry("b", { source: "fetched", hidden: true });
    });
    hide.focus();
    fireEvent.click(hide);
    expect(await button("Show Person a again")).toBeInTheDocument();
    expect(api.patch.mock.calls).toEqual([["/directory/entries/b", { hidden: true }]]);
    expect(await button("Show Person b again")).toHaveFocus();
    api.patch.mockClear();
    fireEvent.click(await button("Show Person b again"));
    await waitFor(() =>
      expect(api.patch.mock.calls).toEqual([["/directory/entries/b", { hidden: false }]]),
    );
    people = () => page([colleague("shown")]);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Colleagues" }));
    expect(await screen.findByText("Person shown")).toBeInTheDocument();
  });

  it("are hidden once, however fast it is clicked", async () => {
    entries = () => page([entry("a")]);
    await manage();
    const hide = await button("Hide Person a");
    api.patch.mockResolvedValue(entry("a", { hidden: true }));
    act(() => {
      hide.click();
      hide.click();
    });
    await pass(100);
    expect(api.patch).toHaveBeenCalledTimes(1);
  });

  it("are deleted only after a yes, and the focus stays near", async () => {
    entries = () => page([entry("a")]);
    await manage();
    fireEvent.click(await button("Delete Person a"));
    fireEvent.click(
      within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Cancel" }),
    );
    await pass(100);
    expect(api.delete).not.toHaveBeenCalled();
    fireEvent.click(await button("Delete Person a"));
    api.delete.mockImplementation(async () => void (entries = () => page([])));
    fireEvent.click(
      within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Delete" }),
    );
    await waitFor(() => expect(api.delete).toHaveBeenCalledWith("/directory/entries/a"));
    await waitFor(() => expect(screen.queryByText("Person a")).not.toBeInTheDocument());
    expect(await button("Add somebody")).toHaveFocus();
  });

  it("tell when one can only be hidden", async () => {
    entries = () => page([entry("a")]);
    await manage();
    fireEvent.click(await button("Delete Person a"));
    api.delete.mockRejectedValue(refused(409, { code: "fetched" }));
    fireEvent.click(
      within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Delete" }),
    );
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "This entry comes from Microsoft. Here it can only be hidden.",
      ),
    );
  });
});

describe("only the hidden ones", () => {
  const all = [entry("a"), entry("b"), entry("h", { hidden: true })];
  const filtered = (q: URLSearchParams) =>
    page(all.filter((one) => q.get("hidden") !== "true" || one.hidden));

  it("are listed by choice, and all of them again", async () => {
    entries = filtered;
    await manage();
    await screen.findByText("Person a");
    expect(asked("/directory/entries")[0].searchParams.has("hidden")).toBe(false);
    expect(await button("All")).toHaveAttribute("aria-pressed", "true");
    const hidden = await button("Hidden");
    expect(hidden).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(hidden);
    await waitFor(() => expect(screen.queryByText("Person a")).not.toBeInTheDocument());
    expect(await screen.findByText("Person h")).toBeInTheDocument();
    expect(hidden).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(await button("All"));
    expect(await screen.findByText("Person a")).toBeInTheDocument();
  });

  it("keep the word, and begin without the cursor of the other list", async () => {
    entries = (q) => (q.has("cursor") ? page([entry("z")]) : page([entry("a")], "c1"));
    await manage();
    fireEvent.change(await screen.findByRole("searchbox", { name: "Search entries" }), {
      target: { value: "per" },
    });
    await waitFor(() =>
      expect(asked("/directory/entries").at(-1)?.searchParams.get("q")).toBe("per"),
    );
    fireEvent.click(await button("Load more"));
    await screen.findByText("Person z");
    entries = (q) => (q.has("cursor") ? page([entry("y")]) : page([entry("h")], "c2"));
    fireEvent.click(await button("Hidden"));
    await screen.findByText("Person h");
    const first = asked("/directory/entries").at(-1)!.searchParams;
    expect([first.get("hidden"), first.get("q"), first.get("cursor")]).toEqual([
      "true",
      "per",
      null,
    ]);
    fireEvent.click(await button("Load more"));
    await screen.findByText("Person y");
    const next = asked("/directory/entries").at(-1)!.searchParams;
    expect([next.get("hidden"), next.get("cursor")]).toEqual(["true", "c2"]);
  });

  it.each([
    ["en", "Hidden", "Nobody is hidden."],
    ["de", "Ausgeblendet", "Niemand ist ausgeblendet."],
  ] as const)("may be none (%s)", async (lang, name, text) => {
    permissions = MANAGER;
    show(lang);
    fireEvent.mouseDown(await screen.findByRole("tab", { name: /Manage|Verwalten/ }));
    fireEvent.click(await button(name));
    expect((await screen.findByText(text)).closest("[role=status]")).not.toBeNull();
  });

  it("go from the list once shown again, and the focus stays near", async () => {
    let shown = false;
    entries = (q) => (shown && q.get("hidden") ? page([]) : filtered(q));
    await manage();
    fireEvent.click(await button("Hidden"));
    api.patch.mockImplementation(async () => {
      shown = true;
      return entry("h");
    });
    const again = await button("Show Person h again");
    await waitFor(() => expect(screen.queryByText("Person a")).not.toBeInTheDocument());
    again.focus();
    fireEvent.click(again);
    expect(await screen.findByText("Nobody is hidden.")).toBeInTheDocument();
    expect(await button("Add somebody")).toHaveFocus();
  });

  it("give way to all when somebody is added, who would not be seen else", async () => {
    entries = filtered;
    await manage();
    fireEvent.click(await button("Hidden"));
    fireEvent.click(await button("Add somebody"));
    fireEvent.click(await button("Cancel"));
    expect(await button("All")).toHaveAttribute("aria-pressed", "true");
  });

  it.each([true, false])(
    "are one press away from the sentence that asks to check (on: %s)",
    async (on) => {
      permissions = MANAGER;
      enabled = on;
      source = on ? microsoft() : microsoft({ state: "waiting", readAt: null, people: 0 });
      entries = filtered;
      show();
      if (on) fireEvent.mouseDown(await screen.findByRole("tab", { name: "Manage" }));
      fireEvent.click(await button("See who is hidden"));
      const hidden = await button("Hidden");
      expect(hidden).toHaveAttribute("aria-pressed", "true");
      expect(hidden).toHaveFocus();
      expect(await screen.findByText("Person h")).toBeInTheDocument();
    },
  );
});

describe("a change whose outcome is not known", () => {
  const LOST = [
    ["a lost connection", new TypeError("Failed to fetch")],
    ["a 500", refused(500, "no")],
  ] as const;
  const UNKNOWN =
    "It is not known whether that worked. Please look in the list how the entry stands now.";

  it.each(LOST)("says so of Hide and of Show again after %s", async (_, error) => {
    entries = () => page([entry("a"), entry("b", { hidden: true })]);
    await manage();
    api.patch.mockRejectedValue(error);
    for (const [at, name] of ["Hide Person a", "Show Person b again"].entries()) {
      await waitFor(async () =>
        expect(await button(name)).toHaveAttribute("aria-disabled", "false"),
      );
      const before = asked("/directory/entries").length;
      fireEvent.click(await button(name));
      await waitFor(() => expect(toast.warning).toHaveBeenCalledTimes(at + 1));
      expect(asked("/directory/entries").length).toBeGreaterThan(before);
    }
    expect(toast.warning.mock.calls).toEqual([[UNKNOWN], [UNKNOWN]]);
    expect(toast.error).not.toHaveBeenCalled();
  });

  it.each(LOST)("says so of Delete after %s", async (_, error) => {
    entries = () => page([entry("a")]);
    await manage();
    fireEvent.click(await button("Delete Person a"));
    api.delete.mockRejectedValue(error);
    fireEvent.click(
      within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Delete" }),
    );
    await waitFor(() => expect(toast.warning.mock.calls).toEqual([[UNKNOWN]]));
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("is said in German too, and a refusal is one", async () => {
    permissions = MANAGER;
    entries = () => page([entry("a")]);
    show("de");
    fireEvent.mouseDown(await screen.findByRole("tab", { name: "Verwalten" }));
    api.patch.mockRejectedValueOnce(refused(502, "no"));
    fireEvent.click(await button("Person a ausblenden"));
    await waitFor(() =>
      expect(toast.warning.mock.calls).toEqual([
        [
          "Es ist nicht bekannt, ob das geklappt hat. Bitte sieh in der Liste nach, wie der Eintrag jetzt steht.",
        ],
      ]),
    );
    await waitFor(async () =>
      expect(await button("Person a ausblenden")).toHaveAttribute("aria-disabled", "false"),
    );
    api.patch.mockRejectedValueOnce(refused(404, { code: "nothing_to_see" }));
    fireEvent.click(await button("Person a ausblenden"));
    await waitFor(() =>
      expect(toast.error.mock.calls).toEqual([["Diesen Eintrag gibt es nicht mehr."]]),
    );
    expect(toast.warning).toHaveBeenCalledTimes(1);
  });
});

describe("somebody hidden", () => {
  it.each([
    ["hand", "en", /^Hidden person, name not keptShow again$/, "Show the hidden person again"],
    ["fetched", "en", /^Hidden person, name not keptShow again$/, "Show the hidden person again"],
    [
      "hand",
      "de",
      /^Ausgeblendete Person, Name nicht gespeichertWieder zeigen$/,
      "Ausgeblendete Person wieder zeigen",
    ],
  ] as const)("without a name can only be shown again (%s, %s)", async (from, lang, text, name) => {
    permissions = MANAGER;
    entries = () => page([entry("x", { source: from, hidden: true, name: null })]);
    show(lang);
    fireEvent.mouseDown(await screen.findByRole("tab", { name: /Manage|Verwalten/ }));
    const row = await screen.findByRole("listitem");
    expect(row).toHaveTextContent(text);
    expect(within(row).getAllByRole("button")).toHaveLength(1);
    fireEvent.click(within(row).getByRole("button", { name }));
    await waitFor(() =>
      expect(api.patch.mock.calls).toEqual([["/directory/entries/x", { hidden: false }]]),
    );
  });

  it.each([
    [
      true,
      "en",
      "The name is not kept. The person stays hidden as far as oc8 knows them by their Microsoft ID or their oc8 account. If you want them back in the list, show them again first.",
    ],
    [
      true,
      "de",
      "Der Name wird nicht gespeichert. Die Person bleibt ausgeblendet, soweit oc8 sie über ihre Microsoft-Kennung oder ihr oc8-Konto kennt. Soll sie wieder in der Liste stehen, zeig sie zuerst wieder.",
    ],
    [
      false,
      "en",
      "This deletes only the typed entry. Whoever was read from Microsoft is still listed. As long as nobody comes from Microsoft, everybody with access to oc8 is listed too.",
    ],
  ] as const)("is told of before deleting (hidden: %s, %s)", async (hidden, lang, text) => {
    permissions = MANAGER;
    entries = () => page([entry("a", { hidden })]);
    show(lang);
    fireEvent.mouseDown(await screen.findByRole("tab", { name: /Manage|Verwalten/ }));
    fireEvent.click(await button(/^(Delete Person a|Person a löschen)$/));
    expect(within(await screen.findByRole("alertdialog")).getByText(text)).toBeInTheDocument();
  });

  it("is not in a list from before, not even while the new one is on its way", async () => {
    entries = () => page([entry("a")]);
    permissions = MANAGER;
    show();
    // Seen in the list for everybody first.
    await screen.findByText("Person a");
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Manage" }));
    fireEvent.click(await button("Hide Person a"));
    await waitFor(() => expect(api.patch).toHaveBeenCalled());
    await pass(100);
    people = () => new Promise(() => {});
    const before = asked("/directory").length;
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Colleagues" }));
    await waitFor(() => expect(asked("/directory").length).toBeGreaterThan(before));
    expect(screen.queryByText("Person a")).not.toBeInTheDocument();
  });
});

describe("while a change is on its way", () => {
  /** Hides Person a, which ends only with what is returned. */
  const hiding = async () => {
    entries = () => page([entry("a"), entry("b")]);
    await manage();
    let end = () => {};
    api.patch.mockImplementation(() => new Promise<void>((done) => (end = done)));
    fireEvent.click(await button("Hide Person a"));
    await waitFor(() => expect(api.patch).toHaveBeenCalledTimes(1));
    return () => act(async () => end());
  };

  it("no other can be begun on a row", async () => {
    const end = await hiding();
    for (const name of ["Add somebody", "Change Person b", "Delete Person b", "Hide Person b"]) {
      const one = await button(name);
      expect(one).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(one);
    }
    await pass(100);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(api.patch).toHaveBeenCalledTimes(1);
    await end();
    await waitFor(async () =>
      expect(await button("Delete Person b")).toHaveAttribute("aria-disabled", "false"),
    );
  });

  it("a typed entry is saved once, however fast it is pressed", async () => {
    await manage();
    fireEvent.click(await button("Add somebody"));
    fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "Vera" } });
    api.post.mockResolvedValue(entry("v"));
    const save = await button("Save");
    act(() => {
      save.click();
      save.click();
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(api.post).toHaveBeenCalledTimes(1);
  });

  describe("the window", () => {
    const saving = async () => {
      await manage();
      const end = { done: () => {}, fail: (_: unknown) => {} };
      api.post.mockImplementation(
        () => new Promise<void>((done, fail) => Object.assign(end, { done, fail })),
      );
      fireEvent.click(await button("Add somebody"));
      fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "Vera" } });
      fireEvent.click(await button("Save"));
      await waitFor(() => expect(api.post).toHaveBeenCalled());
      return end;
    };
    const unknown =
      "It is not known whether the entry was saved. Please look in the list whether it is there.";

    it("invites nobody to save a new entry twice, and leads to the list", async () => {
      const { fail } = await saving();
      await act(async () => fail(refused(500, "no")));
      expect(await screen.findByRole("alert")).toHaveTextContent(unknown);
      expect(screen.getByLabelText("Name")).toHaveValue("Vera");
      expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
      fireEvent.submit(screen.getByLabelText("Name"));
      await pass(100);
      expect(api.post).toHaveBeenCalledTimes(1);
      const look = await button("Look in the list");
      expect(look).toHaveFocus();
      fireEvent.click(look);
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      expect(toast.warning).not.toHaveBeenCalled();
    });

    it.each(["Cancel", "Escape"])("can be closed by %s, and says what is not known", async (by) => {
      await saving();
      entries = () => page([entry("v", { name: "Vera" })]);
      if (by === "Cancel") fireEvent.click(await button("Cancel"));
      else fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      expect(toast.warning.mock.calls).toEqual([[unknown]]);
      // The list is read anew though the save has not ended.
      expect(await screen.findByText("Vera")).toBeInTheDocument();
    });

    it("tells afterwards that it was refused after all", async () => {
      const { fail } = await saving();
      fireEvent.click(await button("Cancel"));
      await act(async () => fail(refused(409, { code: "member_has_entry" })));
      await waitFor(() =>
        expect(toast.error.mock.calls).toEqual([["The entry for Vera was not saved."]]),
      );
      expect(toast.warning).toHaveBeenCalledTimes(1);
    });

    it.each([
      ["a lost connection", new TypeError("Failed to fetch")],
      ["a 504", refused(504, "no")],
      ["a 500", refused(500, "no")],
    ])("does not say that nothing was saved after %s", async (_, error) => {
      const { fail } = await saving();
      fireEvent.click(await button("Cancel"));
      await act(async () => fail(error));
      await waitFor(() => expect(toast.warning.mock.calls).toEqual([[unknown], [unknown]]));
      expect(toast.error).not.toHaveBeenCalled();
    });

    it("leaves no way to type the entry a second time meanwhile", async () => {
      const { done } = await saving();
      fireEvent.click(await button("Cancel"));
      const add = await button("Add somebody");
      expect(add).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(add);
      await pass(100);
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      await act(async () => done());
      await waitFor(() => expect(add).toHaveAttribute("aria-disabled", "false"));
      fireEvent.click(add);
      expect(await screen.findByRole("dialog")).toBeInTheDocument();
    });

    it("keeps Save where a refusal says that nothing was saved", async () => {
      const { fail } = await saving();
      await act(async () => fail(refused(403, "no")));
      expect(await screen.findByRole("alert")).toHaveTextContent(/did not work/);
      expect(await button("Save")).toHaveAttribute("aria-disabled", "false");
    });

    it("lets a change be saved again: that makes no second entry", async () => {
      entries = () => page([entry("a")]);
      await manage();
      fireEvent.click(await button("Change Person a"));
      fireEvent.change(await screen.findByLabelText("Department"), { target: { value: "Sales" } });
      api.patch.mockRejectedValueOnce(refused(500, "no"));
      fireEvent.click(await button("Save"));
      expect(await screen.findByRole("alert")).toHaveTextContent(/not known whether the change/);
      api.patch.mockResolvedValue(entry("a"));
      fireEvent.click(await button("Save"));
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      expect(api.patch).toHaveBeenCalledTimes(2);
    });

    it("has words of its own for a change", async () => {
      entries = () => page([entry("a")]);
      await manage();
      let fail = (_: unknown) => {};
      api.patch.mockImplementation(() => new Promise((_, no) => (fail = no)));
      fireEvent.click(await button("Change Person a"));
      fireEvent.change(await screen.findByLabelText("Department"), { target: { value: "Sales" } });
      fireEvent.click(await button("Save"));
      await waitFor(() => expect(api.patch).toHaveBeenCalled());
      fireEvent.click(await button("Cancel"));
      expect(toast.warning.mock.calls).toEqual([
        [
          "It is not known whether the change was saved. Please look in the list whether the change is there.",
        ],
      ]);
      await act(async () => fail(refused(409, { code: "fetched" })));
      await waitFor(() =>
        expect(toast.error.mock.calls).toEqual([["The change to Person a was not saved."]]),
      );
    });
  });
});

describe("the focus goes back to the button", () => {
  it.each(["Add somebody", "Change Person a", "Delete Person a", "Switch off"])(
    "%s, after Cancel",
    async (name) => {
      entries = () => page([entry("a")]);
      await manage();
      const pressed = await button(name);
      pressed.focus();
      fireEvent.click(pressed);
      fireEvent.click(await button("Cancel"));
      await waitFor(() => expect(screen.queryByText("Cancel")).not.toBeInTheDocument());
      await pass(100);
      expect(pressed).toHaveFocus();
    },
  );

  it("that opened the window, after Save", async () => {
    entries = () => page([entry("a")]);
    await manage();
    const pressed = await button("Change Person a");
    pressed.focus();
    fireEvent.click(pressed);
    fireEvent.change(await screen.findByLabelText("Department"), { target: { value: "Sales" } });
    fireEvent.click(await button("Save"));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await pass(100);
    expect(pressed).toHaveFocus();
  });
});

describe("typing an entry", () => {
  const field = (name: string | RegExp) => screen.findByLabelText(name);
  const type = async (name: string, value: string) =>
    fireEvent.change(await field(name), { target: { value } });
  const save = async () => fireEvent.click(await button("Save"));
  const opened = async () => {
    await manage();
    fireEvent.click(await button("Add somebody"));
    return screen.findByRole("dialog");
  };

  it("sends what was typed, and knows no address", async () => {
    const dialog = await opened();
    expect(dialog).not.toHaveTextContent(/mail|address/i);
    expect(within(dialog).getAllByRole("textbox")).toHaveLength(3);
    await type("Name", "Vera Sommer");
    await type("Department", "Sales");
    await waitFor(() =>
      expect(within(dialog).getByRole("option", { name: "Ben Acker" })).toBeInTheDocument(),
    );
    await type("In oc8", "m7");
    api.post.mockImplementation(async () => {
      entries = () => page([entry("v", { name: "Vera Sommer" })]);
      return entry("v");
    });
    await save();
    await waitFor(() =>
      expect(api.post.mock.calls).toEqual([
        [
          "/directory/entries",
          {
            name: "Vera Sommer",
            department: "Sales",
            jobTitle: null,
            memberId: "m7",
          },
        ],
      ]),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(await screen.findByText("Vera Sommer")).toBeInTheDocument();
  });

  it("needs a name, and asks nobody without one", async () => {
    await opened();
    await save();
    const name = await field("Name");
    expect(name).toHaveAccessibleDescription("Please type a name.");
    expect(name).toBeInvalid();
    expect(name).toHaveFocus();
    expect(api.post).not.toHaveBeenCalled();
  });

  it.each([
    ["name", "value_error", "Name", /No email address here/],
    ["department", "value_error", "Department", /No email address here/],
    ["jobTitle", "value_error", "Job title", /No email address here/],
    ["job_title", "string_too_long", "Job title", /too long/],
  ])("says beside %s what is wrong (%s)", async (where, kind, label, text) => {
    await opened();
    await type("Name", "Vera");
    await type("Department", "Sales");
    api.post.mockRejectedValue(
      refused(422, [{ loc: ["body", where], type: kind, msg: "raw words", input: "x" }]),
    );
    await save();
    const wrong = await field(label);
    await waitFor(() => expect(wrong).toBeInvalid());
    expect(wrong).toHaveAccessibleDescription(text);
    expect(wrong).toHaveFocus();
    expect(document.body).not.toHaveTextContent("raw words");
    // What was typed is still there, and the sentence goes once it is changed.
    expect(await field("Name")).toHaveValue("Vera");
    fireEvent.change(wrong, { target: { value: "y" } });
    expect(wrong).not.toHaveAttribute("aria-invalid");
  });

  it.each([
    ["en", "This person has an entry already."],
    ["de", "Diese Person hat schon einen Eintrag."],
  ] as const)("says beside the choice that they have an entry already (%s)", async (lang, text) => {
    permissions = MANAGER;
    show(lang);
    fireEvent.mouseDown(await screen.findByRole("tab", { name: /Manage|Verwalten/ }));
    fireEvent.click(await button(/^(Add somebody|Person eintragen)$/));
    await type("Name", "Vera");
    api.post.mockRejectedValue(refused(409, { code: "member_has_entry" }));
    fireEvent.click(await button(/^(Save|Speichern)$/));
    await waitFor(async () => expect(await field("In oc8")).toHaveAccessibleDescription(text));
    expect(await field("In oc8")).toHaveFocus();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("tells members of the same name apart, and has a word for one without a name", async () => {
    members = [
      { id: "m1", displayName: "Ben Acker", email: "ben@acme.de" },
      { id: "m2", displayName: "Ben Acker", email: "b.acker@acme.de" },
      { id: "m3", displayName: "Ida Berg", email: "ida@acme.de" },
      { id: "m4", displayName: "", subject: "u-4" },
    ];
    const dialog = await opened();
    await within(dialog).findByRole("option", { name: "Ida Berg" });
    expect(
      within(dialog)
        .getAllByRole("option")
        .map((one) => one.textContent),
    ).toEqual([
      "Nobody",
      "Ben Acker (ben@acme.de)",
      "Ben Acker (b.acker@acme.de)",
      "Ida Berg",
      "u-4",
    ]);
  });

  it("says that the members could not be loaded", async () => {
    members = null;
    await opened();
    await pass(10_000);
    expect(await field("In oc8")).toHaveAccessibleDescription(/could not be loaded/);
  });

  it("says beside the choice that this member is gone", async () => {
    await opened();
    await type("Name", "Vera");
    api.post.mockRejectedValue(refused(422, { code: "unknown_member" }));
    await save();
    await waitFor(async () =>
      expect(await field("In oc8")).toHaveAccessibleDescription(/no longer in oc8/),
    );
  });

  it("says in the window when it failed for another reason", async () => {
    await opened();
    await type("Name", "Vera");
    api.post.mockRejectedValue(refused(403, "raw words"));
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(/did not work/);
    expect(document.body).not.toHaveTextContent("raw words");
  });

  it("changes only what was changed", async () => {
    entries = () => page([entry("a", { department: "Sales", jobTitle: "Driver" })]);
    await manage();
    fireEvent.click(await button("Change Person a"));
    expect(await field("Department")).toHaveValue("Sales");
    expect(await field("In oc8")).toHaveDisplayValue("Leave as it is");
    await type("Department", "");
    api.patch.mockResolvedValue(entry("a"));
    await save();
    await waitFor(() =>
      expect(api.patch.mock.calls).toEqual([["/directory/entries/a", { department: null }]]),
    );
  });

  it("can take the link to a member away", async () => {
    entries = () => page([entry("a")]);
    await manage();
    fireEvent.click(await button("Change Person a"));
    fireEvent.change(await field("In oc8"), { target: { value: "none" } });
    api.patch.mockResolvedValue(entry("a"));
    await save();
    await waitFor(() =>
      expect(api.patch.mock.calls).toEqual([["/directory/entries/a", { memberId: null }]]),
    );
  });

  it("leaves the choice of a member out for who may not list them", async () => {
    permissions = ["world:view", "member:manage"];
    show();
    fireEvent.mouseDown(await screen.findByRole("tab", { name: "Manage" }));
    fireEvent.click(await button("Add somebody"));
    await field("Name");
    expect(screen.getByText(/^Hiding takes out/)).toHaveTextContent(
      /Somebody listed without an entry can only be hidden by who may also see the users\.$/,
    );
    expect(document.body).not.toHaveTextContent(/choose/i);
    expect(screen.queryByLabelText("In oc8")).not.toBeInTheDocument();
    expect(asked("/members")).toEqual([]);
  });
});
