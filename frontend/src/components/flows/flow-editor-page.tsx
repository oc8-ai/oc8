// What the editor routes (/flows/new, /flows/$flowId/edit) share: the
// gate (managing the flow, or for a new one flows somewhere), the way back to the flows, and the warning on leaving
// with unpublished changes. With the editor open the page is the editor,
// filling the height under the app's header (the shell's `fillsHeight`);
// its toolbar shows the way back and the title.

import { Link, useBlocker } from "@tanstack/react-router";
import { ArrowLeft, Lock } from "lucide-react";
import type { ReactNode } from "react";

import { Panel } from "@/components/app-shell";
import { EditorHeaderContext } from "@/components/flows/editor-header-context";
import { useFlowReach, useGovernance } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";

/** Ask before leaving the editor for another page while there are
 *  unpublished changes (closing the tab is the editor's own warning). */
export function LeaveGuard({ dirty }: { dirty: boolean }) {
  const t = useT();
  useBlocker({
    shouldBlockFn: () =>
      !window.confirm(
        t(
          "Leave the editor? Your unpublished changes stay in this browser.",
          "Editor verlassen? Deine unveröffentlichten Änderungen bleiben in diesem Browser.",
        ),
      ),
    disabled: !dirty,
    enableBeforeUnload: false,
  });
  return null;
}

/** The editor's page: its title, and its content only for someone who may
 *  manage the flow (as publishing and saving positions require): `mayManage`
 *  for an existing flow (its `FlowListDTO.mayManage`), else -- a new flow --
 *  the right to manage flows in some department. `editing`: the content is
 *  the editor, which takes the page and shows the title in its own toolbar. */
export function FlowEditorFrame({
  title,
  editing = false,
  mayManage,
  children,
}: {
  title: string;
  editing?: boolean;
  mayManage?: boolean;
  children: ReactNode;
}) {
  const t = useT();
  const { isPending } = useGovernance();
  const { managesAnywhere } = useFlowReach();
  const allowed = mayManage ?? managesAnywhere;
  const back = (
    <Link
      to="/flows"
      className="inline-flex shrink-0 items-center gap-1 text-xs text-muted-foreground transition hover:text-foreground"
    >
      <ArrowLeft className="h-3.5 w-3.5" aria-hidden /> {t("Flows", "Abläufe")}
    </Link>
  );
  let body = children;
  if (isPending) {
    body = <p className="text-sm text-muted-foreground">{t("Loading…", "Wird geladen…")}</p>;
  } else if (!allowed) {
    body = (
      <Panel className="border-dashed px-5 py-10 text-center">
        <Lock className="mx-auto h-5 w-5 text-muted-foreground" aria-hidden />
        <p className="mt-3 font-medium">{t("No access", "Kein Zugriff")}</p>
        <p className="mt-1 text-sm text-muted-foreground">
          {t(
            "Building and editing flows needs the right to manage flows. Ask an administrator if you need it.",
            "Flows bauen und bearbeiten braucht das Recht, Flows zu verwalten. Frag eine Administratorin oder einen Administrator, wenn du es brauchst.",
          )}
        </p>
      </Panel>
    );
  } else if (editing) {
    return (
      <EditorHeaderContext.Provider value={{ back, title }}>
        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-y-auto md:px-4 md:py-3">
          {children}
        </div>
      </EditorHeaderContext.Provider>
    );
  }
  return (
    // The shell gives this page no padding beside a phone (it fills the
    // height for the editor): the usual page padding, then.
    <div className="space-y-4 md:px-8 md:py-8">
      <header className="flex flex-wrap items-center gap-3">
        {back}
        <h3 className="font-serif text-lg">{title}</h3>
      </header>
      {body}
    </div>
  );
}
