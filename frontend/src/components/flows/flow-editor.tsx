// The flow editor: a palette of stage kinds, the canvas, a toolbar (undo,
// redo, auto-arrange, delete), the problems that keep the flow from
// publishing, and the panel the inspector fills. React Flow is client-only,
// so the editable canvas loads lazily behind `ClientOnly`, like the viewer.
// On a phone the flow is shown read-only.

import { ClientOnly } from "@tanstack/react-router";
import { AlertTriangle, LayoutGrid, Redo2, Trash2, Undo2 } from "lucide-react";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent,
} from "react";
import { toast } from "sonner";

import { kindLabel } from "@/components/flows/flow-draft";
import type { Layout } from "@/components/flows/flow-graph";
import {
  KIND_ICON,
  STAGE_KIND_MIME,
  STAGE_KINDS,
  type GraphNames,
} from "@/components/flows/flow-graph-model";
import { FlowGraphView } from "@/components/flows/flow-graph-view";
import { useFlowEditor, type EditorDraft } from "@/components/flows/use-flow-editor";
import { useIsMobile } from "@/hooks/use-mobile";
import { useSaveFlowLayout } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

const FlowEditorCanvas = lazy(() => import("@/components/flows/flow-editor-canvas"));

/** How long a moved stage waits before its position is saved. */
export const LAYOUT_SAVE_DELAY_MS = 800;

const TOOL =
  "inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-xs text-muted-foreground transition hover:bg-muted/40 hover:text-foreground disabled:opacity-40 disabled:hover:bg-transparent";

/** The saved positions of the published stages, as the draft has them now:
 *  a published stage the draft no longer has keeps its saved position. */
function publishedPositions(ids: string[], saved: Layout | null, draft: EditorDraft): Layout {
  const inDraft = new Set(draft.stages.map((s) => s.id));
  const out: Layout = {};
  for (const id of ids) {
    const p = (inDraft.has(id) ? draft.layout[id] : undefined) ?? saved?.[id];
    if (p) out[id] = p;
  }
  return out;
}

/** Save the published stages' positions a moment after they last moved, and
 *  on leaving the editor; never as the editor opens. */
function useLayoutAutosave(
  flowId: string | null,
  publishedIds: string[],
  saved: Layout | null,
  draft: EditorDraft,
) {
  const t = useT();
  const { mutateAsync } = useSaveFlowLayout();
  const json = useMemo(
    () => JSON.stringify(publishedPositions(publishedIds, saved, draft)),
    [publishedIds, saved, draft],
  );
  const sent = useRef(json);
  const pending = useRef<(() => void) | null>(null);

  useEffect(() => {
    if (!flowId || json === sent.current) {
      pending.current = null;
      return;
    }
    const flush = () => {
      pending.current = null;
      sent.current = json;
      // The promise, not mutate's callbacks: those are dropped once the
      // editor is gone, and the save on leaving would fail silently.
      mutateAsync({ flowId, layout: JSON.parse(json) as Layout }).catch((error: unknown) =>
        toast.error(
          t(
            "Could not save where the stages are",
            "Die Positionen der Stufen konnten nicht gespeichert werden",
          ),
          { description: error instanceof Error ? error.message : String(error) },
        ),
      );
    };
    pending.current = flush;
    const timer = setTimeout(flush, LAYOUT_SAVE_DELAY_MS);
    return () => clearTimeout(timer);
  }, [flowId, json, mutateAsync, t]);

  useEffect(() => () => pending.current?.(), []);
}

/** Whether a key press is the editor's: not already handled, not typed into
 *  a field, not inside a dialog, and on the editor itself (or on nothing in
 *  particular: the page body, where a click on the canvas leaves focus). */
function isEditorKey(event: KeyboardEvent, root: HTMLElement | null): boolean {
  if (event.defaultPrevented || !root) return false;
  const el = event.target;
  if (!(el instanceof HTMLElement)) return false;
  if (el !== document.body && !root.contains(el)) return false;
  if (el.closest("[role=dialog], [role=alertdialog]")) return false;
  return !(el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName));
}

export function FlowEditor({
  initial,
  flowId = null,
  publishedIds = [],
  savedLayout = null,
  names,
}: {
  initial: EditorDraft;
  /** The flow being edited; null for a new one. Its published stages'
   *  positions are saved as they move. */
  flowId?: string | null;
  /** The stage ids of the flow's current version. */
  publishedIds?: string[];
  /** The flow's saved layout, as loaded. */
  savedLayout?: Layout | null;
  names?: GraphNames;
}) {
  const t = useT();
  const mobile = useIsMobile();
  const editor = useFlowEditor(initial);
  const { draft, selection, selectedStage, select, undo, redo, removeSelection } = editor;
  const [focus, setFocus] = useState<{ key: string } | null>(null);
  const root = useRef<HTMLDivElement>(null);
  useLayoutAutosave(flowId, publishedIds, savedLayout, draft);

  useEffect(() => {
    if (mobile) return;
    function onKeyDown(event: KeyboardEvent) {
      if (!isEditorKey(event, root.current)) return;
      const mod = event.metaKey || event.ctrlKey;
      const key = event.key.toLowerCase();
      if (mod && key === "z") {
        event.preventDefault();
        if (event.shiftKey) redo();
        else undo();
      } else if (mod && key === "y") {
        event.preventDefault();
        redo();
      } else if (!mod && (event.key === "Delete" || event.key === "Backspace") && selection) {
        event.preventDefault();
        removeSelection();
      }
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [mobile, undo, redo, removeSelection, selection]);

  const focusStage = useCallback(
    (key: string) => {
      select({ stage: key });
      setFocus({ key });
    },
    [select],
  );

  if (mobile) {
    return (
      <div className="space-y-3">
        <p className="rounded-md border border-border bg-panel px-3 py-2 text-sm text-muted-foreground">
          {t(
            "Edit on a larger screen: on a phone the flow is shown read-only.",
            "Bearbeite den Flow auf einem größeren Bildschirm: Auf dem Smartphone wird er nur angezeigt.",
          )}
        </p>
        <div className="overflow-hidden rounded-md border border-border bg-background/40">
          <FlowGraphView
            draft={draft}
            layout={draft.layout}
            names={names}
            problems={editor.stageProblems}
          />
        </div>
      </div>
    );
  }

  const loading = (
    <div className="grid h-full place-items-center text-xs text-muted-foreground">
      {t("Loading the editor…", "Editor wird geladen…")}
    </div>
  );

  return (
    <div ref={root} className="grid gap-3 lg:grid-cols-[11rem_minmax(0,1fr)_18rem]">
      <Palette onAdd={(kind) => editor.addStage(kind)} />

      <div className="min-w-0 space-y-2">
        <div
          role="toolbar"
          aria-label={t("Edit the flow", "Flow bearbeiten")}
          className="flex flex-wrap items-center gap-1.5"
        >
          <button type="button" className={TOOL} onClick={undo} disabled={!editor.canUndo}>
            <Undo2 className="h-3.5 w-3.5" aria-hidden /> {t("Undo", "Rückgängig")}
          </button>
          <button type="button" className={TOOL} onClick={redo} disabled={!editor.canRedo}>
            <Redo2 className="h-3.5 w-3.5" aria-hidden /> {t("Redo", "Wiederholen")}
          </button>
          <button
            type="button"
            className={TOOL}
            onClick={editor.autoArrange}
            disabled={draft.stages.length === 0}
          >
            <LayoutGrid className="h-3.5 w-3.5" aria-hidden /> {t("Auto-arrange", "Anordnen")}
          </button>
          <button
            type="button"
            className={cn(TOOL, "hover:border-destructive/50 hover:text-destructive")}
            onClick={removeSelection}
            disabled={!selection}
          >
            <Trash2 className="h-3.5 w-3.5" aria-hidden /> {t("Delete", "Löschen")}
          </button>
        </div>
        <div
          data-testid="flow-editor-canvas"
          className="h-[36rem] overflow-hidden rounded-md border border-border bg-background/40"
        >
          <ClientOnly fallback={loading}>
            <Suspense fallback={loading}>
              <FlowEditorCanvas
                draft={draft}
                layout={draft.layout}
                names={names}
                problems={editor.stageProblems}
                selection={selection}
                focus={focus}
                label={t("The flow's stages, editable", "Die Stufen des Flows, bearbeitbar")}
                onSelect={editor.select}
                onConnect={editor.connect}
                isValidConnection={editor.isValidConnection}
                onMoveStage={editor.moveStage}
                onSetJoin={editor.setJoin}
                onDropStage={editor.addStage}
              />
            </Suspense>
          </ClientOnly>
        </div>
      </div>

      <div className="space-y-3">
        <section
          data-testid="flow-inspector"
          aria-label={t("Selected", "Ausgewählt")}
          className="rounded-md border border-border bg-panel px-3 py-2 text-xs"
        >
          {selectedStage ? (
            <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
              <dt className="text-muted-foreground">{t("Stage", "Stufe")}</dt>
              <dd className="truncate font-mono">{selectedStage.id}</dd>
              <dt className="text-muted-foreground">{t("Kind", "Art")}</dt>
              <dd>{kindLabel(selectedStage.kind, t)}</dd>
            </dl>
          ) : selection && "edge" in selection ? (
            <p>{t("An edge is selected.", "Eine Kante ist ausgewählt.")}</p>
          ) : (
            <p className="text-muted-foreground">
              {t("Select a stage to see it here.", "Wähle eine Stufe aus, um sie hier zu sehen.")}
            </p>
          )}
        </section>
        <Problems problems={editor.problems} onFocus={focusStage} />
      </div>
    </div>
  );
}

function Palette({ onAdd }: { onAdd: (kind: (typeof STAGE_KINDS)[number]) => void }) {
  const t = useT();
  return (
    <section
      aria-label={t("Stages to add", "Stufen zum Hinzufügen")}
      className="space-y-1.5 rounded-md border border-border bg-panel p-2"
    >
      <div className="px-1 text-[10px] uppercase tracking-widest text-muted-foreground">
        {t("Add a stage", "Stufe hinzufügen")}
      </div>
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
            className="flex w-full cursor-grab items-center gap-2 rounded-md border border-border bg-background/40 px-2 py-1.5 text-left text-xs transition hover:border-primary/50"
          >
            <Icon className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden />
            {label}
          </button>
        );
      })}
    </section>
  );
}

function Problems({
  problems,
  onFocus,
}: {
  problems: { stageKey: string | null; message: string }[];
  onFocus: (key: string) => void;
}) {
  const t = useT();
  return (
    <section
      data-testid="flow-problems"
      aria-label={t("Problems", "Probleme")}
      className="rounded-md border border-border bg-panel px-3 py-2 text-xs"
    >
      <div className="mb-1 flex items-center gap-1.5 font-medium">
        <AlertTriangle
          className={cn(
            "h-3.5 w-3.5",
            problems.length > 0 ? "text-[color:var(--status-error)]" : "text-muted-foreground",
          )}
          aria-hidden
        />
        {problems.length > 0
          ? t(
              `${problems.length} to fix before publishing`,
              `${problems.length} vor dem Veröffentlichen zu beheben`,
            )
          : t("Nothing to fix", "Nichts zu beheben")}
      </div>
      {problems.length > 0 && (
        <ul className="max-h-64 space-y-1 overflow-y-auto">
          {problems.map((p, i) => (
            <li key={i}>
              {p.stageKey ? (
                <button
                  type="button"
                  onClick={() => onFocus(p.stageKey!)}
                  className="w-full rounded px-1 py-0.5 text-left text-[color:var(--status-error)] hover:bg-muted/40"
                >
                  {p.message}
                </button>
              ) : (
                <span className="block px-1 py-0.5 text-[color:var(--status-error)]">
                  {p.message}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
