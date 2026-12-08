import {
  AlertTriangle,
  Bell,
  CheckCircle2,
  ChevronRight,
  Clock,
  Info,
  Sparkles,
  X,
  XCircle,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { MarkAllReadButton, NotificationsPanel } from "@/components/notification-bell";
import {
  Sheet,
  SheetClose,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { useIsMobile } from "@/hooks/use-mobile";
import { useActivity, useAgents, useDepartments } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import type { ActivityItem } from "@/lib/mock-data";
import { useUnreadCount } from "@/lib/notifications-api";
import { cn } from "@/lib/utils";

// The approvals half of this file is GONE, not merely unmounted: it was a sheet
// mounted globally in app-shell with no URL of its own, and it listed and decided
// approvals with no idea whose they were. Its replacement is the route
// `src/routes/workspace.tsx`. Two inboxes over one queue is how the two drift,
// so there is only one.
//
// What is left here is NotificationsSheet.

// ============= Notifications =============

type Notif = ActivityItem & { read: boolean };
type ActivityFilter = "all" | "warning" | "error" | "info";

interface SheetProps {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  onOpenApprovals: () => void;
}

/** One notification list per screen size: on a desktop the Alerts sheet beside
 *  the header's bell dropdown; on a phone one sheet that holds both. */
export function NotificationsSheet(props: SheetProps) {
  const isMobile = useIsMobile();
  return isMobile ? <PhoneNotificationsSheet {...props} /> : <DesktopActivitySheet {...props} />;
}

/** The agent activity feed with a read flag per item, kept on this device. */
function useActivityItems() {
  const { data: activityData } = useActivity({ limit: 50 });
  const [items, setItems] = useState<Notif[]>([]);
  useEffect(() => {
    if (!activityData) return;
    setItems((prev) => {
      const prevById = new Map(prev.map((i) => [i.id, i]));
      return activityData.map((a, i) => prevById.get(a.id) ?? { ...a, read: i > 3 });
    });
  }, [activityData]);
  const markAllRead = () => setItems((prev) => prev.map((i) => ({ ...i, read: true })));
  const markRead = (id: string) =>
    setItems((prev) => prev.map((i) => (i.id === id ? { ...i, read: true } : i)));
  return { items, markAllRead, markRead, unread: items.filter((i) => !i.read).length };
}

function useFilterLabel() {
  const t = useT();
  return (f: ActivityFilter) =>
    ({
      all: t("All", "Alle"),
      warning: t("Approvals", "Freigaben"),
      error: t("Errors", "Fehler"),
      info: t("Info", "Info"),
    })[f];
}

function FilterChips({
  filter,
  onChange,
}: {
  filter: ActivityFilter;
  onChange: (f: ActivityFilter) => void;
}) {
  const label = useFilterLabel();
  return (
    <div className="flex flex-wrap gap-1">
      {(["all", "warning", "error", "info"] as const).map((f) => (
        <button
          key={f}
          type="button"
          onClick={() => onChange(f)}
          className={cn(
            "rounded-full border px-2.5 py-1 text-[11px] transition",
            filter === f
              ? "border-primary/40 bg-primary/10 text-primary"
              : "border-border bg-background/40 text-muted-foreground hover:text-foreground",
          )}
        >
          {label(f)}
        </button>
      ))}
    </div>
  );
}

function ActivityList({
  items,
  filter,
  onMarkRead,
  onClose,
  onOpenApprovals,
  listClassName,
  emptyClassName,
}: {
  items: Notif[];
  filter: ActivityFilter;
  onMarkRead: (id: string) => void;
  onClose: () => void;
  onOpenApprovals: () => void;
  listClassName: string;
  emptyClassName?: string;
}) {
  const t = useT();
  const { data: agentsPage } = useAgents({ pageSize: 200 });
  const { data: departmentsPage } = useDepartments({ pageSize: 200 });
  const filtered = useMemo(
    () => (filter === "all" ? items : items.filter((i) => i.status === filter)),
    [items, filter],
  );

  if (filtered.length === 0) {
    return (
      <EmptyState
        className={emptyClassName}
        icon={<Sparkles className="h-6 w-6 text-primary" />}
        title={t("Nothing here", "Nichts hier")}
        body={t(
          "No notifications match this filter.",
          "Keine Benachrichtigungen passen zu diesem Filter.",
        )}
      />
    );
  }
  return (
    <ul className={cn("divide-y divide-border overflow-y-auto", listClassName)}>
      {filtered.map((n) => {
        const a = agentsPage?.items?.find((x) => x.id === n.agentId);
        const dept = a?.departmentId
          ? departmentsPage?.items?.find((d) => d.id === a.departmentId)
          : null;
        return (
          <li key={n.id} className="px-5 py-3">
            <div className="flex items-start gap-3">
              <StatusIcon status={n.status} />
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <span className="truncate text-sm font-medium">{a?.name ?? "Agent"}</span>
                  {dept && (
                    <span className="rounded-full border border-border bg-background/40 px-1.5 py-0.5 text-[10px] text-muted-foreground">
                      {dept.name}
                    </span>
                  )}
                  {!n.read && (
                    <span className="h-1.5 w-1.5 rounded-full bg-primary shadow-[0_0_8px_var(--primary)]" />
                  )}
                </div>
                <p className="mt-0.5 text-sm text-foreground/90">{n.message}</p>
                {n.detail && <p className="mt-1 text-xs text-muted-foreground">{n.detail}</p>}
                <div className="mt-1.5 flex items-center gap-3 text-[11px] text-muted-foreground">
                  <span className="inline-flex items-center gap-1">
                    <Clock className="h-3 w-3" /> {n.time}
                  </span>
                  {n.status === "warning" && (
                    <button
                      type="button"
                      onClick={() => {
                        onClose();
                        onOpenApprovals();
                      }}
                      className="inline-flex items-center gap-1 text-primary hover:brightness-110"
                    >
                      {t("Open in approvals", "In Freigaben öffnen")}{" "}
                      <ChevronRight className="h-3 w-3" />
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => onMarkRead(n.id)}
                    className="ml-auto text-muted-foreground/70 hover:text-foreground"
                    title={t("Dismiss", "Ausblenden")}
                    aria-label={t("Dismiss", "Ausblenden")}
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            </div>
          </li>
        );
      })}
    </ul>
  );
}

function DesktopActivitySheet({ open, onOpenChange, onOpenApprovals }: SheetProps) {
  const t = useT();
  const { items, markAllRead, markRead, unread } = useActivityItems();
  const [filter, setFilter] = useState<ActivityFilter>("all");

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent
        side="right"
        hideClose
        className="w-full sm:max-w-[min(92vw,520px)] border-border bg-background p-0"
      >
        <SheetHeader className="border-b border-border px-6 py-4 text-left">
          <div className="flex items-center gap-2">
            <div className="grid h-8 w-8 place-items-center rounded-md bg-primary/15 text-primary">
              <Bell className="h-4 w-4" />
            </div>
            <div className="min-w-0 flex-1">
              <SheetTitle className="font-serif text-xl leading-tight">
                {t("Notifications", "Benachrichtigungen")}
              </SheetTitle>
              <SheetDescription className="text-xs text-muted-foreground">
                {unread === 0
                  ? t("You're all caught up.", "Alles gelesen.")
                  : t(
                      `${unread} unread · latest agent activity`,
                      `${unread} ungelesen · letzte Agenten-Aktivität`,
                    )}
              </SheetDescription>
            </div>
            <button
              type="button"
              onClick={markAllRead}
              className="rounded-md border border-border bg-background/40 px-2 py-1 text-[11px] text-muted-foreground transition hover:text-foreground"
            >
              {t("Mark all read", "Alle als gelesen markieren")}
            </button>
            <SheetClose
              aria-label={t("Close", "Schließen")}
              className="grid h-8 w-8 shrink-0 place-items-center rounded-md text-muted-foreground transition hover:text-foreground focus:outline-none focus:ring-2 focus:ring-ring"
            >
              <X className="h-4 w-4" />
            </SheetClose>
          </div>
          <div className="mt-3">
            <FilterChips filter={filter} onChange={setFilter} />
          </div>
        </SheetHeader>
        <ActivityList
          items={items}
          filter={filter}
          onMarkRead={markRead}
          onClose={() => onOpenChange(false)}
          onOpenApprovals={onOpenApprovals}
          listClassName="h-[calc(100dvh-140px)]"
        />
      </SheetContent>
    </Sheet>
  );
}

/** The phone's one notification sheet. The API-backed list (what the desktop
 *  header's bell shows) comes first; the agent activity feed, which has no API
 *  equivalent, is the second tab, so no function is lost. The close button is
 *  part of the header row, so "mark all as read" is never under it. */
function PhoneNotificationsSheet({ open, onOpenChange, onOpenApprovals }: SheetProps) {
  const t = useT();
  const { data: unreadCount = 0 } = useUnreadCount();
  const activity = useActivityItems();
  const [tab, setTab] = useState<"notifications" | "activity">("notifications");
  const [filter, setFilter] = useState<ActivityFilter>("all");
  const close = () => onOpenChange(false);

  const tabs = [
    { id: "notifications", label: t("Notifications", "Benachrichtigungen"), count: unreadCount },
    { id: "activity", label: t("Activity", "Aktivität"), count: activity.unread },
  ] as const;

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent
        side="right"
        hideClose
        className="flex w-full flex-col gap-0 border-border bg-background p-0 pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)]"
      >
        <SheetHeader className="border-b border-border px-4 py-3 text-left">
          <div className="flex items-center gap-2">
            <div className="grid h-8 w-8 shrink-0 place-items-center rounded-md bg-primary/15 text-primary">
              <Bell className="h-4 w-4" />
            </div>
            <SheetTitle className="min-w-0 flex-1 truncate font-serif text-xl leading-tight">
              {t("Notifications", "Benachrichtigungen")}
            </SheetTitle>
            {tab === "notifications" ? (
              <MarkAllReadButton className="shrink-0 rounded-md border border-border bg-background/40 px-2 py-1 text-[11px] text-muted-foreground transition hover:text-foreground" />
            ) : (
              <button
                type="button"
                onClick={activity.markAllRead}
                className="shrink-0 rounded-md border border-border bg-background/40 px-2 py-1 text-[11px] text-muted-foreground transition hover:text-foreground"
              >
                {t("Mark all read", "Alle als gelesen markieren")}
              </button>
            )}
            <SheetClose
              aria-label={t("Close", "Schließen")}
              className="grid h-10 w-10 shrink-0 place-items-center rounded-md text-muted-foreground transition hover:text-foreground focus:outline-none focus:ring-2 focus:ring-ring"
            >
              <X className="h-4 w-4" />
            </SheetClose>
          </div>
          <SheetDescription className="sr-only">
            {t(
              "Your notifications and the latest agent activity",
              "Deine Benachrichtigungen und die letzte Agenten-Aktivität",
            )}
          </SheetDescription>
          <div role="tablist" className="mt-2 flex gap-1">
            {tabs.map((x) => (
              <button
                key={x.id}
                type="button"
                role="tab"
                aria-selected={tab === x.id}
                onClick={() => setTab(x.id)}
                className={cn(
                  "rounded-full border px-3 py-1.5 text-xs transition",
                  tab === x.id
                    ? "border-primary/40 bg-primary/10 text-primary"
                    : "border-border bg-background/40 text-muted-foreground hover:text-foreground",
                )}
              >
                {x.label}
                {x.count > 0 && <span className="ml-1.5 tabular-nums">{x.count}</span>}
              </button>
            ))}
          </div>
        </SheetHeader>
        {tab === "notifications" ? (
          <div className="min-h-0 flex-1 overflow-y-auto">
            <NotificationsPanel onNavigate={close} />
          </div>
        ) : (
          <div className="flex min-h-0 flex-1 flex-col">
            <div className="border-b border-border px-4 py-2">
              <FilterChips filter={filter} onChange={setFilter} />
            </div>
            <ActivityList
              items={activity.items}
              filter={filter}
              onMarkRead={activity.markRead}
              onClose={close}
              onOpenApprovals={onOpenApprovals}
              listClassName="min-h-0 flex-1"
              emptyClassName="h-auto flex-1"
            />
          </div>
        )}
      </SheetContent>
    </Sheet>
  );
}

function StatusIcon({ status }: { status: ActivityItem["status"] }) {
  const map = {
    success: { c: "var(--status-running)", Icon: CheckCircle2 },
    warning: { c: "var(--status-warning)", Icon: AlertTriangle },
    error: { c: "var(--status-error)", Icon: XCircle },
    info: { c: "var(--muted-foreground)", Icon: Info },
  }[status];
  const Icon = map.Icon;
  return (
    <div
      className="mt-0.5 grid h-7 w-7 shrink-0 place-items-center rounded-md border"
      style={{
        color: map.c,
        borderColor: `color-mix(in oklab, ${map.c} 35%, transparent)`,
        background: `color-mix(in oklab, ${map.c} 10%, transparent)`,
      }}
    >
      <Icon className="h-3.5 w-3.5" />
    </div>
  );
}

function EmptyState({
  icon,
  title,
  body,
  className,
}: {
  icon: React.ReactNode;
  title: string;
  body: string;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "flex h-[calc(100dvh-120px)] flex-col items-center justify-center gap-2 px-8 text-center",
        className,
      )}
    >
      <div className="grid h-12 w-12 place-items-center rounded-full bg-primary/10">{icon}</div>
      <div className="font-serif text-lg">{title}</div>
      <p className="max-w-sm text-sm text-muted-foreground">{body}</p>
    </div>
  );
}

// ============= Shared open helpers =============

// `oc8:open-approvals` went with the sheet. Approvals live at a URL now, so the
// way to send somebody to them is a <Link to="/workspace">, not an event that
// only works if the shell happens to be listening.
export const OPEN_NOTIFICATIONS_EVENT = "oc8:open-notifications";

export function openNotifications() {
  if (typeof window !== "undefined")
    window.dispatchEvent(new CustomEvent(OPEN_NOTIFICATIONS_EVENT));
}
