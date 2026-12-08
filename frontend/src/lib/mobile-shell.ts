import { useKeyboardOpen } from "@/hooks/use-keyboard-open";
import { useIsMobile } from "@/hooks/use-mobile";

/** The tabs of the phone tab bar. */
export type MobileTab = "copilot" | "approvals" | "runs";

/** The tab a path belongs to; `null` on every other page, where none is lit. */
export function activeMobileTab(pathname: string): MobileTab | null {
  if (pathname.startsWith("/copilot")) return "copilot";
  if (pathname.startsWith("/approvals")) return "approvals";
  if (pathname.startsWith("/activity")) return "runs";
  return null;
}

/** Inside another page's frame (the Odoo embed), which brings its own chrome. */
export function isFramed(): boolean {
  return typeof window !== "undefined" && window.self !== window.top;
}

/** Whether the tab bar shows: on phones, unless oc8 runs inside a frame. The
 *  shell asks the same question to make room for it and drop the floating
 *  Copilot, which the Copilot tab replaces. */
export function useShowsMobileTabBar(): boolean {
  const isMobile = useIsMobile();
  return isMobile && !isFramed();
}

/** Whether the bar is on screen right now: it shows (`useShowsMobileTabBar`)
 *  and the on-screen keyboard is closed. While the keyboard is open the bar
 *  steps aside, and the shell releases its padding and inset with it, so the
 *  composer sits right on the keyboard. */
export function useMobileTabBarVisible(): boolean {
  const shows = useShowsMobileTabBar();
  const keyboardOpen = useKeyboardOpen();
  return shows && !keyboardOpen;
}

/** The bar's height (3.5rem) above the bottom safe area; the shell pads the
 *  page column by this much so no page ends under the bar. */
export const MOBILE_TAB_BAR_PADDING = "pb-[calc(3.5rem+env(safe-area-inset-bottom,0px))]";

/** Inside the padded page column, what a bottom-pinned control (the chat
 *  composer) must still keep clear of: the column already ends above the bar
 *  and the safe area, so only the part of an iOS keyboard (--keyboard-inset)
 *  that reaches higher than that. Overrides `--bottom-inset` (styles.css)
 *  for the column, so neither the bar nor the safe area is counted twice. */
export const MOBILE_TAB_BAR_BOTTOM_INSET =
  "[--bottom-inset:max(0px,calc(var(--keyboard-inset,0px)-3.5rem-env(safe-area-inset-bottom,0px)))]";

/** On a phone with the on-screen keyboard open (the tab bar has stepped
 *  aside): the keyboard covers the home indicator, so the safe area no longer
 *  counts, only the part of the page an iOS keyboard covers (--keyboard-inset;
 *  0 where the viewport shrinks or scrolls to the keyboard instead). The
 *  composer drops its own padding (--composer-pad, conversation.tsx): the
 *  0.5rem its card keeps below it is the breathing room above the keyboard. */
export const MOBILE_KEYBOARD_BOTTOM_INSET =
  "[--bottom-inset:var(--keyboard-inset,0px)] [--composer-pad:0px]";

/** Whether a member who cannot use the Copilot is sent to the home page: the
 *  installed app starts here, so they must not land on a blank page. Only once
 *  the rights have loaded, never on the first paint. */
export function leavesCopilotForHome(rightsLoaded: boolean, mayUseCopilot: boolean): boolean {
  return rightsLoaded && !mayUseCopilot;
}
