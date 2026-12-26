import { useEffect, useRef } from "react";

/** Whether the component is still on screen, for the end of a request that
 *  began while it was: `shown.current`. `open` false: a window being closed. */
export function useShown(open = true) {
  const shown = useRef(open);
  useEffect(() => {
    shown.current = open;
    return () => {
      shown.current = false;
    };
  }, [open]);
  return shown;
}
