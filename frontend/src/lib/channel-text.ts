import type { useT } from "@/lib/i18n";

/** Of a messenger that is not cleared for content (`carriesContent`). */
export function hintOnlyText(t: ReturnType<typeof useT>): string {
  return t(
    "Only a hint is sent there that something waits; the content stays in oc8.",
    "Dorthin geht nur der Hinweis, dass etwas wartet; der Inhalt bleibt in oc8.",
  );
}
