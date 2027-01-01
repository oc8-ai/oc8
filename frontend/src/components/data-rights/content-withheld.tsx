import { useApprovalWithheldText } from "@/lib/content-withheld";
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
  const text = useApprovalWithheldText()({ partWithheld: part, hiddenBecause: because });
  return (
    <p data-testid="content-withheld" className={cn("text-sm text-muted-foreground", className)}>
      {text}
    </p>
  );
}
