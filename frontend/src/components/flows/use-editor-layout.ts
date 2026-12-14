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

/** One media query per breakpoint, widest first. */
const QUERIES = [PANEL_MIN_WIDTH, DRAWER_MIN_WIDTH].map(
  (min) => [min, `(min-width: ${min}px)`] as const,
);

function subscribe(onChange: () => void) {
  if (typeof window.matchMedia !== "function") return () => {};
  const queries = QUERIES.map(([, query]) => window.matchMedia(query));
  for (const q of queries) q.addEventListener("change", onChange);
  return () => {
    for (const q of queries) q.removeEventListener("change", onChange);
  };
}

function read(): EditorLayout {
  // No matchMedia (jsdom, very old browsers): the wide layout.
  if (typeof window.matchMedia !== "function") return "panel";
  // The widest breakpoint the screen reaches decides, as `editorLayoutFor` says.
  const reached = QUERIES.find(([, query]) => window.matchMedia(query).matches);
  return editorLayoutFor(reached?.[0] ?? 0);
}

export function useEditorLayout(): EditorLayout {
  return useSyncExternalStore(subscribe, read, () => "panel");
}

/** The drawer's width: 26rem, at most 90% of the screen. */
export const DRAWER_WIDTH_REM = 26;
export const DRAWER_MAX_VW = 90;
/** The sheet's height, in % of the screen's: the canvas keeps the top half. */
export const SHEET_HEIGHT_DVH = 50;

/** How much of the canvas pane (its right and bottom edges, in screen px)
 *  the open drawer or sheet covers, from the right and from the bottom: a
 *  stage brought into view goes in the rest. */
export function coveredInset(
  layout: EditorLayout,
  pane: { right: number; bottom: number },
  view: { width: number; height: number },
  remPx: number,
): { right: number; bottom: number } {
  if (layout === "drawer") {
    const width = Math.min(DRAWER_WIDTH_REM * remPx, (view.width * DRAWER_MAX_VW) / 100);
    return { right: Math.max(0, pane.right - (view.width - width)), bottom: 0 };
  }
  if (layout === "sheet") {
    const height = (view.height * SHEET_HEIGHT_DVH) / 100;
    return { right: 0, bottom: Math.max(0, pane.bottom - (view.height - height)) };
  }
  return { right: 0, bottom: 0 };
}
