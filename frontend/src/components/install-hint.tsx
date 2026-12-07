// A one-time hint on phones to put oc8 on the home screen, where it can send
// notifications: on iOS how to (Share -> Add to Home Screen), elsewhere a
// button for the browser's own install prompt when it offered one. Not when
// already installed, not inside a frame (the Odoo embed), not once dismissed.
import { Download, X } from "lucide-react";
import { useEffect, useState } from "react";

import { useIsMobile } from "@/hooks/use-mobile";
import { useT } from "@/lib/i18n";
import { isFramed } from "@/lib/mobile-shell";
import { cn } from "@/lib/utils";

export const INSTALL_HINT_DISMISSED_KEY = "oc8-install-hint-dismissed";

/** Chromium's install prompt, held back until the person asks for it. */
interface BeforeInstallPromptEvent extends Event {
  prompt(): Promise<void>;
  userChoice: Promise<{ outcome: "accepted" | "dismissed" }>;
}

function wasDismissed(): boolean {
  try {
    return window.localStorage.getItem(INSTALL_HINT_DISMISSED_KEY) !== null;
  } catch {
    return false;
  }
}

function rememberDismissed(): void {
  try {
    window.localStorage.setItem(INSTALL_HINT_DISMISSED_KEY, "1");
  } catch {
    // Private mode: the hint comes back next time, which is harmless.
  }
}

/** Started from the home screen (installed). */
export function isStandalone(): boolean {
  return (
    window.matchMedia?.("(display-mode: standalone)").matches === true ||
    (navigator as Navigator & { standalone?: boolean }).standalone === true
  );
}

/** iPhone, iPad or iPod, including iPadOS, which reports itself as a Mac. */
export function isIOS(): boolean {
  const ua = navigator.userAgent;
  return /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
}

// The browser offers the prompt once per page load, often before the shell
// mounts (on the sign-in page): caught as soon as this module loads.
let offered: BeforeInstallPromptEvent | null = null;
const listeners = new Set<(event: BeforeInstallPromptEvent | null) => void>();

function setOffered(event: BeforeInstallPromptEvent | null) {
  offered = event;
  listeners.forEach((listener) => listener(event));
}

/** Whether the hint could show here at all, apart from the prompt itself:
 *  a phone (the width `useIsMobile` calls one), not framed, not installed,
 *  not dismissed. */
function hintCanShow(): boolean {
  return (
    window.matchMedia?.("(max-width: 767px)").matches === true &&
    !isFramed() &&
    !isStandalone() &&
    !wasDismissed()
  );
}

if (typeof window !== "undefined") {
  window.addEventListener("beforeinstallprompt", (event) => {
    // Held back only where our hint offers it in its place: everywhere else
    // (wider screens, a frame, the installed app, after dismissal) the
    // browser keeps its own install UI.
    if (!hintCanShow()) return;
    event.preventDefault();
    setOffered(event as BeforeInstallPromptEvent);
  });
  window.addEventListener("appinstalled", () => setOffered(null));
}

export function InstallHint({ className }: { className?: string }) {
  const t = useT();
  const isMobile = useIsMobile();
  const [dismissed, setDismissed] = useState(wasDismissed);
  const [prompt, setPrompt] = useState(() => offered);

  useEffect(() => {
    listeners.add(setPrompt);
    return () => {
      listeners.delete(setPrompt);
    };
  }, []);

  if (!isMobile || dismissed || isFramed() || isStandalone()) return null;
  const ios = isIOS();
  if (!ios && !prompt) return null;

  const dismiss = () => {
    rememberDismissed();
    setDismissed(true);
  };

  const install = async () => {
    if (!prompt) return;
    try {
      await prompt.prompt();
      await prompt.userChoice;
    } catch {
      // The browser refused to show it (already used, or no longer allowed).
    } finally {
      // The prompt is spent either way; the hint has had its one showing.
      setOffered(null);
      dismiss();
    }
  };

  return (
    <aside
      aria-label={t("Install oc8", "oc8 installieren")}
      className={cn(
        "flex items-start gap-3 rounded-lg border border-primary/30 bg-primary/5 p-3 text-sm",
        className,
      )}
    >
      <p className="min-w-0 flex-1 break-words">
        {ios
          ? t(
              "Tap Share → Add to Home Screen to get notifications.",
              "Tippe auf Teilen → Zum Home-Bildschirm, damit du Benachrichtigungen bekommst.",
            )
          : t(
              "Install oc8 on your phone to get notifications.",
              "Installiere oc8 auf deinem Handy, damit du Benachrichtigungen bekommst.",
            )}
      </p>
      {!ios && (
        <button
          type="button"
          onClick={() => void install()}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground"
        >
          <Download className="size-3.5" aria-hidden />
          {t("Install", "Installieren")}
        </button>
      )}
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
