import { useWithheldText } from "@/lib/content-withheld";
import { cn } from "@/lib/utils";

/** Stands wherever the API left content out for this reader (`contentHidden`). */
export function ContentWithheld({ className }: { className?: string }) {
  const text = useWithheldText();
  return (
    <p data-testid="content-withheld" className={cn("text-sm text-muted-foreground", className)}>
      {text}
    </p>
  );
}
