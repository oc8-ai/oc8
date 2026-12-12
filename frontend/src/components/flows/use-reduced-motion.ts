// Whether the person asked the system for less motion. The canvas then moves
// its view at once instead of gliding there.

import { useSyncExternalStore } from "react";

const QUERY = "(prefers-reduced-motion: reduce)";

function subscribe(onChange: () => void): () => void {
  if (typeof window.matchMedia !== "function") return () => {};
  const media = window.matchMedia(QUERY);
  media.addEventListener("change", onChange);
  return () => media.removeEventListener("change", onChange);
}

const snapshot = () => typeof window.matchMedia === "function" && window.matchMedia(QUERY).matches;

/** False on the server, where nothing moves. */
export function usePrefersReducedMotion(): boolean {
  return useSyncExternalStore(subscribe, snapshot, () => false);
}

/** How long the view takes to glide to a stage: not at all when asked. */
export const fitDuration = (reduced: boolean): number => (reduced ? 0 : 200);
