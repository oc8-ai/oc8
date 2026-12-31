import { NotificationBell } from "@/components/notification-bell";
import { useHasDirectory } from "@/lib/directory-api";
import { useUnreadCount } from "@/lib/notifications-api";
import { Link, Outlet, useNavigate, useRouterState } from "@tanstack/react-router";
import {
  Activity,
  BarChart3,
  Bell,
  BookUser,
  Building2,
  Check,
  ChevronDown,
  ChevronRight,
  Coins,
  Cpu,
  Database,
  GitBranch,
  Handshake,
  Inbox,
  KeyRound,
  LayoutGrid,
  LogOut,
  Menu,
  Moon,
  Network,
  SquarePen,
  PanelLeftClose,
  PanelLeftOpen,
  Plug,
  Puzzle,
  Settings,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Sun,
  TrendingUp,
  Users,
} from "lucide-react";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ComponentType,
  type ReactNode,
} from "react";
import { toast } from "sonner";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { NotificationsSheet, OPEN_NOTIFICATIONS_EVENT } from "@/components/inbox-sheets";
import { MobileNavContext } from "@/components/mobile-nav-context";
import {
  CopilotPhoneHeaderContext,
  type CopilotPhoneHeader,
} from "@/components/copilot-phone-header";
import { InstallHint } from "@/components/install-hint";
import { PushEnableCard } from "@/components/push-enable-card";
import { MobileTabBar } from "@/components/mobile-tab-bar";
import {
  MOBILE_KEYBOARD_BOTTOM_INSET,
  MOBILE_TAB_BAR_BOTTOM_INSET,
  MOBILE_TAB_BAR_PADDING,
  useMobileTabBarVisible,
  useShowsMobileTabBar,
} from "@/lib/mobile-shell";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { useIsMobile } from "@/hooks/use-mobile";
import { GlobalSearch } from "@/components/global-search";
import { MyWorkSheet } from "@/components/my-work-sheet";
import { CopilotDock } from "@/components/copilot-dock";
import { CopilotAvatar, OSCAR_NAME } from "@/components/copilot-persona";
import { TonePill } from "@/components/run-state-badge";
import { useCopilotProfile, useReportTimezone } from "@/lib/hooks-copilot";
import { mascotState, statusLabel } from "@/lib/copilot-status";
import { useWorldState } from "@/lib/world-map-api";
import { cn } from "@/lib/utils";
import { APP_VERSION } from "@/lib/app-version";
import { useAgents, useClarifications, useStanding } from "@/lib/hooks";
import { useWaitingApprovals } from "@/lib/waiting-approvals";
import { useAssignedRoleName, useCallerCapabilities, useCan, useMay } from "@/lib/governance-hooks";
import { syncThemeColor } from "@/lib/theme-color";
import { useLang, useT } from "@/lib/i18n";
import { signOutLocally } from "@/lib/sign-out";
import { listenForPushSubscriptionChanges } from "@/lib/push-notifications";
import { isPathBlocked, useFrontendEdition, visibleEditionNavigation } from "@/edition/composition";
import type { EditionNavigationItem } from "@/edition/contracts";
import { EditionSidebarFooter, EditionSidebarHeader } from "@/edition/slots";

/** Up to two letters from whatever name we actually have. "?" rather than a
 *  plausible-looking placeholder: a wrong pair of initials in the corner of a
 *  screen that decides money is worse than an obvious blank. */
function initials(name: string): string {
  const parts = name
    .trim()
    .split(/[\s._@-]+/)
    .filter(Boolean);
  if (parts.length === 0) return "?";
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
}

/** The caller's role, in words. Unknown roles are shown VERBATIM rather than
 *  normalised to "Member": "your token says `menber`" is the answer somebody can
 *  act on, and it is the same rule the governance screen already follows. */
export function roleLabel(role: string, t: (en: string, de: string) => string): string {
  switch (role) {
    case "org_admin":
      return t("Admin", "Administrator");
    case "operator":
      return t("Operator", "Operator");
    case "auditor":
      return t("Auditor", "Prüfer");
    case "dept_manager":
      return t("Department lead", "Abteilungsleitung");
    case "member":
      return t("Employee", "Mitarbeiter");
    case "":
      return "";
    default:
      return role;
  }
}

/** Oscar's nav icon: the octopus, in the state the profile reports (paused is
 *  grey, working breathes), the same one octopus in the open and the collapsed rail. */
export function OscarNavIcon() {
  const can = useCan();
  const { data: profile } = useCopilotProfile(can("copilot:use"));
  return <CopilotAvatar state={mascotState(profile?.status ?? "ready")} size={16} />;
}

/** One navigable screen. */
interface NavLink {
  to: string;
  label: string;
  icon: ComponentType<{ className?: string }>;
  /** Optional element drawn right after the label (the Copilot's avatar). */
  adornment?: ReactNode;
  exact?: boolean;
  /** The tenant-wide permission the screen's data sits behind. A screen he may
   *  not open is a screen he is not shown — an employee's role is `member`,
   *  which holds the empty set, so everything with a `needs` disappears from
   *  his sidebar and Workspace and Access are what remain. Every built-in role
   *  above `member` holds every `:view` in the system except secret and audit,
   *  so nobody who can see an item today loses it. */
  needs?: string;
  /** Answer `needs` STRICTLY: hide while the answer is unknown, rather than
   *  showing and then disappearing.
   *
   *  Both behaviours are right, for different items, and the difference is what
   *  the item was before. `useCan()` answers TRUE while `/governance` is in
   *  flight, because an empty sidebar on every administrator's first paint is a
   *  worse lie than a link that 403s once. But `/capas` (then still `/plugins`)
   *  and `/audit` were `adminOnly`, and `useIsAdmin()` — whose own comment read
   *  "false while pending/errored → fail-safe hide" — returned FALSE in exactly
   *  that window. Converting them to `needs` without this flag would have made
   *  an ordinary employee see Capas and Prüfprotokoll on every cold load until
   *  the query landed: a regression against the contract those two call sites
   *  were written to, and against no other item's. */
  strict?: boolean;
  badge?: number;
}

/** A group of screens with a shared question. A section is NOT a route: it has
 *  no `to`, so it can never become an "active" item competing with the child
 *  the reader is actually on, and it can never be a destination that then has to
 *  decide which of its children to redirect to. */
interface NavSection {
  section: string;
  label: string;
  icon: typeof Building2;
  children: NavLink[];
}

type NavEntry = NavLink | NavSection;

function isSection(entry: NavEntry): entry is NavSection {
  return "section" in entry;
}

const SECTION_STATE_KEY = "oc8-nav-sections";

/** Which sections the reader has collapsed, remembered across navigations and
 *  reloads. Stored as the set of CLOSED ids rather than open ones, so a section
 *  added in a later release starts open rather than starting invisible to
 *  everybody who has ever used the product. */
function useCollapsedSections(): [Set<string>, (id: string) => void, (id: string) => void] {
  const [closed, setClosed] = useState<Set<string>>(new Set());

  // After mount, not during render: reading localStorage while rendering makes
  // the server and the client disagree about the first paint.
  useEffect(() => {
    try {
      const raw = window.localStorage.getItem(SECTION_STATE_KEY);
      if (raw) setClosed(new Set(JSON.parse(raw) as string[]));
    } catch {
      /* a corrupt value is not worth a broken sidebar */
    }
  }, []);

  const persist = (next: Set<string>) => {
    try {
      window.localStorage.setItem(SECTION_STATE_KEY, JSON.stringify([...next]));
    } catch {
      /* noop */
    }
    return next;
  };

  const toggle = useCallback((id: string) => {
    setClosed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return persist(next);
    });
  }, []);

  // Opening a section the reader has just navigated INTO, which is a different
  // act from the reader opening it: it happens once, on arrival, and leaves the
  // section openable and closable afterwards.
  //
  // The alternative was `open = holdsActive || !collapsed`, and it was wrong in
  // a way that only shows up in use. It made the chevron inert for exactly the
  // reader most likely to press it -- somebody standing on /models, looking at
  // four siblings he does not want -- and it made the "you are in a collapsed
  // section" dot unreachable, because a section holding the active child could
  // never be collapsed to show it. Two documented rules, one of which silently
  // could not happen.
  //
  // Returns the SAME set when there is nothing to open, so React bails out
  // rather than re-rendering the sidebar on every pass.
  const reveal = useCallback((id: string) => {
    setClosed((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return persist(next);
    });
  }, []);

  return [closed, toggle, reveal];
}

const SIDEBAR_COLLAPSED_KEY = "oc8-sidebar-collapsed";

/** The reader's own persisted choice for every page EXCEPT /workspace, which always
 *  forces the rail regardless of this value (see AppShell's `collapsed`). */
function usePersistedSidebarCollapsed(): [boolean, (next: boolean) => void] {
  const [collapsed, setCollapsedState] = useState<boolean>(() => {
    if (typeof window === "undefined") return false;
    return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "1";
  });
  const setCollapsed = useCallback((next: boolean) => {
    setCollapsedState(next);
    try {
      window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, next ? "1" : "0");
    } catch {
      /* noop, matches the sections-state precedent */
    }
  }, []);
  return [collapsed, setCollapsed];
}

function NavItemLink({
  item,
  pathname,
  nested = false,
  collapsed = false,
}: {
  item: NavLink;
  pathname: string;
  nested?: boolean;
  /** Whole-sidebar rail state (not this item's own state) -- hides the label
   *  and swaps the numeric badge pill for a plain dot, since neither fits an
   *  icon-only column. */
  collapsed?: boolean;
}) {
  const active = item.exact ? pathname === item.to : pathname.startsWith(item.to);
  const Icon = item.icon;
  const hasBadge = item.badge != null && item.badge > 0;
  return (
    <Link
      to={item.to as "/"}
      title={collapsed ? item.label : undefined}
      className={cn(
        "group flex items-center gap-3 rounded-md py-2 text-sm transition-colors",
        // Nested items are indented by the rule to their left rather than by
        // padding alone, so the label keeps its width and still truncates
        // cleanly when the sidebar is the narrowest it ever gets.
        collapsed ? "justify-center px-2" : nested ? "pl-3 pr-3" : "px-3",
        active
          ? "bg-primary/10 text-primary"
          : "text-sidebar-foreground/80 hover:bg-sidebar-accent hover:text-sidebar-foreground",
      )}
      aria-current={active ? "page" : undefined}
    >
      <span className="relative inline-flex shrink-0">
        <Icon
          className={cn(
            "h-4 w-4 shrink-0",
            active ? "text-primary" : "text-muted-foreground group-hover:text-foreground",
          )}
        />
        {collapsed && hasBadge && (
          <span className="absolute -right-1 -top-1 h-2 w-2 rounded-full bg-[color:var(--status-warning)]" />
        )}
      </span>
      {!collapsed && (
        <>
          <span className="truncate">{item.label}</span>
          {item.adornment}
          {hasBadge && (
            <span className="ml-auto grid h-5 min-w-5 place-items-center rounded-full bg-[color:var(--status-warning)] px-1 text-[10px] font-semibold text-black">
              {item.badge}
            </span>
          )}
          {active && (
            <span
              className={cn(
                "h-1.5 w-1.5 shrink-0 rounded-full bg-primary shadow-[0_0_10px_var(--primary)]",
                item.badge ? "ml-1.5" : "ml-auto",
              )}
            />
          )}
        </>
      )}
    </Link>
  );
}

/** A collapsible group.
 *
 * Two rules the reader never has to think about, and they have to be two
 * separate mechanisms rather than one expression. **Navigating into a collapsed
 * section opens it** — arriving somewhere must not leave the sidebar looking
 * like you are nowhere. **Collapsing it while you are standing in it still
 * works**, and then the heading wears the same dot an active item wears, so the
 * sidebar still says where you are. The first is an effect that fires on
 * arrival; the second is the reader's stored choice, which nothing overrides.
 */
function NavItemSection({
  section,
  items,
  pathname,
  collapsed,
  onToggle,
  onReveal,
  sidebarCollapsed = false,
  onExpandSidebar,
  panelIdPrefix = "",
}: {
  section: NavSection;
  items: NavLink[];
  pathname: string;
  collapsed: boolean;
  onToggle: () => void;
  onReveal: (id: string) => void;
  /** Whole-sidebar rail state. An icon column has no room for this section's
   *  own chevron/children, so while this is true the section renders as a
   *  single icon-only item instead (see the early return below). */
  sidebarCollapsed?: boolean;
  /** Un-collapses the whole sidebar -- the same setter the dock's toggle
   *  button uses. Only called from the rail-mode click handler below. */
  onExpandSidebar?: () => void;
  /** Keeps panel ids unique when a second copy of the navigation (the phone
   *  drawer) renders next to the sidebar's. */
  panelIdPrefix?: string;
}) {
  const t = useT();
  const holdsActive = items.some((c) => (c.exact ? pathname === c.to : pathname.startsWith(c.to)));
  const id = section.section;
  useEffect(() => {
    if (holdsActive) onReveal(id);
  }, [holdsActive, id, onReveal]);
  const open = !collapsed;
  const Icon = section.icon;
  const panelId = `${panelIdPrefix}nav-section-${section.section}`;

  // The rail has no room for a chevron or its children -- clicking the
  // section here does two things at once: it un-collapses the whole sidebar
  // AND reveals this section, so the reader lands exactly where they clicked
  // rather than on a still-closed section in a now-wide sidebar.
  if (sidebarCollapsed) {
    return (
      <button
        type="button"
        onClick={() => {
          onExpandSidebar?.();
          onReveal(id);
        }}
        title={section.label}
        className={cn(
          "group flex w-full items-center justify-center rounded-md py-2 text-sm transition-colors",
          holdsActive
            ? "text-sidebar-foreground"
            : "text-sidebar-foreground/80 hover:bg-sidebar-accent hover:text-sidebar-foreground",
        )}
      >
        <span className="relative inline-flex shrink-0">
          <Icon
            className={cn(
              "h-4 w-4 shrink-0",
              holdsActive ? "text-primary" : "text-muted-foreground group-hover:text-foreground",
            )}
          />
          {holdsActive && (
            <span className="absolute -right-1 -top-1 h-2 w-2 rounded-full bg-primary shadow-[0_0_10px_var(--primary)]" />
          )}
        </span>
      </button>
    );
  }

  return (
    <div>
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        aria-controls={panelId}
        title={
          open
            ? t(`Collapse ${section.label}`, `${section.label} einklappen`)
            : t(`Expand ${section.label}`, `${section.label} ausklappen`)
        }
        className={cn(
          "group flex w-full items-center gap-3 rounded-md px-3 py-2 text-sm transition-colors",
          holdsActive
            ? "text-sidebar-foreground"
            : "text-sidebar-foreground/80 hover:bg-sidebar-accent hover:text-sidebar-foreground",
        )}
      >
        <Icon
          className={cn(
            "h-4 w-4 shrink-0",
            holdsActive ? "text-primary" : "text-muted-foreground group-hover:text-foreground",
          )}
        />
        <span className="truncate">{section.label}</span>
        {holdsActive && !open && (
          <span className="ml-auto h-1.5 w-1.5 shrink-0 rounded-full bg-primary shadow-[0_0_10px_var(--primary)]" />
        )}
        <ChevronRight
          className={cn(
            "h-3.5 w-3.5 shrink-0 text-muted-foreground transition-transform",
            holdsActive && !open ? "ml-1.5" : "ml-auto",
            open && "rotate-90",
          )}
        />
      </button>
      {open && (
        <div
          id={panelId}
          className="mt-1 space-y-1 border-l border-sidebar-border pl-3 ml-[1.4rem]"
        >
          {items.map((child) => (
            <NavItemLink key={child.to} item={child} pathname={pathname} nested />
          ))}
        </div>
      )}
    </div>
  );
}

/** The flow editor's routes: /flows/new and /flows/$flowId/edit. */
const isFlowEditorPath = (pathname: string) =>
  pathname === "/flows/new" || /^\/flows\/[^/]+\/edit\/?$/.test(pathname);

/** Everything the sidebar lists: the edition's header slot, the navigation and
 *  the edition's footer slot. The desktop `<aside>` and the phone drawer both
 *  render this one component, so the two can never list different entries. */
function SidebarNavigation({
  entries,
  isVisible,
  pathname,
  collapsed,
  closedSections,
  onToggleSection,
  onRevealSection,
  onExpandSidebar,
  panelIdPrefix,
}: {
  entries: NavEntry[];
  /** Whether the caller may open a screen (see `visible` in `AppShell`). */
  isVisible: (item: NavLink) => boolean;
  pathname: string;
  /** Whole-sidebar rail state; the drawer is never a rail. */
  collapsed: boolean;
  closedSections: Set<string>;
  onToggleSection: (id: string) => void;
  onRevealSection: (id: string) => void;
  onExpandSidebar: () => void;
  /** See `NavItemSection`; the drawer passes one, the sidebar none. */
  panelIdPrefix?: string;
}) {
  return (
    <>
      <EditionSidebarHeader collapsed={collapsed} />

      <nav className="flex-1 min-h-0 space-y-1 overflow-y-auto px-3 py-2">
        {entries.map((entry) => {
          if (!isSection(entry)) {
            return isVisible(entry) ? (
              <NavItemLink key={entry.to} item={entry} pathname={pathname} collapsed={collapsed} />
            ) : null;
          }
          // A section with nothing in it the caller may open is not rendered
          // as an empty heading: an employee who holds nothing sees Workspace
          // and Access, and Access lives in here — which is why this section
          // survives for him while its other four children do not.
          const children = entry.children.filter(isVisible);
          if (children.length === 0) return null;
          return (
            <NavItemSection
              key={entry.section}
              section={entry}
              items={children}
              pathname={pathname}
              collapsed={closedSections.has(entry.section)}
              onToggle={() => onToggleSection(entry.section)}
              onReveal={onRevealSection}
              sidebarCollapsed={collapsed}
              onExpandSidebar={onExpandSidebar}
              panelIdPrefix={panelIdPrefix}
            />
          );
        })}
      </nav>
      <EditionSidebarFooter collapsed={collapsed} />
    </>
  );
}

/** The top bar's title for a core page; `undefined` when the path is not one. */
export function corePageTitle(
  p: string,
  t: (en: string, de: string) => string,
): string | undefined {
  if (p === "/") return t("Office", "Büro");
  if (p.startsWith("/workspace")) return t("My work", "Meine Arbeit");
  if (p.startsWith("/oscar")) return t("Oscar", "Oscar");
  if (p.startsWith("/overview")) return t("Company overview", "Firmenübersicht");
  if (p.startsWith("/directory")) return t("Who's who", "Wer ist wer");
  if (p.startsWith("/approvals")) return t("Approvals", "Freigaben");
  if (p.startsWith("/departments")) return t("Departments", "Abteilungen");
  if (p.startsWith("/agents")) return t("Agents", "Agenten");
  if (p.startsWith("/skills")) return t("Skills", "Skills");
  if (p.startsWith("/handoffs")) return t("Handoffs", "Übergaben");
  if (p.startsWith("/flows")) return t("Flows", "Abläufe");
  if (p.startsWith("/capas")) return t("Capas", "Capas");
  if (p.startsWith("/knowledge")) return t("Knowledge", "Wissen");
  if (p.startsWith("/activity")) return t("Activity", "Aktivität");
  if (p.startsWith("/audit")) return t("Audit", "Prüfprotokoll");
  if (p.startsWith("/governance")) return t("Access & roles", "Zugriff & Rollen");
  if (p.startsWith("/members")) return t("Users", "Benutzer");
  if (p.startsWith("/models")) return t("Models", "Modelle");
  if (p.startsWith("/costs")) return t("Costs", "Kosten");
  if (p.startsWith("/statistics")) return t("Statistics", "Statistiken");
  if (p.startsWith("/settings")) return t("Settings", "Einstellungen");
  if (p.startsWith("/connections")) return t("Connections", "Verbindungen");
  return undefined;
}

/** The label of the edition navigation item a path belongs to, if any. */
export function editionPageTitle(
  items: readonly EditionNavigationItem[],
  path: string,
  t: (en: string, de: string) => string,
): string | undefined {
  const item = items.find((i) => path === i.to || path.startsWith(`${i.to}/`));
  return item ? t(item.label.en, item.label.de) : undefined;
}

/** Notices an edition shows above every page, in the order it lists them. */
export function EditionBanners() {
  const { banners } = useFrontendEdition();
  return (
    <>
      {banners.map(({ id, component: Banner }) => (
        <Banner key={id} />
      ))}
    </>
  );
}

/** Renders the page, or a neutral panel when the path is an edition feature the
 *  caller's organisation cannot use. */
export function EditionCapabilityGate({ path, children }: { path: string; children: ReactNode }) {
  const { gates } = useFrontendEdition();
  const callerCapabilities = useCallerCapabilities();
  const t = useT();
  if (!isPathBlocked(gates, path, callerCapabilities)) return <>{children}</>;
  return (
    <div role="alert" className="mx-auto max-w-md py-16 text-center text-sm text-muted-foreground">
      {t(
        "This feature is not available for your organisation.",
        "Diese Funktion ist für deine Organisation nicht verfügbar.",
      )}
    </div>
  );
}

export function AppShell() {
  const pathname = useRouterState({ select: (s) => s.location.pathname });
  const navigate = useNavigate();
  const t = useT();
  const { lang, setLang, locales } = useLang();
  const can = useCan();
  const may = useMay();
  const standing = useStanding();
  // The role as it RESOLVES, not as the token spells it. See
  // `useAssignedRoleName`: this corner said "Administrator" to a demoted
  // administrator on every page.
  const assignedRole = useAssignedRoleName();
  const [closedSections, toggleSection, revealSection] = useCollapsedSections();

  // Two mechanisms, deliberately kept apart -- see `usePersistedSidebarCollapsed`'s
  // doc comment and the design note in the sidebar-collapse spec. `userCollapsed`
  // is the reader's own persisted choice, honoured on every route except
  // /workspace. `workspaceExpandOverride` is a same-visit-only override that
  // reverts the moment the reader arrives at /workspace fresh -- it is never
  // written to storage, so it can never leak into `userCollapsed`'s behaviour
  // elsewhere, and clicking it while on /workspace never touches the persisted key.
  const [userCollapsed, setUserCollapsed] = usePersistedSidebarCollapsed();
  const onWorkspace = pathname.startsWith("/workspace");
  const [workspaceExpandOverride, setWorkspaceExpandOverride] = useState(false);
  useEffect(() => {
    if (onWorkspace) setWorkspaceExpandOverride(false);
  }, [onWorkspace]);
  const collapsed = onWorkspace ? !workspaceExpandOverride : userCollapsed;
  const toggleSidebar = () => {
    if (onWorkspace) setWorkspaceExpandOverride((v) => !v);
    else setUserCollapsed(!userCollapsed);
  };
  // Passed to a collapsed section's rail-mode click handler -- un-collapsing
  // is a one-way expand there, never a toggle (see `NavItemSection`).
  const expandSidebar = useCallback(() => {
    if (onWorkspace) setWorkspaceExpandOverride(true);
    else setUserCollapsed(false);
  }, [onWorkspace, setUserCollapsed]);

  const {
    approvals,
    query: { isSuccess: approvalsLoaded },
  } = useWaitingApprovals();
  const { data: clarifications = [], isSuccess: clarificationsLoaded } = useClarifications();
  // Sidebar notification badge over every agent, not a paginated list view.
  const { data: agentsPage } = useAgents({ pageSize: 200 });
  const agents = agentsPage?.items ?? [];
  // One badge over ONE queue: the workspace holds both kinds of waiting work, so
  // a count that only knew about approvals would send somebody past a question
  // an agent has been parked on for two hours.
  const workCount = approvals.length + clarifications.length;
  const workCountReady = approvalsLoaded && clarificationsLoaded;
  const { data: copilotProfile } = useCopilotProfile(can("copilot:use"));
  useReportTimezone(copilotProfile);
  const copilotAdornment = (
    <span className="inline-flex items-center gap-1" data-testid="nav-copilot-adornment">
      {copilotProfile?.status === "working" && (
        <span className="h-1.5 w-1.5 rounded-full bg-[color:var(--status-running)]" />
      )}
      {copilotProfile?.status === "waiting" && (
        <span className="h-1.5 w-1.5 rounded-full bg-[color:var(--status-warning)]" />
      )}
    </span>
  );
  const notifCount = agents.filter((a) => a.status === "warning" || a.status === "error").length;
  const edition = useFrontendEdition();
  const callerCapabilities = useCallerCapabilities();
  // While it is off, only who can switch it on is led there.
  const { data: world } = useWorldState();
  const showsOverview = world?.on === true || world?.own === true || may("world:manage");

  const hasDirectory = useHasDirectory();

  const nav: NavEntry[] = [
    { to: "/", label: t("Office", "Büro"), icon: Building2, exact: true, needs: "department:view" },
    // Second, directly under the Office, and deliberately NOT gated on `needs`:
    // its authority is a SEAT, which `callerPermissions` does not and must not
    // describe. Hiding it behind a tenant-wide permission would hide it from
    // exactly the employee it exists for. It also stays TOP-LEVEL rather than
    // moving under Settings: it is where an employee spends the day, not a piece
    // of administration.
    {
      to: "/workspace",
      label: t("My work", "Meine Arbeit"),
      icon: Inbox,
      badge: workCount,
    },
    {
      to: "/oscar",
      label: t("Oscar", "Oscar"),
      icon: OscarNavIcon,
      needs: "copilot:use",
      adornment: copilotAdornment,
    },
    ...(showsOverview
      ? [
          {
            to: "/overview",
            label: t("Company overview", "Firmenübersicht"),
            icon: Network,
            // What is somebody's own needs no right.
            ...(world?.own === true ? {} : { needs: "world:view", strict: true }),
          },
        ]
      : []),
    ...(hasDirectory
      ? [{ to: "/directory", label: t("Who's who", "Wer ist wer"), icon: BookUser }]
      : []),
    {
      to: "/departments",
      label: t("Departments", "Abteilungen"),
      icon: LayoutGrid,
      needs: "department:view",
    },
    { to: "/agents", label: t("Agents", "Agenten"), icon: Users, needs: "agent:view" },
    { to: "/skills", label: t("Skills", "Skills"), icon: Sparkles, needs: "skill:view" },
    { to: "/handoffs", label: t("Handoffs", "Übergaben"), icon: Handshake, needs: "handoff:view" },
    { to: "/flows", label: t("Flows", "Abläufe"), icon: GitBranch, needs: "flow:view" },
    {
      // Merges the old App Store (100% mock), Integrations (real MCP
      // connections plus a dead mock catalog) and Plugins (the only real
      // install/enable lifecycle of the three) into one concept. Gated on
      // the lowest of the three original bars -- integration:view -- so
      // connection management stays as broadly reachable as it always was;
      // the page itself hides installed/store management behind an inline
      // plugin:manage check, matching Plugins' own deliberate scoping.
      to: "/capas",
      label: t("Capas", "Capas"),
      icon: Puzzle,
      needs: "integration:view",
    },
    { to: "/knowledge", label: t("Knowledge", "Wissen"), icon: Database, needs: "knowledge:view" },
    {
      // Three screens you go to in order to WATCH work, not to change how the
      // system behaves -- that's the same rule Settings below applies, just
      // for reporting instead of configuration. Grouped rather than left flat
      // now that there are three of them. Money is watched, not configured:
      // `budget:view` is one of the twenty-one rights a tenant-defined role
      // may actually hold, so Costs is a report an employee can be given, not
      // an admin-only screen. `statistics:view` is its own resource (backend
      // authz/permissions.py) because GET /kpis is the one read that can span
      // every agent and department in the tenant at once.
      section: "analytics",
      label: t("Analytics", "Analyse"),
      icon: TrendingUp,
      children: [
        { to: "/activity", label: t("Activity", "Aktivität"), icon: Activity, needs: "run:view" },
        { to: "/costs", label: t("Costs", "Kosten"), icon: Coins, needs: "budget:view" },
        {
          to: "/statistics",
          label: t("Statistics", "Statistiken"),
          icon: BarChart3,
          needs: "statistics:view",
          strict: true,
        },
      ],
    },
    {
      // Everything under here answers "how does this installation work", which
      // is a different question from "what is happening in it" (Analytics,
      // above) or "what work is there to do" (the flat items above that). The
      // rule this section applies is that a screen you go to in order to
      // CHANGE how the system behaves lives inside it, and a screen you go to
      // in order to do or watch work stays above.
      section: "settings",
      label: t("Settings", "Einstellungen"),
      icon: Settings,
      children: [
        // First, and named for the question rather than for the mechanism. An
        // admin looking for "who may do what" does not know the word
        // "governance" and should not have to: this is the item he is looking
        // for, and the role editor is the panel he lands on.
        //
        // Deliberately no `needs`, exactly as when it was top-level: the screen
        // exists to explain a refusal, and the caller most in need of it is the
        // one whose role grants nothing. Because it carries no gate, the section
        // itself is visible to everybody — which is the point. The tenant's
        // authority MAP inside it is behind `role:view`; the caller's own
        // explanation is not.
        {
          to: "/governance",
          label: t("Access & roles", "Zugriff & Rollen"),
          icon: KeyRound,
        },
        // Manage user roles for the organization.
        {
          to: "/members",
          label: t("Users", "Benutzer"),
          icon: Users,
          needs: "member:manage",
        },
        // Declares provider endpoints that `pdp.py` believes about locality.
        { to: "/models", label: t("Models", "Modelle"), icon: Cpu, needs: "model:view" },
        // Everybody's own accounts at other services, and -- for admins --
        // the organisation's accesses (connections design). Every built-in
        // role holds connection:own.
        {
          to: "/connections",
          label: t("Connections", "Verbindungen"),
          icon: Plug,
          needs: "connection:own",
        },
        // The compliance archive, read rarely and by few. `/activity` is the
        // operational feed and stays above; this is the tamper-evident record.
        {
          to: "/audit",
          label: t("Audit", "Prüfprotokoll"),
          icon: ShieldCheck,
          needs: "audit:view",
          strict: true,
        },
        {
          to: "/settings",
          label: t("General", "Allgemein"),
          icon: SlidersHorizontal,
          needs: "settings:view",
        },
      ],
    },
    ...visibleEditionNavigation(edition.navigation, edition.gates, callerCapabilities).map(
      (item): NavLink => ({
        to: item.to,
        label: t(item.label.en, item.label.de),
        icon: item.icon,
        needs: item.needs,
        strict: item.strict,
      }),
    ),
  ];

  // `/agents` and `/departments` graduate READ for any live seat — no
  // tenant-wide permission required (department-scoped-agent-authority
  // design, decision 2). `callerPermissions`/`useCan` describe tenant-wide
  // authority only and never consult a seat, so without this a seated-only
  // member's sidebar would hide both links even though the backend now
  // admits her to both. `/flows` likewise: every seat sees the flows its
  // department owns (flow-department-permissions), with no `flow:view`. `standing.seats` is the caller's own live seats
  // (`/me`), independent of `callerPermissions` for the same reason a seat is
  // never folded into it there.
  const SEAT_VISIBLE_NAV = new Set(["/agents", "/departments", "/flows"]);
  const seated = standing.seats.length > 0;

  /** One rule for both levels: a screen the caller's role cannot open is a
   *  screen the caller is not shown. Applied to a section's children before the
   *  section itself, so a section only appears when something inside it does. */
  const visible = (item: NavLink) =>
    !item.needs ||
    (item.strict ? may(item.needs) : can(item.needs)) ||
    (SEAT_VISIBLE_NAV.has(item.to) && seated);

  // The tab bar shows a tab only where the sidebar shows its entry.
  const showsNavTo = (to: string) => {
    const link = nav
      .flatMap((entry) => (isSection(entry) ? entry.children : [entry]))
      .find((item) => item.to === to);
    return link !== undefined && visible(link);
  };

  const navigationProps = {
    entries: nav,
    isVisible: visible,
    pathname,
    closedSections,
    onToggleSection: toggleSection,
    onRevealSection: revealSection,
    onExpandSidebar: expandSidebar,
  };

  // Phones have no room for the sidebar: the same navigation opens as a drawer,
  // from the header's menu button or from anything else in the shell that asks
  // through `MobileNavContext`. Arriving somewhere closes it.
  const isMobile = useIsMobile();
  const [navOpen, setNavOpen] = useState(false);
  const mobileNav = useMemo(() => ({ openNav: () => setNavOpen(true), navOpen }), [navOpen]);
  useEffect(() => {
    setNavOpen(false);
  }, [pathname]);
  // Widening past the breakpoint unmounts the drawer; it must not come back
  // open when the window narrows again.
  useEffect(() => {
    if (!isMobile) setNavOpen(false);
  }, [isMobile]);

  const pageTitle = (p: string) =>
    corePageTitle(p, t) ?? editionPageTitle(edition.navigation, p, t) ?? "oc8";
  const pageSubtitle = (p: string) => {
    if (p === "/")
      return t(
        "Your company as a living floor — each department a room.",
        "Dein Unternehmen als lebendiges Stockwerk — jede Abteilung ein Raum.",
      );
    // The departments you cover, so the page says whose desk it is before you
    // read a row. Names, not ids, and never a hardcoded department: they come
    // from the caller's own seats.
    if (p.startsWith("/workspace")) {
      if (standing.unrestricted)
        return t(
          "Every department — decisions and questions waiting on a person.",
          "Alle Abteilungen — Entscheidungen und Rückfragen, die auf einen Menschen warten.",
        );
      const names = standing.seats.map((s) => s.departmentName).filter(Boolean);
      if (names.length > 0) return names.join(" · ");
      return t(
        "Decisions and questions waiting on you.",
        "Entscheidungen und Rückfragen, die auf dich warten.",
      );
    }
    if (p.startsWith("/overview"))
      return t(
        "Customers, projects and tickets from your systems.",
        "Kunden, Projekte und Tickets aus deinen Systemen.",
      );
    if (p.startsWith("/directory"))
      return t(
        "Your colleagues, their departments and job titles.",
        "Deine Kollegen, ihre Abteilungen und Positionen.",
      );
    if (p.startsWith("/departments"))
      return t(
        "Teams, goals, and workload at a glance.",
        "Teams, Ziele und Auslastung auf einen Blick.",
      );
    if (p.startsWith("/agents"))
      return t(
        "All agents, roles, and responsibilities.",
        "Alle Agenten, Rollen und Verantwortungen.",
      );
    if (p.startsWith("/skills"))
      return t(
        "Reusable capabilities agents can be composed from.",
        "Wiederverwendbare Fähigkeiten, aus denen Agenten zusammengesetzt werden.",
      );
    if (p.startsWith("/handoffs"))
      return t(
        "Cross-department handoffs — contracts, gates, provenance.",
        "Abteilungsübergreifende Übergaben — Verträge, Gates, Herkunft.",
      );
    if (p.startsWith("/flows"))
      return t(
        "Multi-stage flows across departments with live validation.",
        "Mehrstufige Abläufe über Abteilungen hinweg mit Live-Validierung.",
      );
    if (p.startsWith("/capas"))
      return t(
        "Every installable capability — connectors, tools, guardrails, templates.",
        "Jede installierbare Fähigkeit — Connectoren, Tools, Guardrails, Vorlagen.",
      );
    if (p.startsWith("/knowledge"))
      return t("Shared memory & private stores.", "Gemeinsames Wissen & private Speicher.");
    if (p.startsWith("/activity"))
      return t("Every action, every timestamp.", "Jede Aktion, jeder Zeitstempel.");
    if (p.startsWith("/audit"))
      return t(
        "Tamper-evident record of every decision.",
        "Manipulationssicheres Protokoll jeder Entscheidung.",
      );
    if (p.startsWith("/governance"))
      return t(
        "Who may do what — and why you were refused.",
        "Wer was darf — und warum du abgewiesen wurdest.",
      );
    if (p.startsWith("/members"))
      return t(
        "Manage user roles for your organization.",
        "Verwalte Benutzerrollen für deine Organisation.",
      );
    if (p.startsWith("/models"))
      return t("LLM providers, costs, and assignments.", "LLM-Anbieter, Kosten und Zuweisungen.");
    if (p.startsWith("/costs"))
      return t(
        "Token spend across agents and departments.",
        "Token-Verbrauch über Agenten und Abteilungen.",
      );
    if (p.startsWith("/connections"))
      return t(
        "Your accounts and the organisation's accesses that agents work with.",
        "Deine Konten und die Zugänge der Organisation, mit denen Agenten arbeiten.",
      );
    if (p.startsWith("/statistics"))
      return t(
        "Runs, durations, and waiting time across the tenant.",
        "Runs, Dauern und Wartezeiten über die gesamte Organisation.",
      );
    return "";
  };

  const [theme, setTheme] = useState<"light" | "dark">(() => {
    if (typeof window === "undefined") return "dark";
    const stored = window.localStorage.getItem("bf-theme");
    return stored === "light" ? "light" : "dark";
  });
  useEffect(() => {
    const root = document.documentElement;
    root.classList.toggle("dark", theme === "dark");
    window.localStorage.setItem("bf-theme", theme);
    syncThemeColor(theme);
  }, [theme]);

  // Phones get a bottom tab bar (not inside a frame); its Copilot tab replaces
  // the floating Copilot there.
  const showsTabBar = useShowsMobileTabBar();
  // Not while the keyboard is open: the bar is gone then, and so is its room.
  const tabBarVisible = useMobileTabBarVisible();
  // The floating Copilot: not where the page is a chat already, and only for
  // members who may use it (the dock itself checks the same permission).
  const showsDock =
    !showsTabBar && pathname !== "/workspace" && pathname !== "/oscar" && can("copilot:use");
  // Pages that fill the height under the header and scroll inside themselves:
  // the chat, the approvals page, whose decision bar stays in view, and the
  // flow editor beside a phone (where it is view-only), whose canvas takes
  // the whole height.
  const fillsHeight =
    pathname === "/oscar" || pathname === "/approvals" || (!isMobile && isFlowEditorPath(pathname));

  const [notifOpen, setNotifOpen] = useState(false);
  const { data: unreadNotifications = 0 } = useUnreadCount();
  const [workOpen, setWorkOpen] = useState(false);

  // The phone header on /oscar is this header (see CopilotPhoneHeader).
  const { data: phoneCopilot } = useCopilotProfile(isMobile && can("copilot:use"));
  const [copilotSlot, setCopilotSlot] = useState<HTMLElement | null>(null);
  const newCopilotChat = useRef<(() => void) | null>(null);
  const onCopilotPhone = isMobile && pathname === "/oscar";
  const copilotHeader = useMemo<CopilotPhoneHeader>(
    () => ({ claimed: onCopilotPhone, slot: copilotSlot, newChat: newCopilotChat }),
    [onCopilotPhone, copilotSlot],
  );

  const toggleTheme = () => setTheme((mode) => (mode === "dark" ? "light" : "dark"));
  const themeLabel =
    theme === "dark"
      ? t("Switch to light mode", "Zu hellem Modus wechseln")
      : t("Switch to dark mode", "Zu dunklem Modus wechseln");
  const signOut = () => void signOutLocally(t);
  const languageMenu = (triggerClassName: string, align: "end" | "start" = "end") => (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={t("Change language", "Sprache ändern")}
        className={triggerClassName}
      >
        <span className="text-sm leading-none">{locales.find((l) => l.code === lang)?.flag}</span>
        <span className="uppercase tracking-wider">{lang}</span>
        <ChevronDown className="h-3 w-3" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align={align} className="w-48">
        <DropdownMenuLabel className="text-[10px] uppercase tracking-widest text-muted-foreground">
          Sprache · Language
        </DropdownMenuLabel>
        <DropdownMenuSeparator />
        {locales.map((l) => (
          <DropdownMenuItem
            key={l.code}
            onSelect={() => {
              if (l.code === lang) return;
              setLang(l.code);
              toast.success(
                `${t("Language switched to", "Sprache umgestellt auf")} ${l.nativeName}`,
              );
            }}
            className="flex items-center gap-2 text-sm"
          >
            <span className="text-base leading-none">{l.flag}</span>
            <span className="flex-1">{l.nativeName}</span>
            <span className="text-[10px] uppercase tracking-wider text-muted-foreground">
              {l.code}
            </span>
            {lang === l.code && <Check className="h-3.5 w-3.5 text-primary" />}
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
  useEffect(() => {
    const n = () => setNotifOpen(true);
    window.addEventListener(OPEN_NOTIFICATIONS_EVENT, n);
    return () => window.removeEventListener(OPEN_NOTIFICATIONS_EVENT, n);
  }, []);

  useEffect(() => listenForPushSubscriptionChanges(), []);

  return (
    <MobileNavContext.Provider value={mobileNav}>
      <CopilotPhoneHeaderContext.Provider value={copilotHeader}>
        {/* viewport-fit=cover: header, sidebar and page keep clear of a landscape notch. */}
        <div className="flex min-h-dvh w-full bg-background pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)] text-foreground">
          <aside
            className={cn(
              // Pinned to the viewport: a long menu scrolls inside the nav, and
              // the status line with the version stays in view below it.
              "hidden md:sticky md:top-0 md:flex md:h-dvh shrink-0 flex-col border-r border-border bg-sidebar transition-[width] duration-200",
              collapsed ? "md:w-[4.25rem]" : "md:w-64",
            )}
          >
            <div
              className={cn(
                "flex items-center justify-between gap-2 py-5 pr-3 pl-6",
                collapsed && "justify-center px-0",
              )}
            >
              {/* The lockup SVG already draws "oc8" as artwork (brand sheet:
              "Wordmark -- drawn artwork, not type -- never reset in a
              font") -- a second, separately-typeset "oc8" beside it was a
              duplicate wordmark, not a second brand element. Collapsed to the
              rail, there is no room for the wordmark -- rather than inventing
              a second, square mark, the toggle takes its place, so the way
              back out sits where the collapse happened. */}
              {!collapsed && (
                <img
                  src={theme === "dark" ? "/oc8_Logo_white.svg" : "/oc8_Logo.svg"}
                  alt="oc8"
                  className="h-9 w-auto shrink-0 select-none"
                  draggable={false}
                />
              )}
              <button
                type="button"
                onClick={toggleSidebar}
                aria-expanded={!collapsed}
                aria-label={
                  collapsed
                    ? t("Expand sidebar", "Seitenleiste ausklappen")
                    : t("Collapse sidebar", "Seitenleiste einklappen")
                }
                title={
                  collapsed
                    ? t("Expand sidebar", "Seitenleiste ausklappen")
                    : t("Collapse sidebar", "Seitenleiste einklappen")
                }
                className="grid h-9 w-9 shrink-0 place-items-center rounded-md text-muted-foreground transition-colors hover:bg-sidebar-accent hover:text-sidebar-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring focus-visible:outline-none"
              >
                {collapsed ? (
                  <PanelLeftOpen className="h-4 w-4" />
                ) : (
                  <PanelLeftClose className="h-4 w-4" />
                )}
              </button>
            </div>
            <SidebarNavigation {...navigationProps} collapsed={collapsed} />

            <div
              className={cn(
                "border-t border-sidebar-border px-4 py-4 text-xs text-muted-foreground",
                collapsed && "flex justify-center px-0",
              )}
            >
              {collapsed ? (
                <span className="status-dot text-[color:var(--status-running)] bg-[color:var(--status-running)]" />
              ) : (
                <div className="flex items-center justify-between">
                  <span className="inline-flex items-center gap-2">
                    <span className="status-dot text-[color:var(--status-running)] bg-[color:var(--status-running)]" />
                    {t("All systems operational", "Alle Systeme betriebsbereit")}
                  </span>
                  {APP_VERSION && <span className="font-mono text-xs">v{APP_VERSION}</span>}
                </div>
              )}
            </div>
          </aside>

          <div
            className={cn(
              "flex min-w-0 flex-1 flex-col",
              fillsHeight && "h-dvh",
              // Room for the fixed tab bar, so no page ends under it; a page that
              // fills the height ends above it, and its composer counts only the
              // keyboard beyond that.
              tabBarVisible && [MOBILE_TAB_BAR_PADDING, MOBILE_TAB_BAR_BOTTOM_INSET],
              // The bar stepped aside for the keyboard: the composer rests on it.
              showsTabBar && !tabBarVisible && MOBILE_KEYBOARD_BOTTOM_INSET,
            )}
          >
            <header
              className={cn(
                "sticky top-0 z-20 flex items-center border-b border-border bg-background/85 backdrop-blur",
                // A phone keeps the header on one line, clear of the notch when
                // installed; the focus is the page, not its chrome.
                isMobile
                  ? "gap-2 px-4 pb-2 pt-[calc(0.5rem+env(safe-area-inset-top,0px))]"
                  : "flex-wrap gap-x-4 gap-y-3 px-4 py-4 md:px-8",
              )}
            >
              {isMobile ? (
                <>
                  <button
                    type="button"
                    onClick={mobileNav.openNav}
                    aria-label={t("Open menu", "Menü öffnen")}
                    aria-expanded={navOpen}
                    className="grid h-10 w-10 shrink-0 place-items-center rounded-md border border-border bg-panel text-muted-foreground transition hover:text-foreground"
                  >
                    <Menu className="h-4 w-4" />
                  </button>
                  {onCopilotPhone ? (
                    <>
                      {/* The Copilot's face and name stand for the page; the page
                  adds its chat list and menu into the slot after them. */}
                      <div className="flex min-w-0 flex-1 items-center gap-2">
                        <CopilotAvatar
                          state={mascotState(phoneCopilot?.status ?? "ready")}
                          size={28}
                        />
                        <div className="min-w-0 leading-tight">
                          <div className="truncate font-serif text-base">{OSCAR_NAME}</div>
                          <div className="truncate text-[11px] text-muted-foreground">
                            {statusLabel(
                              t,
                              phoneCopilot?.status ?? "ready",
                              phoneCopilot?.activeCount ?? 0,
                            )}
                          </div>
                        </div>
                      </div>
                      <div
                        ref={setCopilotSlot}
                        data-testid="copilot-chat-header"
                        className="flex shrink-0 items-center gap-1"
                      />
                      <button
                        type="button"
                        onClick={() => {
                          if (newCopilotChat.current) newCopilotChat.current();
                          else void navigate({ to: "/oscar", search: {} });
                        }}
                        aria-label={t("New chat", "Neuer Chat")}
                        className="grid h-10 w-10 shrink-0 place-items-center rounded-md border border-border bg-panel text-muted-foreground transition hover:text-foreground"
                      >
                        <SquarePen className="h-4 w-4" />
                      </button>
                    </>
                  ) : (
                    <>
                      <h1 className="min-w-0 flex-1 truncate font-serif text-lg leading-none">
                        {pageTitle(pathname)}
                      </h1>
                      <GlobalSearch />
                      <button
                        type="button"
                        onClick={() => setNotifOpen(true)}
                        aria-label={t("Notifications", "Benachrichtigungen")}
                        className="relative grid h-10 w-10 shrink-0 place-items-center rounded-md border border-border bg-panel text-muted-foreground transition hover:text-foreground"
                      >
                        <Bell className="h-4 w-4" />
                        {unreadNotifications > 0 && (
                          <span className="absolute -right-1 -top-1 grid h-5 min-w-5 place-items-center rounded-full bg-primary px-1 text-[10px] font-semibold text-primary-foreground">
                            {unreadNotifications > 9 ? "9+" : unreadNotifications}
                          </span>
                        )}
                      </button>
                    </>
                  )}
                </>
              ) : (
                <>
                  {/* `min-w-[12rem]` (not `min-w-0`) on purpose: `flex-1` alone lets this
              shrink to nothing before the fixed-width controls to its right ever
              wrap, which crushed the title into a one-word-per-line column at a
              few hundred px of window width rather than the row wrapping like it
              was meant to. A real minimum forces the WHOLE block onto its own
              line once the row is actually too narrow for both. */}
                  <div className="min-w-[12rem] flex-1">
                    <h1 className="font-serif text-2xl leading-none md:text-3xl">
                      {pageTitle(pathname)}
                    </h1>
                    <p className="mt-1 text-sm text-muted-foreground">{pageSubtitle(pathname)}</p>
                  </div>
                  <GlobalSearch />
                  <button
                    type="button"
                    aria-label={themeLabel}
                    onClick={toggleTheme}
                    className="grid h-10 w-10 place-items-center rounded-md border border-border bg-panel text-muted-foreground transition hover:text-foreground"
                  >
                    {theme === "dark" ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
                  </button>
                  {/* A panel on the right, so the person keeps their page; the panel
              links to the full page, and the sidebar's "My work" opens it. */}
                  <button
                    type="button"
                    onClick={() => setWorkOpen(true)}
                    aria-label={t("Open my work", "Meine Arbeit öffnen")}
                    className="relative hidden h-10 items-center gap-2 rounded-md border border-border bg-panel px-3 text-sm text-muted-foreground transition hover:text-foreground sm:inline-flex"
                  >
                    <ShieldCheck className="h-4 w-4" />
                    <span>{t("My work", "Meine Arbeit")}</span>
                    {workCount > 0 && (
                      <span className="grid h-5 min-w-5 place-items-center rounded-full bg-[color:var(--status-warning)] px-1 text-[10px] font-semibold text-black">
                        {workCount}
                      </span>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={() => setWorkOpen(true)}
                    aria-label={t("Open my work", "Meine Arbeit öffnen")}
                    className="relative grid h-10 w-10 place-items-center rounded-md border border-border bg-panel text-muted-foreground transition hover:text-foreground sm:hidden"
                  >
                    <ShieldCheck className="h-4 w-4" />
                    {workCount > 0 && (
                      <span className="absolute -right-1 -top-1 grid h-5 min-w-5 place-items-center rounded-full bg-[color:var(--status-warning)] px-1 text-[10px] font-semibold text-black">
                        {workCount}
                      </span>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={() => setNotifOpen(true)}
                    aria-label={t("Alerts", "Benachrichtigungen")}
                    className="relative grid h-10 w-10 place-items-center rounded-md border border-border bg-panel text-muted-foreground transition hover:text-foreground"
                  >
                    <Bell className="h-4 w-4" />
                    {notifCount > 0 && (
                      <span className="absolute -right-1 -top-1 grid h-5 min-w-5 place-items-center rounded-full bg-[color:var(--status-warning)] px-1 text-[10px] font-semibold text-black">
                        {notifCount}
                      </span>
                    )}
                  </button>
                  {/* Was "LK" / "Lena Krüger" / "Administrator" for every caller, on
              every deployment. A workspace that narrows what you see by who you
              are cannot have somebody else's name in its corner. */}
                  <div className="flex items-center gap-3 rounded-md border border-border bg-panel py-1.5 pl-1.5 pr-3">
                    <Link
                      to="/profile"
                      aria-label={t("Profile", "Profil")}
                      title={t("Profile", "Profil")}
                      className="flex items-center gap-2 rounded-md transition hover:opacity-80"
                    >
                      <span className="grid h-7 w-7 place-items-center rounded-full bg-primary/20 text-xs font-semibold text-primary">
                        {initials(standing.displayName)}
                      </span>
                      <div className="hidden text-xs leading-tight sm:block">
                        <div className="font-medium">{standing.displayName || "—"}</div>
                        <div className="text-muted-foreground">
                          {assignedRole ?? roleLabel(standing.role, t)}
                        </div>
                      </div>
                    </Link>
                    <button
                      type="button"
                      onClick={signOut}
                      aria-label={t("Sign out", "Abmelden")}
                      title={t("Sign out", "Abmelden")}
                      className="ml-1 inline-flex h-7 w-7 items-center justify-center rounded-md border border-border bg-background/40 text-muted-foreground transition hover:text-foreground focus:outline-none"
                    >
                      <LogOut className="h-3.5 w-3.5" />
                    </button>
                    <NotificationBell />
                    {languageMenu(
                      "ml-1 inline-flex items-center gap-1 rounded-md border border-border bg-background/40 px-2 py-1 text-[11px] font-medium text-muted-foreground transition hover:text-foreground focus:outline-none",
                    )}
                  </div>
                </>
              )}
            </header>

            <main
              className={cn(
                "min-w-0 flex-1",
                // These pages own their scrolling: a bounded flex column lets them
                // fill the height under the header.
                fillsHeight ? "flex min-h-0 flex-col" : "px-4 py-6 md:px-8 md:py-8",
                // Room to scroll the last rows and table columns out from under
                // the floating Copilot button (56 px at 20 px from the bottom).
                // Not the flow editor's: its canvas pans under the button.
                showsDock &&
                  !isFlowEditorPath(pathname) &&
                  "pb-[calc(7rem+env(safe-area-inset-bottom,0px))] md:pb-[calc(7rem+env(safe-area-inset-bottom,0px))]",
              )}
            >
              {/* At the top of the page, in its flow: it covers neither the tab
              bar nor anything on the page. Not on the Copilot on a phone, whose
              chat needs the whole height for the conversation. */}
              {(pathname !== "/oscar" || !isMobile) && (
                <InstallHint className={fillsHeight ? "mx-2 mt-3 shrink-0" : "mb-4"} />
              )}
              {/* Only in the installed app (the install hint covers the rest),
              and on the Copilot too: the installed app starts there. */}
              <PushEnableCard
                compact={pathname === "/oscar"}
                className={fillsHeight ? "mx-2 mt-3 shrink-0" : "mb-4"}
              />
              <EditionBanners />
              <EditionCapabilityGate path={pathname}>
                <Outlet />
              </EditionCapabilityGate>
            </main>
          </div>
          <MyWorkSheet open={workOpen} onOpenChange={setWorkOpen} />
          <NotificationsSheet
            open={notifOpen}
            onOpenChange={setNotifOpen}
            onOpenApprovals={() => navigate({ to: "/workspace" })}
          />
          {/*
        The app-wide <Toaster/> lives in `routes/__root.tsx`, not here: mounting
        it inside the shell meant it was created fresh on every /login -> / swap,
        and `sonner` does not replay toasts raised before a Toaster mounted. It
        still follows this theme -- root reads the same persisted "bf-theme".
      */}
          {showsDock && <CopilotDock />}
          {showsTabBar && (
            <MobileTabBar
              workCount={workCount}
              workCountReady={workCountReady}
              showsCopilot={showsNavTo("/oscar")}
              showsRuns={showsNavTo("/activity")}
            />
          )}
          {isMobile && (
            <Sheet open={navOpen} onOpenChange={setNavOpen}>
              <SheetContent
                side="left"
                aria-describedby={undefined}
                className="flex w-72 max-w-[85vw] flex-col gap-0 bg-sidebar p-0 pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)] pl-[env(safe-area-inset-left)]"
                // A tapped link closes the drawer even when it leads to the page
                // already open, which the route-change effect would not notice.
                onClick={(e) => {
                  if ((e.target as Element).closest("a")) setNavOpen(false);
                }}
              >
                <SheetTitle className="flex items-center py-5 pr-12 pl-6">
                  <img
                    src={theme === "dark" ? "/oc8_Logo_white.svg" : "/oc8_Logo.svg"}
                    alt="oc8"
                    className="h-9 w-auto shrink-0 select-none"
                    draggable={false}
                  />
                </SheetTitle>
                <SidebarNavigation {...navigationProps} collapsed={false} panelIdPrefix="drawer-" />
                {/* What the phone header gave up, one tap from the menu. */}
                <div
                  data-testid="drawer-footer"
                  className="flex shrink-0 flex-col gap-3 border-t border-sidebar-border px-4 py-3"
                >
                  <Link
                    to="/profile"
                    aria-label={t("Profile", "Profil")}
                    className="flex min-w-0 items-center gap-2 rounded-md transition hover:opacity-80"
                  >
                    <span className="grid h-8 w-8 shrink-0 place-items-center rounded-full bg-primary/20 text-xs font-semibold text-primary">
                      {initials(standing.displayName)}
                    </span>
                    <span className="min-w-0 text-xs leading-tight">
                      <span className="block truncate font-medium">
                        {standing.displayName || "—"}
                      </span>
                      <span className="block truncate text-muted-foreground">
                        {assignedRole ?? roleLabel(standing.role, t)}
                      </span>
                    </span>
                  </Link>
                  <button
                    type="button"
                    onClick={() => {
                      setNavOpen(false);
                      setNotifOpen(true);
                    }}
                    className="flex h-10 items-center gap-2 rounded-md border border-border bg-panel px-3 text-sm text-muted-foreground transition hover:text-foreground"
                  >
                    <Bell className="h-4 w-4 shrink-0" />
                    <span className="min-w-0 flex-1 truncate text-left">
                      {t("Notifications", "Benachrichtigungen")}
                    </span>
                    {unreadNotifications > 0 && (
                      <span className="grid h-5 min-w-5 place-items-center rounded-full bg-primary px-1 text-[10px] font-semibold text-primary-foreground">
                        {unreadNotifications > 9 ? "9+" : unreadNotifications}
                      </span>
                    )}
                  </button>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={toggleTheme}
                      aria-label={themeLabel}
                      className="grid h-10 w-10 shrink-0 place-items-center rounded-md border border-border bg-panel text-muted-foreground transition hover:text-foreground"
                    >
                      {theme === "dark" ? (
                        <Sun className="h-4 w-4" />
                      ) : (
                        <Moon className="h-4 w-4" />
                      )}
                    </button>
                    {languageMenu(
                      "inline-flex h-10 shrink-0 items-center gap-1 rounded-md border border-border bg-panel px-2 text-[11px] font-medium text-muted-foreground transition hover:text-foreground focus:outline-none",
                      "start",
                    )}
                    <button
                      type="button"
                      onClick={signOut}
                      aria-label={t("Sign out", "Abmelden")}
                      className="ml-auto grid h-10 w-10 shrink-0 place-items-center rounded-md border border-border bg-panel text-muted-foreground transition hover:text-foreground"
                    >
                      <LogOut className="h-4 w-4" />
                    </button>
                  </div>
                </div>
              </SheetContent>
            </Sheet>
          )}
        </div>
      </CopilotPhoneHeaderContext.Provider>
    </MobileNavContext.Provider>
  );
}

export function Panel({
  className,
  children,
  id,
}: {
  className?: string;
  children: React.ReactNode;
  id?: string;
}) {
  return (
    <div
      id={id}
      className={cn(
        "rounded-xl border border-border bg-panel shadow-[0_1px_0_0_oklch(1_0_0/6%)_inset,0_10px_30px_-20px_oklch(0_0_0/60%)]",
        className,
      )}
    >
      {children}
    </div>
  );
}

export function StatusPill({
  status,
  className,
}: {
  status: import("@/lib/mock-data").AgentStatus;
  className?: string;
}) {
  const t = useT();
  const meta = {
    running: { label: t("running", "läuft"), color: "var(--status-running)" },
    warning: { label: t("waiting", "wartet"), color: "var(--status-warning)" },
    error: { label: t("error", "fehler"), color: "var(--status-error)" },
    paused: { label: t("paused", "pausiert"), color: "var(--status-paused)" },
    waiting_for_task: {
      label: t("Waiting for task", "Wartet auf Aufgabe"),
      color: "var(--status-waiting-for-task)",
    },
  }[status];
  return <TonePill label={meta.label} color={meta.color} className={className} />;
}
