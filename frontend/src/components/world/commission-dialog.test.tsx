// The two ways on from a thing's page: asking Oscar, and commissioning an agent.
import { QueryClient, QueryClientProvider, onlineManager } from "@tanstack/react-query";
import {
  Outlet,
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, post },
}));

import { ApiError } from "@/lib/api";
import { useRunAgent } from "@/lib/hooks";
import { LanguageProvider } from "@/lib/i18n";
import { Route } from "@/routes/overview.$refId";

const R1 = "00000000-0000-4000-8000-000000000001";
const RUN = "00000000-0000-4000-8000-0000000000aa";
const THING = {
  refId: R1,
  kind: "company",
  name: "Solar21 GmbH",
  roles: [],
  records: [],
  links: [],
  moreOf: [],
  linkCursors: {},
  history: [],
  moreHistory: false,
  historyCursor: null,
  open: [],
  moreOpen: false,
  waiting: [],
  moreWaiting: false,
  corrections: [],
  suggestions: [],
  silent: [],
  byOwnLogin: false,
};
const agent = (id: string, name: string, over: object = {}) => ({
  id,
  name,
  roleTitle: "Dunning",
  status: "active",
  departmentId: "d1",
  departmentName: "Finance",
  isAssistant: false,
  ...over,
});

let permissions: string[];
let seats: object[];
let agents: unknown;
let client: QueryClient;

beforeEach(() => {
  window.localStorage.clear();
  permissions = ["world:view", "run:start", "copilot:use"];
  seats = [];
  agents = [agent("a1", "Mia"), agent("a2", "Tom", { status: "paused" })];
  post.mockReset().mockResolvedValue({ id: RUN, agentId: "a1", state: "queued" });
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/me") return { subject: "anna", memberId: "m1" };
    if (path === "/governance") return { callerPermissions: permissions, seats };
    if (path === "/world/state") return { on: true, mayCorrect: false, kinds: ["company"] };
    if (path.startsWith("/i18n")) return { locales: [] };
    if (path.endsWith("/queries")) return { queries: [], silent: [], byOwnLogin: false };
    if (path === "/agents/startable") {
      if (agents instanceof Error) throw agents;
      return agents;
    }
    if (path.startsWith("/world/things/")) return THING;
    throw new Error(path);
  });
});

afterEach(() => onlineManager.setOnline(true));

async function show(lang: "en" | "de" = "en") {
  window.localStorage.setItem("oc8-lang", lang);
  const root = createRootRoute({ component: () => <Outlet /> });
  const page = Route.update({
    id: "/overview/$refId",
    path: "/overview/$refId",
    getParentRoute: () => root,
  } as never);
  const others = ["/overview", "/agents", "/agents/$id"].map((path) =>
    createRoute({ getParentRoute: () => root, path }),
  );
  const router = createRouter({
    routeTree: root.addChildren([page as never, ...others]),
    history: createMemoryHistory({ initialEntries: [`/overview/${R1}`] }),
  });
  client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <LanguageProvider>
        <RouterProvider router={router as never} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { level: 2, name: "Solar21 GmbH" });
}
const refused = (status: number, detail: unknown) => new ApiError("raw code", status, { detail });
const commission = () => screen.findByRole("button", { name: "Commission an agent" });
const start = () => screen.getByRole("button", { name: "Start" });
const task = () => screen.getByRole("textbox", { name: "What is to be done?" });
async function fillIn() {
  fireEvent.click(await commission());
  const which = await screen.findByRole("combobox", { name: "Agent" });
  fireEvent.change(which, { target: { value: "a1" } });
  fireEvent.change(task(), { target: { value: "Write the reminder" } });
}

describe("asking Oscar", () => {
  it.each([
    ["en", "Ask Oscar about it"],
    ["de", "Oscar dazu fragen"],
  ] as const)("leads to a chat with the thing pinned (%s)", async (lang, words) => {
    await show(lang);
    expect(await screen.findByRole("link", { name: `${words}: Solar21 GmbH` })).toHaveAttribute(
      "href",
      `/oscar?pin=thing%3A${R1}`,
    );
    expect(post).not.toHaveBeenCalled();
  });

  it("is not there for people without Oscar", async () => {
    permissions = ["world:view", "run:start"];
    await show();
    await commission();
    expect(screen.queryByRole("link", { name: /Oscar/ })).toBeNull();
  });
});

describe("commissioning an agent", () => {
  it("is not there for people who may start none", async () => {
    permissions = ["world:view", "copilot:use"];
    seats = [{ departmentId: "d1", ownerPermissions: ["agent:view"] }];
    await show();
    await screen.findByRole("link", { name: /Ask Oscar/ });
    expect(screen.queryByRole("button", { name: "Commission an agent" })).toBeNull();
  });

  it("is there for somebody who may start those of one department", async () => {
    permissions = ["world:view"];
    seats = [{ departmentId: "d1", ownerPermissions: ["run:start"] }];
    await show();
    expect(await commission()).toBeInTheDocument();
  });

  it.each([
    ["en", "Commission an agent", "The agent gets this entry as context, but only what both"],
    ["de", "Agenten beauftragen", "Der Agent bekommt diesen Eintrag als Kontext, aber nur"],
  ] as const)("says what the agent gets, and who can be asked (%s)", async (lang, open, text) => {
    agents = [...(agents as object[]), agent("a3", "Oscar", { isAssistant: true })];
    await show(lang);
    expect(get).not.toHaveBeenCalledWith("/agents/startable");
    fireEvent.click(await screen.findByRole("button", { name: open }));
    expect(await screen.findByRole("dialog")).toHaveTextContent(text);
    const names = (await screen.findAllByRole("option")).map((one) => one.textContent);
    expect(names).toContain("Mia · Dunning · Finance");
    expect(names.join()).toMatch(lang === "de" ? /Tom.*Pausiert/ : /Tom.*Paused/);
    expect(names.join()).not.toContain("Oscar");
  });

  it("starts it with the thing, once, and leads to the run", async () => {
    let release: (run: object) => void = () => undefined;
    post.mockReturnValue(new Promise((resolve) => (release = resolve)));
    await show();
    await fillIn();
    const button = start();
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(button).toHaveTextContent("Starting…"));
    fireEvent.click(button);
    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith("/agents/a1/run", {
      task: "Write the reminder",
      thingRefId: R1,
    });
    release({ id: RUN, agentId: "a1", state: "queued" });
    const link = await screen.findByRole("link", { name: "To the run" });
    expect(link.getAttribute("href")).toMatch(new RegExp(`^/agents/a1\\?.*runId=.*${RUN}`));
    expect(link.getAttribute("href")).toContain("tab=livelog");
    await waitFor(() => expect(link).toHaveFocus());
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  it("starts nothing without an agent or without a word", async () => {
    await show();
    await fillIn();
    fireEvent.change(task(), { target: { value: "  " } });
    expect(start()).toBeDisabled();
    fireEvent.change(task(), { target: { value: "x" } });
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "" } });
    expect(start()).toBeDisabled();
    expect(post).not.toHaveBeenCalled();
  });

  it.each([
    ["a waiting approval", refused(409, "agent awaiting hire approval"), /waits for approval/],
    [
      "a thing no longer to be seen",
      refused(404, { code: "nothing_to_see" }),
      "I can't find anything about this that you may see.",
    ],
    [
      "a system that is silent",
      refused(404, { code: "nothing_to_see", silent: ["desk"] }),
      /No answer from desk/,
    ],
    ["too much at once", refused(429, { code: "too_many_queries" }), /Many requests are running/],
    ["an agent that is gone", refused(404, "agent not found"), /can no longer start this agent/],
    ["a right that is gone", refused(403, "forbidden"), /can no longer start this agent/],
    ["no answer at all", new TypeError("Failed to fetch"), /Look under Activity/],
    ["a server that fails", refused(500, "x"), /Look under Activity/],
    ["anything else", refused(422, "x"), /That did not work/],
  ])("keeps the text and says in words what stood in the way: %s", async (_n, error, text) => {
    post.mockRejectedValue(error);
    await show();
    await fillIn();
    fireEvent.click(start());
    const said = await screen.findByRole("alert");
    expect(said).toHaveTextContent(text);
    expect(said).not.toHaveTextContent(/raw code|awaiting hire|nothing_to_see/);
    expect(task()).toHaveValue("Write the reminder");
    expect(screen.queryByRole("link", { name: "To the run" })).toBeNull();
  });

  const GONE = /The agent you chose can no longer be started/;
  /** What coming back from another window does. */
  const readAgain = () => act(() => client.invalidateQueries({ queryKey: ["startable-agents"] }));

  it.each(["chosen", "the only one there was"])(
    "never takes another agent for the one that was %s",
    async (how) => {
      if (how !== "chosen") agents = [agent("a1", "Mia")];
      await show();
      if (how === "chosen") await fillIn();
      else {
        fireEvent.click(await commission());
        expect(await screen.findByRole("combobox")).toHaveValue("a1");
        fireEvent.change(task(), { target: { value: "Write the reminder" } });
      }
      agents = [agent("a2", "Tom")];
      await readAgain();
      expect(await screen.findByText(GONE)).toBeInTheDocument();
      expect(screen.getByRole("combobox")).toHaveValue("");
      expect(start()).toBeDisabled();
      expect(task()).toHaveValue("Write the reminder");
      fireEvent.submit(task().closest("form")!);
      expect(post).not.toHaveBeenCalled();
      fireEvent.change(screen.getByRole("combobox"), { target: { value: "a2" } });
      expect(screen.queryByText(GONE)).toBeNull();
      fireEvent.click(start());
      await waitFor(() => expect(post).toHaveBeenCalledWith("/agents/a2/run", expect.anything()));
    },
  );

  it("takes no other agent after a refusal either, and reads who is left", async () => {
    post.mockImplementation(async () => {
      agents = [agent("a2", "Tom")];
      throw refused(404, "agent not found");
    });
    await show();
    await fillIn();
    fireEvent.click(start());
    expect(await screen.findByRole("alert")).toHaveTextContent(/can no longer start this agent/);
    await waitFor(() => expect(screen.queryByRole("option", { name: /Mia/ })).toBeNull());
    expect(screen.getByRole("combobox")).toHaveValue("");
    // Said once.
    expect(screen.queryByText(GONE)).toBeNull();
    fireEvent.click(start());
    expect(post).toHaveBeenCalledTimes(1);
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "a2" } });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps what was typed while the start was under way", async () => {
    let release: (run: object) => void = () => undefined;
    post.mockReturnValue(new Promise((resolve) => (release = resolve)));
    await show();
    await fillIn();
    fireEvent.click(start());
    await waitFor(() => expect(post).toHaveBeenCalled());
    fireEvent.change(task(), { target: { value: "Write the reminder, and call" } });
    await act(async () => release({ id: RUN, agentId: "a1", state: "queued" }));
    await screen.findByRole("link", { name: "To the run" });
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(await commission());
    expect(await screen.findByRole("textbox")).toHaveValue("Write the reminder, and call");
  });

  it("sends nothing without a connection, and says just that", async () => {
    await show();
    await fillIn();
    act(() => onlineManager.setOnline(false));
    fireEvent.click(start());
    const said = await screen.findByRole("alert");
    expect(said).toHaveTextContent("There is no connection. Nothing was started.");
    expect(said).not.toHaveTextContent("Activity");
    expect(post).not.toHaveBeenCalled();
    act(() => onlineManager.setOnline(true));
    fireEvent.click(start());
    expect(await screen.findByRole("link", { name: "To the run" })).toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("says that the list waits for a connection", async () => {
    await show();
    act(() => onlineManager.setOnline(false));
    fireEvent.click(await commission());
    expect(await screen.findByText(/No connection/)).toBeInTheDocument();
  });

  it("starts no run later that was asked for without a connection", async () => {
    post.mockRejectedValue(new TypeError("Failed to fetch"));
    onlineManager.setOnline(false);
    const { result } = renderHook(() => useRunAgent(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
      ),
    });
    act(() => result.current.mutate({ agentId: "a1", task: "x" }));
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.isPaused).toBe(false);
  });

  it("keeps the text of a dialog that was closed, and starts afresh after a run", async () => {
    await show();
    await fillIn();
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(await commission());
    expect(await screen.findByRole("textbox")).toHaveValue("Write the reminder");
    await waitFor(() => expect(start()).toBeEnabled());
    fireEvent.click(start());
    await screen.findByRole("link", { name: "To the run" });
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(await commission());
    expect(await screen.findByRole("textbox")).toHaveValue("");
  });

  it.each([
    ["en", "Commission an agent", "There is no agent you may start.", "To the agents"],
    ["de", "Agenten beauftragen", "Es gibt keinen Agenten, den du starten", "Zu den Agenten"],
  ] as const)("says why there is none and what to do (%s)", async (lang, open, text, way) => {
    agents = [agent("a3", "Oscar", { isAssistant: true })];
    await show(lang);
    fireEvent.click(await screen.findByRole("button", { name: open }));
    expect(await screen.findByText(new RegExp(text))).toBeInTheDocument();
    expect(screen.getByRole("link", { name: way })).toHaveAttribute("href", "/agents");
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  it("does not take a list that failed for an empty one", async () => {
    agents = new ApiError("no", 403);
    await show();
    fireEvent.click(await commission());
    const again = await screen.findByRole("button", { name: "Try again" });
    expect(screen.queryByText(/There is no agent/)).toBeNull();
    agents = [agent("a1", "Mia")];
    fireEvent.click(again);
    // The only one there is needs no choice.
    expect(await screen.findByRole("combobox")).toHaveValue("a1");
  });
});
