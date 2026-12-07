import { Link, useRouterState } from "@tanstack/react-router";
import { Activity, Menu, ShieldCheck, Sparkles } from "lucide-react";
import { useMobileNav } from "@/components/mobile-nav-context";
import { useT } from "@/lib/i18n";
import { activeMobileTab, useShowsMobileTabBar, type MobileTab } from "@/lib/mobile-shell";
import { cn } from "@/lib/utils";

const tabClass =
  "flex h-14 min-w-0 flex-col items-center justify-center gap-0.5 text-[11px] font-medium transition-colors";

// Literal classes, so Tailwind sees them. Approvals and Menu always show.
const columns: Record<number, string> = { 2: "grid-cols-2", 3: "grid-cols-3", 4: "grid-cols-4" };

/** The phone's bottom tab bar: Copilot · Approvals · Runs · Menu. A tab whose
 *  sidebar entry the caller is not shown is left out (`showsCopilot`,
 *  `showsRuns`), so no tab leads to a page the caller cannot use. */
export function MobileTabBar({
  workCount,
  showsCopilot,
  showsRuns,
}: {
  workCount: number;
  showsCopilot: boolean;
  showsRuns: boolean;
}) {
  const t = useT();
  const { openNav, navOpen } = useMobileNav();
  const pathname = useRouterState({ select: (s) => s.location.pathname });
  const shows = useShowsMobileTabBar();
  if (!shows) return null;

  const active = activeMobileTab(pathname);
  const tone = (tab: MobileTab) =>
    active === tab ? "text-primary" : "text-muted-foreground hover:text-foreground";
  // Set here rather than left to the router, so the lit tab and `aria-current`
  // follow the one rule `activeMobileTab` states.
  const current = (tab: MobileTab) => (active === tab ? ("page" as const) : undefined);
  const count = 2 + Number(showsCopilot) + Number(showsRuns);

  return (
    <nav
      aria-label={t("Tabs", "Tabs")}
      className={cn(
        "fixed inset-x-0 bottom-0 z-30 grid border-t border-border bg-background/95 pb-[env(safe-area-inset-bottom)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)] backdrop-blur md:hidden",
        columns[count],
      )}
    >
      {showsCopilot && (
        <Link
          to="/copilot"
          aria-current={current("copilot")}
          className={cn(tabClass, tone("copilot"))}
        >
          <Sparkles className="h-5 w-5" />
          <span>{t("Copilot", "Copilot")}</span>
        </Link>
      )}
      <Link
        to="/approvals"
        aria-current={current("approvals")}
        className={cn(tabClass, tone("approvals"))}
      >
        <span className="relative inline-flex">
          <ShieldCheck className="h-5 w-5" />
          {workCount > 0 && (
            <span className="absolute -right-2.5 -top-1.5 grid h-4 min-w-4 place-items-center rounded-full bg-[color:var(--status-warning)] px-1 text-[10px] font-semibold leading-none text-black">
              {workCount}
            </span>
          )}
        </span>
        <span>{t("Approvals", "Freigaben")}</span>
      </Link>
      {showsRuns && (
        <Link to="/activity" aria-current={current("runs")} className={cn(tabClass, tone("runs"))}>
          <Activity className="h-5 w-5" />
          <span>{t("Runs", "Läufe")}</span>
        </Link>
      )}
      <button
        type="button"
        onClick={openNav}
        aria-haspopup="dialog"
        aria-expanded={navOpen}
        className={cn(tabClass, "text-muted-foreground hover:text-foreground")}
      >
        <Menu className="h-5 w-5" />
        <span>{t("Menu", "Menü")}</span>
      </button>
    </nav>
  );
}
