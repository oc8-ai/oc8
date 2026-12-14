// The inspector panel's width, kept in this browser in rem so that it means
// the same at another font size.

/** Where the panel's width is kept, in rem. */
export const INSPECTOR_WIDTH_KEY = "oc8.flowInspectorWidth";
export const INSPECTOR_MIN_REM = 22;
export const INSPECTOR_MAX_REM = 40;
export const INSPECTOR_DEFAULT_REM = 26;

const clampRem = (rem: number) => Math.min(INSPECTOR_MAX_REM, Math.max(INSPECTOR_MIN_REM, rem));

/** The panel's kept width in rem, within its bounds; the default when none
 *  (or nothing readable) is kept. */
export function readInspectorWidth(): number {
  try {
    const raw = window.localStorage.getItem(INSPECTOR_WIDTH_KEY);
    // Number("") is 0: an empty value is unset, not the narrowest width.
    const rem = raw === null || raw.trim() === "" ? NaN : Number(raw);
    return Number.isFinite(rem) ? clampRem(rem) : INSPECTOR_DEFAULT_REM;
  } catch {
    return INSPECTOR_DEFAULT_REM;
  }
}

/** Keep the panel's width, given in pixels; a panel never laid out (0 px,
 *  as before the first layout) keeps nothing. */
export function saveInspectorWidth(px: number): void {
  if (!(px > 0)) return;
  const rootPx = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
  const rem = Math.round(clampRem(px / rootPx) * 10) / 10;
  try {
    window.localStorage.setItem(INSPECTOR_WIDTH_KEY, String(rem));
  } catch {
    // Storage full or blocked: the width is simply not remembered.
  }
}
