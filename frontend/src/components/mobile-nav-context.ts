import { createContext, useContext } from "react";

/** Opens the phone navigation drawer. The app shell provides it; anything
 *  inside the shell (the header's menu button, the tab bar's "Menu" tab)
 *  opens the same drawer through it. Outside the shell it does nothing. */
export interface MobileNav {
  openNav: () => void;
  /** Whether the drawer is open, for the controls that open it. */
  navOpen: boolean;
}

export const MobileNavContext = createContext<MobileNav>({ openNav: () => {}, navOpen: false });

export function useMobileNav(): MobileNav {
  return useContext(MobileNavContext);
}
