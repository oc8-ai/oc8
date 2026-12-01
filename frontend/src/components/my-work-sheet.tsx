// The topbar's "My work": the approvals and questions waiting for the
// person, in a panel on the right, so they can work through them without
// leaving the page they are on. The sidebar's "My work" still opens the
// full page (`/workspace`), which the panel links to.
import { Link } from "@tanstack/react-router";
import { ExternalLink } from "lucide-react";
import { ApprovalsWidgetBody } from "@/components/dashboard/widgets/approvals-widget";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { useT } from "@/lib/i18n";

const NO_CONFIG: Record<string, unknown> = {};
const ignore = () => {};

export function MyWorkSheet({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const t = useT();
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="flex w-full flex-col gap-3 sm:max-w-xl">
        <SheetHeader>
          <SheetTitle>{t("My work", "Meine Arbeit")}</SheetTitle>
          <SheetDescription>
            {t(
              "Approvals and questions waiting for you.",
              "Freigaben und Rückfragen, die auf dich warten.",
            )}
          </SheetDescription>
          <Link
            to="/workspace"
            onClick={() => onOpenChange(false)}
            className="inline-flex min-h-11 items-center gap-1 self-start text-sm text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {t("Open the full page", "Ganze Seite öffnen")}
            <ExternalLink className="h-3.5 w-3.5" />
          </Link>
        </SheetHeader>
        <div className="min-h-0 flex-1">
          {open && <ApprovalsWidgetBody config={NO_CONFIG} onConfigChange={ignore} inline />}
        </div>
      </SheetContent>
    </Sheet>
  );
}
