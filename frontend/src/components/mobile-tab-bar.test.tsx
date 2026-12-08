// On phones a bottom tab bar reaches the four things done on the go: the
// Copilot, the approvals waiting, the runs, and the full menu (the drawer).
import { fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({ pathname: "/agents" }));

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    useRouterState: (opts: { select: (s: { location: { pathname: string } }) => unknown }) =>
      opts.select({ location: { pathname: m.pathname } }),
    Link: ({
      children,
      to,
      className,
      onClick,
      ...rest
    }: {
      children?: ReactNode;
      to?: string;
      className?: string;
      onClick?: () => void;
      "aria-current"?: "page";
    }) => (
      <a href={to} className={className} onClick={onClick} aria-current={rest["aria-current"]}>
        {children}
      </a>
    ),
  };
});

import { MobileNavContext } from "@/components/mobile-nav-context";
import { MobileTabBar } from "@/components/mobile-tab-bar";
import { LanguageProvider } from "@/lib/i18n";
import { activeMobileTab } from "@/lib/mobile-shell";

const originalWidth = window.innerWidth;

function setWidth(px: number) {
  Object.defineProperty(window, "innerWidth", { configurable: true, value: px });
}

function renderBar(
  workCount: number,
  openNav = vi.fn(),
  { showsCopilot = true, showsRuns = true, navOpen = false } = {},
) {
  render(
    <MobileNavContext.Provider value={{ openNav, navOpen }}>
      <MobileTabBar workCount={workCount} showsCopilot={showsCopilot} showsRuns={showsRuns} />
    </MobileNavContext.Provider>,
  );
  return openNav;
}

describe("activeMobileTab", () => {
  it.each([
    ["/copilot", "copilot"],
    ["/copilot/abc", "copilot"],
    ["/approvals", "approvals"],
    ["/approvals/x", "approvals"],
    ["/activity", "runs"],
    ["/activity/42", "runs"],
    ["/", null],
    ["/workspace", null],
    ["/agents", null],
    ["/costs", null],
  ] as const)("%s → %s", (path, tab) => {
    expect(activeMobileTab(path)).toBe(tab);
  });
});

describe("MobileTabBar", () => {
  beforeEach(() => {
    m.pathname = "/agents";
    setWidth(390);
  });
  afterEach(() => {
    setWidth(originalWidth);
    vi.unstubAllGlobals();
  });

  it("shows the four tabs", () => {
    renderBar(0);
    const bar = screen.getByRole("navigation");
    expect(within(bar).getByRole("link", { name: "Copilot" })).toHaveAttribute("href", "/copilot");
    expect(within(bar).getByRole("link", { name: "Approvals" })).toHaveAttribute(
      "href",
      "/approvals",
    );
    expect(within(bar).getByRole("link", { name: "Runs" })).toHaveAttribute("href", "/activity");
    expect(within(bar).getByRole("button", { name: "Menu" })).toBeInTheDocument();
    expect(bar).toHaveClass("grid-cols-4");
  });

  it("leaves out the Copilot tab when the caller may not use it", () => {
    renderBar(0, vi.fn(), { showsCopilot: false });
    const bar = screen.getByRole("navigation");
    expect(within(bar).queryByRole("link", { name: "Copilot" })).not.toBeInTheDocument();
    expect(within(bar).getByRole("link", { name: "Runs" })).toBeInTheDocument();
    expect(bar).toHaveClass("grid-cols-3");
  });

  it("leaves out the Runs tab when the caller may not see runs", () => {
    renderBar(0, vi.fn(), { showsRuns: false });
    const bar = screen.getByRole("navigation");
    expect(within(bar).queryByRole("link", { name: "Runs" })).not.toBeInTheDocument();
    expect(within(bar).getByRole("link", { name: "Copilot" })).toBeInTheDocument();
    expect(bar).toHaveClass("grid-cols-3");
  });

  it("always keeps Approvals and Menu", () => {
    renderBar(0, vi.fn(), { showsCopilot: false, showsRuns: false });
    const bar = screen.getByRole("navigation");
    expect(within(bar).getByRole("link", { name: "Approvals" })).toBeInTheDocument();
    expect(within(bar).getByRole("button", { name: "Menu" })).toBeInTheDocument();
    expect(bar).toHaveClass("grid-cols-2");
  });

  it("says the menu tab opens a dialog and whether it is open", () => {
    renderBar(0, vi.fn(), { navOpen: true });
    const menu = screen.getByRole("button", { name: "Menu" });
    expect(menu).toHaveAttribute("aria-haspopup", "dialog");
    expect(menu).toHaveAttribute("aria-expanded", "true");
  });

  it("marks the current tab and no other", () => {
    m.pathname = "/activity";
    renderBar(0);
    expect(screen.getByRole("link", { name: "Runs" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "Copilot" })).not.toHaveAttribute("aria-current");
    expect(screen.getByRole("link", { name: "Approvals" })).not.toHaveAttribute("aria-current");
  });

  it("shows the waiting work on the approvals tab", () => {
    renderBar(3);
    const tab = screen.getByRole("link", { name: /Approvals/ });
    expect(within(tab).getByText("3")).toBeInTheDocument();
  });

  it("pops the badge when the count rises, not when it falls or stays", () => {
    const view = render(
      <MobileNavContext.Provider value={{ openNav: vi.fn(), navOpen: false }}>
        <MobileTabBar workCount={2} showsCopilot showsRuns />
      </MobileNavContext.Provider>,
    );
    const again = (n: number) =>
      view.rerender(
        <MobileNavContext.Provider value={{ openNav: vi.fn(), navOpen: false }}>
          <MobileTabBar workCount={n} showsCopilot showsRuns />
        </MobileNavContext.Provider>,
      );
    expect(screen.getByTestId("tab-badge")).not.toHaveClass("badge-pop");
    again(3);
    expect(screen.getByTestId("tab-badge")).toHaveClass("badge-pop");
    again(1);
    expect(screen.getByTestId("tab-badge")).not.toHaveClass("badge-pop");
    again(1);
    expect(screen.getByTestId("tab-badge")).not.toHaveClass("badge-pop");
  });

  it("springs the icon of a tab that becomes current, not on first load", () => {
    m.pathname = "/copilot";
    const view = render(
      <MobileNavContext.Provider value={{ openNav: vi.fn(), navOpen: false }}>
        <MobileTabBar workCount={0} showsCopilot showsRuns />
      </MobileNavContext.Provider>,
    );
    expect(view.container.querySelector(".tab-spring")).toBeNull();
    m.pathname = "/activity";
    view.rerender(
      <MobileNavContext.Provider value={{ openNav: vi.fn(), navOpen: false }}>
        <MobileTabBar workCount={0} showsCopilot showsRuns />
      </MobileNavContext.Provider>,
    );
    const runs = screen.getByRole("link", { name: "Runs" });
    expect(runs.querySelector(".tab-spring")).not.toBeNull();
    expect(screen.getByRole("link", { name: "Copilot" }).querySelector(".tab-spring")).toBeNull();
  });

  it("does not pop the badge for the first count after load", () => {
    renderBar(4);
    expect(screen.getByTestId("tab-badge")).not.toHaveClass("badge-pop");
  });

  it("takes the badge baseline from the first loaded count", () => {
    const bar = (n: number, ready: boolean) => (
      <MobileNavContext.Provider value={{ openNav: vi.fn(), navOpen: false }}>
        <MobileTabBar workCount={n} workCountReady={ready} showsCopilot showsRuns />
      </MobileNavContext.Provider>
    );
    const view = render(bar(0, false));
    view.rerender(bar(4, true));
    expect(screen.getByTestId("tab-badge")).not.toHaveClass("badge-pop");
    view.rerender(bar(5, true));
    expect(screen.getByTestId("tab-badge")).toHaveClass("badge-pop");
  });

  it("buzzes on a press of a tab, not when the current tab changes by itself", () => {
    const vibrate = vi.fn(() => true);
    vi.stubGlobal("navigator", { vibrate });
    m.pathname = "/copilot";
    const view = render(
      <MobileNavContext.Provider value={{ openNav: vi.fn(), navOpen: false }}>
        <MobileTabBar workCount={0} showsCopilot showsRuns />
      </MobileNavContext.Provider>,
    );
    m.pathname = "/activity";
    view.rerender(
      <MobileNavContext.Provider value={{ openNav: vi.fn(), navOpen: false }}>
        <MobileTabBar workCount={0} showsCopilot showsRuns />
      </MobileNavContext.Provider>,
    );
    expect(vibrate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("link", { name: "Copilot" }));
    expect(vibrate).toHaveBeenCalledWith(10);
  });

  it("shows no badge when nothing waits", () => {
    renderBar(0);
    const tab = screen.getByRole("link", { name: "Approvals" });
    expect(within(tab).queryByText("0")).not.toBeInTheDocument();
  });

  it("opens the navigation drawer from the menu tab", () => {
    const openNav = renderBar(0);
    fireEvent.click(screen.getByRole("button", { name: "Menu" }));
    expect(openNav).toHaveBeenCalledTimes(1);
  });

  it("is not shown when oc8 runs inside a frame", () => {
    // `window.top` cannot be redefined in jsdom; a different `self` reads the same.
    vi.stubGlobal("self", {});
    renderBar(2);
    expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
  });

  it("is not shown on desktop (768 px and wider)", () => {
    setWidth(768);
    renderBar(2);
    expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
  });
});

describe("MobileTabBar in German", () => {
  beforeEach(() => {
    m.pathname = "/copilot";
    setWidth(390);
    localStorage.setItem("oc8-lang", "de");
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
  });
  afterEach(() => {
    setWidth(originalWidth);
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it("labels the tabs in German", async () => {
    render(
      <LanguageProvider>
        <MobileTabBar workCount={0} showsCopilot showsRuns />
      </LanguageProvider>,
    );
    expect(await screen.findByRole("link", { name: "Freigaben" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Copilot" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Läufe" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Menü" })).toBeInTheDocument();
  });
});
