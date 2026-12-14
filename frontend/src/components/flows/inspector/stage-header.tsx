// The selected stage's header in the inspector: its title, edited in place,
// and a menu to change its kind (which is otherwise fixed once placed).

import { MoreHorizontal } from "lucide-react";

import { kindLabel, MAX_TITLE_LENGTH, type StageDraft } from "@/components/flows/flow-draft";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { FlowStageKind } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

const KINDS: FlowStageKind[] = ["handoff", "agent", "for_each", "approval"];

/** The title as a heading one can type into; empty shows the id. */
export function StageTitleInput({
  stage,
  onChange,
}: {
  stage: StageDraft;
  onChange: (title: string) => void;
}) {
  const t = useT();
  return (
    <div data-field-key="title" className="min-w-0 flex-1">
      <input
        aria-label={t("Stage title", "Titel der Stufe")}
        value={stage.title}
        maxLength={MAX_TITLE_LENGTH}
        placeholder={stage.id}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") e.currentTarget.blur();
        }}
        className="w-full min-w-0 truncate rounded-sm border border-transparent bg-transparent px-1 py-0.5 text-sm font-medium outline-none placeholder:font-mono placeholder:text-muted-foreground hover:border-border focus:border-input focus:bg-background"
      />
    </div>
  );
}

/** "…": change the stage's kind. Every kind's fields are kept, so changing
 *  back loses nothing. */
export function StageActions({
  kind,
  onKind,
}: {
  kind: FlowStageKind;
  onKind: (kind: FlowStageKind) => void;
}) {
  const t = useT();
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={t("Stage actions", "Aktionen der Stufe")}
        className="shrink-0 rounded-md p-1 text-muted-foreground transition hover:bg-muted/40 hover:text-foreground"
      >
        <MoreHorizontal className="h-4 w-4" aria-hidden />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuLabel>{t("Change kind", "Art ändern")}</DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={kind}
          onValueChange={(next) => onKind(next as FlowStageKind)}
        >
          {KINDS.map((k) => (
            <DropdownMenuRadioItem key={k} value={k}>
              {kindLabel(k, t)}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
