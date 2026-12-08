// A one-time card in the installed app (home screen): turn notifications on
// with one tap, so approvals and questions reach the phone right away. The
// permission prompt must follow a tap, which is why this is a button and not
// something done on load. Not in a browser tab (the install hint comes first
// there, and iOS has no push before install), not framed, not once the person
// has answered the browser's prompt, subscribed, or dismissed the card.
import { Bell, X } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { isStandalone } from "@/components/install-hint";
import { useT } from "@/lib/i18n";
import { isFramed } from "@/lib/mobile-shell";
import {
  getPushSubscriptionStatus,
  isPushSupported,
  prefetchVapidKey,
  subscribeToPush,
} from "@/lib/push-notifications";
import { cn } from "@/lib/utils";

export const PUSH_CARD_DISMISSED_KEY = "oc8-push-card-dismissed";

function wasDismissed(): boolean {
  try {
    return window.localStorage.getItem(PUSH_CARD_DISMISSED_KEY) !== null;
  } catch {
    return false;
  }
}

function rememberDismissed(): void {
  try {
    window.localStorage.setItem(PUSH_CARD_DISMISSED_KEY, "1");
  } catch {
    // Private mode: the card comes back next time, which is harmless.
  }
}

export function PushEnableCard({
  className,
  compact = false,
}: {
  className?: string;
  /** One line, for above the Copilot chat. */
  compact?: boolean;
}) {
  const t = useT();
  // The server (and the first client render, to match it) cannot know the
  // browser: nothing is shown, and nothing read from it, before mounting.
  const [eligible, setEligible] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (
      isFramed() ||
      !isStandalone() ||
      !isPushSupported() ||
      Notification.permission !== "default" ||
      wasDismissed()
    ) {
      return;
    }
    void prefetchVapidKey();
    let cancelled = false;
    getPushSubscriptionStatus()
      .then((subscription) => {
        if (!cancelled && subscription === null) setEligible(true);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);

  if (!eligible) return null;

  const dismiss = () => {
    rememberDismissed();
    setEligible(false);
  };

  const enable = async () => {
    setBusy(true);
    try {
      await subscribeToPush();
      setEligible(false);
      toast.success(t("Notifications enabled", "Benachrichtigungen aktiviert"));
    } catch (err) {
      if (err instanceof Error && err.message === "permission-denied") {
        // Answered in the browser's prompt: asking again would not help.
        setEligible(false);
      } else if (err instanceof Error && err.message === "push-not-configured") {
        // Nothing the person can do: not worth another tap, this session.
        setEligible(false);
        toast.error(
          t(
            "Push notifications aren't configured on this server yet.",
            "Push-Benachrichtigungen sind auf diesem Server noch nicht eingerichtet.",
          ),
        );
      } else {
        toast.error(t("Something went wrong.", "Etwas ist schiefgelaufen."));
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <aside
      aria-label={t("Turn on notifications", "Benachrichtigungen aktivieren")}
      className={cn(
        "flex gap-3 rounded-lg border border-primary/30 bg-primary/5 text-sm",
        compact ? "items-center px-3 py-2" : "items-start p-3",
        className,
      )}
    >
      <Bell className="mt-0.5 size-4 shrink-0 text-primary" aria-hidden />
      <div className="min-w-0 flex-1">
        <p className="font-medium">{t("Turn on notifications", "Benachrichtigungen aktivieren")}</p>
        {!compact && (
          <p className="text-muted-foreground">
            {t(
              "So you see approvals and questions right away.",
              "Damit du Freigaben und Rückfragen sofort siehst.",
            )}
          </p>
        )}
      </div>
      <button
        type="button"
        disabled={busy}
        onClick={() => void enable()}
        className="inline-flex shrink-0 items-center rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-50"
      >
        {t("Turn on", "Aktivieren")}
      </button>
      <button
        type="button"
        onClick={dismiss}
        aria-label={t("Dismiss", "Ausblenden")}
        className="-m-1.5 grid size-9 shrink-0 place-items-center rounded-md text-muted-foreground hover:text-foreground"
      >
        <X className="size-4" aria-hidden />
      </button>
    </aside>
  );
}
