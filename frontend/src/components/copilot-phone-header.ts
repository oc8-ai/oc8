import { createContext, useContext, type MutableRefObject } from "react";

/** The app header on a phone's Copilot page: the shell draws it (menu, the
 *  Copilot's face and name, "New chat"), and the page hands over what only it
 *  can run -- the chat list, the work panel, Pause/Resume -- through `slot`,
 *  so there is one header and not two. Outside the shell, or on any other
 *  page or width, `claimed` is false and the page keeps its own header. */
export interface CopilotPhoneHeader {
  claimed: boolean;
  /** Where the page puts its controls; null until the header has mounted. */
  slot: HTMLElement | null;
  /** The page registers what "New chat" does; the shell's button calls it. */
  newChat: MutableRefObject<(() => void) | null>;
}

export const CopilotPhoneHeaderContext = createContext<CopilotPhoneHeader>({
  claimed: false,
  slot: null,
  newChat: { current: null },
});

export function useCopilotPhoneHeader(): CopilotPhoneHeader {
  return useContext(CopilotPhoneHeaderContext);
}
