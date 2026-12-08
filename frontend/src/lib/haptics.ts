// A short vibration for the moments that deserve a tap back: sending, a
// decision, switching tabs. Quiet by default: nothing happens on a device
// without `navigator.vibrate` (iOS Safari, desktops), on the server, or when
// the person asked for reduced motion.

export type HapticKind = "tap" | "success" | "warning";

const PATTERNS: Record<HapticKind, number | number[]> = {
  tap: 10,
  success: [12, 40, 12],
  warning: [20, 60, 20],
};

export function haptic(kind: HapticKind): void {
  if (typeof navigator === "undefined" || typeof navigator.vibrate !== "function") return;
  if (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  ) {
    return;
  }
  try {
    navigator.vibrate(PATTERNS[kind]);
  } catch {
    /* a blocked or unsupported vibration is not worth an error */
  }
}
