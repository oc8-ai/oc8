import { useCallback } from "react";

import { useT } from "@/lib/i18n";

/** The one sentence for whatever the API left out for this reader
 *  (`contentHidden`): it says neither what it is nor how much, nor which area
 *  it belongs to. As text, for a title; `ContentWithheld` is the paragraph. */
export function useWithheldText(): string {
  const t = useT();
  return t("This content isn't shared with you.", "Dieser Inhalt ist für dich nicht freigegeben.");
}

/** The same of an approval. Who decides it without what is somebody's own
 *  (`ownWithheld`) has to know that something is missing. */
export function useApprovalWithheldText(): (approval: { ownWithheld?: boolean }) => string {
  const t = useT();
  const text = useWithheldText();
  const own = t(
    "Something from a member's own mails or appointments is withheld here. You decide without seeing it.",
    "Etwas aus den eigenen Mails oder Terminen einer Person wird dir hier nicht gezeigt. Du entscheidest, ohne es zu sehen.",
  );
  return useCallback(({ ownWithheld }) => (ownWithheld ? own : text), [own, text]);
}
