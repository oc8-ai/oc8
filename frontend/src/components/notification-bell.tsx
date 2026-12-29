import { useNavigate } from "@tanstack/react-router";
import {
  AlertTriangle,
  Bell,
  BellRing,
  BookUser,
  CheckCircle2,
  CircleQuestionMark,
  DatabaseZap,
  Eye,
  LayoutDashboard,
  Lightbulb,
  ShieldQuestionMark,
  Table2,
  Unplug,
  Workflow,
  ZapOff,
} from "lucide-react";
import { toast } from "sonner";

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useT } from "@/lib/i18n";
import {
  type Notification,
  useMarkAllRead,
  useMarkRead,
  useNotifications,
  useUnreadCount,
} from "@/lib/notifications-api";
import { useReadWatchesAnew } from "@/lib/world-watch-api";

const KIND_ICON = {
  "approval.created": ShieldQuestionMark,
  "clarification.created": CircleQuestionMark,
  "board.available": LayoutDashboard,
  "run.failed": AlertTriangle,
  "approval.decided": CheckCircle2,
  "agent.message": BellRing,
  "batch.finished": Table2,
  "flow.finished": Workflow,
  agent_learned: BellRing,
  agent_lesson_proposed: ShieldQuestionMark,
  // Links to the agent's "Tools & Zugriff" tab (`?tab=guardrails`).
  agent_rule_suggested: Lightbulb,
  // A flow trigger switched off (`collab.flow_triggers`): links to the editor.
  "trigger.paused": ZapOff,
  // Links to `/governance`, or to the owner's own agent.
  "data_rights.review": DatabaseZap,
  "world.source_stopped": Unplug,
  // One of the person's own logins: links to their connections.
  "world.own_stopped": Unplug,
  "directory.changed_over": BookUser,
  // Says only that something is new: links to the watch in the company overview.
  "world.watch": Eye,
  // Somebody else linked the messenger account: links to the profile.
  "messenger.link_ended": Unplug,
} as const;

function relativeTime(iso: string, t: ReturnType<typeof useT>): string {
  const minutes = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 60000));
  if (minutes < 1) return t("just now", "gerade eben");
  if (minutes < 60) return t(`${minutes} min ago`, `vor ${minutes} Min.`);
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return t(`${hours} h ago`, `vor ${hours} Std.`);
  const days = Math.floor(hours / 24);
  return t(`${days} d ago`, `vor ${days} T.`);
}

/** Open one notification: mark it read (when it is not yet) and go to its target.
 *  Shared by the desktop dropdown and the phone sheet. */
export function useOpenNotification(onDone?: () => void) {
  const t = useT();
  const navigate = useNavigate();
  const markRead = useMarkRead();
  const readWatchesAnew = useReadWatchesAnew();
  return (n: Notification) => {
    const isOfWatch = n.kind === "world.watch";
    // The news of a watch count as seen once its page has shown them. One that names no watch
    // has no such page.
    if (!n.read && !(isOfWatch && /[?&]watch=/.test(n.link))) {
      markRead.mutate(n.id, {
        onError: () =>
          toast.error(
            t(
              "Couldn't mark the notification as read",
              "Die Benachrichtigung konnte nicht als gelesen markiert werden",
            ),
          ),
      });
    }
    // Only an in-app path: never an absolute or protocol-relative URL.
    if (/^\/(?![/\\])/.test(n.link)) {
      navigate({
        href: n.link,
        // The page it leads to may be the one that is open.
        ...(isOfWatch ? { state: { noticeOpened: Date.now() + Math.random() } } : {}),
      });
    }
    if (isOfWatch) readWatchesAnew();
    onDone?.();
  };
}

/** What one notification shows, whatever container lists it. */
export function NotificationRowContent({ n }: { n: Notification }) {
  const t = useT();
  const Icon = KIND_ICON[n.kind as keyof typeof KIND_ICON] ?? Bell;
  return (
    <>
      <Icon className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
      <div className="min-w-0 flex-1">
        <div className="text-xs font-medium">{n.title}</div>
        <div className="whitespace-pre-line text-xs text-muted-foreground">{n.body}</div>
        <div className="mt-0.5 text-[10px] text-muted-foreground">
          {relativeTime(n.createdAt, t)}
        </div>
      </div>
      {!n.read && (
        <span
          aria-label={t("Unread", "Ungelesen")}
          className="mt-1 h-2 w-2 shrink-0 rounded-full bg-primary"
        />
      )}
    </>
  );
}

/** The "Mark all as read" button: persists through the API. */
export function MarkAllReadButton({ className }: { className?: string }) {
  const t = useT();
  const markAll = useMarkAllRead();
  return (
    <button type="button" onClick={() => markAll.mutate()} className={className}>
      {t("Mark all as read", "Alle als gelesen markieren")}
    </button>
  );
}

function NotificationEmpty() {
  const t = useT();
  return (
    <div className="px-2 py-6 text-center text-xs text-muted-foreground">
      {t("No notifications", "Keine Benachrichtigungen")}
    </div>
  );
}

/** The API-backed list as plain rows, for a sheet: the same data and actions
 *  as the dropdown, with a tap target per row. */
export function NotificationsPanel({ onNavigate }: { onNavigate?: () => void }) {
  const { data: items = [] } = useNotifications();
  const open = useOpenNotification(onNavigate);
  if (items.length === 0) return <NotificationEmpty />;
  return (
    <ul className="divide-y divide-border">
      {items.map((n) => (
        <li key={n.id}>
          <button
            type="button"
            onClick={() => open(n)}
            className="flex w-full items-start gap-2 px-4 py-3 text-left transition hover:bg-accent/40"
          >
            <NotificationRowContent n={n} />
          </button>
        </li>
      ))}
    </ul>
  );
}

export function NotificationBell() {
  const t = useT();
  const { data: count = 0 } = useUnreadCount();
  const { data: items = [] } = useNotifications();
  const open = useOpenNotification();

  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={t("Notifications", "Benachrichtigungen")}
        className="relative ml-1 inline-flex h-7 w-7 items-center justify-center rounded-md border border-border bg-background/40 text-muted-foreground transition hover:text-foreground focus:outline-none"
      >
        <Bell className="h-3.5 w-3.5" />
        {count > 0 && (
          <span className="absolute -right-1.5 -top-1.5 grid h-4 min-w-4 place-items-center rounded-full bg-primary px-1 text-[9px] font-semibold leading-none text-primary-foreground">
            {count > 9 ? "9+" : count}
          </span>
        )}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-[min(22rem,calc(100vw-2rem))]">
        <div className="flex items-center justify-between px-2 py-1.5">
          <span className="text-xs font-semibold">{t("Notifications", "Benachrichtigungen")}</span>
          <MarkAllReadButton className="text-[11px] text-muted-foreground hover:text-foreground" />
        </div>
        <DropdownMenuSeparator />
        {items.length === 0 ? (
          <NotificationEmpty />
        ) : (
          <div className="max-h-96 overflow-y-auto">
            {items.map((n) => (
              <DropdownMenuItem
                key={n.id}
                onSelect={() => open(n)}
                className="items-start gap-2 whitespace-normal"
              >
                <NotificationRowContent n={n} />
              </DropdownMenuItem>
            ))}
          </div>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
