// The flow editor, filling the page under the app's header: a slim toolbar
// (undo, redo, auto-arrange, delete, the problems and publish), the canvas
// with a "+ Add stage" menu, a rail of stage kinds on a wide screen, and the
// inspector (the selected stage's fields, or the flow's own) as a panel, a
// drawer or a sheet by width (`InspectorContainer`). React Flow is
// client-only, so the editable canvas loads lazily behind `ClientOnly`, like
// the viewer. On a phone the flow is shown read-only.

import { ClientOnly } from "@tanstack/react-router";
import { Zap } from "lucide-react";
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { useEditorHeader } from "@/components/flows/editor-header-context";
import { focusFieldIn } from "@/components/flows/field-focus";
import { displayName, kindLabel, type StageDraft } from "@/components/flows/flow-draft";
import type { CanvasSelection } from "@/components/flows/flow-editor-canvas";
import { AddStageMenu, PaletteRail } from "@/components/flows/flow-editor-palette";
import { FlowEditorToolbar } from "@/components/flows/flow-editor-toolbar";
import type { Layout, Point } from "@/components/flows/flow-graph";
import { KIND_ICON, type GraphNames } from "@/components/flows/flow-graph-model";
import { FlowGraphView } from "@/components/flows/flow-graph-view";
import { FlowPanel } from "@/components/flows/inspector/flow-panel";
import { InspectorContainer } from "@/components/flows/inspector/inspector-container";
import { StageActions, StageTitleInput } from "@/components/flows/inspector/stage-header";
import { StageInspector } from "@/components/flows/inspector/stage-inspector";
import { RefusalAlert } from "@/components/flows/refusal-alert";
import type { IncomingDraft } from "@/components/flows/use-copilot-flow-draft";
import { useEditorLayout } from "@/components/flows/use-editor-layout";
import { useFlowEditor, type EditorDraft } from "@/components/flows/use-flow-editor";
import { useFlowPublish, type PublishedBase } from "@/components/flows/use-flow-publish";
import { useIsMobile } from "@/hooks/use-mobile";
import { triggerStartData, useFlowTriggers, type FlowTriggerDTO } from "@/lib/flow-triggers";
import { useFlowReach, useMay } from "@/lib/governance-hooks";
import {
  useDepartments,
  useFlows,
  useHandoffTypes,
  useSaveFlowLayout,
  type FlowStageKind,
} from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

const FlowEditorCanvas = lazy(() => import("@/components/flows/flow-editor-canvas"));

/** How long a moved stage waits before its position is saved. */
export const LAYOUT_SAVE_DELAY_MS = 800;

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

/** The stage (key) whose node is under screen point (x, y) on the editor's
 *  canvas; null over empty canvas, outside the canvas, or anything else. */
function stageAt(root: HTMLElement | null, x: number, y: number): string | null {
  if (!root) return null;
  // Only where the canvas shows: a node panned under the toolbar (or out of
  // the pane any other way) is not what a press there means.
  const pane = root.querySelector(".react-flow__pane")?.getBoundingClientRect();
  if (!pane || x < pane.left || x > pane.right || y < pane.top || y > pane.bottom) return null;
  for (const el of root.querySelectorAll<HTMLElement>(".react-flow__node")) {
    const r = el.getBoundingClientRect();
    if (x >= r.left && x <= r.right && y >= r.top && y <= r.bottom) return el.dataset.id ?? null;
  }
  return null;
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
const NO_TRIGGERS: FlowTriggerDTO[] = [];

export function FlowEditor({
  initial,
  flowId = null,
  semver = null,
  versionCount = 0,
  publishedIds = NO_IDS,
  savedLayout = null,
  names,
  draftKey = null,
  incoming = null,
  notice = null,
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
  /** A Copilot draft to open as unpublished changes over `initial`. */
  incoming?: IncomingDraft | null;
  /** Why a Copilot draft was not opened. */
  notice?: string | null;
  /** A publish made a flow this editor is not on (new, or saved as new). */
  onPublished?: (flowId: string) => void;
  /** Whether there are unpublished changes, for the page's leave warning. */
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const t = useT();
  const mobile = useIsMobile();
  const layout = useEditorLayout();
  const header = useEditorHeader();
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
  const toolbarEl = useRef<HTMLDivElement>(null);
  // Where the toolbar ends on screen: the drawer starts there.
  const [drawerTop, setDrawerTop] = useState(0);
  useEffect(() => {
    const el = toolbarEl.current;
    if (!el) return;
    const measure = () => setDrawerTop(Math.max(0, Math.ceil(el.getBoundingClientRect().bottom)));
    measure();
    window.addEventListener("resize", measure);
    window.addEventListener("scroll", measure, true);
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null;
    observer?.observe(el);
    return () => {
      window.removeEventListener("resize", measure);
      window.removeEventListener("scroll", measure, true);
      observer?.disconnect();
    };
  }, []);
  const { data: departmentsPage } = useDepartments({ pageSize: 200 });
  const departments = useMemo(() => departmentsPage?.items ?? [], [departmentsPage]);
  const { data: flows } = useFlows();
  const takenIds = useMemo(() => new Set((flows ?? []).map((f) => f.name)), [flows]);
  // Who reaches the editor manages this flow (or, for a new one, flows
  // somewhere: the page's gate); its triggers come with that.
  const mayManageTriggers = flowId
    ? !!flows?.find((f) => f.id === flowId)?.mayManageTriggers
    : true;
  // The flow's owner may only be a department where the reader manages
  // flows (all of them for a tenant-wide manager), as publishing asks.
  const { manageDepartments } = useFlowReach();
  const ownerDepartments = useMemo(
    () =>
      manageDepartments === null
        ? departments
        : departments.filter((d) => manageDepartments.has(d.id)),
    [departments, manageDepartments],
  );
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
    incoming,
    load: editor.change,
    onPublished,
  });
  useLayoutAutosave(flowId, pub.base.ids, pub.base.layout, draft);
  // What starts the flow besides a person: the canvas counts them, and the
  // start fields and event paths they set are data a stage may read.
  const published = !!flowId && !!pub.base.semver;
  // Read by whoever sees the flow, which its manager does.
  const { data: triggerRows } = useFlowTriggers(flowId, published);
  const triggers = Array.isArray(triggerRows) ? triggerRows : NO_TRIGGERS;
  const triggerData = useMemo(() => triggerStartData(triggers), [triggers]);
  useEffect(() => onDirtyChange?.(pub.dirty), [pub.dirty, onDirtyChange]);

  // A new flow cannot take an id another flow has: publishing would add a
  // version to that one.
  const problems = useMemo(
    () =>
      !flowId && draft.id && takenIds.has(draft.id)
        ? [
            {
              stageKey: null,
              fieldKey: "flowId",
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

  // The drawer or sheet (below the panel's width): open on a stage picked,
  // or on the flow's settings; closed again by ✕ or Escape, which leaves the
  // stage selected (the next Escape lets go of it).
  const [sheetOpen, setSheetOpen] = useState(false);
  const pick = useCallback(
    (next: CanvasSelection) => {
      select(next);
      setSheetOpen(!!next && "stage" in next);
    },
    [select],
  );
  const addStage = useCallback(
    (kind: FlowStageKind, at?: Point) => {
      const key = editor.addStage(kind, at);
      setSheetOpen(true);
      setFocus({ key });
    },
    [editor],
  );

  // A field to focus once the inspector shows it: the panel has it at the
  // next render, a drawer or sheet only once it has opened.
  const pendingField = useRef<{ fieldKey?: string } | null>(null);
  const inspectorEl = useRef<HTMLElement | null>(null);
  const [fieldRequest, setFieldRequest] = useState(0);
  const inspectorRef = useCallback((el: HTMLElement | null) => {
    inspectorEl.current = el;
    if (el && pendingField.current) {
      focusFieldIn(el, pendingField.current.fieldKey);
      pendingField.current = null;
    }
  }, []);
  useEffect(() => {
    const el = inspectorEl.current;
    if (!el || !pendingField.current) return;
    focusFieldIn(el, pendingField.current.fieldKey);
    pendingField.current = null;
  }, [fieldRequest]);

  /** Show a field to fix: select its stage (none: the flow's own fields),
   *  bring the stage into view, open the inspector and focus the field
   *  (`data-field-key`), or the inspector where no field has that key. */
  const focusField = useCallback(
    (stageKey: string | null, fieldKey?: string) => {
      select(stageKey ? { stage: stageKey } : null);
      if (stageKey) setFocus({ key: stageKey });
      setSheetOpen(true);
      pendingField.current = { fieldKey };
      setFieldRequest((n) => n + 1);
    },
    [select],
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
      } else if (
        !mod &&
        (event.key === "Delete" || event.key === "Backspace") &&
        selection &&
        // A key pressed in the inspector is about its fields, not the stage.
        !(event.target as HTMLElement).closest("[data-flow-inspector]")
      ) {
        event.preventDefault();
        removeSelection();
      }
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [mobile, undo, redo, removeSelection, select, selection]);

  if (mobile) {
    return (
      <div className="space-y-3">
        {header && (
          <div className="flex min-w-0 items-center gap-2">
            {header.back}
            <h3 className="min-w-0 truncate font-serif text-lg">{header.title}</h3>
          </div>
        )}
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
  const stageIndex = selectedStage ? draft.stages.indexOf(selectedStage) : -1;
  // A stage the flow's current version has keeps its id when retitled.
  const stagePublished = !!selectedStage && pub.base.ids.includes(selectedStage.id);
  const edgeSelected = !!selection && "edge" in selection;
  const KindIcon = selectedStage ? KIND_ICON[selectedStage.kind] : null;

  const canvas = (
    <div
      data-testid="flow-editor-canvas"
      className="relative h-full min-h-[28rem] min-w-0 flex-1 overflow-hidden bg-background/40"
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
            onSelect={pick}
            onConnect={editor.connect}
            isValidConnection={editor.isValidConnection}
            onMoveStage={editor.moveStage}
            onSetJoin={editor.setJoin}
            onDropStage={addStage}
            coveredBy={layout === "panel" ? null : layout}
          />
        </Suspense>
      </ClientOnly>
      <AddStageMenu onAdd={addStage}>
        {triggers.length > 0 && (
          <button
            type="button"
            data-testid="flow-trigger-badge"
            onClick={() => focusField(null, "starts")}
            aria-label={t(
              `${triggers.length} trigger(s) start this flow: show them`,
              `${triggers.length} Auslöser starten diesen Flow: anzeigen`,
            )}
            title={t("What starts this flow", "Was diesen Flow startet")}
            className="inline-flex items-center gap-1 rounded-full border border-border bg-panel px-2 py-0.5 text-xs shadow-sm transition hover:border-primary/50"
          >
            <Zap className="h-3.5 w-3.5 text-primary" aria-hidden />
            <span aria-hidden>{triggers.length}</span>
          </button>
        )}
      </AddStageMenu>
    </div>
  );

  return (
    <div ref={root} className="flex min-h-0 min-w-0 flex-1 flex-col gap-2">
      <div ref={toolbarEl} className="shrink-0">
        <FlowEditorToolbar
          undo={undo}
          redo={redo}
          canUndo={editor.canUndo}
          canRedo={editor.canRedo}
          autoArrange={editor.autoArrange}
          canArrange={draft.stages.length > 0}
          remove={removeSelection}
          canRemove={!!selection}
          onFlowSettings={() => focusField(null)}
          problems={problems}
          onProblem={(p) => focusField(p.stageKey, p.fieldKey)}
          publish={() => void pub.publish()}
          publishing={pub.publishing}
          version={pub.version}
        >
          <Notices pub={pub} notice={notice} />
        </FlowEditorToolbar>
      </div>

      <div className="flex min-h-[28rem] min-w-0 flex-1 overflow-hidden rounded-md border border-border">
        {layout === "panel" && <PaletteRail onAdd={addStage} />}
        <InspectorContainer
          layout={layout}
          open={sheetOpen}
          onClose={() => (layout === "panel" ? select(null) : setSheetOpen(false))}
          closable={!!selection}
          icon={KindIcon && <KindIcon className="h-4 w-4 shrink-0 text-primary" aria-hidden />}
          title={
            selectedStage
              ? displayName(selectedStage)
              : edgeSelected
                ? t("Connection", "Verbindung")
                : t("The flow", "Der Flow")
          }
          heading={
            selectedStage ? (
              <StageTitleInput
                key={selectedStage.key}
                stage={selectedStage}
                onChange={(title) =>
                  editor.retitle(
                    selectedStage.key,
                    title,
                    { keepId: stagePublished, taken: pub.base.ids },
                    typingKey(selectedStage.key),
                  )
                }
              />
            ) : undefined
          }
          detail={selectedStage ? kindLabel(selectedStage.kind, t) : undefined}
          actions={
            selectedStage ? (
              <StageActions
                kind={selectedStage.kind}
                onKind={(kind) =>
                  kind !== selectedStage.kind &&
                  editor.updateStage(selectedStage.key, { ...selectedStage, kind })
                }
              />
            ) : undefined
          }
          canvas={canvas}
          top={drawerTop}
          onOutsidePress={(x, y) => {
            const key = stageAt(root.current, x, y);
            if (key) pick({ stage: key });
            return key !== null;
          }}
        >
          <section
            ref={inspectorRef}
            tabIndex={-1}
            data-testid="flow-inspector"
            aria-label={
              selectedStage ? t("Selected stage", "Ausgewählte Stufe") : t("The flow", "Der Flow")
            }
            onBlur={editor.seal}
            className="px-3 py-2 text-xs outline-none"
          >
            {selectedStage ? (
              <StageInspector
                key={selectedStage.key}
                stage={selectedStage}
                index={stageIndex}
                stages={draft.stages}
                departments={departments}
                handoffTypes={handoffTypes}
                problems={problems.filter((p) => p.stageKey === selectedStage.key)}
                published={stagePublished}
                triggerData={triggers.length > 0 ? triggerData : undefined}
                onChange={(next) =>
                  editor.updateStage(selectedStage.key, next, typingKey(selectedStage.key))
                }
                onRename={(id) => editor.rename(selectedStage.key, id)}
              />
            ) : edgeSelected ? (
              <p>{t("An edge is selected.", "Eine Kante ist ausgewählt.")}</p>
            ) : (
              <FlowPanel
                id={draft.id}
                flowId={flowId}
                published={published}
                fromDepartmentId={draft.fromDepartmentId}
                isNew={!flowId}
                departments={ownerDepartments}
                mayManageTriggers={mayManageTriggers}
                takenIds={takenIds}
                publishing={pub.publishing}
                blocked={problems.length}
                onChange={(over) => editor.updateFlow(over, typingKey("flow"))}
                onSaveAsNew={flowId ? (id) => void pub.saveAsNew(id) : undefined}
              />
            )}
          </section>
        </InspectorContainer>
      </div>
    </div>
  );
}

/** The Copilot draft's triggers its publish creates, switched off. */
function copilotTriggersNote(
  triggers: { index: number; name: string | null }[],
  t: ReturnType<typeof useT>,
): string {
  const names = triggers.map((tr) => tr.name ?? `#${tr.index + 1}`).join(", ");
  return triggers.length === 1
    ? t(
        `Publishing creates 1 trigger from the Copilot, switched off: ${names}. Switch it on under Starts afterwards.`,
        `Beim Veröffentlichen wird 1 Auslöser des Copilots ausgeschaltet angelegt: ${names}. Schalte ihn danach unter „Startet durch“ ein.`,
      )
    : t(
        `Publishing creates ${triggers.length} triggers from the Copilot, switched off: ${names}. Switch them on under Starts afterwards.`,
        `Beim Veröffentlichen werden ${triggers.length} Auslöser des Copilots ausgeschaltet angelegt: ${names}. Schalte sie danach unter „Startet durch“ ein.`,
      );
}

/** A kept draft to restore (or to open instead of a Copilot draft), a
 *  Copilot draft not opened or made on an older version, a collision with
 *  someone else's publish, and a refusal: compact strips under the toolbar,
 *  above the canvas. */
function Notices({
  pub,
  notice,
}: {
  pub: ReturnType<typeof useFlowPublish>;
  notice: string | null;
}) {
  const t = useT();
  const waiting = pub.copilotTriggers;
  if (
    !pub.offer &&
    !pub.choice &&
    !pub.copilotStale &&
    !notice &&
    !pub.collision &&
    !pub.refusal &&
    !waiting.length
  )
    return null;
  // They wrap rather than cut off: a warning must be read whole.
  const STRIP =
    "flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 rounded-md border px-2.5 py-1 text-xs";
  const offerDetail = pub.offer
    ? pub.offer.baseSemver !== pub.base.semver && pub.offer.baseSemver !== null
      ? t(
          `They were made on version ${pub.offer.baseSemver}; the flow is now at version ${pub.base.semver}. Publishing them replaces what changed since.`,
          `Sie wurden an Version ${pub.offer.baseSemver} gemacht; der Flow ist jetzt bei Version ${pub.base.semver}. Veröffentlichst du sie, ersetzen sie, was sich seitdem geändert hat.`,
        )
      : t(
          "This browser kept changes you had not published yet.",
          "Dieser Browser hat Änderungen behalten, die du noch nicht veröffentlicht hattest.",
        )
    : "";
  return (
    <div className="space-y-1.5">
      {pub.offer && (
        <section
          aria-label={t("Unsaved changes", "Ungespeicherte Änderungen")}
          className={cn(STRIP, "border-border bg-panel")}
        >
          <p className="min-w-0 flex-1">
            <span className="font-medium">
              {t("Restore unsaved changes?", "Ungespeicherte Änderungen wiederherstellen?")}
            </span>{" "}
            <span className="text-muted-foreground">{offerDetail}</span>
          </p>
          <button
            type="button"
            onClick={pub.restoreKept}
            className="shrink-0 rounded-md bg-primary px-2 py-0.5 font-medium text-primary-foreground"
          >
            {t("Restore", "Wiederherstellen")}
          </button>
          <button
            type="button"
            onClick={pub.discardKept}
            className="shrink-0 rounded-md border border-border px-2 py-0.5"
          >
            {t("Discard", "Verwerfen")}
          </button>
        </section>
      )}
      {pub.choice && (
        <section
          aria-label={t(
            "Copilot draft or your unsaved changes?",
            "Copilot-Entwurf oder deine ungespeicherten Änderungen?",
          )}
          className={cn(STRIP, "border-border bg-panel")}
        >
          <p className="min-w-0 flex-1">
            <span className="font-medium">
              {t(
                "Copilot draft or your unsaved changes?",
                "Copilot-Entwurf oder deine ungespeicherten Änderungen?",
              )}
            </span>{" "}
            <span className="text-muted-foreground">
              {t(
                "This browser kept changes you had not published yet. Open which one?",
                "Dieser Browser hat Änderungen behalten, die du noch nicht veröffentlicht hattest. Welche willst du öffnen?",
              )}
            </span>
          </p>
          <button
            type="button"
            onClick={pub.chooseCopilot}
            className="shrink-0 rounded-md bg-primary px-2 py-0.5 font-medium text-primary-foreground"
          >
            {t("Copilot draft", "Copilot-Entwurf")}
          </button>
          <button
            type="button"
            onClick={pub.chooseKept}
            className="shrink-0 rounded-md border border-border px-2 py-0.5"
          >
            {t("My unsaved changes", "Meine ungespeicherten Änderungen")}
          </button>
        </section>
      )}
      {pub.copilotStale && (
        <p role="status" className={cn(STRIP, "border-[color:var(--status-warning)]/40")}>
          {t(
            `This Copilot draft was made on version ${pub.copilotStale.made}; the flow is now at version ${pub.copilotStale.now}. Publishing it replaces what changed since.`,
            `Dieser Copilot-Entwurf wurde an Version ${pub.copilotStale.made} gemacht; der Flow ist jetzt bei Version ${pub.copilotStale.now}. Veröffentlichst du ihn, ersetzt er, was sich seitdem geändert hat.`,
          )}
        </p>
      )}
      {notice && (
        <p role="status" className={cn(STRIP, "border-border bg-panel text-muted-foreground")}>
          {notice}
        </p>
      )}
      {waiting.length > 0 && (
        <p role="status" className={cn(STRIP, "border-border bg-panel text-muted-foreground")}>
          {copilotTriggersNote(waiting, t)}
        </p>
      )}
      {pub.collision && (
        <div role="alert" className={cn(STRIP, "border-[color:var(--status-error)]/40")}>
          <p className="min-w-0 flex-1">
            {t(
              "This flow was changed by someone else — reload to see the new version",
              "Dieser Flow wurde von jemand anderem geändert – lade neu, um die neue Version zu sehen",
            )}{" "}
            <span className="text-muted-foreground">
              {t(
                "Your changes stay in this browser; after reloading you can restore them.",
                "Deine Änderungen bleiben in diesem Browser; nach dem Neuladen kannst du sie wiederherstellen.",
              )}
            </span>
          </p>
          <button
            type="button"
            onClick={pub.reload}
            className="shrink-0 rounded-md border border-border px-2 py-0.5"
          >
            {t("Reload", "Neu laden")}
          </button>
        </div>
      )}
      {pub.refusal && <RefusalAlert refusal={pub.refusal} />}
    </div>
  );
}
