import { useApprovalWithheldText } from "@/lib/content-withheld";
import { cn } from "@/lib/utils";

/** Stands wherever the API left content out for this reader (`contentHidden`).
 *  `own`: of an approval they decide all the same (`ownWithheld`). */
export function ContentWithheld({ className, own = false }: { className?: string; own?: boolean }) {
  const text = useApprovalWithheldText()({ ownWithheld: own });
  return (
    <p data-testid="content-withheld" className={cn("text-sm text-muted-foreground", className)}>
      {text}
    </p>
  );
}
