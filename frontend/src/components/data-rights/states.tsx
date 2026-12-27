// What the data-rights panels show while they load, when that failed, and
// what a person must read before they go on.
import type { ReactNode } from "react";
import { Loader2 } from "lucide-react";

import { useT } from "@/lib/i18n";

export function LoadingLine({ text }: { text?: string }) {
  const t = useT();
  return (
    <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
      <Loader2 className="size-4 animate-spin" aria-hidden />
      <span>{text ?? t("Loading…", "Wird geladen…")}</span>
    </p>
  );
}

/** `outdated`: what was read before is still on screen. `text`: why, where that helps. */
export function LoadFailed({
  onRetry,
  outdated = false,
  text,
}: {
  onRetry: () => void;
  outdated?: boolean;
  text?: string;
}) {
  const t = useT();
  return (
    <div role={outdated ? "alert" : undefined} className="flex flex-wrap items-center gap-3">
      <p className="text-sm text-destructive">
        {text ??
          (outdated
            ? t(
                "This could not be read again and may be out of date.",
                "Das ließ sich nicht neu laden und ist vielleicht veraltet.",
              )
            : t("This could not be loaded.", "Das konnte nicht geladen werden."))}
      </p>
      <button
        type="button"
        onClick={onRetry}
        className="rounded-md border border-border px-2.5 py-1 text-xs font-medium transition hover:bg-accent"
      >
        {t("Try again", "Erneut versuchen")}
      </button>
    </div>
  );
}

/** Normal text on a tinted box: the warning colour itself is too pale to read
 *  as small text on a light page. */
export function Warning({ role, children }: { role?: "alert"; children: ReactNode }) {
  return (
    <div
      role={role}
      className="space-y-1 rounded-md border border-[color:var(--status-warning)]/40 bg-[color:var(--status-warning)]/10 px-3 py-2 text-xs text-foreground"
    >
      {children}
    </div>
  );
}
