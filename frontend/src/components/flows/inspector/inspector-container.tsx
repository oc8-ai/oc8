// Where the editor's inspector lives, by screen width (`useEditorLayout`):
// a panel beside the canvas that the person can widen or narrow (22 to 40
// rem, kept in this browser), a drawer over the canvas from the right, or a
// sheet from the bottom. Drawer and sheet are modal: they hold the focus,
// and Escape closes them (before it deselects anything, as the editor's own
// Escape only gets keys from outside a dialog). Their overlay is clear, so
// the canvas stays in sight; a press on a stage there picks that stage and
// keeps them open, a press anywhere else closes them. A field whose own
// Escape undoes the typing (`data-own-escape`) keeps it: the drawer stays.

import { X } from "lucide-react";
import { useRef, useState, type ReactNode } from "react";

import {
  INSPECTOR_MAX_REM,
  INSPECTOR_MIN_REM,
  readInspectorWidth,
  saveInspectorWidth,
} from "@/components/flows/inspector/inspector-width";
import {
  DRAWER_MAX_VW,
  DRAWER_WIDTH_REM,
  SHEET_HEIGHT_DVH,
  type EditorLayout,
} from "@/components/flows/use-editor-layout";
import { ResizableHandle, ResizablePanel, ResizablePanelGroup } from "@/components/ui/resizable";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export function InspectorContainer({
  layout,
  open,
  onClose,
  closable,
  icon,
  title,
  heading,
  detail,
  actions,
  canvas,
  onOutsidePress,
  top = 0,
  children,
}: {
  layout: EditorLayout;
  /** Whether the drawer or sheet is open; the panel is always there. */
  open: boolean;
  /** ✕, Escape or a click outside: close the drawer or sheet, or (panel)
   *  let go of the selection. */
  onClose: () => void;
  /** Whether the panel shows something to close (a selection). */
  closable: boolean;
  icon?: ReactNode;
  /** What the inspector shows: the stage's name, or the flow. */
  title: string;
  /** Shown in the title's place (a stage's title to edit); the title then
   *  still names the panel, drawer or sheet for assistive technology. */
  heading?: ReactNode;
  /** Beside the title: the stage's kind. */
  detail?: string;
  /** Before ✕: a menu of what else can be done (a stage's kind). */
  actions?: ReactNode;
  canvas: ReactNode;
  /** A press outside the drawer or sheet, at screen point (x, y): true when
   *  it was handled (a stage picked), which keeps it open. */
  onOutsidePress?: (x: number, y: number) => boolean;
  /** Screen px from the top where the drawer starts: below the editor's
   *  toolbar, so Publish and the problems stay in reach. */
  top?: number;
  children: ReactNode;
}) {
  const t = useT();
  const modal = layout !== "panel";

  const header = (
    <div className="flex min-w-0 shrink-0 items-center gap-2 border-b border-border px-3 py-2">
      {icon}
      {modal ? (
        <SheetTitle
          className={cn("min-w-0 truncate text-sm font-medium", heading !== undefined && "sr-only")}
        >
          {title}
        </SheetTitle>
      ) : (
        <h2
          className={cn("min-w-0 truncate text-sm font-medium", heading !== undefined && "sr-only")}
        >
          {title}
        </h2>
      )}
      {heading}
      {detail && (
        <span className="shrink-0 rounded-full border border-border px-1.5 py-0.5 text-[10px] text-muted-foreground">
          {detail}
        </span>
      )}
      <div className="ml-auto flex shrink-0 items-center gap-0.5">
        {actions}
        {(modal || closable) && (
          <button
            type="button"
            onClick={onClose}
            aria-label={t("Close the inspector", "Inspektor schließen")}
            className="shrink-0 rounded-md p-1 text-muted-foreground transition hover:bg-muted/40 hover:text-foreground"
          >
            <X className="h-4 w-4" aria-hidden />
          </button>
        )}
      </div>
    </div>
  );
  const body = (
    <div
      data-testid="flow-inspector-body"
      className={cn(
        "min-h-0 flex-1 overflow-y-auto",
        // The panel reaches the screen's bottom right, where the Copilot dock
        // button floats: its last field scrolls clear of the button.
        !modal && "pb-[calc(5rem+env(safe-area-inset-bottom,0px))]",
      )}
    >
      {children}
    </div>
  );

  if (!modal) {
    return (
      <InspectorPanel canvas={canvas}>
        {header}
        {body}
      </InspectorPanel>
    );
  }

  return (
    <>
      {canvas}
      {/* The drawer is not modal: it stops under the toolbar, which a modal
          would block (pointer events off, focus held). Escape, and a press
          or focus outside, still close it. The sheet covers the toolbar
          too, so it stays modal. */}
      <Sheet modal={layout !== "drawer"} open={open} onOpenChange={(next) => !next && onClose()}>
        <SheetContent
          side={layout === "drawer" ? "right" : "bottom"}
          hideClose
          aria-describedby={undefined}
          overlayClassName="bg-transparent"
          onEscapeKeyDown={(event) => {
            const target = event.target as Element | null;
            if (target?.closest?.("[data-own-escape]")) event.preventDefault();
          }}
          // Not modal, so focus may sit outside (the toolbar, the add menu's
          // trigger) without closing it; only a press outside does.
          onFocusOutside={(event) => event.preventDefault()}
          onPointerDownOutside={(event) => {
            const { clientX, clientY } = event.detail.originalEvent;
            if (onOutsidePress?.(clientX, clientY)) event.preventDefault();
          }}
          style={
            layout === "drawer"
              ? {
                  width: `min(${DRAWER_WIDTH_REM}rem, ${DRAWER_MAX_VW}vw)`,
                  top,
                  height: `calc(100dvh - ${top}px)`,
                }
              : { height: `${SHEET_HEIGHT_DVH}dvh` }
          }
          data-testid="flow-inspector-container"
          data-form={layout}
          data-flow-inspector=""
          className={cn(
            "flex flex-col gap-0 bg-panel p-0 shadow-xl",
            layout === "drawer" && "sm:max-w-none",
          )}
        >
          {header}
          {body}
        </SheetContent>
      </Sheet>
    </>
  );
}

/** The panel beside the canvas. Its own component, so that it reads the kept
 *  width each time it appears (the screen grew back to the panel's width,
 *  maybe after another tab kept a new width). */
function InspectorPanel({ canvas, children }: { canvas: ReactNode; children: ReactNode }) {
  const t = useT();
  // Read once per appearance: a drag afterwards moves the panel, not this.
  const [width] = useState(readInspectorWidth);
  const dragged = useRef(0);
  return (
    <ResizablePanelGroup
      orientation="horizontal"
      className="min-w-0 flex-1"
      onLayoutChanged={() => saveInspectorWidth(dragged.current)}
    >
      <ResizablePanel id="canvas" minSize="20rem" className="h-full min-w-0">
        {canvas}
      </ResizablePanel>
      <ResizableHandle
        withHandle
        aria-label={t("Resize the inspector", "Breite des Inspektors ändern")}
      />
      <ResizablePanel
        id="inspector"
        defaultSize={`${width}rem`}
        minSize={`${INSPECTOR_MIN_REM}rem`}
        maxSize={`${INSPECTOR_MAX_REM}rem`}
        groupResizeBehavior="preserve-pixel-size"
        onResize={(size) => {
          dragged.current = size.inPixels;
        }}
        className="h-full"
      >
        <aside
          data-testid="flow-inspector-container"
          data-form="panel"
          data-width={width}
          data-flow-inspector=""
          className="flex h-full min-w-0 flex-col bg-panel"
        >
          {children}
        </aside>
      </ResizablePanel>
    </ResizablePanelGroup>
  );
}
