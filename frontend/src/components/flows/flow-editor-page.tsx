// What the editor routes (/flows/new, /flows/$flowId/edit) share: the
// flow:manage gate, the header with the way back to the flows, and the
// display names the canvas shows for department and agent ids.

import { Link } from "@tanstack/react-router";
import { ArrowLeft, Lock } from "lucide-react";
import { useMemo, type ReactNode } from "react";

import { Panel } from "@/components/app-shell";
import type { GraphNames } from "@/components/flows/flow-graph-model";
import { useGovernance, useMay } from "@/lib/governance-hooks";
import { useAgents, useDepartments } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** Names for the ids the stages target: the tenant's departments and
 *  agents, one generous page each, as the flows page reads them. */
export function useGraphNames(): GraphNames {
  const { data: departmentsPage } = useDepartments({ pageSize: 200 });
  const { data: agentsPage } = useAgents({ pageSize: 200 });
  return useMemo(() => {
    const departments = new Map((departmentsPage?.items ?? []).map((d) => [d.id, d.name]));
    const agents = new Map((agentsPage?.items ?? []).map((a) => [a.id, a.name]));
    return {
      department: (id: string) => departments.get(id) ?? id,
      agent: (id: string) => agents.get(id) ?? id,
    };
  }, [departmentsPage, agentsPage]);
}

/** The editor's page: its title, and its content only for someone who may
 *  manage flows (as publishing and saving positions require). */
export function FlowEditorFrame({ title, children }: { title: string; children: ReactNode }) {
  const t = useT();
  const { isPending } = useGovernance();
  const may = useMay();
  let body = children;
  if (isPending) {
    body = <p className="text-sm text-muted-foreground">{t("Loading…", "Wird geladen…")}</p>;
  } else if (!may("flow:manage")) {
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
  }
  return (
    <div className="space-y-4">
      <header className="flex flex-wrap items-center gap-3">
        <Link
          to="/flows"
          className="inline-flex items-center gap-1 text-xs text-muted-foreground transition hover:text-foreground"
        >
          <ArrowLeft className="h-3.5 w-3.5" aria-hidden /> {t("Flows", "Abläufe")}
        </Link>
        <h3 className="font-serif text-lg">{title}</h3>
      </header>
      {body}
    </div>
  );
}
