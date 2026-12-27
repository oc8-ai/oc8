import { useCallback } from "react";

import { useT } from "@/lib/i18n";

/** The one sentence for whatever the API left out for this reader
 *  (`contentHidden`): it says neither what it is nor how much, nor which area
 *  it belongs to. As text, for a title; `ContentWithheld` is the paragraph. */
export function useWithheldText(): string {
  const t = useT();
  return t("This content isn't shared with you.", "Dieser Inhalt ist für dich nicht freigegeben.");
}

/** The same of an approval. Who decides it without a part of it (`partWithheld`)
 *  has to know that something is missing. */
export function useApprovalWithheldText(): (approval: { partWithheld?: boolean }) => string {
  const t = useT();
  const text = useWithheldText();
  const part = t(
    "Part of this is meant for another person alone and is not shown here.",
    "Ein Teil davon ist nur für eine andere Person bestimmt und wird hier nicht gezeigt.",
  );
  return useCallback(({ partWithheld }) => (partWithheld ? part : text), [part, text]);
}
