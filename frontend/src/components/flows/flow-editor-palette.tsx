// The editor's two ways to add a stage: a rail of the kinds beside the
// canvas on a wide screen (click to add, or drag onto the canvas), and the
// floating "+ Add stage" menu on the canvas at every width.

import { Plus } from "lucide-react";
import type { DragEvent } from "react";

import { kindLabel } from "@/components/flows/flow-draft";
import { KIND_ICON, STAGE_KIND_MIME, STAGE_KINDS } from "@/components/flows/flow-graph-model";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { FlowStageKind } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

export function PaletteRail({ onAdd }: { onAdd: (kind: FlowStageKind) => void }) {
  const t = useT();
  return (
    <section
      aria-label={t("Stages to add", "Stufen zum Hinzufügen")}
      className="flex w-20 shrink-0 flex-col gap-1 overflow-y-auto border-r border-border bg-panel p-1.5"
    >
      {STAGE_KINDS.map((kind) => {
        const Icon = KIND_ICON[kind];
        const label = kindLabel(kind, t);
        return (
          <button
            key={kind}
            type="button"
            draggable
            onDragStart={(e: DragEvent<HTMLButtonElement>) => {
              e.dataTransfer.setData(STAGE_KIND_MIME, kind);
              e.dataTransfer.effectAllowed = "copy";
            }}
            onClick={() => onAdd(kind)}
            aria-label={t(`Add stage: ${label}`, `Stufe hinzufügen: ${label}`)}
            title={t(
              "Click to add, or drag onto the canvas",
              "Klicke zum Hinzufügen oder zieh sie auf die Fläche",
            )}
            className="flex cursor-grab flex-col items-center gap-1 rounded-md px-1 py-2 text-center text-[11px] leading-tight text-muted-foreground transition hover:bg-muted/40 hover:text-foreground"
          >
            <Icon className="h-4 w-4 shrink-0 text-primary" aria-hidden />
            {label}
          </button>
        );
      })}
    </section>
  );
}

/** The canvas's top-left corner: "Add stage" with, beside it, whatever else
 *  belongs there (the trigger badge), so the two never overlap. */
export function AddStageMenu({
  onAdd,
  children,
}: {
  onAdd: (kind: FlowStageKind) => void;
  children?: ReactNode;
}) {
  return (
    <div className="absolute left-3 top-3 z-10 flex items-center gap-2">
      <AddStageDropdown onAdd={onAdd} />
      {children}
    </div>
  );
}

function AddStageDropdown({ onAdd }: { onAdd: (kind: FlowStageKind) => void }) {
  const t = useT();
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={t("Add stage", "Stufe hinzufügen")}
          className="inline-flex items-center gap-1 rounded-md border border-border bg-panel px-2.5 py-1.5 text-xs font-medium shadow-sm transition hover:border-primary/50"
        >
          <Plus className="h-3.5 w-3.5 text-primary" aria-hidden />
          {t("Add stage", "Stufe hinzufügen")}
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="w-48">
        {STAGE_KINDS.map((kind) => {
          const Icon = KIND_ICON[kind];
          return (
            <DropdownMenuItem key={kind} onSelect={() => onAdd(kind)} className="gap-2 text-xs">
              <Icon className="h-3.5 w-3.5 text-primary" aria-hidden />
              {kindLabel(kind, t)}
            </DropdownMenuItem>
          );
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
