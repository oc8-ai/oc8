// The topbar's "My work": the approvals and questions waiting for the
// person, in a panel on the right, so they can work through them without
// leaving the page they are on. The sidebar's "My work" still opens the
// full page (`/workspace`), which the panel links to.
import { Link } from "@tanstack/react-router";
import { ShieldCheck } from "lucide-react";
import { Button } from "@/components/ui/button";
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
  selectedId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** An approval or question to open right away (a batch row's "Answer")
   *  rather than the list. */
  selectedId?: string;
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
          <Button asChild variant="outline" className="mt-2 min-h-11 self-start">
            <Link to="/workspace" onClick={() => onOpenChange(false)}>
              <ShieldCheck className="h-4 w-4" />
              {t("Open the full page", "Ganze Seite öffnen")}
            </Link>
          </Button>
        </SheetHeader>
        <div className="min-h-0 flex-1">
          {open && (
            <ApprovalsWidgetBody
              key={selectedId ?? ""}
              config={NO_CONFIG}
              onConfigChange={ignore}
              initialSelectedId={selectedId}
              inline
            />
          )}
        </div>
      </SheetContent>
    </Sheet>
  );
}
