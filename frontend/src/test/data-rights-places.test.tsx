// Where data rights meet pages that were there before: the department, the
// person and the governance page, and what happens to releases when a
// connection is deleted or set up again.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, post, del } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), del: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, get, post, delete: del } };
});
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ children }: { children?: ReactNode }) => <a href="/">{children}</a>,
  useNavigate: () => vi.fn(),
}));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn() }));
vi.mock("sonner", () => ({ toast }));

import { CapaSetupDialog } from "@/components/capa-setup-dialog";
import { DepartmentAreasPanel } from "@/components/data-rights/department-areas-panel";
import { McpConnectionBody } from "@/components/mcp-connections";
import { ApiError } from "@/lib/api";
import type { SystemReleases } from "@/lib/data-rights-api";
import type { DiscoveredCapa, McpConnection } from "@/lib/hooks";
import { LanguageProvider } from "@/lib/i18n";
import { CapasPage } from "@/routes/capas";
import { Route as DepartmentRoute } from "@/routes/departments.$id";
import { Route as GovernanceRoute } from "@/routes/governance";
import { MemberDetailForm } from "@/routes/members.$memberId";

let permissions: string[];
let answers: Record<string, unknown>;

const asked = () => get.mock.calls.map(([path]) => path as string);
const askedForRights = () => asked().filter((path) => path.startsWith("/data-rights"));

function show(ui: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <LanguageProvider>
      <QueryClientProvider client={client}>{ui}</QueryClientProvider>
    </LanguageProvider>,
  );
}

beforeEach(() => {
  window.localStorage.setItem("oc8-lang", "de");
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("no catalog")));
  permissions = ["department:manage", "integration:manage"];
  answers = {};
  post.mockReset().mockResolvedValue({ connectionId: null });
  del.mockReset().mockResolvedValue(undefined);
  get.mockReset().mockImplementation((path: string) => {
    if (path === "/governance")
      return Promise.resolve({
        callerPermissions: permissions,
        permissions,
        roles: [],
        agentRoles: [],
        callerRole: "org_admin",
        callerRoleIsKnown: true,
        seats: [],
        seatRoles: {},
      });
    const answer = answers[path];
    if (answer instanceof Error) return Promise.reject(answer);
    return Promise.resolve(answer === undefined ? [] : answer);
  });
});

const RELEASES: SystemReleases = {
  toolKey: "billing",
  label: "Billing",
  nameShared: false,
  departments: [{ id: "d-1", name: "Einkauf", areas: ["all"] }],
  agents: [
    {
      id: "a-1",
      name: "Nora",
      areas: ["all"],
      departments: [{ id: "d-2", name: "Lager" }],
      conversations: true,
    },
  ],
  lostOnDelete: true,
  targetMayChange: true,
};

const CONNECTION = {
  id: "conn-1",
  name: "billing",
  transport: "http",
  serverUrl: "https://billing.example",
  command: "",
  args: [],
  departmentId: "d-1",
  connected: true,
  scopes: [],
  health: {},
  guardrailPresets: [],
  guardrailLibrary: null,
  guardrailAttributes: [],
  hasValueSpec: false,
  pluginName: "ledger",
} as unknown as McpConnection;

describe("deleting a connection with releases", () => {
  const PATH = "/data-rights/systems/billing/releases?connectionId=conn-1";
  const ask = async () => {
    show(<McpConnectionBody connection={CONNECTION} />);
    await waitFor(() => expect(asked()).toContain("/governance"));
    await new Promise((resolve) => setTimeout(resolve, 20));
    fireEvent.click(screen.getByTitle("Verbindung löschen"));
    return await screen.findByRole("alertdialog");
  };

  it("names who loses them before anything is deleted", async () => {
    answers[PATH] = RELEASES;
    const dialog = await ask();
    expect(dialog).toHaveAccessibleDescription(/Damit gehen diese Freigaben verloren/);
    expect(dialog).toHaveTextContent("Abteilung Einkauf: Alles");
    expect(dialog).toHaveTextContent("Agent Nora: Alles, für Lager, Personen von außen");
    expect(del).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Löschen" }));
    await waitFor(() => expect(del).toHaveBeenCalledWith("/mcp/connections/conn-1"));
  });

  it.each([
    ["they stay", { ...RELEASES, lostOnDelete: false }],
    ["there are none", { ...RELEASES, departments: [], agents: [] }],
    ["it holds no data", new ApiError("x", 404, { detail: { code: "unknown_system" } })],
  ])("asks as before when %s", async (_why, answer) => {
    answers[PATH] = answer;
    const dialog = await ask();
    expect(dialog).toHaveTextContent("Verbindung löschen?");
    expect(dialog).not.toHaveTextContent(/Freigaben/);
  });

  it("says when it could not find out", async () => {
    answers[PATH] = new Error("down");
    expect(await ask()).toHaveTextContent(
      "Es ließ sich nicht prüfen, ob dadurch Freigaben verloren gehen.",
    );
  });

  it("warns even when clicked before the permissions have arrived", async () => {
    answers[PATH] = RELEASES;
    show(<McpConnectionBody connection={CONNECTION} />);
    fireEvent.click(screen.getByTitle("Verbindung löschen"));
    expect(await screen.findByRole("alertdialog")).toHaveTextContent("Abteilung Einkauf: Alles");
  });

  it("asks as before, and asks the server nothing, without the permission", async () => {
    permissions = ["integration:manage"];
    const dialog = await ask();
    expect(dialog).not.toHaveTextContent(/Freigaben/);
    expect(askedForRights()).toEqual([]);
  });
});

describe("setting a system with releases up again", () => {
  const PATH = "/data-rights/systems/billing/releases";
  const PLUGIN = {
    name: "ledger",
    databaseId: "p1",
    setup: {
      title: "Set up Billing",
      description: "",
      submit_label: "Save",
      fields: [],
      mcp: { connection_key: "default", name: "billing" },
    },
  } as unknown as DiscoveredCapa;
  const open = () => show(<CapaSetupDialog plugin={PLUGIN} onClose={vi.fn()} />);

  it("warns that another address takes the releases away", async () => {
    answers["/mcp/connections"] = [CONNECTION];
    answers[PATH] = RELEASES;
    open();
    const warning = await screen.findByRole("alert");
    expect(warning).toHaveTextContent(/Adresse oder Einstellungen des Servers/);
    expect(warning).toHaveTextContent("Abteilung Einkauf: Alles");
    expect(warning).toHaveTextContent("Agent Nora");
  });

  it("says nothing where a setup cannot change the system", async () => {
    answers["/mcp/connections"] = [CONNECTION];
    answers[PATH] = { ...RELEASES, targetMayChange: false };
    open();
    await waitFor(() => expect(askedForRights()).toEqual([PATH]));
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).toBeEnabled());
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("warns that a renamed connection gets its old name back", async () => {
    answers["/mcp/connections"] = [{ ...CONNECTION, name: "mine" }];
    answers["/data-rights/systems/mine/releases"] = { ...RELEASES, targetMayChange: false };
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent(/heißt danach wieder billing/);
  });

  const save = () => screen.getByRole("button", { name: "Save" });

  it.each(["/governance", "/mcp/connections", PATH])(
    "saves nothing before %s has answered",
    async (path) => {
      answers["/mcp/connections"] = [CONNECTION];
      answers[PATH] = RELEASES;
      let answer: () => void = () => {};
      const usual = get.getMockImplementation()!;
      get.mockImplementation((asks: string) =>
        asks === path
          ? new Promise((resolve) => (answer = () => resolve(usual(asks))))
          : usual(asks),
      );
      open();
      await waitFor(() => expect(asked()).toContain(path));
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(save()).toBeDisabled();
      fireEvent.click(save());
      expect(post).not.toHaveBeenCalled();
      answer();
      expect(await screen.findByRole("alert")).toHaveTextContent("Abteilung Einkauf: Alles");
      expect(save()).toBeEnabled();
    },
  );

  it.each(["/governance", "/mcp/connections"])(
    "says that it could not find out when %s failed",
    async (path) => {
      answers["/mcp/connections"] = [CONNECTION];
      answers[PATH] = RELEASES;
      const usual = get.getMockImplementation()!;
      get.mockImplementation((asks: string) =>
        asks === path ? Promise.reject(new Error("down")) : usual(asks),
      );
      open();
      expect(await screen.findByRole("alert")).toHaveTextContent(/ließ sich nicht prüfen/);
      expect(save()).toBeEnabled();
    },
  );

  it("says when it could not find out", async () => {
    answers["/mcp/connections"] = [CONNECTION];
    answers[PATH] = new ApiError("x", 400, null);
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent(/ließ sich nicht prüfen/);
  });

  it("stays as it was without the permission", async () => {
    permissions = ["integration:manage", "plugin:manage"];
    answers["/mcp/connections"] = [CONNECTION];
    open();
    await waitFor(() => expect(asked()).toContain("/governance"));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(askedForRights()).toEqual([]);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });
});

describe("a name another system has releases under", () => {
  const taken = new ApiError("data of another system is released under the name", 409, {
    detail: "data of another system is released under the name",
    code: "system_name_taken",
    name: "billing",
  });
  const TEXT =
    "Unter dem Namen „billing“ sind schon Daten eines anderen Systems freigegeben. Gib einem eigenen Server einen anderen Namen. Für eine Capa musst du diese Freigaben zuerst zurücknehmen.";
  const capa = (over: object) => ({
    pluginId: "ledger",
    name: "ledger",
    label: "Ledger",
    version: "1.0.0",
    type: "connector",
    trust: "first_party",
    summary: "",
    valid: true,
    installed: false,
    installedVersion: null,
    databaseId: null,
    installationStatus: null,
    permissions: [],
    capabilities: [],
    surfaces: [],
    setup: null,
    ...over,
  });

  it.each([
    ["installing", capa({}), /^Installieren/],
    [
      "enabling",
      capa({
        installed: true,
        installedVersion: "1.0.0",
        databaseId: "p1",
        installationStatus: "installed",
      }),
      /^Aktivieren/,
    ],
  ])("is said in German when %s a capa", async (_what, one, button) => {
    permissions = ["plugin:manage", "integration:manage"];
    toast.error.mockReset();
    post.mockRejectedValue(taken);
    const usual = get.getMockImplementation()!;
    get.mockImplementation((path: string) =>
      path.startsWith("/capas/available")
        ? Promise.resolve({ items: [one], totalCount: 1 })
        : usual(path),
    );
    show(<CapasPage />);
    if (!one.installed) fireEvent.click(await screen.findByRole("button", { name: /^Verfügbar/ }));
    fireEvent.click(await screen.findByRole("button", { name: button }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(TEXT));
  });

  it("is said in German when setting one up", async () => {
    toast.error.mockReset();
    post.mockRejectedValue(taken);
    show(
      <CapaSetupDialog
        plugin={
          {
            name: "ledger",
            databaseId: "p1",
            setup: { title: "Set up", description: "", submit_label: "Save", fields: [] },
          } as unknown as DiscoveredCapa
        }
        onClose={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(TEXT));
  });
});

describe("the pages", () => {
  const DEPT = "01a20cda-ca11-7000-8000-000000000001";
  const TITLE = "Was die Abteilung ohne eigenen Login sehen darf";
  const page = (route: { options: { component?: unknown } }) => {
    const Page = route.options.component as () => ReactNode;
    return <Page />;
  };
  const openDepartment = async (over: Record<string, unknown>) => {
    window.history.pushState({}, "", "/departments/d-1?tab=guardrails");
    vi.spyOn(DepartmentRoute, "useParams").mockReturnValue({ id: DEPT } as never);
    answers[`/departments/${DEPT}`] = {
      id: DEPT,
      name: "Einkauf",
      icon: "user",
      goal: "",
      okr: "",
      kpiLabel: "",
      kpiValue: "",
      activity: 0,
      accent: "#000",
      promptCachingEnabled: true,
      ...over,
    };
    answers[`/departments/${DEPT}/tools`] = { tools: {}, deviationCounts: {}, agentCount: 0 };
    answers[`/data-rights/departments/${DEPT}`] = { id: DEPT, name: "Einkauf", systems: [] };
    show(page(DepartmentRoute));
    await screen.findAllByText("Einkauf");
  };

  it("shows the areas beside a team department's connections", async () => {
    await openDepartment({ kind: "standard" });
    expect(await screen.findByRole("heading", { name: TITLE })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Verbindungen" })).toBeInTheDocument();
  });

  it.each([{ kind: "personal" }, { kind: "assistant" }, { deletedAt: "2026-01-01T00:00:00Z" }])(
    "asks for no areas of a department nothing can be released to: %o",
    async (over) => {
      await openDepartment(over);
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(screen.queryByRole("heading", { name: TITLE })).toBeNull();
      expect(askedForRights()).toEqual([]);
    },
  );

  it("offers on a person's page what they can reach", async () => {
    show(<MemberDetailForm member={{ id: "m-1", subject: "bea@x.test", displayName: "Bea" }} />);
    expect(
      await screen.findByRole("button", { name: "Was Bea erreichen kann" }),
    ).toBeInTheDocument();
    expect(askedForRights()).toEqual([]);
  });

  it("reads the releases again after a connection was deleted", async () => {
    const PAGE = `/data-rights/departments/${DEPT}`;
    answers[PAGE] = { id: DEPT, name: "Einkauf", systems: [] };
    show(
      <>
        <DepartmentAreasPanel departmentId={DEPT} />
        <McpConnectionBody connection={CONNECTION} />
      </>,
    );
    await screen.findByRole("heading", { name: TITLE });
    await waitFor(() => expect(askedForRights()).toEqual([PAGE]));
    fireEvent.click(screen.getByTitle("Verbindung löschen"));
    fireEvent.click(await screen.findByRole("button", { name: "Löschen" }));
    await waitFor(() => expect(askedForRights().filter((path) => path === PAGE)).toHaveLength(2));
  });

  it("lists the agents that wait on the governance page", async () => {
    answers["/data-rights/review"] = [
      {
        id: "a-1",
        name: "Nora",
        department: null,
        reviewUntil: "2027-01-05T10:00:00Z",
        systems: [],
        departments: [],
        withoutDepartment: 0,
        outside: false,
        webhooks: [],
      },
    ];
    show(page(GovernanceRoute));
    expect(
      await screen.findByRole("heading", { name: "Agenten, die eine Entscheidung brauchen" }),
    ).toBeInTheDocument();
  });
});
