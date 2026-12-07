import * as React from "react";

const MOBILE_BREAKPOINT = 768;

export function useIsMobile() {
  const query = `(max-width: ${MOBILE_BREAKPOINT - 1}px)`;
  // Read the width in the initializer: on a phone the very first render is already
  // the phone layout. No matchMedia (jsdom, very old browsers): measure once.
  const [isMobile, setIsMobile] = React.useState(() =>
    typeof window.matchMedia === "function"
      ? window.matchMedia(query).matches
      : window.innerWidth < MOBILE_BREAKPOINT,
  );

  React.useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const mql = window.matchMedia(query);
    const onChange = () => setIsMobile(mql.matches);
    mql.addEventListener("change", onChange);
    onChange();
    return () => mql.removeEventListener("change", onChange);
  }, [query]);

  return isMobile;
}

const NARROW_BREAKPOINT = 640;

/** Below 640 px (the `sm` breakpoint): where side columns become sheets. */
export function useIsNarrow() {
  const query = `(max-width: ${NARROW_BREAKPOINT - 1}px)`;
  const [narrow, setNarrow] = React.useState(
    () => typeof window.matchMedia === "function" && window.matchMedia(query).matches,
  );

  React.useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const mql = window.matchMedia(query);
    const onChange = () => setNarrow(mql.matches);
    mql.addEventListener("change", onChange);
    onChange();
    return () => mql.removeEventListener("change", onChange);
  }, [query]);

  return narrow;
}
