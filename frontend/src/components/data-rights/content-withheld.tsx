import { useApprovalWithheldText } from "@/lib/content-withheld";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** Stands wherever the API left content out for this reader (`contentHidden`).
 *  `part`: of an approval they decide all the same (`partWithheld`).
 *  `because`: the reason, where the API gives one (`hiddenBecause`). */
export function ContentWithheld({
  className,
  part = false,
  because = null,
}: {
  className?: string;
  part?: boolean;
  because?: "blocked" | null;
}) {
  const t = useT();
  const text = useApprovalWithheldText()({ partWithheld: part });
  return (
    <p data-testid="content-withheld" className={cn("text-sm text-muted-foreground", className)}>
      {because === "blocked"
        ? t(
            "Hidden: this comes from a system your administrators have blocked for personal logins at the moment. It comes back when the block ends.",
            "Ausgeblendet: Das stammt aus einem System, das die Administration gerade für persönliche Zugänge gesperrt hat. Es ist wieder da, wenn die Sperre endet.",
          )
        : text}
    </p>
  );
}
