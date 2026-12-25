import { readFileSync } from "node:fs";
import { join } from "node:path";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, post, patch, remove, may } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  remove: vi.fn(),
  may: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, post, patch, delete: remove },
}));
vi.mock("@/lib/governance-hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/governance-hooks")>()),
  useMay: () => may,
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => <a href={to}>{children}</a>,
}));

import { toast } from "sonner";
import { LanguageProvider } from "@/lib/i18n";
import { ApiError } from "@/lib/api";
import { WORLD_PROBLEMS, refreshEvery, type WorldSource } from "@/lib/world-api";
import { WorldSources } from "./world-source-card";
import { problemText, progressText } from "./world-texts";

const en = (text: string) => text;
const de = (_: string, text: string) => text;

const source = (over: Partial<WorldSource> = {}): WorldSource => ({
  id: "s1",
  connectionId: "conn-1",
  name: "erp",
  credentialId: "cred-1",
  oauthConnectionId: null,
  login: "ERP reader",
  state: "filling",
  problem: null,
  done: 1200,
  total: 4000,
  updatedAt: null,
  ...over,
});

const login = (id: string, accountLabel: string) => ({
  id,
  kind: "credential",
  integration: "erp_capa",
  accountLabel,
});

const preview = (elsewhere: boolean) => ({
  areas: [
    {
      area: "sales",
      kinds: [{ entity: "x", kind: "order", fields: [], count: 3, problem: null }],
      departments: [],
    },
  ],
  nameShared: false,
  elsewhere,
});

let shared: boolean;
let sources: WorldSource[];
let logins: unknown[];
let released: unknown[];

beforeEach(() => {
  window.localStorage.removeItem("oc8-lang");
  shared = false;
  sources = [source()];
  logins = [login("cred-1", "ERP reader"), { ...login("cred-9", "Bot"), integration: "chat_capa" }];
  released = [{ id: "d1", name: "Sales", areas: ["contacts"] }];
  may.mockReset().mockReturnValue(true);
  for (const call of [post, patch, remove]) call.mockReset().mockResolvedValue({});
  get.mockReset().mockImplementation((path: string) => {
    if (path === "/world/sources") return Promise.resolve(sources);
    if (path === "/systems")
      return Promise.resolve([
        { name: "erp_capa", label: "Acme ERP", toolKey: "erp", world: true, enabled: true },
        { name: "chat_capa", label: "Chat", toolKey: "chat", world: false, enabled: true },
      ]);
    if (path === "/mcp/connections")
      return Promise.resolve([
        { id: "conn-1", name: "erp", pluginName: "erp_capa" },
        { id: "conn-2", name: "chat", pluginName: "chat_capa" },
      ]);
    if (path === "/connections/organisation") return Promise.resolve(logins);
    if (path.startsWith("/data-rights/systems/"))
      return Promise.resolve({ departments: released, agents: [], nameShared: shared });
    return Promise.reject(new Error(path));
  });
});

function show() {
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <LanguageProvider>
        <WorldSources />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  return screen.findByRole("listitem", { name: "Acme ERP" });
}

const button = (name: string) => screen.getByRole("button", { name });

describe("problem texts", () => {
  it.each(WORLD_PROBLEMS)("%s says what to do in both languages", (code) => {
    for (const t of [en, de]) {
      const text = problemText(code, t);
      expect(text).not.toBe(problemText("something new", t));
      expect(text).not.toContain(code);
      expect(text).not.toMatch(/[,.\s][.,]/);
    }
    expect(problemText(code, en)).not.toBe(problemText(code, de));
  });
});

describe("problem codes", () => {
  it("are those of the backend", () => {
    const file = readFileSync(
      join(process.cwd(), "..", "backend", "src", "oc8", "world", "problems.py"),
      "utf8",
    );
    const list = /Problem = Literal\[([\s\S]*?)\n\]/.exec(file)?.[1] ?? "";
    const backend = [...list.matchAll(/^\s*"(\w+)",/gm)].map(([, code]) => code);
    expect(backend.length).toBeGreaterThan(0);
    // Task 4 of the plan adds this one there.
    expect(new Set([...backend, "many_gone"])).toEqual(new Set(WORLD_PROBLEMS));
  });

  it("promise a retry only where oc8 does it itself", () => {
    expect(problemText("busy", en)).toContain("Try again later.");
    expect(problemText("busy", en, { retries: true })).toContain("oc8 tries again by itself.");
    expect(problemText("busy", en, { retries: true })).not.toContain("later");
    expect(problemText("busy", de, { retries: true })).toContain("von selbst");
  });

  it("send people to where an unreadable kind is allowed", () => {
    expect(problemText("kind_not_readable", en)).toMatch(/under Connections.*system itself.*ask/);
    expect(problemText("kind_not_readable", de)).toMatch(/unter Verbindungen.*System selbst.*frag/);
  });
});

describe("progress", () => {
  it.each([
    [1200, 4000, "1,200 of about 4,000", "1.200 von etwa 4.000"],
    // The estimate was too low.
    [4100, 4000, "4,100 of about 4,100", "4.100 von etwa 4.100"],
    [1200, null, "1,200 so far", "1.200 bisher"],
    [0, null, "Nothing has been read yet.", "Es wurde noch nichts gelesen."],
    [0, 0, "Nothing has been read yet.", "Es wurde noch nichts gelesen."],
  ])("%s of %s", (done, total, english, german) => {
    expect(progressText(source({ done, total }), en, "en")).toBe(english);
    expect(progressText(source({ done, total }), de, "de")).toBe(german);
  });
});

describe("the systems of the company overview", () => {
  it("shows how far a system is, its login and who sees it", async () => {
    const card = await show();
    expect(card).toHaveTextContent("Being read · Login: ERP reader");
    expect(card).toHaveTextContent("1,200 of about 4,000");
    expect(await screen.findByText("Who sees it: Sales (Contacts)")).toBeInTheDocument();
  });

  it("shows no bar before the first number", async () => {
    sources = [source({ done: 0, total: null })];
    const card = await show();
    expect(card).toHaveTextContent("Nothing has been read yet.");
    expect(within(card).queryByRole("progressbar")).toBeNull();
  });

  it("shows the last update of a running one", async () => {
    sources = [source({ state: "live", updatedAt: "2026-12-24T10:00:00Z" })];
    const card = await show();
    expect(card).toHaveTextContent(/Running · Login: ERP reader · Last update: 24 Dec 2026/);
    expect(card).not.toHaveTextContent("4,000");
  });

  it("says when no department may see it and links to the releases", async () => {
    released = [];
    await show();
    expect(await screen.findByText(/No department may see this data yet/)).toBeInTheDocument();
    expect(screen.getByRole("link")).toHaveAttribute("href", "/departments");
  });

  it("pauses and continues", async () => {
    await show();
    fireEvent.click(button("Pause Acme ERP"));
    await waitFor(() => expect(patch).toHaveBeenCalledWith("/world/sources/s1", { paused: true }));
    sources = [source({ state: "paused" })];
    fireEvent.click(await screen.findByRole("button", { name: "Pause Acme ERP" }));
    fireEvent.click(await screen.findByRole("button", { name: "Continue Acme ERP" }));
    await waitFor(() =>
      expect(patch).toHaveBeenLastCalledWith("/world/sources/s1", { paused: false }),
    );
  });

  it("switches off only after a yes", async () => {
    await show();
    fireEvent.click(button("Switch off Acme ERP"));
    const question = await screen.findByRole("alertdialog");
    expect(question).toHaveTextContent("What people corrected is kept");
    fireEvent.click(within(question).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(remove).not.toHaveBeenCalled();
    fireEvent.click(button("Switch off Acme ERP"));
    fireEvent.click(
      within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Switch off" }),
    );
    await waitFor(() => expect(remove).toHaveBeenCalledWith("/world/sources/s1"));
  });

  it("says what stopped it and tries again", async () => {
    sources = [source({ state: "failed", problem: "login_refused" })];
    const card = await show();
    expect(card).toHaveTextContent("Stopped");
    expect(card).toHaveTextContent("The system does not accept the login.");
    patch.mockRejectedValueOnce(new ApiError("x", 409, { detail: { code: "not_enabled" } }));
    fireEvent.click(button("Try Acme ERP again"));
    expect(await screen.findByRole("alert")).toHaveTextContent("switched off in oc8");
    expect(patch).toHaveBeenCalledWith("/world/sources/s1", { paused: false });
  });

  it("takes another login once the first was removed", async () => {
    sources = [
      source({ state: "failed", problem: "login_missing", credentialId: null, login: null }),
    ];
    logins = [login("cred-2", "New reader")];
    await show();
    expect(screen.queryByRole("button", { name: "Try Acme ERP again" })).toBeNull();
    post.mockResolvedValue(preview(false));
    fireEvent.change(await screen.findByRole("combobox", { name: "Login for Acme ERP" }), {
      target: { value: "cred-2" },
    });
    fireEvent.click(button("Use this login"));
    const step = await screen.findByRole("dialog", { name: "Use another login" });
    expect(await within(step).findByText("Orders: up to 3")).toBeInTheDocument();
    expect(post).toHaveBeenCalledWith("/world/sources/preview", {
      connectionId: "conn-1",
      credentialId: "cred-2",
    });
    expect(step).not.toHaveTextContent("another address");
    expect(patch).not.toHaveBeenCalled();
    fireEvent.click(within(step).getByRole("button", { name: "Use this login" }));
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith("/world/sources/s1", { credentialId: "cred-2" }),
    );
  });

  it("warns before a login that leads elsewhere", async () => {
    sources = [source({ state: "failed", problem: "login_refused" })];
    logins = [login("cred-1", "ERP reader"), login("cred-2", "New reader")];
    post.mockResolvedValue(preview(true));
    await show();
    fireEvent.change(await screen.findByRole("combobox", { name: "Login for Acme ERP" }), {
      target: { value: "cred-2" },
    });
    fireEvent.click(button("Use this login"));
    const step = await screen.findByRole("dialog");
    const warning = await within(step).findByText(/another address or database.*removed/);
    const use = within(step).getByRole("button", { name: "Use this login" });
    expect(warning.compareDocumentPosition(use)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    fireEvent.click(within(step).getByRole("button", { name: "Cancel" }));
    expect(patch).not.toHaveBeenCalled();
  });

  it("says when another login can read nothing", async () => {
    sources = [source({ state: "failed", problem: "login_refused" })];
    logins = [login("cred-1", "ERP reader"), login("cred-2", "New reader")];
    const { areas, ...rest } = preview(false);
    const kinds = [{ ...areas[0].kinds[0], count: null, problem: "kind_not_readable" }];
    post.mockResolvedValue({ ...rest, areas: [{ ...areas[0], kinds }] });
    await show();
    fireEvent.change(await screen.findByRole("combobox", { name: "Login for Acme ERP" }), {
      target: { value: "cred-2" },
    });
    fireEvent.click(button("Use this login"));
    const step = await screen.findByRole("dialog");
    expect(await within(step).findByText("This login can read nothing here.")).toBeInTheDocument();
    expect(step).not.toHaveTextContent("nothing to add yet");
    expect(within(step).getByRole("button", { name: "Use this login" })).toBeDisabled();
  });

  it.each([
    ["Yes, remove them here too: Acme ERP", { confirmGone: true }],
    ["Read again, remove nothing: Acme ERP", { paused: false }],
  ])("asks about many missing records: %s", async (answer, body) => {
    sources = [source({ state: "failed", problem: "many_gone" })];
    const card = await show();
    expect(card).toHaveTextContent(
      "Many records are no longer in Acme ERP. Were they deleted there on purpose?",
    );
    expect(screen.queryByRole("button", { name: "Try Acme ERP again" })).toBeNull();
    fireEvent.click(button(answer));
    await waitFor(() => expect(patch).toHaveBeenCalledWith("/world/sources/s1", body));
  });

  it("asks about many missing records in German", () => {
    expect(problemText("many_gone", de, { system: "Acme ERP" })).toBe(
      "Viele Datensätze gibt es in Acme ERP nicht mehr. Wurden sie dort absichtlich gelöscht?",
    );
  });

  it("does not ask for a retry while oc8 tries itself", async () => {
    sources = [source({ state: "live", problem: "busy" })];
    expect(await show()).toHaveTextContent("oc8 tries again by itself.");
  });

  it("gives the bar its value", async () => {
    await show();
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "30");
  });

  it("says that nothing is released while two systems share the name", async () => {
    shared = true;
    await show();
    expect(await screen.findByText(/Several systems have this name/)).toBeInTheDocument();
  });

  it("keeps the window with the reason when somebody else was faster", async () => {
    sources = [];
    post.mockImplementation((path: string) => {
      if (path.endsWith("/preview")) return Promise.resolve(preview(false));
      sources = [source()];
      return Promise.reject(new ApiError("x", 409, { detail: { code: "already_on" } }));
    });
    await show();
    fireEvent.click(button("Add Acme ERP"));
    const step = await screen.findByRole("dialog");
    const add = within(step).getByRole("button", { name: "Add to the company overview" });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    await waitFor(() => expect(screen.getByText("ERP reader", { exact: false })).toBeTruthy());
    await screen.findByText(/1,200 of about/);
    expect(screen.getByRole("dialog")).toHaveTextContent("already in the company overview");
  });

  it("says why when the system was taken out meanwhile", async () => {
    const said = vi.spyOn(toast, "error");
    await show();
    patch.mockImplementation(() => {
      sources = [];
      return Promise.reject(new ApiError("x", 404, { detail: { code: "unknown_source" } }));
    });
    fireEvent.click(button("Pause Acme ERP"));
    await waitFor(() =>
      expect(said).toHaveBeenCalledWith(expect.stringContaining("no longer in the company")),
    );
  });

  it("does not appear before it is known whether there is something to show", async () => {
    const usual = get.getMockImplementation()!;
    let answer: () => void = () => {};
    get.mockImplementation((path: string) =>
      path === "/world/sources"
        ? new Promise((resolve) => (answer = () => resolve(sources)))
        : usual(path),
    );
    const shown = show();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByText("Company overview")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
    answer();
    await shown;
    expect(screen.getByText("Company overview")).toBeInTheDocument();
  });

  it("stays while a failed list is read again", async () => {
    get.mockRejectedValue(new ApiError("x", 403, {}));
    void show().catch(() => {});
    await screen.findByText(/could not be loaded/);
    get.mockReturnValue(new Promise(() => {}));
    fireEvent.click(button("Try again"));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.getByText("Company overview")).toBeInTheDocument();
  });

  it.each(["/world/sources", "/systems", "/mcp/connections", "/connections/organisation"])(
    "says when %s could not be read, and reads it again",
    async (failing) => {
      const usual = get.getMockImplementation()!;
      get.mockImplementation((path: string) =>
        path === failing ? Promise.reject(new ApiError("x", 403, {})) : usual(path),
      );
      void show().catch(() => {});
      await screen.findByText(/could not be loaded|could not be read again/);
      get.mockImplementation(usual);
      fireEvent.click(button("Try again"));
      await waitFor(() =>
        expect(screen.queryByText(/could not be loaded|could not be read again/)).toBeNull(),
      );
      expect(await screen.findByRole("listitem", { name: "Acme ERP" })).toBeInTheDocument();
    },
  );

  it.each([
    ["filling", 5_000],
    ["live", 60_000],
    ["failed", false],
  ] as const)("reads a %s one again after %s ms", (state, after) => {
    expect(refreshEvery([source({ state })])).toBe(after);
  });

  it("offers a connected system that is not in it, through the same step", async () => {
    sources = [];
    post.mockResolvedValue({ areas: [], nameShared: false });
    await show();
    expect(screen.queryByRole("listitem", { name: "Chat" })).toBeNull();
    fireEvent.click(button("Add Acme ERP"));
    expect(
      await screen.findByRole("heading", { name: "Add to the company overview" }),
    ).toBeInTheDocument();
    expect(post).toHaveBeenCalledWith("/world/sources/preview", {
      connectionId: "conn-1",
      credentialId: "cred-1",
    });
  });

  it("asks for nothing without the permission", async () => {
    may.mockReturnValue(false);
    await expect(show()).rejects.toThrow();
    expect(get).not.toHaveBeenCalled();
  });
});
