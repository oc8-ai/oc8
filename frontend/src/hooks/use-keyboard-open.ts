import { useEffect, useState } from "react";

/** iOS keeps the layout viewport and shrinks only the visual one: the covered
 *  height is the keyboard. Anything under this is browser chrome, not a keyboard. */
const IOS_INSET_MIN = 80;
/** Android (`interactive-widget=resizes-content`) shrinks the layout viewport
 *  itself: a keyboard is a viewport under this share of the largest seen. */
const ANDROID_SHRINK = 0.75;
/** The keyboard animates over a few frames; the answer settles this long. */
const SETTLE_MS = 100;

// The largest viewport height seen for the current width (a turned phone
// starts over), shared by every user of the hook.
let largest = { width: 0, height: 0 };

function typing(): boolean {
  const el = document.activeElement;
  if (!(el instanceof HTMLElement)) return false;
  if (el.isContentEditable) return true;
  if (el instanceof HTMLTextAreaElement) return !el.readOnly && !el.disabled;
  if (el instanceof HTMLInputElement) {
    return !["button", "checkbox", "radio", "submit", "reset", "file", "range", "color"].includes(
      el.type,
    );
  }
  return false;
}

function measure(): boolean {
  const vv = window.visualViewport;
  if (!vv) return false;
  if (vv.scale > 1.01) return false; // pinch-zoomed: a small viewport, no keyboard
  if (largest.width !== vv.width || vv.height > largest.height) {
    largest = { width: vv.width, height: Math.max(vv.height, window.innerHeight) };
  }
  const covered = window.innerHeight - vv.height - vv.offsetTop;
  if (covered > IOS_INSET_MIN) return true;
  return typing() && vv.height < largest.height * ANDROID_SHRINK;
}

/**
 * Whether the on-screen keyboard is open: on iOS the visual viewport is much
 * shorter than the layout one; on Android the layout viewport shrinks, which
 * only counts while a text field has focus (a turned phone or split screen
 * shrinks it too). False on the server and without the visual viewport API.
 * Changes settle for a moment, so the keyboard sliding in does not flicker.
 */
export function useKeyboardOpen(): boolean {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const vv = window.visualViewport;
    if (!vv) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const update = () => {
      clearTimeout(timer);
      timer = setTimeout(() => setOpen(measure()), SETTLE_MS);
    };
    // Learn the full height before any keyboard opens.
    measure();
    vv.addEventListener("resize", update);
    vv.addEventListener("scroll", update);
    document.addEventListener("focusin", update);
    document.addEventListener("focusout", update);
    return () => {
      clearTimeout(timer);
      vv.removeEventListener("resize", update);
      vv.removeEventListener("scroll", update);
      document.removeEventListener("focusin", update);
      document.removeEventListener("focusout", update);
    };
  }, []);
  return open;
}
