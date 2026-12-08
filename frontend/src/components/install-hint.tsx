// A one-time hint to install oc8 as an app. On phones it puts oc8 on the home
// screen, where it can send notifications: on iOS how to (Share -> Add to Home
// Screen), elsewhere a button for the browser's own install prompt when it
// offered one. On the desktop: that button in Chromium browsers, the steps
// (File -> Add to Dock) in Safari 17+, nothing in Firefox. Not when already
// installed, not inside a frame (the Odoo embed), not once dismissed (one
// dismissal covers phone and desktop).
import { AppWindow, Download, X } from "lucide-react";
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

/** Safari 17+ on a Mac, which can add a site to the Dock. Chrome, Edge and
 *  the like carry "Safari" in their user agent too, so they are ruled out, and
 *  so is an iPad that reports itself as a Mac. */
function isDesktopSafari(): boolean {
  const ua = navigator.userAgent;
  if (!/Macintosh/.test(ua) || navigator.maxTouchPoints > 1) return false;
  if (/Chrome|Chromium|CriOS|Edg|OPR|Firefox|FxiOS/.test(ua)) return false;
  const version = /Version\/(\d+)/.exec(ua);
  return version !== null && /Safari\//.test(ua) && Number(version[1]) >= 17;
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
 *  on a phone or the desktop, not framed, not installed, not dismissed. A
 *  browser that fires `beforeinstallprompt` is one the hint can offer it in. */
function hintCanShow(): boolean {
  return !isFramed() && !isStandalone() && !wasDismissed();
}

if (typeof window !== "undefined") {
  window.addEventListener("beforeinstallprompt", (event) => {
    // Held back only where our hint offers it in its place: everywhere else
    // (a frame, the installed app, after dismissal) the browser keeps its
    // own install UI.
    if (!hintCanShow()) return;
    event.preventDefault();
    setOffered(event as BeforeInstallPromptEvent);
  });
  window.addEventListener("appinstalled", () => setOffered(null));
}

export function InstallHint({ className }: { className?: string }) {
  const t = useT();
  const isMobile = useIsMobile();
  const [dismissed, setDismissed] = useState(false);
  const [prompt, setPrompt] = useState(() => offered);
  // The server (and the first client render, to match it) cannot know the
  // browser: nothing is shown, and nothing read from it, before mounting.
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setDismissed(wasDismissed());
    setMounted(true);
    listeners.add(setPrompt);
    return () => {
      listeners.delete(setPrompt);
    };
  }, []);

  if (!mounted || dismissed || isFramed() || isStandalone()) return null;
  // Steps to follow (no install prompt exists there): iOS on a phone,
  // Safari's Dock on a Mac. Otherwise the browser's prompt, or nothing.
  const steps = isMobile ? isIOS() : !prompt && isDesktopSafari();
  if (!steps && !prompt) return null;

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
        "flex gap-3 rounded-lg border border-primary/30 bg-primary/5 text-sm",
        isMobile ? "items-start p-3" : "items-center px-3 py-2",
        className,
      )}
    >
      {!isMobile && <AppWindow className="size-4 shrink-0 text-primary" aria-hidden />}
      <p className="min-w-0 flex-1 break-words">
        {isMobile
          ? steps
            ? t(
                "Tap Share → Add to Home Screen to get notifications.",
                "Tippe auf Teilen → Zum Home-Bildschirm, damit du Benachrichtigungen bekommst.",
              )
            : t(
                "Install oc8 on your phone to get notifications.",
                "Installiere oc8 auf deinem Handy, damit du Benachrichtigungen bekommst.",
              )
          : steps
            ? t(
                "Use oc8 as an app: its own window, quick to reach from your Dock. Choose File → Add to Dock.",
                "Nutze oc8 als App – eigenes Fenster, schnell im Dock. Wähle Ablage → Zum Dock hinzufügen.",
              )
            : t(
                "Install oc8 as an app: its own window, quick to reach from your dock or taskbar",
                "Installiere oc8 als App – eigenes Fenster, schnell im Dock oder in der Taskleiste",
              )}
      </p>
      {!steps && (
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
