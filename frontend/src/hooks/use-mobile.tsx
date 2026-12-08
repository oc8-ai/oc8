import * as React from "react";

const MOBILE_BREAKPOINT = 768;
const NARROW_BREAKPOINT = 640;

/** Whether `query` matches. Read during render, so on a phone the very first
 *  client render is already the phone layout. The server (SSR, no `window`)
 *  renders as if it did not match, and hydration then corrects that without a
 *  mismatch. `fallback` answers where there is no matchMedia (jsdom, very old
 *  browsers). */
function useMediaQuery(query: string, fallback: () => boolean): boolean {
  const subscribe = React.useCallback(
    (onChange: () => void) => {
      if (typeof window.matchMedia !== "function") return () => {};
      const mql = window.matchMedia(query);
      mql.addEventListener("change", onChange);
      return () => mql.removeEventListener("change", onChange);
    },
    [query],
  );
  const read = () =>
    typeof window.matchMedia === "function" ? window.matchMedia(query).matches : fallback();
  return React.useSyncExternalStore(subscribe, read, () => false);
}

export function useIsMobile() {
  // No matchMedia: measure once.
  return useMediaQuery(
    `(max-width: ${MOBILE_BREAKPOINT - 1}px)`,
    () => window.innerWidth < MOBILE_BREAKPOINT,
  );
}

/** Below 640 px (the `sm` breakpoint): where side columns become sheets. */
export function useIsNarrow() {
  return useMediaQuery(`(max-width: ${NARROW_BREAKPOINT - 1}px)`, () => false);
}
