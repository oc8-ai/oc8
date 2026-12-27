/** Whether a link may go there: only http(s). Anything else (javascript:, data:, a bare
 *  word) stays text. `base`: also an address within it, such as a page of the app. */
export function isWebAddress(address: unknown, base?: string): address is string {
  if (typeof address !== "string") return false;
  try {
    const { protocol } = new URL(address, base);
    return protocol === "http:" || protocol === "https:";
  } catch {
    return false;
  }
}
