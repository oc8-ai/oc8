// On phones (below `md`) the sidebar is hidden and the full navigation opens
// as a drawer from a menu button in the header. The drawer and the desktop
// `<aside>` render the same `SidebarNavigation`, edition slots included.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Puzzle } from "lucide-react";
import type { MouseEvent, ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({
  mobile: true,
  pathname: "/agents",
  navigated: [] as string[],
  approvals: [] as unknown[],
  clarifications: [] as unknown[],
  own: [] as unknown[],
  denied: new Set<string>(),
  directory: true,
  world: undefined as { on: boolean; own?: boolean } | undefined,
}));

vi.mock("@/hooks/use-mobile", () => ({ useIsMobile: () => m.mobile }));

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    useRouterState: (opts: { select: (s: { location: { pathname: string } }) => unknown }) =>
      opts.select({ location: { pathname: m.pathname } }),
    useNavigate: () => vi.fn(),
    Outlet: () => null,
    Link: ({
      children,
      to,
      className,
      title,
      onClick,
    }: {
      children?: ReactNode;
      to?: string;
      className?: string;
      title?: string;
      onClick?: (e: MouseEvent<HTMLAnchorElement>) => void;
    }) => (
      <a
        href={to}
        className={className}
        title={title}
        onClick={(e) => {
          e.preventDefault();
          onClick?.(e);
          m.navigated.push(to ?? "");
        }}
      >
        {children}
      </a>
    ),
  };
});

vi.mock("@/lib/hooks", () => ({
  useAgents: () => ({ data: { items: [] } }),
  useApprovals: () => ({ data: m.approvals }),
  useClarifications: () => ({ data: m.clarifications }),
  useStanding: () => ({
    pending: false,
    seats: [],
    unrestricted: true,
    decidesEverywhere: false,
    unassigned: false,
    displayName: "Test User",
    role: "org_admin",
  }),
}));

vi.mock("@/lib/direct-access-api", () => ({
  useMyDirectAccessApprovals: () => ({ data: m.own }),
}));

vi.mock("@/lib/governance-hooks", () => ({
  useCan: () => (p: string) => !m.denied.has(p),
  useMay: () => (p: string) => !m.denied.has(p),
  useAssignedRoleName: () => null,
  useCallerCapabilities: () => null,
}));

vi.mock("@/lib/world-map-api", () => ({ useWorldState: () => ({ data: m.world }) }));
vi.mock("@/lib/directory-api", () => ({ useHasDirectory: () => m.directory }));

vi.mock("@/components/global-search", () => ({ GlobalSearch: () => null }));
vi.mock("@/components/copilot-dock", () => ({
  CopilotDock: () => <div data-testid="copilot-dock" />,
}));
vi.mock("@/components/inbox-sheets", () => ({
  NotificationsSheet: ({ open }: { open: boolean }) =>
    open ? <div data-testid="notifications-sheet" /> : null,
  OPEN_NOTIFICATIONS_EVENT: "oc8:open-notifications",
}));

import { api } from "@/lib/api";
import { AppShell } from "@/components/app-shell";
import { EditionCompositionProvider } from "@/edition/composition";
import { LanguageProvider } from "@/lib/i18n";

import { PAGES } from "../../e2e/mobile-pages.routes";

const edition = [
  {
    id: "test-edition",
    navigation: [
      {
        id: "edition-page",
        to: "/edition-page",
        label: { en: "Edition page", de: "Edition-Seite" },
        icon: Puzzle,
      },
    ],
    sidebarHeader: () => <div>Edition header</div>,
    sidebarFooter: () => <div>Edition footer</div>,
  },
];

function renderShell() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <EditionCompositionProvider extensions={edition}>
        <AppShell />
      </EditionCompositionProvider>
    </QueryClientProvider>,
  );
}

const menuButton = () => screen.queryByRole("button", { name: "Open menu" });

describe("AppShell navigation drawer on phones", () => {
  beforeEach(() => {
    m.mobile = true;
    m.pathname = "/agents";
    m.navigated = [];
  });

  it("puts a menu button in the header", () => {
    renderShell();
    const header = screen.getByRole("banner");
    expect(within(header).getByRole("button", { name: "Open menu" })).toBeInTheDocument();
  });

  it("opens every sidebar entry, edition items and slots included", async () => {
    renderShell();
    fireEvent.click(menuButton()!);
    const drawer = await screen.findByRole("dialog");
    const nav = within(within(drawer).getByRole("navigation"));
    for (const label of [
      "Office",
      "My work",
      "Oscar",
      "Company overview",
      "Who's who",
      "Departments",
      "Agents",
      "Skills",
      "Handoffs",
      "Flows",
      "Capas",
      "Knowledge",
      "Analytics",
      "Settings",
      "Edition page",
    ]) {
      expect(nav.getByText(label)).toBeInTheDocument();
    }
    expect(within(drawer).getByText("Edition header")).toBeInTheDocument();
    expect(within(drawer).getByText("Edition footer")).toBeInTheDocument();
  });

  it("has a phone check (e2e/mobile-pages.spec.ts) for every core sidebar page", async () => {
    renderShell();
    fireEvent.click(menuButton()!);
    const drawer = await screen.findByRole("dialog");
    const links = within(within(drawer).getByRole("navigation")).getAllByRole("link");
    const corePaths = links
      .map((a) => a.getAttribute("href"))
      .filter((href) => href !== "/edition-page");
    expect([...corePaths].sort()).toEqual(PAGES.map(([path]) => path).sort());
  });

  it("closes the drawer when a navigation entry is tapped, and navigates", async () => {
    renderShell();
    fireEvent.click(menuButton()!);
    const drawer = await screen.findByRole("dialog");
    fireEvent.click(within(within(drawer).getByRole("navigation")).getByText("Departments"));
    expect(m.navigated).toEqual(["/departments"]);
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("points each drawer section at the drawer's own panel", async () => {
    renderShell();
    fireEvent.click(menuButton()!);
    const drawer = await screen.findByRole("dialog");
    const toggles = within(drawer)
      .getAllByRole("button", { expanded: true })
      .filter((b) => b.hasAttribute("aria-controls"));
    expect(toggles.length).toBeGreaterThan(0);
    for (const toggle of toggles) {
      const id = toggle.getAttribute("aria-controls")!;
      expect(document.querySelectorAll(`[id="${id}"]`)).toHaveLength(1);
      expect(drawer).toContainElement(document.getElementById(id));
    }
  });

  it("does not reopen the drawer after a trip to desktop width", async () => {
    const { rerender } = renderShell();
    fireEvent.click(menuButton()!);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    const tree = () => (
      <QueryClientProvider client={new QueryClient()}>
        <EditionCompositionProvider extensions={edition}>
          <AppShell />
        </EditionCompositionProvider>
      </QueryClientProvider>
    );
    m.mobile = false;
    rerender(tree());
    m.mobile = true;
    rerender(tree());
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("has no menu button on desktop and keeps the sidebar as it was", () => {
    m.mobile = false;
    renderShell();
    expect(menuButton()).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    const aside = screen.getByRole("complementary");
    expect(aside).toHaveClass("hidden", "md:flex", "md:w-64");
    expect(within(aside).getByRole("button", { name: /collapse sidebar/i })).toBeInTheDocument();
    expect(within(aside).getByText("Edition header")).toBeInTheDocument();
    expect(within(aside).getByText("Edition page")).toBeInTheDocument();
    expect(within(aside).getByText("Edition footer")).toBeInTheDocument();
  });
});

describe("AppShell entry of the company overview", () => {
  beforeEach(() => {
    m.mobile = false;
    m.pathname = "/agents";
  });
  afterEach(() => {
    m.denied.clear();
    m.world = undefined;
  });
  const entry = () => {
    renderShell();
    return screen.queryByText("Company overview");
  };

  it("is there for a person who has the overview", () => {
    m.denied.add("world:manage");
    m.world = { on: true };
    expect(entry()).toBeInTheDocument();
  });

  it("is not there for them while it is off, nor before that is known", () => {
    m.denied.add("world:manage");
    expect(entry()).not.toBeInTheDocument();
    m.world = { on: false };
    expect(entry()).not.toBeInTheDocument();
  });

  it("is there for who has only something of their own in it", () => {
    m.denied.add("world:manage");
    m.world = { on: false, own: true };
    expect(entry()).toBeInTheDocument();
  });

  it("is there for who can switch it on", () => {
    m.world = { on: false };
    expect(entry()).toBeInTheDocument();
  });

  it("needs no right for what is somebody's own", () => {
    m.denied.add("world:view");
    m.world = { on: false, own: true };
    expect(entry()).toBeInTheDocument();
  });

  it("needs the right to see it, whatever else somebody may do", () => {
    m.denied.add("world:view");
    m.world = { on: true };
    expect(entry()).not.toBeInTheDocument();
  });
});

describe("AppShell entry of who's who", () => {
  afterEach(() => {
    m.directory = true;
    m.mobile = true;
  });

  it.each([true, false])("is there only for who has it (%s)", (has) => {
    m.mobile = false;
    m.directory = has;
    renderShell();
    expect(screen.queryAllByText("Who's who")).toHaveLength(has ? 1 : 0);
  });
});

describe("AppShell navigation drawer in German", () => {
  beforeEach(() => {
    m.mobile = true;
    m.pathname = "/agents";
    localStorage.setItem("oc8-lang", "de");
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it("labels the menu button in German", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <LanguageProvider>
          <AppShell />
        </LanguageProvider>
      </QueryClientProvider>,
    );
    expect(await screen.findByRole("button", { name: "Menü öffnen" })).toBeInTheDocument();
  });
});

describe("AppShell tab bar on phones", () => {
  beforeEach(() => {
    m.mobile = true;
    m.pathname = "/agents";
    m.navigated = [];
    m.approvals = [];
    m.clarifications = [];
    m.denied = new Set();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const tabBar = () => screen.queryByRole("navigation", { name: "Tabs" });
  const dock = () => screen.queryByTestId("copilot-dock");

  it("shows the tab bar instead of the floating Copilot, and pages end above it", () => {
    renderShell();
    expect(tabBar()).toBeInTheDocument();
    expect(dock()).not.toBeInTheDocument();
    const main = screen.getByRole("main");
    expect(main.className).not.toContain("7rem");
    expect(main.parentElement).toHaveClass("pb-[calc(3.5rem+env(safe-area-inset-bottom,0px))]");
  });

  it("keeps a full-height page above the tab bar", () => {
    m.pathname = "/approvals";
    renderShell();
    const column = screen.getByRole("main").parentElement!;
    expect(column).toHaveClass("h-dvh", "pb-[calc(3.5rem+env(safe-area-inset-bottom,0px))]");
  });

  it("counts the same waiting work on Approvals as the header's My work badge", () => {
    m.approvals = [{ id: "a1" }, { id: "a2" }];
    m.clarifications = [{ id: "c1" }];
    renderShell();
    const tab = within(tabBar()!).getByRole("link", { name: /Approvals/ });
    expect(within(tab).getByText("3")).toBeInTheDocument();
  });

  it("counts the person's own waiting cards too, each once", () => {
    m.approvals = [{ id: "a1" }, { id: "own1" }];
    m.clarifications = [];
    m.own = [
      { id: "own1", status: "pending" },
      { id: "own2", status: "pending" },
      { id: "own3", status: "approved" },
    ];
    renderShell();
    m.own = [];
    const tab = within(tabBar()!).getByRole("link", { name: /Approvals/ });
    expect(within(tab).getByText("3")).toBeInTheDocument();
  });

  it("has three tabs and no Menu tab; the drawer opens from the header button", async () => {
    renderShell();
    const bar = within(tabBar()!);
    expect(bar.getAllByRole("link")).toHaveLength(3);
    expect(bar.queryByRole("button", { name: "Menu" })).not.toBeInTheDocument();
    fireEvent.click(menuButton()!);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("has no Copilot tab for a member without copilot:use", () => {
    m.denied = new Set(["copilot:use"]);
    renderShell();
    const bar = tabBar()!;
    expect(within(bar).queryByRole("link", { name: "Oscar" })).not.toBeInTheDocument();
    expect(within(bar).getByRole("link", { name: "Runs" })).toBeInTheDocument();
    expect(bar).toHaveClass("grid-cols-2");
  });

  it("has no Runs tab for a member without run:view", () => {
    m.denied = new Set(["run:view"]);
    renderShell();
    const bar = tabBar()!;
    expect(within(bar).queryByRole("link", { name: "Runs" })).not.toBeInTheDocument();
    expect(within(bar).getByRole("link", { name: "Oscar" })).toBeInTheDocument();
    expect(within(bar).getByRole("link", { name: /Approvals/ })).toBeInTheDocument();
    expect(bar).toHaveClass("grid-cols-2");
  });

  it("drops the tab bar and its room while the keyboard is open, then restores them", async () => {
    const listeners = new Set<() => void>();
    const vv = {
      width: 390,
      height: 844,
      offsetTop: 0,
      scale: 1,
      addEventListener: (_t: string, fn: () => void) => listeners.add(fn),
      removeEventListener: (_t: string, fn: () => void) => listeners.delete(fn),
    };
    vi.spyOn(window, "innerHeight", "get").mockReturnValue(844);
    Object.defineProperty(window, "visualViewport", { value: vv, configurable: true });
    m.pathname = "/oscar";
    renderShell();
    const room = "pb-[calc(3.5rem+env(safe-area-inset-bottom,0px))]";
    expect(screen.getByRole("main").parentElement).toHaveClass(room);
    vv.height = 508;
    act(() => listeners.forEach((fn) => fn()));
    await waitFor(() => expect(tabBar()).not.toBeInTheDocument());
    const column = screen.getByRole("main").parentElement!;
    expect(column).not.toHaveClass(room);
    // Not the bar's inset: only the keyboard's, without the safe area it covers.
    expect(column.className).not.toContain("-3.5rem");
    expect(column).toHaveClass(
      "[--bottom-inset:var(--keyboard-inset,0px)]",
      "[--composer-pad:0px]",
    );
    // The floating Copilot does not come back for the keyboard's sake.
    expect(dock()).not.toBeInTheDocument();
    vv.height = 844;
    act(() => listeners.forEach((fn) => fn()));
    await waitFor(() => expect(tabBar()).toBeInTheDocument());
    expect(screen.getByRole("main").parentElement).toHaveClass(room);
    expect(screen.getByRole("main").parentElement).not.toHaveClass("[--composer-pad:0px]");
    Reflect.deleteProperty(window, "visualViewport");
  });

  it("has no tab bar inside a frame, where the floating Copilot stays", () => {
    // `window.top` cannot be redefined in jsdom; a different `self` reads the same.
    vi.stubGlobal("self", {});
    renderShell();
    expect(tabBar()).not.toBeInTheDocument();
    expect(dock()).toBeInTheDocument();
    expect(screen.getByRole("main").parentElement).not.toHaveClass(
      "pb-[calc(3.5rem+env(safe-area-inset-bottom,0px))]",
    );
  });

  it("keeps the floating Copilot and no tab bar on desktop", () => {
    m.mobile = false;
    renderShell();
    expect(tabBar()).not.toBeInTheDocument();
    expect(dock()).toBeInTheDocument();
    expect(screen.getByRole("main")).toHaveClass("pb-[calc(7rem+env(safe-area-inset-bottom,0px))]");
  });
});

describe("AppShell header on phones", () => {
  beforeEach(() => {
    m.mobile = true;
    m.pathname = "/agents";
    m.approvals = [];
    m.clarifications = [];
    m.denied = new Set();
    m.navigated = [];
  });

  const header = () => screen.getByRole("banner");
  const bells = () =>
    within(header()).queryAllByRole("button", { name: /alerts|notifications|benachrichtigungen/i });

  it("shows the menu, a compact title and one bell elsewhere", () => {
    renderShell();
    const h = within(header());
    expect(h.getByRole("button", { name: "Open menu" })).toBeInTheDocument();
    const title = h.getByRole("heading", { level: 1 });
    expect(title).toHaveTextContent("Agents");
    expect(title).toHaveClass("text-lg", "truncate");
    expect(header().querySelector("p")).toBeNull();
    expect(bells()).toHaveLength(1);
    expect(h.queryByRole("button", { name: /my work/i })).not.toBeInTheDocument();
    expect(h.queryByRole("button", { name: /light mode|dark mode/i })).not.toBeInTheDocument();
    expect(h.queryByRole("button", { name: "Sign out" })).not.toBeInTheDocument();
    expect(h.queryByRole("button", { name: "Change language" })).not.toBeInTheDocument();
    expect(header().querySelector('a[href="/profile"]')).toBeNull();
    // One line, clear of the notch.
    expect(header()).not.toHaveClass("flex-wrap");
    expect(header().className).toContain("env(safe-area-inset-top");
  });

  it("shows the menu, the Copilot with its octopus and New chat on /oscar", () => {
    m.pathname = "/oscar";
    renderShell();
    const h = within(header());
    expect(h.getByRole("button", { name: "Open menu" })).toBeInTheDocument();
    expect(h.getByText("Oscar")).toBeInTheDocument();
    expect(
      header().querySelector('[data-avatar-state] img[src="/octopus_oc8.svg"]'),
    ).not.toBeNull();
    expect(h.getByRole("button", { name: "New chat" })).toBeInTheDocument();
    expect(h.queryByRole("heading", { level: 1 })).not.toBeInTheDocument();
    expect(bells()).toHaveLength(0);
  });

  it("keeps theme, language, profile and sign-out in the drawer footer", async () => {
    renderShell();
    fireEvent.click(menuButton()!);
    const drawer = await screen.findByRole("dialog");
    const footer = within(within(drawer).getByTestId("drawer-footer"));
    expect(footer.getByText("Test User").closest("a")).toHaveAttribute("href", "/profile");
    expect(footer.getByText("Test User")).toBeInTheDocument();
    expect(footer.getByRole("button", { name: /light mode|dark mode/i })).toBeInTheDocument();
    expect(footer.getByRole("button", { name: "Change language" })).toBeInTheDocument();
    expect(footer.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
  });

  it("opens the notifications sheet from the drawer footer, with the unread count", async () => {
    vi.spyOn(api, "get").mockImplementation(async (path: string) =>
      path.startsWith("/notifications/unread-count")
        ? ({ count: 4 } as never)
        : ({ items: [] } as never),
    );
    m.pathname = "/oscar";
    renderShell();
    expect(screen.queryByTestId("notifications-sheet")).not.toBeInTheDocument();
    fireEvent.click(menuButton()!);
    const drawer = await screen.findByRole("dialog");
    const entry = within(within(drawer).getByTestId("drawer-footer")).getByRole("button", {
      name: /Notifications/,
    });
    await waitFor(() => expect(entry).toHaveTextContent("4"));
    fireEvent.click(entry);
    expect(await screen.findByTestId("notifications-sheet")).toBeInTheDocument();
  });

  it("opens the same sheet from the one header bell, badged with the unread count", async () => {
    vi.spyOn(api, "get").mockImplementation(async (path: string) =>
      path.startsWith("/notifications/unread-count")
        ? ({ count: 3 } as never)
        : ({ items: [] } as never),
    );
    renderShell();
    const [bell] = bells();
    await waitFor(() => expect(bell).toHaveTextContent("3"));
    fireEvent.click(bell);
    expect(await screen.findByTestId("notifications-sheet")).toBeInTheDocument();
  });

  it("toggles the theme from the drawer footer", async () => {
    renderShell();
    fireEvent.click(menuButton()!);
    const drawer = await screen.findByRole("dialog");
    const toggle = within(within(drawer).getByTestId("drawer-footer")).getByRole("button", {
      name: /light mode|dark mode/i,
    });
    const before = toggle.getAttribute("aria-label");
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-label")).not.toBe(before);
  });

  it("keeps the desktop header as it was", () => {
    m.mobile = false;
    renderShell();
    const h = within(header());
    expect(header()).toHaveClass("flex-wrap", "py-4", "md:px-8");
    expect(h.getByRole("heading", { level: 1 })).toHaveClass("text-2xl", "md:text-3xl");
    expect(header().querySelector("p")).not.toBeNull();
    expect(h.getAllByRole("button", { name: /my work/i }).length).toBeGreaterThan(0);
    expect(h.getByRole("button", { name: /light mode|dark mode/i })).toBeInTheDocument();
    expect(h.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
    expect(h.getByRole("button", { name: "Change language" })).toBeInTheDocument();
    expect(header().querySelector('a[href="/profile"]')).not.toBeNull();
    expect(screen.queryByTestId("drawer-footer")).not.toBeInTheDocument();
  });
});
