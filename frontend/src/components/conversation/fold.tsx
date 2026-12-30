import type { Translate } from "@/lib/tool-labels";

/** A text of the proposal, folded; the line above says that there is one, and how much of it:
 *  whoever sends the proposal sends this too. */
export function Fold({ label, text, t }: { label: string; text: string; t: Translate }) {
  const length = Array.from(text).length;
  return (
    <details className="text-sm">
      <summary className="min-h-9 cursor-pointer text-muted-foreground">
        {label}{" "}
        <span className="text-xs">
          {t("({count} characters of text)", "({count} Zeichen Text)").replace("{count}", () =>
            String(length),
          )}
        </span>
      </summary>
      <p className="mt-1 whitespace-pre-wrap break-words">{text}</p>
    </details>
  );
}
