import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  Outlet,
  Link,
  createRootRouteWithContext,
  useRouter,
  useRouterState,
  HeadContent,
  Scripts,
} from "@tanstack/react-router";
import { useCallback, useEffect, useState, type ReactNode } from "react";
import { flushSync } from "react-dom";

import appCss from "../styles.css?url";
import { reportLovableError } from "../lib/lovable-error-reporting";
import { AppShell } from "../components/app-shell";
import { NameInUseDialog } from "../components/connections/name-in-use-dialog";
import { Toaster } from "../components/ui/sonner";
import { LanguageProvider, useT } from "../lib/i18n";
import { LiveUpdatesProvider } from "../lib/live/provider";
import {
  hasDevSession,
  hasCommunitySession,
  needsSessionRestore,
  restoreSession,
  whenAnotherPersonSignsIn,
} from "../lib/api";
import { DevSignIn } from "../components/dev-sign-in";
import { listenForWorkerNavigation, registerAppWorker } from "../lib/app-worker";
import { THEME_COLORS } from "../lib/theme-color";
import { useKeyboardInset } from "../hooks/use-keyboard-inset";
import { dropSearchedWord, rememberReturnPath } from "../lib/return-path";

const AUTH_CONFIG_URL =
  (import.meta.env.VITE_API_URL as string | undefined) ?? "http://localhost:8099/api/v1";

// Routes genuinely reachable with NO session at all: `/login` plus the three
// self-service links added in Task 7 that a person follows precisely BECAUSE
// they cannot sign in right now -- forgot-password is for someone locked out,
// and reset-password/confirm-email are opened from a mailed link that may
// land in a browser with no session (or a different one) to begin with.
// `AuthGate`'s community-mode redirect check uses exactly this set: a
// session-less visitor anywhere else in community mode still gets bounced to
// /login, same as always. Deliberately NOT `/welcome` -- that route always
// requires a session by construction (it's only ever reached right after
// setup/login mints one), and widening the actual auth gate to admit it would
// be a real, unrequested change to the app's auth behavior, not a Task 7 concern.
const GATE_PUBLIC_ROUTES = new Set([
  "/login",
  "/forgot-password",
  "/reset-password",
  "/confirm-email",
  // Reachable pre-session: the SAML ACS redirect lands a browser here
  // directly from the IdP, with no oc8 token yet (Enterprise's SAML SSO
  // design spec §4 step 8). Inert in Community-only deployments -- the
  // route itself only exists when Enterprise's editionRoutes are composed
  // in.
  "/sso/callback",
]);

// Routes that skip the `<AppShell/>` wrapper: the gate set above, plus
// `/welcome`, which has never needed the "reachable without a session"
// treatment (see above) but has always needed this one -- it renders the same
// always-dark `PublicAuthLayout` docking station as `/login` and must not be
// wrapped in `AppShell`. Kept as a superset of `GATE_PUBLIC_ROUTES` rather
// than its own hand-maintained list so the four Task-7-relevant names are
// still declared in exactly one place.
const SHELL_PUBLIC_ROUTES = new Set([...GATE_PUBLIC_ROUTES, "/welcome"]);

import {
  EditionAppGate,
  EditionCompositionProvider,
  composeFrontendEdition,
  editionBarePaths,
} from "../edition/composition";
import { ChatSlotProviders } from "../edition/slots";
import { editionExtensions } from "@oc8/edition-entry";

// An edition's onboarding screens are full-page like `/welcome`: no app shell.
// They still need a session (unlike GATE_PUBLIC_ROUTES), and they follow the
// stored theme, so they are not part of SHELL_PUBLIC_ROUTES.
//
// Worked out on first use, not while this module loads: an edition's routes
// import this module and its entry imports those routes, so when the entry
// loads first (the server reads its hooks) this module runs before
// `editionExtensions` exists.
let editionBareRoutes: ReadonlySet<string> | undefined;
function isEditionBareRoute(pathname: string): boolean {
  editionBareRoutes ??= new Set(editionBarePaths(composeFrontendEdition(editionExtensions)));
  return editionBareRoutes.has(pathname);
}

export function AuthGate({ children }: { children: ReactNode }) {
  const t = useT();
  // `hydrated` starts false on BOTH the server and the first client render, so the
  // first paint always renders children -> no hydration mismatch. Only after mount
  // (in the effect) do we flip it and, while auth mode is still resolving/redirecting,
  // show the gate. A failed `/auth/config` fetch fails open to dev mode below.
  //
  // `children` is route-aware (see `RootComponent`): it is the bare `Outlet` on the
  // public `/login` route and `AppShell` everywhere else. That decision is therefore
  // synchronous on every render -- server, first client paint and post-hydration --
  // so `/login` can never flash the application shell while auth state resolves.
  const [hydrated, setHydrated] = useState(false);
  const [authMode, setAuthMode] = useState<"dev" | "community" | null>(null);
  // True while the remember cookie is being swapped for an access token, so
  // the sign-in is not shown (or redirected to) before that has been tried.
  const [restore, setRestore] = useState<"idle" | "restoring" | "offline">("idle");
  const startRestore = useCallback(() => {
    setRestore("restoring");
    // `unreachable` (offline, a 5xx) is not an answer: the person is not
    // signed out, so they are not sent to the sign-in either.
    void restoreSession().then((outcome) =>
      setRestore(outcome === "unreachable" ? "offline" : "idle"),
    );
  }, []);

  // Signed out for good: a word searched for before must not wait for whoever
  // signs in next, also where a step back has led to it.
  const signedOut =
    hydrated &&
    authMode !== null &&
    restore === "idle" &&
    !hasDevSession() &&
    !hasCommunitySession();
  useEffect(() => {
    if (signedOut) dropSearchedWord();
  }, [signedOut]);

  useEffect(() => {
    setHydrated(true);

    // No usable access token at start (an installed app that was closed for a
    // while): ask the remember cookie for one before showing the sign-in. After
    // mount only -- the server renders no storage and makes no request. The
    // public routes need no session, so they do not ask.
    if (!GATE_PUBLIC_ROUTES.has(window.location.pathname) && needsSessionRestore()) {
      startRestore();
    }

    // Detect auth mode for Community routing
    if (typeof window !== "undefined") {
      fetch(`${AUTH_CONFIG_URL}/auth/config`)
        .then((r) => r.json() as Promise<{ mode: string }>)
        .then((cfg) => {
          setAuthMode(cfg.mode === "community" ? "community" : "dev");
        })
        .catch(() => setAuthMode("dev")); // fail-open to dev
    }
  }, [startRestore]);

  // Reaching here means either dev/community mode is live and a session is
  // already stored, or nobody has picked a persona/logged in yet --
  // `hasDevSession()`/`hasCommunitySession()` decide that second case,
  // replacing what used to be a silent auto-mint into org_admin on the first
  // API call.
  if (hydrated && restore === "restoring") {
    return (
      <div className="flex min-h-screen items-center justify-center text-sm text-muted-foreground">
        {t("Signing in…", "Anmeldung…")}
      </div>
    );
  }
  if (hydrated && restore === "offline") {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center gap-3 text-sm text-muted-foreground">
        <p>{t("No connection – try again", "Keine Verbindung – erneut versuchen")}</p>
        <button
          type="button"
          onClick={startRestore}
          className="h-8 rounded-md border border-border bg-panel px-3 text-xs font-medium text-foreground transition hover:bg-accent"
        >
          {t("Try again", "Erneut versuchen")}
        </button>
        <a href="/login" className="text-xs underline">
          {t("Go to sign-in", "Zur Anmeldung")}
        </a>
      </div>
    );
  }

  if (hydrated && !hasDevSession() && !hasCommunitySession()) {
    // `authMode` resolves asynchronously (a `/auth/config` fetch) -- while
    // it's still null, we don't yet know whether this is community or dev
    // mode, so show a neutral loading state instead of guessing. Treating
    // null the same as "community" here previously flash-redirected every
    // session-less dev-mode load straight to /login before the fetch
    // resolved.
    if (authMode === null) {
      return (
        <div className="flex min-h-screen items-center justify-center text-sm text-muted-foreground">
          {t("Signing in…", "Anmeldung…")}
        </div>
      );
    }
    // If community mode and no community session, route to the login page --
    // unless we are already on it, in which case there is nothing to gate and
    // we fall through to render `children` (the public login `Outlet`).
    if (authMode === "community") {
      const onPublicRoute =
        typeof window !== "undefined" && GATE_PUBLIC_ROUTES.has(window.location.pathname);
      if (!onPublicRoute) {
        if (typeof window !== "undefined") {
          rememberReturnPath(window.location.pathname, window.location.search);
          window.location.href = "/login";
        }
        return (
          <div className="flex min-h-screen items-center justify-center text-sm text-muted-foreground">
            {t("Redirecting…", "Wird weitergeleitet…")}
          </div>
        );
      }
    } else {
      // Dev mode: show dev sign-in
      return <DevSignIn />;
    }
  }

  return <>{children}</>;
}

function NotFoundComponent() {
  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4">
      <div className="max-w-md text-center">
        <h1 className="text-7xl font-bold text-foreground">404</h1>
        <h2 className="mt-4 text-xl font-semibold text-foreground">Page not found</h2>
        <p className="mt-2 text-sm text-muted-foreground">
          The page you're looking for doesn't exist or has been moved.
        </p>
        <div className="mt-6">
          <Link
            to="/"
            className="inline-flex items-center justify-center rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90"
          >
            Go home
          </Link>
        </div>
      </div>
    </div>
  );
}

function ErrorComponent({ error, reset }: { error: Error; reset: () => void }) {
  console.error(error);
  const router = useRouter();
  useEffect(() => {
    reportLovableError(error, { boundary: "tanstack_root_error_component" });
  }, [error]);

  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4">
      <div className="max-w-md text-center">
        <h1 className="text-xl font-semibold tracking-tight text-foreground">
          This page didn't load
        </h1>
        <p className="mt-2 text-sm text-muted-foreground">
          Something went wrong on our end. You can try refreshing or head back home.
        </p>
        <div className="mt-6 flex flex-wrap justify-center gap-2">
          <button
            onClick={() => {
              router.invalidate();
              reset();
            }}
            className="inline-flex items-center justify-center rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90"
          >
            Try again
          </button>
          <a
            href="/"
            className="inline-flex items-center justify-center rounded-md border border-input bg-background px-4 py-2 text-sm font-medium text-foreground transition-colors hover:bg-accent"
          >
            Go home
          </a>
        </div>
      </div>
    </div>
  );
}

export const Route = createRootRouteWithContext<{ queryClient: QueryClient }>()({
  head: () => ({
    meta: [
      { charSet: "utf-8" },
      // viewport-fit=cover: without it env(safe-area-inset-*) is always 0, so
      // the composer could not keep clear of the iPhone home indicator.
      // interactive-widget: Android shrinks the layout (and dvh) for the
      // on-screen keyboard instead of covering the composer with it.
      {
        name: "viewport",
        content:
          "width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content",
      },
      { name: "mobile-web-app-capable", content: "yes" },
      { name: "apple-mobile-web-app-capable", content: "yes" },
      { name: "apple-mobile-web-app-title", content: "oc8" },
      { title: "oc8 — AI Agent Control Panel" },
      {
        name: "description",
        content:
          "oc8 is the control panel for your AI team. Monitor, control, and orchestrate every AI agent in your company from one place.",
      },
      { name: "author", content: "oc8" },
      { property: "og:title", content: "oc8 — AI Agent Control Panel" },
      { property: "og:description", content: "The command center for your AI team." },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
    ],
    links: [
      {
        rel: "stylesheet",
        href: appCss,
      },
      { rel: "icon", href: "/favicon.ico", sizes: "any" },
      { rel: "icon", href: "/octopus_oc8.svg", type: "image/svg+xml" },
      { rel: "icon", href: "/favicon-32x32.png", type: "image/png", sizes: "32x32" },
      { rel: "icon", href: "/favicon-16x16.png", type: "image/png", sizes: "16x16" },
      { rel: "apple-touch-icon", href: "/apple-touch-icon.png", sizes: "180x180" },
      { rel: "manifest", href: "/manifest.webmanifest" },
    ],
  }),
  shellComponent: RootShell,
  component: RootComponent,
  notFoundComponent: NotFoundComponent,
  errorComponent: ErrorComponent,
});

/** Browser chrome in the page's own background (styles.css --background).
 *  Rendered here, not in `head()`: HeadContent keeps one meta per name, which
 *  dropped the light half of the pair. */
export function ThemeColorMeta() {
  return (
    <>
      <meta name="theme-color" media="(prefers-color-scheme: light)" content={THEME_COLORS.light} />
      <meta name="theme-color" media="(prefers-color-scheme: dark)" content={THEME_COLORS.dark} />
    </>
  );
}

function RootShell({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <head>
        <HeadContent />
        <ThemeColorMeta />
      </head>
      <body>
        {children}
        <Scripts />
      </body>
    </html>
  );
}

/** Seen only where the reload does not come at once. */
function SessionEnded() {
  const t = useT();
  return (
    <main className="flex min-h-screen flex-col items-center justify-center gap-3 px-4 text-center text-sm text-muted-foreground">
      <p>
        {t(
          "The sign-in changed in another tab.",
          "In einem anderen Tab hat sich die Anmeldung geändert.",
        )}
      </p>
      <button
        type="button"
        onClick={() => window.location.reload()}
        className="h-8 rounded-md border border-border bg-panel px-3 text-xs font-medium text-foreground transition hover:bg-accent"
      >
        {t("Reload", "Neu laden")}
      </button>
    </main>
  );
}

function RootComponent() {
  const { queryClient } = Route.useRouteContext();
  const pathname = useRouterState({ select: (state) => state.location.pathname });
  // `/welcome`, `/forgot-password`, `/reset-password`, and `/confirm-email` all
  // render the same always-dark `PublicAuthLayout` docking station as `/login`
  // -- all of them need the Toaster forced dark regardless of the stored
  // preference, or a light-mode operator gets a light toast on a dark surface
  // there too.
  const publicRoute = SHELL_PUBLIC_ROUTES.has(pathname);
  // Single source of truth for "which UI wrapper does this route get". Computed
  // synchronously from the pathname so `/login` is never wrapped in `AppShell`,
  // regardless of auth state, session staleness or hydration timing.
  const bareRoute = publicRoute || isEditionBareRoute(pathname);
  const gatedContent = bareRoute ? <Outlet /> : <AppShell />;

  // `AppShell` owns the theme toggle and persists it to localStorage("bf-theme")
  // (plus the `dark` class on <html>). The Toaster below lives ABOVE `AppShell`,
  // so it reads that same persisted value instead of the state. Seeding "dark"
  // and only reading storage in an effect keeps the server render and the first
  // client render identical (`RootShell` means this app is SSR'd), matching how
  // `AppShell` itself defaults when there is no window.
  //
  // A one-time read isn't enough: `richColors` makes the Toaster's own
  // `data-sonner-theme` attribute load-bearing for the toast's actual colors
  // (its CSS specificity out-ranks the design-system token classes), and the
  // wrapper below scopes Tailwind's `dark` variant locally -- so an in-session
  // theme toggle in `AppShell` (which only updates ITS OWN state + <html>'s
  // class + localStorage, none of which this component re-renders on) would
  // otherwise leave the toast showing the stale theme until reload. Watching
  // <html>'s class directly keeps this reactive without adding shared state.
  const [storedTheme, setStoredTheme] = useState<"light" | "dark">("dark");
  useEffect(() => {
    const root = window.document.documentElement;
    const sync = () => setStoredTheme(root.classList.contains("dark") ? "dark" : "light");
    sync();
    const observer = new MutationObserver(sync);
    observer.observe(root, { attributes: true, attributeFilter: ["class"] });
    return () => observer.disconnect();
  }, []);
  // The docking station (`/login`, `/welcome`) is always a dark surface by design.
  const toasterTheme = publicRoute ? "dark" : storedTheme;

  // On every route, signed in or not: the installed app caches its build
  // files from the first visit. Push reuses this registration later.
  useEffect(() => registerAppWorker(), []);
  // Everything on this page belongs to whoever was signed in until now. It goes
  // before the reload, which a page may hold up with a question.
  const [ended, setEnded] = useState(false);
  useEffect(
    () =>
      whenAnotherPersonSignsIn(() => {
        try {
          flushSync(() => setEnded(true));
          queryClient.clear();
        } finally {
          window.location.reload();
        }
      }),
    [queryClient],
  );
  // A tapped notification asks the open app to route itself, not reload.
  const appRouter = useRouter();
  useEffect(
    () => listenForWorkerNavigation((href) => void appRouter.navigate({ href })),
    [appRouter],
  );
  useKeyboardInset();

  if (ended) {
    return (
      <LanguageProvider>
        <SessionEnded />
      </LanguageProvider>
    );
  }
  return (
    <QueryClientProvider client={queryClient}>
      {/* Around the live updates and the edition's gate: both speak the reader's language. */}
      <LanguageProvider>
        <EditionCompositionProvider extensions={editionExtensions}>
          {/* An edition's gate runs outside AuthGate, so it decides whether
              anything of the app renders before AuthGate can redirect. Live
              updates and the toaster sit inside it: a gate that has not let
              the app through gets no authenticated socket and no toasts. */}
          <EditionAppGate>
            <LiveUpdatesProvider>
              <AuthGate>
                <ChatSlotProviders>{gatedContent}</ChatSlotProviders>
                <NameInUseDialog />
              </AuthGate>
              {/*
                The ONE <Toaster/> in the app, deliberately a sibling of `gatedContent`
                rather than inside it. `sonner` seeds a freshly mounted <Toaster/> from
                empty state and never replays toasts raised before it mounted, so the
                two per-layout Toasters this replaces (one in `PublicAuthLayout`, one in
                `AppShell`) silently swallowed every toast fired immediately before a
                route change -- notably the login-success and 2FA grace-period toasts in
                `routes/login.tsx`, which fire and then navigate /login -> / in the same
                breath. `RootComponent` is the one wrapper that survives that swap.
                The `dark` wrapper is what gives the toast's design-system tokens
                (bg-background, text-foreground, border-border) their dark values: on
                `/login` the surrounding `dark` class is scoped to `PublicAuthLayout`'s
                own subtree, which no longer contains this Toaster.
              */}
              <div className={toasterTheme === "dark" ? "dark" : undefined}>
                <Toaster
                  theme={toasterTheme}
                  position="bottom-right"
                  // On phones (Sonner's own breakpoint) keep toasts above the tab bar.
                  mobileOffset={{
                    bottom: "calc(3.5rem + env(safe-area-inset-bottom, 0px) + 1rem)",
                  }}
                  richColors
                  closeButton
                />
              </div>
            </LiveUpdatesProvider>
          </EditionAppGate>
        </EditionCompositionProvider>
      </LanguageProvider>
    </QueryClientProvider>
  );
}
