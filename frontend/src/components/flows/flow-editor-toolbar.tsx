// The editor's slim top bar: the way back and the flow's name, undo, redo,
// auto-arrange and delete (in a "…" menu where the bar is narrow), the
// flow's own settings, and Publish with the count of what keeps it from
// publishing. The count opens the list of problems; an entry jumps to its
// stage and field. Notices (a kept draft to restore, a collision, a
// refusal) sit under the bar as compact strips.

import {
  AlertTriangle,
  CheckCircle2,
  LayoutGrid,
  MoreHorizontal,
  Redo2,
  Send,
  Settings2,
  Trash2,
  Undo2,
} from "lucide-react";
import { useRef, useState, type ReactNode } from "react";

import { useEditorHeader } from "@/components/flows/editor-header-context";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

const TOOL =
  "inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-xs text-muted-foreground transition hover:bg-muted/40 hover:text-foreground disabled:opacity-40 disabled:hover:bg-transparent";

export interface ToolbarProblem {
  stageKey: string | null;
  fieldKey?: string;
  message: string;
}

export function FlowEditorToolbar({
  undo,
  redo,
  canUndo,
  canRedo,
  autoArrange,
  canArrange,
  remove,
  canRemove,
  onFlowSettings,
  problems,
  onProblem,
  publish,
  publishing,
  version,
  children,
}: {
  undo: () => void;
  redo: () => void;
  canUndo: boolean;
  canRedo: boolean;
  autoArrange: () => void;
  canArrange: boolean;
  remove: () => void;
  canRemove: boolean;
  onFlowSettings: () => void;
  problems: ToolbarProblem[];
  /** An entry of the problems list was picked. */
  onProblem: (problem: ToolbarProblem) => void;
  publish: () => void;
  publishing: boolean;
  version: string;
  /** The notices under the bar. */
  children?: ReactNode;
}) {
  const t = useT();
  const header = useEditorHeader();
  const blocked = problems.length > 0;
  const actions = [
    {
      label: t("Undo", "Rückgängig"),
      icon: Undo2,
      run: undo,
      enabled: canUndo,
    },
    {
      label: t("Redo", "Wiederholen"),
      icon: Redo2,
      run: redo,
      enabled: canRedo,
    },
    {
      label: t("Auto-arrange", "Anordnen"),
      icon: LayoutGrid,
      run: autoArrange,
      enabled: canArrange,
    },
    {
      label: t("Delete", "Löschen"),
      icon: Trash2,
      run: remove,
      enabled: canRemove,
      danger: true,
    },
  ];

  return (
    <div className="flex min-w-0 shrink-0 flex-col gap-1.5">
      <div className="flex min-w-0 items-center gap-2">
        {header && (
          <div className="flex min-w-0 items-center gap-2">
            {header.back}
            <h3 className="min-w-0 truncate font-serif text-lg">{header.title}</h3>
          </div>
        )}
        <div
          role="toolbar"
          aria-label={t("Edit the flow", "Flow bearbeiten")}
          className="ml-auto flex shrink-0 items-center gap-1.5"
        >
          <div className="hidden items-center gap-1.5 lg:flex">
            {actions.map(({ label, icon: Icon, run, enabled, danger }) => (
              <button
                key={label}
                type="button"
                className={cn(TOOL, danger && "hover:border-destructive/50 hover:text-destructive")}
                onClick={run}
                disabled={!enabled}
              >
                <Icon className="h-3.5 w-3.5" aria-hidden /> {label}
              </button>
            ))}
          </div>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button
                type="button"
                aria-label={t("More actions", "Weitere Aktionen")}
                className={cn(TOOL, "lg:hidden")}
              >
                <MoreHorizontal className="h-3.5 w-3.5" aria-hidden />
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="w-44">
              {actions.map(({ label, icon: Icon, run, enabled }) => (
                <DropdownMenuItem
                  key={label}
                  disabled={!enabled}
                  onSelect={run}
                  className="gap-2 text-xs"
                >
                  <Icon className="h-3.5 w-3.5" aria-hidden /> {label}
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
          <button
            type="button"
            className={TOOL}
            onClick={onFlowSettings}
            aria-label={t("Flow settings", "Flow-Einstellungen")}
          >
            <Settings2 className="h-3.5 w-3.5" aria-hidden />
            <span className="hidden xl:inline">{t("Flow", "Flow")}</span>
          </button>
          <div className="flex items-stretch">
            <ProblemsPopover problems={problems} onProblem={onProblem} />
            <button
              type="button"
              onClick={publish}
              disabled={blocked || publishing}
              aria-describedby="flow-problems"
              className="inline-flex items-center gap-1 rounded-r-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground disabled:opacity-50"
            >
              <Send className="h-3.5 w-3.5" aria-hidden />
              {publishing
                ? t("Publishing…", "Wird veröffentlicht…")
                : blocked
                  ? t("Publish", "Veröffentlichen")
                  : t(`Publish ${version}`, `${version} veröffentlichen`)}
            </button>
          </div>
        </div>
      </div>
      {children}
    </div>
  );
}

function ProblemsPopover({
  problems,
  onProblem,
}: {
  problems: ToolbarProblem[];
  onProblem: (problem: ToolbarProblem) => void;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  // An entry was picked: the focus goes to its field, not back to the count.
  const jumped = useRef(false);
  const count = problems.length;
  const label =
    count > 0
      ? t(`${count} to fix before publishing`, `${count} vor dem Veröffentlichen zu beheben`)
      : t("Nothing to fix", "Nichts zu beheben");
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          id="flow-problems"
          aria-label={label}
          title={label}
          className={cn(
            "inline-flex items-center gap-1 rounded-l-md border border-r-0 border-border px-2 py-1 text-xs transition hover:bg-muted/40",
            count > 0 ? "text-[color:var(--status-error)]" : "text-muted-foreground",
          )}
        >
          {count > 0 ? (
            <>
              <AlertTriangle className="h-3.5 w-3.5" aria-hidden />
              <span className="font-medium tabular-nums">{count}</span>
            </>
          ) : (
            <CheckCircle2 className="h-3.5 w-3.5" aria-hidden />
          )}
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        data-testid="flow-problems"
        aria-label={t("Problems", "Probleme")}
        className="w-80 max-w-[calc(100vw-2rem)] p-2 text-xs"
        onCloseAutoFocus={(event) => {
          if (!jumped.current) return;
          jumped.current = false;
          event.preventDefault();
        }}
      >
        <p className="mb-1 px-1 font-medium">{label}</p>
        {count > 0 && (
          <ul className="max-h-72 space-y-0.5 overflow-y-auto">
            {problems.map((p, i) => (
              <li key={i}>
                <button
                  type="button"
                  onClick={() => {
                    jumped.current = true;
                    setOpen(false);
                    onProblem(p);
                  }}
                  className="w-full rounded px-1 py-0.5 text-left text-[color:var(--status-error)] hover:bg-muted/40"
                >
                  {p.message}
                </button>
              </li>
            ))}
          </ul>
        )}
      </PopoverContent>
    </Popover>
  );
}
