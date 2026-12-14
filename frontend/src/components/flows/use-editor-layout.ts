// Where the editor puts its inspector and palette, by screen width: a panel
// beside the canvas with the palette as a rail (wide), a drawer over the
// canvas from the right (medium), a sheet from the bottom (narrow). Phones
// get the flow view-only (`useIsMobile`), so this never answers for them.

import { useSyncExternalStore } from "react";

export type EditorLayout = "panel" | "drawer" | "sheet";

/** From here the inspector is a panel and the palette a rail. */
export const PANEL_MIN_WIDTH = 1280;
/** From here (below the panel) the inspector is a drawer; below, a sheet. */
export const DRAWER_MIN_WIDTH = 1024;

export function editorLayoutFor(width: number): EditorLayout {
  if (width >= PANEL_MIN_WIDTH) return "panel";
  return width >= DRAWER_MIN_WIDTH ? "drawer" : "sheet";
}

const PANEL_QUERY = `(min-width: ${PANEL_MIN_WIDTH}px)`;
const DRAWER_QUERY = `(min-width: ${DRAWER_MIN_WIDTH}px)`;

function subscribe(onChange: () => void) {
  if (typeof window.matchMedia !== "function") return () => {};
  const queries = [window.matchMedia(PANEL_QUERY), window.matchMedia(DRAWER_QUERY)];
  for (const q of queries) q.addEventListener("change", onChange);
  return () => {
    for (const q of queries) q.removeEventListener("change", onChange);
  };
}

function read(): EditorLayout {
  // No matchMedia (jsdom, very old browsers): the wide layout.
  if (typeof window.matchMedia !== "function") return "panel";
  if (window.matchMedia(PANEL_QUERY).matches) return "panel";
  return window.matchMedia(DRAWER_QUERY).matches ? "drawer" : "sheet";
}

export function useEditorLayout(): EditorLayout {
  return useSyncExternalStore(subscribe, read, () => "panel");
}
