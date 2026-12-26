// The button to the next page. It stays while that loads and may be gone
// afterwards; the keyboard must not start at the top of the page for that.
import { useEffect, useRef } from "react";

import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** Where the focus goes once the button that had it is gone: to the first row
 *  that came after `leaving`, else to the list. */
export function useFocusAfterMore<List extends HTMLElement>() {
  const list = useRef<List>(null);
  const left = useRef<{ button: HTMLElement; rows: number } | null>(null);
  useEffect(() => {
    const was = left.current;
    if (!was || was.button.isConnected) return;
    left.current = null;
    if (document.activeElement !== document.body) return;
    const to = list.current?.querySelectorAll<HTMLElement>(":scope > li")[was.rows] ?? list.current;
    if (!to) return;
    to.tabIndex = -1;
    to.focus({ preventScroll: true });
  });
  const leaving = (button: HTMLElement) => {
    left.current = { button, rows: list.current?.children.length ?? 0 };
  };
  return { list, leaving };
}

export function LoadMore({
  loading,
  onClick,
  className,
}: {
  loading: boolean;
  onClick: (button: HTMLElement) => void;
  className: string;
}) {
  const t = useT();
  return (
    <button
      type="button"
      // Not `disabled`: that would take the focus away.
      aria-disabled={loading}
      onClick={(event) => !loading && onClick(event.currentTarget)}
      className={cn(className, "aria-disabled:opacity-50")}
    >
      {loading ? t("Loading…", "Wird geladen…") : t("Load more", "Mehr laden")}
    </button>
  );
}
