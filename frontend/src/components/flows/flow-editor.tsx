// The flow editor: a palette of stage kinds, the canvas, a toolbar (undo,
// redo, auto-arrange, delete, publish), the problems that keep the flow from
// publishing, and the inspector: the selected stage's fields, or the flow's
// own. React Flow is client-only, so the editable canvas loads lazily behind
// `ClientOnly`, like the viewer. On a phone the flow is shown read-only.

import { ClientOnly } from "@tanstack/react-router";
import { AlertTriangle, LayoutGrid, Redo2, Send, Trash2, Undo2 } from "lucide-react";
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

import { kindLabel, type StageDraft } from "@/components/flows/flow-draft";
import type { Layout } from "@/components/flows/flow-graph";
import {
  KIND_ICON,
  STAGE_KIND_MIME,
  STAGE_KINDS,
  type GraphNames,
} from "@/components/flows/flow-graph-model";
import { FlowGraphView } from "@/components/flows/flow-graph-view";
import { FlowPanel } from "@/components/flows/inspector/flow-panel";
import { StageInspector } from "@/components/flows/inspector/stage-inspector";
import { RefusalAlert } from "@/components/flows/refusal-alert";
import { useFlowEditor, type EditorDraft } from "@/components/flows/use-flow-editor";
import { useFlowPublish, type PublishedBase } from "@/components/flows/use-flow-publish";
import { useIsMobile } from "@/hooks/use-mobile";
import { useMay } from "@/lib/governance-hooks";
import { useDepartments, useFlows, useHandoffTypes, useSaveFlowLayout } from "@/lib/hooks";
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
  const savedFor = useRef(publishedIds);

  useEffect(() => {
    // A publish sent the positions with the new version: nothing to save.
    if (savedFor.current !== publishedIds) {
      savedFor.current = publishedIds;
      sent.current = json;
    }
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
  }, [flowId, publishedIds, json, mutateAsync, t]);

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

/** A key for the change funnel while someone types into a field of `scope`:
 *  their keystrokes there make one undo step. Undefined for a click (a
 *  select, a checkbox, a button): each of those is a step of its own. */
function typingKey(scope: string): string | undefined {
  const el = document.activeElement;
  const typing =
    el instanceof HTMLTextAreaElement ||
    (el instanceof HTMLInputElement &&
      !["checkbox", "radio", "button", "submit"].includes(el.type));
  return typing ? `${scope}:${el.getAttribute("aria-label") ?? el.id}` : undefined;
}

const NO_IDS: string[] = [];

export function FlowEditor({
  initial,
  flowId = null,
  semver = null,
  versionCount = 0,
  publishedIds = NO_IDS,
  savedLayout = null,
  names,
  draftKey = null,
  onPublished,
  onDirtyChange,
}: {
  initial: EditorDraft;
  /** The flow being edited; null for a new one. Its published stages'
   *  positions are saved as they move. */
  flowId?: string | null;
  /** The flow's current version and how many it has (the next publish's
   *  version comes from them). */
  semver?: string | null;
  versionCount?: number;
  /** The stage ids of the flow's current version. */
  publishedIds?: string[];
  /** The flow's saved layout, as loaded. */
  savedLayout?: Layout | null;
  names?: GraphNames;
  /** Where unpublished edits are kept in this browser; null keeps none. */
  draftKey?: string | null;
  /** A publish made a flow this editor is not on (new, or saved as new). */
  onPublished?: (flowId: string) => void;
  /** Whether there are unpublished changes, for the page's leave warning. */
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const t = useT();
  const mobile = useIsMobile();
  // The registered handoff types: the inspector's picker and the problem a
  // type nobody registered raises. Asked only by whoever may read them.
  const may = useMay();
  const { data: handoffTypeRows } = useHandoffTypes(may("handoff:view"));
  const handoffTypes = useMemo(
    () => (handoffTypeRows ? handoffTypeRows.map((ht) => ht.name).sort() : null),
    [handoffTypeRows],
  );
  const handoffTypeSet = useMemo(
    () => (handoffTypes ? new Set(handoffTypes) : null),
    [handoffTypes],
  );
  const editor = useFlowEditor(initial, { handoffTypes: handoffTypeSet });
  const { draft, selection, selectedStage, select, undo, redo, removeSelection } = editor;
  const [focus, setFocus] = useState<{ key: string } | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const { data: departmentsPage } = useDepartments({ pageSize: 200 });
  const departments = useMemo(() => departmentsPage?.items ?? [], [departmentsPage]);
  const { data: flows } = useFlows();
  const takenIds = useMemo(() => new Set((flows ?? []).map((f) => f.name)), [flows]);
  const [initialBase] = useState<PublishedBase>(() => ({
    semver,
    versionCount,
    ids: publishedIds,
    layout: savedLayout,
  }));
  const agentName = useCallback(
    (id: string) =>
      draft.stages
        .flatMap((s: StageDraft) => [s.agent, s.forEach])
        .find((body) => body.agentId === id && body.name)?.name ??
      names?.agent(id) ??
      id,
    [draft.stages, names],
  );
  const pub = useFlowPublish({
    flowId,
    draft,
    initialBase,
    draftKey,
    agentName,
    restore: editor.reset,
    onPublished,
  });
  useLayoutAutosave(flowId, pub.base.ids, pub.base.layout, draft);
  useEffect(() => onDirtyChange?.(pub.dirty), [pub.dirty, onDirtyChange]);

  // A new flow cannot take an id another flow has: publishing would add a
  // version to that one.
  const problems = useMemo(
    () =>
      !flowId && draft.id && takenIds.has(draft.id)
        ? [
            {
              stageKey: null,
              message: t(
                "A flow with this id already exists. Choose another id.",
                "Einen Flow mit dieser ID gibt es schon. Wähle eine andere ID.",
              ),
            },
            ...editor.problems,
          ]
        : editor.problems,
    [flowId, draft.id, takenIds, editor.problems, t],
  );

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
      } else if (!mod && event.key === "Escape" && selection) {
        event.preventDefault();
        select(null);
      } else if (!mod && (event.key === "Delete" || event.key === "Backspace") && selection) {
        event.preventDefault();
        removeSelection();
      }
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [mobile, undo, redo, removeSelection, select, selection]);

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
  const blocked = problems.length > 0;
  const stageIndex = selectedStage ? draft.stages.indexOf(selectedStage) : -1;

  return (
    <div ref={root} className="grid gap-3 lg:grid-cols-[11rem_minmax(0,1fr)_18rem]">
      {(pub.offer || pub.collision || pub.refusal) && (
        <div className="space-y-2 lg:col-span-3">
          {pub.offer && (
            <section
              aria-label={t("Unsaved changes", "Ungespeicherte Änderungen")}
              className="flex flex-wrap items-center gap-3 rounded-md border border-border bg-panel px-3 py-2 text-sm"
            >
              <div className="min-w-0 flex-1">
                <p className="font-medium">
                  {t("Restore unsaved changes?", "Ungespeicherte Änderungen wiederherstellen?")}
                </p>
                <p className="text-xs text-muted-foreground">
                  {pub.offer.baseSemver !== pub.base.semver && pub.offer.baseSemver !== null
                    ? t(
                        `They were made on version ${pub.offer.baseSemver}; the flow is now at version ${pub.base.semver}. Publishing them replaces what changed since.`,
                        `Sie wurden an Version ${pub.offer.baseSemver} gemacht; der Flow ist jetzt bei Version ${pub.base.semver}. Veröffentlichst du sie, ersetzen sie, was sich seitdem geändert hat.`,
                      )
                    : t(
                        "This browser kept changes you had not published yet.",
                        "Dieser Browser hat Änderungen behalten, die du noch nicht veröffentlicht hattest.",
                      )}
                </p>
              </div>
              <button
                type="button"
                onClick={pub.restoreKept}
                className="rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground"
              >
                {t("Restore", "Wiederherstellen")}
              </button>
              <button
                type="button"
                onClick={pub.discardKept}
                className="rounded-md border border-border px-2.5 py-1 text-xs"
              >
                {t("Discard", "Verwerfen")}
              </button>
            </section>
          )}
          {pub.collision && (
            <div
              role="alert"
              className="flex flex-wrap items-center gap-3 rounded-md border border-[color:var(--status-error)]/40 px-3 py-2 text-sm"
            >
              <p className="min-w-0 flex-1">
                {t(
                  "This flow was changed by someone else — reload to see the new version",
                  "Dieser Flow wurde von jemand anderem geändert – lade neu, um die neue Version zu sehen",
                )}
                <span className="block text-xs text-muted-foreground">
                  {t(
                    "Your changes stay in this browser; after reloading you can restore them.",
                    "Deine Änderungen bleiben in diesem Browser; nach dem Neuladen kannst du sie wiederherstellen.",
                  )}
                </span>
              </p>
              <button
                type="button"
                onClick={pub.reload}
                className="rounded-md border border-border px-2.5 py-1 text-xs"
              >
                {t("Reload", "Neu laden")}
              </button>
            </div>
          )}
          {pub.refusal && <RefusalAlert refusal={pub.refusal} />}
        </div>
      )}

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
          <button
            type="button"
            onClick={() => void pub.publish()}
            disabled={blocked || pub.publishing}
            aria-describedby="flow-problems"
            className="ml-auto inline-flex items-center gap-1 rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground disabled:opacity-50"
          >
            <Send className="h-3.5 w-3.5" aria-hidden />
            {pub.publishing
              ? t("Publishing…", "Wird veröffentlicht…")
              : blocked
                ? t(
                    `Publish (${problems.length} to fix)`,
                    `Veröffentlichen (${problems.length} zu beheben)`,
                  )
                : t(`Publish ${pub.version}`, `${pub.version} veröffentlichen`)}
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
          aria-label={
            selectedStage ? t("Selected stage", "Ausgewählte Stufe") : t("The flow", "Der Flow")
          }
          onBlur={editor.seal}
          className="rounded-md border border-border bg-panel px-3 py-2 text-xs"
        >
          {selectedStage ? (
            <StageInspector
              key={selectedStage.key}
              stage={selectedStage}
              index={stageIndex}
              stages={draft.stages}
              departments={departments}
              handoffTypes={handoffTypes}
              onChange={(next) =>
                editor.updateStage(selectedStage.key, next, typingKey(selectedStage.key))
              }
              onRename={(id) => editor.rename(selectedStage.key, id)}
            />
          ) : selection && "edge" in selection ? (
            <p>{t("An edge is selected.", "Eine Kante ist ausgewählt.")}</p>
          ) : (
            <FlowPanel
              id={draft.id}
              fromDepartmentId={draft.fromDepartmentId}
              event={draft.event}
              isNew={!flowId}
              departments={departments}
              takenIds={takenIds}
              publishing={pub.publishing}
              blocked={problems.length}
              onChange={(over) => editor.updateFlow(over, typingKey("flow"))}
              onSaveAsNew={flowId ? (id) => void pub.saveAsNew(id) : undefined}
            />
          )}
        </section>
        <Problems problems={problems} onFocus={focusStage} />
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
      id="flow-problems"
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
