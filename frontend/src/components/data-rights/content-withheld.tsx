import { useApprovalWithheldText } from "@/lib/content-withheld";
import { cn } from "@/lib/utils";

/** Stands wherever the API left content out for this reader (`contentHidden`).
 *  `part`: of an approval they decide all the same (`partWithheld`). */
export function ContentWithheld({
  className,
  part = false,
}: {
  className?: string;
  part?: boolean;
}) {
  const text = useApprovalWithheldText()({ partWithheld: part });
  return (
    <p data-testid="content-withheld" className={cn("text-sm text-muted-foreground", className)}>
      {text}
    </p>
  );
}
