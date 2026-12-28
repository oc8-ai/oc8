import { useRef } from "react";

/** For a dialog without a trigger of its own: once it is closed, the keyboard goes on at
 *  what opened it and not at the top of the page. */
export function useReturnFocus() {
  const from = useRef<HTMLElement | null>(null);
  return {
    openedBy: (button: HTMLElement) => {
      from.current = button;
    },
    onCloseAutoFocus: (event: Event) => {
      event.preventDefault();
      // What has taken the focus meanwhile keeps it.
      if (document.activeElement === document.body) from.current?.focus();
    },
  };
}
