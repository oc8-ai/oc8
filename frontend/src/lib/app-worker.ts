// The one service worker (public/sw.js): registered at app start so the
// installed app's build files are cached without anyone granting notification
// permission first. The push subscribe registers the same URL, which returns
// this same registration.

/** Registers /sw.js. Best-effort: the app works the same without it. */
export function registerAppWorker(): void {
  if (typeof navigator === "undefined" || !("serviceWorker" in navigator)) return;
  void navigator.serviceWorker.register("/sw.js").catch(() => {});
}

/** Deletes the worker's caches -- part of signing out. The worker does it
 * (its `waitUntil` outlives the reload that follows a sign-out); a page the
 * worker does not control yet deletes them itself. */
export function purgeAppCaches(): void {
  if (typeof navigator === "undefined" || !("serviceWorker" in navigator)) return;
  const controller = navigator.serviceWorker.controller;
  if (controller) {
    controller.postMessage({ type: "purge" });
  } else if (typeof caches !== "undefined") {
    void caches
      .keys()
      .then((names) => Promise.all(names.map((name) => caches.delete(name))))
      .catch(() => {});
  }
}

/** Routes the open app when the worker reports a tapped notification
 * (`{ type: "navigate", url }`). Only same-origin paths are accepted: one
 * leading "/", never "//" or a backslash variant. Returns the unsubscribe. */
export function listenForWorkerNavigation(navigate: (url: string) => void): () => void {
  if (typeof navigator === "undefined" || !("serviceWorker" in navigator)) return () => {};
  const container = navigator.serviceWorker;
  const onMessage = (event: MessageEvent) => {
    const data = event.data as { type?: unknown; url?: unknown } | null;
    if (!data || data.type !== "navigate" || typeof data.url !== "string") return;
    const url = data.url;
    if (!url.startsWith("/") || url.startsWith("//") || url.startsWith("/\\")) return;
    try {
      const parsed = new URL(url, window.location.origin);
      if (parsed.origin !== window.location.origin) return;
      navigate(parsed.pathname + parsed.search + parsed.hash);
    } catch {
      // Not a URL: ignore.
    }
  };
  container.addEventListener("message", onMessage);
  return () => container.removeEventListener("message", onMessage);
}
