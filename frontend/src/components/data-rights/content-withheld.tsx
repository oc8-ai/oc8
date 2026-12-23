import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** Stands wherever the API left content out for this reader (`contentHidden`).
 *  The one sentence for all of them: it says neither what it is nor how much,
 *  nor which area it belongs to. */
export function ContentWithheld({ className }: { className?: string }) {
  const t = useT();
  return (
    <p data-testid="content-withheld" className={cn("text-sm text-muted-foreground", className)}>
      {t("This content isn't shared with you.", "Dieser Inhalt ist für dich nicht freigegeben.")}
    </p>
  );
}
