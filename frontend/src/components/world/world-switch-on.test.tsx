import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ComponentProps, ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, post, may } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), may: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  fetchSystemIcon: () => Promise.resolve(null),
  api: { get, post },
}));
vi.mock("@/lib/governance-hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/governance-hooks")>()),
  useMay: () => may,
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => <a href={to}>{children}</a>,
}));

import { ConnectSystemButton } from "@/components/systems/connect-system-button";
import { toast } from "sonner";
import { SystemConnectDialog } from "@/components/systems/system-connect-dialog";
import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import type { SystemEntry } from "@/lib/systems";
import type { WorldPreview } from "@/lib/world-api";

const ADD = "Add to the company overview";

const system = (over: Partial<SystemEntry> = {}): SystemEntry => ({
  name: "erp_capa",
  label: "Acme ERP",
  summary: "",
  summaryTranslations: {},
  category: "erp",
  kind: "credential",
  toolKey: "erp",
  credentialType: "erp_login",
  credentialFields: [],
  installed: true,
  enabled: true,
  capaId: "c1",
  connectVia: "window",
  scopes: { agent: null, department: null, org: null },
  connectedScope: null,
  connectedCredentialId: null,
  world: true,
  ...over,
});

const PREVIEW: WorldPreview = {
  areas: [
    {
      area: "contacts",
      kinds: [
        {
          entity: "x.partner",
          kind: "person",
          fields: ["x_name"],
          count: 1200,
          problem: null,
        },
      ],
      departments: [
        { id: "d1", name: "Sales" },
        { id: "d2", name: "Support" },
      ],
    },
    {
      area: "accounting",
      kinds: [
        {
          entity: "x.move",
          kind: "invoice",
          fields: ["x_total"],
          count: null,
          problem: "kind_not_readable",
        },
      ],
      departments: [],
    },
  ],
  nameShared: false,
};

let catalogue: SystemEntry[];
let sources: unknown[];
let preview: () => Promise<unknown>;
let switchOn: () => Promise<unknown>;

beforeEach(() => {
  window.localStorage.removeItem("oc8-lang");
  catalogue = [system()];
  sources = [];
  preview = () => Promise.resolve(PREVIEW);
  switchOn = () => Promise.resolve({});
  may.mockReset().mockReturnValue(true);
  get.mockReset().mockImplementation((path: string) => {
    if (path.startsWith("/systems")) return Promise.resolve(catalogue);
    if (path === "/world/sources") return Promise.resolve(sources);
    return Promise.resolve([]);
  });
  post.mockReset().mockImplementation((path: string, body: { scope?: string }) => {
    if (path === "/systems/check") return Promise.resolve({ ok: true, reason: null, label: "ann" });
    if (path === "/systems/connect")
      return Promise.resolve({
        toolKey: "erp",
        connectionId: "conn-1",
        credential: { id: "cred-1", kind: "credential", accountLabel: "ERP reader" },
        check: { ok: true },
        installedNow: false,
        scope: body.scope,
      });
    if (path === "/world/sources/preview") return preview();
    if (path === "/world/sources") return switchOn();
    return Promise.reject(new Error(path));
  });
});

const wrap = (node: ReactNode) =>
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <LanguageProvider>{node}</LanguageProvider>
    </QueryClientProvider>,
  );

/** The connect window, connected at `defaultScope` (the organisation). */
async function connect(props: Partial<ComponentProps<typeof SystemConnectDialog>> = {}) {
  const onOpenChange = vi.fn();
  const onPending = vi.fn();
  wrap(
    <SystemConnectDialog
      open
      onOpenChange={onOpenChange}
      onPending={onPending}
      system={system()}
      context={{ agentId: "a1", departmentId: "d1" }}
      defaultScope="org"
      {...props}
    />,
  );
  // The list of what is in the overview is there before anybody clicks.
  await new Promise((resolve) => setTimeout(resolve, 0));
  fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
  await screen.findByText("Connected as ann");
  fireEvent.click(
    screen.getByRole("button", { name: props.pending ? "Use when hiring" : "Connect" }),
  );
  return { onOpenChange, onPending };
}

const previewed = () => post.mock.calls.some(([path]) => path === "/world/sources/preview");

async function closesWithoutTheStep(props?: Parameters<typeof connect>[0]) {
  const { onOpenChange } = await connect(props);
  await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  expect(screen.queryByRole("heading", { name: ADD })).toBeNull();
  expect(previewed()).toBe(false);
}

describe("the step after connecting a system", () => {
  it("shows who sees it, what is read and the login, before the button", async () => {
    const { onOpenChange } = await connect();
    expect(await screen.findByRole("heading", { name: ADD })).toBeInTheDocument();
    const who = await screen.findByRole("region", { name: "Who sees it now" });
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(who).toHaveTextContent("Contacts: everyone in Sales, Support");
    expect(who).toHaveTextContent("Accounting: no department");
    const read = screen.getByRole("region", { name: "What is read" });
    expect(read).toHaveTextContent("People and companies: up to 1,200");
    expect(read).toHaveTextContent("Invoices: The login may not read these records.");
    expect(screen.getByRole("region", { name: "Login" })).toHaveTextContent("ERP reader");
    const button = screen.getByRole("button", { name: ADD });
    expect(who.compareDocumentPosition(read)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(who.compareDocumentPosition(button)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    // Nothing of the system's own or of ours to decipher.
    expect(document.body.textContent).not.toMatch(/x_name|x\.move|kind_not_readable/);
    // The way on, and no more than is true today.
    expect(read).toHaveTextContent("under Connections or in the system itself");
    expect(read).toHaveTextContent("For the overview, oc8 only reads.");
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "Agents and pages will use this step by step.",
    );
  });

  it("says once what to do about several unreadable kinds", async () => {
    const [contacts, accounting] = PREVIEW.areas;
    preview = () =>
      Promise.resolve({
        ...PREVIEW,
        areas: [
          contacts,
          {
            ...accounting,
            kinds: [...accounting.kinds, { ...accounting.kinds[0], entity: "y", kind: "order" }],
          },
        ],
      });
    await connect();
    expect(await screen.findByText(/^Invoices, Orders: The login may not/)).toBeInTheDocument();
    expect(screen.getAllByText(/The login may not read/)).toHaveLength(1);
  });

  it("adds nothing when no records can be read at all", async () => {
    preview = () => Promise.resolve({ ...PREVIEW, areas: [PREVIEW.areas[1]] });
    await connect();
    await screen.findByRole("region", { name: "Who sees it now" });
    expect(screen.getByText(/nothing to add yet/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: ADD })).toBeDisabled();
  });

  it("says that nothing is released while two systems share the name", async () => {
    preview = () => Promise.resolve({ ...PREVIEW, nameShared: true });
    await connect();
    const who = await screen.findByRole("region", { name: "Who sees it now" });
    expect(who).toHaveTextContent("Several systems have this name");
    expect(who).not.toHaveTextContent("everyone in");
  });

  it("forgets the step when the window is closed while connecting", async () => {
    let answer: (value: unknown) => void = () => {};
    const usual = post.getMockImplementation()!;
    post.mockImplementation((path: string, body: { scope?: string }) =>
      path === "/systems/connect"
        ? new Promise((resolve) => {
            void usual(path, body).then((value: unknown) => (answer = () => resolve(value)));
          })
        : usual(path, body),
    );
    wrap(<ConnectSystemButton />);
    fireEvent.click(await screen.findByRole("button", { name: "Connect a system" }));
    fireEvent.click(await screen.findByRole("button", { name: /Acme ERP/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Test connection" }));
    await screen.findByText("Connected as ann");
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    await waitFor(() =>
      expect(post.mock.calls.some(([path]) => path === "/systems/connect")).toBe(true),
    );
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Connect a system" }));
    await screen.findByRole("dialog");
    answer(null);
    await new Promise((resolve) => setTimeout(resolve, 50));
    // The window opened again is neither closed nor taken over.
    expect(screen.getByRole("heading", { name: "Connect a system" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: ADD })).toBeNull();
  });

  it("still says so when switching on fails after the window was closed", async () => {
    let refuse: (error: unknown) => void = () => {};
    switchOn = () => new Promise((_, reject) => (refuse = reject));
    const said = vi.spyOn(toast, "error");
    const { WorldSwitchOnDialog } = await import("./world-switch-on");
    const { unmount } = wrap(
      <WorldSwitchOnDialog
        connectionId="conn-1"
        system="Acme ERP"
        login={{ credentialId: "cred-1" }}
        loginName="ERP reader"
        onDone={vi.fn()}
      />,
    );
    await screen.findByRole("region", { name: "Who sees it now" });
    fireEvent.click(screen.getByRole("button", { name: ADD }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/world/sources", expect.anything()));
    unmount();
    refuse(new ApiError("x", 409, { detail: { code: "not_enabled" } }));
    await waitFor(() =>
      expect(said).toHaveBeenCalledWith(expect.stringContaining("switched off in oc8")),
    );
  });

  it("keeps the button off until the preview is there", async () => {
    let answer: (value: unknown) => void = () => {};
    preview = () => new Promise((resolve) => (answer = resolve));
    await connect();
    expect(await screen.findByRole("button", { name: ADD })).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent("This can take a minute");
    answer(PREVIEW);
    await waitFor(() => expect(screen.getByRole("button", { name: ADD })).toBeEnabled());
  });

  it("switches on with the new login and closes", async () => {
    const { onOpenChange } = await connect();
    await screen.findByRole("region", { name: "Who sees it now" });
    fireEvent.click(screen.getByRole("button", { name: ADD }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(post).toHaveBeenCalledWith("/world/sources", {
      connectionId: "conn-1",
      credentialId: "cred-1",
    });
  });

  it("switches nothing on with Not now", async () => {
    const { onOpenChange } = await connect();
    fireEvent.click(await screen.findByRole("button", { name: "Not now" }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(post.mock.calls.some(([path]) => path === "/world/sources")).toBe(false);
  });

  it("stays open and says why when switching on is refused", async () => {
    switchOn = () => Promise.reject(new ApiError("x", 409, { detail: { code: "already_on" } }));
    const { onOpenChange } = await connect();
    await screen.findByRole("region", { name: "Who sees it now" });
    fireEvent.click(screen.getByRole("button", { name: ADD }));
    expect(await screen.findByRole("alert")).toHaveTextContent("already in the company overview");
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it("says why there is no preview, and asks again", async () => {
    preview = () => Promise.reject(new ApiError("x", 409, { detail: { code: "unreachable" } }));
    await connect();
    expect(await screen.findByRole("alert")).toHaveTextContent("The system cannot be reached.");
    expect(screen.getByRole("button", { name: ADD })).toBeDisabled();
    preview = () => Promise.resolve(PREVIEW);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.getByRole("button", { name: ADD })).toBeEnabled());
  });

  it("says that nobody sees it yet and links to the releases", async () => {
    preview = () =>
      Promise.resolve({
        ...PREVIEW,
        areas: PREVIEW.areas.map((area) => ({ ...area, departments: [] })),
      });
    await connect();
    expect(await screen.findByText(/No department may see this data yet/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Go to the departments" })).toHaveAttribute(
      "href",
      "/departments",
    );
    expect(screen.getByRole("button", { name: ADD })).toBeEnabled();
  });

  it("speaks German", async () => {
    window.localStorage.setItem("oc8-lang", "de");
    const onDone = vi.fn();
    const { WorldSwitchOnDialog } = await import("./world-switch-on");
    wrap(
      <WorldSwitchOnDialog
        connectionId="conn-1"
        system="Acme ERP"
        login={{ credentialId: "cred-1" }}
        loginName="ERP reader"
        onDone={onDone}
      />,
    );
    expect(await screen.findByRole("region", { name: "Wer es jetzt sieht" })).toHaveTextContent(
      "Kontakte: alle in Sales, Support",
    );
    expect(screen.getByText("Personen und Firmen: bis zu 1.200")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "In die Firmenübersicht aufnehmen" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Jetzt nicht" }));
    expect(onDone).toHaveBeenCalled();
  });

  it("does not appear for somebody without the permission", async () => {
    may.mockImplementation((permission: string) => permission !== "world:manage");
    await closesWithoutTheStep();
    expect(get).not.toHaveBeenCalledWith("/world/sources");
  });

  it("does not appear for a system without a map", () =>
    closesWithoutTheStep({ system: system({ world: false }) }));

  it("does not appear for a login of one agent or department", () =>
    closesWithoutTheStep({ defaultScope: "department" }));

  it("does not appear when the system is in the overview already", async () => {
    sources = [{ id: "s1", connectionId: "conn-1", state: "live" }];
    await closesWithoutTheStep();
  });

  it("does not appear while hiring", async () => {
    const { onOpenChange, onPending } = await connect({ pending: true });
    expect(onPending).toHaveBeenCalled();
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(previewed()).toBe(false);
  });

  it("does not appear in the welcome wizard's hire", () => closesWithoutTheStep({ hiring: true }));

  it("stays on Connections when the last system was connected", async () => {
    wrap(<ConnectSystemButton />);
    fireEvent.click(await screen.findByRole("button", { name: "Connect a system" }));
    fireEvent.click(await screen.findByRole("button", { name: /Acme ERP/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Test connection" }));
    await screen.findByText("Connected as ann");
    // From now on there is nothing left to connect.
    catalogue = [
      system({
        scopes: { agent: "org_has_login", department: "org_has_login", org: "org_has_login" },
      }),
    ];
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    expect(await screen.findByRole("region", { name: "Who sees it now" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Connect a system" })).toBeNull(),
    );
  });
});
