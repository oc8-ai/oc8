// Task (2026-09-28, sidebar-collapse spec): the sidebar `<aside>` gets an
// icon-rail collapse toggle with a two-mechanism state split --
// `usePersistedSidebarCollapsed`'s own doc comment in app-shell.tsx has the
// full rationale. This file pins the four behaviours from that spec's test
// list:
//   1. a non-workspace route with no stored preference renders expanded
//   2. clicking the toggle there collapses AND persists to localStorage
//   3. /workspace always renders collapsed, even overriding a persisted
//      `userCollapsed: false`
//   4. expanding while on /workspace is a same-visit-only override: a fresh
//      mount (simulating a fresh navigation) starts collapsed again, and
//      never touches the persisted key
//
// Heavy, unrelated pieces of the shell (GlobalSearch, CopilotDock, the
// notifications sheet) are stubbed out entirely -- this test only cares
// about the `<aside>`, and none of the three are touched by this feature.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const routerState = vi.hoisted(() => ({ pathname: "/agents" }));

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    useRouterState: (opts: { select: (s: { location: { pathname: string } }) => unknown }) =>
      opts.select({ location: { pathname: routerState.pathname } }),
    useNavigate: () => vi.fn(),
    Outlet: () => null,
    Link: ({
      children,
      to,
      className,
      title,
    }: {
      children?: ReactNode;
      to?: string;
      className?: string;
      title?: string;
    }) => (
      <a href={to} className={className} title={title}>
        {children}
      </a>
    ),
  };
});

vi.mock("@/lib/hooks", () => ({
  useAgents: () => ({ data: { items: [] } }),
  useApprovals: () => ({ data: [] }),
  useClarifications: () => ({ data: [] }),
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

const allowed = vi.hoisted(() => ({ copilot: true }));
vi.mock("@/lib/governance-hooks", () => ({
  useCan: () => (key: string) => key !== "copilot:use" || allowed.copilot,
  useMay: () => () => true,
  useAssignedRoleName: () => null,
  useCallerCapabilities: () => null,
}));

vi.mock("@/lib/directory-api", () => ({ useHasDirectory: () => false }));
vi.mock("@/lib/world-map-api", () => ({ useWorldState: () => ({ data: undefined }) }));

// Out of scope for this feature (brief: "Do not touch CopilotDock,
// GlobalSearch, or anything in <header>/<main>") and each pulls in its own
// unrelated hooks -- stubbed so this test only exercises the sidebar.
vi.mock("@/components/global-search", () => ({ GlobalSearch: () => null }));
vi.mock("@/components/copilot-dock", () => ({ CopilotDock: () => null }));
vi.mock("@/components/inbox-sheets", () => ({
  NotificationsSheet: () => null,
  OPEN_NOTIFICATIONS_EVENT: "oc8:open-notifications",
}));

// Stubbed to markers: what is asserted is where the shell mounts them.
vi.mock("@/components/install-hint", () => ({
  InstallHint: () => <div data-testid="install-hint" />,
}));
vi.mock("@/components/push-enable-card", () => ({
  PushEnableCard: ({ compact }: { compact?: boolean }) => (
    <div data-testid="push-card" data-compact={String(!!compact)} />
  ),
}));

import { AppShell } from "@/components/app-shell";

function renderShell() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <AppShell />
    </QueryClientProvider>,
  );
}

// Scoped to the sidebar's own `<nav>` landmark -- the header renders a page
// title ("Agents", "Departments", ...) that collides with the nav's own
// link labels by plain text, so an unscoped `getByText` matches both.
function sidebarNav() {
  return within(screen.getByRole("navigation"));
}

describe("AppShell sidebar collapse", () => {
  beforeEach(() => {
    routerState.pathname = "/agents";
    localStorage.clear();
  });

  it("renders expanded on a non-workspace route with no stored preference", () => {
    renderShell();
    expect(sidebarNav().getByText("Agents")).toBeInTheDocument();
    expect(sidebarNav().getByText("Departments")).toBeInTheDocument();
  });

  it("clicking the toggle collapses the sidebar and persists the choice", () => {
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: /collapse sidebar/i }));

    expect(sidebarNav().queryByText("Agents")).not.toBeInTheDocument();
    expect(sidebarNav().queryByText("Departments")).not.toBeInTheDocument();
    expect(localStorage.getItem("oc8-sidebar-collapsed")).toBe("1");
  });

  it("renders collapsed on /workspace even when userCollapsed is persisted false", () => {
    localStorage.setItem("oc8-sidebar-collapsed", "0");
    routerState.pathname = "/workspace";
    renderShell();

    expect(sidebarNav().queryByText("Agents")).not.toBeInTheDocument();
    expect(sidebarNav().queryByText("Departments")).not.toBeInTheDocument();
  });

  it("expanding on /workspace is a same-visit override that resets on a fresh mount", () => {
    routerState.pathname = "/workspace";
    const { unmount } = renderShell();

    fireEvent.click(screen.getByRole("button", { name: /expand sidebar/i }));
    expect(sidebarNav().getByText("Agents")).toBeInTheDocument();
    expect(sidebarNav().getByText("Departments")).toBeInTheDocument();

    unmount();
    // The workspace-local override is component state, not storage -- it
    // must not have written anything to the persisted key.
    expect(localStorage.getItem("oc8-sidebar-collapsed")).toBeNull();

    renderShell();
    expect(sidebarNav().queryByText("Agents")).not.toBeInTheDocument();
    expect(sidebarNav().queryByText("Departments")).not.toBeInTheDocument();
    expect(localStorage.getItem("oc8-sidebar-collapsed")).toBeNull();
  });

  it("puts the toggle in the header row beside the logo, and keeps it there collapsed", () => {
    renderShell();
    const logo = screen.getByAltText("oc8");
    const collapse = screen.getByRole("button", { name: /collapse sidebar/i });
    expect(collapse).toHaveAttribute("aria-expanded", "true");
    // Same row as the logo, after it -- not at the foot of the sidebar.
    expect(collapse.parentElement).toBe(logo.parentElement);
    expect(logo.compareDocumentPosition(collapse) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(
      screen.getByRole("navigation").compareDocumentPosition(collapse) &
        Node.DOCUMENT_POSITION_PRECEDING,
    ).toBeTruthy();

    fireEvent.click(collapse);
    const expand = screen.getByRole("button", { name: /expand sidebar/i });
    expect(expand).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByAltText("oc8")).not.toBeInTheDocument();
    expect(
      screen.getByRole("navigation").compareDocumentPosition(expand) &
        Node.DOCUMENT_POSITION_PRECEDING,
    ).toBeTruthy();
    // One toggle, not a second one left at the bottom.
    expect(screen.getAllByRole("button", { name: /(expand|collapse) sidebar/i })).toHaveLength(1);
    expand.focus();
    expect(expand).toHaveFocus();
  });

  it("has no tagline under the logo", () => {
    renderShell();
    expect(screen.queryByText("Control Panel")).not.toBeInTheDocument();
    expect(screen.queryByText("Leitstand")).not.toBeInTheDocument();
  });
});

describe("AppShell room under the floating Copilot button", () => {
  beforeEach(() => {
    localStorage.clear();
    allowed.copilot = true;
  });

  it("keeps no room when the member has no Copilot (the button never renders)", () => {
    allowed.copilot = false;
    routerState.pathname = "/costs";
    renderShell();
    expect(screen.getByRole("main").className).not.toContain("pb-[calc(7rem");
  });

  // The 1440x900 live check: the button covered the last column of the Cost
  // Center's "Per employee" table, with no way to scroll it out from under.
  it("pads the bottom of pages that show the button", () => {
    routerState.pathname = "/costs";
    renderShell();
    const main = screen.getByRole("main");
    expect(main.className).toContain("pb-[calc(7rem+env(safe-area-inset-bottom,0px))]");
    expect(main.className).toContain("md:pb-[calc(7rem+env(safe-area-inset-bottom,0px))]");
  });

  it("keeps header, sidebar and page clear of a landscape notch", () => {
    routerState.pathname = "/costs";
    const { container } = renderShell();
    expect(container.firstElementChild).toHaveClass(
      "pl-[env(safe-area-inset-left)]",
      "pr-[env(safe-area-inset-right)]",
    );
  });

  it("leaves the Copilot page and the workspace without it (no button there)", () => {
    for (const pathname of ["/oscar", "/workspace"]) {
      routerState.pathname = pathname;
      const { unmount } = renderShell();
      expect(screen.getByRole("main").className).not.toContain("pb-[calc(7rem");
      unmount();
    }
  });
});

describe("AppShell browser chrome colour", () => {
  beforeEach(() => {
    localStorage.clear();
    document.head.innerHTML =
      '<meta name="theme-color" media="(prefers-color-scheme: light)" content="#f5f7fb">' +
      '<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#1b1f27">';
  });

  const colours = () =>
    [...document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]')].map(
      (m) => m.content,
    );

  it("follows the theme the member picked, not the OS scheme", () => {
    localStorage.setItem("bf-theme", "light");
    renderShell();
    expect(colours()).toEqual(["#f5f7fb", "#f5f7fb"]);

    fireEvent.click(screen.getByRole("button", { name: /switch to dark mode/i }));
    expect(colours()).toEqual(["#1b1f27", "#1b1f27"]);
  });
});

describe("AppShell install hint and push card slot", () => {
  afterEach(() => vi.unstubAllGlobals());

  const atWidth = (phone: boolean) =>
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query: string) => ({
        matches: phone && query.includes("max-width: 767px"),
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    );

  it("shows both on other pages", () => {
    atWidth(true);
    routerState.pathname = "/agents";
    renderShell();
    expect(screen.getByTestId("install-hint")).toBeInTheDocument();
    expect(screen.getByTestId("push-card")).toHaveAttribute("data-compact", "false");
  });

  it("on the phone Copilot: only the compact push card, no install hint", () => {
    atWidth(true);
    routerState.pathname = "/oscar";
    renderShell();
    expect(screen.queryByTestId("install-hint")).not.toBeInTheDocument();
    expect(screen.getByTestId("push-card")).toHaveAttribute("data-compact", "true");
  });

  it("on the desktop Copilot: the install hint too", () => {
    atWidth(false);
    routerState.pathname = "/oscar";
    renderShell();
    expect(screen.getByTestId("install-hint")).toBeInTheDocument();
  });
});
