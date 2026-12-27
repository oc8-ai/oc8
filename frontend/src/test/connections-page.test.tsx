import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { StrictMode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "@/lib/i18n";

const integrations = vi.fn();
const mine = vi.fn();
const org = vi.fn();
const members = vi.fn();
const orgEnabled = vi.fn();
const membersEnabled = vi.fn();
const disconnect = vi.fn();
const complete = vi.fn();
const consentUrl = vi.fn();
const may = vi.fn();
const capaIcon = vi.fn();
const enable = vi.fn();
const ownSources = vi.fn();

vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return {
    ...actual,
    useIntegrations: () => integrations(),
    useMyConnections: () => mine(),
    useOrganisationConnections: (enabled: boolean) => {
      orgEnabled(enabled);
      return enabled ? org() : { data: undefined, isLoading: false };
    },
    useMemberConnections: (enabled: boolean) => {
      membersEnabled(enabled);
      return enabled ? members() : { data: undefined, isLoading: false };
    },
    useDisconnect: () => ({ mutateAsync: disconnect, isPending: false }),
    useTestConnection: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useCompleteOAuth: () => ({ mutateAsync: complete, isPending: false }),
    useAdminConsentUrl: (enabled: boolean) => (enabled ? consentUrl() : { data: undefined }),
  };
});
vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useCapaIcon: (id: string) => capaIcon(id),
    useEnablePlugin: () => ({ mutateAsync: enable, isPending: false }),
    useCredentialTypes: () => ({
      data: [
        { name: "odoo_login", displayName: "Odoo login", displayNameTranslations: {}, fields: [] },
        { name: "s3", displayName: "S3 storage", displayNameTranslations: {}, fields: [] },
      ],
    }),
    useCredentials: () => ({ data: [] }),
  };
});
vi.mock("@/lib/governance-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/governance-hooks")>();
  return { ...actual, useMay: () => may };
});
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({
      to,
      children,
      className,
    }: {
      to: string;
      children: React.ReactNode;
      className?: string;
    }) => (
      <a href={to} className={className} data-router-link="">
        {children}
      </a>
    ),
  };
});
vi.mock("@/components/connections/organisation-credentials", () => ({
  OrganisationCredentials: ({ query }: { query?: string }) => (
    <div>further-credentials:{query}</div>
  ),
  CreateCredentialDialog: ({ open, initialType }: { open: boolean; initialType?: string }) =>
    open ? <div role="dialog">create-credential:{initialType}</div> : null,
  LoginDepartmentsDialog: ({ login }: { login: { name: string } | null }) =>
    login ? <div role="dialog">departments of {login.name}</div> : null,
}));
vi.mock("@/components/custom-mcp-wizard", () => ({
  CustomMcpWizard: ({ open }: { open: boolean }) =>
    open ? <div role="dialog">custom-wizard</div> : null,
}));
vi.mock("@/components/connections/connect-dialog", () => ({
  ConnectDialog: ({
    integration,
    editCredentialId,
    preselect,
    open,
  }: {
    integration: string;
    editCredentialId?: string;
    preselect?: string;
    open: boolean;
  }) =>
    open ? (
      <div role="dialog" data-edits={editCredentialId} data-ticks={preselect}>
        dialog:{integration}
      </div>
    ) : null,
}));
vi.mock("@/components/world/own-sources", () => ({
  OwnSources: ({
    onReconnect,
  }: {
    onReconnect: (integration: string, id: string, option?: string) => void;
  }) => (
    <>
      <button onClick={() => onReconnect("microsoft365", "r1")}>own oauth</button>
      <button onClick={() => onReconnect("microsoft365", "r1", "teams_chats")}>own chats</button>
      <button onClick={() => onReconnect("email", "r2")}>own mailbox</button>
    </>
  ),
}));

vi.mock("@/lib/world-own-api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/world-own-api")>()),
  useOwnSources: () => ({ data: ownSources() }),
}));

import { toast } from "sonner";
import { ApiError } from "@/lib/api";
import {
  ConnectionsPage,
  type ConnectionsSearch,
  type ConnectionsTab,
} from "@/components/connections/connections-page";
import { OAuthCompleteError } from "@/lib/connections";

const MS = {
  name: "microsoft365",
  label: "Microsoft 365",
  summary: "",
  toolKey: "microsoft365",
  kind: "oauth",
  provider: "microsoft",
  credentialType: null,
  credentialFields: [],
  available: true,
  capaId: "c1",
};
const ODOO = {
  name: "odoo_mcp",
  label: "Odoo",
  summary: "",
  toolKey: "odoo",
  kind: "credential",
  provider: null,
  credentialType: "odoo_login",
  credentialFields: [],
  available: true,
  capaId: "c2",
};
const row = (over: Record<string, unknown>) => ({
  id: "r1",
  kind: "oauth",
  integration: "microsoft365",
  provider: "microsoft",
  credentialType: null,
  accountLabel: "anna@acme.de",
  owner: "me",
  ownerMemberId: "m1",
  ownerName: null,
  status: "active",
  grantType: "authorization_code",
  createdAt: "2026-11-08T10:00:00Z",
  createdByName: null,
  lastTestedAt: null,
  lastTestOk: null,
  ...over,
});

function renderPage(search: ConnectionsSearch = {}, onConsume = vi.fn(), strict = false) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let current = search;
  // Stands in for the route: a chosen tab lands in the search, like the URL.
  const onTabChange = vi.fn((tab: ConnectionsTab) => setSearch({ ...current, tab }));
  const tree = (next: ConnectionsSearch) => {
    const page = (
      <ConnectionsPage search={next} onConsumeSearch={onConsume} onTabChange={onTabChange} />
    );
    // StrictMode wraps the page only: LanguageProvider's own mount effects
    // would otherwise reset the stored language on their second run.
    return (
      <QueryClientProvider client={qc}>
        <LanguageProvider>{strict ? <StrictMode>{page}</StrictMode> : page}</LanguageProvider>
      </QueryClientProvider>
    );
  };
  const view = render(tree(search));
  function setSearch(next: ConnectionsSearch) {
    current = next;
    view.rerender(tree(next));
  }
  return { onConsume, onTabChange, setSearch, ...view };
}

// Radix menus open on pointerdown, which fireEvent.click does not send.
function openMenu(name: string | RegExp) {
  fireEvent.pointerDown(screen.getByRole("button", { name }), { button: 0 });
}

/** Opens "New connection" and returns its dialog. */
async function openPicker() {
  fireEvent.click(screen.getByRole("button", { name: "Neue Verbindung" }));
  return screen.findByRole("dialog", { name: "Neue Verbindung" });
}

const ADMIN = (p: string) => p === "integration:manage";

describe("ConnectionsPage", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
    integrations.mockReturnValue({ data: [MS, ODOO], isLoading: false });
    mine.mockReturnValue({ data: [row({})], isLoading: false });
    org.mockReturnValue({
      data: [
        row({
          id: "o1",
          owner: "organisation",
          accountLabel: "Odoo system",
          kind: "credential",
          integration: "odoo_mcp",
          status: "ok",
        }),
      ],
      isLoading: false,
    });
    members.mockReturnValue({
      data: [row({ id: "b1", owner: "member", ownerName: "Ben", accountLabel: "ben@acme.de" })],
      isLoading: false,
    });
    consentUrl.mockReturnValue({
      data: {
        url: "https://login.microsoftonline.com/organizations/v2.0/adminconsent?client_id=x",
      },
    });
    capaIcon.mockReturnValue({ data: null });
    may.mockReturnValue(false);
    orgEnabled.mockReset();
    membersEnabled.mockReset();
    disconnect.mockReset();
    complete.mockReset();
    enable.mockReset();
    enable.mockResolvedValue({});
  });

  it("connects an own source again: a sign-in anew, a mailbox by its login", () => {
    mine.mockReturnValue({
      data: [row({}), row({ id: "r2", kind: "credential", integration: "email" })],
      isLoading: false,
    });
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "own oauth" }));
    expect(screen.getByText("dialog:microsoft365")).not.toHaveAttribute("data-edits");
    expect(screen.getByText("dialog:microsoft365")).not.toHaveAttribute("data-ticks");
    fireEvent.click(screen.getByRole("button", { name: "own chats" }));
    expect(screen.getByText("dialog:microsoft365")).toHaveAttribute("data-ticks", "teams_chats");
    fireEvent.click(screen.getByRole("button", { name: "own mailbox" }));
    expect(screen.getByText("dialog:email")).toHaveAttribute("data-edits", "r2");
  });

  it.each(["admin_consent_required", "access_denied", "provider_error"])(
    "keeps the login there is when signing in again was refused (%s)",
    (error) => {
      mine.mockReturnValue({ data: [row({})], isLoading: false });
      renderPage({ error, provider: "microsoft" });
      expect(screen.getByRole("alert")).toBeInTheDocument();
      expect(screen.getByText("anna@acme.de")).toBeInTheDocument();
      expect(complete).not.toHaveBeenCalled();
      expect(disconnect).not.toHaveBeenCalled();
    },
  );

  it("opens a login with a password to change it", () => {
    mine.mockReturnValue({
      data: [row({ id: "r2", kind: "credential", integration: "odoo_mcp", provider: null })],
      isLoading: false,
    });
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "anna@acme.de bearbeiten" }));
    expect(screen.getByText("dialog:odoo_mcp")).toHaveAttribute("data-edits", "r2");
  });

  it("offers the custom server tile to plugin managers and opens the wizard", async () => {
    may.mockReturnValue(true);
    renderPage();
    const picker = await openPicker();
    expect(
      within(picker).getByText("Verbinde deinen eigenen MCP-Server oder eine REST-API."),
    ).toBeTruthy();
    fireEvent.click(within(picker).getByRole("button", { name: /Eigener Server oder eigene API/ }));
    expect(screen.getByText("custom-wizard")).toBeTruthy();
  });

  it("hides the custom server tile from people who may not manage plugins", async () => {
    may.mockReturnValue(false);
    renderPage();
    const picker = await openPicker();
    expect(within(picker).queryByText("Eigener Server oder eigene API")).toBeNull();
  });

  it("offers every installed app as a tile and opens its own connect steps", async () => {
    renderPage();
    const picker = await openPicker();
    expect(within(picker).getByRole("button", { name: /Microsoft 365/ })).toBeInTheDocument();
    fireEvent.click(within(picker).getByRole("button", { name: /^Odoo/ }));
    expect(screen.getByRole("dialog")).toHaveTextContent("dialog:odoo_mcp");
  });

  it("finds a tile by its name", async () => {
    renderPage();
    const picker = await openPicker();
    fireEvent.change(within(picker).getByRole("searchbox", { name: "Verbindungen durchsuchen" }), {
      target: { value: "odo" },
    });
    expect(within(picker).queryByRole("button", { name: /Microsoft 365/ })).toBeNull();
    expect(within(picker).getByRole("button", { name: /^Odoo/ })).toBeInTheDocument();
  });

  it("lets an admin make a legacy installed integration available, then connect it", async () => {
    may.mockReturnValue(true);
    integrations.mockReturnValue({
      data: [{ ...ODOO, available: false, permissions: ["mcp:connect"] }],
      isLoading: false,
    });
    renderPage();
    const picker = await openPicker();
    fireEvent.click(within(picker).getByRole("button", { name: /Bereitstellen.*Odoo/ }));
    await waitFor(() =>
      expect(enable).toHaveBeenCalledWith({ pluginId: "c2", grantedPermissions: ["mcp:connect"] }),
    );
    expect(await screen.findByRole("dialog")).toHaveTextContent("dialog:odoo_mcp");
  });

  it("says in the person's language that the name is taken", async () => {
    may.mockReturnValue(true);
    integrations.mockReturnValue({
      data: [{ ...ODOO, available: false, permissions: [] }],
      isLoading: false,
    });
    enable.mockRejectedValue(
      new ApiError("data of another system is released", 409, {
        detail: "data of another system is released",
        code: "system_name_taken",
        name: "odoo",
      }),
    );
    const error = vi.spyOn(toast, "error");
    renderPage();
    const picker = await openPicker();
    fireEvent.click(within(picker).getByRole("button", { name: /Bereitstellen.*Odoo/ }));
    await waitFor(() =>
      expect(error).toHaveBeenCalledWith(
        expect.stringMatching(/^Unter dem Namen „odoo“ sind schon Daten/),
      ),
    );
  });

  it("offers making it available only to whoever may enable plugins", async () => {
    // Manages connections, but enabling a plugin needs plugin:manage.
    may.mockImplementation((p: string) => p === "integration:manage");
    integrations.mockReturnValue({
      data: [{ ...ODOO, available: false, permissions: ["mcp:connect"] }],
      isLoading: false,
    });
    renderPage();
    const picker = await openPicker();
    expect(within(picker).queryByRole("button", { name: /Odoo/ })).not.toBeInTheDocument();
  });

  it("offers the plain credential types on the organisation tab to whoever manages secrets", async () => {
    may.mockImplementation((p: string) => p === "integration:manage" || p === "secret:manage");
    renderPage({ tab: "organisation" });
    const picker = await openPicker();
    // Odoo's own type is an app tile, never a second plain one.
    expect(within(picker).queryByRole("button", { name: /Odoo login/ })).toBeNull();
    fireEvent.click(within(picker).getByRole("button", { name: /S3 storage/ }));
    expect(screen.getByRole("dialog")).toHaveTextContent("create-credential:s3");
  });

  it("keeps the plain credential types out of a member's own picker", async () => {
    may.mockReturnValue(true);
    renderPage();
    const picker = await openPicker();
    expect(within(picker).queryByRole("button", { name: /S3 storage/ })).toBeNull();
  });

  it("shows a member only their stored connections, without tabs", async () => {
    renderPage({ tab: "members" });
    const mineSection = await screen.findByRole("region", { name: "Meine Verbindungen" });
    expect(within(mineSection).getByText("anna@acme.de")).toBeInTheDocument();
    expect(within(mineSection).getByText("Microsoft 365 · seit 8. Nov.")).toBeInTheDocument();
    // An app without a connection is no row: it is a tile in "New connection".
    expect(within(mineSection).queryByText("Odoo")).not.toBeInTheDocument();
    expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
    expect(screen.queryByText("Ben")).not.toBeInTheDocument();
    // The admin-only lists are never even fetched for a member.
    expect(orgEnabled).toHaveBeenCalledWith(false);
    expect(orgEnabled).not.toHaveBeenCalledWith(true);
    expect(membersEnabled).not.toHaveBeenCalledWith(true);
  });

  it("says how to add the first connection", () => {
    mine.mockReturnValue({ data: [], isLoading: false });
    renderPage();
    expect(
      screen.getByText("Noch keine eigene Verbindung. Lege eine mit „Neue Verbindung“ an."),
    ).toBeInTheDocument();
  });

  it("filters the list by name or app", () => {
    mine.mockReturnValue({
      data: [row({}), row({ id: "r2", accountLabel: "Mein Odoo", integration: "odoo_mcp" })],
      isLoading: false,
    });
    renderPage();
    fireEvent.change(screen.getByRole("searchbox", { name: "Verbindungen durchsuchen" }), {
      target: { value: "microsoft" },
    });
    expect(screen.getByText("anna@acme.de")).toBeInTheDocument();
    expect(screen.queryByText("Mein Odoo")).not.toBeInTheDocument();
  });

  it("shows how many agents use a connection", () => {
    mine.mockReturnValue({
      data: [row({ usedBy: { departments: [], agents: ["a1", "a2", "a3"] } })],
      isLoading: false,
    });
    renderPage();
    expect(screen.getByLabelText("von 3 Agenten genutzt")).toHaveTextContent("3");
  });

  it("gives admins three tabs, the member count on the last", async () => {
    may.mockImplementation(ADMIN);
    renderPage();
    const tabs = within(await screen.findByRole("tablist")).getAllByRole("tab");
    expect(tabs.map((tab) => tab.textContent)).toEqual(["Meine", "Organisation", "Mitglieder (1)"]);
    expect(screen.getByRole("tab", { name: "Meine" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tabpanel", { name: "Meine" })).toHaveTextContent("Microsoft 365");
    expect(orgEnabled).toHaveBeenCalledWith(true);
    expect(membersEnabled).toHaveBeenCalledWith(true);
  });

  it("opens the tab the URL names and writes a chosen tab back", () => {
    may.mockImplementation(ADMIN);
    const { onTabChange } = renderPage({ tab: "organisation" });
    const orgPanel = screen.getByRole("tabpanel", { name: "Organisation" });
    expect(within(orgPanel).getByText("Odoo system")).toBeInTheDocument();
    expect(screen.getByText("further-credentials:")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Mitglieder (1)" }));
    expect(onTabChange).toHaveBeenCalledWith("members");
    expect(
      within(screen.getByRole("tabpanel", { name: "Mitglieder (1)" })).getByText("Ben"),
    ).toBeInTheDocument();
  });

  it("adds an organisation connection for the chosen app", async () => {
    may.mockImplementation(ADMIN);
    renderPage({ tab: "organisation" });
    const picker = await openPicker();
    expect(picker).toHaveTextContent("für die Organisation");
    fireEvent.click(within(picker).getByRole("button", { name: /^Odoo/ }));
    expect(screen.getByRole("dialog")).toHaveTextContent("dialog:odoo_mcp");
  });

  it("asks to reconnect a broken connection and opens its assistant", () => {
    mine.mockReturnValue({ data: [row({ status: "needs_reauth" })], isLoading: false });
    renderPage();
    expect(screen.getByText("Microsoft 365 · Erneut verbinden nötig")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Erneut verbinden" }));
    expect(screen.getByRole("dialog")).toHaveTextContent("dialog:microsoft365");
  });

  it("asks before disconnecting the caller's own account", async () => {
    disconnect.mockResolvedValue(undefined);
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "anna@acme.de trennen" }));
    const confirmBox = await screen.findByRole("alertdialog");
    fireEvent.click(within(confirmBox).getByRole("button", { name: "Trennen" }));
    await waitFor(() =>
      expect(disconnect).toHaveBeenCalledWith(expect.objectContaining({ id: "r1" })),
    );
  });

  it.each([
    ["live", true],
    ["off", true],
    ["offered", false],
    [null, false],
  ])("says that Oscar's notes stay, of an account he could read (%s)", async (state, told) => {
    ownSources.mockReturnValue(state ? [{ id: "s1", connectionId: "r1", state }] : []);
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "anna@acme.de trennen" }));
    const words = (await screen.findByRole("alertdialog")).textContent;
    expect(words).toContain("Agenten können anna@acme.de dann nicht mehr nutzen.");
    expect(words?.includes("Was Oscar sich in seinem Gedächtnis notiert hat, bleibt")).toBe(told);
  });

  it("asks before revoking a member's connection", async () => {
    may.mockImplementation(ADMIN);
    disconnect.mockResolvedValue(undefined);
    renderPage({ tab: "members" });
    openMenu("Aktionen für Ben (ben@acme.de)");
    fireEvent.click(await screen.findByRole("menuitem", { name: "Widerrufen" }));
    const confirmBox = await screen.findByRole("alertdialog");
    expect(confirmBox).toHaveTextContent("Ben verliert diese Verbindung (ben@acme.de)");
    expect(disconnect).not.toHaveBeenCalled();
    fireEvent.click(within(confirmBox).getByRole("button", { name: "Widerrufen" }));
    await waitFor(() =>
      expect(disconnect).toHaveBeenCalledWith(expect.objectContaining({ id: "b1" })),
    );
  });

  it("shows the app's logo in each row", () => {
    capaIcon.mockImplementation((id: string) => ({ data: id === "c1" ? "blob:ms-logo" : null }));
    renderPage();
    const mineSection = screen.getByRole("region", { name: "Meine Verbindungen" });
    const logos = within(mineSection).getAllByRole("presentation", { hidden: true });
    expect(logos).toHaveLength(1);
    expect(logos[0]).toHaveAttribute("src", "blob:ms-logo");
  });

  it("completes the sign-in once, even under StrictMode, and keeps the result", async () => {
    let resolve!: (c: unknown) => void;
    complete.mockReturnValue(new Promise((r) => (resolve = r)));
    const { onConsume } = renderPage({ pending: "p-123", provider: "microsoft" }, vi.fn(), true);
    expect(onConsume).toHaveBeenCalledTimes(1);
    expect(complete).toHaveBeenCalledTimes(1);
    expect(complete).toHaveBeenCalledWith({ provider: "microsoft", pending: "p-123" });
    await act(async () => resolve(row({ accountLabel: "carla@acme.de" })));
    expect(await screen.findByRole("status")).toHaveTextContent("Verbunden als carla@acme.de");
    expect(complete).toHaveBeenCalledTimes(1);
  });

  it("drops the pending id from the URL before completing", () => {
    const order: string[] = [];
    complete.mockImplementation(() => {
      order.push("complete");
      return new Promise(() => {});
    });
    renderPage(
      { pending: "p-123", provider: "microsoft" },
      vi.fn(() => order.push("consume")),
    );
    expect(order).toEqual(["consume", "complete"]);
  });

  it("shows the copyable approval link when completing needs an administrator", async () => {
    complete.mockRejectedValue(
      new OAuthCompleteError(
        "admin_consent_required",
        "https://login.microsoftonline.com/x/adminconsent?client_id=y",
      ),
    );
    renderPage({ pending: "p-1", provider: "microsoft" });
    expect(await screen.findByDisplayValue(/adminconsent\?client_id=y/)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Dein IT-Administrator muss diese Verbindung zuerst freigeben",
    );
  });

  it("explains other completion failures in plain words", async () => {
    complete.mockRejectedValue(new OAuthCompleteError("tenant_mismatch"));
    renderPage({ pending: "p-1", provider: "microsoft" });
    expect(await screen.findByRole("alert")).toHaveTextContent("anderen Organisation");
  });

  it("gives a copyable admin consent link when the return says so", () => {
    const { onConsume } = renderPage({ error: "admin_consent_required", provider: "microsoft" });
    expect(screen.getByDisplayValue(/adminconsent\?client_id=x/)).toBeInTheDocument();
    expect(onConsume).toHaveBeenCalledTimes(1);
    expect(complete).not.toHaveBeenCalled();
  });

  it("explains an error the return reported", () => {
    renderPage({ error: "access_denied", provider: "google" });
    expect(screen.getByRole("alert")).toHaveTextContent("Du hast die Anmeldung abgebrochen");
  });

  it("sends no referrer while the page is open", () => {
    complete.mockReturnValue(new Promise(() => {}));
    const { unmount } = renderPage({ pending: "p-1", provider: "microsoft" });
    const meta = document.head.querySelector('meta[name="referrer"]');
    expect(meta).toHaveAttribute("content", "no-referrer");
    unmount();
    expect(document.head.querySelector('meta[name="referrer"][content="no-referrer"]')).toBeNull();
  });

  it("opens the assistant a call to action asked for", () => {
    renderPage({ connect: "odoo_mcp" });
    expect(screen.getByRole("dialog")).toHaveTextContent("dialog:odoo_mcp");
  });

  it("tells a member in the picker whom to ask for another app", async () => {
    integrations.mockReturnValue({ data: [], isLoading: false });
    renderPage();
    const picker = await openPicker();
    expect(picker).toHaveTextContent(
      "Deine App ist nicht dabei? Bitte deinen Admin, sie unter Capas zu installieren.",
    );
    expect(within(picker).queryByRole("link", { name: /Capas/ })).toBeNull();
  });

  it("points whoever may install plugins to Capas inside the app", async () => {
    may.mockImplementation((p: string) => p === "plugin:manage");
    integrations.mockReturnValue({ data: [], isLoading: false });
    renderPage();
    const picker = await openPicker();
    const link = within(picker).getByRole("link", {
      name: "Weitere Integrationen findest du unter Capas →",
    });
    expect(link).toHaveAttribute("href", "/capas");
    expect(link).toHaveAttribute("data-router-link");
  });

  it("says it in English too", async () => {
    window.localStorage.setItem("oc8-lang", "en");
    may.mockImplementation((p: string) => p === "plugin:manage");
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "New connection" }));
    const picker = await screen.findByRole("dialog", { name: "New connection" });
    expect(within(picker).getByText(/Don't see your app\?/)).toBeInTheDocument();
    expect(
      within(picker).getByRole("link", { name: "Find more integrations under Capas →" }),
    ).toHaveAttribute("href", "/capas");
  });

  it("never posts a pending id for an unknown provider", () => {
    const { onConsume } = renderPage({ pending: "x", provider: "evil" });
    expect(complete).not.toHaveBeenCalled();
    expect(onConsume).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("alert")).toHaveTextContent("Das Verbinden hat nicht geklappt");
  });

  it("shows the reported error and posts nothing when the return carries both", () => {
    renderPage({ pending: "p-1", provider: "microsoft", error: "access_denied" });
    expect(complete).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent("Du hast die Anmeldung abgebrochen");
  });

  it("follows a call to action while the page is already open, once per request", () => {
    const { onConsume, setSearch } = renderPage({});
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(onConsume).not.toHaveBeenCalled();
    setSearch({ connect: "odoo_mcp" });
    expect(screen.getByRole("dialog")).toHaveTextContent("dialog:odoo_mcp");
    expect(onConsume).toHaveBeenCalledTimes(1);
    setSearch({ connect: "odoo_mcp" });
    expect(onConsume).toHaveBeenCalledTimes(1);
    setSearch({ connect: "microsoft365" });
    expect(screen.getByRole("dialog")).toHaveTextContent("dialog:microsoft365");
    expect(onConsume).toHaveBeenCalledTimes(2);
  });

  it("offers no edit for an organisation access without an integration", async () => {
    may.mockImplementation(ADMIN);
    org.mockReturnValue({
      data: [
        row({
          id: "o2",
          owner: "organisation",
          accountLabel: "Loose login",
          kind: "credential",
          integration: null,
          credentialType: "odoo_login",
          status: "ok",
          createdByName: "Admin Anna",
        }),
      ],
      isLoading: false,
    });
    renderPage({ tab: "organisation" });
    const orgPanel = screen.getByRole("tabpanel", { name: "Organisation" });
    expect(within(orgPanel).getByText("Loose login")).toBeInTheDocument();
    expect(
      within(orgPanel).getByText("Microsoft · seit 8. Nov. · noch keine Abteilung"),
    ).toBeInTheDocument();
    expect(
      within(orgPanel).getByRole("button", { name: "Loose login testen" }),
    ).toBeInTheDocument();
    expect(within(orgPanel).queryByRole("button", { name: /bearbeiten/ })).not.toBeInTheDocument();
    expect(
      within(orgPanel).getByRole("button", { name: "Loose login trennen" }),
    ).toBeInTheDocument();
  });

  describe("a personal login", () => {
    const login = (over: Record<string, unknown> = {}) =>
      row({
        id: "p1",
        kind: "credential",
        integration: "odoo_mcp",
        provider: null,
        credentialType: "odoo_login",
        accountLabel: "Mein Odoo",
        status: "ok",
        incomplete: [],
        ...over,
      });

    it("a personal login can be edited", () => {
      mine.mockReturnValue({ data: [login()], isLoading: false });
      renderPage();
      expect(screen.getByRole("button", { name: "Mein Odoo testen" })).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Mein Odoo bearbeiten" }));
      expect(screen.getByRole("dialog")).toHaveTextContent("dialog:odoo_mcp");
    });

    it("a personal login shows what is missing", () => {
      mine.mockReturnValue({ data: [login({ incomplete: ["url"] })], isLoading: false });
      renderPage();
      expect(
        screen.getByText("Mein Odoo ist unvollständig: url fehlt", { exact: false }),
      ).toBeInTheDocument();
    });

    it("a personal sign-in account offers no edit", () => {
      renderPage();
      expect(screen.getByRole("button", { name: "anna@acme.de trennen" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /bearbeiten/ })).toBeNull();
      expect(screen.queryByRole("button", { name: /testen/ })).toBeNull();
    });
  });

  describe("an organisation login", () => {
    const login = () =>
      row({
        id: "o3",
        owner: "organisation",
        accountLabel: "Firmenzugang",
        kind: "credential",
        integration: "odoo_mcp",
        credentialType: "odoo_login",
        status: "ok",
        departmentIds: ["d1", "d2"],
        allDepartments: false,
        incomplete: [],
        usedBy: { departments: ["d1", "d2"], agents: ["a1"] },
      });

    it("shows where it is enabled and what uses it, and edits its departments", async () => {
      may.mockImplementation(ADMIN);
      org.mockReturnValue({ data: [login()], isLoading: false });
      renderPage({ tab: "organisation" });
      const orgPanel = screen.getByRole("tabpanel", { name: "Organisation" });
      expect(within(orgPanel).getByText("Odoo · seit 8. Nov. · 2 Abteilungen")).toBeInTheDocument();
      expect(within(orgPanel).getByLabelText(/von 1 Agenten genutzt/)).toHaveTextContent("1");
      fireEvent.click(
        within(orgPanel).getByRole("button", { name: "Abteilungen von Firmenzugang" }),
      );
      expect(await screen.findByRole("dialog")).toHaveTextContent("departments of Firmenzugang");
    });

    it("names its missing fields", () => {
      may.mockImplementation(ADMIN);
      org.mockReturnValue({ data: [{ ...login(), incomplete: ["url"] }], isLoading: false });
      renderPage({ tab: "organisation" });
      expect(
        screen.getByText("Firmenzugang ist unvollständig: url fehlt", { exact: false }),
      ).toBeInTheDocument();
    });

    it("deletes a login still in use only after a second yes, then with force", async () => {
      may.mockImplementation(ADMIN);
      org.mockReturnValue({ data: [login()], isLoading: false });
      const { ApiError } = await import("@/lib/api");
      disconnect
        .mockRejectedValueOnce(new ApiError("credential is in use by: …", 409))
        .mockResolvedValueOnce(undefined);
      renderPage({ tab: "organisation" });
      fireEvent.click(screen.getByRole("button", { name: "Firmenzugang trennen" }));
      fireEvent.click(
        within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Trennen" }),
      );
      const inUse = await screen.findByText(/Firmenzugang wird noch genutzt/);
      expect(inUse).toHaveTextContent(
        "Firmenzugang wird noch genutzt (von 1 Agenten genutzt · in 2 Abteilungen genutzt)",
      );
      expect(disconnect).toHaveBeenCalledTimes(1);
      fireEvent.click(screen.getByRole("button", { name: "Trotzdem löschen" }));
      await waitFor(() =>
        expect(disconnect).toHaveBeenLastCalledWith(
          expect.objectContaining({ id: "o3", force: true }),
        ),
      );
    });
  });

  describe("members tab", () => {
    const many = Array.from({ length: 60 }, (_, i) =>
      row({
        id: `m${i}`,
        owner: "member",
        ownerName: `Person ${i}`,
        accountLabel: `p${i}@acme.de`,
        ...(i % 2 === 1
          ? { kind: "credential", integration: "odoo_mcp", provider: null, status: "ok" }
          : {}),
        ...(i % 3 === 0 ? { status: i % 2 === 1 ? "failed" : "needs_reauth" } : {}),
      }),
    );

    beforeEach(() => {
      may.mockImplementation(ADMIN);
      members.mockReturnValue({ data: many, isLoading: false });
    });

    const bodyRows = () => within(screen.getByRole("table")).getAllByRole("row").slice(1);

    it("pages through the connections 25 at a time", () => {
      renderPage({ tab: "members" });
      expect(screen.getByRole("tab", { name: "Mitglieder (60)" })).toBeInTheDocument();
      expect(screen.getByText("1–25 von 60")).toBeInTheDocument();
      expect(bodyRows()).toHaveLength(25);
      expect(screen.getByRole("button", { name: "Vorherige Seite" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "Nächste Seite" }));
      expect(screen.getByText("26–50 von 60")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Nächste Seite" }));
      expect(screen.getByText("51–60 von 60")).toBeInTheDocument();
      expect(bodyRows()).toHaveLength(10);
      expect(screen.getByRole("button", { name: "Nächste Seite" })).toBeDisabled();
    });

    it("finds a person by name or account and goes back to the first page", () => {
      renderPage({ tab: "members" });
      fireEvent.click(screen.getByRole("button", { name: "Nächste Seite" }));
      const search = screen.getByRole("searchbox", { name: "Person oder Konto suchen" });
      fireEvent.change(search, { target: { value: "person 42" } });
      expect(bodyRows()).toHaveLength(1);
      expect(screen.getByText("p42@acme.de")).toBeInTheDocument();
      expect(screen.getByText("1–1 von 1")).toBeInTheDocument();
      fireEvent.change(search, { target: { value: "P7@ACME" } });
      expect(bodyRows()).toHaveLength(1);
      expect(screen.getByText("Person 7")).toBeInTheDocument();
    });

    it("filters by app and by status", () => {
      renderPage({ tab: "members" });
      fireEvent.change(screen.getByRole("combobox", { name: "App" }), {
        target: { value: "Odoo" },
      });
      expect(screen.getByText("1–25 von 30")).toBeInTheDocument();
      fireEvent.change(screen.getByRole("combobox", { name: "Status" }), {
        target: { value: "needs_reauth" },
      });
      // Odd indices divisible by 3: 3, 9, 15, ... 57.
      expect(screen.getByText("1–10 von 10")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Nächste Seite" })).not.toBeInTheDocument();
      fireEvent.change(screen.getByRole("combobox", { name: "Status" }), {
        target: { value: "active" },
      });
      expect(screen.getByText("1–20 von 20")).toBeInTheDocument();
    });

    it("says so in one line when nothing matches", () => {
      renderPage({ tab: "members" });
      fireEvent.change(screen.getByRole("searchbox", { name: "Person oder Konto suchen" }), {
        target: { value: "nobody" },
      });
      expect(screen.getByText("Keine Verbindung passt zur Suche.")).toBeInTheDocument();
      expect(screen.queryByRole("table")).not.toBeInTheDocument();
    });

    it("says so in one line when no member has connected anything", () => {
      members.mockReturnValue({ data: [], isLoading: false });
      renderPage({ tab: "members" });
      expect(screen.getByText("Noch kein Mitglied hat ein Konto verbunden.")).toBeInTheDocument();
      expect(screen.queryByRole("searchbox")).not.toBeInTheDocument();
    });
  });
});
