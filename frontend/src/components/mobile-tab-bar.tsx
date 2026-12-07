import { Link, useRouterState } from "@tanstack/react-router";
import { Activity, Menu, ShieldCheck, Sparkles } from "lucide-react";
import { useMobileNav } from "@/components/mobile-nav-context";
import { useIsMobile } from "@/hooks/use-mobile";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type MobileTab = "copilot" | "approvals" | "runs";

/** The tab a path belongs to; `null` on every other page, where none is lit. */
export function activeMobileTab(pathname: string): MobileTab | null {
  if (pathname.startsWith("/copilot")) return "copilot";
  if (pathname.startsWith("/approvals")) return "approvals";
  if (pathname.startsWith("/activity")) return "runs";
  return null;
}

/** Inside another page's frame (the Odoo embed), which brings its own chrome. */
function isFramed(): boolean {
  return typeof window !== "undefined" && window.self !== window.top;
}

/** Whether the tab bar shows: on phones, unless oc8 runs inside a frame. The
 *  shell asks the same question to make room for it and drop the floating
 *  Copilot, which the Copilot tab replaces. */
export function useShowsMobileTabBar(): boolean {
  const isMobile = useIsMobile();
  return isMobile && !isFramed();
}

/** The bar's height above the safe area; the shell pads pages by this much. */
export const MOBILE_TAB_BAR_PADDING = "pb-[calc(3.5rem+env(safe-area-inset-bottom,0px))]";

const tabClass =
  "flex h-14 min-w-0 flex-col items-center justify-center gap-0.5 text-[11px] font-medium transition-colors";

/** The phone's bottom tab bar: Copilot · Approvals · Runs · Menu. */
export function MobileTabBar({ workCount }: { workCount: number }) {
  const t = useT();
  const { openNav } = useMobileNav();
  const pathname = useRouterState({ select: (s) => s.location.pathname });
  const shows = useShowsMobileTabBar();
  if (!shows) return null;

  const active = activeMobileTab(pathname);
  const tone = (tab: MobileTab) =>
    active === tab ? "text-primary" : "text-muted-foreground hover:text-foreground";
  const current = (tab: MobileTab) => (active === tab ? ("page" as const) : undefined);

  return (
    <nav
      aria-label={t("Tabs", "Tabs")}
      className="fixed inset-x-0 bottom-0 z-30 grid grid-cols-4 border-t border-border bg-background/95 pb-[env(safe-area-inset-bottom)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)] backdrop-blur md:hidden"
    >
      <Link
        to="/copilot"
        aria-current={current("copilot")}
        className={cn(tabClass, tone("copilot"))}
      >
        <Sparkles className="h-5 w-5" />
        <span>{t("Copilot", "Copilot")}</span>
      </Link>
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
      <Link to="/activity" aria-current={current("runs")} className={cn(tabClass, tone("runs"))}>
        <Activity className="h-5 w-5" />
        <span>{t("Runs", "Läufe")}</span>
      </Link>
      <button
        type="button"
        onClick={openNav}
        className={cn(tabClass, "text-muted-foreground hover:text-foreground")}
      >
        <Menu className="h-5 w-5" />
        <span>{t("Menu", "Menü")}</span>
      </button>
    </nav>
  );
}
