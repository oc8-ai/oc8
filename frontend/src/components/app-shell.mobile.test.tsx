// On phones (below `md`) the sidebar is hidden and the full navigation opens
// as a drawer from a menu button in the header. The drawer and the desktop
// `<aside>` render the same `SidebarNavigation`, edition slots included.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Puzzle } from "lucide-react";
import type { MouseEvent, ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({ mobile: true, pathname: "/agents", navigated: [] as string[] }));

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

vi.mock("@/lib/governance-hooks", () => ({
  useCan: () => () => true,
  useMay: () => () => true,
  useAssignedRoleName: () => null,
  useCallerCapabilities: () => null,
}));

vi.mock("@/components/global-search", () => ({ GlobalSearch: () => null }));
vi.mock("@/components/copilot-dock", () => ({ CopilotDock: () => null }));
vi.mock("@/components/inbox-sheets", () => ({
  NotificationsSheet: () => null,
  OPEN_NOTIFICATIONS_EVENT: "oc8:open-notifications",
}));

import { AppShell } from "@/components/app-shell";
import { EditionCompositionProvider } from "@/edition/composition";
import { LanguageProvider } from "@/lib/i18n";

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
      "Copilot",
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

  it("closes the drawer when a navigation entry is tapped, and navigates", async () => {
    renderShell();
    fireEvent.click(menuButton()!);
    const drawer = await screen.findByRole("dialog");
    fireEvent.click(within(within(drawer).getByRole("navigation")).getByText("Departments"));
    expect(m.navigated).toEqual(["/departments"]);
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

describe("AppShell navigation drawer in German", () => {
  beforeEach(() => {
    m.mobile = true;
    m.pathname = "/agents";
    localStorage.setItem("oc8-lang", "de");
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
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
