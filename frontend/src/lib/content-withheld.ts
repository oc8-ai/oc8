import { useT } from "@/lib/i18n";

/** The one sentence for whatever the API left out for this reader
 *  (`contentHidden`): it says neither what it is nor how much, nor which area
 *  it belongs to. As text, for a title; `ContentWithheld` is the paragraph. */
export function useWithheldText(): string {
  const t = useT();
  return t("This content isn't shared with you.", "Dieser Inhalt ist für dich nicht freigegeben.");
}
