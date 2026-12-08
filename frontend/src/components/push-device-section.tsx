// "Push on this device": where this browser stands with push notifications,
// and the one switch for it. The per-kind choices sit below it on the profile.
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { isIOS, isStandalone } from "@/components/install-hint";
import { useT } from "@/lib/i18n";
import {
  getPushSubscriptionStatus,
  isPushSupported,
  prefetchVapidKey,
  subscribeToPush,
  unsubscribeFromPush,
} from "@/lib/push-notifications";

/** What this device can do, read from the browser: only after mounting. */
type Capability = "unknown" | "unsupported" | "needs-install" | "blocked" | "ready";

function readCapability(): Capability {
  // iPhone push exists only in the installed app, and there the browser does
  // not even offer the API: the cue to install comes first.
  if (isIOS() && !isStandalone()) return "needs-install";
  if (!isPushSupported()) return "unsupported";
  return Notification.permission === "denied" ? "blocked" : "ready";
}

export function PushDeviceSection() {
  const t = useT();
  const [capability, setCapability] = useState<Capability>("unknown");
  const [subscription, setSubscription] = useState<PushSubscription | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setCapability(readCapability());
    void prefetchVapidKey();
    getPushSubscriptionStatus()
      .then(setSubscription)
      .catch(() => {})
      .finally(() => setLoading(false));
  }, []);

  async function handleToggle() {
    setError(null);
    setBusy(true);
    try {
      if (subscription) {
        await unsubscribeFromPush(subscription);
        setSubscription(null);
      } else {
        await subscribeToPush();
        const status = await getPushSubscriptionStatus();
        setSubscription(status);
        toast.success(t("Notifications enabled", "Benachrichtigungen aktiviert"));
      }
    } catch (err) {
      if (err instanceof Error && err.message === "permission-denied") {
        setCapability("blocked");
      } else if (err instanceof Error && err.message === "push-not-configured") {
        // Distinct from a browser refusal on purpose: nothing the operator can
        // do in their browser fixes a server without VAPID keys.
        setError(
          t(
            "Push notifications aren't configured on this server yet.",
            "Push-Benachrichtigungen sind auf diesem Server noch nicht eingerichtet.",
          ),
        );
      } else {
        setError(t("Something went wrong.", "Etwas ist schiefgelaufen."));
      }
    } finally {
      setBusy(false);
    }
  }

  const help: Partial<Record<Capability, string>> = {
    unsupported: t(
      "This browser does not support notifications.",
      "Dieser Browser unterstützt keine Benachrichtigungen.",
    ),
    "needs-install": t(
      "Add oc8 to your Home Screen first (Share → Add to Home Screen).",
      "Füge oc8 zuerst zum Home-Bildschirm hinzu (Teilen → Zum Home-Bildschirm).",
    ),
    blocked: t(
      "Allow oc8 again in the browser or in the system settings.",
      "Im Browser oder in den Systemeinstellungen für oc8 wieder erlauben.",
    ),
  };

  return (
    <section aria-label={t("Push on this device", "Push auf diesem Gerät")}>
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="text-sm font-medium text-foreground">
            {t("Push on this device", "Push auf diesem Gerät")}
          </div>
          {subscription && capability === "ready" && (
            <div className="text-xs text-muted-foreground">{t("Active", "Aktiv")}</div>
          )}
          {help[capability] && (
            <div className="text-xs text-muted-foreground">{help[capability]}</div>
          )}
          {error && <div className="mt-1 text-xs text-destructive">{error}</div>}
        </div>
        {(capability === "ready" || (capability === "blocked" && subscription)) && (
          <button
            type="button"
            disabled={loading || busy}
            onClick={handleToggle}
            aria-pressed={!!subscription}
            className="h-8 shrink-0 rounded-md border border-border bg-panel px-3 text-xs font-medium text-foreground transition hover:bg-accent disabled:opacity-50"
          >
            {subscription ? t("Turn off", "Ausschalten") : t("Turn on", "Einschalten")}
          </button>
        )}
      </div>
    </section>
  );
}
