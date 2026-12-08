import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link, useRouterState } from "@tanstack/react-router";
import { Activity, Menu, ShieldCheck, Sparkles } from "lucide-react";
import { useMobileNav } from "@/components/mobile-nav-context";
import { haptic } from "@/lib/haptics";
import { useT } from "@/lib/i18n";
import { activeMobileTab, useShowsMobileTabBar, type MobileTab } from "@/lib/mobile-shell";
import { cn } from "@/lib/utils";

const tabClass =
  "group flex h-14 min-w-0 flex-col items-center justify-center gap-0.5 text-[11px] font-medium transition-colors";

// Literal classes, so Tailwind sees them. Approvals and Menu always show.
const columns: Record<number, string> = { 2: "grid-cols-2", 3: "grid-cols-3", 4: "grid-cols-4" };

const iconClass =
  "inline-flex transition-transform duration-100 group-active:scale-90 motion-reduce:group-active:scale-100";

const tapHaptic = () => haptic("tap");

/** The Approvals count. It pops when the count rises, and only then. */
function CountBadge({ count, ready }: { count: number; ready: boolean }) {
  // Starts unset and takes its baseline from the first value that is loaded:
  // the count arriving after a cold start is not news.
  const previous = useRef<number | null>(null);
  const [pop, setPop] = useState({ key: 0, on: false });
  useEffect(() => {
    if (!ready) return;
    const rose = previous.current !== null && count > previous.current;
    previous.current = count;
    setPop((p) => ({ key: rose ? p.key + 1 : p.key, on: rose }));
  }, [count, ready]);
  if (count <= 0) return null;
  return (
    <span
      key={pop.key}
      data-testid="tab-badge"
      className={cn(
        "absolute -right-2.5 -top-1.5 grid h-4 min-w-4 place-items-center rounded-full bg-[color:var(--status-warning)] px-1 text-[10px] font-semibold leading-none text-black",
        pop.on && "badge-pop",
      )}
    >
      {count}
    </span>
  );
}

/** A tab's icon: shrinks while pressed, and springs once when its tab becomes
 *  the current one (not on first load). */
function TabIcon({ springing, children }: { springing: boolean; children: ReactNode }) {
  return <span className={cn(iconClass, springing && "tab-spring")}>{children}</span>;
}

/** The phone's bottom tab bar: Copilot · Approvals · Runs · Menu. A tab whose
 *  sidebar entry the caller is not shown is left out (`showsCopilot`,
 *  `showsRuns`), so no tab leads to a page the caller cannot use. */
export function MobileTabBar({
  workCount,
  workCountReady = true,
  showsCopilot,
  showsRuns,
}: {
  workCount: number;
  /** False until the approvals and questions have loaded: the count is not
   *  yet real, so it sets no baseline for the badge pop. */
  workCountReady?: boolean;
  showsCopilot: boolean;
  showsRuns: boolean;
}) {
  const t = useT();
  const { openNav, navOpen } = useMobileNav();
  const pathname = useRouterState({ select: (s) => s.location.pathname });
  const shows = useShowsMobileTabBar();
  const active = activeMobileTab(pathname);
  // The tab that became current since the bar mounted: its icon springs.
  const previousActive = useRef(active);
  const [sprung, setSprung] = useState<MobileTab | null>(null);
  useEffect(() => {
    if (previousActive.current !== active) {
      previousActive.current = active;
      setSprung(active);
    }
  }, [active]);
  if (!shows) return null;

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
          onClick={tapHaptic}
          aria-current={current("copilot")}
          className={cn(tabClass, tone("copilot"))}
        >
          <TabIcon springing={sprung === "copilot" && active === "copilot"}>
            <Sparkles className="h-5 w-5" />
          </TabIcon>
          <span>{t("Copilot", "Copilot")}</span>
        </Link>
      )}
      <Link
        to="/approvals"
        onClick={tapHaptic}
        aria-current={current("approvals")}
        className={cn(tabClass, tone("approvals"))}
      >
        <span className="relative inline-flex">
          <TabIcon springing={sprung === "approvals" && active === "approvals"}>
            <ShieldCheck className="h-5 w-5" />
          </TabIcon>
          <CountBadge count={workCount} ready={workCountReady} />
        </span>
        <span>{t("Approvals", "Freigaben")}</span>
      </Link>
      {showsRuns && (
        <Link
          to="/activity"
          onClick={tapHaptic}
          aria-current={current("runs")}
          className={cn(tabClass, tone("runs"))}
        >
          <TabIcon springing={sprung === "runs" && active === "runs"}>
            <Activity className="h-5 w-5" />
          </TabIcon>
          <span>{t("Runs", "Läufe")}</span>
        </Link>
      )}
      <button
        type="button"
        onClick={() => {
          tapHaptic();
          openNav();
        }}
        aria-haspopup="dialog"
        aria-expanded={navOpen}
        className={cn(tabClass, "text-muted-foreground hover:text-foreground")}
      >
        <TabIcon springing={false}>
          <Menu className="h-5 w-5" />
        </TabIcon>
        <span>{t("Menu", "Menü")}</span>
      </button>
    </nav>
  );
}
